"""gitreins serve — local web server for browsing judgment history live.

Serves a dark, mobile-first SPA at http://127.0.0.1:<port>/ plus a JSON API
that reads the repo's judgment stores on EVERY request (live, not a snapshot):

  GET /                          -> HTML viewer
  GET /health                    -> liveness probe (status/version/repo; no scan)
  GET /api/stats                 -> verdict/pass/fail counts
  GET /api/verdicts              -> verdict list (metadata only)
  GET /api/verdicts/<d>/<hash>   -> full verdict record (criteria + evidence)
  GET /api/tasks                 -> board tasks.jsonl
  GET /api/events                -> board events.jsonl
  GET /api/ticks                 -> scheduler tick ledger (optional, host DB)
  GET /api/qa                    -> QA run ledger (worktree fresh|repro|dogfood rows)
  GET /api/verdicts/<d>/<hash>/evidence/<name>
                                 -> worker evidence artifact: brief, driver-log
                                    tail or graded patch (text/plain)

Per-judgment telemetry (JVIEW-006): ``/api/verdicts/<date>/<hash>`` carries a
``usage`` block when ``.gitreins/usage.jsonl`` has rows traceable to that verdict
and ``/api/stats`` an aggregate ``usage`` summary; costs are reported when the
checkout configures rates (``usage.price_per_1m_input/_output``) or when the
verdict record itself carries a ``cost_usd``, and are never invented. The
aggregation reads each record's own ``model``/tokens/``cost_usd`` first
(GR-229) — the config default model is used only when a record carries no
model, and the payload names that fallback via ``model_source``.

The browsed checkout defaults to the repository containing the working
directory; ``--repo <path>`` (see :func:`resolve_workdir`) points the same
server at any other GitReins checkout, so one install can review every
project's judgment history without ``cd``.

The viewer lists BOTH kinds of record in ``.gitreins/history`` (DF-GITREINS-POC-36):
a judge verdict (no ``kind`` key) and a resolution-gate record (``kind:
"resolution"``, carrying its ``band``). ``GET /api/verdicts`` maps resolution
bands to ``passed`` (with REVIEW/ABSTAIN remaining ``null``), and
``GET /api/stats`` counts every record using that same mapping.

Security: binds 127.0.0.1 by default; path params are strictly validated;
read-only — the server never writes to the repo.  The API is an unversioned
but stable contract (additive changes only); docs/judgment-viewer.md records
the contract table, the data sources and the exposure decision.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TypedDict, cast

from prometheus_client import (  # type: ignore[import-not-found]
    CONTENT_TYPE_LATEST,
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from engine import evidence, qa_ledger, usage
from engine.job_store import list_jobs, worker_identified, worker_liveness
from engine.persist import KIND_RESOLUTION, VerdictPersister
from engine.quality_metrics import review_quality_report
from engine.version import __version__
from engine.repo_paths import (
    WorktreeResolutionError,
    board_file_path,
    resolve_worktree_identity,
)

TICKS_DB = os.path.expanduser("~/.hermes/coding-hermes/scheduler.db")
BOARD_NOT_CONFIGURED = (
    "fleet board not configured; run in a fleet-managed checkout or create .coding-hermes/board/"
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HASH_RE = re.compile(r"^[a-f0-9]{4,16}$")

SERVE_HTTP_REQUESTS = Counter(
    "gitreins_serve_http_requests_total",
    "HTTP requests served by gitreins serve.",
    ("method", "route", "status_class"),
)
SERVE_HTTP_REQUEST_DURATION = Histogram(
    "gitreins_serve_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ("route",),
)
SERVE_UP = Gauge("gitreins_serve_up", "Whether gitreins serve has answered a request.")
SERVE_UP.set(0)
VERDICTS_TOTAL = Gauge(
    "gitreins_verdicts_total", "Graded verdicts in the served checkout.", ("repo",)
)
VERDICTS_FAILED_TOTAL = Gauge(
    "gitreins_verdicts_failed_total", "Failed graded verdicts in the served checkout.", ("repo",)
)
JOBS_RECORDS = Gauge(
    "gitreins_jobs_records",
    "Job-store records partitioned by the statuses actually observed.",
    ("status",),
)
JOBS_ORPHANED_RUNNING = Gauge(
    "gitreins_jobs_orphaned_running",
    "Running job records whose worker is gone, stale, or never named (single-flight blockers).",
)
HISTORY_BYTES = Gauge(
    "gitreins_history_bytes",
    "Verdict-history bytes on disk for the served checkout.",
    ("repo",),
)


def _refresh_job_store_metrics() -> None:
    """Recompute the job-store gauges from the shared disk store.

    Scrape-time, spec §2b: the gauges read through the SAME ``list_jobs`` /
    ``worker_liveness`` readers the dispatch and judge-status paths use —
    never a second implementation — because a gauge disagreeing with its
    source of truth is a wiring bug. ``orphaned`` therefore means what it
    means everywhere else (JUDGE-JOB-001): a ``running`` record whose worker
    is gone or whose heartbeat stopped, not a caller's guess from a pid. A
    record predating worker identity (no pid, no heartbeat) can be verified
    neither way and counts as orphaned so a monitor sees it. A missing or
    unreadable store degrades to zero contributions; /metrics must still
    answer 200.
    """
    counts: dict[str, int] = {}
    orphaned = 0
    try:
        jobs = list_jobs()
    except OSError:
        jobs = []
    for job in jobs:
        status = str(job.get("status", ""))
        counts[status] = counts.get(status, 0) + 1
        if status == "running" and not (worker_liveness(job)[0] and worker_identified(job)):
            orphaned += 1
    for status, count in sorted(counts.items()):
        JOBS_RECORDS.labels(status=status).set(count)
    JOBS_ORPHANED_RUNNING.set(orphaned)


def _refresh_history_metrics(repo: str, workdir: str) -> None:
    """Recompute ``gitreins_history_bytes`` from the resolved history dir.

    The path comes from the existing ``VerdictPersister.history_dir`` resolver
    (config-aware, same source the verdict writes use). A missing or
    non-directory path, or an unreadable entry, contributes 0 rather than
    failing the scrape.
    """
    total = 0
    try:
        history = VerdictPersister(workdir).history_dir
        if os.path.isdir(history):
            for root, _dirs, files in os.walk(history):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        continue
    except Exception:  # noqa: BLE001 — a broken store must never fail /metrics
        total = 0
    HISTORY_BYTES.labels(repo=repo).set(total)


def _route_name(path: str) -> str:
    """Return a bounded route label for a normalized request path."""
    if path == "/health":
        return "health"
    if path == "/metrics":
        return "metrics"
    if path == "/api/stats":
        return "stats"
    if path == "/api/verdicts":
        return "verdicts"
    if path.startswith("/api/verdicts/"):
        return "verdict_detail"
    return "other"


# ── typed API shapes (TypedDict = plain dict at runtime, so behaviour is ─────
# ── identical to the untyped loaders; the types only describe the payloads) ──


class _VerdictRowOptional(TypedDict, total=False):
    """Metadata stamped only on SOME history records — never manufactured.

    ``worktree``/``branch`` appear on verdicts recorded after the first schema;
    ``kind``/``band`` appear on a resolution-gate record (DF-GITREINS-POC-36). A
    judge verdict carries no ``kind`` at all, so its absence is the marker.
    """

    worktree: str
    branch: str
    kind: str
    band: str
    #: GR-232: the pass-class vocabulary rides the row when the record carries
    # it, so a ``degraded`` partial run is never indistinguishable from a
    # judged pass on the listing surface.
    pass_class: str


class VerdictRow(_VerdictRowOptional):
    """One metadata-only row of ``GET /api/verdicts`` (no criteria/evidence)."""

    date: str
    hash: str
    task_id: str
    title: str
    passed: bool | None
    n_criteria: int
    tier1_passed: bool | None


class Stats(TypedDict):
    """Counts block of ``GET /api/stats`` (before the repo/provenance fields)."""

    total: int
    passed: int
    failed: int
    pass_rate: int
    resolution_records: int


class SkippedRecords(TypedDict):
    """On-disk verdict records the viewer does not serve (JVIEW-010).

    Additive to ``GET /api/stats`` next to the ``resolution_records`` subset
    count: ``count`` lets a client reconcile ``total + count`` against the
    ``verdict.json`` population on disk, and ``names`` (``<date>/<dir>``) makes
    the omission actionable instead of silent. Nothing is guessed: a skipped
    record is never coerced into a row.
    """

    count: int
    names: list[str]


class QaPayload(TypedDict):
    """Payload of ``GET /api/qa``: the ledger path plus its run rows."""

    ledger: str
    runs: list[dict[str, Any]]


class UsageEntry(TypedDict):
    """Per-judgment telemetry block of ``GET /api/verdicts/<date>/<hash>``."""

    date: str
    hash: str
    evaluated_at: float
    rows: int
    steps: list[str]
    tokens_in: int
    tokens_out: int
    cache_read: int
    cache_write: int
    first_ts: float
    last_ts: float
    model: str
    # GR-229: "record" when the model is the verdict record's own, or
    # "config-default" when the record carried no model and the checkout's
    # configured default was used instead — the payload names the fallback.
    model_source: str
    cost_usd: float | None
    priced: bool


class UsageSummary(TypedDict):
    """Aggregate telemetry block of ``GET /api/stats``."""

    judgements: int
    verdicts: int
    unattributed: int
    tokens_in: int
    tokens_out: int
    cache_read: int
    cache_write: int
    cost_usd: float | None
    priced: int
    unpriced: int
    model: str
    # GR-229: "record" when every attributed verdict named its record's own
    # model (all agreeing), "mixed" when the records disagree with each other
    # or with the default, "config-default" when no record carried a model.
    model_source: str
    prices_configured: bool


class ServeArgumentError(ValueError):
    """Raised when ``--repo`` names a path that cannot be browsed."""


def resolve_workdir(repo: str | None = None, fallback: str | None = None) -> str:
    """Resolve which checkout the viewer browses.

    Without ``--repo`` the viewer keeps its original behaviour: the checkout
    containing the working directory (``fallback``, normally the caller's
    ``get_workdir()``).  With ``--repo <path>`` the path is expanded and must
    be an existing directory; when it sits inside a Git work tree it is
    normalized to that work tree's root, because ``.gitreins/`` and
    ``.coding-hermes/board/`` live there.  A directory that is not inside a
    Git repository is used as given, so a checkout holding only judgment
    history stays browsable.
    """
    if not repo:
        return fallback or os.getcwd()
    path = os.path.abspath(os.path.expanduser(repo))
    if not os.path.isdir(path):
        raise ServeArgumentError(f"--repo is not a directory: {path}")
    try:
        identity = resolve_worktree_identity(path)
    except WorktreeResolutionError:
        return path
    return str(identity.worktree_root)


# ── loaders (read from disk on every request => live) ────────────────────────


def _verdict_dir(workdir: str) -> str:
    return os.path.join(workdir, ".gitreins", "history")


def _declared_criteria(value: object) -> list[Any]:
    """The criteria list carried by a verdict field, or ``[]`` when it has none.

    ``task_criteria`` is the criteria text as the task declared it: the field
    ``engine.persist`` stamps on every verdict it writes, and the field
    ``scripts/judgment_viewer.py`` already reads its ``criteria`` from. Only a
    list/tuple is accepted — a record whose field holds one bare string must
    not have its characters counted as criteria.
    """
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _criteria_items(value: object) -> list[Any]:
    """``value`` when it is a list of criterion records, else ``[]``.

    ``evidence.items`` is the verdict's evidence MANIFEST, not its criteria: it
    lists the artifacts collected next to ``verdict.json`` (``name``/``file``/
    ``bytes``/``source`` — the brief, the driver log, the graded patch), and on
    this repository's history every evidence item is an artifact, never a
    criterion. Taking that list verbatim would report an artifact count as a
    criterion count: a plausible number, which is worse than a missing one. The
    fallback therefore fires only for genuinely criteria-shaped entries.
    """
    if not isinstance(value, list):
        return []
    if all(isinstance(entry, dict) and "criterion" in entry for entry in value):
        return list(value)
    return []


def resolution_passed(band: object) -> bool | None:
    """Map a resolution-gate band to the verdict-list pass state.

    REVIEW and ABSTAIN are deliberately indeterminate rather than failures;
    their band remains on the row for clients to display.
    """
    return {
        "RESOLVED": True,
        "UNRESOLVED": False,
        "REVIEW": None,
        "ABSTAIN": None,
    }.get(str(band).upper())


def _verdict_row(day: str, h: str, v: dict[str, Any]) -> VerdictRow:
    """One metadata-only list row for a parsed verdict document."""
    stages = v.get("stages") or {}
    t1 = stages.get("tier1") or {}
    t2 = stages.get("tier2") or {}
    evidence_block = v.get("evidence") or {}
    # REVIEW-GITREINS-033: the structured criteria are not always on the
    # record's top level. A tier-2 judge that answers in prose writes no
    # ``stages.tier2.items`` at all — not one verdict in this repository's
    # history carries them — so the count collapsed to 0 for criteria that
    # were in fact graded and reported in the judge's summary. Two further
    # locations are tried after ``stages.tier2``, in the documented order: a
    # criteria-shaped evidence manifest, then the declared ``task_criteria``
    # list every persisted verdict carries.
    items = (
        v.get("items")
        or t2.get("items")
        or _criteria_items(evidence_block.get("items"))
        or _declared_criteria(v.get("task_criteria"))
        or []
    )
    row: VerdictRow = {
        "date": day,
        "hash": h,
        "task_id": v.get("task_id", "?"),
        "title": v.get("task_title", ""),
        "passed": (
            resolution_passed(v.get("band"))
            if v.get("kind") == KIND_RESOLUTION
            else bool(v.get("passed"))
        ),
        "n_criteria": len(items),
        "tier1_passed": t1.get("passed") if t1 else None,
    }
    # Metadata was added after the first verdict schema; omit it from
    # legacy list rows rather than manufacturing values for old data.
    if "worktree" in v:
        row["worktree"] = v["worktree"]
    if "branch" in v:
        row["branch"] = v["branch"]
    # DF-GITREINS-POC-36: a resolution-gate record says what it is, so a
    # client never has to tell it apart from a judgment by guessing from
    # the missing criteria. Judge verdicts carry no kind => no key here.
    if v.get("kind"):
        row["kind"] = v["kind"]
    if v.get("band"):
        row["band"] = v["band"]
    # GR-232: a degraded partial run must not read as a bare passed=true row.
    if v.get("pass_class"):
        row["pass_class"] = str(v["pass_class"])
    return row


# The cache is keyed by history path, not handler class: test and production
# servers can browse different repositories in the same process.
#
# PERF-4-FU: a metadata-only key of (mtime_ns, size) is defeated by a
# verdict.json rewritten in place with an identical byte size inside the same
# mtime tick — the key is unchanged and the stale cached parse keeps being
# served. The cache entry therefore carries a sha256 content fingerprint of
# the file bytes as the authoritative witness, and the cheap pre-check also
# covers st_ino/st_ctime_ns so the common unchanged file is neither re-read
# nor re-parsed: any rewrite moves ctime, and utime() pinning mtime back
# moves it again, so a same-size same-mtime rewrite always falls through to
# the fingerprint comparison before a parse is reused.
_history_lock = threading.Lock()
_history_cache: dict[str, dict[str, tuple[int, int, int, int, "str | None", Any]]] = {}


def _history_snapshot(workdir: str) -> list[tuple[str, str, Any]]:
    """Stat every directory and verdict on every call; parse only changes.

    A lock covers both the walk and mutation so concurrent requests receive
    independent, consistent inventories. No directory timestamp is a shortcut.
    """
    hist = os.path.abspath(_verdict_dir(workdir))
    with _history_lock:
        old = _history_cache.get(hist, {})
        current: dict[str, tuple[int, int, int, int, "str | None", Any]] = {}
        result: list[tuple[str, str, Any]] = []
        try:
            days = sorted(os.scandir(hist), key=lambda entry: entry.name)
        except OSError:
            days = []
        for day in days:
            try:
                if not stat.S_ISDIR(day.stat().st_mode):
                    continue
                runs = sorted(os.scandir(day.path), key=lambda entry: entry.name)
            except OSError:
                continue
            for run in runs:
                try:
                    if not stat.S_ISDIR(run.stat().st_mode):
                        continue
                    path = os.path.join(run.path, "verdict.json")
                    info = os.stat(path)
                    if not stat.S_ISREG(info.st_mode):
                        continue
                except OSError:
                    continue
                key = (info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns)
                previous = old.get(path)
                value: Any = None
                digest: str | None = None
                if previous is not None and previous[:4] == key:
                    # Identity unchanged since the last read: the cached parse
                    # is still the file's content — no read, no parse.
                    value = previous[5]
                    digest = previous[4]
                else:
                    try:
                        with open(path, "rb") as fh:
                            data = fh.read()
                        digest = hashlib.sha256(data).hexdigest()
                        if (
                            previous is not None
                            and previous[4] is not None
                            and previous[:2] == (info.st_mtime_ns, info.st_size)
                            and previous[4] == digest
                        ):
                            # Content identical (e.g. a ctime-only touch): the
                            # cached parse remains valid.
                            value = previous[5]
                        else:
                            value = json.loads(data)
                    except Exception:
                        value = None
                current[path] = (*key, digest, value)
                result.append((day.name, run.name, value))
        _history_cache[hist] = current
        return result


def _history_records(hist: str) -> list[tuple[str, str, str]]:
    """``(day, name, verdict_path)`` for every on-disk verdict record, sorted.

    "Record" means a directory holding a ``verdict.json`` — the same file the
    row loader reads. This is the ONE walk both the served rows and the
    skipped-record disclosure are derived from, so ``total + skipped`` cannot
    drift from the corpus: a second, independent walk is exactly how a drop
    list stops describing the list it exists to report (JVIEW-010). Entries
    that hold no ``verdict.json`` are not records and are not walked.
    """
    records: list[tuple[str, str, str]] = []
    if not os.path.isdir(hist):
        return records
    for day in sorted(os.listdir(hist)):
        ddir = os.path.join(hist, day)
        if not os.path.isdir(ddir):
            continue
        for name in sorted(os.listdir(ddir)):
            vpath = os.path.join(ddir, name, "verdict.json")
            if os.path.isfile(vpath):
                records.append((day, name, vpath))
    return records


def _scan_verdicts(
    workdir: str,
    *,
    quality_records: list[dict[str, Any]] | None = None,
    snapshot: list[tuple[str, str, Any]] | None = None,
    stamps: list[tuple[str, str, float]] | None = None,
    record_usage: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[VerdictRow], list[str]]:
    """Every servable row, plus the ``<date>/<dir>`` names of the records NOT served.

    A record is servable when its date directory and its own name are the
    shapes the detail route validates (``YYYY-MM-DD`` / hash digest) AND its
    ``verdict.json`` parses as a JSON object. Everything else is disclosed by
    name rather than dropped in silence — and never guessed at: a
    non-hash-suffix directory (``2026-11-22/3402865f-token-cap-partial``) or an
    unreadable record is reported, not coerced into a row.
    """
    rows: list[VerdictRow] = []
    skipped: list[str] = []
    for day, name, value in snapshot if snapshot is not None else _history_snapshot(workdir):
        label = f"{day}/{name}"
        if not _DATE_RE.match(day) or not _HASH_RE.match(name):
            skipped.append(label)
            continue
        if not isinstance(value, dict):
            skipped.append(label)
            continue
        rows.append(_verdict_row(day, name, value))
        if stamps is not None:
            epoch = _epoch(value.get("evaluated_at"))
            if epoch is not None:
                stamps.append((day, name, epoch))
        if record_usage is not None:
            record_usage.update(verdict_usage_records(workdir, [(day, name, value)]))
        if quality_records is not None:
            quality_records.append(value)
    return rows, skipped


def list_verdicts(workdir: str) -> list[VerdictRow]:
    """Every verdict under ``workdir`` as a metadata-only row (oldest day first)."""
    return _scan_verdicts(workdir)[0]


def _skipped_records(names: list[str]) -> SkippedRecords:
    """Shape the disclosure payload from a scan's skip list (additive to stats)."""
    return {"count": len(names), "names": names}


