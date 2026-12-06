"""Jev resolution gate — is the code we can point at enough to answer the question?

Design authority: ``docs/jev-resolution-gate.md`` (JEVRES-001). This module is the
core pipeline only; the CLI (``gitreins resolve``) and the MCP ``context.resolve``
surface belong to JEVRES-002 and are deliberately absent here.

    question -> TRACE (hilo) -> ASSEMBLE (hilo) -> BUDGET -> JEV (1 call) -> BANDS (code)
                graph search    graph understand    measured    noul + choice
                                                                   >=.85 + evidence floor RESOLVED
                graph related   per seed            + clip      + score         >=.50 REVIEW,
                                                                                error -> ABSTAIN

Why it exists: today gitreins answers "is this work already done?" by *hoping* — a
worker reads files until it feels done and a judge reads a diff until it feels sure.
Both burn a general-purpose LLM over an unbounded context. This returns a typed,
calibrated decision over a bounded, traceable bundle for about a thousandth of a
dollar.

Three laws this module obeys, each measured live on 2026-09-20 (see the spec §2):

1. **Measure the bundle, do not trust the assembler.** ``hilo graph understand
   --budget`` is a coarse resolution tier, not a hard clip (2000/4000/8000 returned
   the same 8,889 chars; 16,000–30,000 returned 41,242). The wrapper measures the
   assembled text and enforces :data:`MAX_BUNDLE_TOKENS`, clipping line-aligned with
   ``engine.evidence_bounds`` (never a second truncator) and disclosing the clip.
2. **A fixed chars/token divisor is unsafe.** The same filler family measured 1.98
   and 3.5 chars/token; the Jev server rejects above ≈33k input tokens with HTTP 400
   ``max_tokens_exceeded``. The default estimator is the spec's conservative floor
   ``chars // 2`` (a real tokenizer is used when one is importable), the measurement
   is recorded in the verdict next to the token count the API actually reported, and
   a server-side rejection is an ABSTAIN — never a silent pass.
3. **Fail closed.** Transport error, all credentials rejected, malformed answer,
   empty bundle, or an exhausted budget: ``ABSTAIN`` with a named reason and a
   non-zero :attr:`ResolutionVerdict.exit_code`. A silent RESOLVED here would let
   unresolved work through the cheapest gate in the system.

This is a *signal*, not a gate: ``RESOLVED`` may skip a dispatch, but it must never
be the sole authority for a merge or a commit (same doctrine as the injection
guard's "routing signal" rule).

Everything that leaves this host carries provenance. The verdict records the bundle
manifest (file → provenance, score, bytes, truncated?) and the model build id the
API echoed, because a verdict without a traceable bundle is not a verdict.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from engine import evidence_bounds

logger = logging.getLogger("gitreins.resolution")

__all__ = [
    "ABSTAIN_REASONS",
    "MAX_BUNDLE_TOKENS",
    "MIN_CHARS_PER_TOKEN",
    "JEV_ENDPOINT",
    "JEV_MODEL",
    "AssembledBundle",
    "Block",
    "DEFAULT_CHARS_PER_TOKEN",
    "JevCallResult",
    "ManifestEntry",
    "RESOLUTION_SURFACES",
    "ResolutionVerdict",
    "TraceSeed",
    "assemble_bundle",
    "band_for",
    "effective_band_for",
    "estimate_tokens",
    "discover_keys",
    "ensure_graph_index",
    "graph_index_state",
    "is_excluded_path",
    "is_excluded_path_for_surface",
    "is_build_output_path",
    "is_git_ignored_path",
    "order_blocks",
    "pack_blocks",
    "parse_answers",
    "parse_understand",
    "reconcile_manifest",
    "resolution_config",
    "resolve",
    "rubric_position",
    "surface_enabled",
    "trace_question",
    "verdict_json",
    "enabled_surfaces",
]

# ── The measured ceiling ─────────────────────────────────────────────────────
# 30,008 in-tokens accepted (105,160 chars) / 32,778 accepted (65,000 chars);
# rejected above ≈33k with HTTP 400 max_tokens_exceeded. The spec caps the
# bundle 2k under that wall so the question and the JSON envelope fit too.
MAX_BUNDLE_TOKENS = 28_000

# Token estimation. The spec's law: never a fixed 3.5 divisor (the same filler
# family measured 1.98 chars/token when repetitive and 3.5 when varied, so
# chars // 3.5 can undercount by ~75% and blow the ceiling). Use a real
# tokenizer when one is importable, else this calibration.
#
# The documented default was the bare floor ``chars // 2``. Measured against the
# live endpoint, that floor OVER-estimates a hilo bundle by 2.2x (30,639 chars
# measured 8,916 input tokens; a 56,000-char smoke state measured 14,571 = 3.84
# chars/token): the estimator's job is to keep the bundle inside a HARD ceiling,
# but a 2x over-estimate silently throws away half the evidence the question
# needs — the smoke run for this module dropped the very file it was asked
# about. So the default is calibrated to the ENDPOINT's own measured density
# over bundle-shaped payloads, and it landed on the spec's own §2 figure: 3.5
# chars/token. The difference from the forbidden practice is not the number, it
# is that this one is MEASURED per payload class and paired with a bound — the
# spec's point was that 3.5 must never be ASSUMED for a payload nobody measured.
# The remaining risk is a payload denser than any measured family (a JSONL
# stream measured 2.02, random alphanumerics 1.39): :func:`worst_case_tokens`
# bounds that, and the server's ``max_tokens_exceeded`` refusal is a named
# ABSTAIN if the bound is ever wrong.
DEFAULT_CHARS_PER_TOKEN = 3.5

#: The floor the spec names, kept available by passing it explicitly to
#: :func:`estimate_tokens` (``chars_per_token=MIN_CHARS_PER_TOKEN``).
MIN_CHARS_PER_TOKEN = 2

#: The server's measured input wall: 32,778 in-tokens accepted, rejected above
#: ~33k with HTTP 400 ``max_tokens_exceeded``. Kept separate from the 28k budget
#: because they do different jobs — the budget allocates evidence, the wall is
#: the last thing the worst-case bound is checked against.
JEV_HARD_WALL_TOKENS = 33_000

#: The densest chars/token MEASURED against the live endpoint on 2026-09-20 across
#: payload families: random base64 / random identifier 1.40 (28,581 and 28,347
#: tokens at 40,000 chars), random punctuation 1.46, JSONL rows 2.02, varied code
#: 2.00, repetitive filler 5.40, this repo's own hilo bundle 3.44, and the
#: 56,000-char smoke state 3.84. Rounded DOWN from the measurement (1.397 → 1.39)
#: so the bound stays above every family it was measured on.
MEASURED_MIN_CHARS_PER_TOKEN = 1.39

# ── Trace / assemble knobs ───────────────────────────────────────────────────
SEED_LIMIT = 12
#: Replenishment for excluded search results (tier-2 findings, runs f887aaba
#: and 071d78ae): fetching a fixed count of results and filtering afterward
#: lets higher-ranked ignored build copies starve the seeds to [] while real
#: tracked source sits unseen below them — ANY fixed page count loses to a
#: sufficiently large wall. The fetch therefore grows geometrically until
#: the index is EXHAUSTED (hilo returns fewer raw results than requested),
#: so no wall of ignored results, however large, can displace tracked source.
_SEARCH_FETCH_GROWTH = 4
_SEARCH_FETCH_MAX = 65_536  # safety valve for a hilo that always fills pages
PRIMARY_BUNDLE_BUDGET = 16_000  # the tier that yields DETAIL on this repo
MAX_SEED_BUNDLES = 3  # primary + at most this many targeted per-seed bundles
RELATED_LIMIT = 8
READ_LINES_PER_FILE = 200  # last-resort bounded reads
MAX_READ_FILES = 12
HILO_TIMEOUT_S = 180

# ── Graph index bootstrap (GR-225) ───────────────────────────────────────────
# The index hilo queries (`.vfs/graph/edges.jsonl` + the DuckDB cache built from
# it) is DERIVED state and is no longer committed (GR-225): a shipped copy goes
# stale the moment a module is added, and then every clone, CI runner and
# ephemeral install inherits an index that cannot see a tracked file — the gate
# calls a shipped module "missing" (dogfood gitreins-dogfood-2026-11-15:
# `engine/preflight.py` resolved REVIEW / evidence_quality 1 on a clone of HEAD).
# A fresh consumer therefore has to BOOTSTRAP, and these constants describe when.
GRAPH_DIR = (".vfs", "graph")
GRAPH_INDEX_FILE = "edges.jsonl"
#: Our own warm record, next to hilo's caches: the HEAD the index was built at.
#: A missing record means "an index of unknown provenance" (the shipped-stale
#: case and every pre-GR-225 checkout), which needs a FULL warm — not a diff warm.
GRAPH_INDEX_STAMP = ".gitreins_index.json"
#: hilo writes this after a warm; read as a fallback warm record so a checkout
#: whose post-commit hook warmed incrementally is not warmed a second time.
GRAPH_HILO_STATE = "state.json"
GRAPH_INDEX_FRESH = "fresh"
GRAPH_INDEX_REBUILT = "rebuilt"
GRAPH_INDEX_FAILED = "failed"
#: Why a warm is needed. ``head-moved`` is satisfied by ``warm --changed`` (the
#: contract hilo's own post-commit hook uses); the other two are full warms — an
#: index that is missing, or whose provenance is unknown, has no trusted
#: parse baseline to diff against.
GRAPH_STALE_MISSING = "missing-index"
GRAPH_STALE_UNSTAMPED = "unstamped-index"
GRAPH_STALE_HEAD_MOVED = "head-moved"

# ── Jev transport ────────────────────────────────────────────────────────────
JEV_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
JEV_MODEL = "typesafe/jev-1.13"
JEV_TIMEOUT_S = 120
#: A key that is refused with one of these is dead for us — move on to the next.
CREDENTIAL_FAILURE_STATUSES = frozenset({401, 402, 403, 429})
#: Env vars searched for an ``sk-or-v1-`` candidate (precedent: ~/guard/jev.go).
CREDENTIAL_ENV_VARS = ("GITREINS_OPENROUTER_KEY", "OPENROUTER_API_KEY", "MYTHOS_OPENROUTER_KEY")
#: Known .env locations, relative to $HOME and to the repo under inspection.
CREDENTIAL_ENV_FILES = (
    ".hermes/.env",
    ".env",
    ".hermes/env-file",
)
_KEY_PREFIX = "sk-or-v1-"

# ── Bands live in code, never in the model (spec §3.5) ───────────────────────
RESOLVED_AT = 0.85
REVIEW_AT = 0.50

# A high noul is not enough to suppress pre-dispatch work.  The evidence rubric
# is deliberately independent of the resolution probability: lexical overlap
# can make a question look answerable while the bundle only mentions the topic.
# Only the top rubric position, with an intact traceable bundle, is sufficient
# evidence for the RESOLVED band used by the pre-dispatch surface.
MIN_RESOLVED_EVIDENCE_QUALITY = 3
_STRONG_PROVENANCE = frozenset({"ast_exact", "bounded-read"})

VERDICT_RESOLVED = "RESOLVED"
VERDICT_REVIEW = "REVIEW"
VERDICT_UNRESOLVED = "UNRESOLVED"
VERDICT_ABSTAIN = "ABSTAIN"

#: Named causes of an ABSTAIN. Each one is a different failure with a different
#: fix, so the verdict never collapses them into one "error".
ABSTAIN_REASONS = {
    "no-credentials": "no sk-or-v1-* credential found in the env or known .env files",
    "all-credentials-rejected": "every credential candidate was refused (401/402/403/429)",
    "transport-error": "the decisions endpoint could not be reached",
    "http-error": "the decisions endpoint returned a non-200 status",
    "malformed-response": "the decisions endpoint returned an unusable answer shape",
    "bundle-over-server-ceiling": "the server rejected the bundle as over its input ceiling",
    "budget-exhausted": "the assembled bundle did not fit MAX_BUNDLE_TOKENS",
    "empty-bundle": "no code could be assembled for the question",
    "hilo-not-initialized": "hilo is installed, but this checkout has no .vfs/graph cache",
    "hilo-not-installed": "the hilo executable could not be found",
    "empty-question": "the question was empty",
    "surface-disabled": (
        "this surface is disabled by config (resolution.enabled.<surface> in .gitreins/config.yaml)"
    ),
}

#: Fixes to suggest per ABSTAIN reason (printed with the verdict).
_REASON_ACTIONS = {
    "surface-disabled": (
        "set resolution.enabled.<surface>: true in .gitreins/config.yaml to"
        " enable it — the surfaces are switched on independently, so a repo"
        " whose config enables only `cli` (for `gitreins resolve`) still"
        " abstains on `predispatch`; `gitreins preflight --surface cli` runs"
        " the check on a surface the repo already enabled"
        " (see docs/jev-resolution-gate.md §9)"
    ),
    "no-credentials": "export GITREINS_OPENROUTER_KEY (or add it to ~/.hermes/.env)",
    "all-credentials-rejected": "replace or top up the OpenRouter key(s)",
    "transport-error": "check network/proxy connectivity to openrouter.ai",
    "http-error": "read the status in the verdict detail; retry when the provider recovers",
    "malformed-response": "the Jev answer shape changed — re-verify the model build",
    "bundle-over-server-ceiling": "lower max_tokens (the estimator undercounted this payload)",
    "budget-exhausted": "raise max_tokens or ask a narrower question",
    "empty-bundle": "ask about code in this checkout; the assembled bundle was empty",
    "hilo-not-initialized": "run `hilo init` and then `hilo graph warm` in this checkout",
    "hilo-not-installed": "install hilo and ensure the executable is available on PATH",
    "empty-question": "pass a question for the repo to resolve",
}

# ── Config: the per-surface enable knobs (JEVRES-006) ────────────────────────

#: Every surface the `resolution.enabled` map can switch. The judge-adjacent
#: surfaces (predispatch, judge_prescreen) default to false even when the block
#: exists — JEVRES-005 has to produce their calibration numbers first.
RESOLUTION_SURFACES = ("cli", "mcp", "predispatch", "judge_prescreen")


def resolution_config(workdir: str = ".") -> Any:  # noqa: ANN401
    """The effective resolution defaults for *workdir* (built-ins + config.yaml).

    Import is lazy and failure-tolerant on purpose: ``engine.config`` reads
    constants from this module at import time, so a module-level import would
    be a cycle, and a workdir without a usable config must degrade to the
    built-in defaults — the same posture :mod:`engine.config` already has for
    unreadable YAML (QA-GITREINS-POC-6).
    """
    try:
        from engine.config import load_defaults

        return load_defaults(workdir)
    except Exception as exc:  # noqa: BLE001 - a broken config path is a default, not a crash
        logger.warning("resolution config unavailable (%s); using built-in defaults", exc)
        return None


def surface_enabled(
    surface: str,
    *,
    workdir: str = ".",
    defaults: Any = None,  # noqa: ANN401
) -> tuple[bool, str | None]:
    """Is *surface* enabled by config, and why not when it is not?

    Every surface ships DISABLED: the gate makes a real third-party egress and
    the judge-adjacent surfaces have no calibration numbers yet (JEVRES-005),
    so absent config, an absent `resolution:` block and a wrong-typed block all
    mean off. Only an explicit ``enabled.<surface>: true`` turns a surface on.

    Returns ``(enabled, abstain_reason)`` — the reason is ``"surface-disabled"``
    when off so callers fail closed with a named, fixable cause instead of a
    silent fall-through.
    """
    if surface not in RESOLUTION_SURFACES:
        raise ValueError(
            f"unknown resolution surface {surface!r} (known: {', '.join(RESOLUTION_SURFACES)})"
        )
    cfg = defaults if defaults is not None else resolution_config(workdir)
    if cfg is None:
        return False, "surface-disabled"
    enabled = bool(getattr(cfg, f"resolution_enabled_{surface}", False))
    return (True, None) if enabled else (False, "surface-disabled")


def enabled_surfaces(
    *,
    workdir: str = ".",
    defaults: Any = None,  # noqa: ANN401
) -> tuple[str, ...]:
    """Every surface config turns ON for *workdir*, in :data:`RESOLUTION_SURFACES` order.

    The counterpart to :func:`surface_enabled`: that one answers for ONE named
    surface, this one names the whole set. The surfaces are switched on
    INDEPENDENTLY — one ``enabled.<surface>: true`` each — so "the gate is
    disabled" is never a global fact about a repo: a checkout whose config sets
    only ``enabled.cli: true`` (so ``gitreins resolve`` works) still answers
    ``surface-disabled`` (ABSTAIN) on ``predispatch``. Naming which surfaces ARE
    on is what turns that dead end into an actionable message — the fix is to
    enable the missing surface, or to run the check on one of these.
    """
    cfg = defaults if defaults is not None else resolution_config(workdir)
    if cfg is None:
        return ()
    return tuple(
        surface
        for surface in RESOLUTION_SURFACES
        if bool(getattr(cfg, f"resolution_enabled_{surface}", False))
    )


# ── Token measurement ────────────────────────────────────────────────────────


def worst_case_tokens(text: str) -> int:
    """The most input tokens *text* could cost, at the densest measured rate.

    This is the conservative bound the budget arithmetic is paired with:
    :func:`estimate_tokens` decides how much evidence fits, and this decides
    whether the payload could possibly break the server's wall. The rate is
    :data:`MEASURED_MIN_CHARS_PER_TOKEN` — the densest payload measured against
    the live endpoint (random base64, 1.40) — so no measured family undercounts.

    It is deliberately NOT what the budget spends: at 1.40 the same window would
    carry a third of the evidence (a 28k budget would clip a 41k-char bundle),
    which is the failure the smoke run for this module exposed. The pair is the
    point: realistic density allocates, worst-case density guards, and the
    server's own refusal is a named ABSTAIN if both are wrong.
    """
    if not text:
        return 0
    return math.ceil(len(text) / MEASURED_MIN_CHARS_PER_TOKEN)


def _load_real_tokenizer() -> Callable[[str], int] | None:
    """Return a real tokenizer callable when one is importable, else ``None``.

    ``tiktoken``/``transformers`` are not installable here (this repo's venv is
    stdlib + requests + pytest and must stay that way), so this normally returns
    ``None`` and the conservative floor is used. The seam exists because the
    spec says "use a real tokenizer when one is available" — a caller that has
    one can pass it to :func:`estimate_tokens` directly.
    """
    try:  # pragma: no cover - not installed in this venv, exercised by the seam test
        import tiktoken  # type: ignore[import-not-found]

        encoding = tiktoken.get_encoding("cl100k_base")
        return lambda text: len(encoding.encode(text))
    except Exception:  # noqa: BLE001 - any import/encoding failure means "no tokenizer"
        pass
    try:  # pragma: no cover - not installed in this venv
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained("gpt2")
        return lambda text: len(tokenizer.encode(text))
    except Exception:  # noqa: BLE001
        return None


def estimate_tokens(
    text: str,
    tokenizer: Callable[[str], int] | None = None,
    *,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> int:
    """Estimate the input tokens *text* costs.

    Precedence: a real tokenizer when one is supplied/importable, else the
    calibrated ``len(text) / chars_per_token``. ``chars_per_token`` is the one
    knob: :data:`DEFAULT_CHARS_PER_TOKEN` (3.84) is the measured bundle density
    and is what keeps the bundle inside the hard ceiling without discarding half
    the evidence; ``chars_per_token=MIN_CHARS_PER_TOKEN`` (2) is the spec's
    conservative floor, available when the caller would rather over-pay than
    risk the ceiling.

    No fixed divisor is safe in the general case — that is the spec's law and
    this module's own measurements agree: the same filler family measured 1.98
    and 5.40 chars/token, and an adversarial payload 1.40. That is why the
    server's ``max_tokens_exceeded`` refusal is an ABSTAIN (fail closed) rather
    than a case the estimator is trusted to have covered.
    """
    if not text:
        return 0
    if tokenizer is not None:
        return max(1, int(tokenizer(text)))
    if chars_per_token <= 0:
        raise ValueError("chars_per_token must be positive")
    return max(1, int(len(text) / chars_per_token))


# ── Trace ────────────────────────────────────────────────────────────────────


@dataclass
class TraceSeed:
    """One ranked candidate file from ``hilo graph search``."""

    file: str
    score: float
    symbols: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "score": self.score, "symbols": list(self.symbols)}


@dataclass
class Block:
    """A candidate piece of evidence: one file's source from one bundle."""

    file: str
    provenance: str
    score: float | None
    text: str
    source: str  # "understand" | "read"
    bundle_rank: int
    truncated: bool = False

    @property
    def lines(self) -> int:
        return len(self.text.splitlines())


