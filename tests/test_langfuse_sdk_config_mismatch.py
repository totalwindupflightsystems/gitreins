"""Config-mismatch safety of the Langfuse SDK backend (LANGFUSE-SDK-1 privacy).

The Langfuse v4 SDK pins its OTel exporter endpoint process-wide at FIRST
client construction. Before the refusal fix, ``get_sdk_client`` handed a
later run with a DIVERGENT configuration (different host, keys, or timeout)
the still-pinned first client — silently exporting that run's trace to the
FIRST configuration's project: telemetry leaving for a destination its
operator did not configure. These tests prove the fixed contract.

No ``langfuse`` extra required: the tests run in ANY environment. Only the
SDK client CONSTRUCTOR is stubbed (a real client would pin OTel exporter
state process-wide and cannot target two destinations in one process — that
is the very behavior under test), plus — in the failed-start cleanup test —
a context-manager stub standing in for the client's root observation and a
propagate factory whose enter fails; everything else is the real code path:
``LangfuseConfig`` resolution, the refusal, the caller's direct-writer
fallback, and the wire (two real loopback HTTP receivers, the direct OTLP/JSON
writer decoded off the wire).

Covered contracts:

1. **The privacy guarantee** — two independent configurations: run 1 pins
   the client to destination A; run 2 under config B is REFUSED, falls back
   to the direct OTLP writer, and its data arrives ONLY at B's receiver —
   destination A captures nothing.
2. **Same-config reuse preserved** — the pinned client is returned unchanged,
   constructed exactly once, with the config passed through.
3. **Every divergent field is refused** — host, public key, secret key, and
   timeout each trigger the refusal; the pinned client is untouched; no
   second client is ever constructed; same-config reuse survives the refusal.
4. **Disclosure rule** — the refusal warning names no host, URL, or key
   material, and fires once per process.
5. **Failed-start cleanup** — when the propagate context cannot enter, the
   already-entered root observation is ended (cleanly, no exception text
   forwarded) before the failure escapes, and the exception still propagates
   so the caller falls back to the direct writer.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from engine import langfuse, langfuse_sdk  # noqa: E402

# Test-only project keys, deliberately NOT shaped like real Langfuse keys so
# no secret scanner mistakes fixtures for credentials.
_PK_A = "pk-fixture-first-project"
_SK_A = "fixture-first-secret-not-a-real-key"
_PK_B = "pk-fixture-second-project"
_SK_B = "fixture-second-secret-not-a-real-key"
_EXPECTED_AUTH_B = "Basic " + base64.b64encode(f"{_PK_B}:{_SK_B}".encode("utf-8")).decode("ascii")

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
)


# ── the stubbed client constructor (the ONLY fake in this file) ──────────────


class _StubClient:
    """Whatever a real v4 client would have been pinned to: its construction."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def flush(self) -> bool:
        """The real client's blocking drain; a no-op here (nothing queued)."""
        return True


_constructions: list[dict[str, Any]] = []


def _stub_langfuse(**kwargs: Any) -> _StubClient:
    _constructions.append(kwargs)
    return _StubClient(**kwargs)


# ── isolated loopback receivers: one capture list per destination ────────────


class _Capture:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.lock = threading.Lock()


@contextmanager
def _receiver() -> Iterator[SimpleNamespace]:
    """One local OTLP endpoint with its OWN capture list and its own URL."""
    capture = _Capture()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server naming
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            with capture.lock:
                capture.items.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "ctype": self.headers.get("Content-Type"),
                        "encoding": self.headers.get("Content-Encoding"),
                        "ingestion": self.headers.get("x-langfuse-ingestion-version"),
                        "body": body,
                    }
                )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"partialSuccess":{}}')

        def log_message(self, *args: Any) -> None:  # silence the test log
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_address[1]}", capture=capture)
    finally:
        server.shutdown()
        server.server_close()


def _wait_for_captures(
    capture: _Capture, count: int, timeout: float = 8.0, quiet: float = 0.4
) -> list[dict[str, Any]]:
    """Wait until >= ``count`` POSTs arrived AND the wire went quiet."""
    deadline = time.monotonic() + timeout
    last = -1
    quiet_deadline: float | None = None
    while time.monotonic() < deadline:
        with capture.lock:
            n = len(capture.items)
        if n != last:
            last = n
            quiet_deadline = time.monotonic() + quiet
        if quiet_deadline is not None and time.monotonic() >= quiet_deadline and n >= count:
            break
        time.sleep(0.02)
    with capture.lock:
        return list(capture.items)


def _wire_strings(entries: list[dict[str, Any]]) -> list[str]:
    """Every key and string value in the captured OTLP/JSON bodies."""
    strings: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                strings.append(key)
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            strings.append(node)

    for entry in entries:
        walk(json.loads(entry["body"].decode("utf-8")))
    return strings


