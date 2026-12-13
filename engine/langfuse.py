"""Opt-in Langfuse trace export for the judge flow (OTLP/HTTP, JSON encoding).

GitReins already records every judge run's token/cost telemetry locally in
``.gitreins/usage.jsonl`` (``engine/usage.py`` — the single accounting path).
This module adds a REMOTE view of the same runs for operators who run a
Langfuse project: one OTLP trace per judge run, exported over HTTP to the
Langfuse OpenTelemetry endpoint. It is deliberately a *viewer*, not a second
accounting path — every exported span is built from the same usage rows the
local ledger already holds, so the two telemetry surfaces can never disagree.

Opt-in by explicit configuration, silent by default:

.. code-block:: bash

    LANGFUSE_PUBLIC_KEY=pk-lf-...          # Langfuse project key pair —
    LANGFUSE_SECRET_KEY=sk-lf-...          # both required to enable
    LANGFUSE_HOST=https://cloud.langfuse.com   # optional; self-host or EU/US region
    GITREINS_LANGFUSE=1                    # required explicit opt-in
    GITREINS_LANGFUSE_TIMEOUT=3            # optional export timeout, seconds

Export requires BOTH project keys AND an explicit ``GITREINS_LANGFUSE`` true
value (``1/true/yes/on``): ambient keys alone — set in the environment for
some other tool — never enable export. Anything else (unset, blank,
``0/false/no/off``, unrecognized) keeps the module inert: no thread, no
queue, no network call, no key material retained.

Two transports implement the same contract (LANGFUSE-SDK-1). The default —
this module's own OTLP/JSON writer — needs nothing beyond ``requests``.
Setting ``GITREINS_LANGFUSE_BACKEND=sdk`` routes the same traces through the
Langfuse Python SDK v4 (optional ``langfuse`` extra, ``langfuse>=4,<5``),
which builds real OpenTelemetry spans (v4 observations-first model: session
id and trace metadata propagate to every child observation). Backend choice
changes the transport only: the opt-in, the HTTPS/loopback transport policy,
the privacy allowlist, and fail-open behavior are shared, and an SDK backend
that cannot start (extra not installed, non-v4 package, any SDK exception)
falls back to the direct writer so an opted-in run still exports. An
unrecognized ``GITREINS_LANGFUSE_BACKEND`` value fails SAFE to the direct
writer with a one-time warning.

Transport is pinned too: ``LANGFUSE_HOST`` must be HTTPS unless it points at
loopback (``localhost``/``127.0.0.1``/``[::1]``), where plain HTTP is allowed
for tests and self-hosted instances; any other non-HTTPS host disables
export. The trace POST never follows redirects (``allow_redirects=False``),
so the Basic-auth credentials can never be forwarded to another origin.

Wire format (Langfuse docs, "OpenTelemetry"): OTLP/HTTP, protobuf *or* JSON,
POSTed to ``<host>/api/public/otel/v1/traces`` with ``Authorization: Basic
base64(public_key:secret_key)``. This module sends JSON
(``application/json``) — the canonical protobuf-JSON field names and value
shapes, so no protobuf compiler and no new dependency (``requests`` is already
a runtime dependency) — and sends the ``x-langfuse-ingestion-version: 4``
header. Trace shape: a root span ``gitreins.judge`` per ``Pipeline.run`` with
the run-level metadata, plus one child span per usage row the run appended
(named ``gitreins.step.<step>``), linked by trace id and parent span id.
Parallel stages append from pool threads: each submitted step runs in its own
``contextvars.copy_context()`` of the run's context (``executor.submit`` does
not propagate contextvars), so its rows still attach to the run's root span.

**Privacy contract (fail-safe by construction):** spans carry ONLY credential-free
metadata — task id, trigger, step name, token counts, outcome, the resolved
model NAME, and the *sources* the base URL / API key were resolved from (the
same fields ``engine.usage`` already stores locally). The module has no code
path that receives prompts, diffs, source contents, config bodies, or key
material: callers pass scalars, attribute strings are clipped to 200 chars,
and nothing is captured from the environment beyond the five variables above
(plus ``GITREINS_LANGFUSE_BACKEND`` — a backend selector, never data). Both
backends enforce the same allowlist; the SDK v4 default span filter is also
left enabled there, so spans created by anything other than the Langfuse SDK
itself are not exported. Judge failures that raise export a constant error
marker, never the exception text.

Fail-open contract: export runs on a daemon worker behind a bounded,
drop-on-full queue. ``append_usage_row`` and ``Pipeline.run`` call into this
module inside their own ``try`` blocks, and every entry point swallows every
exception — an unreachable host, a 5xx, a slow network, or a malformed config
can delay nothing, fail nothing, and change no verdict. The judge's wall
clock is never touched: emits enqueue and return immediately.
"""