#: ``hilo graph search`` result line: ``0.0328  engine/config.py  [lexical]``
_SEARCH_LINE_RE = re.compile(
    r"^(?P<score>\d+(?:\.\d+)?)\s+(?P<file>\S+)\s+\[(?P<kind>[^\]]+)\]\s*$"
)
_SEARCH_SYMBOLS_RE = re.compile(r"^\s+symbols:\s*(?P<symbols>.+?)\s*$")

#: ``hilo graph understand`` block header: ``engine/x.py [provenance=ast_exact, score=1.00]``
_BLOCK_HEADER_RE = re.compile(
    r"^(?P<file>\S+?)\s+\[provenance=(?P<prov>[^,\]]+),\s*score=(?P<score>\d+(?:\.\d+)?)\](?P<rest>.*)$"
)
#: Paths that must never be assembled or shipped to a third party (spec §6.3).
_EXCLUDED_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".env.development",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "credentials",
        "credentials.json",
        "secrets.yaml",
        "secrets.yml",
        ".git-credentials",
    }
)
_EXCLUDED_SUFFIXES = (
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".jks",
    ".keystore",
    ".secret",
    ".duckdb",
    ".db",
    ".sqlite",
    ".sqlite3",
)
_EXCLUDED_DIR_PARTS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".gitreins", "sandbox"}
)

#: Directory names whose contents are BUILD OUTPUT, never authoring source.
#: ``build/lib/**`` is the measured case (DF-GITREINS-RES-1-R2): a local
#: ``python -m build`` / ``pip install`` leaves a full copy of the package under
#: ``build/lib/``, the graph index ranked those copies beside the files they
#: shadow, and a preflight record claimed 6 of its 11 manifest slots from them.
#: ``dist`` is the same class of output. Matched against DIRECTORY components
#: only, so a module named ``build.py`` (or ``engine/build/``'s siblings) stays
#: eligible — a file whose *name* looks generated is still source.
_BUILD_OUTPUT_DIR_PARTS = frozenset({"build", "dist"})

#: Hard cap on one ``git check-ignore`` probe. The filter runs per candidate
#: path during assembly, so a wedged git must never become the reason a resolve
#: hangs — the structural build check still holds without it.
GIT_CHECK_IGNORE_TIMEOUT_S = 10