# ── shared fixtures/helpers ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _hygiene(monkeypatch: pytest.MonkeyPatch):
    """No ambient Langfuse config; fresh stub ledger; process globals restored.

    ``monkeypatch`` restores every patched module global at teardown —
    including ``langfuse_sdk._client``/``_client_config_key``, so a test can
    never leave a stub pinned where the real SDK backend (or another test
    file) expects it.
    """
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    _constructions.clear()
    monkeypatch.setattr(langfuse_sdk, "_client", None, raising=False)
    monkeypatch.setattr(langfuse_sdk, "_client_config_key", None, raising=False)
    monkeypatch.setattr(langfuse_sdk, "_mismatch_warning_emitted", False, raising=False)
    monkeypatch.setattr(langfuse_sdk, "_Langfuse", _stub_langfuse, raising=False)
    yield


@pytest.fixture(autouse=True)
def _restore_exporter_registry():
    """The direct writer's exporter pool must not leak across tests/files.

    ``tests/test_langfuse.py``'s inert tests assert the registry is empty, so
    any exporter a test here created is removed again, exactly.
    """
    before = dict(langfuse._exporters)
    yield
    with langfuse._exporters_lock:
        langfuse._exporters.clear()
        langfuse._exporters.update(before)


def _config(url: str, pk: str, sk: str, timeout: float = 3.0) -> Any:
    return langfuse.LangfuseConfig(
        host=url, public_key=pk, secret_key=sk, timeout_s=timeout, backend="sdk"
    )


# ── 1. the privacy guarantee: two configs, two destinations ─────────────────


def test_second_run_with_divergent_config_never_reaches_first_destination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Run 1 pins config A; run 2 (config B) must land ONLY at B's endpoint."""
    with _receiver() as first, _receiver() as second:
        # Run 1: the SDK backend pins the process client to config A's
        # destination (the stub records what it was constructed with).
        client_a = langfuse_sdk.get_sdk_client(_config(first.url, _PK_A, _SK_A))
        assert _constructions == [
            {
                "host": first.url,
                "public_key": _PK_A,
                "secret_key": _SK_A,
                "timeout": 3.0,
                "flush_at": 1,
                "flush_interval": 0.2,
                "debug": False,
                "release": client_a.kwargs["release"],
                "additional_headers": {"x-langfuse-ingestion-version": "4"},
                # Strict export filter: None here (extra not installed); the
                # real SDK's is_langfuse_span when it is — the real-SDK suite
                # proves the export-side behavior on the wire.
                "should_export_span": langfuse_sdk._is_langfuse_span,
            }
        ]

        # Run 2: an INDEPENDENT configuration — different host, keys, timeout.
        # ``sdk_available`` is pinned True so the fallback can only be caused
        # by the config-mismatch refusal (never by a missing extra).
        monkeypatch.setattr(langfuse_sdk, "sdk_available", lambda: True, raising=False)
        monkeypatch.setattr(langfuse, "_backend_warning_emitted", False, raising=False)
        env_b = {
            "GITREINS_LANGFUSE": "1",
            "LANGFUSE_PUBLIC_KEY": _PK_B,
            "LANGFUSE_SECRET_KEY": _SK_B,
            "LANGFUSE_HOST": second.url,
            "GITREINS_LANGFUSE_TIMEOUT": "5",
            "GITREINS_LANGFUSE_BACKEND": "sdk",
        }
        with caplog.at_level(logging.WARNING):
            trace = langfuse.judge_trace_start(str(tmp_path), {"id": "T-SECOND"}, "pre-eval", env_b)
        # The SDK path refused → the run still exported, via the direct
        # OTLP writer targeting config B (its own per-config exporter).
        assert isinstance(trace, langfuse.JudgeRunTrace)
        # No second client was ever constructed; the pinned one is untouched.
        assert len(_constructions) == 1
        assert langfuse_sdk._client is client_a

        langfuse.note_usage_row(
            {
                "ts": time.time(),
                "step": "tier2",
                "tokens_in": 7,
                "tokens_out": 3,
                "outcome": "graded",
            }
        )
        langfuse.judge_trace_finish(trace, passed=True)
        assert langfuse.flush(5.0) is True

        # Run 2's data reached the SECOND (requested) destination — the
        # direct writer's own OTLP/JSON POST, config B's auth, pinned
        # ingestion header.
        at_second = _wait_for_captures(second.capture, 1)
        assert at_second, "run 2 never reached its own (correct) destination"
        for entry in at_second:
            assert entry["path"] == "/api/public/otel/v1/traces"
            assert entry["auth"] == _EXPECTED_AUTH_B
            assert entry["ctype"] == "application/json"
            assert entry["ingestion"] == "4"
        strings = _wire_strings(at_second)
        assert "T-SECOND" in strings  # run 2's task id is on B's wire
        assert "gitreins.step.tier2" in strings

        # THE privacy assertion: the FIRST destination captured NOTHING —
        # run 1's stub client exported nothing and run 2 was refused before
        # any span existed, so no second-run data can exist there.
        at_first = _wait_for_captures(first.capture, 0, timeout=0.5)
        assert at_first == [], "second-run data reached the first destination"
        assert all("T-SECOND" not in str(entry) for entry in at_first)

        # The refusal is loud and value-free: the mismatch warning fired, and
        # no warning carries a host, URL, or key material.
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("refused" in m and "divergent" in m for m in warnings)
        for secret in (_PK_A, _SK_A, _PK_B, _SK_B, first.url, second.url):
            for message in warnings:
                assert secret not in message, f"warning disclosed {secret!r}"


