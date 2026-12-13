"""Tests for the opt-in Langfuse (OTLP/HTTP) judge trace export (LANGFUSE-001).

Covers the contracts the module promises the judge flow:

1. **Inert unless explicitly opted in** — export needs an explicit
   ``GITREINS_LANGFUSE=true`` AND both keys; ambient keys alone enable
   nothing. No keys/switch, no threads, no network, and the local
   ``usage.jsonl`` ledger is byte-identical in behavior.
2. **Transport and redirect safety** — non-HTTPS hosts are refused except
   loopback (tests/self-host), and the trace POST never follows redirects,
   so the Basic-auth credentials can never reach another origin.
3. **Real export when opted in** — a judge run POSTs canonical OTLP/JSON to
   ``/api/public/otel/v1/traces`` with Basic auth and the ingestion-version
   header; usage rows ride the run's trace as child spans.
4. **Fail-open under exporter failure** — an unreachable host, a 500, or a
   hang never raises, never blocks, and never stops the local ledger write.
"""

import base64
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from engine import langfuse, usage

_LANGFUSE_ENV_VARS = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
    "GITREINS_LANGFUSE",
    "GITREINS_LANGFUSE_TIMEOUT",
)


@pytest.fixture(autouse=True)
def _clean_langfuse_env(monkeypatch: pytest.MonkeyPatch):
    """Every test starts from a no-Langfuse environment; settle queues after."""
    for name in _LANGFUSE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    yield
    langfuse.flush(1.0)


def _enable(monkeypatch: pytest.MonkeyPatch, host: str, timeout: str = "2") -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_HOST", host)
    monkeypatch.setenv("GITREINS_LANGFUSE", "1")
    monkeypatch.setenv("GITREINS_LANGFUSE_TIMEOUT", timeout)


def _expected_auth(public: str = "pk-lf-test", secret: str = "sk-lf-test") -> str:
    return "Basic " + base64.b64encode(f"{public}:{secret}".encode("utf-8")).decode("ascii")


def _span_attrs(span: dict[str, Any]) -> dict[str, Any]:
    """``{key: value}`` of one OTLP span's attributes (the raw AnyValue dicts)."""
    return {a["key"]: a["value"] for a in span.get("attributes", [])}


# ── 1. inert when not opted in ───────────────────────────────────────────────


def test_disabled_by_default_is_fully_inert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(langfuse.requests, "post", lambda *a, **k: calls.append(a))

    assert langfuse.is_enabled() is False
    assert langfuse.LangfuseConfig.from_env({}) is None
    assert langfuse.judge_trace_start(str(tmp_path), {"id": "t"}, "pre-eval") is None
    assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=5) is True
    assert langfuse.judge_trace_finish(None) is None
    assert langfuse.note_usage_row({"step": "x", "ts": 1.0}) is None

    assert calls == []
    assert set(langfuse._exporters) == set()  # no exporter machinery was ever created
    rows = usage.load_usage_rows(str(tmp_path))
    assert [r["step"] for r in rows] == ["tier2"]  # local ledger unaffected


def test_usage_row_outside_a_judge_run_is_never_exported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(langfuse.requests, "post", lambda *a, **k: calls.append(a))
    _enable(monkeypatch, "http://127.0.0.1:1")  # enabled, but no active trace

    assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=3) is True
    assert langfuse.flush(0.5) is True
    assert calls == []


def test_enabled_requires_explicit_opt_in_and_both_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient LANGFUSE keys alone must NOT enable export (LANGFUSE-SEC-1)."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    assert langfuse.is_enabled() is False
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    assert langfuse.is_enabled() is False  # keys alone are not opt-in
    monkeypatch.setenv("GITREINS_LANGFUSE", "1")
    assert langfuse.is_enabled() is True


def test_explicit_switch_is_required_and_only_narrows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}
    # Unset, blank, false values, and garbage all keep export off — even with
    # both keys present: ambient keys never opt in on their own.
    for off in (None, "", "0", "false", "no", "off", "banana"):
        env = dict(keys)
        if off is not None:
            env["GITREINS_LANGFUSE"] = off
        assert langfuse.LangfuseConfig.from_env(env) is None, off
    # Forced on, it still cannot enable export without BOTH keys.
    assert langfuse.LangfuseConfig.from_env({"GITREINS_LANGFUSE": "1"}) is None
    assert (
        langfuse.LangfuseConfig.from_env({"GITREINS_LANGFUSE": "1", "LANGFUSE_PUBLIC_KEY": "pk"})
        is None
    )
    cfg = langfuse.LangfuseConfig.from_env({**keys, "GITREINS_LANGFUSE": "1"})
    assert cfg is not None


