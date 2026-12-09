"""Deterministic, zero-LLM citation verification for tier-2 verdicts (GR-208).

The tier-2 evaluator is instructed to cite evidence — ``file.py:12`` — for
every item it grades, and today those citations are trusted. A model can cite
a file the change never touched, a line past EOF, or a deleted path, and the
citations ride into the verdict as if they were verified. This module adds a
deterministic post-pass that grep-verifies every extracted citation against
the graded change (the changed-file set) and the post-change tree, and
downgrades ONLY the item whose citation failed — a single unverified citation
never fails the whole verdict.

Design authority: ``specs/SPEC-GR208-citation-check.md`` (adjusted by this
task's dispatch: the module name, the ``file-must-be-in-the-diff`` membership
rule — relaxed by GR-250 to ``in-the-diff OR resolvable-in-the-tree`` — and
the acceptance seam — the evaluator's verdict-acceptance point, not
``engine/judge.py``).

Contract highlights:

* Zero LLM calls, zero network, zero shell commands, zero evaluator tool
  calls — the pass reads only the verdict object, the changed-file set, the
  diff text, and files under ``scan_root`` (in-process, read-only).
* The downgrade REUSES the existing GR-178 vocabulary
  (:data:`engine.gate.STATUS_NOT_VERIFIABLE` with
  :data:`CITATION_UNVERIFIED_REASON`) — no parallel status is invented.
* GR-251: a citation whose path is absent from BOTH the changed-file set and
  the post-change tree is a narrative/fixture mention (the judge describing a
  test's temp repo) — it is recorded as an unverified diagnostic but never
  downgrades its item. A downgraded item carries ``citation_downgrade_reason``
  and ``citation_downgrade_citation`` so consumers can tell evaluator
  mechanics from product defects.
* Fail-closed everywhere: an unreadable file, an undecodable encoding, a
  path that escapes the scan root, or a range that does not exist in the
  actual UTF-8 line count is UNVERIFIED — never a pass, and never a crash.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("gitreins.citation_verifier")

#: The GR-178 reason a citation-downgraded item carries (SPEC-GR208 §1, R4).
CITATION_UNVERIFIED_REASON = "citation_unverified"

#: GR-251: the reason a citation carries when its path is absent from BOTH the
#: changed-file set and the post-change tree. Such a citation names something
#: that never existed in the reviewed repo — a test's temp-repo fixture or a
#: narrative mention (``docs/ghost.md:2``) — so it is recorded as an unverified
#: diagnostic but never downgrades an otherwise-verified item: the judge was
#: DESCRIBING the fixture, not claiming it as changed-product evidence.
NARRATIVE_PATH_ABSENT_REASON = "narrative_path_absent"

#: Extraction grammar (SPEC-GR208 §3.1) with the documented deviations:
#: a backslash is blocked in the look-behind, so Windows ``C:\\path\\file.py:12``
#: fragments do not extract, and a trailing ``.`` after the start line is
#: blocked so decimal tails (``file.py:12.5``) do not extract.
_CITATION_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_./\-\\])"
    r"(?P<path>(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z0-9_+-]+)"
    r":(?P<start>[1-9][0-9]*)"
    r"(?:-(?P<end>[1-9][0-9]*))?"
    r"(?![0-9.])"
)

# (parse_diff_paths tokenizes the ``diff --git`` sides via shlex instead — it
# keeps quoted paths intact and needs no regex for that record form.)

_FAILURE_MODE_CITATION_FIELDS = ("what", "where", "trigger", "detected_by")


@dataclass(frozen=True)
class Citation:
    """One extracted ``path:line`` (or ``path:start-end``) citation (SPEC-GR208 §2)."""

    path: str
    start_line: int
    end_line: int
    raw: str


@dataclass(frozen=True)
class CitationCheck:
    """The verification outcome for one citation: verified, or why not."""

    citation: Citation
    verified: bool
    reason: str = ""
    #: GR-251: False when an unverified citation is diagnostic-only — it must
    #: never flip its item's status (narrative/fixture mentions). True for the
    #: genuine unverifiable-claim failures that downgrade (SPEC-GR208 R3-R5).
    downgrades: bool = True


def _path_looks_extractable(path: str) -> bool:
    """Reject version-number-like paths: an extension must carry a letter.

    ``3.14:5`` and ``v1.2:3`` name no file — the extension side of the final
    dot must contain at least one ASCII letter, and the whole path must too.
    """
    if not any(c.isalpha() and c.isascii() for c in path):
        return False
    extension = path.rpartition(".")[2]
    return any(c.isalpha() and c.isascii() for c in extension)


def extract_citations(text: str) -> list[Citation]:
    """Extract every ``path:line`` / ``path:start-end`` citation in *text* (R6).

    Backtick-wrapped citations extract naturally (the wrapper character is not
    in the look-behind class). URLs, Windows drive paths, decimal values and
    ``name:line`` prose without a file extension yield NO citation — the parser
    extracts exact matches only and never guesses a line for malformed text.
    A reversed range (``file.py:9-3``) still extracts so its range check can
    name the failure instead of silently dropping the citation.
    """
    if not text:
        return []
    citations: list[Citation] = []
    for match in _CITATION_PATTERN.finditer(text):
        path = match.group("path")
        if not _path_looks_extractable(path):
            continue
        start = int(match.group("start"))
        end_match = match.group("end")
        end = int(end_match) if end_match else start
        citations.append(Citation(path=path, start_line=start, end_line=end, raw=match.group(0)))
    return citations


def _diff_side_path(side: str) -> str | None:
    """The repo-relative path of one ``a/``/``b/`` diff prefix, or None."""
    if side in ("", "/dev/null"):
        return None
    if side.startswith("a/") or side.startswith("b/"):
        side = side[2:]
    return side.strip() or None


def parse_diff_paths(diff_text: str) -> frozenset[str]:
    """The changed-file set a diff text touches, both sides of every record.

    Handles ``diff --git`` records (quoted paths via shlex), ``+++``/``---``
    body headers, ``/dev/null`` sentinels, and git's ``rename from``/
    ``rename to`` / ``copy from``/``copy to`` records. Deterministic input:
    the caller snapshots the diff once and this parser is pure on it.
    """
    if not diff_text:
        return frozenset()
    paths: set[str] = set()
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            try:
                sides = shlex.split(rest)
            except ValueError:
                sides = rest.split()
            if len(sides) == 2:
                a_part, b_part = sides
                for part in (a_part, b_part):
                    path = _diff_side_path(part)
                    if path:
                        paths.add(path)
        elif line.startswith("+++ ") or line.startswith("--- "):
            path = line[4:].strip()
            if path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            path = _diff_side_path(path)
            if path:
                paths.add(path)
        elif line.startswith("rename ") or line.startswith("copy "):
            tokens = line.split(" ")
            # "rename from <old>" / "rename to <new>" / copy ditto; the old
            # side of a rename still names a file the change touched.
            if len(tokens) >= 3 and tokens[1] in ("from", "to"):
                paths.add(" ".join(tokens[2:]))
    return frozenset(path for path in paths if path)


def check_citation(
    citation: Citation,
    *,
    scan_root: str,
    diff_paths: frozenset[str],
) -> CitationCheck:
    """Verify one citation against the changed-file set and the post-change tree.

    Verified ONLY when all of these hold (fail-closed on anything else):

    1. The path is relative and contained within ``scan_root`` — an absolute
       path or a ``../`` traversal never reads outside the scan root (R7/R16).
    2. The named file IS in ``diff_paths`` OR resolves to a real file in the
       post-change tree (``scan_root``) — the change under review changed it,
       or it is a tracked file the judge legitimately cited as cross-check
       context (GR-250: a docs-only change must not have its tracked-but-
       unchanged citations downgraded as ``outside_diff``; the tree read is
       the source of truth). A path that is NEITHER in the diff NOR present
       in the tree is genuinely unresolvable and stays ``outside_diff``
       (GR-250 negative control — unchanged behavior).
    3. The file exists inside the post-change tree (``scan_root``) — a deleted
       path is in the diff but the working tree no longer carries its content,
       so the cited lines cannot be shown (R: deleted file).
    4. ``1 <= start <= end <= <actual UTF-8 line count>`` — the range must
       plausibly exist in the file that is actually there (R8). The file is
       decoded strictly as UTF-8: a decode or read failure is UNVERIFIED, and
       replacement characters are never substituted (GR208_DECODE). A file
       with a final newline has no valid line after its last content line; an
       empty file has zero valid lines.

    Reasons are deterministic: ``outside_scan_root``, ``outside_diff``,
    ``deleted_or_missing``, ``line_range``, ``citation_unverified``
    (read/decode failures), and — since GR-251 — ``narrative_path_absent``,
    a diagnostic-only outcome (``downgrades=False``) for a path absent from
    BOTH the changed-file set and the post-change tree: the judge was
    describing a fixture or narrative artifact, not claiming changed-product
    evidence, so the caller records the citation but must not downgrade.
    """

    def unverified(reason: str) -> CitationCheck:
        return CitationCheck(citation=citation, verified=False, reason=reason)

    path = citation.path
    if path.startswith("/") or (len(path) >= 2 and path[1] == ":"):
        return unverified("outside_scan_root")
    try:
        root = Path(scan_root).resolve()
        target = (root / path).resolve()
        # resolve() already collapses ".." — containment is checked on the
        # resolved path so no traversal spelling can read outside the root.
        target.relative_to(root)
    except (ValueError, OSError):
        return unverified("outside_scan_root")
    in_diff = path in diff_paths
    in_tree = target.is_file()
    # GR-251: a path in NEITHER the change nor the tree names something that
    # never existed in the reviewed repo — a test's temp-repo fixture or a
    # narrative mention. Diagnostic only; see NARRATIVE_PATH_ABSENT_REASON.
    if not in_diff and not in_tree:
        return CitationCheck(
            citation=citation,
            verified=False,
            reason=NARRATIVE_PATH_ABSENT_REASON,
            downgrades=False,
        )
    if not in_tree:
        # GR-250: in the graded change but no longer resolvable in the
        # post-change tree — genuinely unverifiable.
        return unverified("deleted_or_missing")
    try:
        content = target.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return unverified("citation_unverified")
    line_count = len(content.splitlines())
    if not (1 <= citation.start_line <= citation.end_line <= line_count):
        return unverified("line_range")
    return CitationCheck(citation=citation, verified=True)


def _downgrade_item(item: Any, check: CitationCheck) -> bool:
    """Set item → NOT_VERIFIABLE/citation_unverified (SPEC-GR208 §3.2).

    An item that is already ``NOT_VERIFIABLE`` keeps its first non-empty GR-178
    reason — the citation diagnostic still names the unverified citation, but
    the settling instruction the judge originally wrote is preserved.

    GR-250: the downgrade is also stamped on the item itself —
    ``citation_downgrade_reason`` (always :data:`CITATION_UNVERIFIED_REASON`,
    the evaluator-mechanics marker) and ``citation_downgrade_citation`` (the
    raw ``path:line`` that failed, e.g. the outside_diff path) — so the
    serialized verdict item distinguishes a citation-pass downgrade from a
    product defect without reading the verdict-level diagnostics record.

    Returns True when the item was mutated.
    """
    from engine.gate import STATUS_NOT_VERIFIABLE

    already_set = getattr(item, "status", "") == STATUS_NOT_VERIFIABLE and bool(
        getattr(item, "not_verifiable_reason", None)
    )
    if already_set:
        return False
    item.status = STATUS_NOT_VERIFIABLE
    item.not_verifiable_reason = CITATION_UNVERIFIED_REASON
    # GR-251: carry the SPECIFIC check reason (line_range, deleted_or_missing,
    # …) so consumers can tell WHY the citation pass intervened; the coarse
    # evaluator-mechanics marker remains on not_verifiable_reason.
    item.citation_downgrade_reason = getattr(check, "reason", None) or CITATION_UNVERIFIED_REASON
    item.citation_downgrade_citation = check.citation.raw
    return True


def verify_verdict_citations(
    verdict: Any,
    *,
    scan_root: str,
    diff_paths: frozenset[str] | None = None,
    diff_text: str = "",
) -> Any:
    """Verify every citation in *verdict*; downgrade only failed items (R3-R5).

    Traversal order is deterministic (R10): items in list order, then failure
    modes in list order, fields in ``what``, ``where``, ``trigger``,
    ``detected_by`` order. Items whose citations all verify pass through
    unchanged; a failing citation mutates ONLY its containing item's status
    and reason. Failure modes have no status to downgrade — their citations
    are recorded in the additive ``citation_check`` diagnostics record the
    verdict carries when anything was checked (absent — never empty — when
    nothing was checked, so historical shapes serialize unchanged).

    The pass never raises out of the judge run (R15): an unexpected error on
    one verdict is logged and no-op'd; item mutation happens per-item so a
    partial failure cannot lose earlier diagnostics in a way that restores PASS.

    A missing change set (no ``diff_paths`` and no ``diff_text`` — GR208_DIFF_PARSE)
    makes the pass no-op rather than downgrade every citation to
    ``outside_diff``: with no graded scope there is nothing to verify
    against, and a check that cannot distinguish "outside the change" from
    "we never read the change" must not act on its guess.
    """
    try:
        changed = frozenset(diff_paths or ())
        if diff_text:
            changed |= parse_diff_paths(diff_text)
        if not changed:
            return verdict
        checked = 0
        unverified: list[dict[str, str]] = []

        items = getattr(verdict, "items", None) or []
        for item_index, item in enumerate(items):
            detail = getattr(item, "detail", "") or ""
            for check in _checked_citations(detail, scan_root=scan_root, diff_paths=changed):
                checked += 1
                if not check.verified:
                    unverified.append(
                        {
                            "scope": f"item[{item_index}].detail",
                            "citation": check.citation.raw,
                            "reason": check.reason,
                        }
                    )
                    # GR-251: narrative/fixture citations never downgrade —
                    # the item keeps its verified status; only the diagnostic
                    # above records the unverified citation. A genuine failure
                    # downgrades (GR-250 signature: the downgrade stamps the
                    # reason + the raw citation on the item itself) so
                    # consumers can tell evaluator mechanics from product
                    # defects.
                    if check.downgrades:
                        _downgrade_item(item, check)

        failure_modes = getattr(verdict, "failure_modes", None) or []
        for fm_index, failure_mode in enumerate(failure_modes):
            for field in _FAILURE_MODE_CITATION_FIELDS:
                text = getattr(failure_mode, field, "") or ""
                for check in _checked_citations(text, scan_root=scan_root, diff_paths=changed):
                    checked += 1
                    if not check.verified:
                        unverified.append(
                            {
                                "scope": f"failure_mode[{fm_index}].{field}",
                                "citation": check.citation.raw,
                                "reason": check.reason,
                            }
                        )

        if checked:
            verdict.citation_check = {"checked": checked, "unverified": unverified}
        return verdict
    except Exception as e:  # pragma: no cover - defensive boundary (R15)
        logger.warning("Citation verification failed (verdict returned unchanged): %s", e)
        return verdict


def _checked_citations(
    text: str,
    *,
    scan_root: str,
    diff_paths: frozenset[str],
) -> Iterable[CitationCheck]:
    """Every extracted citation in *text*, checked against the given scope."""
    for citation in extract_citations(text):
        yield check_citation(citation, scan_root=scan_root, diff_paths=diff_paths)