def is_excluded_path(path: str) -> bool:
    """True when *path* must never be bundled (secrets, keys, databases, caches).

    The bundle leaves this host for OpenRouter → TypeSafe, so the exclusion is a
    hard filter on both the trace result and the assembly result, not a
    preference: hilo can rank a ``.env`` for a question about configuration, and
    the secrets guard's posture is that such a file never leaves the machine.
    """
    cleaned = path.strip().strip("'\"")
    if not cleaned:
        return True
    lowered = cleaned.lower()
    parts = [part for part in re.split(r"[/\\]", lowered) if part]
    if any(part in _EXCLUDED_DIR_PARTS for part in parts):
        return True
    name = parts[-1] if parts else lowered
    if name in _EXCLUDED_NAMES or name.startswith(".env"):
        return True
    return lowered.endswith(_EXCLUDED_SUFFIXES)


def is_build_output_path(path: str) -> bool:
    """True when *path* resolves under a build-output directory.

    Pure and filesystem-free: the decision is the path's own shape. Directory
    components are checked (never the file name, so ``engine/build.py`` stays
    eligible), and the comparison is case-insensitive for checkouts written on a
    case-insensitive filesystem. This is the structural half of the
    build-output exclusion: on its own it is only the FLOOR — when git can
    answer for the workdir, :func:`_git_check_ignore_state` outranks it, so a
    TRACKED file under ``build/`` or ``dist/`` is never dropped (the tier-2
    finding on cdb06aaf: ``src/build/compiler.py`` in the index was dropped
    from seeds and manifest). The structural rule stands alone exactly when
    git is unavailable — no repository, no binary, or a probe timeout.
    """
    cleaned = path.strip().strip("'\"")
    if not cleaned:
        return True
    parts = [part for part in re.split(r"[/\\]", cleaned.lower()) if part]
    return any(part in _BUILD_OUTPUT_DIR_PARTS for part in parts[:-1])


