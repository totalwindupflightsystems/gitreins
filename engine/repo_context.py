"""GR-173 — the change-impact block: repo-graph context for the judge's prompt.

Today the tier-2 judge reads the diff and (when ``evaluator.file_scope`` is
``full``) may read anything in the worktree — but nothing tells it WHICH
neighborhood of the repo the diff touches. The review prompt therefore
carries a change-impact block: for every changed source file, the files that
import or depend on it, derived from the repo graph this repository ALREADY
maintains.

Three laws this module obeys:

1. **Reuse only.** The block reads the same ``.vfs/graph`` index
   :mod:`engine.resolution` uses — the same freshness stamp
   (:func:`engine.resolution.graph_index_state`) and the same hilo CLI call
   (``graph related <file> --direction reverse``, the "who imports/depends
   on it" seam of the Jev pipeline). No new graph format, no second indexer.
2. **Stale graphs are never quoted.** An index whose warm stamp does not
   match the checkout's HEAD (or that is missing/unstamped) is labelled
   STALE and the block is RENDERED NONE — the prompt-construction contract
   in :mod:`engine.judge` omits it rather than silently reviewing from
   stale edges (the exact hazard GR-225 documented for ``gitreins resolve``).
3. **The citation guard is the prompt contract's flip side.** A verdict text
   that claims a consequence OUTSIDE the reviewed diff must cite the impact
   block; :func:`impact_claim_refusal` refuses the claim when no fresh block
   is behind it (:meth:`engine.judge.Judge._enforce_impact_citation` wires
   that into the run). Refusal is fail-closed: a refused claim is never an
   unexamined pass.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Callable

logger = logging.getLogger("gitreins.repo_context")

#: Languages the hilo graph models (26 AST languages). The block only quotes
#: reverse edges for files the graph can actually index — everything else
#: (docs, configs, lockfiles) gains nothing from ``graph related`` and is
#: dropped before the hilo round-trip.
_SOURCE_SUFFIXES = (
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".go",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".swift",
    ".ts",
    ".tsx",
)

#: Added-symbol lines the diff reader understands — the symbols the CHANGE
#: itself touches (the "changed symbols" of the task brief). This is diff
#: PARSING, not a second indexer: the import/caller edges still come from the
#: existing graph.
_DIFF_SYMBOL_RE = re.compile(
    r"^\+\s*(?:async\s+)?(?:def|class|fn|pub(?:\s+async)?\s+fn|func|function"
    r"|export\s+(?:async\s+)?function)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

#: What an out-of-diff consequence claim looks like in verdict text.
_OUT_OF_DIFF_RE = re.compile(
    r"\b(?:outside|beyond)\s+(?:of\s+|the\s+|this\s+)?diff\b|\bout[- ]of[- ]diff\b",
    re.IGNORECASE,
)

#: The only citation form the prompt-side contract accepts.
_IMPACT_CITATION_RE = re.compile(r"impact block", re.IGNORECASE)

#: Bounds that keep the block bounded in a big diff: the block is a SIGNAL,
#: never a replacement for repo-wide reads.
_MAX_CHANGED_FILES = 8
_MAX_CONSUMERS = 8
_MAX_SYMBOLS = 6

IMPACT_BLOCK_HEADER = (
    "Change-impact block (graph-derived; files that import or depend on the changed files):"
)
IMPACT_CITATION_RULE = (
    "Any claim about a consequence OUTSIDE the reviewed diff must cite one of these "
    'entries explicitly ("impact block: <entry>"); an out-of-diff claim this block '
    "does not back cannot be graded outside the diff."
)
IMPACT_CITATION_ENTRYNAME = "impact citation"

#: Runner seam, matching engine.resolution: (args, workdir) -> (code, stdout, stderr).
HiloRunner = Callable[[list[str], str], tuple[int, str, str]]


def _looks_like_repo_path(name: str) -> bool:
    """A repo-relative file token — not hilo's summary/edge decoration.

    ``hilo graph related`` prints its own stdout summary ("N direct …
    dependents") and ``pkg:...`` edge labels before the file list; the
    shared parser takes the first token of every line, so tokens that are
    not paths slip through. The block must never quote one of those.
    """
    if name.isdigit() or name.startswith(("(", "pkg:", "warning:")):
        return False
    return "/" in name or "." in name


@dataclass(frozen=True)
class ImpactEntry:
    """One changed source file and the graph's reverse edges for it."""

    changed_file: str
    changed_symbols: tuple[str, ...]
    consumers: tuple[str, ...]


@dataclass(frozen=True)
class ImpactBlock:
    """The change-impact block, fresh or stale.

    ``stale=True`` (or no entries) means the prompt-construction contract
    OMITS the block: a graph that does not match HEAD is never quoted.
    """

    stale: bool
    reason: str
    head: str | None = None
    warmed_head: str | None = None
    entries: tuple[ImpactEntry, ...] = ()

    @property
    def label(self) -> str:
        """STALE / FRESH / EMPTY — the label verdict-side records quote."""
        if self.stale:
            return "STALE"
        return "FRESH" if self.entries else "EMPTY"

    def render(self) -> str | None:
        """The prompt-side text, or None when the block must be omitted.

        A stale graph (or one with nothing to say) returns None — never a
        block labelled FRESH that the index cannot back.
        """
        if self.stale or not self.entries:
            return None
        lines = [IMPACT_BLOCK_HEADER]
        for entry in self.entries:
            detail = f"  {entry.changed_file}"
            if entry.changed_symbols:
                detail += f" (changed symbols: {', '.join(entry.changed_symbols)})"
            if entry.consumers:
                detail += f" — used by: {', '.join(entry.consumers)}"
            else:
                detail += " — no graph consumer found"
            lines.append(detail)
        return "\n".join(lines)


def impact_overlay_instruction(block: ImpactBlock) -> str | None:
    """The overlay instruction for the tier-2 prompt, or None to omit.

    ``None`` is the STALE/EMPTY contract: the judge's prompt-construction
    region must not append a block the graph cannot back.
    """
    rendered = block.render()
    if rendered is None:
        return None
    return f"{rendered}\n{IMPACT_CITATION_RULE}"


def impact_claim_text(verdict: object) -> str:
    """The text of a verdict object the impact-citation guard inspects."""
    summary = getattr(verdict, "summary", "") or ""
    parts = [str(summary)]
    for item in getattr(verdict, "items", None) or ():
        detail = getattr(item, "detail", None)
        if detail:
            parts.append(str(detail))
    return "\n".join(parts)


def impact_claim_refusal(text: str, block: ImpactBlock | None) -> str | None:
    """The refusal record for an unbacked out-of-diff claim, or None.

    A text without an out-of-diff claim is never refused. A claim backed by
    a FRESH impact block the text actually cites is allowed. Everything else
    — a claim with no block, with an EMPTY block, or with a STALE graph
    behind it — is refused with the cause named.
    """
    if not text or not _OUT_OF_DIFF_RE.search(text):
        return None
    if block is not None and not block.stale and block.entries and _IMPACT_CITATION_RE.search(text):
        return None
    if block is not None and block.stale:
        cause = f"the repo graph is STALE ({block.reason})"
    else:
        cause = "no fresh change-impact block is present"
    return (
        f"{cause}; the verdict claims an out-of-diff consequence but the "
        "change-impact block does not back it — refusing the claim"
    )


def changed_symbols_from_diff(diff_text: str, path: str) -> tuple[str, ...]:
    """The symbols the *diff* adds in *path*, in first-appearance order."""
    if not diff_text or not path:
        return ()
    current: str | None = None
    seen: set[str] = set()
    ordered: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/"):
                target = target[2:]
            current = None if target.rstrip() == "/dev/null" else target
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        if current is not None and current != path:
            continue
        match = _DIFF_SYMBOL_RE.match(line)
        if match and match.group(1) not in seen:
            seen.add(match.group(1))
            ordered.append(match.group(1))
    return tuple(ordered)


def build_change_impact_block(
    workdir: str,
    *,
    runner: HiloRunner | None = None,
    diff_text: str | None = None,
    changed_files: list[str] | None = None,
) -> ImpactBlock:
    """Build the change-impact block for the diff under review.

    The change set is the SAME diff the second-pass reviewer reads
    (:func:`engine.review_profiles.collect_review_diff` — ``git diff HEAD``,
    else the last commit) unless the caller supplies *changed_files*. Every
    changed graph-source file is traced against the existing index with
    ``hilo graph related <file> --direction reverse`` (the same call the Jev
    pipeline uses). A graph that does not match HEAD returns a STALE block;
    its rendered form is None and the judge omits it.
    """
    from engine import resolution

    state = resolution.graph_index_state(workdir)
    if state.needs_warm:
        return ImpactBlock(
            stale=True,
            reason=state.reason,
            head=state.head,
            warmed_head=state.warmed_head,
        )
    if diff_text is None:
        from engine.review_profiles import collect_review_diff

        diff = collect_review_diff(workdir)
    else:
        diff = diff_text
    if changed_files is None:
        from engine.review_profiles import diff_scope_files

        files = diff_scope_files(diff)
    else:
        files = list(changed_files)
    sources = [
        path
        for path in files
        if path.endswith(_SOURCE_SUFFIXES) and not resolution.is_build_output_path(path)
    ][:_MAX_CHANGED_FILES]
    if not sources:
        return ImpactBlock(
            stale=False,
            reason="no graph-source files changed",
            head=state.head,
            warmed_head=state.warmed_head,
        )
    entries: list[ImpactEntry] = []
    for path in sources:
        consumers: list[str] = []
        try:
            for candidate in resolution.related_files(
                path,
                workdir=workdir,
                limit=_MAX_CONSUMERS * 2,
                runner=runner,
            ):
                name = candidate.strip()
                if not name or name == path or name in consumers:
                    continue
                if not _looks_like_repo_path(name):
                    # hilo's own stdout summary lines ("N direct ... dependents",
                    # "(pkg:...)" edges) parse as first tokens — not files.
                    continue
                if resolution.is_build_output_path(name):
                    continue
                consumers.append(name)
        except Exception:  # a failed hilo call must never fail the judge
            logger.debug("impact block: `hilo graph related` failed for %s", path, exc_info=True)
        entries.append(
            ImpactEntry(
                changed_file=path,
                changed_symbols=changed_symbols_from_diff(diff, path)[:_MAX_SYMBOLS],
                consumers=tuple(consumers[:_MAX_CONSUMERS]),
            )
        )
    return ImpactBlock(
        stale=False,
        reason="fresh",
        head=state.head,
        warmed_head=state.warmed_head,
        entries=tuple(entries),
    )