def skipped_verdict_records(workdir: str) -> SkippedRecords:
    """``{count, names}`` for every on-disk record the viewer does not serve."""
    return _skipped_records(_scan_verdicts(workdir)[1])


def load_verdict(workdir: str, date: str, h: str) -> dict[str, Any] | None:
    """Full verdict record for a date/hash pair, or ``None`` when it is unknown."""
    if not _DATE_RE.match(date) or not _HASH_RE.match(h):
        return None
    vpath = os.path.join(_verdict_dir(workdir), date, h, "verdict.json")
    if not os.path.isfile(vpath):
        return None
    try:
        with open(vpath) as fh:
            value = json.load(fh)
    except Exception:
        return None
    return cast(dict[str, Any], value)


def load_verdict_evidence(workdir: str, date: str, h: str, name: str) -> tuple[str, str] | None:
    """``(filename, text)`` for one evidence artifact of a verdict, else ``None``.

    The artifact must be declared by the verdict's own manifest (see
    :mod:`engine.evidence`), so an unknown ``name`` is a 404 and the served path
    can never leave the verdict directory.
    """
    verdict = load_verdict(workdir, date, h)
    if verdict is None:
        return None
    return evidence.read_evidence(os.path.join(_verdict_dir(workdir), date, h), verdict, name)