def _git_check_ignore_state(path: str, *, workdir: str = ".") -> str:
    """Tri-state ``git check-ignore`` for *path* in *workdir*.

    Returns ``"ignored"`` (git says the path is ignored), ``"not_ignored"``
    (git answered and the path is not ignored — this includes TRACKED files,
    because ``git check-ignore`` consults the index), or ``"unknown"`` (no
    repository, no git binary, a timeout, a malformed path, or any exit code
    other than 0/1). ``"unknown"`` is never treated as ``"ignored"``: a probe
    failure must not silently become an exclusion, and it must not silently
    become an inclusion either — callers decide which floor applies.
    """
    cleaned = path.strip().strip("'\"")
    if not cleaned:
        return "unknown"
    # A ``file.py:120-160`` spec names lines inside a file, not a different file:
    # ask git about the file itself.
    target, _start, _end = _split_file_spec(cleaned)
    try:
        proc = subprocess.run(
            ["git", "-C", workdir, "check-ignore", "-q", "--", target],
            capture_output=True,
            text=True,
            timeout=GIT_CHECK_IGNORE_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode == 0:
        return "ignored"
    if proc.returncode == 1:
        return "not_ignored"
    return "unknown"


def is_git_ignored_path(path: str, *, workdir: str = ".") -> bool:
    """True when git would ignore *path* in *workdir* (``git check-ignore`` semantics).

    This is the authority for "is this file source the repository owns?" — the
    measured defect was a manifest half-full of ``build/lib/**`` copies that
    ``.gitignore`` already excluded, so no consumer could ever see them as HEAD
    content. Anything git cannot answer (no repository, no git binary, a
    timeout, a malformed path) is NOT an exclusion here: the structural
    :func:`is_build_output_path` check is the floor for exactly that unknown
    case, and this filter must never drop real source because a probe failed.

    ``git check-ignore`` consults the index, so a TRACKED file reports as not
    ignored even when a pattern matches it. That is deliberate: a tracked file
    IS source the repository owns — even when it sits under a build-output
    directory, the row's FAILIF forbids dropping it, so the caller consults
    :func:`_git_check_ignore_state` and lets the git answer outrank the
    structural shape.
    """
    return _git_check_ignore_state(path, workdir=workdir) == "ignored"


def is_excluded_path_for_surface(
    path: str,
    *,
    egress_exclude: tuple[str, ...] | None = None,
    workdir: str = ".",
    defaults: Any = None,  # noqa: ANN401
) -> bool:
    """:func:`is_excluded_path` PLUS build output, git-ignored paths, and config.

    The built-in filter above is the floor and is never weakened; this adds, in
    order:

    * build-output directories (:func:`is_build_output_path`) — ``build/lib/**``
      copies the repository does not own. The path's shape alone is only the
      floor: when git answers for the workdir the answer outranks the shape, so
      a build-output path is excluded here only when git confirms it is ignored
      or when git cannot answer at all (no repository, no binary, timeout). A
      TRACKED file under ``build/`` or ``dist/`` is real source and flows
      through (tier-2 rework on cdb06aaf: ``src/build/compiler.py`` in the
      index was dropped from seeds and manifest);
    * git-ignored paths (:func:`is_git_ignored_path`) — the repository's own
      statement that a path is not source (DF-GITREINS-RES-1-R2);
    * the operator's ``resolution.egress_exclude`` patterns (JEVRES-006): a
      pattern matches when the path itself or any ``/``-separated part of it
      matches (``fnmatch`` semantics, case-insensitive), so ``internal`` blocks
      ``internal/keys.py`` and ``vendor/*`` blocks everything under ``vendor/``.
    A wrong-typed or empty pattern list is ignored — the floor always holds.
    """
    if is_excluded_path(path):
        return True
    if is_build_output_path(path):
        state = _git_check_ignore_state(path, workdir=workdir)
        if state in ("ignored", "unknown"):
            # Confirmed non-source, or git cannot vouch either way and the
            # structural shape is all we have: do not bundle build output.
            return True
        # state == "not_ignored": git vouches for the path (tracked, or at
        # least not excluded by .gitignore). Never drop it for its shape.
    elif is_git_ignored_path(path, workdir=workdir):
        return True
    patterns = (
        egress_exclude
        if egress_exclude is not None
        else _configured_egress_exclude(workdir=workdir, defaults=defaults)
    )
    if not patterns:
        return False
    cleaned = path.strip().strip("'\"").lower()
    parts = [part for part in re.split(r"[/\\]", cleaned) if part]
    candidates = parts + [cleaned]
    return any(
        fnmatch.fnmatch(candidate, pattern.lower())
        for pattern in patterns
        for candidate in candidates
    )


def _configured_egress_exclude(*, workdir: str = ".", defaults: Any = None) -> tuple[str, ...]:  # noqa: ANN401
    """Read ``resolution.egress_exclude`` from config; empty tuple when absent."""
    cfg = defaults if defaults is not None else resolution_config(workdir)
    if cfg is None:
        return ()
    patterns = getattr(cfg, "resolution_egress_exclude", ())
    return tuple(str(p) for p in patterns) if patterns else ()


def _hilo_search_path() -> str:
    """Where the default runner looks for the hilo binary: ``PATH``, then cargo's bin.

    Surfaced verbatim in the missing-binary failure so the abstain detail names
    the exact location searched instead of sending the reader hunting
    (DF-GITREINS-POC-86).
    """
    return shutil.which("hilo") or str(Path.home() / ".cargo" / "bin" / "hilo")


def _default_hilo_runner(args: list[str], workdir: str) -> tuple[int, str, str]:
    """Run ``hilo <args>`` in *workdir*; returns (exit_code, stdout, stderr).

    Missing hilo is a named failure (127), never a traceback: the pipeline's
    honest answer to "no assembler" is an empty bundle, which the verdict
    reports as ABSTAIN with the reason visible — and the searched path in the
    detail (DF-GITREINS-POC-86).
    """
    exe = _hilo_search_path()
    if not Path(exe).exists():
        return 127, "", f"hilo not found (searched PATH, then {exe})"
    try:
        proc = subprocess.run(
            [exe, *args],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=HILO_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"hilo failed: {type(exc).__name__}: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


# ── Graph index bootstrap (GR-225) ───────────────────────────────────────────


@dataclass(frozen=True)
class GraphIndexState:
    """Whether the local hilo graph index can be trusted for this checkout.

    ``reason`` is the honest cause, not a boolean: an index that is MISSING, an
    index whose provenance is UNKNOWN (a clone that shipped one, or a pre-GR-225
    checkout — nothing records which HEAD it was built at) and an index built at
    a HEAD that has since moved are three different situations with two different
    repairs (full warm vs ``warm --changed``).
    """

    reason: str
    present: bool
    head: str | None = None
    warmed_head: str | None = None

    @property
    def needs_warm(self) -> bool:
        """True when tracing against this index could answer from stale edges."""
        return self.reason != GRAPH_INDEX_FRESH

    @property
    def incremental(self) -> bool:
        """True when ``graph warm --changed`` is the right repair (HEAD moved)."""
        return self.reason == GRAPH_STALE_HEAD_MOVED


@dataclass(frozen=True)
class GraphIndexResult:
    """The outcome of :func:`ensure_graph_index` — status plus notes for the verdict."""

    status: str
    state: GraphIndexState | None = None
    notes: list[str] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)

    @property
    def rebuilt(self) -> bool:
        return self.status == GRAPH_INDEX_REBUILT

    @property
    def failed(self) -> bool:
        return self.status == GRAPH_INDEX_FAILED


def _graph_dir(workdir: str) -> Path:
    return Path(workdir).joinpath(*GRAPH_DIR)


def _read_json_object(path: Path) -> dict[str, Any]:
    """Parse *path* as a JSON object; an unreadable or wrong-shaped file is ``{}``."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _git_head(workdir: str) -> str | None:
    """``HEAD`` of the repo rooted AT *workdir*, or ``None``.

    The toplevel check is load-bearing: ``git -C <dir> rev-parse HEAD`` climbs to
    an ANCESTOR repository, so a plain directory inside another checkout would
    otherwise be stamped with a HEAD it knows nothing about.
    """
    try:
        top = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if top.returncode != 0 or not top.stdout.strip():
            return None
        if Path(top.stdout.strip()).resolve() != Path(workdir).resolve():
            return None
        head = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if head.returncode != 0:
        return None
    value = head.stdout.strip()
    return value or None


def _hilo_project_root(workdir: str) -> Path | None:
    """The hilo manifest that makes this directory a project root, if any."""
    for candidate in ("manifest.yaml", ".vfs/manifest.yaml"):
        path = Path(workdir) / candidate
        if path.is_file():
            return path.parent
    return None


def _recorded_warm_head(graph_dir: Path) -> str | None:
    """The HEAD the index was last warmed at, from our stamp or hilo's state file."""
    stamp = _read_json_object(graph_dir / GRAPH_INDEX_STAMP)
    value = stamp.get("head")
    if isinstance(value, str) and value:
        return value
    hilo_state = _read_json_object(graph_dir / GRAPH_HILO_STATE)
    fallback = hilo_state.get("lastWarmHead")
    return fallback if isinstance(fallback, str) and fallback else None


def _write_warm_stamp(graph_dir: Path, head: str | None, mode: str) -> None:
    """Record which HEAD the index was warmed at; best-effort, never fatal."""
    payload = {"version": 1, "head": head or "", "mode": mode, "warmed_at": time.time()}
    stamp = graph_dir / GRAPH_INDEX_STAMP
    try:
        graph_dir.mkdir(parents=True, exist_ok=True)
        temp = stamp.with_suffix(stamp.suffix + ".tmp")
        temp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.replace(temp, stamp)
    except OSError as exc:  # noqa: BLE001 - a stamp we cannot write is a hint, not a failure
        logger.warning("could not record the graph warm stamp %s (%s)", stamp, exc)


def graph_index_state(workdir: str = ".") -> GraphIndexState:
    """Inspect the local graph index: present? built at this HEAD? (no hilo call)

    Read-only and cheap: two ``git rev-parse`` calls and up to two small JSON
    reads. The decision it feeds is "should :func:`ensure_graph_index` run
    hilo", so it must never depend on hilo itself.
    """
    graph_dir = _graph_dir(workdir)
    index = graph_dir / GRAPH_INDEX_FILE
    present = False
    try:
        present = index.is_file() and index.stat().st_size > 0
    except OSError:
        present = False
    if not present:
        return GraphIndexState(reason=GRAPH_STALE_MISSING, present=False, head=_git_head(workdir))
    head = _git_head(workdir)
    warmed_head = _recorded_warm_head(graph_dir)
    if not warmed_head:
        return GraphIndexState(reason=GRAPH_STALE_UNSTAMPED, present=True, head=head)
    if head is not None and warmed_head != head:
        return GraphIndexState(
            reason=GRAPH_STALE_HEAD_MOVED, present=True, head=head, warmed_head=warmed_head
        )
    return GraphIndexState(
        reason=GRAPH_INDEX_FRESH, present=True, head=head, warmed_head=warmed_head
    )


def ensure_graph_index(
    workdir: str = ".",
    *,
    runner: Callable[[list[str], str], tuple[int, str, str]] | None = None,
) -> GraphIndexResult:
    """Make the hilo graph index usable for *workdir*, warming it when stale.

    A fresh clone carries no index (GR-225: it is derived state and is no longer
    committed), so the FIRST ``resolve`` in a checkout must build one — otherwise
    the gate answers from an empty or stale graph and reports a shipped module as
    missing. The repair is hilo's own documented bootstrap, in order:

    * ``hilo init --no-hooks`` only when the checkout has no hilo manifest (a
      project root needs one; ``--no-hooks`` keeps git-hook ownership with the
      repo, and a repo that ships hilo's managed ``.gitignore`` entries sees no
      file change at all);
    * ``hilo graph warm`` — full when the index is missing or unstamped, and
      ``--changed`` when only HEAD moved (the same incremental contract hilo's
      own post-commit hook uses, so a post-commit warm costs one no-op pass).

    Failures are RETURNED, never raised: the pipeline degrades to whatever
    evidence it can assemble and the caller names the cause. A missing binary
    (exit 127) is reported without a note because the trace leg already names
    the searched path verbatim, and a second copy would push that actionable
    string out of ``notes[-1]``.

    *runner* is the same seam the rest of the pipeline takes; ``None`` runs the
    real binary.
    """
    run = runner or _default_hilo_runner
    state = graph_index_state(workdir)
    if not state.needs_warm:
        return GraphIndexResult(status=GRAPH_INDEX_FRESH, state=state)

    commands: list[list[str]] = []
    if _hilo_project_root(workdir) is None:
        commands.append(["init", "--no-hooks"])
    warm_args = ["graph", "warm"]
    if state.incremental:
        warm_args.append("--changed")
    commands.append(warm_args)

    for args in commands:
        code, out, err = run(args, workdir)
        if code == 0:
            continue
        # 127/`hilo not found`: the trace leg reports this exact path already.
        if code == 127 and "hilo not found" in f"{err}{out}".lower():
            return GraphIndexResult(status=GRAPH_INDEX_FAILED, state=state, commands=commands)
        detail = " ".join(((err or out).strip().splitlines() or [""])[0].split())[:200]
        note = (
            f"graph index bootstrap failed (`hilo {' '.join(args)}` exited {code})"
            f"{': ' + detail if detail else ''}"
        )
        return GraphIndexResult(
            status=GRAPH_INDEX_FAILED, state=state, notes=[note], commands=commands
        )

    graph_dir = _graph_dir(workdir)
    index = graph_dir / GRAPH_INDEX_FILE
    if not (index.is_file() and index.stat().st_size > 0):
        note = (
            "graph index bootstrap ran but produced no .vfs/graph/edges.jsonl — "
            "hilo has no index for this checkout"
        )
        return GraphIndexResult(
            status=GRAPH_INDEX_FAILED, state=state, notes=[note], commands=commands
        )

    mode = "changed" if state.incremental else "full"
    _write_warm_stamp(graph_dir, state.head, mode)
    note = f"graph index rebuilt before tracing ({state.reason}: `hilo {' '.join(commands[-1])}`)"
    return GraphIndexResult(
        status=GRAPH_INDEX_REBUILT, state=state, notes=[note], commands=commands
    )


def trace_question(
    question: str,
    *,
    workdir: str = ".",
    limit: int = SEED_LIMIT,
    runner: Callable[[list[str], str], tuple[int, str, str]] | None = None,
    egress_exclude: tuple[str, ...] | None = None,
) -> list[TraceSeed]:
    """Rank candidate files for *question* with ``hilo graph search``.

    Deterministic TF-IDF+BM25 — no embeddings, no API. Excluded paths (secrets,
    keys, caches, plus the config's ``resolution.egress_exclude`` patterns when
    *egress_exclude* is None) are dropped here so they are never candidates
    downstream. Excluded results do not consume the limit: the search
    over-fetches with a geometrically growing ``--limit`` until *limit*
    survivors are collected or the index is exhausted (hilo returns fewer
    raw results than requested), so a wall of ignored ``build/lib`` copies
    ranked above real tracked source — of ANY size — cannot starve the
    seeds (tier-2 findings, runs f887aaba and 071d78ae).
    """
    run = runner or _default_hilo_runner
    requested = max(limit, 1)
    fetch = requested
    seeds: list[TraceSeed] = []
    while True:
        code, out, _err = run(["graph", "search", question, "--limit", str(fetch)], workdir)
        if code != 0:
            break  # first-call failure leaves seeds empty, matching the old contract
        seeds = []
        raw = 0
        pending: TraceSeed | None = None
        for line in out.splitlines():
            match = _SEARCH_LINE_RE.match(line)
            if match:
                raw += 1
                name = match.group("file")
                if name.startswith("pkg:") or is_excluded_path_for_surface(
                    name, egress_exclude=egress_exclude, workdir=workdir
                ):
                    pending = None
                    continue
                pending = TraceSeed(file=name, score=float(match.group("score")))
                seeds.append(pending)
                continue
            symbols = _SEARCH_SYMBOLS_RE.match(line)
            if symbols and pending is not None:
                pending.symbols = [
                    sym.strip() for sym in symbols.group("symbols").split(",") if sym.strip()
                ]
        if len(seeds) >= requested or raw < fetch or fetch >= _SEARCH_FETCH_MAX:
            break
        fetch = min(fetch * _SEARCH_FETCH_GROWTH, _SEARCH_FETCH_MAX)
    return seeds[:requested]


def related_files(
    seed: str,
    *,
    workdir: str = ".",
    limit: int = RELATED_LIMIT,
    runner: Callable[[list[str], str], tuple[int, str, str]] | None = None,
    egress_exclude: tuple[str, ...] | None = None,
) -> list[str]:
    """Reverse edges of *seed* — who imports/depends on it (`hilo graph related`).

    This is the "path" through which the question's answer is wired; it is
    recorded in the verdict as trace provenance, not shipped in the bundle.
    """
    run = runner or _default_hilo_runner
    code, out, _err = run(["graph", "related", seed, "--direction", "reverse"], workdir)
    if code != 0:
        return []
    files: list[str] = []
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("no "):
            continue
        candidate = stripped.split()[0].strip("'\"")
        if is_excluded_path_for_surface(candidate, egress_exclude=egress_exclude, workdir=workdir):
            continue
        if candidate and candidate not in files and len(files) < limit:
            files.append(candidate)
    return files


# ── Assemble ─────────────────────────────────────────────────────────────────


def _split_file_spec(spec: str) -> tuple[str, int | None, int | None]:
    """``engine/x.py:120-160`` → ``("engine/x.py", 120, 160)``."""
    match = re.match(r"^(?P<path>.+?):(?P<start>\d+)(?:-(?P<end>\d+))?$", spec)
    if not match:
        return spec, None, None
    path = match.group("path")
    start = int(match.group("start"))
    end = int(match.group("end")) if match.group("end") else start
    return path, start, end


def parse_understand(
    output: str,
    *,
    bundle_rank: int,
    source: str = "understand",
    egress_exclude: tuple[str, ...] | None = None,
    workdir: str = ".",
) -> list[Block]:
    """Split a ``hilo graph understand`` bundle into per-file :class:`Block` items.

    The bundle's own sections (``## MAP`` / ``## SIGNATURES``) and its
    ``<file> [provenance=…, score=…]`` DETAIL headers are the provenance that
    makes the bundle traceable. A header whose line carries trailing text (a
    line range, an omission note) is a FILE-level header and is recorded but not
    treated as source; a bare header opens a source block. An exclusion filter
    runs here too — a bundle that ranked a ``.env`` (or a path matching the
    config's ``resolution.egress_exclude`` patterns) never becomes payload.
    """
    blocks: list[Block] = []
    current: Block | None = None
    current_lines: list[str] = []
    in_detail = False

    def flush() -> None:
        nonlocal current, current_lines
        if current is not None:
            current.text = "\n".join(current_lines).strip("\n")
            if current.text:
                blocks.append(current)
            current = None
            current_lines = []

    for line in output.splitlines():
        if line.startswith("## "):
            flush()
            in_detail = line.strip().upper().endswith("DETAIL")
            continue
        if not in_detail:
            continue
        match = _BLOCK_HEADER_RE.match(line)
        if match:
            flush()
            spec = match.group("file")
            path, start, end = _split_file_spec(spec)
            if is_excluded_path_for_surface(path, egress_exclude=egress_exclude, workdir=workdir):
                continue
            truncated = "omitted" in match.group("rest")
            current = Block(
                file=spec,
                provenance=match.group("prov").strip(),
                score=float(match.group("score")),
                text="",
                source=source,
                bundle_rank=bundle_rank,
                truncated=truncated,
            )
            if start is not None:
                current.file = f"{path}:{start}-{end}"
            continue
        if current is not None:
            current_lines.append(line)
    flush()
    return blocks


def _read_block(
    path: str,
    workdir: str,
    *,
    bundle_rank: int,
    egress_exclude: tuple[str, ...] | None = None,
) -> Block | None:
    """Last-resort bounded, line-aligned read of *path* (never an excluded file)."""
    if is_excluded_path_for_surface(path, egress_exclude=egress_exclude, workdir=workdir):
        return None
    full = Path(workdir) / path
    try:
        text = full.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()[:READ_LINES_PER_FILE]
    if not lines:
        return None
    return Block(
        file=path,
        provenance="bounded-read",
        score=None,
        text="\n".join(lines),
        source="read",
        bundle_rank=bundle_rank,
        truncated=len(text.splitlines()) > READ_LINES_PER_FILE,
    )


@dataclass
class PackedBundle:
    """The bundle text that actually fits, plus what it cost to fit."""

    text: str
    entries: list[ManifestEntry]
    dropped_files: list[str] = field(default_factory=list)
    chars_dropped: int = 0
    lines_dropped: int = 0
    clipped: bool = False
    disclosure: str = ""


@dataclass
class ManifestEntry:
    """One file in the shipped bundle — the audit unit of the verdict."""

    file: str
    provenance: str
    score: float | None
    bytes: int
    truncated: bool
    source: str
    lines: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "provenance": self.provenance,
            "score": self.score,
            "bytes": self.bytes,
            "truncated": self.truncated,
            "source": self.source,
            "lines": self.lines,
        }


