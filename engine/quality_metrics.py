"""Consume repo-produced quality metrics without computing them.

One authority per run (GR-143): the FIRST surface (guard, judge, doctor, CLI,
MCP) to ask for a snapshot runs the repository's producer once and caches the
parsed artifact per (workdir, artifact_path). Every later surface in the same
process run re-reads that cached snapshot, so all of them report the SAME
numbers without re-running the producer. Cache scope is process-local — the
next `gitreins guard`/`doctor` invocation computes fresh.

GR-210 adds review-quality telemetry — how well the REVIEW looked at the right
things. Unlike the producer snapshots above, this section COMPUTES its numbers:
every input is recorded data (a verdict record plus the git change set) and no
LLM is called, so the same records always produce the same bytes. It measures
(a) diff coverage (the share of reviewable changed files the verdict cites with
evidence), (b) the finding-category histogram, (c) leniency outliers (runs
whose finding rate is statistically far below their lane's) and (d) slip-through
(failures a later run in the lane surfaced on files an earlier passing run left
unflagged). The per-run block is persisted additively into the verdict record.
"""

from __future__ import annotations

import json
import os
import re
import signal
import statistics
import subprocess
import threading
import time as _time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from engine.config import QualityConfig
from engine.guard_manager import _is_harness_state_path

#: (abs workdir, artifact_path) → snapshot for the latest successful read in
#: this process. One entry per producer; a later surface never re-runs it.
_snapshot_cache: dict[tuple[str, str], dict[str, Any]] = {}

# ── TRBL-135 (AC2): registry of the producers this process detached ──────
# `_launch_producer_background` deliberately survives its parent (PERF-1) —
# which is exactly how RELEASE-014's tier-2 timeout orphaned the async
# `gitreins guard --quality-async` producer: nothing recorded it, so nothing
# could be terminated or reported when the outer judge died. The registry
# fixes the accounting: one row per successfully spawned Popen, keyed by pid,
# protected by a lock so concurrent stage threads can register safely.


_spawned_producers_lock = threading.Lock()
_spawned_producers: dict[int, dict[str, Any]] = {}


def _register_spawned_producer(proc: subprocess.Popen[Any], workdir: str, command: str) -> None:
    """Add one detached producer to the in-process registry (TRBL-135, AC2).

    Best-effort accounting: a registration failure (an already-reaped pid)
    is swallowed — the registry must never break a spawn.
    """
    with _spawned_producers_lock:
        _spawned_producers[proc.pid] = {
            "pid": proc.pid,
            "workdir": workdir,
            "command": command,
            "started_at": _time.time(),
        }


def spawned_producers() -> list[dict[str, Any]]:
    """The producers this process detached and never reaped (TRBL-135, AC2).

    Returns snapshot rows {pid, workdir, command, started_at}, newest last.
    Empty when nothing was spawned (or it was already terminated).
    """
    with _spawned_producers_lock:
        return [dict(row) for row in _spawned_producers.values()]


def terminate_spawned_producers() -> list[dict[str, Any]]:
    """Terminate every still-running producer in the registry (TRBL-135, AC2).

    Each producer was spawned with ``start_new_session=True``, so it leads
    its own process group — ``os.killpg(pid, SIGTERM)`` reaches it and its
    children. Best-effort by contract: an already-dead pid, a vanished
    group or an OS error is recorded as ``terminated: False``, never raised
    out of the timeout path. Returns one report row per registry entry
    (terminated or not) and drains the registry.
    """
    with _spawned_producers_lock:
        rows = [dict(row) for row in _spawned_producers.values()]
        _spawned_producers.clear()
    for row in rows:
        pid = int(row.get("pid", 0) or 0)
        killed = False
        if pid > 0:
            try:
                os.killpg(pid, signal.SIGTERM)
                killed = True
            except ProcessLookupError:
                killed = False  # already gone
            except (OSError, ValueError):
                killed = False
        row["terminated"] = killed
    return rows