def test_ambient_keys_without_explicit_opt_in_are_fully_inert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The LANGFUSE-SEC-1 regression: LANGFUSE_* keys set in the environment
    for some other tool must not silently enable trace export."""
    calls: list[Any] = []
    monkeypatch.setattr(langfuse.requests, "post", lambda *a, **k: calls.append(a))
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-ambient")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-ambient")
    # GITREINS_LANGFUSE deliberately left unset.

    assert langfuse.is_enabled() is False
    assert langfuse.LangfuseConfig.from_env(dict(os.environ)) is None
    assert langfuse.judge_trace_start(str(tmp_path), {"id": "t-ambient"}, "pre-eval") is None
    assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=5) is True
    assert langfuse.flush(0.2) is True

    assert calls == []  # zero network
    assert set(langfuse._exporters) == set()  # zero exporter machinery


def test_plain_http_host_allowed_only_for_loopback() -> None:
    """Non-HTTPS LANGFUSE_HOST is refused except loopback (tests/self-host)."""
    keys = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk", "GITREINS_LANGFUSE": "1"}

    def config(host: str) -> langfuse.LangfuseConfig | None:
        return langfuse.LangfuseConfig.from_env({**keys, "LANGFUSE_HOST": host})

    # Loopback may use plain HTTP (tests, self-hosted instances).
    for host in (
        "http://localhost:3000",
        "http://localhost",
        "http://127.0.0.1:9090",
        "http://127.0.0.1",
        "http://[::1]:9090",
        "http://LOCALHOST:3000",  # hostname comparison is case-insensitive
    ):
        cfg = config(host)
        assert cfg is not None, host
        assert cfg.export_url == host.rstrip("/") + langfuse.OTEL_TRACES_PATH

    # Everywhere else — and anything without an explicit https scheme — the
    # Basic-auth transport would be unverifiable, so export stays off.
    for host in (
        "http://langfuse.internal.example",
        "http://langfuse.example.com:8080",
        "http://localhost.example.com",  # looks local, is not loopback
        "ftp://localhost",  # loopback, but not an HTTP(S) transport
        "langfuse.example.com",  # schemeless: transport unverifiable
        "//localhost",  # protocol-relative: scheme unverifiable
    ):
        assert config(host) is None, host

    # HTTPS is always fine, loopback or not (the default host included).
    assert config("https://cloud.langfuse.com") is not None
    assert config("https://localhost:4000") is not None
    assert langfuse.LangfuseConfig.from_env(keys) is not None  # DEFAULT_HOST is HTTPS


def test_export_url_forms_and_auth_header() -> None:
    def config(host: str) -> langfuse.LangfuseConfig:
        return langfuse.LangfuseConfig(host=host, public_key="pk", secret_key="sk", timeout_s=3.0)

    assert config("https://cloud.langfuse.com").export_url == (
        "https://cloud.langfuse.com" + langfuse.OTEL_TRACES_PATH
    )
    assert config("https://us.cloud.langfuse.com/").export_url == (
        "https://us.cloud.langfuse.com" + langfuse.OTEL_TRACES_PATH
    )
    assert config("https://lf.example.com/api/public/otel").export_url == (
        "https://lf.example.com/api/public/otel/v1/traces"
    )
    assert config("https://lf.example.com/api/public/otel/v1/traces").export_url == (
        "https://lf.example.com/api/public/otel/v1/traces"
    )
    assert config("https://cloud.langfuse.com").auth_header == _expected_auth("pk", "sk")


def test_timeout_env_is_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {
        "LANGFUSE_PUBLIC_KEY": "pk",
        "LANGFUSE_SECRET_KEY": "sk",
        "GITREINS_LANGFUSE": "1",
    }
    assert langfuse.LangfuseConfig.from_env(keys).timeout_s == langfuse.DEFAULT_TIMEOUT_S
    assert (
        langfuse.LangfuseConfig.from_env({**keys, "GITREINS_LANGFUSE_TIMEOUT": "99"}).timeout_s
        == 30.0
    )
    assert (
        langfuse.LangfuseConfig.from_env({**keys, "GITREINS_LANGFUSE_TIMEOUT": "0"}).timeout_s
        == 0.1
    )
    assert (
        langfuse.LangfuseConfig.from_env({**keys, "GITREINS_LANGFUSE_TIMEOUT": "zz"}).timeout_s
        == langfuse.DEFAULT_TIMEOUT_S
    )


# ── 2. canonical OTLP/JSON payload shapes ────────────────────────────────────


class _FakeExporter:
    """Stands in for the queue/thread exporter; captures payloads inline."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def export(self, payload: dict[str, Any]) -> bool:
        self.payloads.append(payload)
        return True

    def flush(self, timeout: float) -> bool:
        return True