from __future__ import annotations

import atexit
import base64
import json
import logging
import os
import queue
import secrets
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import requests

from engine.version import __version__ as _engine_version

if TYPE_CHECKING:  # forward ref only — the SDK extra is optional at runtime
    from engine.langfuse_sdk import SdkJudgeRunTrace

logger = logging.getLogger(__name__)

#: Canonical Langfuse OTLP trace endpoint (Langfuse docs: OTLP over HTTP;
#: protobuf or JSON encoding; gRPC unsupported).
OTEL_TRACES_PATH = "/api/public/otel/v1/traces"

#: Langfuse SDK default host when LANGFUSE_HOST is unset (EU cloud region).
DEFAULT_HOST = "https://cloud.langfuse.com"

DEFAULT_TIMEOUT_S = 3.0
_QUEUE_MAX = 64
_ATTR_STR_MAX = 200
_INGESTION_VERSION_HEADER = ("x-langfuse-ingestion-version", "4")

# STATUS_CODE_OK / STATUS_CODE_ERROR (opentelemetry/proto/trace/v1/trace.proto).
_STATUS_OK = 1
_STATUS_ERROR = 2

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

#: Hosts where plain HTTP (non-HTTPS) LANGFUSE_HOST is accepted — tests and
#: self-hosted instances on the same machine only. Compared against the
#: lowercased URL hostname; near-miss spellings fail closed.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: Export backends (LANGFUSE-SDK-1). The direct OTLP/JSON writer is the
#: default and requires no extra dependency; ``sdk`` routes the SAME traces
#: through the Langfuse Python SDK v4 (optional ``langfuse`` extra). The two
#: backends share one opt-in, one transport policy, one privacy allowlist —
#: only the transport differs.
_BACKEND_OTLP = "otlp"
_BACKEND_SDK = "sdk"
_KNOWN_BACKENDS = frozenset({_BACKEND_OTLP, _BACKEND_SDK})

_backend_warning_lock = threading.Lock()
_backend_warning_emitted = False


def _resolve_backend(env: Mapping[str, str]) -> str:
    """The export backend the environment selects; anything unknown is OTLP.

    Unset/blank keeps the historical behavior byte-for-byte (direct writer).
    A recognized ``sdk`` value selects the Langfuse SDK transport. Anything
    else fails SAFE to the direct writer with a one-time warning that carries
    no URLs and no key material.
    """
    global _backend_warning_emitted
    raw = str(env.get("GITREINS_LANGFUSE_BACKEND", "")).strip().lower()
    if not raw:
        return _BACKEND_OTLP
    if raw in _KNOWN_BACKENDS:
        return raw
    with _backend_warning_lock:
        if not _backend_warning_emitted:
            _backend_warning_emitted = True
            logger.warning(
                "GITREINS_LANGFUSE_BACKEND unrecognized — using direct OTLP export "
                "(valid values: %s)",
                ", ".join(sorted(_KNOWN_BACKENDS)),
            )
    return _BACKEND_OTLP