def _load_target_ladder(
    workdir: str, targets_source: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Read ``targets_source`` as a flat metric-name → number mapping (DF-GITREINS-POC-95).

    Returns (ladder, None) on success, or (None, reason) when the configured
    path cannot serve as a ladder (missing, unreadable, wrong shape,
    non-numeric entries). Fail-soft by design: a broken ladder must degrade
    to the artifact's own targets, never raise out of a snapshot read — but
    the reason is returned so the snapshot can surface it instead of
    silently ignoring the configuration.
    """
    path = os.path.normpath(os.path.join(workdir, targets_source))
    try:
        with open(path, encoding="utf-8") as ladder_file:
            ladder = json.load(ladder_file)
    except FileNotFoundError:
        return None, "file not found"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"unreadable: {exc}"
    if not isinstance(ladder, dict):
        return None, f"expected a JSON object of metric-name -> number, got {type(ladder).__name__}"
    clean: dict[str, Any] = {}
    for name, target in ladder.items():
        if not isinstance(name, str):
            continue
        if isinstance(target, bool) or not isinstance(target, (int, float)):
            continue
        clean[name] = target
    if not clean:
        return None, "no numeric metric targets in the mapping"
    return clean, None


def _effective_target(
    artifact_target: float | None,
    ladder: dict[str, Any] | None,
    ladder_error: str | None,
    name: str,
) -> dict[str, Any]:
    """Effective target + provenance for one metric (DF-GITREINS-POC-95).

    The declared ladder is authoritative when it names the metric: the
    STRICTER of ladder and artifact wins, so a graded repository cannot pass
    a block gate by lowering (or dropping) the target inside the artifact it
    itself produces. ``target_source`` says which number won:
    ``ladder+artifact`` / ``ladder`` / ``artifact``, or
    ``ladder unavailable: <reason>`` when the configured ladder could not be
    read (fail-soft, never silent). Both raw numbers ride along as
    ``ladder_target`` / ``artifact_target`` so a reader can see WHICH won.
    """
    row: dict[str, Any] = {"target": artifact_target, "target_source": "artifact"}
    ladder_target: float | None = None
    if ladder is not None:
        candidate = ladder.get(name)
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            ladder_target = candidate
    if ladder_target is not None and artifact_target is not None:
        row["ladder_target"] = ladder_target
        row["artifact_target"] = artifact_target
        row["target"] = max(ladder_target, artifact_target)
        row["target_source"] = "ladder+artifact"
    elif ladder_target is not None:
        row["ladder_target"] = ladder_target
        row["target"] = ladder_target
        row["target_source"] = "ladder"
    elif ladder_error is not None:
        row["target_source"] = f"ladder unavailable: {ladder_error}"
    return row


def _launch_producer_background(
    workdir: str, config: QualityConfig
) -> subprocess.Popen[Any] | None:
    """Start the configured producer detached so it outlives the guard process.

    PERF-1: the commit path must never wait on the measurement. stdout/stderr
    are appended to ``.gitreins/logs/quality-producer.log`` (never interleaved
    with guard output), and ``start_new_session=True`` detaches the child from
    the guard's process group so the guard returns immediately while the
    producer keeps writing its artifact in the background. A launch failure is
    swallowed here — the read-back reports ``artifact not yet written`` (or the
    last completed artifact) and never raises out of a snapshot read.

    TRBL-135 (AC2): the successful spawn is registered in the process-wide
    producer registry (``spawned_producers`` / ``terminate_spawned_producers``)
    so a judge that later times out can terminate it or at least report it
    instead of orphaning it silently.
    """
    logs_dir = os.path.join(workdir, ".gitreins", "logs")
    try:
        os.makedirs(logs_dir, exist_ok=True)
        with open(os.path.join(logs_dir, "quality-producer.log"), "ab") as log_file:
            proc: subprocess.Popen[Any] = subprocess.Popen(  # noqa: S602 - user-configured producer command (trusted operator input)
                config.command,
                cwd=workdir,
                shell=True,
                stdout=log_file,
                stderr=log_file,
                start_new_session=True,
            )
        _register_spawned_producer(proc, workdir, config.command)
        return proc
    except OSError:
        return None


def read_quality_snapshot(
    workdir: str, config: QualityConfig, async_run: bool = False
) -> dict[str, Any]:
    """Run a configured producer once and read its JSON artifact.

    Values are supplied by the repository; the metric target is the stricter
    of the artifact's declared target and the configured ladder's
    (``targets_source``, DF-GITREINS-POC-95), so a graded repository cannot
    pass a block gate by lowering the target inside its own artifact.
    ``stage`` is descriptive only; only the metric target can cause an
    opt-in blocking failure.

    ``async_run`` (PERF-1) launches the producer detached and reads the LAST
    COMPLETED artifact instead of waiting for this run's — the commit path
    (pre-commit hook) never blocks on the measurement. The pre-push
    ``quality-ensure`` surface runs the producer to completion (sync) so fresh
    numbers exist before the refs leave the machine.
    """
    if not config.enabled:
        return {"status": "disabled", "metrics": {}}
    if not config.command.strip():
        return {"status": "unavailable", "reason": "quality.command is empty", "metrics": {}}
    if not config.artifact_path.strip():
        return {"status": "unavailable", "reason": "quality.artifact_path is empty", "metrics": {}}
    # One authority per run: a surface that arrives after the producer already
    # ran reuses the cached snapshot instead of re-running the command. The
    # cached snapshot's per-metric modes are re-applied below so a caller with
    # a different per_metric_mode still grades the shared numbers itself.
    cache_key = (os.path.abspath(workdir), config.artifact_path)
    cached = _snapshot_cache.get(cache_key)
    if cached is not None:
        return _apply_modes(cached, config)
    artifact_path = os.path.join(workdir, config.artifact_path)
    if async_run:
        # PERF-1: fire-and-forget — start the producer detached, then read the
        # last completed artifact (the previous run's numbers) below. No wait.
        _launch_producer_background(workdir, config)
    else:
        try:
            completed = subprocess.run(  # noqa: S602 - user-configured command from quality-metrics config (trusted operator input)
                config.command,
                cwd=workdir,
                shell=True,
                check=False,
                capture_output=True,
                text=True,
                timeout=config.timeout,
            )
        except subprocess.TimeoutExpired:
            return {
                "status": "unavailable",
                "reason": f"command timed out after {config.timeout}s",
                "metrics": {},
            }
        except OSError as exc:
            return {
                "status": "unavailable",
                "reason": f"command could not run: {exc}",
                "metrics": {},
            }
        if completed.returncode:
            detail = completed.stderr.strip() or f"exit status {completed.returncode}"
            return {
                "status": "unavailable",
                "reason": f"command failed: {detail[:300]}",
                "metrics": {},
            }
    try:
        with open(artifact_path, encoding="utf-8") as artifact_file:
            artifact = json.load(artifact_file)
    except FileNotFoundError:
        reason = (
            "producer started in background — artifact not yet written"
            if async_run
            else f"artifact not found: {config.artifact_path}"
        )
        return {"status": "unavailable", "reason": reason, "metrics": {}}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"status": "unavailable", "reason": f"artifact unreadable: {exc}", "metrics": {}}
    raw_metrics = artifact.get("metrics") if isinstance(artifact, dict) else None
    if not isinstance(raw_metrics, dict):
        return {"status": "unavailable", "reason": "artifact has no metrics object", "metrics": {}}
    # DF-GITREINS-POC-95: the declared ladder, when configured and readable,
    # supplies/overrides each metric's target (stricter of the two wins).
    # A configured ladder that cannot be read degrades to the artifact's
    # targets with the reason surfaced per metric — fail-soft, never silent.
    ladder: dict[str, Any] | None = None
    ladder_error: str | None = None
    if config.targets_source.strip():
        ladder, ladder_error = _load_target_ladder(workdir, config.targets_source.strip())
    metrics = {}
    for name, raw in raw_metrics.items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        value, target = raw.get("value"), raw.get("target")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if isinstance(target, bool) or not isinstance(target, (int, float)):
            target = None
        mode = config.per_metric_mode.get(name, "warn")
        if mode not in ("warn", "block"):
            mode = "warn"
        row = {"value": value, **_effective_target(target, ladder, ladder_error, name)}
        row["stage"] = raw.get("stage")
        row["mode"] = mode
        if isinstance(row["target"], (int, float)) and not isinstance(row["target"], bool):
            row["met_target"] = value >= row["target"]
        else:
            row["met_target"] = None
        metrics[name] = row
    if not metrics:
        return {
            "status": "unavailable",
            "reason": "artifact contains no numeric metrics",
            "metrics": {},
        }
    snapshot = {
        "status": "available",
        "metrics": metrics,
        "produced_at": artifact.get("produced_at"),
        "command": artifact.get("command", config.command),
        "targets_source": config.targets_source or None,
        "diff_scope": _diff_scope(workdir, artifact, artifact_path=config.artifact_path),
    }
    # Published only after a complete read: a later surface either sees this
    # full snapshot or runs the producer itself — never a partial state.
    _snapshot_cache[cache_key] = snapshot
    return snapshot


def _diff_scope(workdir: str, artifact: dict[str, Any], artifact_path: str = "") -> dict[str, Any]:
    """Match producer-owned surface metadata to the current git diff.

    ``artifact_path`` (workdir-relative) and everything under harness state
    (``.gitreins/**``) are excluded from the change set: the producer owns
    those files, so their per-run rewrites are never the user's change.
    """
    changed_files: list[str] = []
    try:
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "-z", "HEAD"],  # noqa: S607 - git resolved via PATH by design
            cwd=workdir,
            capture_output=True,
            check=False,
        )
        staged_files = [p.decode(errors="replace") for p in staged.stdout.split(b"\0") if p]
        if staged.returncode == 0 and staged_files:
            changed_files = staged_files
        else:
            unstaged = subprocess.run(
                ["git", "diff", "--name-only", "-z", "HEAD"],  # noqa: S607 - git resolved via PATH by design
                cwd=workdir,
                capture_output=True,
                check=False,
            )
            if unstaged.returncode == 0:
                changed_files = [
                    p.decode(errors="replace") for p in unstaged.stdout.split(b"\0") if p
                ]
    except OSError:
        pass

    artifact_rel = os.path.normpath(artifact_path) if artifact_path else ""
    changed_files = [
        p for p in changed_files if p != artifact_rel and not _is_harness_state_path(p)
    ]

    diff_file_count = len(set(changed_files))
    if "surfaces" not in artifact:
        return {
            "status": "unavailable",
            "reason": "producer artifact has no surfaces model",
            "base": "HEAD",
            "diff_files": diff_file_count,
            "surfaces": {},
        }
    floor_raw = artifact.get("class_floor")
    floor = {c for c in floor_raw if isinstance(c, str)} if isinstance(floor_raw, list) else set()
    touched: dict[str, Any] = {}
    surfaces = artifact.get("surfaces")
    if isinstance(surfaces, dict):
        for surface_id, metadata in surfaces.items():
            if not isinstance(surface_id, str) or not isinstance(metadata, dict):
                continue
            explicit_files = metadata.get("files")
            if isinstance(explicit_files, list):
                matches = any(p in changed_files for p in explicit_files if isinstance(p, str))
            else:
                matches = any(surface_id in path for path in changed_files)
            if not matches:
                continue
            links = metadata.get("test_links")
            if isinstance(links, bool) or links is None:
                link_status = "unknown"
            elif isinstance(links, int):
                link_status = "linked" if links > 0 else "none"
            elif isinstance(links, list):
                link_status = "linked" if links else "none"
            else:
                links, link_status = None, "unknown"
            raw_classes = metadata.get("classes")
            classes = (
                sorted({c for c in raw_classes if isinstance(c, str)})
                if isinstance(raw_classes, list)
                else None
            )
            touched[surface_id] = {
                "test_links": links,
                "link_status": link_status,
                "classes": classes,
                "missing_classes": sorted(floor - set(classes)) if classes is not None else [],
            }
    return {
        "status": "available" if touched else "no_diff",
        "base": "HEAD",
        "diff_files": len(set(changed_files)),
        "surfaces": touched,
    }


def quality_snapshot_peek(workdir: str, artifact_path: str = "") -> dict[str, Any] | None:
    """Read the run's cached snapshot WITHOUT running the producer (GR-143).

    Returns None when no surface of this run has computed a snapshot for
    (workdir, artifact_path) yet — an agent-facing read, never a trigger.
    With artifact_path empty, any cached entry for the workdir is returned.
    """
    if artifact_path:
        return _snapshot_cache.get((os.path.abspath(workdir), artifact_path))
    prefix = os.path.abspath(workdir)
    for (cached_wd, _path), snapshot in _snapshot_cache.items():
        if cached_wd == prefix:
            return snapshot
    return None


def _apply_modes(snapshot: dict[str, Any], config: QualityConfig) -> dict[str, Any]:
    """Clone a cached AVAILABLE snapshot under a caller's per-metric modes.
    The cache stores the raw computed snapshot; this re-derives each metric's
    ``mode`` and ``met_target`` from the CALLER's config so one shared set of
    numbers can be graded with different policies without re-running the
    producer. Metrics the caller does not name fall back to ``warn``.
    DF-GITREINS-POC-95: re-derivation grades against the EFFECTIVE target
    (the cached row's already-resolved target, provenance included), never
    the artifact's raw number — the ladder would otherwise lose its
    authority on every cached re-read.
    """

    metrics: dict[str, Any] = {}
    for name, metric in snapshot.get("metrics", {}).items():
        row = dict(metric)
        mode = config.per_metric_mode.get(name, "warn")
        if mode not in ("warn", "block"):
            mode = "warn"
        row["mode"] = mode
        target = row.get("target")
        if isinstance(target, (int, float)) and not isinstance(target, bool):
            row["met_target"] = row["value"] >= target
        else:
            row["met_target"] = None
        metrics[name] = row
    out = dict(snapshot)
    out["metrics"] = metrics
    return out


def quality_blocks(snapshot: dict[str, Any]) -> bool:
    """True only when a block-mode metric has a declared unmet target."""
    return snapshot.get("status") == "available" and any(
        metric.get("mode") == "block" and metric.get("met_target") is False
        for metric in snapshot.get("metrics", {}).values()
    )


def format_quality_snapshot(snapshot: dict[str, Any]) -> str:
    if snapshot.get("status") == "disabled":
        return ""
    if snapshot.get("status") != "available":
        return f"quality: unavailable ({snapshot.get('reason', 'unknown reason')})"
    command = snapshot.get("command")
    parts = []
    for name, metric in snapshot["metrics"].items():
        value, target, mode = metric["value"], metric.get("target"), metric["mode"]
        stage = metric.get("stage")
        value_text = f"{value:g}%"
        target_text = "n/a" if target is None else f"{target:g}%"
        # DF-GITREINS-POC-95: when the declared ladder and the artifact
        # disagree on the target, name the disagreement on the line so the
        # effective (stricter) number is never mistaken for the producer's
        # own claim. Agreement — or no ladder participation — renders
        # byte-identically to the pre-fix output.
        ladder_target = metric.get("ladder_target")
        artifact_target = metric.get("artifact_target")
        if (
            isinstance(ladder_target, (int, float))
            and not isinstance(ladder_target, bool)
            and isinstance(artifact_target, (int, float))
            and not isinstance(artifact_target, bool)
            and ladder_target != artifact_target
        ):
            if ladder_target > artifact_target:
                target_text += f" (ladder beats artifact target {artifact_target:g}%)"
            else:
                target_text += f" (artifact beats ladder target {ladder_target:g}%)"
        # Value + target + stage + the producer command, on every line, so an
        # agent reading any single surface knows where the number came from
        # (GR-143) without opening the artifact.
        parts.append(
            f"{name}={value_text} (target {target_text}, {mode}, stage {stage}, via {command})"
        )
    lines = ["quality: " + "; ".join(parts)]
    scope = snapshot.get("diff_scope")
    if isinstance(scope, dict):
        status = scope.get("status")
        if status == "available":
            surfaces = scope.get("surfaces", {})
            lines.append(
                f"diff-scope: {scope.get('diff_files', 0)} changed files, "
                f"{len(surfaces)} surfaces touched"
            )
            for surface_id, row in surfaces.items():
                raw_classes = row.get("classes")
                classes_text = "unknown" if raw_classes is None else ",".join(raw_classes) or "none"
                lines.append(
                    f"  surface {surface_id}: test_links={row.get('link_status', 'unknown')}, "
                    f"classes={classes_text}, "
                    f"missing_classes={','.join(row.get('missing_classes', [])) or 'none'}"
                )
                if row.get("link_status") == "none":
                    lines.append(f"  WARNING: surface {surface_id} has no test link")
        elif status == "unavailable":
            lines.append(f"diff-scope: unavailable ({scope.get('reason', 'unknown reason')})")
        else:
            lines.append("diff-scope: no artifact surfaces touched")
    return "\n".join(lines)


# ── GR-210: review-quality telemetry (deterministic, no LLM) ───────────────
#
# The owner's question was "how do we know it is looking at the right things".
# These metrics answer it from RECORDED data only — the persisted verdict and
# the git change set — so a lane's review quality is reproducible and a reader
# can re-derive every number without trusting a model's self-report. All
# computations are pure functions over the records (except
# ``collect_changed_files``, which reads the diff); nothing here calls an LLM.

#: The verdict-record key the per-run block persists under. Additive: absent
#: whenever the measurement is empty, so a verdict with nothing to report
#: serializes byte-identically to its pre-GR-210 shape.
REVIEW_QUALITY_KEY = "review_quality"

#: The closed category vocabulary. A finding lands in exactly one bucket; a
#: category the record names but this vocabulary does not is re-derived from
#: the finding's own detection text, and anything still unmatched is "other"
#: (never dropped — a histogram that silently loses findings lies).
FINDING_CATEGORIES: tuple[str, ...] = (
    "correctness",
    "security",
    "tests",
    "performance",
    "docs",
    "wiring",
    "convention",
    "other",
)

#: Keyword → category patterns, matched in order against an explicit category
#: first and the finding's detection/detail text second. Every alternative is
#: word-bounded so "latest" cannot read as "test".
_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (category, re.compile(pattern))
    for category, pattern in (
        (
            "correctness",
            r"\b(correct(ness)?|incorrect|logic|off-?by-?one|inverted|wrong variable)\b",
        ),
        ("security", r"\b(secur(e|ity)|vuln(erab\w*)?|cve|secret|sql|injection|xss)\b"),
        ("tests", r"\b(tests?|tested|untested|coverage|regression tests?)\b"),
        ("performance", r"\b(performance|perf|latency|complexity|quadratic)\b"),
        ("docs", r"\b(docs?|documentation|readme|docstrings?)\b"),
        ("wiring", r"\b(wiring|wire[ds]?|unwired|unused|unread|never read|dead code)\b"),
        ("convention", r"\b(convention(s|al)?|style|naming|drift|formatting)\b"),
    )
)

#: Item statuses that count as a graded criterion — the denominator of a run's
#: finding rate. UNVERIFIED / NOT_VERIFIABLE deliberately do NOT count: a
#: criterion the judge could not grade says nothing about how hard it looked.
GRADED_ITEM_STATUSES = frozenset({"PASS", "FAIL"})

#: How many standard deviations below its lane a run's finding rate must fall
#: before it is called a leniency outlier (one-sided; a run finding MORE than
#: its lane is thorough, not lenient).
LENIENCY_Z_THRESHOLD = -2.0

#: Runs of BASELINE (the lane minus the candidate run) needed before an
#: outlier verdict is possible — "far below" needs something to be below.
LANE_MIN_BASELINE_RUNS = 2

#: Judged runs a lane needs before the lane-level "passes everything and finds
#: nothing" flag may fire; below this, a 100% pass rate is a sample too small
#: to mean anything.
LANE_MIN_RUNS = 3

#: Slip-through events kept per lane. The cap bounds the record; events beyond
#: it are counted in ``truncated_events`` rather than silently dropped.
SLIP_THROUGH_MAX_EVENTS = 100

#: Lane id derivation: the leading identifier of a task id, so "GR-210" and
#: "GR-2" share the lane "GR" and "DF-GITREINS-POC-95" is "DF". A record that
#: names its own ``lane`` wins (a repo may define lanes differently).
_LANE_PATTERN = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)")


def _normalized_path(value: Any) -> str:
    """The comparable spelling of one repo-relative path ("" for non-paths)."""
    if not isinstance(value, str):
        return ""
    path = value.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _category_for(finding: Mapping[str, Any]) -> str:
    """The single histogram bucket one finding belongs to."""
    raw = str(finding.get("category") or "").strip().lower()
    if raw in FINDING_CATEGORIES:
        return raw
    if raw:
        for category, pattern in _CATEGORY_PATTERNS:
            if pattern.search(raw):
                return category
    text = " ".join(str(finding.get(key) or "") for key in ("detection", "detail")).lower()
    for category, pattern in _CATEGORY_PATTERNS:
        if pattern.search(text):
            return category
    return "other"


def record_findings(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The review findings a verdict record carries (unknown shapes → [])."""
    review = record.get("review")
    if not isinstance(review, Mapping):
        return []
    findings = review.get("findings")
    if not isinstance(findings, list):
        return []
    return [finding for finding in findings if isinstance(finding, Mapping)]


def evidence_citations(record: Mapping[str, Any]) -> list[str]:
    """Repo-relative files the review cited WITH EVIDENCE, in record order.

    Three recorded citation surfaces, deduped: a graded/attempted item's
    ``cited_path`` (JEVRES-004), a second-pass finding's ``file`` (GR-171),
    and a reconciled finding state's emitted files (GR-211). ``not_reviewed``
    areas are deliberately NOT included — they name what the review skipped,
    and counting a declared blind spot as coverage would invert its meaning.
    """
    cited: list[str] = []
    seen: set[str] = set()

    def add(raw: Any) -> None:
        path = _normalized_path(raw)
        if path and path not in seen:
            seen.add(path)
            cited.append(path)

    items = record.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping):
                add(item.get("cited_path"))
    for finding in record_findings(record):
        add(finding.get("file"))
    review = record.get("review")
    if isinstance(review, Mapping):
        state = review.get("review_state")
        if isinstance(state, Mapping):
            emitted = state.get("emitted")
            if isinstance(emitted, list):
                for entry in emitted:
                    if isinstance(entry, Mapping):
                        add(entry.get("file"))
    return cited


def diff_coverage(changed_files: Iterable[Any], cited_files: Iterable[Any]) -> dict[str, Any]:
    """Share of the change set the review cited with evidence (GR-210 AC3).

    ``changed_files`` is the reviewable change set (the same files the judge's
    prompt carried); ``cited_files`` is :func:`evidence_citations` output. The
    fraction is ``cited ∩ changed`` over ``changed`` — a citation for a file
    the diff never touched cannot inflate coverage, and a same-basename file in
    another directory is a different file.

    An EMPTY change set scores 0.0, not a vacuous 1.0: with no diff there is
    nothing the review could have examined, so "fully covered" would be a lie.
    ``status`` distinguishes the two cases (``no_diff`` / ``measured``).
    """
    changed = sorted({p for p in (_normalized_path(f) for f in changed_files) if p})
    cited = {p for p in (_normalized_path(f) for f in cited_files) if p}
    if not changed:
        return {
            "status": "no_diff",
            "changed_files": 0,
            "cited_files": 0,
            "fraction": 0.0,
            "uncovered_files": [],
        }
    uncovered = [path for path in changed if path not in cited]
    covered = len(changed) - len(uncovered)
    # Rounded at 6 dp so two runs over the same tree serialize identical bytes
    # (and so 2/3 never reads as 0.6666666666666666 in a persisted record).
    return {
        "status": "measured",
        "changed_files": len(changed),
        "cited_files": covered,
        "fraction": round(covered / len(changed), 6),
        "uncovered_files": uncovered,
    }


def record_changed_files(record: Mapping[str, Any]) -> list[str]:
    """The change set a verdict record recorded, when it recorded one.

    Reads ``diff.files`` (the shape this module writes) and the flat
    ``changed_files`` list some callers hand-build. Absent → [] — never
    inferred from citations, which are evidence of looking, not of scope.
    """
    candidates: list[Any] = []
    diff = record.get("diff")
    if isinstance(diff, Mapping):
        files = diff.get("files")
        if isinstance(files, list):
            candidates.extend(files)
    direct = record.get("changed_files")
    if isinstance(direct, list):
        candidates.extend(direct)
    return sorted({p for p in (_normalized_path(f) for f in candidates) if p})


def finding_category_histogram(findings: Iterable[Any]) -> dict[str, int]:
    """Count findings by category, keys sorted, empty categories omitted."""
    counts: dict[str, int] = {}
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        category = _category_for(finding)
        counts[category] = counts.get(category, 0) + 1
    return {category: counts[category] for category in sorted(counts)}


def run_finding_rate(record: Mapping[str, Any]) -> float | None:
    """Findings per GRADED criterion for one run; None when nothing was graded.

    Normalizing by graded criteria (not by run) is what makes runs of
    different sizes comparable: a two-criterion stub and a twenty-criterion
    change are measured on the same per-criterion scale.
    """
    items = record.get("items")
    graded = 0
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("status") or "").upper() in GRADED_ITEM_STATUSES:
                graded += 1
    if graded <= 0:
        return None
    return len(record_findings(record)) / graded


def lane_of(record: Mapping[str, Any]) -> str:
    """The lane a run belongs to (explicit ``lane`` wins over the task prefix)."""
    explicit = record.get("lane")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    match = _LANE_PATTERN.match(str(record.get("task_id") or ""))
    return match.group(1) if match else "unknown"


def _group_by_lane(records: Iterable[Any]) -> dict[str, list[Mapping[str, Any]]]:
    lanes: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        lanes.setdefault(lane_of(record), []).append(record)
    return lanes


def leniency_outliers(
    records: Iterable[Any],
    *,
    z_threshold: float = LENIENCY_Z_THRESHOLD,
    min_baseline: int = LANE_MIN_BASELINE_RUNS,
) -> dict[str, dict[str, Any]]:
    """Flag runs whose finding rate is statistically far below their lane's.

    The baseline for a candidate run is the lane's OTHER measured runs
    (leave-one-out), so a single lazy run cannot drag the mean down far enough
    to hide itself. A run is a ``leniency_outlier`` when its rate sits at or
    below ``z_threshold`` standard deviations under that baseline; when the
    baseline has NO spread (every other run found the same rate) any run below
    it is flagged, because "below every other run in the lane" needs no
    variance to be meaningful. Fewer than ``min_baseline`` other runs → no
    verdict (silence, never a guess).

    Lane level: a lane that passed EVERY judged run over at least
    ``LANE_MIN_RUNS`` runs whose median finding rate is zero is flagged — a
    judge that never finds anything is unverified, not clean. This is advisory
    telemetry: no gate reads it.
    """
    report: dict[str, dict[str, Any]] = {}
    lanes = _group_by_lane(records)
    for lane in sorted(lanes):
        runs = lanes[lane]
        measured: list[tuple[str, float]] = []
        for record in runs:
            rate = run_finding_rate(record)
            if rate is not None:
                measured.append((str(record.get("task_id") or ""), rate))
        outliers: list[dict[str, Any]] = []
        if len(measured) >= min_baseline + 1:
            for index, (task_id, rate) in enumerate(measured):
                others = [
                    other_rate
                    for other_index, (_, other_rate) in enumerate(measured)
                    if other_index != index
                ]
                mean = sum(others) / len(others)
                spread = statistics.pstdev(others)
                z_score = (rate - mean) / spread if spread > 0 else None
                below = rate < mean
                flagged = (z_score is not None and z_score <= z_threshold) or (
                    z_score is None and below
                )
                if not flagged:
                    continue
                if z_score is None:
                    reason = (
                        f"finding rate {rate:g} is below every other run in the lane "
                        f"(mean {mean:g}, no spread)"
                    )
                else:
                    reason = (
                        f"finding rate {rate:g} is {abs(z_score):.4g} standard deviations "
                        f"below the lane mean {mean:g}"
                    )
                outliers.append(
                    {
                        "task_id": task_id,
                        "finding_rate": round(rate, 6),
                        "lane_mean": round(mean, 6),
                        "z_score": None if z_score is None else round(z_score, 4),
                        "leniency_outlier": True,
                        "reason": reason,
                    }
                )
        pass_flags = [
            record.get("passed") for record in runs if isinstance(record.get("passed"), bool)
        ]
        pass_rate = (
            round(sum(1 for flag in pass_flags if flag) / len(pass_flags), 6)
            if pass_flags
            else None
        )
        rates = [rate for _, rate in measured]
        median_rate = round(statistics.median(rates), 6) if rates else None
        zero_finding_runs = sum(1 for rate in rates if rate == 0.0)
        lane_flagged = len(runs) >= LANE_MIN_RUNS and pass_rate == 1.0 and median_rate == 0.0
        report[lane] = {
            "runs": len(runs),
            "measured_runs": len(measured),
            "pass_rate": pass_rate,
            "median_finding_rate": median_rate,
            "zero_finding_runs": zero_finding_runs,
            "leniency_outlier": lane_flagged,
            "leniency_outlier_reason": (
                f"passed all {len(runs)} judged runs with zero findings — a judge "
                "that never finds anything is unverified, not clean"
                if lane_flagged
                else None
            ),
            "outliers": outliers,
        }
    return report


def _flagged_files(record: Mapping[str, Any]) -> set[str]:
    """Files the run's review already reported a finding on."""
    flagged = {_normalized_path(finding.get("file")) for finding in record_findings(record)}
    flagged.discard("")
    return flagged


def _failed_citations(record: Mapping[str, Any]) -> set[str]:
    """Files cited by the run's FAILED criteria — what a later run surfaced."""
    files: set[str] = set()
    items = record.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("status") or "").upper() != "FAIL":
                continue
            path = _normalized_path(item.get("cited_path"))
            if path:
                files.add(path)
    return files


def _run_files(record: Mapping[str, Any]) -> set[str]:
    """Every file a run's review demonstrably had in scope."""
    files = set(record_changed_files(record))
    files.update(evidence_citations(record))
    return files


def _ci_failed(record: Mapping[str, Any]) -> bool:
    tier1 = record.get("tier1")
    return isinstance(tier1, Mapping) and bool(tier1.get("any_failed"))


def slip_through(records: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Failures later runs surfaced on files an earlier passing run let by.

    Per lane, records are read in the order given (the history store hands
    them newest-first; callers pass a lane in chronological order). For each
    PASSING run and each LATER run, an event fires when the later run's FAILED
    criteria cite a file the earlier run had in scope but did NOT flag — that
    is exactly "a finding later surfaced that the review missed". A later run
    whose tier-1 lane failed with no file citation is attributed to ``ci``
    (the gate caught what the review did not), with an empty file list because
    CI names no file.

    Nothing is inferred: a run that already failed is not a miss, a file the
    earlier review DID flag is not a miss, and a run with no recorded scope
    cannot be accused of missing anything.
    """
    report: dict[str, dict[str, Any]] = {}
    lanes = _group_by_lane(records)
    for lane in sorted(lanes):
        runs = lanes[lane]
        events: list[dict[str, Any]] = []
        truncated = 0
        passing_runs = sum(1 for record in runs if record.get("passed") is True)
        for index, earlier in enumerate(runs):
            if earlier.get("passed") is not True:
                continue
            missed = _run_files(earlier) - _flagged_files(earlier)
            if not missed:
                continue
            earlier_id = str(earlier.get("task_id") or "")
            for later in runs[index + 1 :]:
                later_id = str(later.get("task_id") or "")
                overlap = sorted(missed & _failed_citations(later))
                if overlap:
                    event: dict[str, Any] = {
                        "earlier_task_id": earlier_id,
                        "later_task_id": later_id,
                        "surfaced_by": "verdict",
                        "files": overlap,
                    }
                elif later.get("passed") is False and _ci_failed(later):
                    event = {
                        "earlier_task_id": earlier_id,
                        "later_task_id": later_id,
                        "surfaced_by": "ci",
                        "files": [],
                    }
                else:
                    continue
                if len(events) >= SLIP_THROUGH_MAX_EVENTS:
                    truncated += 1
                    continue
                events.append(event)
        report[lane] = {
            "passing_runs": passing_runs,
            "slip_through_count": len(events),
            "slip_through_rate": (round(len(events) / passing_runs, 6) if passing_runs else 0.0),
            "truncated_events": truncated,
            "files": sorted({path for event in events for path in event["files"]}),
            "events": events,
        }
    return report


def review_quality_report(records: Iterable[Any]) -> dict[str, Any]:
    """The whole telemetry view over a set of verdict records, per lane.

    Deterministic by construction: keys are sorted, every number is derived
    from the records, and there is no clock or randomness in the output. The
    report is read-only — nothing here writes to a record.
    """
    materialized = [record for record in records if isinstance(record, Mapping)]
    lanes = leniency_outliers(materialized)
    slips = slip_through(materialized)
    # Both views group the SAME records, so every lane carries a leniency row;
    # a lane with no slip-through events gets the empty shape rather than a
    # missing key, so a reader never has to guess whether absence means zero.
    merged: dict[str, dict[str, Any]] = {}
    for lane in sorted(lanes):
        row = dict(lanes[lane])
        row["slip_through"] = slips.get(
            lane,
            {
                "passing_runs": 0,
                "slip_through_count": 0,
                "slip_through_rate": 0.0,
                "truncated_events": 0,
                "files": [],
                "events": [],
            },
        )
        merged[lane] = row
    return {"lanes": merged, "lanes_count": len(merged)}


def compute_review_quality(
    record: Mapping[str, Any], changed_files: Sequence[Any] | None = None
) -> dict[str, Any]:
    """The per-run telemetry block, or ``{}`` when there is nothing to report.

    ``changed_files`` is the measured change set. ``None`` means NOT MEASURED
    (no diff was collected — a git-less write, a fixture build) and omits the
    coverage section entirely rather than claiming a 0; an empty sequence is a
    measured "nothing changed", which :func:`diff_coverage` scores 0.0 and this
    function also omits, because a no-diff run carries no coverage fact.
    """
    metrics: dict[str, Any] = {}
    if changed_files is not None:
        coverage = diff_coverage(changed_files, evidence_citations(record))
        if coverage["status"] == "measured":
            metrics["diff_coverage"] = coverage
    findings = record_findings(record)
    histogram = finding_category_histogram(findings)
    if histogram:
        metrics["finding_categories"] = histogram
        metrics["findings"] = sum(histogram.values())
        rate = run_finding_rate(record)
        if rate is not None:
            metrics["finding_rate"] = round(rate, 6)
    return metrics


def attach_review_quality(
    verdict_data: dict[Any, Any], changed_files: Sequence[Any] | None = None
) -> dict[Any, Any]:
    """Attach the telemetry block to a verdict payload, additively.

    Absent when the measurement is empty (nothing cited, nothing changed, no
    findings): a verdict with no review-quality facts must serialize
    byte-identically to its pre-GR-210 shape. An existing block is never
    overwritten — a caller that already recorded its own measurement wins.
    """
    if REVIEW_QUALITY_KEY in verdict_data:
        return verdict_data
    metrics = compute_review_quality(verdict_data, changed_files)
    if metrics:
        verdict_data[REVIEW_QUALITY_KEY] = metrics
    return verdict_data


def _is_non_code_path(path: str) -> bool:
    """True for the data files the evaluator already drops from its prompt.

    Coverage is measured over the change set the REVIEW could see. Re-using
    the evaluator's own filter (lazily, so this module's import graph stays
    light) means a board JSONL or a verdict in the diff cannot depress the
    ratio for a review that was never handed it. An unresolvable filter
    degrades to "counts as code" — the conservative direction, where coverage
    reads worse rather than better.
    """
    try:
        from engine.evaluator import _is_data_file_path
    except Exception:  # noqa: BLE001 — import-graph fallback, never a failure
        return False
    return _is_data_file_path(path)


def collect_changed_files(workdir: str) -> list[str]:
    """The repository's reviewable change set at HEAD, sorted (GR-210 AC3).

    The SAME ``git diff HEAD`` the judge's prompt is built from, minus harness
    state and data files. An unavailable git (missing directory, no HEAD, git
    absent) yields [] — a measured absence, never a constant, so a caller can
    tell "no diff" from "could not read the diff".
    """
    try:
        completed = subprocess.run(
            ["git", "diff", "--name-only", "-z", "HEAD"],  # noqa: S607 - git via PATH by design
            cwd=workdir,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    paths = [p.decode(errors="replace") for p in completed.stdout.split(b"\0") if p]
    kept = [
        path for path in paths if not _is_harness_state_path(path) and not _is_non_code_path(path)
    ]
    return sorted(set(kept))