def _all_spans(trace: langfuse.JudgeRunTrace) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for payload in trace._exporter.payloads:  # type: ignore[attr-defined]
        spans.extend(payload["resourceSpans"][0]["scopeSpans"][0]["spans"])
    return spans


def test_trace_payload_is_canonical_otlp_json() -> None:
    config = langfuse.LangfuseConfig(
        host="https://cloud.langfuse.com", public_key="pk", secret_key="sk", timeout_s=3.0
    )
    trace = langfuse.JudgeRunTrace("/tmp/repo", {"id": "T-42"}, "pre-eval", config, _FakeExporter())
    assert len(trace.trace_id) == 32  # 16 bytes hex
    assert len(trace.root_span_id) == 16  # 8 bytes hex
    int(trace.trace_id, 16)
    int(trace.root_span_id, 16)

    trace.note_usage_row(
        {
            "ts": 1000.5,
            "tokens_in": 120,
            "tokens_out": 9,
            "cache_read": 4,
            "cache_write": 0,
            "step": "tier2",
            "outcome": "graded",
            "model": "deepseek-v4-flash",
            "base_url_source": "env",
            "api_key_source": "env",
        }
    )
    trace.finish(
        passed=True,
        stages={"tier1": {"passed": True}, "tier2": {"passed": True}},
    )

    root = next(s for s in _all_spans(trace) if s["name"] == "gitreins.judge")
    step = next(s for s in _all_spans(trace) if s["name"] == "gitreins.step.tier2")
    assert step["traceId"] == trace.trace_id
    assert step["parentSpanId"] == trace.root_span_id
    assert root["spanId"] == trace.root_span_id
    # int64 timestamps are canonical protobuf-JSON STRINGS, nanosecond scale.
    assert isinstance(root["startTimeUnixNano"], str) and int(root["startTimeUnixNano"]) > 0
    assert root["status"] == {"code": 1}  # STATUS_CODE_OK
    assert step["status"] == {"code": 1}

    root_attrs = _span_attrs(root)
    assert root_attrs["langfuse.trace.name"] == {"stringValue": "gitreins.judge"}
    assert root_attrs["langfuse.session.id"] == {"stringValue": "T-42"}
    assert root_attrs["gitreins.task_id"] == {"stringValue": "T-42"}
    assert root_attrs["gitreins.trigger"] == {"stringValue": "pre-eval"}
    assert root_attrs["gitreins.passed"] == {"boolValue": True}
    assert root_attrs["gitreins.stages_passed"] == {"intValue": "2"}
    assert root_attrs["gitreins.stages_failed"] == {"intValue": "0"}
    assert isinstance(root_attrs["gitreins.duration_ms"]["doubleValue"], float)

    step_attrs = _span_attrs(step)
    assert step_attrs["gitreins.tokens_in"] == {"intValue": "120"}
    assert step_attrs["gitreins.cache_read"] == {"intValue": "4"}
    assert step_attrs["gitreins.outcome"] == {"stringValue": "graded"}
    assert step_attrs["gitreins.model"] == {"stringValue": "deepseek-v4-flash"}
    assert step_attrs["gitreins.api_key_source"] == {"stringValue": "env"}
    assert step_attrs["langfuse.observation.type"] == {"stringValue": "event"}