RUN_SPAN_NAME = "gitreins.judge"


def _env_timeout(env: Mapping[str, str]) -> float:
    """Export timeout in seconds: GITREINS_LANGFUSE_TIMEOUT clamped to [0.1, 30]."""
    raw = str(env.get("GITREINS_LANGFUSE_TIMEOUT", "")).strip()
    try:
        timeout = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        timeout = DEFAULT_TIMEOUT_S
    return min(max(timeout, 0.1), 30.0)


def _transport_is_secure(host: str) -> bool:
    """True when ``host`` may receive the Basic-auth trace POST.

    HTTPS everywhere except loopback: plain ``http://`` is accepted only for
    ``localhost``/``127.0.0.1``/``[::1]`` (tests, self-hosted instances on the
    same machine). Anything without an explicit ``https://`` scheme — a bare
    hostname, ``ftp://``, a protocol-relative URL — is refused, and near-miss
    loopback spellings (``localhost.`` with the FQDN dot, decimal-IP aliases)
    fail closed: the Authorization header never rides an unverifiable
    transport.
    """
    try:
        parts = urlsplit(host)
    except ValueError:
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme == "http":
        hostname = (parts.hostname or "").lower()
        return hostname in _LOOPBACK_HOSTS
    return False


class LangfuseConfig:
    """Resolved Langfuse export configuration, or ``None`` when disabled."""

    __slots__ = ("backend", "host", "public_key", "secret_key", "timeout_s")

    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        timeout_s: float,
        backend: str = _BACKEND_OTLP,
    ) -> None:
        self.backend = backend
        self.host = host
        self.public_key = public_key
        self.secret_key = secret_key
        self.timeout_s = timeout_s

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LangfuseConfig | None":
        """The configuration the environment explicitly opts into, or ``None``.

        Disabled means inert: no thread, no queue, no network, no key material
        retained. Export requires an EXPLICIT ``GITREINS_LANGFUSE`` true value
        (``1/true/yes/on``) AND both Langfuse project keys: ambient keys alone
        — set in the environment for some other tool — never enable export
        (unset, blank, ``0/false/no/off``, or unrecognized all disable).
        ``LANGFUSE_HOST`` must be HTTPS unless it is loopback, where plain
        HTTP is allowed for tests/self-host. The trace POST itself never
        follows redirects, so the Basic credentials cannot be forwarded to
        another origin.
        """
        env = os.environ if env is None else env
        switch = str(env.get("GITREINS_LANGFUSE", "")).strip().lower()
        if switch not in _TRUE_VALUES:
            return None
        public_key = str(env.get("LANGFUSE_PUBLIC_KEY", "")).strip()
        secret_key = str(env.get("LANGFUSE_SECRET_KEY", "")).strip()
        if not public_key or not secret_key:
            return None
        host = str(env.get("LANGFUSE_HOST", "")).strip() or DEFAULT_HOST
        if not _transport_is_secure(host):
            logger.warning(
                "langfuse export disabled: LANGFUSE_HOST %r is not HTTPS; "
                "plain HTTP is only accepted for loopback hosts (%s)",
                host,
                ", ".join(sorted(_LOOPBACK_HOSTS)),
            )
            return None
        return cls(
            host=host,
            public_key=public_key,
            secret_key=secret_key,
            timeout_s=_env_timeout(env),
            backend=_resolve_backend(env),
        )

    @property
    def export_url(self) -> str:
        """POST target: ``<host>/api/public/otel/v1/traces`` (Langfuse docs).

        A host that already names the OTel base (or the full endpoint) is
        honored as given, so a reverse-proxy gateway path survives.
        """
        base = self.host.rstrip("/")
        if "/api/public/otel" in base:
            return base if base.endswith("/v1/traces") else base + "/v1/traces"
        return base + OTEL_TRACES_PATH

    @property
    def auth_header(self) -> str:
        """``Authorization`` value: Basic over ``public_key:secret_key``."""
        raw = f"{self.public_key}:{self.secret_key}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    @property
    def pool_key(self) -> tuple[str, str, float]:
        """Identifies the one exporter per (url, auth, timeout) per process."""
        return (self.export_url, self.auth_header, self.timeout_s)


