"""HTTP-layer tests for the live judgment viewer server."""

import errno
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import pytest
from collections.abc import Iterator

from engine import job_store
from gitreins import serve

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_perf4_freshness_and_cache_hits(tmp_path: Path) -> None:
    import builtins

    history = tmp_path / ".gitreins" / "history" / "2026-12-01"
    existing = history / "aaaa"
    existing.mkdir(parents=True)
    original_open = builtins.open
    verdict_opens = []

    def counted_open(file, *args, **kwargs):
        if str(file).endswith("verdict.json"):
            verdict_opens.append(str(file))
        return original_open(file, *args, **kwargs)

    with running_server(str(tmp_path)) as address, mock.patch("builtins.open", counted_open):
        assert json.loads(get(address, "/api/stats")[1])["total"] == 0
        (existing / "verdict.json").write_text('{"task_id":"added","passed":true}')
        assert json.loads(get(address, "/api/stats")[1])["total"] == 1
        new = history / "bbbb"
        new.mkdir()
        (new / "verdict.json").write_text('{"task_id":"new","passed":true}')
        assert json.loads(get(address, "/api/stats")[1])["total"] == 2
        (existing / "verdict.json").write_text('{"task_id":"edited-longer","passed":false}')
        detail = json.loads(get(address, "/api/verdicts/2026-12-01/aaaa")[1])
        assert detail["task_id"] == "edited-longer"
        assert json.loads(get(address, "/api/stats")[1])["failed"] == 1
        verdict_opens.clear()
        get(address, "/api/stats")
        assert verdict_opens == []
        get(address, "/api/verdicts/2026-12-01/aaaa")
        assert len(verdict_opens) == 1  # detail deliberately direct-reads its own file
        (new / "verdict.json").unlink()
        assert json.loads(get(address, "/api/stats")[1])["total"] == 1


def test_perf4_stats_cold_single_read_and_concurrent_requests(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import builtins

    history = tmp_path / ".gitreins" / "history" / "2026-12-01"
    for name in ("aaaa", "bbbb", "cccc"):
        entry = history / name
        entry.mkdir(parents=True)
        (entry / "verdict.json").write_text('{"task_id":"test","passed":true}')
    original_open = builtins.open
    opens = []

    def counted_open(file, *args, **kwargs):
        if str(file).endswith("verdict.json"):
            opens.append(str(file))
        return original_open(file, *args, **kwargs)

    with running_server(str(tmp_path)) as address, mock.patch("builtins.open", counted_open):
        assert json.loads(get(address, "/api/stats")[1])["total"] == 3
        assert len(opens) == len(set(opens)) == 3
        opens.clear()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: get(address, "/api/stats"), range(16)))
        assert all(status == 200 and json.loads(body)["total"] == 3 for status, body in results)
        assert opens == []


def test_perf4fu_same_tick_same_size_rewrite_serves_fresh_parse(tmp_path: Path) -> None:
    """PERF-4-FU: a verdict.json rewritten in place with an identical byte
    size inside the same mtime tick must not keep serving the stale cached
    parse. Under the old (mtime_ns, st_size) cache key the pinned mtime makes
    the key identical, so the third request below served the pre-rewrite
    content; the key now carries a sha256 content fingerprint (with
    st_ino/st_ctime_ns in the unchanged-file pre-check), so the rewrite is
    picked up on the very next request.
    """
    import builtins

    verdict_dir = tmp_path / ".gitreins" / "history" / "2026-12-06" / "aaaa1111"
    verdict_dir.mkdir(parents=True)
    verdict = verdict_dir / "verdict.json"
    before = '{"task_id":"before-rewrite","passed":true}'
    after = '{"task_id":"after--rewrite","passed":true}'
    assert len(after) == len(before)  # the rewrite must be byte-length-neutral
    verdict.write_text(before)
    pinned_mtime = verdict.stat().st_mtime_ns

    original_open = builtins.open
    verdict_opens = []

    def counted_open(file, *args, **kwargs):
        if str(file).endswith("verdict.json"):
            verdict_opens.append(str(file))
        return original_open(file, *args, **kwargs)

    with running_server(str(tmp_path)) as address, mock.patch("builtins.open", counted_open):
        rows = json.loads(get(address, "/api/verdicts")[1])["verdicts"]
        assert rows[0]["task_id"] == "before-rewrite"
        assert rows[0]["passed"] is True

        # Rewrite in place, then pin mtime back to the pre-rewrite value: the
        # old cache key (mtime_ns, st_size) is now exactly what it was. The
        # sleep keeps the rewrite in a later coarse-clock tick than the
        # initial write, so the pre-check (which includes ctime) cannot miss
        # it through timestamp granularity alone.
        time.sleep(0.05)
        verdict.write_text(after)
        os.utime(verdict, ns=(pinned_mtime, pinned_mtime))

        rows = json.loads(get(address, "/api/verdicts")[1])["verdicts"]
        assert rows[0]["task_id"] == "after--rewrite"
        assert rows[0]["passed"] is True

        # Stability: with the file unchanged, the next request must neither
        # re-read nor re-parse it (the unchanged-file pre-check short-circuits
        # before the open), and the served rows stay equal.
        verdict_opens.clear()
        rows_again = json.loads(get(address, "/api/verdicts")[1])["verdicts"]
        assert rows_again == rows
        assert verdict_opens == []


EVIDENCE_BRIEF_TEXT = "Deliver the viewer evidence section.\nSecond line of the brief.\n"
EVIDENCE_PATCH_TEXT = "diff --git a/gitreins/serve.py b/gitreins/serve.py\n+evidence\n"

# Judge telemetry fixture: two usage lines before the first verdict and one
# before the second, all inside the window each verdict owns (JVIEW-006).
USAGE_ROWS = [
    {
        "ts": 1788263940.0,
        "tokens_in": 41250,
        "tokens_out": 1863,
        "cache_read": 0,
        "cache_write": 0,
        "step": "ai_eval",
    },
    {
        "ts": 1788263945.0,
        "tokens_in": 50000,
        "tokens_out": 2000,
        "cache_read": 128,
        "cache_write": 0,
        "step": "tier1",
    },
    {
        "ts": 1788350340.0,
        "tokens_in": 9542,
        "tokens_out": 794,
        "cache_read": 0,
        "cache_write": 0,
        "step": "ai_eval",
    },
]
PRICE_CONFIG = "defaults:\n  model: deepseek-v4-flash\nusage:\n  price_per_1m_input: 0.28\n  price_per_1m_output: 0.42\n"


@pytest.fixture()
def repo_fixture(tmp_path: Path) -> dict:
    """Create the smallest repository-shaped judgment viewer fixture."""
    history = tmp_path / ".gitreins" / "history"
    board = tmp_path / ".coding-hermes" / "board"
    history.mkdir(parents=True)
    board.mkdir(parents=True)
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)

    pass_verdict = {
        "task_id": "JVIEW-PASS",
        "task_title": "Passing viewer fixture",
        "passed": True,
        "items": [],
        "stages": {
            "tier1": {"id": "tier1", "passed": True, "summary": "all static gates passed"},
            "tier2": {
                "id": "tier2",
                "passed": True,
                "summary": "fixture judgment passed",
                "items": [
                    {
                        "criterion": "The viewer serves the fixture",
                        "status": "PASS",
                        "detail": "The HTTP layer returned the full record.",
                    }
                ],
            },
        },
        "evaluated_at": "2026-09-01T12:00:00Z",
        "worktree": "/tmp/task-worktree",
        "branch": "gitreins/task/JVIEW-PASS",
        "evidence": {
            "collected_at": "2026-09-01T12:00:01Z",
            "task_id": "JVIEW-PASS",
            "items": [
                {
                    "name": "brief",
                    "label": "Worker brief",
                    "file": "worker-brief.md",
                    "bytes": len(EVIDENCE_BRIEF_TEXT.encode("utf-8")),
                    "truncated": False,
                    "source": "GITREINS_WORKER_BRIEF: /tmp/brief.md",
                },
                {
                    "name": "patch",
                    "label": "Graded patch",
                    "file": "commit.patch",
                    "bytes": len(EVIDENCE_PATCH_TEXT.encode("utf-8")),
                    "truncated": False,
                    "source": "git diff HEAD (working tree)",
                },
            ],
        },
    }
    fail_verdict = {
        "task_id": "JVIEW-FAIL",
        "task_title": "Failing viewer fixture",
        "passed": False,
        "items": [],
        "stages": {
            "tier1": {"id": "tier1", "passed": False, "summary": "lint failed"},
            "tier2": {
                "id": "tier2",
                "passed": False,
                "summary": "fixture judgment failed",
                "items": [
                    {
                        "criterion": "The fixture must pass",
                        "status": "FAIL",
                        "detail": "This verdict intentionally fails.",
                    }
                ],
            },
        },
        "evaluated_at": "2026-09-02T12:00:00Z",
    }
    verdicts = [
        ("2026-09-01", "a1b2c3d4", pass_verdict),
        ("2026-09-02", "e5f6a7b8", fail_verdict),
    ]
    for date, verdict_hash, verdict in verdicts:
        verdict_dir = history / date / verdict_hash
        verdict_dir.mkdir(parents=True)
        (verdict_dir / "verdict.json").write_text(json.dumps(verdict), encoding="utf-8")

    # Worker evidence artifacts, as `task complete` writes them (JVIEW-005).
    pass_dir = history / "2026-09-01" / "a1b2c3d4"
    (pass_dir / "worker-brief.md").write_text(EVIDENCE_BRIEF_TEXT, encoding="utf-8")
    (pass_dir / "commit.patch").write_text(EVIDENCE_PATCH_TEXT, encoding="utf-8")

    # Judge telemetry, as the evaluator writes it (JVIEW-006). No config.yaml
    # here on purpose: the default state of a checkout is UNPRICED, and the
    # tests that want a costed verdict write the usage block themselves.
    (tmp_path / ".gitreins" / "usage.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in USAGE_ROWS), encoding="utf-8"
    )

    events = [
        {"timestamp": "2026-09-02T12:01:00Z", "event_type": "verdict", "task_id": "JVIEW-FAIL"},
        {"timestamp": "2026-09-01T12:01:00Z", "event_type": "verdict", "task_id": "JVIEW-PASS"},
    ]
    tasks = [
        {"id": "JVIEW-PASS", "status": "done"},
        {"id": "JVIEW-FAIL", "status": "failed"},
    ]
    (board / "events.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in events), encoding="utf-8"
    )
    (board / "tasks.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in tasks), encoding="utf-8"
    )
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "passwd").write_text("fixture traversal sentinel", encoding="utf-8")

    return {
        "root": tmp_path,
        "verdicts": verdicts,
        "events": events,
        "tasks": tasks,
    }