def test_resource_attributes_and_encoding_helpers() -> None:
    payload = langfuse.encode_export_payload([], resource_attributes=[("service.name", "gitreins")])
    resource_spans = payload["resourceSpans"]
    assert isinstance(resource_spans, list) and len(resource_spans) == 1
    resource_attrs = _span_attrs(resource_spans[0]["resource"])
    assert resource_attrs["service.name"] == {"stringValue": "gitreins"}
    assert resource_attrs["service.version"] == {"stringValue": langfuse._engine_version}
    scope = resource_spans[0]["scopeSpans"][0]["scope"]
    assert scope["name"] == "engine.langfuse"
    assert scope["version"] == langfuse._engine_version
    # Attributes are a LIST of {key, value} entries, never a JSON object
    # (Langfuse's OTLP validation rejects object-form attributes).
    assert isinstance(resource_spans[0]["resource"]["attributes"], list)


def test_error_outcome_marks_span_status_error() -> None:
    config = langfuse.LangfuseConfig(
        host="https://cloud.langfuse.com", public_key="pk", secret_key="sk", timeout_s=3.0
    )
    trace = langfuse.JudgeRunTrace("/tmp/r", {"id": "T"}, "pre-eval", config, _FakeExporter())
    trace.note_usage_row({"ts": 1.0, "step": "tier2", "outcome": "error", "tokens_in": 1})
    step = next(s for s in _all_spans(trace) if s["name"] == "gitreins.step.tier2")
    assert step["status"] == {"code": 2}  # STATUS_CODE_ERROR
    assert _span_attrs(step)["gitreins.outcome"] == {"stringValue": "error"}


def test_privacy_no_freeform_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only allowlisted scalars cross the wire: no diff/source/prompt fields."""
    config = langfuse.LangfuseConfig(
        host="https://cloud.langfuse.com", public_key="pk", secret_key="sk", timeout_s=3.0
    )
    exporter = _FakeExporter()
    trace = langfuse.JudgeRunTrace("/tmp/private-repo", {"id": "T"}, "pre-eval", config, exporter)
    # A hostile/careless caller passes sensitive rows — none of it may export.
    trace.note_usage_row(
        {
            "ts": 1.0,
            "step": "tier2",
            "diff": "+secret_key = ...",
            "prompt": "grade this code",
            "source": "def forbidden(): ...",
            "api_key": "sk-lf-DO-NOT-SEND",
        }
    )
    body = json.dumps(exporter.payloads)
    for needle in ("secret_key", "prompt", "forbidden", "DO-NOT-SEND", "+"):
        assert needle not in body
    # Clipping bounds any string that IS allowlisted.
    long_task = langfuse.JudgeRunTrace("/tmp/r", {"id": "x" * 500}, "pre-eval", config, exporter)
    assert len(long_task.task_id) == langfuse._ATTR_STR_MAX


# ── live HTTP: the real endpoint contract ────────────────────────────────────


class _CaptureHandler(BaseHTTPRequestHandler):
    lock = threading.Lock()
    captured: list[dict[str, Any]] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        entry = {
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "ctype": self.headers.get("Content-Type"),
            "ingestion": self.headers.get("x-langfuse-ingestion-version"),
            "body": json.loads(body.decode("utf-8")),
        }
        with _CaptureHandler.lock:
            _CaptureHandler.captured.append(entry)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args: Any) -> None:  # silence the test log
        pass


@pytest.fixture
def capture_server() -> str:
    _CaptureHandler.captured = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _wait_for_captured(count: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _CaptureHandler.lock:
            if len(_CaptureHandler.captured) >= count:
                return list(_CaptureHandler.captured)
        time.sleep(0.02)
    with _CaptureHandler.lock:
        return list(_CaptureHandler.captured)


def test_judge_run_posts_otlp_traces_to_langfuse_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture_server: str
) -> None:
    _enable(monkeypatch, capture_server)
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-LIVE"}, "pre-eval")
    assert trace is not None
    assert (
        usage.append_usage_row(
            str(tmp_path), step="tier2", tokens_in=11, tokens_out=2, outcome="graded", model="m"
        )
        is True
    )
    langfuse.judge_trace_finish(trace, passed=True)

    posts = _wait_for_captured(2)
    assert len(posts) == 2
    assert {p["path"] for p in posts} == {"/api/public/otel/v1/traces"}
    assert {p["auth"] for p in posts} == {_expected_auth()}
    assert {p["ctype"] for p in posts} == {"application/json"}
    assert {p["ingestion"] for p in posts} == {"4"}

    root_post = next(
        p
        for p in posts
        if p["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] == "gitreins.judge"
    )
    step_post = next(
        p
        for p in posts
        if p["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"]
        == "gitreins.step.tier2"
    )
    root = root_post["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    step = step_post["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert step["traceId"] == root["traceId"]
    assert step["parentSpanId"] == root["spanId"]
    assert _span_attrs(root)["gitreins.task_id"] == {"stringValue": "T-LIVE"}
    assert _span_attrs(step)["gitreins.tokens_in"] == {"intValue": "11"}
    # The context is cleared after the run: later rows are not exported.
    assert langfuse._current_run.get() is None
    assert usage.append_usage_row(str(tmp_path), step="after", tokens_in=1) is True
    assert langfuse.flush(0.5) is True
    assert len(_CaptureHandler.captured) == 2


# ── redirect safety: authorization never leaves the configured origin ────────


def test_post_requests_disable_redirect_following(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every trace POST passes allow_redirects=False — by contract, not luck."""
    kwargs_seen: list[dict[str, Any]] = []

    def _post(*args: Any, **kwargs: Any) -> Any:
        kwargs_seen.append(kwargs)

        class _R:
            status_code = 200

        return _R()

    monkeypatch.setattr(langfuse.requests, "post", _post)
    _enable(monkeypatch, "http://127.0.0.1:1")
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-REDIR-KW"}, "pre-eval")
    assert trace is not None
    langfuse.judge_trace_finish(trace, passed=True)
    assert langfuse.flush(2.0) is True

    assert kwargs_seen, "the trace POST never happened"
    assert all(k.get("allow_redirects") is False for k in kwargs_seen)