def is_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when the environment opts into Langfuse export."""
    return LangfuseConfig.from_env(env) is not None


# ── OTLP/JSON encoding (canonical protobuf-JSON shapes) ──────────────────────


def _attr(key: str, value: Any) -> dict[str, Any] | None:
    """One OTLP ``KeyValue`` — typed AnyValue, strings clipped, junk dropped."""
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    if isinstance(value, str):
        clipped = value[:_ATTR_STR_MAX]
        return {"key": key, "value": {"stringValue": clipped}} if clipped else None
    return None


def _attrs(pairs: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    """Attribute list in OTLP shape: ``[{"key", "value"}, ...]`` (a list of
    key/value entries — Langfuse rejects an attributes JSON object)."""
    attrs: list[dict[str, Any]] = []
    for key, value in pairs:
        attr = _attr(key, value)
        if attr is not None:
            attrs.append(attr)
    return attrs


def _span(
    *,
    trace_id: str,
    span_id: str,
    name: str,
    start_ns: int,
    end_ns: int,
    parent_span_id: str | None = None,
    attributes: list[tuple[str, Any]] | None = None,
    status_code: int | None = None,
) -> dict[str, Any]:
    """One OTLP ``Span`` dict. Timestamps are int64 → canonical JSON strings."""
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "startTimeUnixNano": str(max(int(start_ns), 0)),
        "endTimeUnixNano": str(max(int(end_ns), 0)),
    }
    if parent_span_id:
        span["parentSpanId"] = parent_span_id
    attrs = _attrs(attributes or [])
    if attrs:
        span["attributes"] = attrs
    if status_code is not None:
        span["status"] = {"code": int(status_code)}
    return span


def encode_export_payload(
    spans: list[dict[str, Any]],
    resource_attributes: list[tuple[str, Any]] | None = None,
) -> dict[str, Any]:
    """The full ``ExportTraceServiceRequest`` JSON body for one POST."""
    defaults: list[tuple[str, Any]] = [
        ("service.name", "gitreins"),
        ("service.version", _engine_version),
        ("telemetry.sdk.name", "gitreins-langfuse"),
    ]
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attrs(defaults + (resource_attributes or []))},
                "scopeSpans": [
                    {
                        "scope": {"name": "engine.langfuse", "version": _engine_version},
                        "spans": list(spans),
                    }
                ],
            }
        ]
    }


# ── fail-open exporter: bounded queue + daemon worker, drop-on-full ─────────


class _Exporter:
    """One process-wide exporter per (url, auth, timeout); never raises."""

    def __init__(self, config: LangfuseConfig) -> None:
        self._config = config
        self._queue: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=_QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def export(self, payload: dict[str, Any]) -> bool:
        """Enqueue one payload without ever blocking; False when the queue is full."""
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            logger.debug("langfuse export queue full — payload dropped")
            return False
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._worker, daemon=True, name="gitreins-langfuse-export"
                )
                self._thread.start()
        return True

    def _worker(self) -> None:
        config = self._config
        headers = {
            "Content-Type": "application/json",
            "Authorization": config.auth_header,
            _INGESTION_VERSION_HEADER[0]: _INGESTION_VERSION_HEADER[1],
            "User-Agent": f"gitreins/{_engine_version}",
        }
        while True:
            try:
                payload = self._queue.get(timeout=30.0)
            except queue.Empty:
                with self._lock:
                    # Idle for 30s with nothing queued: exit; the next export
                    # call restarts the worker. Kept alive-while-busy otherwise.
                    if self._queue.empty():
                        self._thread = None
                        return
                continue
            try:
                requests.post(
                    config.export_url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers=headers,
                    timeout=config.timeout_s,
                    # OTLP ingestion never redirects; following a 3xx could
                    # forward the Basic credentials to another origin, so
                    # redirects are disabled outright and the response is
                    # dropped.
                    allow_redirects=False,
                )
            except Exception:
                logger.debug("langfuse export failed (non-fatal)", exc_info=True)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float) -> bool:
        """Wait up to ``timeout`` for the queued payloads to be POSTed.

        Polls ``unfinished_tasks`` rather than ``all_tasks_done.wait()`` —
        that condition has no predicate, so a raw wait burns the whole
        timeout on an ALREADY-drained queue. Drained means drained.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        try:
            while self._queue.unfinished_tasks > 0:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
            return True
        except Exception:
            return False