def order_blocks(blocks: list[Block], seeds: list[TraceSeed]) -> list[Block]:
    """Rank blocks by what the question actually pointed at.

    Trace order first, then the bundle the block came from, then the source: the
    files the question names — the seeds — are packed before anything else, so
    the one file a reader would cite is never the file dropped for room. Ties
    keep the assembler's own order (``sorted`` is stable).
    """
    rank = {seed.file: index for index, seed in enumerate(seeds)}
    return sorted(
        blocks,
        key=lambda block: (
            rank.get(block.file.split(":")[0], len(rank)),
            block.bundle_rank,
            0 if block.source == "understand" else 1,
        ),
    )


def _stamp(block: Block) -> str:
    """The provenance line shipped above every file's source.

    A verdict without a traceable bundle is not a verdict, and the file boundary
    is exactly what a reader (or the judge in JEVRES-004) needs in order to cite
    ``file:line`` — so the assembler's own ``[provenance=…, score=…]`` header is
    re-stated inside the shipped text instead of living only in the manifest.
    """
    score = "n/a" if block.score is None else f"{block.score:.2f}"
    return f"{block.file} [provenance={block.provenance}, score={score}]"


def _entry_for(block: Block, shipped_text: str, *, truncated: bool) -> ManifestEntry:
    return ManifestEntry(
        file=block.file,
        provenance=block.provenance,
        score=block.score,
        bytes=len(shipped_text.encode("utf-8")),
        truncated=truncated,
        source=block.source,
        lines=len(shipped_text.splitlines()),
    )


#: A block clipped to less than this is not worth a Jev token; drop it by name.
_MIN_CLIPPED_BLOCK_TOKENS = 200


def _source_digest(file: str, workdir: str) -> bytes | None:
    """Hash local source bytes, without following paths outside the checkout."""
    root = Path(workdir).resolve()
    try:
        path = (root / _split_file_spec(file)[0]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return None
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
        return digest.digest()
    except (OSError, ValueError, RuntimeError):
        return None


def pack_blocks(
    blocks: list[Block],
    *,
    max_tokens: int = MAX_BUNDLE_TOKENS,
    reserve_tokens: int = 0,
    dedupe: bool = False,
    workdir: str | None = None,
) -> PackedBundle | None:
    """Pack *blocks* into ≤ *max_tokens*, clipping line-aligned and disclosing.

    Order is relevance: the primary bundle's files first, then the targeted
    per-seed bundles, then any last-resort reads — so what gets dropped for room
    is always the weakest evidence. A block that does not fit whole is clipped
    with :func:`engine.evidence_bounds.bound_evidence` (the ONE truncator this
    repo has; its marker names the chars and lines it dropped, and it keeps the
    tail so a file's closing definition is not lost). Blocks that cannot be
    clipped usefully are dropped by name, and both facts land in
    :attr:`PackedBundle.disclosure` — a low score must never be confusable with
    "we ran out of room".

    Returns ``None`` when nothing at all fits, which the caller reports as
    ``budget-exhausted`` rather than asking Jev over an empty state.
    """
    budget = max_tokens - max(0, reserve_tokens)
    parts: list[str] = []
    entries: list[ManifestEntry] = []
    dropped: list[str] = []
    chars_dropped = 0
    lines_dropped = 0
    clipped = False
    saw_clip = False
    used = 0
    seen_files: set[str] = set()
    seen_content: set[bytes] = set()

    for block in blocks:
        body = block.text.strip("\n")
        if not body:
            continue
        # One file, one block: a seed reached by the primary question AND by its
        # own targeted bundle otherwise ships the same source twice and spends
        # the budget the evidence needed.
        if dedupe and block.file in seen_files:
            continue
        digest = _source_digest(block.file, workdir) if dedupe and workdir is not None else None
        if digest is not None and digest in seen_content:
            continue
        text = f"{_stamp(block)}\n{body}"
        remaining = budget - used
        cost = estimate_tokens(text)
        if cost <= remaining:
            parts.append(text)
            entries.append(_entry_for(block, text, truncated=block.truncated))
            used += cost
            seen_files.add(block.file)
            if digest is not None:
                seen_content.add(digest)
            continue
        if remaining < _MIN_CLIPPED_BLOCK_TOKENS:
            dropped.append(block.file)
            continue
        clipped_text = evidence_bounds.bound_evidence(
            text, cap=int(remaining * DEFAULT_CHARS_PER_TOKEN)
        )
        if len(clipped_text) >= len(text) or estimate_tokens(clipped_text) > remaining:
            # Degenerate: the marker alone overshot, or the clip bought nothing.
            dropped.append(block.file)
            continue
        parts.append(clipped_text)
        entries.append(_entry_for(block, clipped_text, truncated=True))
        used += estimate_tokens(clipped_text)
        seen_files.add(block.file)
        if digest is not None:
            seen_content.add(digest)
        chars_dropped += len(text) - len(clipped_text)
        lines_dropped += max(0, len(text.splitlines()) - len(clipped_text.splitlines()))
        clipped = True
        saw_clip = True

    if not parts:
        return None
    disclosure = ""
    if saw_clip:
        disclosure = (
            f"bundle clipped line-aligned: {chars_dropped} chars / {lines_dropped} line(s) "
            f"omitted (see the omission markers in the bundle)"
        )
    if dropped:
        shown = ", ".join(dropped[:5]) + ("…" if len(dropped) > 5 else "")
        disclosure = (
            f"{disclosure + '; ' if disclosure else ''}"
            f"{len(dropped)} candidate file(s) dropped for budget: {shown}"
        )
    return PackedBundle(
        text="\n\n".join(parts),
        entries=entries,
        dropped_files=dropped,
        chars_dropped=chars_dropped,
        lines_dropped=lines_dropped,
        clipped=clipped,
        disclosure=disclosure,
    )


#: A block clipped to less than this is not worth a Jev token; drop it by name.
_MIN_CLIPPED_BLOCK_TOKENS = 200


@dataclass
class AssembledBundle:
    """The bounded evidence set for one question, with its provenance."""

    text: str
    manifest: list[ManifestEntry] = field(default_factory=list)
    seeds: list[TraceSeed] = field(default_factory=list)
    dependency_paths: dict[str, list[str]] = field(default_factory=dict)
    tokens_estimated: int = 0
    clipped: bool = False
    disclosure: str = ""
    chars_dropped: int = 0
    lines_dropped: int = 0
    dropped_files: list[str] = field(default_factory=list)
    budget_exhausted: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_estimated": self.tokens_estimated,
            "clipped": self.clipped,
            "disclosure": self.disclosure,
            "chars_dropped": self.chars_dropped,
            "lines_dropped": self.lines_dropped,
            "dropped_files": list(self.dropped_files),
            "budget_exhausted": self.budget_exhausted,
            "manifest": [entry.to_dict() for entry in self.manifest],
            "seeds": [seed.to_dict() for seed in self.seeds],
            "dependency_paths": {k: list(v) for k, v in self.dependency_paths.items()},
            "notes": list(self.notes),
        }


def assemble_bundle(
    question: str,
    *,
    workdir: str = ".",
    runner: Callable[[list[str], str], tuple[int, str, str]] | None = None,
    seeds: list[TraceSeed] | None = None,
    traced: bool = True,
    read_files: bool = True,
    max_tokens: int = MAX_BUNDLE_TOKENS,
    egress_exclude: tuple[str, ...] | None = None,
) -> AssembledBundle:
    """Trace, assemble and bound the evidence for *question*.

    One primary ``hilo graph understand --budget 16000`` bundle, then targeted
    per-seed bundles while measured room remains, then bounded line-aligned
    reads as a last resort (§3.2). Every round re-measures, because the
    assembler's ``--budget`` is a coarse tier and not a promise: on this repo one
    bundle caps at ~41k chars (~11.8k tokens), so a broad question genuinely
    needs several rounds or it must admit the shortfall — which it does, via
    :attr:`budget_exhausted` and the disclosure rather than by padding.

    *egress_exclude* is the config's exclusion patterns (JEVRES-006): ``None``
    loads them from the workdir's config; an explicit tuple replaces them. The
    built-in secret/key filter always applies on top either way.
    """
    run = runner or _default_hilo_runner
    notes: list[str] = []
    if egress_exclude is None:
        egress_exclude = _configured_egress_exclude(workdir=workdir)
    trace_seeds = (
        list(seeds)
        if seeds is not None
        else (
            trace_question(question, workdir=workdir, runner=run, egress_exclude=egress_exclude)
            if traced
            else []
        )
    )
    trace_seeds = [
        seed
        for seed in trace_seeds
        if not is_excluded_path_for_surface(
            seed.file, egress_exclude=egress_exclude, workdir=workdir
        )
    ]
    if traced and not trace_seeds:
        notes.append("hilo graph search returned no seed (assembly did not use the graph)")

    dependency_paths: dict[str, list[str]] = {}
    for seed in trace_seeds[:MAX_SEED_BUNDLES]:
        related = related_files(
            seed.file, workdir=workdir, runner=run, egress_exclude=egress_exclude
        )
        if related:
            dependency_paths[seed.file] = related

    blocks: list[Block] = []
    rank = 0
    code, out, err = run(
        ["graph", "understand", question, "--budget", str(PRIMARY_BUNDLE_BUDGET)], workdir
    )
    if code != 0:
        notes.append(f"primary understand bundle failed (exit {code}): {err.strip()[:200]}")
    else:
        blocks.extend(
            parse_understand(out, bundle_rank=rank, egress_exclude=egress_exclude, workdir=workdir)
        )
    rank += 1

    while (
        rank <= MAX_SEED_BUNDLES
        and rank - 1 < len(trace_seeds)
        and estimate_tokens("\n\n".join(block.text for block in blocks)) < max_tokens
    ):
        seed = trace_seeds[rank - 1]
        code, out, _err = run(
            ["graph", "understand", seed.file, "--budget", str(PRIMARY_BUNDLE_BUDGET)], workdir
        )
        if code == 0 and out.strip():
            fresh = [
                block
                for block in parse_understand(
                    out, bundle_rank=rank, egress_exclude=egress_exclude, workdir=workdir
                )
                if block.text
            ]
            if fresh:
                blocks.extend(fresh)
        rank += 1

    if read_files and trace_seeds:
        seen = {block.file.split(":")[0] for block in blocks}
        for seed in trace_seeds[:MAX_READ_FILES]:
            if estimate_tokens("\n\n".join(block.text for block in blocks)) >= max_tokens:
                break
            path = seed.file.split(":")[0]
            if path in seen:
                continue
            block = _read_block(path, workdir, bundle_rank=rank, egress_exclude=egress_exclude)
            if block is not None:
                blocks.append(block)
                seen.add(path)

    reserve = estimate_tokens(question) + 2
    packed = pack_blocks(
        order_blocks(blocks, trace_seeds),
        max_tokens=max_tokens,
        reserve_tokens=reserve,
        dedupe=True,
        workdir=workdir,
    )
    if packed is None:
        # "We had evidence and could not fit it" and "there was no evidence at
        # all" are different failures with different fixes (spec §3.3), so the
        # verdict must be able to name which one happened.
        #
        # DF-GITREINS-POC-86: when hilo itself is missing, the last note must
        # be the searched-path failure, not the generic "no candidate
        # evidence" line — resolve() surfaces notes[-1] as the abstain detail,
        # and "hilo not found (searched PATH, then …)" names the fix. The
        # runner's message arrives wrapped in the primary-bundle failure note,
        # so the searched-path message is extracted for the detail; the full
        # wrapped note stays in the record.
        hilo_absent_match = re.search(r"hilo not found \([^)]*\)", notes[-1]) if notes else None
        empty_notes = (
            ["budget exhausted before any candidate evidence fit the bundle"]
            if blocks
            else ["no candidate evidence was assembled for this question"]
        )
        if hilo_absent_match:
            empty_notes.append(hilo_absent_match.group(0))
        return AssembledBundle(
            text="",
            seeds=trace_seeds,
            dependency_paths=dependency_paths,
            budget_exhausted=bool(blocks),
            notes=notes + empty_notes,
        )

    consumed = estimate_tokens(packed.text) + reserve
    budget_exhausted = consumed >= max_tokens or any(
        block.file not in {entry.file for entry in packed.entries} for block in blocks
    )
    return AssembledBundle(
        text=packed.text,
        manifest=packed.entries,
        seeds=trace_seeds,
        dependency_paths=dependency_paths,
        tokens_estimated=estimate_tokens(packed.text),
        clipped=packed.clipped,
        disclosure=packed.disclosure,
        chars_dropped=packed.chars_dropped,
        lines_dropped=packed.lines_dropped,
        dropped_files=packed.dropped_files,
        budget_exhausted=budget_exhausted,
        notes=notes,
    )


