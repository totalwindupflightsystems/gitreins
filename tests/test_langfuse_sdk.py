"""Integration tests for the Langfuse Python SDK v4 backend (LANGFUSE-SDK-1).

These run the REAL ``langfuse`` v4 SDK (the ``langfuse`` optional extra) —
not a mock — against a local OTLP/HTTP receiver on loopback, and decode the
protobuf export with the ``opentelemetry-proto`` classes the SDK itself
ships. No external credentials, no external network: every byte stays on
``127.0.0.1``.

Transport reality these tests are shaped around (both verified live against
4.18.0): the SDK v4 exporter endpoint is pinned process-wide at FIRST client
construction (a second ``Langfuse(host=...)`` re-exports to the first), and
``client.flush()`` returns before the network round trip. So this file uses
ONE module-scoped receiver per pytest worker (the pinned endpoint), drains
stragglers between tests, filters decoded spans per task id, and simulates
transport failure via a stalling receiver rather than a dead port.

Covered contracts (the same ones the direct OTLP writer promises):

1. **Backend selection** — the direct writer stays the default; ``sdk``
   selects the SDK transport (case-insensitive); anything unknown fails SAFE
   to the direct writer. Selection changes the transport only.
2. **Opt-in unchanged** — ``GITREINS_LANGFUSE_BACKEND=sdk`` with no explicit
   ``GITREINS_LANGFUSE`` opt-in (or missing keys) constructs no client and
   sends nothing.
3. **Real export when opted in** — the SDK POSTs protobuf to
   ``/api/public/otel/v1/traces`` with Basic auth over the project keys and
   the ``x-langfuse-ingestion-version: 4`` header; the run exports a root
   ``gitreins.judge`` observation with one child per usage row, session id
   set to the task id, and the allowlisted metadata on the wire.
4. **Parent-child parallel context** — a usage row recorded through a
   ``contextvars.copy_context()`` worker (exactly what ``Pipeline.run``
   hands each parallel stage step) attaches to the run's root; concurrent
   runs in separate threads and successive runs each keep their own trace,
   with no cross-run bleed.
6. **Privacy** — only the credential-free allowlist reaches the wire: no
   prompts, no source, no key material (a row carrying planted prompt/secret
   fields exports without them), values clipped to 200 chars; and a REAL
   third-party OTel span carrying ``gen_ai.prompt``/``gen_ai.completion``
   (the ``opentelemetry.instrumentation.openai`` shape) never exports while
   GitReins spans still do — the strict ``is_langfuse_span`` export filter,
   deliberately stricter than the SDK default (which exports gen_ai-carrying
   and known-instrumentor spans, prompts included).
7. **Fail-open** — a rejected export (HTTP 500) or a stalling endpoint
   raises nothing out of the API, and every drain stays bounded.
8. **Degradation** — with the SDK genuinely unavailable, an opted-in sdk-
   backend run still exports through the direct OTLP writer.
9. **Config-mismatch refusal** — a later configuration with a different
   host, keys, or timeout is never silently rerouted through the pinned
   client: the SDK path refuses it, the run falls back to the direct writer
   targeting the REQUESTED destination, and nothing reaches the first one.
   (`tests/test_langfuse_sdk_config_mismatch.py` proves the same contract
   without the extra installed.)
10. **Failed-start cleanup** — when the propagate context cannot enter, the
   already-entered root observation is ended before the failure escapes: a
   later run on the same thread starts a fresh root with no parent (a
   leaked root would silently parent every later run to the aborted trace).
"""

from __future__ import annotations

import base64
import contextvars
import gzip
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# The real SDK v4 and its protobuf classes are hard dependencies of the
# optional ``langfuse`` extra — skip cleanly (rather than fail) when the
# extra is not installed in this environment.
pytest.importorskip("langfuse", minversion="4.0")

import langfuse as _langfuse_pkg  # noqa: E402

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: E402
    ExportTraceServiceRequest,
)

from engine import langfuse, langfuse_sdk  # noqa: E402

_ENV_VARS = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
    "LANGFUSE_DEBUG",
    "LANGFUSE_RELEASE",
    "LANGFUSE_ENVIRONMENT",
    "LANGFUSE_TRACING_ENVIRONMENT",
    "LANGFUSE_SECRET_KEY_FILE",
    "LANGFUSE_PUBLIC_KEY_FILE",
    "GITREINS_LANGFUSE",
    "GITREINS_LANGFUSE_TIMEOUT",
    "GITREINS_LANGFUSE_BACKEND",
    # OTel-side ambient config that could redirect the exporter or restyle
    # the resource — the SDK must be driven only by what GitReins passes it.
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_TRACES_EXPORTER",
)

# Test project keys. Deliberately NOT shaped like real Langfuse keys so no
# secret scanner (human or automated) mistakes fixtures for credentials, and
# so write-time secret redaction never mutates this file's content.
_PUBLIC_KEY = "pk-fixture-public"
_SECRET_KEY = "fixture-secret-not-a-real-key"
_EXPECTED_AUTH = "Basic " + base64.b64encode(f"{_PUBLIC_KEY}:{_SECRET_KEY}".encode("utf-8")).decode(
    "ascii"
)
_LEAK_SENTINEL = "PLANTED-KEY-VALUE-MUST-NOT-EXPORT"