_exporters: dict[tuple[str, str, float], _Exporter] = {}
_exporters_lock = threading.Lock()
_atexit_armed = False


def _get_exporter(config: LangfuseConfig) -> _Exporter:
    """The exporter for this config — created lazily, once per process."""
    _arm_shutdown_flush(config.timeout_s)
    key = config.pool_key
    with _exporters_lock:
        exporter = _exporters.get(key)
        if exporter is None:
            exporter = _exporters[key] = _Exporter(config)
        return exporter


def _arm_shutdown_flush(timeout_s: float) -> None:
    """Arm the one bounded atexit drain per process (either backend)."""
    global _atexit_armed
    with _exporters_lock:
        if not _atexit_armed:
            # A one-shot CLI judge must not lose its trace to process exit:
            # drain briefly on the way out. The judge flow itself never
            # waits on this — only interpreter shutdown does. OUR drain is
            # bounded (see ``flush``): an unreachable host delays exit by at
            # most ~3s here, never indefinitely — but under the SDK backend
            # (GITREINS_LANGFUSE_BACKEND=sdk) the Langfuse SDK registers its
            # OWN atexit shutdown (queue drain + consumer joins through the
            # OTel batch processor's retry policy), which this module cannot
            # bound, so the SDK backend's total exit delay is not guaranteed
            # to stop at 3s on a stalled endpoint.
            atexit.register(flush, min(timeout_s, 3.0))
            _atexit_armed = True


def _start_sdk_backend_trace(
    workdir: str,
    task: Any,
    trigger: str,
    config: LangfuseConfig,
) -> Any | None:
    """Dispatch a run trace through the Langfuse SDK backend, or ``None``.

    ``None`` (→ the caller falls back to the direct OTLP writer, so an
    opted-in run still exports) whenever the SDK extra is not installed, the
    installed package is not a v4 SDK, or anything in the SDK path raises.
    The fallback warning carries no URLs, no exception text, and no key
    material — the same disclosure rule the rejected-export path follows.
    """
    global _backend_warning_emitted
    try:
        # Lazy: importing the SDK costs real time (pydantic, OTel), so a
        # telemetry-disabled gitreins process never pays it.
        from engine import langfuse_sdk

        if not langfuse_sdk.sdk_available():
            raise RuntimeError("langfuse SDK v4 not installed")
        trace = langfuse_sdk.SdkJudgeRunTrace(
            workdir, task, trigger, config, langfuse_sdk.get_sdk_client(config)
        )
    except Exception:
        with _backend_warning_lock:
            warned = _backend_warning_emitted
            _backend_warning_emitted = True
        if not warned:
            logger.warning("langfuse SDK backend unavailable — falling back to direct OTLP export")
        return None
    _arm_shutdown_flush(config.timeout_s)
    return trace