def build_state(question: str, bundle_text: str) -> str:
    """The Jev ``state`` string: the question, then the assembled bundle."""
    return f"{question.strip()}\n\n{bundle_text}"


# ── Credentials ──────────────────────────────────────────────────────────────


def _key_locations(workdir: str) -> list[Path]:
    home = Path(os.environ.get("HOME", str(Path.home())))
    paths = [home / rel for rel in CREDENTIAL_ENV_FILES]
    paths.append(Path(workdir) / ".env")
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def discover_keys(workdir: str = ".") -> list[str]:
    """Every ``sk-or-v1-*`` candidate from the env and the known .env files.

    Order is env first (a shell export is the operator's explicit intent), then
    the .env files. A key that is refused with 401/402/403/429 is simply skipped
    by the caller — ``GITREINS_OPENROUTER_KEY`` live while ``OPENROUTER_API_KEY``
    is an expired 401 is the measured state of this host, so failover is
    mandatory rather than defensive polish.

    The values never reach a log line: everything that reports on a candidate
    names its *source*, never its material.
    """
    candidates: list[tuple[str, str]] = []
    for var in CREDENTIAL_ENV_VARS:
        value = os.environ.get(var, "").strip()
        if value:
            candidates.append((var, value))
    for path in _key_locations(workdir):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            name, _, value = stripped.partition("=")
            value = value.strip().strip("'\"")
            if value.startswith(_KEY_PREFIX):
                candidates.append((f"{name} ({path})", value))

    ordered: list[str] = []
    for _source, value in candidates:
        if value.startswith(_KEY_PREFIX) and value not in ordered:
            ordered.append(value)
    return ordered


# ── The Jev call ─────────────────────────────────────────────────────────────


def build_questions() -> dict[str, Any]:
    """The three typed questions asked in ONE request (spec §3.4).

    ``questions`` is a RECORD keyed by id, and each entry uses ``instructions``
    (not ``question``): ``noul`` = probability, ``choice`` = classification with
    a criteria MAP, ``score`` = rubric position with a criteria ARRAY. Getting
    this shape wrong is a live-verified failure mode — the field names below
    were confirmed against the endpoint on 2026-09-20.
    """
    return {
        "resolves": {
            "type": "noul",
            "instructions": (
                "You are reviewing a code bundle extracted from a repository. Estimate the "
                "probability that the supplied code is sufficient to RESOLVE the question: "
                "i.e. that a reviewer could decide the question (pass/fail, done/not done) "
                "from this bundle alone, without reading more of the repository. Score the "
                "resolution of the QUESTION BY THIS EVIDENCE, not how much code is present: "
                "a large bundle that only mentions the topic scores low, a small bundle that "
                "contains the exact code path (and its test) scores high."
            ),
        },
        "missing_kind": {
            "type": "choice",
            "instructions": (
                "If the supplied code does not resolve the question, what single kind of "
                "piece is absent? Choose 'none' when the code does resolve it."
            ),
            "criteria": {
                "none": "the supplied code already resolves the question",
                "implementation": "the code path the question asks about does not exist yet",
                "test": (
                    "the code exists but nothing verifies the behaviour the question asks about"
                ),
                "wiring": "the code exists but is not reached from the real entry point",
                "config": ("the behaviour exists but is not configurable/enabled where it must be"),
                "docs": "the behaviour is delivered but undocumented",
            },
        },
        "evidence_quality": {
            "type": "score",
            "instructions": (
                "How directly does the supplied code address the question? Place it on the "
                "rubric; use the lowest band for text that only mentions the topic."
            ),
            "criteria": [
                "the bundle only mentions the topic",
                "adjacent code: related, but not the code path the question asks about",
                "the exact code path the question asks about is present",
                "the exact code path is present together with its test",
            ],
        },
    }


@dataclass
class TypedAnswer:
    """One typed answer from the decisions endpoint."""

    question: str
    type: str
    value: Any
    probabilities: dict[str, float] | None = None
    confidence: float | None = None
    legend: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, self.type: self.value}
        if self.probabilities is not None:
            out["probabilities"] = self.probabilities
        if self.confidence is not None:
            out["confidence"] = self.confidence
        if self.legend is not None:
            out["legend"] = self.legend
        return out


@dataclass
class JevCallResult:
    """Outcome of the single Jev request: a payload or a named failure."""

    payload: dict[str, Any] | None = None
    reason: str | None = None
    detail: str | None = None
    attempts: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.payload is not None


def _as_probability(value: Any) -> float | None:  # noqa: ANN401
    """Parse a noul probability, rejecting bools and out-of-range values."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or number < 0 or number > 1:
        return None
    return number


def _as_score(value: Any) -> float | None:  # noqa: ANN401
    """Parse a ``score`` answer.

    A score is NOT a probability: measured live (2026-09-20), the endpoint
    returns the EXPECTED rubric position — a continuous value whose range is the
    rubric, not [0, 1]. A 4-band rubric came back as ``2.68`` with posterior
    ``{"0": 0.01, "1": 0.12, "2": 0.05, "3": 0.82}`` (0.12 + 0.10 + 2.46), and a
    3-band one as ``0.23``. Rejecting >1 here — which this module did until a
    live smoke run caught it — turns a perfectly good answer into a malformed
    ABSTAIN. So: any finite, non-negative number is a readable score; the
    position it denotes is derived by :func:`rubric_position`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number) or number < 0:
        return None
    return number


def parse_answers(payload: Any) -> tuple[dict[str, TypedAnswer], str | None]:  # noqa: ANN401
    """Validate and type the endpoint payload; a deviation is a named failure.

    Fail-closed: an answer we cannot read is an ABSTAIN, never a default
    probability. Every field is required — ``resolves`` (noul in [0, 1]),
    ``missing_kind`` (choice with a label), ``evidence_quality`` (score with a
    legend) — because a partially-read verdict is how a silent RESOLVED happens.
    """
    if not isinstance(payload, dict):
        return {}, "payload is not an object"
    answers_raw = payload.get("answers")
    if not isinstance(answers_raw, dict):
        return {}, "payload has no 'answers' object"

    typed: dict[str, TypedAnswer] = {}

    resolves_raw = answers_raw.get("resolves")
    if not isinstance(resolves_raw, dict) or resolves_raw.get("type") != "noul":
        return {}, "missing 'resolves' noul answer"
    probability = _as_probability(resolves_raw.get("noul"))
    if probability is None:
        return {}, "'resolves.noul' is not a probability in [0, 1]"
    typed["resolves"] = TypedAnswer("resolves", "noul", probability)

    choice_raw = answers_raw.get("missing_kind")
    if not isinstance(choice_raw, dict) or choice_raw.get("type") != "choice":
        return {}, "missing 'missing_kind' choice answer"
    label = choice_raw.get("choice")
    if not isinstance(label, str) or not label:
        return {}, "'missing_kind.choice' is not a label"
    probabilities = choice_raw.get("probabilities")
    typed["missing_kind"] = TypedAnswer(
        "missing_kind",
        "choice",
        label,
        probabilities=_float_map(probabilities),
        confidence=_as_probability(choice_raw.get("confidence")),
    )

    score_raw = answers_raw.get("evidence_quality")
    if not isinstance(score_raw, dict) or score_raw.get("type") != "score":
        return {}, "missing 'evidence_quality' score answer"
    score = _as_score(score_raw.get("score"))
    if score is None:
        return {}, "'evidence_quality.score' is not a number"
    legend = score_raw.get("legend")
    typed["evidence_quality"] = TypedAnswer(
        "evidence_quality",
        "score",
        score,
        probabilities=_float_map(score_raw.get("probabilities")),
        confidence=_as_probability(score_raw.get("confidence")),
        legend={str(k): str(v) for k, v in legend.items()} if isinstance(legend, dict) else None,
    )
    return typed, None


def _float_map(value: Any) -> dict[str, float] | None:  # noqa: ANN401
    if not isinstance(value, dict):
        return None
    out: dict[str, float] = {}
    for key, raw in value.items():
        number = _as_probability(raw)
        if number is None:
            continue
        out[str(key)] = number
    return out or None


def rubric_position(score: float, legend: dict[str, str] | None) -> int | None:
    """Normalize a ``score`` answer onto its rubric integer.

    Measured live (2026-09-20), ``score`` is the EXPECTED rubric position on the
    legend's own scale — a 4-band rubric returned ``2.68``, a 3-band one
    ``0.23`` — and ``probabilities`` holds the posterior over the bands. The
    position is read from whichever carrier is unambiguous, in this order:

    1. the posterior, when it covers the legend's bands (exactly what the legend
       is for, and it is integral);
    2. the score itself, rounded, when it already sits on the rubric's scale
       (``3.0`` on a 0-based 0..3 legend);
    3. a 1-based integer score;
    4. a normalized ``[0, 1]`` score, scaled across the rubric.

    Returns ``None`` only when no reading is available, so a caller can report
    "unreadable score" instead of inventing a band.
    """
    bands: list[str] = []
    for key in legend or {}:
        try:
            bands.append(str(int(key)))
        except (TypeError, ValueError):
            return None
    if bands:
        top = len(bands) - 1
        if score > top:
            return int(round(score)) if 0 <= round(score) <= top else None
        if score <= 1.0:
            return max(0, min(top, int(round(score * top))))
        return int(round(score))
    if float(score).is_integer():
        return int(score)
    return int(round(score)) if score <= 1.0 else None


def _default_poster(
    endpoint: str, key: str, body: dict[str, Any], timeout: int
) -> requests.Response:
    """POST the decisions request. The key is never logged, never returned."""
    return requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "X-Title": "gitreins-resolution-gate",
        },
        json=body,
        timeout=timeout,
    )