def test_redirect_response_is_never_followed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 3xx from the endpoint is not followed: exactly one request, and the
    Basic-auth credentials are never forwarded to another origin."""
    # Another origin (different scheme + port) on a closed port: if a broken
    # client ever followed the redirect, the request would fail loudly there —
    # nothing outside loopback is ever contacted.
    other_origin = "https://127.0.0.1:1/api/public/otel/v1/traces"
    captured: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _Redirect(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with lock:
                captured.append({"path": self.path, "auth": self.headers.get("Authorization")})
            self.send_response(302)
            self.send_header("Location", other_origin)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _enable(monkeypatch, f"http://127.0.0.1:{server.server_address[1]}")
        trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-REDIR"}, "pre-eval")
        assert trace is not None
        langfuse.judge_trace_finish(trace, passed=True)
        assert langfuse.flush(5.0) is True  # the 302 POST still drains the queue
    finally:
        server.shutdown()
        server.server_close()

    assert len(captured) == 1  # the redirect target was never contacted
    assert captured[0]["path"] == langfuse.OTEL_TRACES_PATH


def test_pipeline_run_exports_one_root_span(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture_server: str
) -> None:
    _enable(monkeypatch, capture_server)
    from engine.pipeline import Pipeline

    pipeline = Pipeline({"pipeline": {"stages": []}}, workdir=str(tmp_path))
    results = pipeline.run({"id": "P-1", "title": "t", "criteria": []}, "pre-eval")
    assert results["passed"] is True

    posts = _wait_for_captured(1)
    assert len(posts) == 1
    root = posts[0]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert root["name"] == "gitreins.judge"
    attrs = _span_attrs(root)
    assert attrs["gitreins.task_id"] == {"stringValue": "P-1"}
    assert attrs["gitreins.passed"] == {"boolValue": True}
    # No stage ran, so the run carries no stage counters — absent, not zero.
    assert "gitreins.stages_passed" not in attrs
    assert "gitreins.stages_failed" not in attrs
    assert langfuse._current_run.get() is None


def test_disabled_pipeline_run_never_touches_the_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(langfuse.requests, "post", lambda *a, **k: calls.append(a))
    from engine.pipeline import Pipeline

    pipeline = Pipeline({"pipeline": {"stages": []}}, workdir=str(tmp_path))
    exporters_before = set(langfuse._exporters)
    results = pipeline.run({"id": "P-2", "title": "t", "criteria": []}, "pre-eval")
    assert results["passed"] is True
    assert calls == []
    assert set(langfuse._exporters) == exporters_before  # no exporter created


def test_pipeline_exception_still_exports_root_span_marked_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture_server: str
) -> None:
    _enable(monkeypatch, capture_server)
    from engine.pipeline import Pipeline

    pipeline = Pipeline({"pipeline": {"stages": []}}, workdir=str(tmp_path))

    def _boom(self: Any) -> str:
        raise RuntimeError("run secret diff leaked boom")

    monkeypatch.setattr(Pipeline, "_compute_diff_digest", _boom)
    with pytest.raises(RuntimeError):
        pipeline.run({"id": "P-3", "title": "t", "criteria": []}, "pre-eval")

    posts = _wait_for_captured(1)
    assert len(posts) == 1
    root = posts[0]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert root["status"] == {"code": 2}
    attrs = _span_attrs(root)
    assert attrs["gitreins.error"] == {"stringValue": "pipeline raised"}
    # The exception text never leaves the checkout.
    assert "leaked boom" not in json.dumps(posts)
    assert langfuse._current_run.get() is None


def _parallel_judge_config() -> dict[str, Any]:
    """One parallel stage whose two ai_eval steps append usage rows."""
    return {
        "pipeline": {
            "stages": [
                {
                    "id": "tier2",
                    "parallel": True,
                    "on": ["pre-eval"],
                    "condition": "true",
                    "steps": [
                        {"id": "step_a", "type": "ai_eval", "max_iterations": -1},
                        {"id": "step_b", "type": "ai_eval", "max_iterations": -1},
                    ],
                }
            ]
        }
    }


def _run_parallel_judge(run_id: str, tmp_path: Path, llm_client: Any, verdict: Any) -> None:
    """One REAL ``Pipeline.run`` over the parallel judge stage (production path).

    The usage row is appended by ``_append_judge_usage`` INSIDE the pool
    thread ``_run_parallel_stage`` submits, so this exercises the exact seam
    LANGFUSE-002 fixed: the tier-2 token rows are emitted from worker
    threads that must see the run's trace context. The evaluator itself is
    the only stand-in — every other layer (stage dispatch, executor submit,
    the ledger append, the exporter) is the production code.
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    from engine.pipeline import Pipeline

    pipeline = Pipeline(_parallel_judge_config(), str(tmp_path), llm=llm_client)
    with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
        mock_eval.return_value.evaluate.return_value = verdict
        # Real counter values: _append_judge_usage reads these off the cap.
        mock_eval.return_value.eval_cap = SimpleNamespace(
            cumulative_input_tokens=120,
            cumulative_output_tokens=9,
            cumulative_cache_read=4,
            cumulative_cache_write=0,
        )
        results = pipeline.run({"id": run_id, "title": "t", "criteria": ["c1 shipped"]}, "pre-eval")
    assert results["passed"] is True