def board_status(workdir: str) -> dict[str, Any]:
    """Whether the browsed checkout carries a coding-hermes fleet board.

    ``.coding-hermes/board/`` is a Hermes scheduler artifact: a plain
    ``pip install gitreins`` + ``install``/``init`` checkout has none, and
    most of gitreins works without one.  The board routes keep their
    documented contract in that case (``200`` with an empty list — never a
    ``500``, and never a ``404`` that would blank the viewer, whose boot
    fetches every ``/api/*`` route in one ``Promise.all``).  This block is how
    a client tells "no board here" from "board is empty".
    """
    path = os.path.join(os.path.abspath(workdir), ".coding-hermes", "board")
    configured = os.path.isdir(path)
    return {
        "configured": configured,
        "path": path,
        "message": "" if configured else BOARD_NOT_CONFIGURED,
    }


def load_jsonl(workdir: str, name: str, limit: int = 2000) -> list[Any]:
    """Last ``limit`` parses of board file ``name`` (rows are any JSON value)."""

    try:
        path = board_file_path(workdir, name)
    except (WorktreeResolutionError, OSError, ValueError):
        # A browsed checkout (--repo) may hold judgments but no coding-hermes
        # board: an absent board is an empty list, never a 500.  The same
        # holds for a checkout that has no board directory at all (a plain
        # `pip install gitreins` repo) — see board_status() for how a client
        # tells "no board here" from "board is empty"; the routes stay 200 so
        # the viewer's parallel fetch cannot blank the page.
        return []
    rows: list[Any] = []
    if os.path.isfile(path):
        with open(path) as f:
            lines = f.readlines()[-limit:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def load_ticks(project: str, limit: int = 500) -> list[dict[str, Any]]:
    """Tick rows for ``project`` from the host scheduler ledger (read-only)."""
    if not os.path.exists(TICKS_DB):
        return []
    try:
        db = sqlite3.connect(f"file:{TICKS_DB}?mode=ro", uri=True)
        rows = db.execute(
            "SELECT id, spawned_at, status, outcome, commits, files_changed,"
            " round(cost_usd,2), substr(coalesce(error,''),1,160)"
            " FROM ticks WHERE project_name=? ORDER BY spawned_at DESC LIMIT ?",
            (project, limit),
        ).fetchall()
        db.close()
    except Exception:
        return []
    keys = ["id", "spawned_at", "status", "outcome", "commits", "files", "cost", "error"]
    return [dict(zip(keys, r)) for r in rows]


def load_qa(workdir: str, limit: int = 200) -> QaPayload:
    """QA run ledger rows (oldest-first, newest ``limit`` kept) plus its path.

    A missing, unreadable or half-garbage ledger is an empty run list, never a
    500 — the same contract as :func:`load_ticks`.
    """
    ledger = qa_ledger.qa_ledger_path(workdir)
    try:
        rows = qa_ledger.list_rows(workdir, path=ledger)[-limit:]
    except Exception:
        return {"ledger": ledger, "runs": []}
    return {"ledger": ledger, "runs": rows}


def stats(verdicts: list[VerdictRow]) -> Stats:
    """Counts block for ``GET /api/stats`` (``pass_rate`` is an integer percent).

    ``total`` includes every listed record. Resolution bands use
    :func:`resolution_passed`, the same mapping exposed on ``/api/verdicts``;
    REVIEW/ABSTAIN count toward total but neither pass nor fail.
    """
    outcomes = [
        resolution_passed(v.get("band")) if v.get("kind") == KIND_RESOLUTION else v["passed"]
        for v in verdicts
    ]
    n_pass = sum(outcome is True for outcome in outcomes)
    n_fail = sum(outcome is False for outcome in outcomes)
    n_graded = n_pass + n_fail
    return {
        "total": len(verdicts),
        "passed": n_pass,
        "failed": n_fail,
        "pass_rate": round(100 * n_pass / n_graded) if n_graded else 0,
        "resolution_records": sum(1 for v in verdicts if v.get("kind") == KIND_RESOLUTION),
    }


# ── per-judgment telemetry (JVIEW-006) ───────────────────────────────────────


def verdict_stamps(
    workdir: str, snapshot: list[tuple[str, str, Any]] | None = None
) -> list[tuple[str, str, float]]:
    """``(date, hash, evaluated_at_epoch)`` for every verdict that records one."""
    stamps: list[tuple[str, str, float]] = []
    for day, h, record in snapshot if snapshot is not None else _history_snapshot(workdir):
        if not _DATE_RE.match(day) or not _HASH_RE.match(h) or not isinstance(record, dict):
            continue
        epoch = _epoch(record.get("evaluated_at"))
        if epoch is not None:
            stamps.append((day, h, epoch))
    return stamps


def verdict_usage_records(
    workdir: str, snapshot: list[tuple[str, str, Any]] | None = None
) -> dict[str, dict[str, Any]]:
    """Per-verdict usage truth each stored verdict record carries (GR-229).

    Returns ``{"<date>/<hash>": fields}`` where ``fields`` are the record's own
    measurements — ``model``, ``input_tokens`` (served as ``tokens_in``),
    ``output_tokens`` (served as ``tokens_out``) and ``cost_usd`` — present
    only when the record actually carries them, plus ``evaluated_at`` (the
    epoch the attribution keys need). A resolution-gate record nests those
    fields under ``record["verdict"]`` (engine/persist.py), so they are read
    there first and from the top level as a legacy/synthetic fallback. A
    malformed record or one without any of
    these fields contributes no key, so the merge stays additive: records that
    predate record-level usage keep their telemetry-only aggregation.
    """
    records: dict[str, dict[str, Any]] = {}
    for day, h, record in snapshot if snapshot is not None else _history_snapshot(workdir):
        if not _DATE_RE.match(day) or not _HASH_RE.match(h) or not isinstance(record, dict):
            continue
        nested = record.get("verdict")
        if not isinstance(nested, dict):
            nested = {}

        def own(field: str, *parents: dict[str, Any]) -> Any:
            for parent in parents:
                value = parent.get(field)
                if value is not None:
                    return value
            return None

        fields: dict[str, Any] = {}
        epoch = _epoch(record.get("evaluated_at"))
        if epoch is not None:
            fields["evaluated_at"] = epoch
        model = own("model", nested, record)
        if isinstance(model, str) and model:
            fields["model"] = model
        for field, key in (("input_tokens", "tokens_in"), ("output_tokens", "tokens_out")):
            value = own(field, nested, record)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                fields[key] = int(value)
        cost = own("cost_usd", nested, record)
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            fields["cost_usd"] = float(cost)
        if fields:
            records[f"{day}/{h}"] = fields
    return records


def _epoch(value: Any) -> float | None:  # noqa: ANN401
    """Epoch seconds for an ISO-8601 stamp; naive stamps are read as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def load_usage(
    workdir: str,
    snapshot: list[tuple[str, str, Any]] | None = None,
    total: int | None = None,
    stamps: list[tuple[str, str, float]] | None = None,
    record_usage: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, UsageEntry], UsageSummary]:
    """Attributed usage per verdict plus the aggregate the stats header shows.

    Attribution is by time (the telemetry carries no task id) and each line is
    charged to at most one verdict — see :mod:`engine.usage`. Each verdict's
    own record is then consulted (GR-229): a record's ``model``/tokens/``cost_usd``
    are the verdict's own measurements and win over the time-attributed
    estimate, with the config default model used only when the record carries
    no model (the payload names that fallback via ``model_source``).
    """
    if snapshot is None:
        snapshot = _history_snapshot(workdir)
    prices = usage.load_price_config(workdir)
    rows = usage.load_usage_rows(workdir)
    index = usage.attribute_rows(
        stamps if stamps is not None else verdict_stamps(workdir, snapshot), rows, prices
    )
    index = usage.merge_record_usage(
        index,
        record_usage if record_usage is not None else verdict_usage_records(workdir, snapshot),
        default_model=str(prices.get("model", "")),
    )
    if total is None:
        total = len(_scan_verdicts(workdir, snapshot=snapshot)[0])
    summary = usage.summarize(index, prices, total_verdicts=total)
    # The usage engine intentionally exposes JSON-shaped dicts.  These casts
    # describe the already-established public payload boundary and are runtime
    # no-ops; the TypedDicts above document the keys served by this module.
    return cast(dict[str, UsageEntry], index), cast(UsageSummary, summary)


# ── HTML viewer (hash-route SPA; fetches /api/* live) ───────────────────────

_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>GitReins — Judgment Browser</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
html{-webkit-text-size-adjust:100%}
body{background:#0f0f1a;color:#e0e0e0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:12px;line-height:1.5}
h1{font-size:clamp(22px,6vw,36px);background:linear-gradient(135deg,#f7971e,#ffd200);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.sub{color:#8a8aa3;font-size:13px;margin:2px 0 14px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:14px}
@media(min-width:600px){.grid{grid-template-columns:repeat(5,1fr)}body{padding:20px}}
.stat{background:#1a1a2e;border:1px solid #2a2a3e;border-radius:10px;padding:10px;text-align:center}
.stat .n{font-size:clamp(19px,5vw,26px);font-weight:800;color:#4ade80;display:block}
.stat .l{font-size:10px;color:#8a8aa3;text-transform:uppercase;letter-spacing:.5px}
.stat .u{font-size:10px;color:#5a5a75;display:block;margin-top:2px}
.tabs{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap;align-items:center}
.tab{background:#12121f;border:1px solid #2a2a3e;border-radius:20px;padding:5px 14px;font-size:12px;cursor:pointer;color:#8a8aa3}
.tab.active{background:#166534;color:#4ade80;border-color:#166534}
.tab input{background:#12121f;border:1px solid #2a2a3e;border-radius:16px;color:#e0e0e0;padding:5px 12px;font-size:12px;width:150px;outline:none}
.row{display:block;width:100%;text-align:left;font:inherit;color:inherit;background:#1a1a2e;border:1px solid #2a2a3e;border-radius:10px;padding:10px 12px;margin-bottom:7px;cursor:pointer}
.row:hover{border-color:#4a4a6a}
.row .meta{display:block}
:focus-visible,.tab input:focus-visible{outline:2px solid #ffd200;outline-offset:2px}
.top{display:flex;justify-content:space-between;gap:8px;align-items:baseline;flex-wrap:wrap}
.task{font-weight:700;color:#60a5fa;font-size:13px}
.title{color:#c4c4d8;font-size:12px;flex:1;min-width:120px}
.badge{padding:2px 9px;border-radius:20px;font-size:10px;font-weight:800;white-space:nowrap}
.pass{background:#166534;color:#4ade80}.fail{background:#3b0820;color:#f472b6}
.mute{background:#12121f;color:#8a8aa3}
.warn{background:#3b1e08;color:#f59e0b}
.meta{color:#5a5a75;font-size:10.5px;margin-top:3px;font-family:ui-monospace,Menlo,monospace}
h2{font-size:16px;color:#ffd200;margin:18px 0 8px}
.panel{background:#1a1a2e;border:1px solid #2a2a3e;border-radius:12px;padding:10px 12px;max-height:420px;overflow-y:auto}
.ev{border-bottom:1px solid #1f1f33;padding:6px 2px;font-size:11.5px;display:flex;gap:8px;flex-wrap:wrap}
.ts{color:#5a5a75;font-family:ui-monospace,Menlo,monospace;white-space:nowrap}
.t{color:#a78bfa;min-width:90px}.k{color:#60a5fa}.v{color:#c4c4d8}
#detail{display:none;background:#12121f;border:1px solid #4a4a6a;border-radius:12px;padding:14px;margin:10px 0}
#detail h3{color:#ffd200;font-size:15px;margin-bottom:6px}
.crit{margin:8px 0;padding:8px 10px;background:#1a1a2e;border-radius:8px;border-left:3px solid #2a2a3e}
.crit.p{border-left-color:#4ade80}.crit.f{border-left-color:#f472b6}
.crit .c{font-size:12.5px;font-weight:600}.crit .d{font-size:11.5px;color:#9a9ab3;margin-top:4px;white-space:pre-wrap}
pre{background:#0a0a14;border:1px solid #2a2a3e;border-radius:8px;padding:10px;font-size:10.5px;overflow-x:auto;-webkit-overflow-scrolling:touch;margin:8px 0;white-space:pre-wrap}
.sec{color:#60a5fa;font-size:12px;text-transform:uppercase;letter-spacing:.5px;margin:12px 0 4px}
.close{float:right;background:#2a2a3e;color:#e0e0e0;border:none;border-radius:6px;padding:4px 10px;cursor:pointer;font-size:12px}
footer{text-align:center;color:#5a5a75;font-size:10.5px;padding:14px 0 6px}
a{color:#60a5fa}
</style></head><body>
<h1>⚖️ Judgment Browser</h1>
<div class="sub" id="sub"></div>
<div class="sub" id="skipped"></div>
<div class="grid" id="stats"></div>
<div class="sub" id="countExplanation"></div>
<div class="tabs">
<button type="button" class="tab active" data-f="all" aria-pressed="true">All</button>
<button type="button" class="tab" data-f="pass" aria-pressed="false">PASS</button>
<button type="button" class="tab" data-f="fail" aria-pressed="false">FAIL</button>
<div class="tab"><input id="q" placeholder="search task…"></div>
<div class="tab mute" id="livehint" title="Data is re-read from disk on every request — refresh to see new judgments">live · refresh for new</div>
</div>
<div id="list"></div>
<div id="detail"></div>
<h2>🕰️ Board Event Timeline</h2><div class="panel" id="evlist"></div>
<h2>🖥️ Scheduler Ticks</h2><div class="panel" id="ticklist"></div>
<h2>🧪 QA Runs</h2><div class="panel" id="qalist"></div>
<footer>gitreins serve · live reads from .gitreins/history + board + scheduler ledger + QA ledger</footer>
<script>
const esc=s=>{const d=document.createElement('div');d.textContent=s==null?'':String(s);return d.innerHTML};
const badge=v=>v?'<span class="badge pass">PASS</span>':'<span class="badge fail">FAIL</span>';
const kindBadge=v=>v.kind==='resolution'?'<span class="badge mute">'+esc(v.band||'resolution')+'</span>':badge(v.passed);
let V=[],filter='all',q='',CUR=null;
async function j(url){const r=await fetch(url);if(!r.ok)throw new Error(url);return r.json()}
async function boot(){
  const [st,vs,ev,tk,qa]=await Promise.all([j('/api/stats'),j('/api/verdicts'),j('/api/events'),j('/api/ticks'),j('/api/qa')]);
  V=vs.verdicts;
  document.getElementById('sub').textContent=st.repo+' · live view · '+st.generated;
  document.getElementById('sub').title=st.path||'';
  // JVIEW-010: names the records the viewer cannot serve, so the header total
  // is never read as the whole on-disk corpus. Nothing is guessed here — the
  // server only reports directories it declined to serve by name.
  const sk=st.skipped_records||{count:0,names:[]};
  document.getElementById('skipped').innerHTML=sk.count
    ? '<span class="badge warn" title="'+esc((sk.names||[]).join(', '))+'">'+
      sk.count+' verdict record(s) not served — directory is not a hash digest</span>'
    : '';
  // Counts and tabs use the same list response, even if history changes between requests.
  const passed=V.filter(v=>v.passed===true).length;
  const failed=V.filter(v=>v.passed===false).length;
  const resolutions=V.filter(v=>v.kind==='resolution').length;
  const ungraded=V.length-passed-failed;
  document.getElementById('countExplanation').textContent=
    'Includes '+resolutions+' resolution records; '+ungraded+
    ' records count toward total but neither pass nor fail. Search filters the rows, not the header.';
  document.getElementById('stats').innerHTML=
    '<div class="stat"><span class="n">'+V.length+'</span><span class="l">Judgments</span></div>'+
    '<div class="stat"><span class="n">'+passed+'</span><span class="l">Passed</span></div>'+
    '<div class="stat"><span class="n">'+failed+'</span><span class="l">Failed (gates held)</span></div>'+
    '<div class="stat"><span class="n">'+(passed+failed?Math.round(100*passed/(passed+failed)):0)+'%</span><span class="l">Pass rate</span></div>'+
    spendCard(st.usage);
  render();
  document.getElementById('evlist').innerHTML=(ev.events||[]).slice().reverse().map(e=>{
    let d={};try{d=JSON.parse(e.detail||'{}')}catch(_){}
    return '<div class="ev"><span class="ts">'+esc((e.timestamp||'').slice(0,16))+'</span><span class="t">'+
    esc(e.event_type)+'</span><span class="k">'+esc(e.task_id||'')+'</span><span class="v">'+
    (d.commit?esc(String(d.commit).slice(0,8))+' ':'')+esc(d.verdict||'')+(d.tick?' · tick '+esc(d.tick):'')+'</span></div>';
  }).join('');
  document.getElementById('ticklist').innerHTML=(tk.ticks||[]).map(t=>{
    const ok=t.status=='completed'&&t.outcome=='committed';
    const dot=ok?'🟢 committed':(t.status=='completed'?'🟡 '+esc(t.outcome||t.status):'🔴 '+esc(t.status));
    return '<div class="ev"><span class="ts">'+esc((t.spawned_at||'').slice(0,16))+'</span><span class="t">'+dot+
    '</span><span class="v">'+(t.commits||0)+' commits · '+(t.files||0)+' files · $'+esc(t.cost==null?'0':t.cost)+
    (t.error?' · '+esc(t.error):'')+'</span></div>';
  }).join('')||'<p style="color:#5a5a75;font-size:12px">'+(tk.project?'no scheduler ticks recorded for '+esc(tk.project):'no scheduler project selected (start with --project <name>)')+'</p>';
  document.getElementById('qalist').innerHTML=(qa.runs||[]).map(r=>{
    const v=String(r.verdict||'').toUpperCase();
    const cls=v==='PASS'?'pass':(v==='FAIL'?'fail':'mute');
    const icon=v==='PASS'?'\u2705':(v==='FAIL'?'\u274c':'\u00b7');
    const cells=r.cells&&typeof r.cells==='object'?Object.values(r.cells):[];
    const np=cells.filter(c=>['pass','passed','ok'].includes(String(c).toLowerCase())).length;
    const nf=cells.filter(c=>['fail','failed','error'].includes(String(c).toLowerCase())).length;
    const graded=np+nf;
    const cellsTxt=graded?('cells '+np+'/'+graded+' passed'):'no graded cells';
    const bits=[];
    if(typeof r.exit_code==='number')bits.push('exit '+r.exit_code);
    if(r.commit)bits.push('commit '+esc(String(r.commit).slice(0,7)));
    return '<div class="ev"><span class="ts">'+esc((r.ts||'').slice(0,16))+'</span>'+
    '<span class="badge '+cls+'">'+icon+' '+esc(v||'?')+'</span><span class="t">'+esc(r.kind||'?')+
    '</span><span class="v">'+esc(cellsTxt)+(bits.length?' \u00b7 '+bits.join(' \u00b7 '):'')+'</span></div>';
  }).join('')||'<p style="color:#5a5a75;font-size:12px">no QA runs recorded (ledger: '+esc(qa.ledger||'')+')</p>';
  if((qa.runs||[]).length)document.getElementById('qalist').innerHTML+='<p style="color:#5a5a75;font-size:12px">ledger: '+esc(qa.ledger||'')+'</p>';
}
function money(usd){return '$'+(Number(usd)||0).toFixed(2)}
function costBadge(v){
  const u=v.usage;if(!u)return '';
  if(u.priced)return ' <span class="badge mute" title="judge cost — the cost_usd on the verdict record, or usage.jsonl at the rates configured in .gitreins/config.yaml">$'+Number(u.cost_usd).toFixed(4)+'</span>';
  return ' <span class="badge warn" title="traceable telemetry but no price configured and no cost on the record">cost unpriced</span>';
}
function spendCard(u){
  if(!u)return '<div class="stat"><span class="n">—</span><span class="l">Judge spend</span></div>';
  const priced=u.priced>0;
  const head=priced?money(u.cost_usd):'unpriced';
  const sub=priced
    ? (u.priced+' priced'+(u.prices_configured?'':' (record cost)')+' · '+u.unpriced+' unpriced')
    : 'tokens only · set usage.price_per_1m_input/_output';
  return '<div class="stat" title="'+esc(sub)+'"><span class="n">'+head+'</span><span class="l">Judge spend</span>'+
    '<span class="u">'+u.judgements+'/'+u.verdicts+' judgments · '+
    Math.round((u.tokens_in||0)/1000)+'k in / '+Math.round((u.tokens_out||0)/1000)+'k out'+
    (u.unattributed?' · '+u.unattributed+' no telemetry':'')+'</span></div>';
}
function telemetry(v){
  const u=v.usage;if(!u)return '';
  const cost=u.priced?('$'+Number(u.cost_usd).toFixed(4)+' · '+esc(u.model||'configured rates')):'unpriced (no cost on the record; cost needs usage.price_per_1m_input/_output)';
  return '<div class="sec">Judge telemetry</div><div class="meta">'+u.rows+' line(s) from usage.jsonl · '+
    (u.tokens_in||0)+' tokens in / '+(u.tokens_out||0)+' out'+
    ((u.cache_read||0)?' · '+u.cache_read+' cache read':'')+
    (u.steps&&u.steps.length?' · steps: '+esc(u.steps.join(', ')):'')+'</div>'+
    '<div class="meta">cost: '+cost+'</div>';
}
function render(){
  const rows=V.filter(v=>(filter==='all'||v.passed===(filter==='pass'))&&(!q||(v.task_id+' '+v.title).toLowerCase().includes(q)));
  document.getElementById('list').innerHTML=rows.map(v=>{
    const origin=[v.worktree?'worktree: '+v.worktree:'',v.branch?'branch: '+v.branch:''].filter(Boolean).join(' · ');
    return '<button type="button" class="row" onclick="show(\\''+v.date+'\\',\\''+v.hash+'\\')">'+
    '<span class="top"><span class="task">'+esc(v.task_id)+'</span><span class="title">'+esc(v.title)+'</span>'+kindBadge(v)+'</span>'+
    '<span class="meta">'+v.date+' · '+v.hash+' · '+esc(v.kind==='resolution'?'resolution gate record':(v.n_criteria+' criteria · tier1: '+(v.tier1_passed==null?'—':(v.tier1_passed?'PASS':'FAIL'))))+'</span>'+
    (origin?'<span class="meta">'+esc(origin)+'</span>':'')+'</button>';
  }).join('')
    ||'<p style="color:#5a5a75;font-size:13px">no judgments match</p>';
}
async function show(date,hash){
  const r=await fetch('/api/verdicts/'+date+'/'+hash);if(!r.ok)return;
  const v=await r.json();
  const stages=v.stages||{};const t1=stages.tier1||{};const t2=stages.tier2||{};
  const items=v.items||(t2.items||[]);
  const origin=[v.worktree?'worktree: '+v.worktree:'',v.branch?'branch: '+v.branch:''].filter(Boolean).join(' · ');
  const d=document.getElementById('detail');
  d.innerHTML='<button class="close" onclick="document.getElementById(\\'detail\\').style.display=\\'none\\'">✕ close</button>'+
   '<h3>'+esc(v.task_id||'?')+' — '+esc(v.task_title||'')+'</h3>'+
   '<div style="color:#8a8aa3;font-size:11px">'+date+' · '+hash+' · '+(v.kind==='resolution'?('resolution gate · band '+esc(v.band||'?')):('overall '+(v.passed?'PASS':'FAIL')))+
   costBadge(v)+'</div>'+
   (origin?'<div class="meta">'+esc(origin)+'</div>':'')+
   '<div class="sec">Criteria ('+items.length+')</div>'+
   (items.map(it=>'<div class="crit '+(it.status=='PASS'?'p':'f')+'"><div class="c">'+(it.status=='PASS'?'✅':'❌')+' '+esc(it.criterion)+'</div><div class="d">'+esc(it.detail)+'</div></div>').join('')
   ||'<p style="color:#5a5a75;font-size:12px">no per-criterion items recorded</p>')+
   ((t1.summary)?'<div class="sec">Tier 1 — static gates</div><pre>'+esc(t1.summary)+'</pre>':'')+
   ((t2.summary)?'<div class="sec">Tier 2 — judge summary</div><pre>'+esc(t2.summary)+'</pre>':'')+
   (v.summary?'<div class="sec">Verdict summary</div><pre>'+esc(v.summary)+'</pre>':'')+
   telemetry(v)+
   evidenceSection(v);
  CUR={date:date,hash:hash,items:(v.evidence&&v.evidence.items)||[]};
  d.style.display='block';d.scrollIntoView({behavior:'smooth',block:'start'});
}
function evidenceSection(v){
  const ev=(v.evidence&&v.evidence.items)||[];
  if(!ev.length)return '<div class="sec">Evidence</div><p style="color:#5a5a75;font-size:12px">no worker evidence recorded for this verdict (the brief, driver-log tail and graded patch are collected at task complete)</p>';
  const patchNote=ev.some(it=>it.name==='patch'||it.file==='commit.patch')
    ? '<p style="color:#5a5a75;font-size:12px">commit.patch is the diff of the commit the verdict stamped ONLY — it is NOT necessarily the full task fix. If the fix landed before the stamped tip, inspect the stamped tip and its ancestors (for example `git log` on that tip, or the product commit named on the row).</p>'
    : '';
  return '<div class="sec">Evidence ('+ev.length+')</div>'+ev.map((it,i)=>
    '<div class="ev"><span class="t">'+esc(it.label||it.name)+'</span><span class="v">'+(it.bytes||0)+' B'+
    (it.truncated?' \u00b7 truncated':'')+(it.source?' \u00b7 '+esc(it.source):'')+
    '</span><button class="close" style="float:none" onclick="evload('+i+')">load</button>'+
    '<pre id="ev'+i+'" style="display:none"></pre></div>').join('')+patchNote;
}
async function evload(i){
  const it=CUR&&CUR.items?CUR.items[i]:null;if(!it)return;
  const pre=document.getElementById('ev'+i);if(!pre)return;
  if(pre.style.display==='block'){pre.style.display='none';return;}
  const r=await fetch('/api/verdicts/'+CUR.date+'/'+CUR.hash+'/evidence/'+encodeURIComponent(it.name));
  pre.textContent=r.ok?await r.text():'unavailable';pre.style.display='block';
}
document.querySelectorAll('.tab[data-f]').forEach(t=>t.onclick=()=>{document.querySelectorAll('.tab[data-f]').forEach(x=>{x.classList.remove('active');x.setAttribute('aria-pressed','false')});t.classList.add('active');t.setAttribute('aria-pressed','true');filter=t.dataset.f;render()});
document.getElementById('q').oninput=e=>{q=e.target.value.toLowerCase();render()};
boot();
</script></body></html>"""


# ── HTTP server ──────────────────────────────────────────────────────────────


class Handler(BaseHTTPRequestHandler):
    # Class-level config: ``serve()`` sets both before the socket is bound.
    workdir: str = "."
    project: str = ""

    def _send(
        self, code: int, body: bytes, ctype: str, extra_headers: dict[str, str] | None = None
    ) -> None:
        self._metric_status = code
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: object, code: int = 200) -> None:
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _api_verdict_detail(self, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        if len(parts) == 6 and parts[4] == "evidence":
            # Worker evidence artifact (JVIEW-005). The manifest decides
            # what exists, so a name the verdict does not declare is a
            # 404 and no unlisted file is ever served.
            artifact = load_verdict_evidence(self.workdir, parts[2], parts[3], parts[5])
            if artifact is None:
                self._json({"error": "not found"}, 404)
                return
            filename, text = artifact
            self._send(
                200,
                text.encode(),
                "text/plain; charset=utf-8",
                extra_headers={"X-Gitreins-Evidence": filename},
            )
            return
        if len(parts) != 4:
            self._json({"error": "use /api/verdicts/<date>/<hash>"}, 400)
            return
        v = load_verdict(self.workdir, parts[2], parts[3])
        if v is None:
            self._json({"error": "not found"}, 404)
            return
        # Per-judgment telemetry is joined on the way out (JVIEW-006):
        # the stored verdict.json is served verbatim otherwise, and a
        # verdict with no traceable usage rows simply has no block.
        index, _summary = load_usage(self.workdir)
        entry = index.get(f"{parts[2]}/{parts[3]}")
        if entry:
            v = {**v, "usage": entry}
        self._json(v)

    def _dispatch_api(self, path: str) -> bool:
        """Serve an /api/* route. Returns False when the path is not an API route."""
        if path == "/metrics":
            repo = os.path.basename(os.path.abspath(self.workdir))
            verdict_stats = stats(list_verdicts(self.workdir))
            VERDICTS_TOTAL.labels(repo=repo).set(verdict_stats["total"])
            VERDICTS_FAILED_TOTAL.labels(repo=repo).set(verdict_stats["failed"])
            _refresh_job_store_metrics()
            _refresh_history_metrics(repo, self.workdir)
            self._send(200, generate_latest(REGISTRY), CONTENT_TYPE_LATEST)
        elif path == "/health":
            # REVIEW-GITREINS-022: a supervisor, container healthcheck or
            # smoke test had to guess at /api/stats — a full aggregation of
            # every verdict in the repo — to answer "is it up?". This is the
            # cheap probe: no verdict scan, no usage load, just liveness,
            # the process's own version and the tree it is serving.
            self._json(
                {
                    "status": "ok",
                    "version": __version__,
                    "repo": os.path.basename(os.path.abspath(self.workdir)),
                    "path": os.path.abspath(self.workdir),
                }
            )
        elif path == "/api/stats":
            # One scan feeds both the row aggregation and the skipped-record
            # disclosure: deriving them from separate walks is how the two
            # could disagree about a corpus that changed between them.
            quality_records: list[dict[str, Any]] = []
            stamps: list[tuple[str, str, float]] = []
            record_usage: dict[str, dict[str, Any]] = {}
            snapshot = _history_snapshot(self.workdir)
            vs, skipped = _scan_verdicts(
                self.workdir,
                quality_records=quality_records,
                snapshot=snapshot,
                stamps=stamps,
                record_usage=record_usage,
            )
            _index, usage_summary = load_usage(
                self.workdir, snapshot, len(vs), stamps, record_usage
            )

            self._json(
                {
                    **stats(vs),
                    # JVIEW-010: additive disclosure next to the
                    # ``resolution_records`` subset count, so a client can
                    # reconcile ``total + skipped_records.count`` against the
                    # on-disk ``verdict.json`` population instead of reading a
                    # silently short list.
                    "skipped_records": _skipped_records(skipped),
                    "usage": usage_summary,
                    # GR-210: review-quality telemetry per lane — finding-rate
                    # leniency outliers and slip-through — computed from the
                    # SAME scanned records (no second walk, no LLM, no clock),
                    # so a reader answers "how is the review doing" from the
                    # API instead of importing the engine. Additive: a corpus
                    # with no review facts yields a well-formed empty report.
                    "review_quality": review_quality_report(quality_records),
                    "board": board_status(self.workdir),
                    "repo": os.path.basename(os.path.abspath(self.workdir)),
                    "path": os.path.abspath(self.workdir),
                    "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                }
            )
        elif path == "/api/verdicts":
            self._json({"verdicts": list_verdicts(self.workdir)})
        elif path.startswith("/api/verdicts/"):
            self._api_verdict_detail(path)
        elif path == "/api/tasks":
            self._json({"tasks": load_jsonl(self.workdir, "tasks.jsonl")})
        elif path == "/api/events":
            self._json({"events": load_jsonl(self.workdir, "events.jsonl")})
        elif path == "/api/ticks":
            # Host-coupled and opt-in: one scheduler DB per machine, and
            # only the project named by --project has ticks to show.
            self._json(
                {
                    "project": self.project or None,
                    "ticks": load_ticks(self.project) if self.project else [],
                }
            )
        elif path == "/api/qa":
            self._json(load_qa(self.workdir))
        else:
            self._json({"error": "not found"}, 404)
        return True

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        path = self.path.split("?")[0].rstrip("/") or "/"
        route = _route_name(path)
        started = time.perf_counter()
        self._metric_status = 500
        try:
            if path == "/":
                self._send(200, _PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/health" or path == "/metrics" or path.startswith("/api/"):
                self._dispatch_api(path)
            else:
                self._json({"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as e:  # keep the server alive on handler bugs
            self._metric_status = 500
            try:
                self._json({"error": str(e)}, 500)
            except Exception:
                pass
        finally:
            SERVE_HTTP_REQUESTS.labels(
                method="GET", route=route, status_class=f"{self._metric_status // 100}xx"
            ).inc()
            SERVE_HTTP_REQUEST_DURATION.labels(route=route).observe(time.perf_counter() - started)
            SERVE_UP.set(1)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ANN401
        # Quiet by default; the name ``format`` matches http.server's own API.
        if os.environ.get("GITREINS_SERVE_VERBOSE"):
            super().log_message(format, *args)


def serve(
    workdir: str,
    host: str = "127.0.0.1",
    port: int = 8616,
    project: str = "",
    open_browser: bool = False,
) -> None:
    """Serve the judgment browser for ``workdir`` until interrupted.

    ``workdir`` must already be resolved (see :func:`resolve_workdir`);
    ``project`` is the optional scheduler project whose tick ledger is shown.
    """
    Handler.workdir = workdir
    Handler.project = project
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            # A taken port is an operator mistake, not a crash: name the port and
            # the remedy instead of spilling a socketserver traceback. Only the
            # bind is guarded -- serve_forever() below must keep propagating.
            print(f"error: port {port} in use — pick another with --port", file=sys.stderr)
            raise SystemExit(1) from None
        if exc.errno == errno.EACCES:
            # A privileged port (<1024) is also an operator mistake: without root
            # or CAP_NET_BIND_SERVICE the bind is refused with EACCES (surfaced by
            # Python as PermissionError, an OSError subclass). Same treatment --
            # name the remedy on stderr and exit 1 instead of a raw traceback.
            print(
                f"error: port {port} requires root - pick an unprivileged port with --port",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        raise
    # Report the port actually bound (pass --port 0 to let the OS choose one).
    url = f"http://{host}:{httpd.server_address[1]}/"
    print(f"GitReins judgment browser: {url}")
    print(f"repo: {os.path.abspath(workdir)}  (Ctrl-C to stop)")
    # JVIEW-010: a record the viewer does not serve is named on the console
    # whenever there is one, so an operator never reads a short list as the
    # whole corpus. The count reconciles with ``total`` on /api/stats.
    skipped = skipped_verdict_records(workdir)
    if skipped["count"]:
        print(
            f"skipped: {skipped['count']} verdict record(s) not served "
            f"(not a hash-named directory or unreadable): {', '.join(skipped['names'])}"
        )
    print(
        f"scheduler project: {project if project else '(none - pass --project <name> to show ticks)'}"
    )
    board = board_status(workdir)
    if board["configured"]:
        print(f"board: {board['path']}")
    else:
        print(f"board: {BOARD_NOT_CONFIGURED} ({board['path']})")
    if host not in ("127.0.0.1", "localhost", "::1"):
        # Docs (docs/judgment-viewer.md) promise stderr for this warning; the
        # banner above stays on stdout so redirection can separate the two.
        print(
            f"warning: --host {host} serves judgment data over the network with NO "
            "authentication; keep 127.0.0.1 unless the network is trusted",
            file=sys.stderr,
        )
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