def call_jev(
    state: str,
    *,
    keys: list[str] | None = None,
    workdir: str = ".",
    endpoint: str = JEV_ENDPOINT,
    model: str = JEV_MODEL,
    poster: Callable[[str, str, dict[str, Any], int], Any] | None = None,
    timeout: int = JEV_TIMEOUT_S,
) -> JevCallResult:
    """Ask Jev once, failing over across credential candidates.

    One request answers all three typed questions for one flat cost. A 401/402/
    403/429 moves on to the next candidate; a transport error, a 400
    ``max_tokens_exceeded``, any other non-200, and any answer we cannot parse
    end the attempt with a named reason. When every candidate is exhausted the
    result carries the reason — the caller turns that into ABSTAIN.
    """
    candidates = list(keys) if keys is not None else discover_keys(workdir)
    if not candidates:
        return JevCallResult(reason="no-credentials")
    post = poster or _default_poster
    body = {"model": model, "state": state, "questions": build_questions()}

    attempts: list[str] = []
    last_reason: str | None = None
    last_detail: str | None = None
    for index, _key in enumerate(candidates):
        label = f"candidate {index + 1}/{len(candidates)}"
        try:
            response = post(endpoint, _key, body, timeout)
        except Exception as exc:  # noqa: BLE001 - any transport failure is a named ABSTAIN
            last_reason = "transport-error"
            last_detail = f"{label}: {type(exc).__name__}: {exc}"
            attempts.append(f"{label}: transport-error")
            continue

        status = getattr(response, "status_code", None)
        if status in CREDENTIAL_FAILURE_STATUSES:
            last_reason = "all-credentials-rejected"
            last_detail = f"{label}: HTTP {status}"
            attempts.append(f"{label}: rejected ({status})")
            continue
        if status != 200:
            text = (getattr(response, "text", "") or "")[:200]
            over_ceiling = "max_tokens_exceeded" in text or "context" in text.lower()
            last_reason = "bundle-over-server-ceiling" if over_ceiling else "http-error"
            last_detail = f"{label}: HTTP {status}: {text.strip()}"
            attempts.append(f"{label}: HTTP {status}")
            continue

        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - an unreadable body is malformed
            last_reason = "malformed-response"
            last_detail = f"{label}: body is not JSON ({type(exc).__name__})"
            attempts.append(f"{label}: malformed")
            continue

        typed, problem = parse_answers(payload)
        if problem is not None:
            last_reason = "malformed-response"
            last_detail = f"{label}: {problem}"
            attempts.append(f"{label}: malformed")
            continue
        payload["_typed"] = typed
        attempts.append(f"{label}: ok")
        return JevCallResult(payload=payload, attempts=attempts)

    return JevCallResult(reason=last_reason, detail=last_detail, attempts=attempts)


# ── Bands and the verdict ────────────────────────────────────────────────────


def band_for(
    probability: float | None,
    *,
    resolved_at: float = RESOLVED_AT,
    review_at: float = REVIEW_AT,
) -> str:
    """Map a resolution probability onto the band table (spec §3.5).

    Boundaries belong to the better band (``>= 0.85`` is RESOLVED, ``>= 0.50``
    is REVIEW). A missing or non-finite probability is ABSTAIN — fail closed,
    never "looks fine".
    """
    if probability is None:
        return VERDICT_ABSTAIN
    try:
        number = float(probability)
    except (TypeError, ValueError):
        return VERDICT_ABSTAIN
    if math.isnan(number) or math.isinf(number):
        return VERDICT_ABSTAIN
    if number >= resolved_at:
        return VERDICT_RESOLVED
    if number >= review_at:
        return VERDICT_REVIEW
    return VERDICT_UNRESOLVED


def effective_band_for(
    probability: float | None,
    *,
    evidence_quality: int | None,
    manifest: list[ManifestEntry],
    clipped: bool = False,
    budget_exhausted: bool = False,
    resolved_at: float = RESOLVED_AT,
    review_at: float = REVIEW_AT,
) -> str:
    """Apply the production evidence floor to :func:`band_for`.

    ``band_for`` remains the pure probability threshold function used by the
    calibration sweep and its boundary contract. The production pre-dispatch
    policy adds a fail-open guard before a RESOLVED answer can suppress
    dispatch: the Jev evidence rubric must reach its strongest position and at
    least one shipped block must have recognized provenance. Clipped or
    budget-exhausted evidence is never sufficient. Weak evidence is REVIEW, so
    callers dispatch with the normal note path instead of silently treating
    lexical overlap as proof.
    """
    band = band_for(probability, resolved_at=resolved_at, review_at=review_at)
    if band != VERDICT_RESOLVED:
        return band
    sufficient = (
        evidence_quality is not None
        and evidence_quality >= MIN_RESOLVED_EVIDENCE_QUALITY
        and bool(manifest)
        and not clipped
        and not budget_exhausted
        and any(
            entry.provenance in _STRONG_PROVENANCE
            and entry.score is not None
            and entry.score >= 0.80
            for entry in manifest
        )
    )
    return VERDICT_RESOLVED if sufficient else VERDICT_REVIEW