def test_parallel_stage_usage_spans_attach_to_the_run_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capture_server: str, llm_client: Any
) -> None:
    """LANGFUSE-002, production path: parallel steps' usage rows attach to the run.

    Pre-fix, ``executor.submit`` ran the step on a pool thread that could
    not see the current-run ContextVar, so the tier-2 rows appended inside a
    parallel stage exported with no parent — the root span had no children.
    Two back-to-back runs also prove NO cross-run contamination: every child
    span attaches to its own run's root by trace id AND parent span id, and
    no run borrows the other's trace.
    """
    from engine.evaluator import Verdict, VerdictItem

    _enable(monkeypatch, capture_server)
    verdict = Verdict(
        verdict="COMPLETE",
        items=[VerdictItem("c1 shipped", "PASS", "ok")],
        summary="done",
    )
    run_ids = ["P-PAR-A", "P-PAR-B"]
    for run_id in run_ids:
        _run_parallel_judge(run_id, tmp_path, llm_client, verdict)

    # 2 runs x (2 parallel child rows + 1 root span) = 6 payloads.
    posts = _wait_for_captured(6)
    assert len(posts) == 6

    roots: dict[str, dict[str, Any]] = {}  # task id -> root span
    children: list[dict[str, Any]] = []
    for post in posts:
        span = post["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        if span["name"] == "gitreins.judge":
            roots[_span_attrs(span)["gitreins.task_id"]["stringValue"]] = span
        else:
            children.append(span)
    assert set(roots) == set(run_ids)
    assert len({r["traceId"] for r in roots.values()}) == 2  # distinct traces
    assert len(children) == 4
    assert sorted(c["name"] for c in children) == [
        "gitreins.step.step_a",
        "gitreins.step.step_a",
        "gitreins.step.step_b",
        "gitreins.step.step_b",
    ]

    # Every child belongs to exactly one run's trace and hangs off THAT
    # run's root span — never a sibling's, never the previous run's.
    task_by_trace = {r["traceId"]: task_id for task_id, r in roots.items()}
    for child in children:
        assert child["traceId"] in task_by_trace
        assert child["parentSpanId"] == roots[task_by_trace[child["traceId"]]]["spanId"]
    for run_id in run_ids:
        run_trace_id = roots[run_id]["traceId"]
        run_children = [c for c in children if c["traceId"] == run_trace_id]
        assert sorted(c["name"] for c in run_children) == [
            "gitreins.step.step_a",
            "gitreins.step.step_b",
        ]
    assert len({c["spanId"] for c in children}) == 4  # no duplicated payloads

    # The child rows carry the measured counters as span metadata.
    step_a = next(c for c in children if c["name"] == "gitreins.step.step_a")
    assert _span_attrs(step_a)["gitreins.tokens_in"] == {"intValue": "120"}

    # The caller's context is clean after both runs; the local ledger still
    # holds every row (export never replaces the accounting path).
    assert langfuse._current_run.get() is None
    rows = usage.load_usage_rows(str(tmp_path))
    assert sorted(r["step"] for r in rows) == ["step_a", "step_a", "step_b", "step_b"]


# ── 3. exporter failure is non-fatal and non-blocking ────────────────────────


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_unreachable_host_never_blocks_or_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enable(monkeypatch, f"http://127.0.0.1:{_closed_port()}", timeout="0.2")
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-DOWN"}, "pre-eval")
    assert trace is not None

    started = time.time()
    assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=7) is True
    langfuse.judge_trace_finish(trace, passed=False)
    assert time.time() - started < 2.0  # emits enqueue only; no blocking wait

    assert langfuse.flush(10.0) is True  # failed POSTs still drain the queue
    rows = usage.load_usage_rows(str(tmp_path))
    assert [r["step"] for r in rows] == ["tier2"]