# ── the local OTLP receiver: captures the SDK's real protobuf exports ────────
#
# Module-scoped ON PURPOSE: the SDK pins its exporter endpoint process-wide
# at first client construction, so every SDK-exporting test in this file must
# share one receiver (one per pytest worker under xdist).


class _ReceiverHandler(BaseHTTPRequestHandler):
    lock = threading.Lock()
    captured: list[dict[str, Any]] = []
    response_code = 200
    delay_s = 0.0

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        entry = {
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "ctype": self.headers.get("Content-Type"),
            "encoding": self.headers.get("Content-Encoding"),
            "ingestion": self.headers.get("x-langfuse-ingestion-version"),
            "body": body,
        }
        with _ReceiverHandler.lock:
            _ReceiverHandler.captured.append(entry)
            delay = _ReceiverHandler.delay_s
            code = _ReceiverHandler.response_code
        if delay:
            # Transport-failure simulation: hold the connection longer than
            # the exporter's read timeout.
            time.sleep(delay)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"partialSuccess":{}}' if code == 200 else b"boom")

    def log_message(self, *args: Any) -> None:  # silence the test log
        pass


@pytest.fixture(scope="module")
def receiver() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ReceiverHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _clean_env_drain_and_settle(monkeypatch: pytest.MonkeyPatch, receiver: str):
    """No ambient Langfuse/OTel config; a quiet wire; clean captures per test."""
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Drain the previous test's late stragglers BEFORE clearing, so a decode
    # never sees another test's spans (the SDK exports eagerly per span; its
    # background retries can land after the test body returned).
    _wait_for_captured(0, timeout=8.0)
    with _ReceiverHandler.lock:
        _ReceiverHandler.captured = []
        _ReceiverHandler.response_code = 200
        _ReceiverHandler.delay_s = 0.0
    yield
    with _ReceiverHandler.lock:
        _ReceiverHandler.response_code = 200
        _ReceiverHandler.delay_s = 0.0
    langfuse.flush(3.0)


def _enable_sdk(monkeypatch: pytest.MonkeyPatch, host: str, timeout: str = "3") -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", _PUBLIC_KEY)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", _SECRET_KEY)
    monkeypatch.setenv("LANGFUSE_HOST", host)
    monkeypatch.setenv("GITREINS_LANGFUSE", "1")
    monkeypatch.setenv("GITREINS_LANGFUSE_TIMEOUT", timeout)
    monkeypatch.setenv("GITREINS_LANGFUSE_BACKEND", "sdk")


def _wait_for_captured(
    count: int, timeout: float = 8.0, quiet: float = 0.6
) -> list[dict[str, Any]]:
    """Wait until >= ``count`` POSTs arrived AND the wire went quiet.

    ``flush_at=1`` makes the SDK export per span, and the batch processor may
    coalesce spans into one POST or split them — so tests wait for quiescence
    (no new POSTs for ``quiet`` seconds) instead of an exact POST count
    before decoding. Without it, a decode that starts after the first POST
    races the root span's POST and sees only the child.
    """
    deadline = time.time() + timeout
    quiet_deadline: float | None = None
    last_n = -1
    while time.time() < deadline:
        with _ReceiverHandler.lock:
            n = len(_ReceiverHandler.captured)
        if n != last_n:
            last_n = n
            quiet_deadline = time.time() + quiet
        if quiet_deadline is not None and time.time() >= quiet_deadline and n >= count:
            break
        time.sleep(0.02)
    with _ReceiverHandler.lock:
        return list(_ReceiverHandler.captured)


# ── protobuf decoding helpers ────────────────────────────────────────────────