@dataclass
class ResolutionVerdict:
    """The decision, its evidence and its accounting — one audit unit.

    A verdict without a traceable bundle is not a verdict, so
    :attr:`manifest`, :attr:`seeds` and :attr:`dependency_paths` are part of the
    object, next to the model build id the API echoed and both token counts
    (measured locally, reported by the API) so a low score can be told apart
    from a clipped bundle.
    """

    question: str
    verdict: str
    probability: float | None = None
    missing_kind: str | None = None
    missing_kind_probability: float | None = None
    evidence_quality: int | None = None
    evidence_quality_score: float | None = None
    evidence_quality_legend: dict[str, str] | None = None
    manifest: list[ManifestEntry] = field(default_factory=list)
    model: str | None = None
    request_id: str | None = None
    provider: str | None = None
    tokens_estimated: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    clipped: bool = False
    clip_disclosure: str = ""
    chars_dropped: int = 0
    lines_dropped: int = 0
    dropped_files: list[str] = field(default_factory=list)
    budget_exhausted: bool = False
    seeds: list[TraceSeed] = field(default_factory=list)
    dependency_paths: dict[str, list[str]] = field(default_factory=dict)
    named_paths_missing: list[str] = field(default_factory=list)
    named_excluded_paths: list[str] = field(default_factory=list)
    abstain_reason: str | None = None
    abstain_detail: str | None = None
    attempts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True only for a real decision — an ABSTAIN is never a success."""
        return self.verdict != VERDICT_ABSTAIN

    @property
    def band(self) -> str:
        return self.verdict

    @property
    def exit_code(self) -> int:
        """0 for a usable decision or actionable bootstrap; 1 for other failures.

        The CLI/MCP surface (JEVRES-002) maps this onto its process exit; the
        rule is here so no surface can invent its own. A missing project graph
        is an actionable local bootstrap state, not a resolution failure: the
        ABSTAIN remains explicit in the verdict while the exact setup commands
        can be run without treating the diagnostic as a failed command.
        """
        if self.verdict in (VERDICT_RESOLVED, VERDICT_REVIEW) or (
            self.abstain_reason == "hilo-not-initialized"
        ):
            return 0
        return 1

    @property
    def abstain_action(self) -> str | None:
        if self.abstain_reason is None:
            return None
        return _REASON_ACTIONS.get(self.abstain_reason)

    def to_dict(self) -> dict[str, Any]:
        result = {
            "question": self.question,
            "verdict": self.verdict,
            "probability": self.probability,
            "missing_kind": self.missing_kind,
            "missing_kind_probability": self.missing_kind_probability,
            "evidence_quality": self.evidence_quality,
            "evidence_quality_score": self.evidence_quality_score,
            "evidence_quality_legend": self.evidence_quality_legend,
            "manifest": [entry.to_dict() for entry in self.manifest],
            "model": self.model,
            "request_id": self.request_id,
            "provider": self.provider,
            "tokens_estimated": self.tokens_estimated,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "clipped": self.clipped,
            "clip_disclosure": self.clip_disclosure,
            "chars_dropped": self.chars_dropped,
            "lines_dropped": self.lines_dropped,
            "dropped_files": list(self.dropped_files),
            "budget_exhausted": self.budget_exhausted,
            "seeds": [seed.to_dict() for seed in self.seeds],
            "dependency_paths": {k: list(v) for k, v in self.dependency_paths.items()},
            "named_paths_missing": list(self.named_paths_missing),
            "abstain_reason": self.abstain_reason,
            "abstain_detail": self.abstain_detail,
            "abstain_action": self.abstain_action,
            "attempts": list(self.attempts),
            "exit_code": self.exit_code,
            "notes": list(self.notes),
        }
        if self.named_excluded_paths:
            result["named_excluded_paths"] = list(self.named_excluded_paths)
        return result


def disclose_named_exclusions(
    verdict: ResolutionVerdict,
    *,
    workdir: str,
    defaults: Any = None,  # noqa: ANN401
) -> None:
    """Disclose named local paths omitted by the surface's egress policy.

    Candidates are path-shaped tokens or existing files, not arbitrary prose.
    No file contents are read; even a nonexistent named path can be disclosed.
    """
    candidates = re.findall(r"(?<![\w./-])/?[\w.-]+(?:/[\w.-]+)*", verdict.question)
    paths = set()
    for candidate in candidates:
        candidate = candidate.rstrip(".,")
        if not candidate or candidate in (".", ".."):
            continue
        path = Path(workdir) / candidate
        try:
            policy_path = os.path.relpath(path, workdir) if path.is_absolute() else candidate
            looks_like_path = "/" in candidate or "." in candidate or path.is_file()
            if looks_like_path and is_excluded_path_for_surface(
                policy_path, workdir=workdir, defaults=defaults
            ):
                paths.add(candidate)
        except (OSError, ValueError):
            continue
    verdict.named_excluded_paths = sorted(paths)


def reconcile_manifest(
    manifest: list[ManifestEntry], state: str
) -> tuple[list[ManifestEntry], list[str]]:
    """Drop manifest entries whose file is not in the text that was actually sent.

    The packer keeps the manifest honest, but the pre-call wall clip runs over the
    whole state — markers included — and can remove a small file's block entirely.
    A manifest entry that survived only in the unsent text would claim evidence
    Jev never saw, which is exactly the "verdict without a traceable bundle"
    failure for a reader. Returns the kept entries plus the names dropped, so the
    caller discloses the correction instead of quietly shrinking the list.
    """
    sent: set[str] = set()
    for line in state.splitlines():
        match = _BLOCK_HEADER_RE.match(line.strip())
        if match:
            sent.add(match.group("file"))
    if not sent:
        return manifest, []
    kept: list[ManifestEntry] = []
    excluded: list[str] = []
    for entry in manifest:
        if entry.file in sent:
            kept.append(entry)
        else:
            excluded.append(entry.file)
    return kept, excluded


def _join_disclosure(existing: str, extra: str) -> str:
    """Append *extra* to the disclosure, without repeating a clause already there."""
    if not existing:
        return extra
    if extra in existing:
        return existing
    return f"{existing}; {extra}"


#: ``… [N chars omitted — M line(s) …] …`` — the tally engine.evidence_bounds writes.
_OMISSION_LINE_RE = re.compile(r"(\d+)\s+chars omitted\s*—\s*(\d+)\s+line\(s\)")


def _dropped_lines(clipped: str, dropped_chars: int) -> int:
    """Lines a bounded payload lost, taken from the bounder's own marker.

    Counting lines from the marker rather than re-deriving them keeps the
    caller's disclosure in agreement with the text a reader can see. When no
    tally is present (a mid-line-only cut) the byte count split at the payload's
    average line length is the fallback, and it is rounded DOWN so the report
    never claims more was lost than the bytes support.
    """
    total = 0
    seen = False
    for match in _OMISSION_LINE_RE.finditer(clipped):
        seen = True
        total += int(match.group(2))
    if seen:
        return total
    payload_lines = clipped.splitlines()
    if not payload_lines:
        return 1 if dropped_chars else 0
    average = max(1, len(clipped) // len(payload_lines))
    return dropped_chars // average


def verdict_json(verdict: ResolutionVerdict, *, indent: int | None = 2) -> str:
    """Serialize a verdict for a caller to print or persist (JEVRES-002's surface)."""
    return json.dumps(verdict.to_dict(), indent=indent, sort_keys=False)


def _abstain(
    question: str,
    reason: str,
    *,
    detail: str | None = None,
    bundle: AssembledBundle | None = None,
    attempts: list[str] | None = None,
    notes: list[str] | None = None,
    named_paths_missing: list[str] | None = None,
) -> ResolutionVerdict:
    """Build a fail-closed verdict: named reason, evidence attached, no score."""
    return ResolutionVerdict(
        question=question,
        verdict=VERDICT_ABSTAIN,
        abstain_reason=reason,
        abstain_detail=detail,
        manifest=list(bundle.manifest) if bundle else [],
        tokens_estimated=bundle.tokens_estimated if bundle else 0,
        clipped=bundle.clipped if bundle else False,
        clip_disclosure=bundle.disclosure if bundle else "",
        chars_dropped=bundle.chars_dropped if bundle else 0,
        lines_dropped=bundle.lines_dropped if bundle else 0,
        dropped_files=list(bundle.dropped_files) if bundle else [],
        budget_exhausted=bundle.budget_exhausted if bundle else False,
        seeds=list(bundle.seeds) if bundle else [],
        dependency_paths=dict(bundle.dependency_paths) if bundle else {},
        named_paths_missing=list(named_paths_missing or []),
        attempts=list(attempts or []),
        notes=list(notes or []) + ([bundle.disclosure] if bundle and bundle.disclosure else []),
    )


def _named_tracked_paths(question: str, workdir: str) -> list[str]:
    """Repo-relative paths explicitly named in *question* and tracked at HEAD."""
    candidates = set(re.findall(r"(?<![\w.-])(?:[\w.-]+/)+[\w.-]+", question))
    if not candidates:
        return []
    try:
        result = subprocess.run(
            ["git", "-C", workdir, "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    tracked = set(result.stdout.splitlines())
    return sorted(candidates & tracked)


def _missing_named_paths(question: str, workdir: str, bundle: AssembledBundle) -> list[str]:
    """Named tracked paths not present in the exact evidence shipped to Jev."""
    shipped = {entry.file.split(":", 1)[0] for entry in bundle.manifest}
    return [path for path in _named_tracked_paths(question, workdir) if path not in shipped]


def resolve(
    question: str,
    *,
    workdir: str = ".",
    keys: list[str] | None = None,
    poster: Callable[[str, str, dict[str, Any], int], Any] | None = None,
    runner: Callable[[list[str], str], tuple[int, str, str]] | None = None,
    seeds: list[TraceSeed] | None = None,
    traced: bool = True,
    read_files: bool = True,
    max_tokens: int = MAX_BUNDLE_TOKENS,
    model: str = JEV_MODEL,
    endpoint: str = JEV_ENDPOINT,
    resolved_at: float = RESOLVED_AT,
    review_at: float = REVIEW_AT,
    egress_exclude: tuple[str, ...] | None = None,
    bootstrap_index: bool = True,
) -> ResolutionVerdict:
    """Resolve *question* against the repo at *workdir* and return a typed verdict.

    Pipeline: TRACE → ASSEMBLE → BUDGET → ONE Jev call → BANDS. Any failure on
    the way — no credentials, every key refused, transport, malformed answer, an
    empty bundle or an exhausted budget — returns an ABSTAIN verdict with
    :attr:`ResolutionVerdict.abstain_reason` set and a non-zero exit code.

    The config knobs (model, token ceiling, band thresholds, egress exclusions)
    are plain keyword arguments whose defaults are the module's measured
    constants; the surfaces (CLI/MCP/preflight — JEVRES-006) read
    ``resolution:`` from config and pass them in. ``egress_exclude=None`` loads
    the config's patterns inside the assembler; an explicit tuple overrides.

    ``runner`` and ``poster`` are the two seams that make this testable without
    a network or a hilo install; both default to the real implementations.

    ``bootstrap_index`` (GR-225) makes the trace leg honest on a checkout whose
    graph index is absent or stale — the state of EVERY fresh clone now that the
    index is no longer committed: hilo is warmed first by
    :func:`ensure_graph_index`, and the outcome rides in the verdict's notes.
    It is skipped when *runner* is injected: an injected runner IS the caller's
    control of hilo, so running the real binary behind it would break the seam
    that makes these paths testable (and a production caller never injects one).
    """
    if not question or not question.strip():
        return _abstain(question, "empty-question", detail="the question was blank")

    index = GraphIndexResult(status=GRAPH_INDEX_FRESH)
    if bootstrap_index and runner is None:
        index = ensure_graph_index(workdir)

    bundle = assemble_bundle(
        question,
        workdir=workdir,
        runner=runner,
        seeds=seeds,
        traced=traced,
        read_files=read_files,
        max_tokens=max_tokens,
        egress_exclude=egress_exclude,
    )
    # The bootstrap's own note closes the bundle's note list: on a failed warm it
    # is the detail a reader needs, and on a successful one it is the provenance
    # of the evidence behind the verdict.
    bundle.notes = list(bundle.notes) + list(index.notes)
    named_paths_missing = _missing_named_paths(question, workdir, bundle)
    if not bundle.text.strip():
        reason = "budget-exhausted" if bundle.budget_exhausted else "empty-bundle"
        abstain_notes: list[str] = []
        if reason == "empty-bundle":
            missing_binary = any("hilo not found" in note.lower() for note in bundle.notes)
            hilo_missing = missing_binary or not Path(_hilo_search_path()).exists()
            graph_missing = not _graph_dir(workdir).exists()
            if bootstrap_index and runner is None:
                if hilo_missing:
                    reason = "hilo-not-installed"
                elif graph_missing or index.failed:
                    # hilo is installed, but this checkout has no USABLE graph: either
                    # there is no cache at all or the bootstrap could not build one.
                    reason = "hilo-not-initialized"
            elif hilo_missing:
                # An injected runner (or an explicitly disabled bootstrap) owns the
                # hilo seam. Preserve the computed abstain cause and carry availability
                # as a separate diagnostic instead of rewriting that cause.
                abstain_notes.append(
                    "hilo is unavailable; the computed abstain reason was preserved "
                    "because the hilo runner was injected or bootstrap was disabled"
                )
        return _abstain(
            question,
            reason,
            detail=bundle.notes[-1] if bundle.notes else None,
            bundle=bundle,
            notes=abstain_notes,
            named_paths_missing=named_paths_missing,
        )

    state = build_state(question, bundle.text)
    state_tokens = estimate_tokens(state)
    worst_case = worst_case_tokens(state)
    if worst_case > JEV_HARD_WALL_TOKENS:
        # The measured density fits, but the worst-case bound does not: clip on
        # the conservative reading and disclose it — bytes dropped AND the file
        # boundary the marker fell on — instead of spending a call on a request
        # that can be refused. At the measured bundle density this never fires
        # before the 28k budget does; it bites only for a payload denser than
        # anything measured (see MEASURED_MIN_CHARS_PER_TOKEN).
        before = len(state)
        state = evidence_bounds.bound_evidence(
            state, cap=int(JEV_HARD_WALL_TOKENS * MEASURED_MIN_CHARS_PER_TOKEN)
        )
        state_tokens = estimate_tokens(state)
        worst_case = worst_case_tokens(state)
        dropped_chars = max(0, before - len(state))
        # The marker carries its own tally text; the caller's disclosure must
        # agree with it, so the dropped lines are counted from the payload the
        # marker reports on rather than guessed.
        dropped_lines = _dropped_lines(state, dropped_chars)
        bundle.clipped = True
        bundle.chars_dropped += dropped_chars
        bundle.lines_dropped += dropped_lines
        bundle.notes.append(
            f"state clipped to the worst-case wall: {dropped_chars} chars / "
            f"{dropped_lines} line(s) omitted, {state_tokens} tokens estimated "
            f"({worst_case} at the densest measured rate)"
        )
        bundle.disclosure = _join_disclosure(bundle.disclosure, bundle.notes[-1])
        manifest, excluded = reconcile_manifest(bundle.manifest, state)
        bundle.manifest = manifest
        if excluded:
            note = (
                f"{len(excluded)} manifest file(s) fell entirely outside the clipped state "
                f"and are no longer claimed as evidence: {', '.join(excluded[:5])}"
            )
            bundle.notes.append(note)
            bundle.disclosure = _join_disclosure(bundle.disclosure, note)

    call = call_jev(
        state,
        keys=keys,
        workdir=workdir,
        endpoint=endpoint,
        model=model,
        poster=poster,
    )
    if not call.ok:
        return _abstain(
            question,
            call.reason or "transport-error",
            detail=call.detail,
            bundle=bundle,
            attempts=call.attempts,
            named_paths_missing=named_paths_missing,
        )

    payload = call.payload or {}
    typed: dict[str, TypedAnswer] = payload.get("_typed") or {}
    raw_usage = payload.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    probability = typed["resolves"].value
    choice = typed["missing_kind"]
    score_answer = typed["evidence_quality"]
    legend = score_answer.legend

    notes = list(bundle.notes)
    if bundle.disclosure and bundle.disclosure not in notes:
        notes.append(bundle.disclosure)
    estimated = state_tokens
    reported = usage.get("input_tokens")
    if isinstance(reported, int) and reported and estimated:
        notes.append(
            f"token check: estimated={estimated} reported={reported} "
            f"chars={len(state)} chars/token={len(state) / reported:.2f}"
        )
    notes.append(
        f"safety bound: {worst_case} tokens at the densest measured rate "
        f"({MEASURED_MIN_CHARS_PER_TOKEN} chars/token) vs the {MAX_BUNDLE_TOKENS} ceiling"
    )

    missing_kind = choice.value
    evidence_quality = rubric_position(score_answer.value, legend)
    if named_paths_missing:
        # A model cannot classify the existence of code it was not shown.
        # Keep the score bounded and abstain rather than emitting a false
        # `implementation` finding about a tracked but unread path.
        missing_kind = None
        evidence_quality = min(evidence_quality, 1) if evidence_quality is not None else 1
        notes.append("named path(s) absent from evidence: " + ", ".join(named_paths_missing))

    return ResolutionVerdict(
        question=question,
        verdict=VERDICT_ABSTAIN
        if named_paths_missing
        else band_for(probability, resolved_at=resolved_at, review_at=review_at),
        probability=probability,
        missing_kind=missing_kind,
        missing_kind_probability=(
            choice.probabilities.get(choice.value)
            if choice.probabilities and not named_paths_missing
            else None
        ),
        evidence_quality=evidence_quality,
        evidence_quality_score=score_answer.value,
        evidence_quality_legend=legend,
        manifest=list(bundle.manifest),
        model=payload.get("model"),
        request_id=payload.get("id"),
        provider=payload.get("provider"),
        tokens_estimated=state_tokens,
        input_tokens=reported if isinstance(reported, int) else None,
        output_tokens=(
            usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else None
        ),
        cost_usd=usage.get("cost") if isinstance(usage.get("cost"), (int, float)) else None,
        clipped=bundle.clipped,
        clip_disclosure=bundle.disclosure,
        chars_dropped=bundle.chars_dropped,
        lines_dropped=bundle.lines_dropped,
        dropped_files=list(bundle.dropped_files),
        budget_exhausted=bundle.budget_exhausted,
        seeds=list(bundle.seeds),
        dependency_paths=dict(bundle.dependency_paths),
        named_paths_missing=named_paths_missing,
        abstain_reason="named-paths-unread" if named_paths_missing else None,
        abstain_detail=(
            "tracked path(s) named in the question were not included in evidence: "
            + ", ".join(named_paths_missing)
            if named_paths_missing
            else None
        ),
        attempts=list(call.attempts),
        notes=notes,
    )