def test_http_500_is_swallowed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _Reject(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b'{"error": "no"}')

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Reject)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _enable(monkeypatch, f"http://127.0.0.1:{server.server_address[1]}")
        trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-500"}, "pre-eval")
        assert trace is not None
        assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=1) is True
        langfuse.judge_trace_finish(trace, passed=True)
        assert langfuse.flush(5.0) is True
        rows = usage.load_usage_rows(str(tmp_path))
        assert len(rows) == 1  # the judge write itself is untouched
    finally:
        server.shutdown()
        server.server_close()


def test_flush_waits_for_in_flight_post(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """flush() returns only after the queued payloads were handed to requests."""
    released = threading.Event()
    gate = threading.Event()

    def _gated_post(*args: Any, **kwargs: Any) -> Any:
        gate.wait(2.0)
        released.set()

        class _R:
            status_code = 200

            def raise_for_status(self) -> None:
                pass

        return _R()

    monkeypatch.setattr(langfuse.requests, "post", _gated_post)
    _enable(monkeypatch, "http://127.0.0.1:1")
    trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-GATE"}, "pre-eval")
    assert trace is not None
    assert usage.append_usage_row(str(tmp_path), step="tier2", tokens_in=1) is True
    langfuse.judge_trace_finish(trace, passed=True)

    drained: list[bool] = []
    waiter = threading.Thread(target=lambda: drained.append(langfuse.flush(5.0)))
    waiter.start()
    time.sleep(0.2)
    assert drained == []  # still gated
    gate.set()
    waiter.join(5.0)
    assert drained == [True]
    assert released.is_set()