# ── 2. same-config reuse preserved ───────────────────────────────────────────


def test_same_config_reuses_pinned_client_and_passes_config_through() -> None:
    cfg = _config("http://127.0.0.1:9", _PK_A, _SK_A, timeout=3.0)
    first = langfuse_sdk.get_sdk_client(cfg)
    second = langfuse_sdk.get_sdk_client(cfg)
    assert first is second  # reuse, not a second client
    assert len(_constructions) == 1  # constructed exactly once


# ── 3. every divergent field is refused ──────────────────────────────────────


@pytest.mark.parametrize(
    ("mutate", "value"),
    [
        ("host", "http://127.0.0.1:2"),
        ("public_key", _PK_B),
        ("secret_key", _SK_B),
        ("timeout_s", 9.0),
    ],
    ids=["host", "public_key", "secret_key", "timeout"],
)
def test_divergent_config_field_is_refused(
    monkeypatch: pytest.MonkeyPatch, mutate: str, value: Any
) -> None:
    base = _config("http://127.0.0.1:9", _PK_A, _SK_A, timeout=3.0)
    pinned = langfuse_sdk.get_sdk_client(base)
    constructions_before = len(_constructions)

    divergent = _config("http://127.0.0.1:9", _PK_A, _SK_A, timeout=3.0)
    setattr(divergent, mutate, value)
    with pytest.raises(langfuse_sdk.SdkConfigMismatchError):
        langfuse_sdk.get_sdk_client(divergent)

    # The refusal changed nothing: same pinned client, no new construction,
    # and the pinned config key still matches the FIRST configuration.
    assert langfuse_sdk._client is pinned
    assert len(_constructions) == constructions_before
    # Same-config reuse survives the refusal.
    assert langfuse_sdk.get_sdk_client(base) is pinned
    # Repeated refusals stay refusals.
    with pytest.raises(langfuse_sdk.SdkConfigMismatchError):
        langfuse_sdk.get_sdk_client(divergent)


# ── 4. the refusal warning: once per process, value-free ────────────────────


def test_refusal_warning_fires_once_and_discloses_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    base = _config("http://127.0.0.1:9", _PK_A, _SK_A)
    langfuse_sdk.get_sdk_client(base)
    divergent = _config("http://127.0.0.1:10", _PK_B, _SK_B)
    with caplog.at_level(logging.WARNING, logger="engine.langfuse_sdk"):
        for _ in range(3):  # repeated mismatches must not spam
            with pytest.raises(langfuse_sdk.SdkConfigMismatchError):
                langfuse_sdk.get_sdk_client(divergent)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1  # one-time notice, not one per refusal
    for secret in (_PK_A, _SK_A, _PK_B, _SK_B, "http://127.0.0.1:9", "http://127.0.0.1:10"):
        assert secret not in warnings[0]


# ── 5. failed-start cleanup: the entered root must not leak ──────────────────


class _RecordingRootCM:
    """Mirror of the SDK's ``start_as_current_observation`` context manager."""

    def __init__(self) -> None:
        self.entered = False
        self.exited: tuple[Any, Any, Any] | None = None

    def __enter__(self) -> SimpleNamespace:
        self.entered = True
        return SimpleNamespace(name="gitreins.judge")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited = (exc_type, exc, tb)


class _RootStubClient:
    """Stub client whose only job is handing out the recording root CM."""

    def __init__(self) -> None:
        self.root_cm = _RecordingRootCM()

    def start_as_current_observation(self, **kwargs: Any) -> _RecordingRootCM:
        return self.root_cm


def test_root_context_exited_when_propagate_enter_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second context enter raising must END the entered root first.

    Regression: an un-exited root stays CURRENT on the calling thread, so
    every later run in the process silently parents to the aborted trace.
    The caller (engine.langfuse) falls back to the direct writer on ANY
    exception here, so the exception must still propagate — but only after
    the cleanup.
    """

    class _BrokenPropagate:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> None:
            raise RuntimeError("propagate unavailable")

        def __exit__(self, *args: Any) -> None:
            return None

    client = _RootStubClient()
    monkeypatch.setattr(langfuse_sdk, "_propagate_attributes", _BrokenPropagate, raising=False)
    with pytest.raises(RuntimeError, match="propagate unavailable"):
        langfuse_sdk.SdkJudgeRunTrace(
            "/tmp/r",
            {"id": "T-LEAK"},
            "pre-eval",
            _config("http://127.0.0.1:9", _PK_A, _SK_A),
            client,
        )
    # The entered root was ended — and CLEANLY: no exception forwarded to
    # __exit__, so the SDK would never record exception text on the aborted
    # observation.
    assert client.root_cm.entered is True
    assert client.root_cm.exited == (None, None, None)