def _decoded_requests(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Decode every captured OTLP protobuf body into span dicts."""
    decoded: list[dict[str, Any]] = []
    for entry in captured:
        body = entry["body"]
        if entry.get("encoding") == "gzip":
            body = gzip.decompress(body)
        request = ExportTraceServiceRequest.FromString(body)
        for resource_spans in request.resource_spans:
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    attrs: dict[str, str] = {}
                    for kv in span.attributes:
                        which = kv.value.WhichOneof("value")
                        attrs[kv.key] = str(getattr(kv.value, which)) if which else ""
                    decoded.append(
                        {
                            "entry": entry,
                            "name": span.name,
                            "trace_id": span.trace_id.hex(),
                            "span_id": span.span_id.hex(),
                            "parent_id": span.parent_span_id.hex() if span.parent_span_id else "",
                            "attrs": attrs,
                        }
                    )
    return decoded


def _spans_for_task(spans: list[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
    """Only the spans of one run — session.id == task id on every span."""
    return [s for s in spans if s["attrs"].get("session.id") == task_id]


def _root_of(spans: list[dict[str, Any]]) -> dict[str, Any] | None:
    roots = [s for s in spans if s["name"] == "gitreins.judge" and not s["parent_id"]]
    return roots[0] if roots else None


def _all_attr_values(spans: list[dict[str, Any]]) -> list[str]:
    values: list[str] = []
    for span in spans:
        values.extend(span["attrs"].values())
    return values


def _run_one(workdir: str, task_id: str, step: str, row: dict[str, Any] | None = None) -> Any:
    """One judge run through the SDK backend: start → row → finish."""
    trace = langfuse.judge_trace_start(workdir, {"id": task_id}, "pre-eval")
    assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)
    langfuse.note_usage_row(
        row
        or {
            "ts": time.time(),
            "step": step,
            "tokens_in": 101,
            "tokens_out": 22,
            "cache_read": 5,
            "cache_write": 7,
            "outcome": "graded",
            "model": "deepseek-v4-pro",
            "base_url_source": "config",
            "api_key_source": "env",
        }
    )
    langfuse.judge_trace_finish(trace, passed=True)
    return trace


# ── 1. backend selection ─────────────────────────────────────────────────────


def test_default_backend_is_direct_otlp() -> None:
    """No GITREINS_LANGFUSE_BACKEND → the dependency-free writer, unchanged."""
    env = {
        "GITREINS_LANGFUSE": "1",
        "LANGFUSE_PUBLIC_KEY": _PUBLIC_KEY,
        "LANGFUSE_SECRET_KEY": _SECRET_KEY,
        "LANGFUSE_HOST": "http://127.0.0.1:1",
    }
    config = langfuse.LangfuseConfig.from_env(env)
    assert config is not None
    assert config.backend == "otlp"


def test_sdk_backend_selected_case_insensitively() -> None:
    env = {
        "GITREINS_LANGFUSE": "1",
        "LANGFUSE_PUBLIC_KEY": _PUBLIC_KEY,
        "LANGFUSE_SECRET_KEY": _SECRET_KEY,
        "LANGFUSE_HOST": "http://127.0.0.1:1",
        "GITREINS_LANGFUSE_BACKEND": " SDK ",
    }
    config = langfuse.LangfuseConfig.from_env(env)
    assert config is not None
    assert config.backend == "sdk"


def test_unknown_backend_fails_safe_to_direct_otlp(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = {
        "GITREINS_LANGFUSE": "1",
        "LANGFUSE_PUBLIC_KEY": _PUBLIC_KEY,
        "LANGFUSE_SECRET_KEY": _SECRET_KEY,
        "LANGFUSE_HOST": "http://127.0.0.1:1",
        "GITREINS_LANGFUSE_BACKEND": "banana",
    }
    monkeypatch.setattr(langfuse, "_backend_warning_emitted", False)
    with caplog.at_level("WARNING", logger="engine.langfuse"):
        config = langfuse.LangfuseConfig.from_env(env)
    assert config is not None
    assert config.backend == "otlp"
    assert any("GITREINS_LANGFUSE_BACKEND unrecognized" in r.message for r in caplog.records)


# ── 2. opt-in unchanged ──────────────────────────────────────────────────────


def test_sdk_backend_without_explicit_optin_is_inert(receiver: str) -> None:
    """Backend=sdk alone (ambient keys, no GITREINS_LANGFUSE) enables nothing."""
    before = langfuse_sdk._client
    trace = langfuse.judge_trace_start(
        "/tmp/r", {"id": "T-INERT"}, "pre-eval", {"GITREINS_LANGFUSE_BACKEND": "sdk"}
    )
    assert trace is None
    assert langfuse_sdk._client is before  # no client constructed
    assert _wait_for_captured(0, timeout=0.3) == []


def test_sdk_backend_without_keys_is_inert(receiver: str) -> None:
    """Opt-in switch without both project keys enables nothing."""
    before = langfuse_sdk._client
    trace = langfuse.judge_trace_start(
        "/tmp/r",
        {"id": "T-INERT"},
        "pre-eval",
        {"GITREINS_LANGFUSE": "1", "GITREINS_LANGFUSE_BACKEND": "sdk"},
    )
    assert trace is None
    assert langfuse_sdk._client is before  # no client constructed


# ── 3. real export when opted in ─────────────────────────────────────────────


def test_sdk_run_exports_parent_child_trace_to_receiver(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    _run_one(str(tmp_path), "T-LIVE", "tier2")
    captured = _wait_for_captured(1)
    assert captured, "SDK exported nothing to the local receiver"

    # Endpoint + auth + ingestion pin, straight off the wire.
    for entry in captured:
        assert entry["path"] == "/api/public/otel/v1/traces"
        assert entry["auth"] == _EXPECTED_AUTH
        assert entry["ingestion"] == "4"
        assert entry["ctype"] == "application/x-protobuf"

    spans = _spans_for_task(_decoded_requests(captured), "T-LIVE")
    assert spans, "captured request carried no spans for T-LIVE"

    root = _root_of(spans)
    children = [s for s in spans if s["name"].startswith("gitreins.step.")]
    assert root is not None
    assert [c["name"] for c in children] == ["gitreins.step.tier2"]

    child = children[0]
    # Parent-child linkage on one trace id.
    assert child["trace_id"] == root["trace_id"]
    assert child["parent_id"] == root["span_id"]

    # Trace-level attributes: name + session id == task id.
    assert root["attrs"].get("langfuse.trace.name") == "gitreins.judge"
    assert root["attrs"].get("session.id") == "T-LIVE"
    assert child["attrs"].get("session.id") == "T-LIVE"

    # Run identity + step payload ride observation metadata (v4
    # observations-first model), matching the direct writer's attributes.
    assert root["attrs"].get("langfuse.observation.metadata.gitreins.task_id") == "T-LIVE"
    assert root["attrs"].get("langfuse.observation.metadata.gitreins.trigger") == "pre-eval"
    assert child["attrs"].get("langfuse.observation.metadata.gitreins.tokens_in") == "101"
    assert child["attrs"].get("langfuse.observation.metadata.gitreins.tokens_out") == "22"
    assert child["attrs"].get("langfuse.observation.metadata.gitreins.model") == "deepseek-v4-pro"
    assert child["attrs"].get("langfuse.observation.metadata.gitreins.outcome") == "graded"

    # The SDK scope (not third-party instrumentation) created every span.
    request = ExportTraceServiceRequest.FromString(captured[0]["body"])
    for resource_spans in request.resource_spans:
        for scope_spans in resource_spans.scope_spans:
            assert scope_spans.scope.name == "langfuse-sdk"


def test_flush_reports_drained_once_received(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    _run_one(str(tmp_path), "T-FLUSH", "tier2")
    captured = _wait_for_captured(1)
    assert captured, "nothing reached the wire"
    assert langfuse.flush(8.0) is True  # already drained → reports drained


# ── 4. parent-child parallel context ─────────────────────────────────────────


def test_usage_row_from_worker_thread_attaches_to_root(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    """copy_context() worker (Pipeline.run's parallel-stage seam) keeps the link."""
    _enable_sdk(monkeypatch, receiver)
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-PAR"}, "pre-eval")
    assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)

    worker_context = contextvars.copy_context()

    def worker() -> None:
        # engine.usage.append_usage_row → engine.langfuse.note_usage_row on
        # the copied context — the exact path a parallel stage step takes.
        # (The dispatch is fire-and-forget and returns None; the WIRE
        # assertions below prove the row reached the run's root.)
        langfuse.note_usage_row(
            {
                "ts": time.time(),
                "step": "parallel-step",
                "tokens_in": 3,
                "tokens_out": 1,
                "outcome": "ok",
            }
        )

    # Finish on EVERY exit: an unfinished root context would nest every later
    # main-thread run under this trace and poison the whole file's decodes.
    try:
        worker_context.run(worker)
    finally:
        langfuse.judge_trace_finish(trace, passed=True)

    spans = _spans_for_task(_decoded_requests(_wait_for_captured(1)), "T-PAR")
    root = _root_of(spans)
    children = [s for s in spans if s["name"] == "gitreins.step.parallel-step"]
    assert root is not None
    assert len(children) == 1
    assert children[0]["parent_id"] == root["span_id"]
    assert children[0]["trace_id"] == root["trace_id"]


def test_concurrent_runs_keep_traces_isolated(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    """Two runs in parallel threads: disjoint trace ids, no cross-parenting."""
    _enable_sdk(monkeypatch, receiver)
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def run(task_id: str, step: str) -> None:
        try:
            barrier.wait()
            trace = langfuse.judge_trace_start(str(tmp_path), {"id": task_id}, "pre-eval")
            assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)
            langfuse.note_usage_row(
                {"ts": time.time(), "step": step, "tokens_in": 1, "tokens_out": 1}
            )
            langfuse.judge_trace_finish(trace, passed=True)
        except Exception as exc:  # surfaced below — never asserted inside
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=("T-A", "step-a")),
        threading.Thread(target=run, args=("T-B", "step-b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors

    spans = _decoded_requests(_wait_for_captured(2, timeout=8.0))
    root_a = _root_of(_spans_for_task(spans, "T-A"))
    root_b = _root_of(_spans_for_task(spans, "T-B"))
    assert root_a is not None and root_b is not None
    # Disjoint traces — no bleed across concurrent runs.
    assert root_a["trace_id"] != root_b["trace_id"]
    child_a = [s for s in spans if s["name"] == "gitreins.step.step-a"]
    child_b = [s for s in spans if s["name"] == "gitreins.step.step-b"]
    assert len(child_a) == 1 and len(child_b) == 1
    assert child_a[0]["parent_id"] == root_a["span_id"]
    assert child_a[0]["trace_id"] == root_a["trace_id"]
    assert child_b[0]["parent_id"] == root_b["span_id"]
    assert child_b[0]["trace_id"] == root_b["trace_id"]


def test_successive_runs_do_not_bleed(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    _run_one(str(tmp_path), "T-ONE", "step-one")
    _run_one(str(tmp_path), "T-TWO", "step-two")

    spans = _decoded_requests(_wait_for_captured(2, timeout=8.0))
    root_one = _root_of(_spans_for_task(spans, "T-ONE"))
    root_two = _root_of(_spans_for_task(spans, "T-TWO"))
    assert root_one is not None and root_two is not None
    assert root_one["trace_id"] != root_two["trace_id"]
    for root, step_name, task_id in (
        (root_one, "gitreins.step.step-one", "T-ONE"),
        (root_two, "gitreins.step.step-two", "T-TWO"),
    ):
        children = [s for s in spans if s["name"] == step_name]
        assert len(children) == 1
        assert children[0]["parent_id"] == root["span_id"]
        assert children[0]["trace_id"] == root["trace_id"]
        # The child's trace-level task metadata matches ITS OWN root.
        assert children[0]["attrs"].get("langfuse.trace.metadata.gitreins.task_id") == task_id


# ── 5. privacy ───────────────────────────────────────────────────────────────


def test_row_planted_prompt_and_secrets_never_reach_the_wire(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-PRIV"}, "pre-eval")
    assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)
    langfuse.note_usage_row(
        {
            "ts": time.time(),
            "step": "tier2",
            "tokens_in": 9,
            "tokens_out": 1,
            "outcome": "graded",
            # Planted fields the allowlist must NOT forward:
            "prompt": "PROMPT-SENTINEL-never-export",
            "source_code": "SOURCE-SENTINEL-never-export",
            "api_key": _LEAK_SENTINEL,
            "diff": "DIFF-SENTINEL",
        }
    )
    langfuse.judge_trace_finish(trace, passed=True)

    captured = _wait_for_captured(1)
    assert captured
    body_text = repr(_decoded_requests(captured))
    for sentinel in (
        "PROMPT-SENTINEL-never-export",
        "SOURCE-SENTINEL-never-export",
        _LEAK_SENTINEL,
        "DIFF-SENTINEL",
    ):
        assert sentinel not in body_text
    # The project secret rides ONLY the transport auth header, never telemetry.
    assert all(entry["auth"] == _EXPECTED_AUTH for entry in captured)
    assert all(_SECRET_KEY not in v for v in _all_attr_values(_decoded_requests(captured)))


def test_foreign_genai_span_never_exports_but_gitreins_spans_do(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    """REAL-WIRE negative control: a third-party OTel span carrying
    ``gen_ai.prompt``/``gen_ai.completion`` — exactly what
    ``opentelemetry.instrumentation.openai`` emits — must never reach the
    Langfuse endpoint, while GitReins' own spans still export.

    The span is created through the REAL OpenTelemetry SDK with the SAME
    instrumentation scope name the OpenAI instrumentation registers, so the
    LangfuseSpanProcessor filters precisely what that library produces on a
    real host. The SDK v4 DEFAULT filter exports this span (it matches both
    ``is_genai_span`` and ``is_known_llm_instrumentor`` — the scope name is in
    the SDK's ``KNOWN_LLM_INSTRUMENTATION_SCOPE_PREFIXES``); only the strict
    ``should_export_span=is_langfuse_span`` configuration keeps it local, so
    this test fails on the default configuration.
    """
    from opentelemetry import trace as otel_trace  # ships with the langfuse extra

    _enable_sdk(monkeypatch, receiver)
    # The run first: client construction installs the global TracerProvider,
    # so the foreign tracer below resolves to the REAL provider and its span
    # flows through the same LangfuseSpanProcessor (filter included).
    _run_one(str(tmp_path), "T-FILT", "tier2")
    foreign_tracer = otel_trace.get_tracer("opentelemetry.instrumentation.openai", "2.1.0")
    with foreign_tracer.start_as_current_span("openai.chat") as foreign:
        foreign.set_attribute("gen_ai.system", "openai")
        foreign.set_attribute("gen_ai.prompt", "FOREIGN-PROMPT-SENTINEL never export")
        foreign.set_attribute("gen_ai.completion", "FOREIGN-COMPLETION-SENTINEL never export")

    captured = _wait_for_captured(1)
    assert captured, "GitReins run never reached the receiver"

    # Positive control: GitReins' own spans exported — root + child, intact.
    spans = _spans_for_task(_decoded_requests(captured), "T-FILT")
    root = _root_of(spans)
    children = [s for s in spans if s["name"].startswith("gitreins.step.")]
    assert root is not None
    assert len(children) == 1
    assert children[0]["parent_id"] == root["span_id"]

    # Negative control, structural: EVERY protobuf POST carries spans from
    # the langfuse-SDK instrumentation scope ONLY — a foreign export would
    # surface here under its own scope name.
    for entry in captured:
        request = ExportTraceServiceRequest.FromString(
            gzip.decompress(entry["body"]) if entry.get("encoding") == "gzip" else entry["body"]
        )
        for resource_spans in request.resource_spans:
            for scope_spans in resource_spans.scope_spans:
                assert scope_spans.scope.name == "langfuse-sdk"

    # Negative control, content: neither the foreign span nor its gen_ai
    # payloads exist anywhere in the decoded wire data.
    decoded_text = repr(_decoded_requests(captured))
    assert "openai.chat" not in decoded_text
    assert "FOREIGN-PROMPT-SENTINEL" not in decoded_text
    assert "FOREIGN-COMPLETION-SENTINEL" not in decoded_text
    assert "gen_ai" not in decoded_text


def test_long_values_are_clipped_on_the_wire(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "x" * 500}, "pre-eval")
    assert trace is not None
    assert len(trace.task_id) == 200  # module clips before the SDK ever sees it
    langfuse.judge_trace_finish(trace, passed=True)

    captured = _wait_for_captured(1)
    assert captured
    spans = _decoded_requests(captured)
    roots = [
        s
        for s in spans
        if s["name"] == "gitreins.judge"
        and s["attrs"].get("langfuse.observation.metadata.gitreins.task_id") == "x" * 200
    ]
    assert roots, "clipped root span missing from the wire"
    for span in spans:
        for value in span["attrs"].values():
            assert len(value) <= 200


def test_error_outcome_exports_constant_marker_and_level(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-ERR"}, "pre-eval")
    assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)
    langfuse.note_usage_row(
        {"ts": time.time(), "step": "tier2", "tokens_in": 1, "tokens_out": 1, "outcome": "error"}
    )
    # The pipeline passes the CONSTANT marker, never exception text — mirror it.
    langfuse.judge_trace_finish(trace, error="pipeline raised")

    spans = _spans_for_task(_decoded_requests(_wait_for_captured(1)), "T-ERR")
    root = _root_of(spans)
    child = next((s for s in spans if s["name"] == "gitreins.step.tier2"), None)
    assert root is not None and child is not None
    assert root["attrs"].get("langfuse.observation.level") == "ERROR"
    assert root["attrs"].get("langfuse.observation.metadata.gitreins.error") == "pipeline raised"
    assert child["attrs"].get("langfuse.observation.level") == "ERROR"
    assert child["attrs"].get("langfuse.observation.metadata.gitreins.outcome") == "error"


# ── 6. fail-open ─────────────────────────────────────────────────────────────


def test_rejected_export_raises_nothing(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    _enable_sdk(monkeypatch, receiver)
    _ReceiverHandler.response_code = 500
    started = time.monotonic()
    _run_one(str(tmp_path), "T-500", "tier2")
    assert langfuse.flush(3.0) in (True, False)  # never raises
    assert time.monotonic() - started < 15  # bounded, not hung
    assert _wait_for_captured(1), "export was attempted against the receiver"


def test_transport_failure_is_bounded_and_silent(
    monkeypatch: pytest.MonkeyPatch, receiver: str, tmp_path: Path
) -> None:
    """A stalling endpoint (read timeout + retries) must stay fail-open.

    The SDK pins its exporter process-wide, so transport failure is simulated
    by making the SHARED receiver hold connections longer than the exporter's
    read timeout — the same failure class as an unreachable host, exercised
    through the pinned endpoint.

    The client MUST be requested with the SAME configuration every other test
    in this module uses: the pinned client refuses a divergent config
    (``SdkConfigMismatchError``), and this test would silently fall back to
    the direct writer (and leak a direct-writer exporter into the process
    registry). The failure comes from the stall, not from a different
    timeout knob: the receiver holds each connection 6s while the pinned
    exporter's read timeout is 3s.
    """
    _enable_sdk(monkeypatch, receiver)
    _ReceiverHandler.delay_s = 6.0
    started = time.monotonic()
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-SLOW"}, "pre-eval")
    assert isinstance(trace, langfuse_sdk.SdkJudgeRunTrace)  # opt-in is valid
    trace.note_usage_row({"ts": time.time(), "step": "tier2"})
    langfuse.judge_trace_finish(trace, passed=True)
    drained = langfuse.flush(1.0)
    elapsed = time.monotonic() - started
    assert drained is False  # not drained within the bound — reported honestly
    assert elapsed < 8, f"unbounded shutdown flush: {elapsed:.1f}s"
    assert _wait_for_captured(1), "export was attempted against the receiver"


# ── 7. degradation: SDK unavailable → direct writer still exports ────────────


def test_missing_sdk_falls_back_to_direct_otlp_writer(
    monkeypatch: pytest.MonkeyPatch,
    receiver: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_sdk(monkeypatch, receiver)
    monkeypatch.setattr(langfuse_sdk, "_Langfuse", None, raising=False)
    monkeypatch.setattr(langfuse, "_backend_warning_emitted", False)
    # The fallback path builds a DIRECT-writer exporter in the process-global
    # registry — tests/test_langfuse.py's inert tests assert that registry is
    # empty, so this test must restore whatever it found, exactly.
    before_exporters = dict(langfuse._exporters)
    try:
        with caplog.at_level("WARNING", logger="engine.langfuse"):
            trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-FALL"}, "pre-eval")
        assert isinstance(trace, langfuse.JudgeRunTrace)  # the direct writer
        assert any("langfuse SDK backend unavailable" in r.message for r in caplog.records)
        langfuse.note_usage_row({"ts": time.time(), "step": "tier2", "tokens_in": 4})
        langfuse.judge_trace_finish(trace, passed=True)
        assert langfuse.flush(3.0) is True

        captured = _wait_for_captured(1)
        assert captured, "fallback must still export the opted-in run"
        entry = captured[0]
        assert entry["path"] == "/api/public/otel/v1/traces"
        assert entry["ingestion"] == "4"
        # The direct writer speaks OTLP/JSON — distinct from the SDK's protobuf.
        assert entry["ctype"] == "application/json"
    finally:
        with langfuse._exporters_lock:
            langfuse._exporters.clear()
            langfuse._exporters.update(before_exporters)


# ── 7b. failed-start cleanup: a broken second context must not leak the root ─


def test_failed_start_does_not_leak_root_context_to_later_runs(
    monkeypatch: pytest.MonkeyPatch,
    receiver: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If ``propagate_attributes`` cannot enter, the already-entered root
    observation must be ended BEFORE the failure escapes.

    The root context manager is entered manually (not via ``with``), so
    nothing else is responsible for exiting it — and an un-exited root stays
    the CURRENT span on this thread. On this SDK version a generator-based
    CM happens to unwind at garbage collection, but that is an
    implementation accident, not a contract: the explicit, CLEAN exit —
    verified here against the REAL client's CM — is what guarantees no later
    run on the thread can ever nest under the aborted trace. (Direct-writer
    JSON POSTs are skipped by the protobuf decode below.)
    """
    _enable_sdk(monkeypatch, receiver)
    # Pin the client first (same shared config as every other test) so the
    # broken start below reuses it and we can wrap ITS root CM.
    config = langfuse.LangfuseConfig.from_env()
    assert config is not None
    client = langfuse_sdk.get_sdk_client(config)

    # The fallback builds a direct-writer exporter in the process-global
    # registry — restore whatever was found, exactly (test_langfuse.py's
    # inert tests assert the registry is empty).
    before_exporters = dict(langfuse._exporters)
    try:

        class _BrokenPropagate:
            """A context manager whose __enter__ always fails."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def __enter__(self) -> None:
                raise RuntimeError("propagate context unavailable")

            def __exit__(self, *args: Any) -> None:
                return None

        exits: list[tuple[Any, Any, Any]] = []
        real_start = client.start_as_current_observation

        class _RootProxy:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._real = real_start(*args, **kwargs)

            def __enter__(self) -> Any:
                return self._real.__enter__()

            def __exit__(self, *args: Any) -> Any:
                exits.append(args)
                return self._real.__exit__(*args)

        monkeypatch.setattr(
            client, "start_as_current_observation", lambda *a, **k: _RootProxy(*a, **k)
        )
        real_propagate = langfuse_sdk._propagate_attributes
        monkeypatch.setattr(langfuse_sdk, "_propagate_attributes", _BrokenPropagate, raising=False)
        # The fallback warning is one-time per process — reset so THIS
        # fallback's warning is observable (monkeypatch restores after).
        monkeypatch.setattr(langfuse, "_backend_warning_emitted", False)
        with caplog.at_level(logging.WARNING):
            aborted = langfuse.judge_trace_start(str(tmp_path), {"id": "T-ABORT"}, "pre-eval")
        # The failed SDK start fell back to the direct writer — run exports.
        assert isinstance(aborted, langfuse.JudgeRunTrace)
        assert any("langfuse SDK backend unavailable" in r.message for r in caplog.records)
        # THE regression: the entered root was ended, explicitly and CLEANLY
        # (no exception forwarded — the SDK must never export exception text
        # for the aborted observation).
        assert exits == [(None, None, None)]

        # The recovery run — SAME thread — must start its own fresh trace.
        monkeypatch.setattr(langfuse_sdk, "_propagate_attributes", real_propagate, raising=False)
        monkeypatch.setattr(client, "start_as_current_observation", real_start)
        _run_one(str(tmp_path), "T-RECOVER", "step-recover")

        captured = _wait_for_captured(1)
        assert captured
        proto = _decoded_requests(
            [e for e in captured if e.get("ctype") == "application/x-protobuf"]
        )
        recover_spans = _spans_for_task(proto, "T-RECOVER")
        recover_root = _root_of(recover_spans)
        assert recover_root is not None
        # Guard the end-to-end property across SDK implementations: a leaked
        # root would show up as this span's parent.
        assert recover_root["parent_id"] == ""
        recover_children = [s for s in recover_spans if s["name"] == "gitreins.step.step-recover"]
        assert len(recover_children) == 1
        assert recover_children[0]["trace_id"] == recover_root["trace_id"]

        # And nothing on the wire parents to the aborted root (it ended with
        # no session id, because propagate never applied to it).
        bare_roots = [
            s for s in proto if s["name"] == "gitreins.judge" and not s["attrs"].get("session.id")
        ]
        for bare in bare_roots:
            assert all(s["parent_id"] != bare["span_id"] for s in proto)
    finally:
        with langfuse._exporters_lock:
            langfuse._exporters.clear()
            langfuse._exporters.update(before_exporters)


# ── SDK-version support record ───────────────────────────────────────────────


def test_sdk_is_v4_per_the_supported_surface() -> None:
    """The backend targets SDK v4 deliberately; v5 is a different major."""
    major = int(_langfuse_pkg.__version__.split(".")[0])
    assert major == 4
    assert langfuse_sdk.sdk_available() is True


# ── 8. config mismatch: a divergent config is never rerouted ─────────────────
#
# The v4 SDK pins its exporter endpoint process-wide at FIRST client
# construction, so a second destination must NEVER be served by the pinned
# client — engine.langfuse_sdk refuses the divergent config instead.


class _SecondDestinationHandler(_ReceiverHandler):
    """A second local endpoint with its OWN capture list (shadowed attr)."""

    captured: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        entry = {
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "ctype": self.headers.get("Content-Type"),
            "encoding": self.headers.get("Content-Encoding"),
            "ingestion": self.headers.get("x-langfuse-ingestion-version"),
            "body": body,
        }
        with _SecondDestinationHandler.lock:
            _SecondDestinationHandler.captured.append(entry)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"partialSuccess":{}}')


# Second project's keys — also deliberately NOT shaped like real keys.
_SECOND_PUBLIC_KEY = "pk-fixture-second-project"
_SECOND_SECRET_KEY = "fixture-second-secret-not-a-real-key"
_SECOND_AUTH = "Basic " + base64.b64encode(
    f"{_SECOND_PUBLIC_KEY}:{_SECOND_SECRET_KEY}".encode("utf-8")
).decode("ascii")


def test_divergent_config_never_reroutes_second_run_to_first_destination(
    monkeypatch: pytest.MonkeyPatch,
    receiver: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Run 1 pins config A; run 2 (config B: other host+keys+timeout) must be
    refused by the SDK path and land ONLY at B's endpoint."""
    _enable_sdk(monkeypatch, receiver)
    _run_one(str(tmp_path), "T-FIRST", "step-first")
    first_captured = _wait_for_captured(1)
    assert _spans_for_task(_decoded_requests(first_captured), "T-FIRST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SecondDestinationHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _SecondDestinationHandler.captured = []
    second_url = f"http://127.0.0.1:{server.server_address[1]}"
    # The fallback builds a direct-writer exporter in the process-global
    # registry — restore whatever was found, exactly (see the missing-SDK
    # fallback test above for why).
    before_exporters = dict(langfuse._exporters)
    try:
        _enable_sdk(monkeypatch, second_url, timeout="5")
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", _SECOND_PUBLIC_KEY)
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", _SECOND_SECRET_KEY)
        monkeypatch.setattr(langfuse, "_backend_warning_emitted", False)
        monkeypatch.setattr(langfuse_sdk, "_mismatch_warning_emitted", False, raising=False)
        with caplog.at_level(logging.WARNING):
            trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-SECOND"}, "pre-eval")
        # The SDK path refused the divergent config → the run still exported,
        # through the direct OTLP writer targeting config B.
        assert isinstance(trace, langfuse.JudgeRunTrace)
        assert langfuse_sdk._client_config_key == (
            receiver,
            _PUBLIC_KEY,
            _SECRET_KEY,
            3.0,
        )  # the pinned client was NOT re-keyed to config B
        langfuse.note_usage_row({"ts": time.time(), "step": "tier2", "tokens_in": 5})
        langfuse.judge_trace_finish(trace, passed=True)
        assert langfuse.flush(5.0) is True

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not _SecondDestinationHandler.captured:
            time.sleep(0.02)
        second_captured = list(_SecondDestinationHandler.captured)
        assert second_captured, "run 2 never reached its own (correct) destination"
        for entry in second_captured:
            assert entry["path"] == "/api/public/otel/v1/traces"
            assert entry["auth"] == _SECOND_AUTH
            assert entry["ctype"] == "application/json"  # direct writer, not the SDK
            assert entry["ingestion"] == "4"
        assert "T-SECOND" in repr(second_captured)

        # THE privacy assertion: nothing from run 2 exists on the FIRST
        # destination (decoded off the SDK's protobuf captures).
        first_spans = _decoded_requests(_wait_for_captured(0))
        assert not _spans_for_task(first_spans, "T-SECOND")
        assert _spans_for_task(first_spans, "T-FIRST")  # sanity: run 1 is there

        # The refusal is loud and value-free.
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("refused" in m and "divergent" in m for m in warnings)
        for secret in (
            _PUBLIC_KEY,
            _SECRET_KEY,
            _SECOND_PUBLIC_KEY,
            _SECOND_SECRET_KEY,
            receiver,
            second_url,
        ):
            for message in warnings:
                assert secret not in message, f"warning disclosed {secret!r}"
    finally:
        server.shutdown()
        server.server_close()
        with langfuse._exporters_lock:
            langfuse._exporters.clear()
            langfuse._exporters.update(before_exporters)


def test_get_sdk_client_reuses_same_config_and_refuses_divergent(
    monkeypatch: pytest.MonkeyPatch, receiver: str
) -> None:
    """Same config → the pinned client; a divergent one → refused, unchanged."""
    _enable_sdk(monkeypatch, receiver)
    config = langfuse.LangfuseConfig.from_env()
    assert config is not None
    first = langfuse_sdk.get_sdk_client(config)
    assert langfuse_sdk.get_sdk_client(config) is first  # reuse preserved

    divergent = langfuse.LangfuseConfig(
        host="http://127.0.0.1:9",
        public_key=_SECOND_PUBLIC_KEY,
        secret_key=_SECOND_SECRET_KEY,
        timeout_s=7.0,
        backend="sdk",
    )
    with pytest.raises(langfuse_sdk.SdkConfigMismatchError):
        langfuse_sdk.get_sdk_client(divergent)
    assert langfuse_sdk._client is first  # pinned client untouched
    assert langfuse_sdk.get_sdk_client(config) is first  # reuse survives refusal