@contextmanager
def running_server(workdir: str, project: str = "") -> Iterator:
    """Run the production request handler against one workdir only."""

    class FixtureHandler(serve.Handler):
        pass

    FixtureHandler.workdir = workdir
    FixtureHandler.project = project
    server = serve.ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield ("127.0.0.1", server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive(), "judgment viewer server thread did not stop"


@pytest.fixture()
def live_server(repo_fixture: dict) -> Iterator:
    """Run the production request handler against only the fixture repository."""
    with running_server(str(repo_fixture["root"])) as address:
        yield address


def get(live_server: tuple[str, int], path: str) -> tuple[int, bytes]:
    """Make one standard-library HTTP request and return status and body."""
    connection = http.client.HTTPConnection(*live_server, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def json_body(body: bytes) -> dict:
    return json.loads(body.decode("utf-8"))


def test_header_tab_count_reconciliation(repo_fixture: dict) -> None:
    """Execute the served page's JavaScript against a DOM and real HTTP endpoints."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to execute the judgment browser JavaScript")
    history = repo_fixture["root"] / ".gitreins" / "history" / "2026-09-03"
    for index, band in enumerate(("RESOLVED", "UNRESOLVED", "REVIEW", "ABSTAIN")):
        directory = history / f"{index + 1:08x}"
        directory.mkdir(parents=True)
        (directory / "verdict.json").write_text(
            json.dumps({"kind": "resolution", "band": band, "task_title": ""}),
            encoding="utf-8",
        )
    with running_server(str(repo_fixture["root"])) as address:
        status, body = get(address, "/")
        assert status == 200
        assert "Judgment Browser" in body.decode("utf-8")
        script = body.decode().split("<script>", 1)[1].split("</script>", 1)[0]
        harness = r"""
const vm = require('vm');
const base = process.argv[1];
const elements = {};
function element() { return {innerHTML:'', textContent:'', title:'', style:{},
  classList:{add(){}, remove(){}}, dataset:{}, setAttribute(){}}; }
const tabs = ['all','pass','fail'].map(f => Object.assign(element(), {dataset:{f}}));
const document = {getElementById(id){return elements[id] ||= element()},
  createElement(){return element()}, querySelectorAll(){return tabs}};
const fetchRelative = url => fetch(base + url);
const script = require('fs').readFileSync(0, 'utf8').replace(/boot\(\);\s*$/, `
boot().then(() => {
  const counts = {};
  for (const tab of tabs) {
    tab.onclick();
    counts[tab.dataset.f] = (elements.list.innerHTML.match(/class="row"/g) || []).length;
  }
  console.log(JSON.stringify({stats:elements.stats.innerHTML,
    explanation:(elements.countExplanation || {}).textContent || '', counts}));
}).catch(e => { console.error(e); process.exitCode=1 });`);
vm.runInNewContext(script, {document, fetch:fetchRelative, tabs, elements, console, process});
"""
        result = subprocess.run(
            [node, "-e", harness, f"http://{address[0]}:{address[1]}"],
            input=script,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
    page = json.loads(result.stdout)
    values = re.findall(r'<span class="n">([^<]+)</span>', page["stats"])
    assert values[:3] == ["6", "2", "2"]
    assert page["counts"] == {"all": 6, "pass": 2, "fail": 2}
    assert "4 resolution" in page["explanation"]
    assert "2" in page["explanation"] and "neither" in page["explanation"]


def test_stats_counts_fixture_verdicts(live_server: object) -> None:
    status, body = get(live_server, "/api/stats")

    assert status == 200
    payload = json_body(body)
    assert {key: payload[key] for key in ("total", "passed", "failed", "pass_rate")} == {
        "total": 2,
        "passed": 1,
        "failed": 1,
        "pass_rate": 50,
    }


_RESOLUTION_RECORD_MODEL = "typesafe/jev-1.13-20260917"


def _nested_resolution_record() -> dict:
    """The REAL on-disk shape persist_resolution writes (GR-229 rework).

    Mirrors engine/persist.py build_resolution_record + ResolutionVerdict.to_dict
    (engine/resolution.py): model/input_tokens/output_tokens/cost_usd live INSIDE
    record["verdict"]; the top level carries only kind/source/band/probability/
    missing_kind/question/task_title/evaluated_at and the nested "verdict" key.
    """

    def engine_entry(value: object) -> dict:
        return {"file": value, "bytes": 1, "truncated": False}

    return {
        "kind": "resolution",
        "source": "mcp.context_resolve",
        "band": "PASS",
        "probability": 0.93,
        "missing_kind": None,
        "question": "Does the change hold together?",
        "task_title": "Does the change hold together?",
        "evaluated_at": "2026-09-17T12:00:00Z",
        "verdict": {
            "question": "Does the change hold together?",
            "verdict": "PASS",
            "probability": 0.93,
            "missing_kind": None,
            "missing_kind_probability": None,
            "evidence_quality": "SUFFICIENT",
            "evidence_quality_score": 0.8,
            "evidence_quality_legend": "ok",
            "manifest": [engine_entry("state.md")],
            "model": _RESOLUTION_RECORD_MODEL,
            "request_id": "req-1",
            "provider": "typesafe",
            "tokens_estimated": False,
            "input_tokens": 3000,
            "output_tokens": 500,
            "cost_usd": 0.012345,
            "clipped": False,
            "clip_disclosure": None,
            "chars_dropped": 0,
            "lines_dropped": 0,
            "dropped_files": [],
            "budget_exhausted": False,
            "seeds": [],
            "dependency_paths": {},
            "named_paths_missing": [],
            "abstain_reason": None,
            "abstain_detail": None,
            "abstain_action": None,
            "attempts": [],
            "exit_code": 0,
            "notes": [],
        },
    }


def test_stats_reads_usage_from_the_nested_resolution_verdict_shape(tmp_path: Path) -> None:
    """The verdict record's own model/cost live under "verdict" on disk.

    The tier-2 judge reproduced the live break on a real record: with the
    reader only consulting top-level record.get("model")/record.get("cost_usd"),
    /api/stats attributed the record to the config default and served
    cost_usd=None/unpriced=1 (GR-229 rework). The reader must resolve the
    nested fields, keep the record's model over the configured default (the
    config default here deliberately differs) and count the record cost.
    """
    record = _nested_resolution_record()
    verdict_dir = tmp_path / ".gitreins" / "history" / "2026-09-17" / "b1a2c3d4"
    verdict_dir.mkdir(parents=True)
    (verdict_dir / "verdict.json").write_text(json.dumps(record), encoding="utf-8")
    (tmp_path / ".gitreins" / "config.yaml").write_text(
        "defaults:\n  model: deepseek-v4-flash\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)

    with running_server(str(tmp_path)) as address:
        status, body = get(address, "/api/stats")

    assert status == 200
    payload = json_body(body)
    usage_summary = payload["usage"]
    assert usage_summary["judgements"] == 1
    assert usage_summary["model"] == _RESOLUTION_RECORD_MODEL
    assert usage_summary["model_source"] == "record"
    assert usage_summary["priced"] == 1
    assert usage_summary["unpriced"] == 0
    assert usage_summary["cost_usd"] == 0.012345


def test_verdict_usage_records_prefers_nested_and_falls_back_to_top_level(
    tmp_path: Path,
) -> None:
    """Both on-disk shapes feed the same record fields.

    A resolution record carries its usage under record["verdict"]; a legacy/
    synthetic record that carried model/tokens/cost flat still resolves — and
    the nested fields win when both levels carry them.
    """
    history = tmp_path / ".gitreins" / "history"
    nested = history / "2026-09-17" / "b1a2c3d4"
    nested.mkdir(parents=True)
    (nested / "verdict.json").write_text(json.dumps(_nested_resolution_record()), encoding="utf-8")
    legacy = history / "2026-09-18" / "c2b3d4e5"
    legacy.mkdir(parents=True)
    (legacy / "verdict.json").write_text(
        json.dumps(
            {
                "evaluated_at": "2026-09-18T12:00:00Z",
                "model": "legacy-flat-model",
                "input_tokens": 10,
                "output_tokens": 2,
                "cost_usd": 0.5,
            }
        ),
        encoding="utf-8",
    )
    both = history / "2026-09-19" / "d3c4e5f6"
    both.mkdir(parents=True)
    both_record = _nested_resolution_record()
    both_record["evaluated_at"] = "2026-09-19T12:00:00Z"
    both_record["model"] = "top-level-imposter"
    (both / "verdict.json").write_text(json.dumps(both_record), encoding="utf-8")

    records = serve.verdict_usage_records(str(tmp_path))

    assert records["2026-09-17/b1a2c3d4"] == {
        "evaluated_at": 1789646400.0,
        "model": _RESOLUTION_RECORD_MODEL,
        "tokens_in": 3000,
        "tokens_out": 500,
        "cost_usd": 0.012345,
    }
    assert records["2026-09-18/c2b3d4e5"] == {
        "evaluated_at": 1789732800.0,
        "model": "legacy-flat-model",
        "tokens_in": 10,
        "tokens_out": 2,
        "cost_usd": 0.5,
    }
    # Nested fields win over a stray top-level key of the same name.
    assert records["2026-09-19/d3c4e5f6"]["model"] == _RESOLUTION_RECORD_MODEL


def test_metrics_endpoint_exports_five_core_metric_families(live_server: object) -> None:
    status, body = get(live_server, "/metrics")

    assert status == 200
    exposition = body.decode("utf-8")
    for name in (
        "gitreins_serve_http_requests_total",
        "gitreins_serve_http_request_duration_seconds",
        "gitreins_serve_up",
        "gitreins_verdicts_total",
        "gitreins_verdicts_failed_total",
    ):
        assert name in exposition


def _write_job(directory: Path, job_id: str, status: str, pid: int | None) -> None:
    """Write one minimal job record into the isolated store (OBS-GITREINS-3)."""
    directory.mkdir(parents=True, exist_ok=True)
    record = {"id": job_id, "status": status, "pid": pid}
    (directory / f"{job_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _gauge_value(exposition: str, name: str, labels: str | None = None) -> float | None:
    """Return the sample value of one exposition series, or None if absent."""
    series = f"{name}{{{labels}}}" if labels is not None else name
    match = re.search(rf"^{re.escape(series)} ([0-9.eE+-]+)$", exposition, re.MULTILINE)
    return float(match.group(1)) if match else None


def test_metrics_exports_job_store_and_history_families(
    live_server: object, tmp_path: Path
) -> None:
    """The three scrape-time families answer on the default (empty) store."""
    _write_job(tmp_path / "gitreins-jobs", "job-running-0", "running", os.getpid())

    status, body = get(live_server, "/metrics")

    assert status == 200
    exposition = body.decode("utf-8")
    for name in (
        "gitreins_jobs_records",
        "gitreins_jobs_orphaned_running",
        "gitreins_history_bytes",
    ):
        assert name in exposition


def test_metrics_counts_job_records_and_orphaned_running(
    live_server: object, tmp_path: Path
) -> None:
    """Records partition by status; orphans = running records with no live worker.

    JUDGE-JOB-001: the gauge reads the same ``worker_liveness`` helper the
    dispatch and status paths use, so a running record counts as orphaned when
    its worker pid is gone, its heartbeat is stale, or it never named a worker.
    """
    jobs_dir = tmp_path / "gitreins-jobs"
    for i in range(2):
        _write_job(jobs_dir, f"job-complete-{i}", "complete", os.getpid())
    _write_job(jobs_dir, "job-error-0", "error", None)
    _write_job(jobs_dir, "job-failed-0", "failed", 0)
    # A running record owned by THIS process is alive: it must NOT count.
    _write_job(jobs_dir, "job-running-live", "running", os.getpid())
    # Absent pid (None) and a real, reaped pid both count as orphaned.
    _write_job(jobs_dir, "job-running-no-pid", "running", None)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    assert job_store.pid_alive(dead.pid) is False
    _write_job(jobs_dir, "job-running-dead-pid", "running", dead.pid)

    status, body = get(live_server, "/metrics")

    assert status == 200
    exposition = body.decode("utf-8")
    assert _gauge_value(exposition, "gitreins_jobs_records", 'status="complete"') == 2
    assert _gauge_value(exposition, "gitreins_jobs_records", 'status="error"') == 1
    assert _gauge_value(exposition, "gitreins_jobs_records", 'status="failed"') == 1
    assert _gauge_value(exposition, "gitreins_jobs_records", 'status="running"') == 3
    # Exactly the two absent/dead-pid records — the live getpid one excluded.
    assert _gauge_value(exposition, "gitreins_jobs_orphaned_running") == 2


def test_metrics_reports_history_bytes_for_served_checkout(
    live_server: object, repo_fixture: dict
) -> None:
    """gitreins_history_bytes equals the fixture history bytes, repo-labelled."""
    history = Path(str(repo_fixture["root"])) / ".gitreins" / "history"
    expected = sum(p.stat().st_size for p in history.rglob("*") if p.is_file())
    assert expected > 0, "the fixture must have written verdict/evidence files"

    status, body = get(live_server, "/metrics")

    assert status == 200
    exposition = body.decode("utf-8")
    repo = os.path.basename(os.path.abspath(str(repo_fixture["root"])))
    assert _gauge_value(exposition, "gitreins_history_bytes", f'repo="{repo}"') == expected


def test_metrics_answers_200_with_missing_job_store(
    live_server: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nonexistent jobs dir degrades to zero; the orphaned gauge stays present."""
    monkeypatch.setenv("GITREINS_JOB_DIR", str(tmp_path / "does-not-exist"))

    status, body = get(live_server, "/metrics")

    assert status == 200
    exposition = body.decode("utf-8")
    assert _gauge_value(exposition, "gitreins_jobs_orphaned_running") == 0


def test_existing_route_increments_request_counter(live_server: object) -> None:
    def sample_value() -> float:
        exposition = serve.generate_latest(serve.REGISTRY).decode("utf-8")
        match = re.search(
            r'^gitreins_serve_http_requests_total\{method="GET",route="health",status_class="2xx"\} ([0-9.]+)$',
            exposition,
            re.MULTILINE,
        )
        return float(match.group(1)) if match else 0.0

    before = sample_value()
    status, _body = get(live_server, "/health")

    # The production handler records the counter in its ``finally`` block, i.e.
    # after ``_send`` has written the response body, so a client that samples the
    # registry once can legitimately observe the pre-increment value (this is the
    # xdist flake filed as INT-FLAKE-9). Poll with a bounded deadline instead of
    # asserting on a single racing observation.
    deadline = time.monotonic() + 2.0
    after = sample_value()
    while after != before + 1 and time.monotonic() < deadline:
        time.sleep(0.01)
        after = sample_value()

    assert status == 200
    assert after == before + 1


def test_stderr_carries_the_non_loopback_host_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--host` beyond loopback warns on stderr, keeping stdout for the banner."""
    (tmp_path / ".gitreins" / "history").mkdir(parents=True)
    with (
        mock.patch.object(sys, "stdin", open(os.devnull)),
        mock.patch.object(serve, "webbrowser", create=True),
        mock.patch.object(
            serve.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt
        ),
    ):
        # serve() itself catches the KeyboardInterrupt and prints "stopped".
        serve.serve(str(tmp_path), host="0.0.0.0", port=0, open_browser=False)

    captured = capsys.readouterr()
    assert "stopped" in captured.out, "the interrupt-driven shutdown path must have run"
    assert "warning: --host 0.0.0.0" in captured.err
    assert "NO authentication" in captured.err
    assert "warning: --host 0.0.0.0" not in captured.out


def test_taken_port_reports_the_conflict_instead_of_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A port already in use is an operator error: exit 1 naming the remedy.

    Binding to port 0 first makes the port genuinely occupied (an active
    listener, so ``allow_reuse_address`` does not rescue the second bind) and
    keeps the test independent of whatever else runs on the host: the conflict
    is one this test created.
    """
    (tmp_path / ".gitreins" / "history").mkdir(parents=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        taken_port = occupied.getsockname()[1]

        with pytest.raises(SystemExit) as excinfo:
            serve.serve(str(tmp_path), host="127.0.0.1", port=taken_port, open_browser=False)

    captured = capsys.readouterr()
    assert excinfo.value.code == 1
    assert f"error: port {taken_port} in use — pick another with --port" in captured.err
    assert "Traceback" not in captured.err
    # The banner is only printed after a successful bind: no half-started server.
    # (The banner text is "GitReins judgment browser: ..." — lowercase "judgment",
    # so the capitalised form would have asserted nothing.)
    assert "judgment browser" not in captured.out


def _privileged_bind_verdict(port: int) -> str:
    """Classify whether this host can be used to provoke EACCES on ``port``.

    ``"denied"`` means the bind is refused (a non-root host without
    CAP_NET_BIND_SERVICE) and the port can be used for a live probe;
    ``"permitted"`` means root / a setcap'd interpreter; ``"occupied"`` means
    another process already owns the port, which would mask EACCES with
    EADDRINUSE.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
    except PermissionError:
        return "denied"
    except OSError:
        return "occupied"
    else:
        return "permitted"
    finally:
        probe.close()


def test_cli_serve_on_a_privileged_port_reports_the_remedy(tmp_path: Path) -> None:
    """`gitreins serve --port 22` as non-root: rc=1, remedy on stderr, no traceback.

    A privileged port needs root or CAP_NET_BIND_SERVICE; the EACCES refusal must
    read like the taken-port case instead of spilling a PermissionError traceback.
    The live probe is skipped on a host that may bind port 22 anyway (root or a
    setcap'd interpreter) -- the hermetic companion below covers the mapping there.
    """
    verdict = _privileged_bind_verdict(22)
    if verdict != "denied":
        pytest.skip(f"port 22 is {verdict} on this host; EACCES cannot be provoked")

    result = subprocess.run(
        [sys.executable, "-m", "gitreins", "serve", "--port", "22"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        env=_cli_env(),
    )

    combined = result.stdout + result.stderr
    assert result.returncode == 1
    assert "error: port 22 requires root - pick an unprivileged port with --port" in result.stderr
    assert "Traceback" not in combined
    assert "judgment browser" not in combined


def test_privileged_port_bind_failure_maps_to_the_root_remedy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The EACCES -> remedy mapping holds even where privileged binds succeed.

    The live CLI test above skips on root / CAP_NET_BIND_SERVICE hosts, so this
    one forces the bind refusal at the seam: PermissionError with errno.EACCES,
    exactly what the kernel raises for a port below 1024 without privileges.
    """
    (tmp_path / ".gitreins" / "history").mkdir(parents=True)
    denied = PermissionError(errno.EACCES, "Permission denied")
    with mock.patch.object(serve, "ThreadingHTTPServer", side_effect=denied):
        with pytest.raises(SystemExit) as excinfo:
            serve.serve(str(tmp_path), host="127.0.0.1", port=22, open_browser=False)

    captured = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "error: port 22 requires root - pick an unprivileged port with --port" in captured.err
    assert "Traceback" not in captured.err
    assert "judgment browser" not in captured.out


def test_verdicts_lists_fixture_metadata(live_server: object, repo_fixture: str) -> None:
    status, body = get(live_server, "/api/verdicts")

    assert status == 200
    rows = json_body(body)["verdicts"]
    assert len(rows) == 2
    by_hash = {row["hash"]: row for row in rows}
    assert by_hash == {
        "a1b2c3d4": {
            "date": "2026-09-01",
            "hash": "a1b2c3d4",
            "task_id": "JVIEW-PASS",
            "title": "Passing viewer fixture",
            "passed": True,
            "n_criteria": 1,
            "tier1_passed": True,
            "worktree": "/tmp/task-worktree",
            "branch": "gitreins/task/JVIEW-PASS",
        },
        "e5f6a7b8": {
            "date": "2026-09-02",
            "hash": "e5f6a7b8",
            "task_id": "JVIEW-FAIL",
            "title": "Failing viewer fixture",
            "passed": False,
            "n_criteria": 1,
            "tier1_passed": False,
        },
    }
    assert len(repo_fixture["verdicts"]) == 2


def test_verdict_detail_returns_full_record(live_server: object, repo_fixture: str) -> None:
    date, verdict_hash, expected = repo_fixture["verdicts"][0]

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")

    assert status == 200
    # The stored record is served verbatim; the only added block is the
    # joined judge telemetry (asserted on its own below).
    served = json_body(body)
    assert {key: value for key, value in served.items() if key != "usage"} == expected
    assert served["stages"]["tier1"]["passed"] is True
    assert served["stages"]["tier2"]["items"][0]["status"] == "PASS"

    # Direct typed-boundary check (REVIEW-GITREINS-010): the detail route reads
    # the stored record through serve.load_verdict and its telemetry through
    # serve.load_usage; both must return the exact payload shapes the
    # strict-mypy casts promise, with a wrong shape failing here at runtime.
    root = str(repo_fixture["root"])
    typed_verdict = serve.load_verdict(root, date, verdict_hash)
    assert typed_verdict == expected
    # Unknown or malformed pairs stay ``None`` across both rejection arms.
    assert serve.load_verdict(root, "2026-9-01", verdict_hash) is None
    assert serve.load_verdict(root, date, "0000ff") is None

    index, summary = serve.load_usage(root)
    entry = index[f"{date}/{verdict_hash}"]
    # The runtime payload must carry exactly the keys ``serve.UsageEntry``
    # documents — no more, no less (REVIEW-GITREINS-010).
    assert sorted(entry) == sorted(serve.UsageEntry.__annotations__)
    assert entry["date"] == date
    assert entry["hash"] == verdict_hash
    assert entry["rows"] == 2
    assert entry["tokens_in"] == 41250 + 50000
    # No rates configured in this fixture: cost is absent, not zero.
    assert entry["priced"] is False
    assert entry["cost_usd"] is None
    assert sorted(summary) == sorted(serve.UsageSummary.__annotations__)
    assert summary["judgements"] == 2
    assert summary["tokens_in"] == 41250 + 50000 + 9542
    assert summary["cost_usd"] is None
    assert summary["prices_configured"] is False


def test_verdict_detail_returns_worktree_metadata_and_viewer_renders_it(
    live_server: object, repo_fixture: str
) -> None:
    """The detail API preserves origin metadata and the SPA displays it."""
    date, verdict_hash, _expected = repo_fixture["verdicts"][0]
    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")
    assert status == 200
    payload = json_body(body)
    assert payload["worktree"] == "/tmp/task-worktree"
    assert payload["branch"] == "gitreins/task/JVIEW-PASS"

    html_status, html_body = get(live_server, "/")
    html = html_body.decode("utf-8")
    assert html_status == 200
    assert "v.worktree" in html
    assert "v.branch" in html
    assert "worktree: " in html
    assert "branch: " in html


def test_legacy_verdict_detail_without_metadata_still_renders(
    live_server: object, repo_fixture: str
) -> None:
    """Old verdict JSON without origin fields remains a valid detail record."""
    date, verdict_hash, expected = repo_fixture["verdicts"][1]
    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")
    assert status == 200
    served = json_body(body)
    assert {key: value for key, value in served.items() if key != "usage"} == expected
    assert "worktree" not in served
    assert "branch" not in served


def test_verdict_detail_rejects_unknown_hash_and_malformed_date(live_server: object) -> None:
    unknown_status, unknown_body = get(live_server, "/api/verdicts/2026-09-01/deadbeef")
    malformed_status, malformed_body = get(live_server, "/api/verdicts/not-a-date/a1b2c3d4")

    assert unknown_status == 404
    assert json_body(unknown_body) == {"error": "not found"}
    assert malformed_status in (400, 404)
    assert json_body(malformed_body)["error"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/verdicts/../../etc/passwd",
        "/api/verdicts/%2e%2e/%2e%2e/etc/passwd",
    ],
)
def test_verdict_detail_rejects_direct_and_encoded_traversal(
    live_server: object, path: str
) -> None:
    status, body = get(live_server, path)

    assert status in (400, 404)
    assert "fixture traversal sentinel" not in body.decode("utf-8")
    assert json_body(body)["error"]


def test_board_routes_return_fixture_rows(live_server: object, repo_fixture: str) -> None:
    events_status, events_body = get(live_server, "/api/events")
    tasks_status, tasks_body = get(live_server, "/api/tasks")

    assert events_status == 200
    assert tasks_status == 200
    assert json_body(events_body) == {"events": repo_fixture["events"]}
    assert json_body(tasks_body) == {"tasks": repo_fixture["tasks"]}


# ── --repo: one install browses any checkout (JVIEW-004) ─────────────────────


def test_resolve_workdir_defaults_to_the_invoked_repository() -> None:
    assert serve.resolve_workdir(None, "/tmp/invoked") == "/tmp/invoked"
    assert serve.resolve_workdir("", "/tmp/invoked") == "/tmp/invoked"


def test_resolve_workdir_accepts_an_explicit_checkout(repo_fixture: str) -> None:
    resolved = serve.resolve_workdir(str(repo_fixture["root"]))

    assert Path(resolved) == Path(repo_fixture["root"])


def test_resolve_workdir_normalizes_a_subdirectory_to_the_repo_root(repo_fixture: str) -> None:
    """A path inside the checkout must browse the checkout, not the subdirectory."""
    nested = Path(repo_fixture["root"]) / ".gitreins" / "history"

    resolved = serve.resolve_workdir(str(nested))

    assert Path(resolved) == Path(repo_fixture["root"])


def test_resolve_workdir_accepts_a_directory_outside_git(tmp_path: Path) -> None:
    """History-only directories (no Git) stay browsable as given."""
    plain = tmp_path / "history-only"
    verdict_dir = plain / ".gitreins" / "history" / "2026-09-03" / "beefcafe"
    verdict_dir.mkdir(parents=True)
    (verdict_dir / "verdict.json").write_text(
        json.dumps({"task_id": "PLAIN", "task_title": "no git here", "passed": True, "stages": {}}),
        encoding="utf-8",
    )

    resolved = serve.resolve_workdir(str(plain))

    assert Path(resolved) == plain
    assert [row["task_id"] for row in serve.list_verdicts(resolved)] == ["PLAIN"]


def test_resolve_workdir_rejects_paths_that_are_not_directories(tmp_path: Path) -> None:
    a_file = tmp_path / "not-a-directory.txt"
    a_file.write_text("plain file", encoding="utf-8")

    with pytest.raises(serve.ServeArgumentError, match="not a directory"):
        serve.resolve_workdir(str(tmp_path / "absent"))
    with pytest.raises(serve.ServeArgumentError, match="not a directory"):
        serve.resolve_workdir(str(a_file))


def test_board_routes_are_empty_when_the_browsed_checkout_has_no_board(tmp_path: Path) -> None:
    """A checkout without .coding-hermes/board answers with empty lists, not a 500."""
    verdict_dir = tmp_path / ".gitreins" / "history" / "2026-09-04" / "c0ffee12"
    verdict_dir.mkdir(parents=True)
    (verdict_dir / "verdict.json").write_text(
        json.dumps({"task_id": "NOBOARD", "passed": True, "stages": {}}), encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)

    with running_server(str(tmp_path)) as address:
        for route, key in (("/api/tasks", "tasks"), ("/api/events", "events")):
            status, body = get(address, route)
            assert status == 200
            assert json_body(body) == {key: []}
        stats_status, stats_body = get(address, "/api/stats")
        assert stats_status == 200
        assert json_body(stats_body)["total"] == 1


def test_ticks_route_reads_the_selected_project_ledger(
    repo_fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick panel is opt-in per project and reads that project's rows only."""
    db_path = tmp_path / "scheduler.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE ticks (id INTEGER PRIMARY KEY, project_name TEXT, spawned_at TEXT,"
        " status TEXT, outcome TEXT, commits INTEGER, files_changed INTEGER,"
        " cost_usd REAL, error TEXT)"
    )
    connection.execute(
        "INSERT INTO ticks (id, project_name, spawned_at, status, outcome, commits,"
        " files_changed, cost_usd, error) VALUES"
        " (1, 'gitreins', '2026-09-16T18:00:00Z', 'completed', 'committed', 2, 5, 0.0, NULL),"
        " (2, 'someone-else', '2026-09-16T19:00:00Z', 'completed', 'committed', 9, 9, 0.0, NULL)"
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(serve, "TICKS_DB", str(db_path))

    with running_server(str(repo_fixture["root"])) as address:
        unset_status, unset_body = get(address, "/api/ticks")
    with running_server(str(repo_fixture["root"]), project="gitreins") as address:
        ticks_status, ticks_body = get(address, "/api/ticks")

    assert unset_status == 200
    assert json_body(unset_body)["ticks"] == []
    assert ticks_status == 200
    payload = json_body(ticks_body)
    assert payload["project"] == "gitreins"
    assert [row["id"] for row in payload["ticks"]] == [1]


# ── /api/qa: the QA run ledger in the viewer (JVIEW-007) ─────────────────────


def _pin_qa_ledger(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """Hermetic ledger location: clear any host value, then pin the fixture's."""
    monkeypatch.delenv("GITREINS_QA_LEDGER", raising=False)
    monkeypatch.setenv("GITREINS_QA_LEDGER", str(path))


def test_qa_route_is_empty_when_the_ledger_is_absent(
    repo_fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ledger answers 200 with an empty run list, never a 500."""
    ledger = tmp_path / "absent-qa-ledger.jsonl"
    _pin_qa_ledger(monkeypatch, ledger)

    with running_server(str(repo_fixture["root"])) as address:
        status, body = get(address, "/api/qa")

    assert status == 200
    payload = json_body(body)
    assert payload["runs"] == []
    assert payload["ledger"] == str(ledger)


def test_qa_route_serves_ledger_rows_in_file_order(
    repo_fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ledger rows round-trip verbatim, oldest first, with the resolved path."""
    ledger = tmp_path / "qa-ledger.jsonl"
    rows = [
        {
            "ts": "2026-09-16T10:00:00+00:00",
            "project": "gitreins",
            "kind": "fresh",
            "verdict": "PASS",
            "status": "ok",
            "cells": {"tier1": "passed", "tests": "passed", "lint": "passed"},
            "exit_code": 0,
            "commit": "abc1234def5678",
            "run_id": "qa-fresh-001",
        },
        {
            "ts": "2026-09-16T11:00:00+00:00",
            "project": "gitreins",
            "kind": "repro",
            "verdict": "FAIL",
            "status": "failed",
            "cells": {"run-1": "failed", "run-2": "passed"},
            "exit_code": 1,
            "run_id": "qa-repro-002",
        },
    ]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    _pin_qa_ledger(monkeypatch, ledger)

    with running_server(str(repo_fixture["root"])) as address:
        status, body = get(address, "/api/qa")

    assert status == 200
    payload = json_body(body)
    assert payload["ledger"] == str(ledger)
    assert payload["runs"] == rows
    assert payload["runs"][0]["verdict"] == "PASS"
    assert payload["runs"][0]["commit"] == "abc1234def5678"
    assert payload["runs"][0]["exit_code"] == 0
    assert payload["runs"][1]["verdict"] == "FAIL"


def test_qa_route_survives_an_unreadable_ledger(
    repo_fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory where the ledger file should be is an empty run list, still 200."""
    ledger_dir = tmp_path / "qa-ledger-dir"
    ledger_dir.mkdir()
    # qa_ledger_path resolves a directory override to <dir>/qa-ledger.jsonl;
    # making THAT a directory is what makes open() raise IsADirectoryError.
    (ledger_dir / "qa-ledger.jsonl").mkdir()
    _pin_qa_ledger(monkeypatch, ledger_dir)

    with running_server(str(repo_fixture["root"])) as address:
        status, body = get(address, "/api/qa")

    assert status == 200
    payload = json_body(body)
    assert payload["runs"] == []
    assert payload["ledger"] == str(ledger_dir / "qa-ledger.jsonl")


def test_viewer_page_advertises_the_qa_panel(
    repo_fixture: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SPA carries the QA Runs panel shell and fetches the ledger route."""
    _pin_qa_ledger(monkeypatch, tmp_path / "unused-qa-ledger.jsonl")

    with running_server(str(repo_fixture["root"])) as address:
        status, body = get(address, "/")

    assert status == 200
    html = body.decode("utf-8")
    assert "qalist" in html
    assert "/api/qa" in html


# ── worker evidence: brief + driver log + graded patch (JVIEW-005) ───────────


def test_evidence_route_serves_a_manifest_declared_artifact(
    live_server: object, repo_fixture: str
) -> None:
    """The brief the fixture's manifest declares round-trips as text/plain."""
    date, verdict_hash, _ = repo_fixture["verdicts"][0]

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/brief")

    assert status == 200
    assert body.decode("utf-8") == EVIDENCE_BRIEF_TEXT


def test_evidence_route_serves_the_graded_patch(live_server: object, repo_fixture: str) -> None:
    date, verdict_hash, _ = repo_fixture["verdicts"][0]

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/patch")

    assert status == 200
    assert body.decode("utf-8") == EVIDENCE_PATCH_TEXT


def test_evidence_route_404s_for_undeclared_and_traversing_names(
    live_server: object, repo_fixture: str
) -> None:
    """Only artifacts the verdict's own manifest declares are reachable."""
    date, verdict_hash, _ = repo_fixture["verdicts"][0]

    undeclared_status, undeclared_body = get(
        live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/log"
    )
    traversal_status, traversal_body = get(
        live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/..%2f..%2fetc%2fpasswd"
    )
    bare_status, bare_body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence")

    assert undeclared_status == 404
    assert json_body(undeclared_body) == {"error": "not found"}
    assert traversal_status == 404
    assert "sentinel" not in traversal_body.decode("utf-8", errors="replace")
    assert bare_status == 400
    assert json_body(bare_body)["error"]


def test_evidence_route_404s_when_the_artifact_file_is_gone(
    live_server: object, repo_fixture: str
) -> None:
    """A deleted artifact is a 404, never a 500."""
    date, verdict_hash, _ = repo_fixture["verdicts"][0]
    patch = repo_fixture["root"] / ".gitreins" / "history" / date / verdict_hash / "commit.patch"
    stored = patch.read_text(encoding="utf-8")
    patch.unlink()
    try:
        status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/patch")
    finally:
        patch.write_text(stored, encoding="utf-8")

    assert status == 404
    assert json_body(body) == {"error": "not found"}


def test_legacy_verdict_without_evidence_has_no_items_and_no_artifacts(
    live_server: object, repo_fixture: str
) -> None:
    """A verdict recorded before evidence embedding stays readable and 404s."""
    date, verdict_hash, _ = repo_fixture["verdicts"][1]

    detail_status, detail_body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")
    artifact_status, _artifact_body = get(
        live_server, f"/api/verdicts/{date}/{verdict_hash}/evidence/brief"
    )

    assert detail_status == 200
    assert "evidence" not in json_body(detail_body)
    assert artifact_status == 404


def test_verdict_detail_exposes_the_evidence_manifest(
    live_server: object, repo_fixture: str
) -> None:
    date, verdict_hash, _ = repo_fixture["verdicts"][0]

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")

    assert status == 200
    items = json_body(body)["evidence"]["items"]
    assert [item["name"] for item in items] == ["brief", "patch"]
    assert items[0]["source"].startswith("GITREINS_WORKER_BRIEF")


def test_viewer_page_renders_the_evidence_section(live_server: object) -> None:
    """The SPA carries the Evidence section and fetches the artifact route."""
    status, body = get(live_server, "/")

    assert status == 200
    html = body.decode("utf-8")
    assert "evidenceSection" in html
    assert "no worker evidence recorded for this verdict" in html
    assert "/evidence/" in html


def test_evidence_section_discloses_stamped_commit_only(
    live_server: object, tmp_path: Path
) -> None:
    """The patch row carries the stamped-commit-only caveat (JVIEW-009)."""
    fixture = {
        "patch": {
            "evidence": {
                "items": [
                    {
                        "name": "patch",
                        "label": (
                            "Stamped commit patch (stamped commit only — "
                            "not necessarily the full task fix)"
                        ),
                        "file": "commit.patch",
                        "bytes": 10,
                        "truncated": False,
                        "source": "git show deadbeef1234",
                    }
                ]
            }
        },
        "brief": {
            "evidence": {
                "items": [
                    {
                        "name": "brief",
                        "label": "Worker brief",
                        "file": "worker-brief.md",
                        "bytes": 10,
                        "truncated": False,
                        "source": "GITREINS_WORKER_BRIEF: /tmp/brief.md",
                    }
                ]
            }
        },
    }
    panes = run_viewer_js(
        viewer_script(live_server),
        tmp_path,
        fixture,
        "process.stdout.write(JSON.stringify({"
        "patch: evidenceSection(FIXTURE.patch), brief: evidenceSection(FIXTURE.brief)}));",
    )

    assert "stamped commit" in panes["patch"].lower()
    assert "not necessarily the full task fix" in panes["patch"].lower()
    assert "git log" in panes["patch"].lower()
    assert "not necessarily the full task fix" not in panes["brief"].lower()


# ── judge telemetry: tokens/cost per judgment (JVIEW-006) ────────────────────


def test_verdict_detail_includes_judge_telemetry_when_traceable(
    live_server: object, repo_fixture: str
) -> None:
    """Usage lines before a verdict's evaluated_at are charged to that verdict."""
    date, verdict_hash, _ = repo_fixture["verdicts"][0]

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")

    assert status == 200
    usage = json_body(body)["usage"]
    assert usage["tokens_in"] == 41250 + 50000
    assert usage["tokens_out"] == 1863 + 2000
    assert usage["cache_read"] == 128
    assert usage["rows"] == 2
    assert usage["steps"] == ["ai_eval", "tier1"]
    # No rates configured in this fixture => tokens are reported, cost is not.
    assert usage["priced"] is False
    assert usage["cost_usd"] is None


def test_verdict_detail_prices_the_judgment_when_rates_are_configured(
    live_server: object, repo_fixture: str
) -> None:
    date, verdict_hash, _ = repo_fixture["verdicts"][0]
    (repo_fixture["root"] / ".gitreins" / "config.yaml").write_text(PRICE_CONFIG, encoding="utf-8")

    status, body = get(live_server, f"/api/verdicts/{date}/{verdict_hash}")

    assert status == 200
    usage = json_body(body)["usage"]
    expected = round(((41250 + 50000) * 0.28 + (1863 + 2000) * 0.42) / 1_000_000, 6)
    assert usage["priced"] is True
    assert usage["cost_usd"] == expected
    assert usage["model"] == "deepseek-v4-flash"


def test_verdict_without_traceable_rows_has_no_usage_block(
    live_server: object, repo_fixture: str
) -> None:
    """A verdict that predates every usage line reports no telemetry, not zeroes."""
    late = repo_fixture["root"] / ".gitreins" / "history" / "2026-09-03" / "ffff0000"
    late.mkdir(parents=True)
    (late / "verdict.json").write_text(
        json.dumps(
            {
                "task_id": "JVIEW-LATE",
                "task_title": "late",
                "passed": True,
                "evaluated_at": "2026-09-04T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    status, body = get(live_server, "/api/verdicts/2026-09-03/ffff0000")

    assert status == 200
    assert "usage" not in json_body(body)


def test_stats_include_the_aggregate_judge_spend(live_server: object, repo_fixture: str) -> None:
    status, body = get(live_server, "/api/stats")

    assert status == 200
    usage = json_body(body)["usage"]
    assert usage["judgements"] == 2
    assert usage["verdicts"] == 2
    assert usage["unattributed"] == 0
    assert usage["tokens_in"] == 41250 + 50000 + 9542
    assert usage["tokens_out"] == 1863 + 2000 + 794
    assert usage["unpriced"] == 2
    assert usage["priced"] == 0
    assert usage["cost_usd"] is None
    assert usage["prices_configured"] is False
    assert usage["model"] == ""


def test_stats_expose_review_quality_per_lane(live_server: object, repo_fixture: dict) -> None:
    """GR-210: /api/stats carries the review-quality telemetry, per lane.

    The fixture records carry no review findings and no graded items, so no
    run is measurable — the report must still be well-formed (a lane with its
    run count and empty outlier/slip-through lists), never absent or invented.
    """
    status, body = get(live_server, "/api/stats")

    assert status == 200
    report = json_body(body)["review_quality"]
    assert report["lanes_count"] == 1
    lane = report["lanes"]["JVIEW"]
    assert lane["runs"] == 2
    assert lane["measured_runs"] == 0
    assert lane["outliers"] == []
    assert lane["slip_through"]["slip_through_count"] == 0
    assert lane["slip_through"]["events"] == []


def test_stats_uses_full_verdicts_for_review_quality(
    live_server: object, repo_fixture: dict
) -> None:
    history = repo_fixture["root"] / ".gitreins" / "history"
    records = [
        (
            "2026-10-01",
            "aabbccdd",
            {
                "task_id": "GR-1",
                "passed": True,
                "items": [{"status": "PASS", "cited_path": "engine/a.py"}],
                "review": {"findings": [{"file": "engine/a.py", "category": "tests"}]},
                "changed_files": ["engine/a.py", "engine/b.py"],
            },
        ),
        (
            "2026-10-02",
            "aabbccde",
            {
                "task_id": "GR-2",
                "passed": False,
                "items": [{"status": "FAIL", "cited_path": "engine/b.py"}],
            },
        ),
        (
            "2026-10-03",
            "aabbccdf",
            {
                "task_id": "GR-3",
                "passed": False,
                "tier1": {"any_failed": True},
            },
        ),
    ]
    for day, digest, record in records:
        directory = history / day / digest
        directory.mkdir(parents=True)
        (directory / "verdict.json").write_text(json.dumps(record), encoding="utf-8")

    status, body = get(live_server, "/api/stats")
    assert status == 200
    lane = json_body(body)["review_quality"]["lanes"]["GR"]
    assert lane["measured_runs"] == 2
    assert lane["median_finding_rate"] == 0.5
    assert lane["slip_through"]["slip_through_count"] == 2
    assert [event["surfaced_by"] for event in lane["slip_through"]["events"]] == ["verdict", "ci"]
    assert lane["slip_through"]["files"] == ["engine/b.py"]


def test_stats_report_a_priced_subtotal_next_to_the_unpriced_count(
    live_server: object, repo_fixture: str
) -> None:
    (repo_fixture["root"] / ".gitreins" / "config.yaml").write_text(PRICE_CONFIG, encoding="utf-8")

    status, body = get(live_server, "/api/stats")

    assert status == 200
    usage = json_body(body)["usage"]
    expected = round(
        ((41250 + 50000) * 0.28 + (1863 + 2000) * 0.42) / 1_000_000,
        6,
    ) + round((9542 * 0.28 + 794 * 0.42) / 1_000_000, 6)
    assert usage["priced"] == 2
    assert usage["unpriced"] == 0
    assert usage["cost_usd"] == round(expected, 6)
    assert usage["prices_configured"] is True


# ── record-carried usage truth (GR-229) ─────────────────────────────────────


def _record_truth_repo(tmp_path: Path, record: dict) -> Path:
    """One verdict record that carries its own usage fields, and nothing else."""
    entry = tmp_path / ".gitreins" / "history" / "2026-09-05" / "abcd1234"
    entry.mkdir(parents=True)
    (entry / "verdict.json").write_text(json.dumps(record), encoding="utf-8")
    return tmp_path


def test_stats_echo_a_record_model_and_record_cost(tmp_path: Path) -> None:
    """GR-229: a record's own model and cost_usd are the aggregation's truth.

    No config.yaml at all: the echoed model comes from the record, the echoed
    cost comes from the record's ``cost_usd`` (priced even though no rates are
    configured), and ``unpriced`` counts nothing because every record carries
    a cost.
    """
    root = _record_truth_repo(
        tmp_path,
        {
            "task_id": "GR229-RECORD",
            "task_title": "record carries its own usage truth",
            "passed": True,
            "evaluated_at": "2026-09-05T12:00:00Z",
            "model": "glm-5.3-flash",
            "input_tokens": 3000,
            "output_tokens": 500,
            "cost_usd": 0.012345,
        },
    )

    with running_server(str(root)) as (host, port):
        status, body = get((host, port), "/api/stats")

    assert status == 200
    usage = json_body(body)["usage"]
    assert usage["model"] == "glm-5.3-flash"
    assert usage["model_source"] == "record"
    assert usage["cost_usd"] == 0.012345
    assert usage["priced"] == 1
    assert usage["unpriced"] == 0
    assert usage["tokens_in"] == 3000
    assert usage["tokens_out"] == 500
    assert usage["prices_configured"] is False


def test_stats_name_the_config_default_only_when_the_record_has_no_model(
    tmp_path: Path,
) -> None:
    """GR-229: the configured default is a fallback, and the payload says so."""
    root = _record_truth_repo(
        tmp_path,
        {
            "task_id": "GR229-DEFAULT",
            "task_title": "record carries no model",
            "passed": True,
            "evaluated_at": "2026-09-05T12:00:00Z",
        },
    )
    (root / ".gitreins" / "config.yaml").write_text(
        "defaults:\n  model: deepseek-v4-flash\n", encoding="utf-8"
    )

    with running_server(str(root)) as (host, port):
        status, body = get((host, port), "/api/stats")

    assert status == 200
    usage = json_body(body)["usage"]
    assert usage["model"] == "deepseek-v4-flash"
    assert usage["model_source"] == "config-default"


def test_record_model_wins_over_the_configured_default(tmp_path: Path) -> None:
    """GR-229: with rates configured, a record's own model still wins."""
    root = _record_truth_repo(
        tmp_path,
        {
            "task_id": "GR229-OVERRIDE",
            "task_title": "record model beats the config default",
            "passed": True,
            "evaluated_at": "2026-09-05T12:00:00Z",
            "model": "glm-5.3-flash",
            "cost_usd": 0.05,
        },
    )
    (root / ".gitreins" / "config.yaml").write_text(
        "defaults:\n  model: deepseek-v4-flash\n"
        "usage:\n  price_per_1m_input: 0.28\n  price_per_1m_output: 0.42\n",
        encoding="utf-8",
    )

    with running_server(str(root)) as (host, port):
        status, body = get((host, port), "/api/stats")

    assert status == 200
    usage = json_body(body)["usage"]
    assert usage["model"] == "glm-5.3-flash"
    assert usage["model_source"] == "record"
    # The record's own cost, not the config rates' arithmetic over zero tokens.
    assert usage["cost_usd"] == 0.05
    assert usage["priced"] == 1
    assert usage["unpriced"] == 0


def test_viewer_page_renders_the_cost_badge_and_the_spend_card(live_server: object) -> None:
    """The SPA carries the detail cost badge and the aggregate spend card."""
    status, body = get(live_server, "/")

    assert status == 200
    html = body.decode("utf-8")
    assert "costBadge" in html
    assert "spendCard" in html
    assert "Judge spend" in html
    assert "Judge telemetry" in html


def _cli_env() -> dict:
    """Child environment that imports the working tree (as CI does)."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT)] + ([existing] if existing else []))
    return env


def _wait_for_banner(
    log_path: Path, process: subprocess.Popen, timeout: float = 30.0
) -> tuple[int, str]:
    """Wait for `serve` to announce its URL and return (port, whole log)."""
    deadline = time.time() + timeout
    log = ""
    while time.time() < deadline:
        log = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        match = re.search(r"http://127\.0\.0\.1:(\d+)/", log)
        if match:
            return int(match.group(1)), log
        if process.poll() is not None:
            break
        time.sleep(0.2)
    raise AssertionError(f"serve never announced its URL (exit={process.poll()}): {log!r}")


def test_cli_serve_repo_flag_browses_another_checkout(repo_fixture: str, tmp_path: Path) -> None:
    """`gitreins serve --repo <path>` serves that checkout from an unrelated cwd."""
    unrelated = tmp_path / "unrelated-cwd"
    unrelated.mkdir()
    log_path = tmp_path / "serve.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-u",
                "-m",
                "gitreins",
                "serve",
                "--repo",
                str(repo_fixture["root"]),
                "--port",
                "0",
            ],
            cwd=str(unrelated),
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            env=_cli_env(),
        )
    try:
        port, log = _wait_for_banner(log_path, process)
        assert "Ctrl-C to stop" in log

        status, body = get(("127.0.0.1", port), "/api/stats")
        assert status == 200
        payload = json_body(body)
        assert payload["total"] == 2
        assert payload["passed"] == 1
        assert payload["failed"] == 1
        assert Path(payload["path"]).samefile(repo_fixture["root"])
        assert payload["repo"] == Path(repo_fixture["root"]).name

        tasks_status, tasks_body = get(("127.0.0.1", port), "/api/tasks")
        assert tasks_status == 200
        assert json_body(tasks_body) == {"tasks": repo_fixture["tasks"]}
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def test_cli_serve_rejects_a_repo_path_that_is_not_a_directory(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "gitreins", "serve", "--repo", str(tmp_path / "absent")],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        env=_cli_env(),
    )

    assert result.returncode == 2
    assert "--repo is not a directory" in result.stderr
    assert "Judgment browser" not in result.stdout


# ── Resolution-gate records in the viewer API (DF-GITREINS-POC-36) ──


def _write_resolution_record(root: Path, date: str = "2026-09-03", h: str = "aa11bb22") -> dict:
    """The record ``engine.persist.persist_resolution`` files, shape-faithful."""
    record = {
        "kind": "resolution",
        "source": "cli",
        "band": "RESOLVED",
        "probability": 0.91,
        "missing_kind": None,
        "question": "Does the gate persist its verdicts?",
        "task_title": "Does the gate persist its verdicts?",
        "task_id": "resolution",
        "evaluated_at": f"{date}T12:00:00Z",
        "verdict": {
            "question": "Does the gate persist its verdicts?",
            "verdict": "RESOLVED",
            "probability": 0.91,
            "manifest": [{"file": "engine/persist.py", "provenance": "ast_exact", "bytes": 120}],
        },
    }
    entry = root / ".gitreins" / "history" / date / h
    entry.mkdir(parents=True)
    (entry / "verdict.json").write_text(json.dumps(record), encoding="utf-8")
    return record


@pytest.fixture()
def resolution_repo(tmp_path: Path) -> Path:
    """A checkout holding one passing judge verdict AND one resolution record."""
    judge = {
        "task_id": "JVIEW-PASS",
        "task_title": "Passing viewer fixture",
        "passed": True,
        "items": [],
        "evaluated_at": "2026-09-01T12:00:00Z",
    }
    entry = tmp_path / ".gitreins" / "history" / "2026-09-01" / "a1b2c3d4"
    entry.mkdir(parents=True)
    (entry / "verdict.json").write_text(json.dumps(judge), encoding="utf-8")
    _write_resolution_record(tmp_path)
    return tmp_path


class TestResolutionRecordsInTheViewerAPI:
    """`gitreins serve` lists the gate's decisions without lying about them."""

    def test_the_row_list_hands_back_the_kind_marker(self, resolution_repo: Path) -> None:
        rows = serve.list_verdicts(str(resolution_repo))
        by_task = {row["task_id"]: row for row in rows}

        assert set(by_task) == {"JVIEW-PASS", "resolution"}
        assert "kind" not in by_task["JVIEW-PASS"], "a judge row carries no kind key"
        assert by_task["resolution"]["kind"] == "resolution"
        assert by_task["resolution"]["band"] == "RESOLVED"
        assert by_task["resolution"]["title"] == "Does the gate persist its verdicts?"

    def test_stats_count_all_records_and_preserve_resolution_count(
        self, resolution_repo: Path
    ) -> None:
        rows = serve.list_verdicts(str(resolution_repo))
        stats = serve.stats(rows)

        assert stats == {
            "total": 2,
            "passed": 2,
            "failed": 0,
            "pass_rate": 100,
            "resolution_records": 1,
        }
        assert stats["total"] == len(rows)

    def test_stats_api_carries_resolution_records_next_to_the_listed_rows(
        self, resolution_repo: Path
    ) -> None:
        """/api/stats exposes the count so a client can reconcile list vs header."""
        with running_server(str(resolution_repo)) as (host, port):
            _, list_body = get((host, port), "/api/verdicts")
            _, stats_body = get((host, port), "/api/stats")

        rows = json_body(list_body)["verdicts"]
        payload = json_body(stats_body)

        assert payload["resolution_records"] == 1
        assert payload["total"] == len(rows) == 2

    def test_http_api_lists_the_record_and_keeps_the_pass_rate_honest(
        self, resolution_repo: Path
    ) -> None:
        with running_server(str(resolution_repo)) as (host, port):
            status, body = get((host, port), "/api/verdicts")
            assert status == 200
            rows = json_body(body)["verdicts"]

            stats_status, stats_body = get((host, port), "/api/stats")
            assert stats_status == 200
            stats_payload = json_body(stats_body)

            record_status, record_body = get((host, port), "/api/verdicts/2026-09-03/aa11bb22")

        resolution = next(row for row in rows if row["task_id"] == "resolution")
        assert resolution["kind"] == "resolution"
        assert resolution["band"] == "RESOLVED"
        # A resolution record must never be counted as a failed judgment.
        assert stats_payload["total"] == 2
        assert stats_payload["passed"] == 2
        assert stats_payload["failed"] == 0
        assert stats_payload["pass_rate"] == 100
        # …and its full record (band + nested verdict) is fetchable at its route.
        assert record_status == 200
        full = json_body(record_body)
        assert full["kind"] == "resolution"
        assert full["verdict"]["manifest"][0]["file"] == "engine/persist.py"


@pytest.mark.parametrize(
    ("band", "expected_passed", "expected_total", "expected_passed_count", "expected_failed"),
    [
        ("RESOLVED", True, 1, 1, 0),
        ("UNRESOLVED", False, 1, 0, 1),
        ("REVIEW", None, 1, 0, 0),
        ("ABSTAIN", None, 1, 0, 0),
    ],
)
def test_resolution_bands_agree_between_list_stats_and_viewer(
    tmp_path: Path,
    band: str,
    expected_passed: bool | None,
    expected_total: int,
    expected_passed_count: int,
    expected_failed: int,
) -> None:
    """One resolution record has the same band outcome in list and aggregate."""
    _write_resolution_record(tmp_path)
    path = tmp_path / ".gitreins" / "history" / "2026-09-03" / "aa11bb22" / "verdict.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["band"] = band
    path.write_text(json.dumps(record), encoding="utf-8")

    with running_server(str(tmp_path)) as (host, port):
        _, list_body = get((host, port), "/api/verdicts")
        _, stats_body = get((host, port), "/api/stats")
        _, page_body = get((host, port), "/")

    row = json_body(list_body)["verdicts"][0]
    payload = json_body(stats_body)
    assert row["kind"] == "resolution"
    assert row["band"] == band
    assert row["passed"] is expected_passed
    assert payload["total"] == expected_total
    assert payload["passed"] == expected_passed_count
    assert payload["failed"] == expected_failed
    assert payload["resolution_records"] == 1
    assert payload["passed"] == sum(v["passed"] is True for v in json_body(list_body)["verdicts"])
    assert payload["failed"] == sum(v["passed"] is False for v in json_body(list_body)["verdicts"])
    page = page_body.decode("utf-8")
    script_match = re.search(r"<script>(.*?)</script>", page, re.S)
    assert script_match is not None
    rendered = run_viewer_js(
        script_match.group(1),
        tmp_path,
        {"row": row},
        "V=[FIXTURE.row];render();process.stdout.write(dumpPanes());",
    )
    assert '<span class="task">resolution</span>' in rendered["list"]
    assert band in rendered["list"]
    assert "overall FAIL" not in rendered["list"]


# ── detail pane: the criteria fallback must not swallow the sections ────────
# DF-GITREINS-POC-56. The pane expression used to end its criteria block with
#     items.map(...).join('')
#     ||'<p ...>no per-criterion items recorded</p>'+
#     ((t1.summary)?...)+ ... + telemetry(v)+ evidenceSection(v);
# JS binds `||` tighter than `+`, and the left operand of that `||` was the
# whole `'<button...'+ ... + items.map(...).join('')` concatenation — a
# non-empty string for every record — so the right operand (the fallback AND
# every section after it) was never concatenated: the pane showed only the
# header, for every verdict. The tests below run the REAL viewer JavaScript,
# extracted from the served page, in node, so they fail on that expression and
# pass on the parenthesized one. The `||`-after-`join('')` idioms in
# render()/boot() (verdict list, scheduler ticks, QA runs) are correct — their
# left operand is the bare join, whose empty string is falsy — and are pinned
# by the last test so "fix the precedence" cannot be misread as "parenthesize
# every `||`".

_NODE = shutil.which("node")

_DETAIL_FALLBACK = "no per-criterion items recorded"

# Functions the viewer page defines that the harness below needs in scope to
# run show() and boot(). Extraction is by signature; the harness never
# re-implements viewer behaviour.
_VIEWER_FUNCTIONS = (
    "const esc=",
    "const badge=",
    "const kindBadge=",
    "function money(",
    "function costBadge(",
    "function spendCard(",
    "function telemetry(",
    "function evidenceSection(",
    "async function j(",
    "function render(",
    "async function show(",
    "async function boot(",
)

# A DOM/fetch stand-in just large enough for the extracted viewer functions:
# getElementById hands out stable elements whose innerHTML we can read back,
# and fetch answers from the fixture JSON by URL.
_NODE_HARNESS_HEAD = """\
const CAPTURED = {};
const makeEl = () => ({style: {}, innerHTML: "", textContent: "", scrollIntoView() {}, addEventListener() {}});
const escHtml = s => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const FIXTURE = JSON.parse(require("fs").readFileSync(process.argv[2], "utf8"));
globalThis.document = {
  getElementById: id => CAPTURED[id] || (CAPTURED[id] = makeEl()),
  createElement: () => ({set textContent(v) {this._t = v;}, get innerHTML() {return escHtml(this._t);}}),
  querySelectorAll: () => [],
};
let V = [], filter = "all", q = "", CUR = null;
globalThis.fetch = async url => ({ok: true, json: async () => FIXTURE[url]});
const dumpPanes = () => JSON.stringify(
  Object.fromEntries(Object.entries(CAPTURED).map(([id, el]) => [id, el.innerHTML]))
);
"""


def viewer_script(live_server: tuple[str, int]) -> str:
    """The `<script>` block of the viewer page the server actually serves."""
    status, body = get(live_server, "/")
    assert status == 200
    match = re.search(r"<script>(.*?)</script>", body.decode("utf-8"), re.S)
    assert match, "the viewer page carries no <script> block"
    return match.group(1)


def extract_statement(script: str, header: str) -> str:
    """One statement from the script, from `header` to its closing brace/semi.

    Views are defined either as `function f(...){...}` or as an arrow whose
    body is a block or an expression; both are terminated by a `}` at depth 0
    or, for the expression form, by a `;` at depth 0.
    """
    start = script.index(header)
    depth = 0
    for index in range(start, len(script)):
        char = script[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth <= 0:
                return script[start : index + 1]
        elif char == ";" and depth == 0:
            return script[start : index + 1]
    raise AssertionError(f"unterminated viewer function after {header!r}")


def run_viewer_js(script: str, tmp_path: Path, fixture: dict, call: str) -> dict[str, str]:
    """Run the served viewer JS in node; return every element's innerHTML."""
    if not _NODE:
        pytest.skip("node is not on PATH; the extracted viewer JS cannot be executed")
    harness = [_NODE_HARNESS_HEAD]
    harness.extend(extract_statement(script, header) + ";" for header in _VIEWER_FUNCTIONS)
    harness.append(call)
    harness_path = tmp_path / "viewer-harness.cjs"
    fixture_path = tmp_path / "viewer-fixture.json"
    harness_path.write_text("\n".join(harness), encoding="utf-8")
    fixture_path.write_text(json.dumps(fixture), encoding="utf-8")

    result = subprocess.run(
        [_NODE, str(harness_path), str(fixture_path)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=60,
    )
    assert result.returncode == 0, f"node failed to run the viewer JS:\n{result.stderr}"
    return json.loads(result.stdout)


class _ActionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.actions: list[tuple[str, dict]] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        if "data-f" in attributes or "row" in attributes.get("class", "").split():
            self.actions.append((tag, attributes))


def test_keyboard_filter_buttons_and_focus_style(live_server: object) -> None:
    status, body = get(live_server, "/")
    assert status == 200
    page = body.decode("utf-8")
    parser = _ActionParser()
    parser.feed(page)
    assert [attrs["data-f"] for _, attrs in parser.actions] == ["all", "pass", "fail"]
    assert all(tag == "button" and attrs.get("type") == "button" for tag, attrs in parser.actions)
    assert [attrs["aria-pressed"] for _, attrs in parser.actions] == ["true", "false", "false"]
    assert "setAttribute('aria-pressed','true')" in page
    assert "setAttribute('aria-pressed','false')" in page
    assert re.search(r":focus-visible[^{}]*\{[^}]*outline:\s*2px\s+solid", page)
    assert 'id="evlist"' in page and 'id="qalist"' in page


def test_keyboard_verdict_rows_render_as_action_buttons(
    live_server: object, tmp_path: Path
) -> None:
    status, body = get(live_server, "/api/verdicts")
    assert status == 200
    rows = json_body(body)["verdicts"]
    assert len(rows) == 2
    panes = run_viewer_js(
        viewer_script(live_server),
        tmp_path,
        {"rows": rows},
        "V=FIXTURE.rows;render();process.stdout.write(dumpPanes());",
    )
    parser = _ActionParser()
    parser.feed(panes["list"])
    assert len(parser.actions) == 2
    for (tag, attrs), row in zip(parser.actions, rows):
        assert tag == "button" and attrs.get("type") == "button"
        assert attrs.get("onclick") == f"show('{row['date']}','{row['hash']}')"


_SHOW_CALL = """\
(async () => {
  const v = FIXTURE["/api/verdicts/2026-09-01/a1b2c3d4"];
  globalThis.fetch = async () => ({ok: true, json: async () => v});
  await show("2026-09-01", "a1b2c3d4");
  process.stdout.write(dumpPanes());
})();
"""

_DETAIL_SECTIONS = (
    "Tier 1 — static gates",
    "all static gates passed",
    "Tier 2 — judge summary",
    "fixture judgment passed",
    "Verdict summary",
    "fixture verdict summary",
    "Judge telemetry",
    "Evidence (1)",
    "Worker brief",
)


def _detail_verdict(items: list[dict]) -> dict:
    """A full verdict record: both stage summaries, a summary, usage, evidence."""
    return {
        "task_id": "JVIEW-PANE",
        "task_title": "Detail pane precedence",
        "passed": True,
        "items": items,
        "stages": {
            "tier1": {"id": "tier1", "passed": True, "summary": "all static gates passed"},
            "tier2": {
                "id": "tier2",
                "passed": True,
                "summary": "fixture judgment passed",
                "items": [
                    {
                        "criterion": "The pane renders the tier-2 item",
                        "status": "PASS",
                        "detail": "tier-2 item detail",
                    }
                ],
            },
        },
        "summary": "fixture verdict summary",
        "evaluated_at": "2026-09-01T12:00:00Z",
        "usage": {
            "priced": False,
            "cost_usd": None,
            "rows": 3,
            "tokens_in": 1000,
            "tokens_out": 250,
            "cache_read": 0,
            "steps": ["ai_eval"],
            "model": "",
        },
        "evidence": {
            "items": [
                {
                    "name": "brief",
                    "label": "Worker brief",
                    "bytes": 42,
                    "truncated": False,
                    "source": "GITREINS_WORKER_BRIEF: /tmp/brief.md",
                }
            ]
        },
    }


def test_detail_pane_parenthesizes_the_criteria_fallback(live_server: object) -> None:
    """`||` binds to the criteria join alone, never to the whole header.

    Structural check on the served page source, independent of node: the
    fallback paragraph must sit inside a parenthesized group whose other
    operand is the criteria join, and the tier-1 section must follow that
    group as its own concatenated operand.
    """
    show = extract_statement(viewer_script(live_server), "async function show(")

    assert re.search(
        r"\)\.join\(''\)\s*\|\|\s*'<p[^']*" + _DETAIL_FALLBACK + r"</p>'\)\s*\+",
        show,
        re.S,
    ), "the criteria fallback is not parenthesized against the concatenation"
    assert not re.search(_DETAIL_FALLBACK + r"</p>'\s*\+", show), (
        "the criteria fallback is still concatenated straight into the tier-1 "
        "section, so `||` binds to the whole header string and every section "
        "after the criteria block is unreachable"
    )


def test_detail_pane_renders_the_fallback_and_every_section(
    live_server: object, tmp_path: Path
) -> None:
    """Empty top-level items: fallback paragraph AND all sections render."""
    panes = run_viewer_js(
        viewer_script(live_server),
        tmp_path,
        {"/api/verdicts/2026-09-01/a1b2c3d4": _detail_verdict([])},
        _SHOW_CALL,
    )
    html = panes["detail"]

    assert _DETAIL_FALLBACK in html, "the empty-items fallback never reached the pane"
    for section in _DETAIL_SECTIONS:
        assert section in html, f"section {section!r} never reached the pane"


def test_detail_pane_renders_the_items_and_every_section(
    live_server: object, tmp_path: Path
) -> None:
    """Non-empty items: the graded items AND all sections render."""
    panes = run_viewer_js(
        viewer_script(live_server),
        tmp_path,
        {
            "/api/verdicts/2026-09-01/a1b2c3d4": _detail_verdict(
                [
                    {
                        "criterion": "The pane renders the graded item",
                        "status": "PASS",
                        "detail": "graded item detail",
                    }
                ]
            )
        },
        _SHOW_CALL,
    )
    html = panes["detail"]

    assert "The pane renders the graded item" in html
    assert "graded item detail" in html
    assert _DETAIL_FALLBACK not in html
    for section in _DETAIL_SECTIONS:
        assert section in html, f"section {section!r} never reached the pane"


_BOOT_CALL = """\
(async () => {
  await boot();
  process.stdout.write(dumpPanes());
})();
"""

_EMPTY_LISTS = {
    "/api/stats": {"repo": "fixture", "generated": "now", "path": "/tmp/fixture", "usage": None},
    "/api/verdicts": {"verdicts": []},
    "/api/events": {"events": []},
    "/api/ticks": {"ticks": [], "project": "fixture-project"},
    "/api/qa": {"runs": [], "ledger": "/tmp/fixture/qa.jsonl"},
}


def test_list_panels_keep_the_bare_join_fallback(live_server: object, tmp_path: Path) -> None:
    """The other `X.join('')||'<p…>'` panels still work in both directions.

    Their left operand is the bare join — an empty string is falsy — so the
    fallback fires on an empty list and never swallows the rows on a populated
    one. Pinned here so the detail-pane fix stays local to the detail pane.
    """
    script = viewer_script(live_server)

    empty = run_viewer_js(script, tmp_path, dict(_EMPTY_LISTS), _BOOT_CALL)
    assert "no judgments match" in empty["list"]
    assert "no scheduler ticks recorded for fixture-project" in empty["ticklist"]
    assert "no QA runs recorded" in empty["qalist"]

    populated = {key: value for key, value in _EMPTY_LISTS.items()}
    populated["/api/ticks"] = {
        "ticks": [
            {
                "status": "completed",
                "outcome": "committed",
                "spawned_at": "2026-09-01T12:00:00",
                "commits": 2,
                "files": 3,
                "cost": 0.01,
            }
        ],
        "project": "fixture-project",
    }
    populated["/api/qa"] = {
        "runs": [
            {
                "ts": "2026-09-01T12:05:00",
                "verdict": "PASS",
                "kind": "repro",
                "cells": {"a": "pass"},
                "exit_code": 0,
                "commit": "deadbee",
            }
        ],
        "ledger": "/tmp/fixture/qa.jsonl",
    }
    filled = run_viewer_js(script, tmp_path, populated, _BOOT_CALL)

    assert "committed" in filled["ticklist"]
    assert "no scheduler ticks recorded" not in filled["ticklist"]
    assert "cells 1/1 passed" in filled["qalist"]
    assert "no QA runs recorded" not in filled["qalist"]


def test_health_endpoint_answers_a_liveness_probe(live_server: object, repo_fixture: str) -> None:
    """REVIEW-GITREINS-022: a probe must not need /api/stats to answer "up?".

    The review found /health returning 404 on a running server, so a
    supervisor, container healthcheck or smoke test had to reach for
    /api/stats — which aggregates every verdict in the repo — just to learn the
    process was alive.
    """
    import os

    from engine.version import __version__

    status, body = get(live_server, "/health")

    assert status == 200
    payload = json_body(body)
    assert payload["status"] == "ok"
    assert payload["version"] == __version__
    assert payload["repo"] == os.path.basename(os.path.abspath(str(repo_fixture["root"])))
    assert payload["path"] == os.path.abspath(str(repo_fixture["root"]))


def test_health_needs_no_verdict_store_to_answer(live_server: object) -> None:
    """Liveness is not a judgment: the body carries no counts and no usage."""
    _status, body = get(live_server, "/health")

    payload = json_body(body)

    for verdict_key in ("total", "passed", "failed", "pass_rate", "usage"):
        assert verdict_key not in payload


# ── list rows: where a verdict's criteria actually live ──────────────────────
# REVIEW-GITREINS-033. `_verdict_row` counted `v.items or stages.tier2.items`
# only, so a tier-2 judge that answered in PROSE — no structured items array
# anywhere in its stages — reported "0 criteria" for criteria that were graded
# and spelled out in the judge's summary. Two further locations are tried after
# the structured ones: a criteria-shaped evidence manifest, and the
# `task_criteria` list `engine.persist` stamps on every verdict it writes.
#
# The last test here is the one that keeps the fix honest: on this repository's
# real records `evidence.items` is the EVIDENCE MANIFEST (the brief, the driver
# log, the graded patch), so a fallback that took that list verbatim would
# report an artifact count as a criterion count — 2 "criteria" for a verdict
# that declared one. A plausible wrong number is worse than a missing one.


def _criteria(n: int) -> list[dict]:
    """``n`` criterion records, the shape a structured tier-2 verdict emits."""
    return [
        {"criterion": f"criterion {i} of {n}", "status": "PASS", "detail": f"evidence {i}"}
        for i in range(1, n + 1)
    ]


def _prose_verdict(**overrides: object) -> dict:
    """A verdict whose tier-2 stage answered in prose: no structured items."""
    verdict = {
        "task_id": "REVIEW-033",
        "task_title": "Prose-judged task",
        "passed": True,
        "items": [],
        "stages": {
            "tier1": {"id": "tier1", "passed": True, "summary": "all static gates passed"},
            "tier2": {
                "id": "tier2",
                "passed": True,
                "summary": "COMPLETE\n  ✓ 1) first criterion: done.\n  ✓ 2) second: done.",
            },
        },
    }
    verdict.update(overrides)
    return verdict


def _recorded_prose_verdict() -> dict:
    """The shape recorded by .gitreins/history/2026-10-22/62e9b852/verdict.json.

    Every field below was read off that record: no top-level criteria, a tier-2
    stage carrying only ``steps``/``summary``, one declared ``task_criteria``
    entry, and an evidence manifest holding the patch artifacts it collected.
    """
    return {
        "task_id": "REVIEW-GITREINS-LLM",
        "task_title": "Coherent LLM defaults, no ambient keys",
        "task_criteria": [
            "1) ambient keys must be opt-in. 2) default base_url/model coherent."
            " 3) pytest -k llm exits 0."
        ],
        "passed": True,
        "items": [],
        "stages": {
            "tier1": {"id": "tier1", "passed": True, "any_failed": False, "summary": "gates ok"},
            "tier2": {
                "id": "tier2",
                "passed": True,
                "any_failed": False,
                "summary": "COMPLETE\n  ✓ 1) ambient keys opt-in.\n  ✓ 3) 108 passed.",
                "steps": [{"id": "tier2", "type": "ai_eval", "passed": True, "output": "COMPLETE"}],
            },
        },
        "evidence": {
            "collected_at": "2026-10-22T00:50:00Z",
            "task_id": "REVIEW-GITREINS-LLM",
            "items": [
                {
                    "name": "patch",
                    "label": "Landed commit patch",
                    "file": "commit.patch",
                    "bytes": 33895,
                    "truncated": False,
                    "source": "git show 918b3a8d59f1",
                },
                {
                    "name": "worktree",
                    "label": "Working-tree diff (graded)",
                    "file": "worktree.patch",
                    "bytes": 262176,
                    "truncated": True,
                    "source": "git diff HEAD (working tree)",
                },
            ],
        },
    }


def test_verdict_row_falls_back_to_criteria_inside_evidence_items() -> None:
    """A criteria-shaped evidence manifest is counted when nothing else is."""
    verdict = _prose_verdict(
        evidence={"collected_at": "2026-09-10T12:00:00Z", "items": _criteria(3)}
    )

    row = serve._verdict_row("2026-09-10", "deadbeef", verdict)

    assert row["n_criteria"] == 3


def test_verdict_row_keeps_structured_items_ahead_of_the_fallbacks() -> None:
    """The existing precedence is preserved: structured criteria still win."""
    tier2_items = [{"criterion": "tier-2 criterion", "status": "PASS", "detail": "detail"}]
    verdict = _prose_verdict(
        evidence={"items": _criteria(3)},
        task_criteria=["declared one", "declared two"],
    )
    verdict["stages"]["tier2"]["items"] = tier2_items

    assert serve._verdict_row("2026-09-10", "deadbeef", verdict)["n_criteria"] == 1

    # …and the legacy top-level list still outranks the tier-2 block.
    verdict["items"] = _criteria(2)
    assert serve._verdict_row("2026-09-10", "deadbeef", verdict)["n_criteria"] == 2


def test_verdict_row_counts_task_criteria_for_a_prose_judged_verdict() -> None:
    """The real prose-judged shape reports the criteria the task declared."""
    verdict = _recorded_prose_verdict()

    row = serve._verdict_row("2026-10-22", "62e9b852", verdict)

    assert row["n_criteria"] == 1
    # The manifest holds TWO artifacts. Counting them as criteria is the
    # failure mode this test exists to forbid: the shipped row said 0, and a
    # verbatim evidence.items fallback would have said 2.
    assert row["n_criteria"] != len(verdict["evidence"]["items"]), (
        "the evidence manifest's artifact count was reported as a criterion count"
    )


def test_verdict_row_counts_zero_only_when_no_criteria_are_recorded() -> None:
    """No structured items, no criteria-shaped evidence, no task_criteria => 0."""
    row = serve._verdict_row("2026-09-10", "deadbeef", _prose_verdict())

    assert row["n_criteria"] == 0


def test_verdict_list_route_reports_criteria_for_a_prose_judged_verdict(tmp_path: Path) -> None:
    """The list route a client actually reads carries the corrected count."""
    entry = tmp_path / ".gitreins" / "history" / "2026-10-22" / "62e9b852"
    entry.mkdir(parents=True)
    (entry / "verdict.json").write_text(json.dumps(_recorded_prose_verdict()), encoding="utf-8")

    with running_server(str(tmp_path)) as address:
        status, body = get(address, "/api/verdicts")

    assert status == 200
    rows = json_body(body)["verdicts"]
    assert [row["task_id"] for row in rows] == ["REVIEW-GITREINS-LLM"]
    assert rows[0]["n_criteria"] == 1


# ── skipped-record disclosure (JVIEW-010) ───────────────────────────────────
# The detail route validates its path segments (``YYYY-MM-DD`` / ``[a-f0-9]{4,16}``),
# so a verdict directory named ``<hash>-<slug>`` can never be served. The viewer
# used to drop such a record from ``total`` in silence. These tests pin the
# disclosure: ``skipped_records`` on /api/stats, the console banner, a viewer
# line, and ``total + skipped_records.count`` reconciling to the on-disk count.


def _write_verdict_record(directory: Path, record: dict) -> None:
    directory.mkdir(parents=True)
    (directory / "verdict.json").write_text(json.dumps(record), encoding="utf-8")


def _judgment_record(task_id: str, passed: bool) -> dict:
    return {
        "task_id": task_id,
        "task_title": f"{task_id} fixture",
        "passed": passed,
        "items": [],
        "evaluated_at": "2026-11-22T12:00:00Z",
    }


@pytest.fixture()
def skipped_repo(tmp_path: Path) -> Path:
    """One servable record, one non-hash-suffix directory, one torn record."""
    history = tmp_path / ".gitreins" / "history" / "2026-11-22"
    _write_verdict_record(history / "a1b2c3d4", _judgment_record("JVIEW-SERVED", True))
    _write_verdict_record(
        history / "3402865f-token-cap-partial",
        _judgment_record("JVIEW-PARTIAL", False),
    )
    torn = history / "deadbeef"
    torn.mkdir()
    (torn / "verdict.json").write_text("{ not json", encoding="utf-8")
    return tmp_path


def _on_disk_verdict_count(workdir: Path) -> int:
    """The corpus size the disclosure must reconcile against."""
    return sum(
        1 for path in (workdir / ".gitreins" / "history").rglob("verdict.json") if path.is_file()
    )


def test_stats_disclose_skipped_records_and_reconcile_to_the_on_disk_count(
    skipped_repo: Path,
) -> None:
    """`total + skipped_records.count` equals the on-disk verdict.json population.

    The corpus holds one servable record, one non-hash-suffix directory and one
    torn record. The silent drop reported total=1 and named neither omission;
    the disclosed path reports total=1 + skipped=2 = the 3 records on disk.
    """
    on_disk = _on_disk_verdict_count(skipped_repo)

    with running_server(str(skipped_repo)) as (host, port):
        stats_status, stats_body = get((host, port), "/api/stats")
        _, list_body = get((host, port), "/api/verdicts")

    assert stats_status == 200
    payload = json_body(stats_body)
    rows = json_body(list_body)["verdicts"]

    assert on_disk == 3
    assert payload["total"] == len(rows) == 1
    assert payload["skipped_records"] == {
        "count": 2,
        "names": ["2026-11-22/3402865f-token-cap-partial", "2026-11-22/deadbeef"],
    }
    assert payload["total"] + payload["skipped_records"]["count"] == on_disk


def test_hash_named_corpus_reports_zero_skipped_and_unchanged_total(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control: a hash-only corpus is disclosed as skipped 0, total unchanged."""
    _write_verdict_record(
        tmp_path / ".gitreins" / "history" / "2026-11-22" / "a1b2c3d4",
        _judgment_record("JVIEW-SERVED", True),
    )

    with running_server(str(tmp_path)) as (host, port):
        _, stats_body = get((host, port), "/api/stats")
        script = viewer_script((host, port))

    payload = json_body(stats_body)
    assert payload["skipped_records"] == {"count": 0, "names": []}
    assert payload["total"] == _on_disk_verdict_count(tmp_path) == 1

    # The console banner stays quiet when nothing is skipped.
    with (
        mock.patch.object(sys, "stdin", open(os.devnull)),
        mock.patch.object(serve, "webbrowser", create=True),
        mock.patch.object(
            serve.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt
        ),
    ):
        serve.serve(str(tmp_path), host="127.0.0.1", port=0, open_browser=False)
    assert "skipped:" not in capsys.readouterr().out

    # …and the viewer's skipped line renders empty for that same payload.
    rendered = run_viewer_js(
        script,
        tmp_path,
        {
            "/api/stats": payload,
            "/api/verdicts": {"verdicts": []},
            "/api/events": {"events": []},
            "/api/ticks": {"ticks": []},
            "/api/qa": {"runs": [], "ledger": ""},
        },
        "(async () => { await boot(); process.stdout.write(dumpPanes()); })();",
    )
    assert rendered["skipped"] == ""


def test_console_banner_names_the_skipped_count(
    skipped_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The console banner names the count and the directories when nonzero."""
    with (
        mock.patch.object(sys, "stdin", open(os.devnull)),
        mock.patch.object(serve, "webbrowser", create=True),
        mock.patch.object(
            serve.ThreadingHTTPServer, "serve_forever", side_effect=KeyboardInterrupt
        ),
    ):
        serve.serve(str(skipped_repo), host="127.0.0.1", port=0, open_browser=False)

    captured = capsys.readouterr()
    assert "skipped: 2 verdict record(s) not served" in captured.out
    assert "2026-11-22/3402865f-token-cap-partial" in captured.out
    assert "2026-11-22/deadbeef" in captured.out


def test_viewer_page_discloses_the_skipped_records(skipped_repo: Path) -> None:
    """The served viewer renders a visible line naming what it did not serve."""
    with running_server(str(skipped_repo)) as (host, port):
        script = viewer_script((host, port))
        _, stats_body = get((host, port), "/api/stats")
        _, list_body = get((host, port), "/api/verdicts")

    rendered = run_viewer_js(
        script,
        skipped_repo,
        {
            "/api/stats": json_body(stats_body),
            "/api/verdicts": json_body(list_body),
            "/api/events": {"events": []},
            "/api/ticks": {"ticks": []},
            "/api/qa": {"runs": [], "ledger": ""},
        },
        "(async () => { await boot(); process.stdout.write(dumpPanes()); })();",
    )
    assert "2 verdict record(s) not served" in rendered["skipped"]
    assert "3402865f-token-cap-partial" in rendered["skipped"]