def flush(timeout: float = 5.0) -> bool:
    """Best-effort drain of every exporter's queue; never raises.

    Covers BOTH transports: the direct writers' queues and (lazily, only
    when the SDK backend was actually used) the Langfuse SDK clients. The
    SDK drain is thread-join bounded by ``timeout`` — see
    :func:`engine.langfuse_sdk.flush_clients`.
    """
    with _exporters_lock:
        exporters = list(_exporters.values())
    drained = True
    for exporter in exporters:
        if not exporter.flush(timeout):
            drained = False
    try:
        from engine import langfuse_sdk

        if not langfuse_sdk.flush_clients(timeout):
            drained = False
    except Exception:
        pass
    return drained


# ── judge-run trace: root span per Pipeline.run, child span per usage row ────


class JudgeRunTrace:
    """One judge run's OTLP trace.

    A root span ``gitreins.judge`` carrying run-level metadata, plus one
    child span per usage row the run appended through
    :func:`engine.usage.append_usage_row`. Attributes are ONLY the allowlisted
    scalars this module builds itself.
    """

    def __init__(
        self,
        workdir: str,
        task: Any,
        trigger: str,
        config: LangfuseConfig,
        exporter: _Exporter,
    ) -> None:
        self._config = config
        self._exporter = exporter
        self.task_id = ""
        if isinstance(task, dict):
            task_id = task.get("id")
            if isinstance(task_id, str) and task_id:
                self.task_id = task_id[:_ATTR_STR_MAX]
        self.trigger = str(trigger)[:_ATTR_STR_MAX]
        self.repo = os.path.basename(os.path.abspath(workdir or "."))[:_ATTR_STR_MAX]
        self.trace_id = secrets.token_hex(16)
        self.root_span_id = secrets.token_hex(8)
        self._start_ns = time.time_ns()
        self._finished = False

    def _export(self, spans: list[dict[str, Any]]) -> bool:
        return bool(self._exporter.export(encode_export_payload(spans)))

    def note_usage_row(self, row: dict[str, Any]) -> bool:
        """Export one usage row as a point-in-time child span.

        The row is the ledger's own shape (``engine.usage.append_usage_row``):
        ts, token counters, step name, optional outcome and credential-free
        provenance. Exported as a zero-length span with
        ``langfuse.observation.type=event`` — it records measured counters at
        an instant, not a duration.
        """
        ts = row.get("ts")
        try:
            ts_ns = int(float(ts) * 1_000_000_000)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            ts_ns = time.time_ns()
        step = str(row.get("step") or "step")
        outcome = row.get("outcome")

        def _count(key: str) -> int:
            try:
                return int(row.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        attributes: list[tuple[str, Any]] = [
            ("gitreins.step", step),
            ("langfuse.observation.type", "event"),
            ("gitreins.tokens_in", _count("tokens_in")),
            ("gitreins.tokens_out", _count("tokens_out")),
            ("gitreins.cache_read", _count("cache_read")),
            ("gitreins.cache_write", _count("cache_write")),
        ]
        if outcome:
            attributes.append(("gitreins.outcome", str(outcome)))
        for name in ("model", "base_url_source", "api_key_source"):
            value = row.get(name)
            if isinstance(value, str) and value:
                attributes.append((f"gitreins.{name}", value))
        return self._export(
            [
                _span(
                    trace_id=self.trace_id,
                    span_id=secrets.token_hex(8),
                    parent_span_id=self.root_span_id,
                    name=f"gitreins.step.{step[:_ATTR_STR_MAX]}",
                    start_ns=ts_ns,
                    end_ns=ts_ns,
                    attributes=attributes,
                    status_code=_STATUS_ERROR if outcome == "error" else _STATUS_OK,
                )
            ]
        )

    def finish(
        self,
        *,
        passed: bool | None = None,
        error: str | None = None,
        stages: dict[str, Any] | None = None,
    ) -> None:
        """Export the root span with the run's outcome. Idempotent."""
        if self._finished:
            return
        self._finished = True
        end_ns = time.time_ns()
        attributes: list[tuple[str, Any]] = [
            ("langfuse.trace.name", RUN_SPAN_NAME),
            ("langfuse.release", _engine_version),
            ("gitreins.task_id", self.task_id),
            ("gitreins.trigger", self.trigger),
            ("gitreins.repo", self.repo),
            ("gitreins.duration_ms", round((end_ns - self._start_ns) / 1_000_000, 3)),
        ]
        if self.task_id:
            # Langfuse session id: all traces of one task group as a session.
            attributes.append(("langfuse.session.id", self.task_id))
        if passed is not None:
            attributes.append(("gitreins.passed", bool(passed)))
        if error:
            # A constant marker, never the exception text — the exception body
            # is untrusted content and must not leave the checkout.
            attributes.append(("gitreins.error", error))
        if stages:
            stage_dicts = [s for s in stages.values() if isinstance(s, dict)]
            attributes.append(
                ("gitreins.stages_passed", sum(1 for s in stage_dicts if s.get("passed")))
            )
            attributes.append(
                ("gitreins.stages_failed", sum(1 for s in stage_dicts if not s.get("passed")))
            )
        self._export(
            [
                _span(
                    trace_id=self.trace_id,
                    span_id=self.root_span_id,
                    name=RUN_SPAN_NAME,
                    start_ns=self._start_ns,
                    end_ns=end_ns,
                    attributes=attributes,
                    status_code=_STATUS_ERROR if error else _STATUS_OK,
                )
            ]
        )


_current_run: ContextVar[JudgeRunTrace | None] = ContextVar(
    "gitreins_langfuse_current_run", default=None
)


def judge_trace_start(
    workdir: str,
    task: Any = None,
    trigger: str = "pre-eval",
    env: Mapping[str, str] | None = None,
) -> "JudgeRunTrace | SdkJudgeRunTrace | None":
    """Begin the judge run's trace, or ``None`` when Langfuse is disabled.

    The trace is built by the configured backend: the default direct OTLP
    writer, or the Langfuse SDK v4 when ``GITREINS_LANGFUSE_BACKEND=sdk``
    opts in (falling back to the direct writer whenever the SDK extra is
    missing or the SDK path fails — an opted-in run still exports). Sets the
    module's current-run context so every usage row the run appends (from
    the run's own threads too) becomes a child observation. All exceptions
    are swallowed — telemetry start can never fail a judge run.
    """
    try:
        config = LangfuseConfig.from_env(env)
        if config is None:
            return None
        trace: "JudgeRunTrace | SdkJudgeRunTrace | None" = None
        if config.backend == _BACKEND_SDK:
            trace = _start_sdk_backend_trace(workdir, task, trigger, config)
            if trace is not None:
                _current_run.set(trace)
                return trace
            # SDK backend unavailable: fall through to the direct writer so
            # the opted-in run still exports through the dependency-free path.
        trace = JudgeRunTrace(workdir, task, trigger, config, _get_exporter(config))
    except Exception:
        logger.debug("langfuse trace start failed (non-fatal)", exc_info=True)
        return None
    _current_run.set(trace)
    return trace


def judge_trace_finish(
    trace: "JudgeRunTrace | SdkJudgeRunTrace | None",
    *,
    passed: bool | None = None,
    error: str | None = None,
    stages: dict[str, Any] | None = None,
) -> None:
    """Finish the run's trace (root span). Never raises, never blocks."""
    if trace is None:
        return
    if _current_run.get() is trace:
        _current_run.set(None)
    try:
        trace.finish(passed=passed, error=error, stages=stages)
    except Exception:
        logger.debug("langfuse trace finish failed (non-fatal)", exc_info=True)


def note_usage_row(row: dict[str, Any]) -> None:
    """Forward one usage row to the current judge run's trace, if any.

    Called from ``engine.usage.append_usage_row`` after the row reached the
    ledger. Outside a judge run (no current trace) this is a no-op — usage
    rows written by non-judge callers are never exported. Never raises.
    """
    try:
        trace = _current_run.get()
        if trace is not None:
            trace.note_usage_row(row)
    except Exception:
        pass
