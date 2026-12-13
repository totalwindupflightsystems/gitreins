"""Langfuse Python SDK v4 backend for judge-run trace export (additive, opt-in).

Companion transport to the direct OTLP/JSON writer in :mod:`engine.langfuse`:
when the environment opts in with ``GITREINS_LANGFUSE_BACKEND=sdk`` (on top of
the SAME explicit opt-in that path already requires — ``GITREINS_LANGFUSE``
true value plus both Langfuse project keys, HTTPS-or-loopback transport),
judge runs export through the real Langfuse Python SDK (``langfuse>=4,<5``,
the v4 OpenTelemetry rewrite) instead of the hand-built OTLP POSTs. The direct
writer remains the default backend and keeps working unchanged for operators
who do not want the SDK dependency; installing the ``langfuse`` extra is
purely optional.

Backend selection lives in :mod:`engine.langfuse` (:func:`engine.langfuse._resolve_backend`):
an empty/unset ``GITREINS_LANGFUSE_BACKEND`` means the direct OTLP writer, a
recognized ``sdk`` value dispatches here, and ANY unrecognized value falls
back to the direct writer with a one-time warning. When the SDK package is
not installed or its import/init fails, an opted-in run STILL exports —
through the direct writer — so telemetry degrades, never disappears.

Everything this module guarantees, the direct writer already promised; this
backend keeps every clause:

**Opt-in** — no client is constructed and nothing is imported at module load
unless the caller asked for this backend with the full opt-in satisfied.

**Privacy** — spans carry ONLY credential-free metadata: task id, trigger,
step name, token counters, outcome, the resolved model NAME, and the *sources*
the base URL / API key were resolved from. Callers pass scalars; every
metadata key and value is clipped to 200 chars (SDK v4 validates metadata as
``dict[str, str]`` with values ≤ 200 chars — non-conforming values are dropped
upstream, so the clip happens here where it is visible). There is no code
path that receives prompts, diffs, source contents, config bodies, or key
material. Judge failures export a constant error marker, never the exception
text. The client is constructed with ``should_export_span=is_langfuse_span``
so ONLY spans the Langfuse SDK itself created can ever export: v4's DEFAULT
filter would additionally export any span carrying ``gen_ai.*`` attributes
and any span from a known LLM instrumentation scope — spans that embed the
conversation itself (``gen_ai.prompt``/``gen_ai.completion``) — so the strict
filter is deliberate, not a default.

**Parent-child parallel context** — the run opens a root observation
``gitreins.judge`` as the CURRENT OTel span on the calling thread and holds it
for the run's lifetime. ``Pipeline.run`` already hands each parallel stage
step its own ``contextvars.copy_context()`` (LANGFUSE-002), and OTel context
rides contextvars, so usage rows appended on worker threads still attach to
the run's root — verified against the installed SDK. Concurrent and successive
runs each get their own trace id and their own context; nothing bleeds.

**No cross-destination rerouting** — the SDK pins its exporter endpoint
process-wide at FIRST client construction. A later configuration with a
different host, keys, or timeout is REFUSED (:class:`SdkConfigMismatchError`):
the client is never silently reused, because reuse would export the run's
trace to the FIRST configuration's project — data leaving for a destination
its operator did not configure. The caller treats the refusal like any SDK
failure and falls back to the direct OTLP writer, which targets the
REQUESTED configuration (and the warning that explains the refusal carries
no URLs and no key material).

**Fail-open** — every entry point swallows every exception. An unreachable
host, a rejected export, an SDK bug: none of it can raise out of this module,
block the judge, or touch a verdict. The judge's wall clock is never touched:
span end enqueue is in-memory; network export happens on the SDK's background
exporter thread.

**Bounded flush** — :func:`flush_clients` joins each client's blocking
``flush()`` in a helper thread bounded by the caller's timeout, so an
unreachable endpoint cannot hang OUR drain, and the atexit drain armed by
:mod:`engine.langfuse` is bounded the same way (the caller's timeout, capped
at 3s where the direct writer arms it). That bound covers GitReins' own wait,
NOT the whole exit path: the Langfuse SDK registers its OWN ``atexit``
shutdown (queue drain plus consumer-thread joins, wired through the OTel
batch processor's retry policy), which this module cannot bound — so on a
stalled endpoint the interpreter's exit can exceed the configured timeout by
however long the SDK's internal shutdown takes. Opting in discloses this:
exit delay is bounded by our drain, but not GUARANTEED ≤ 3s end-to-end under
the SDK backend.

Wire contract (verified live against langfuse 4.18.0 and a local OTLP
receiver): POST ``<host>/api/public/otel/v1/traces``, protobuf body, Basic
auth over the project keys, plus the ``x-langfuse-ingestion-version: 4``
header re-attached via the client's ``additional_headers`` so self-hosted v4
servers see the same ingestion pin the direct writer sends. Tokens ride
observation metadata (``langfuse.observation.metadata.gitreins.tokens_*``) —
NOT the native generation ``usage_details`` field, because a usage row is a
point-in-time counter and the SDK silently drops ``usage_details`` on
span-type observations; the direct writer's attribute payload is mirrored
one-for-one instead.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Mapping

from engine.version import __version__ as _engine_version

try:  # optional extra — absent means the direct OTLP writer handles everything
    import langfuse as _langfuse_module

    from langfuse import Langfuse as _Langfuse

    # Strict export filter (verified against the installed SDK's public API):
    # ``langfuse.is_langfuse_span`` accepts only spans created by the SDK's
    # own tracer. Imported HERE, beside the SDK itself, so the client can
    # never be constructed without it.
    from langfuse import is_langfuse_span as _is_langfuse_span
    from langfuse import propagate_attributes as _propagate_attributes
except Exception:  # pragma: no cover - import guard, not a behavior branch
    _langfuse_module = None
    _Langfuse = None
    _is_langfuse_span = None
    _propagate_attributes = None

logger = logging.getLogger(__name__)

#: Root observation name — mirrors ``engine.langfuse.RUN_SPAN_NAME``. Kept as
#: a separate literal because importing engine.langfuse here would make the
#: dependency circular (that module lazily imports this one).
RUN_SPAN_NAME = "gitreins.judge"

#: SDK v4 validates metadata values as strings ≤ 200 chars and drops longer
#: ones (with a warning); clip HERE so the allowlist contract is enforced in
#: this module, where every exported value originates.
_META_MAX = 200

#: Re-attached on every export so self-hosted v4 servers pin ingestion the
#: same way the direct OTLP writer does (the bare SDK does not send it —
#: verified on the wire against 4.18.0).
_INGESTION_HEADERS = {"x-langfuse-ingestion-version": "4"}


def sdk_available() -> bool:
    """True when the installed langfuse package is the v4 SDK.

    v5 is a separate major with its own API surface (this module targets the
    v4 OpenTelemetry rewrite deliberately), so anything else means "SDK
    backend unavailable" → direct OTLP fallback.
    """
    if _Langfuse is None:
        return False
    try:
        major = int(str(_langfuse_module.__version__).split(".")[0])
    except (AttributeError, ValueError):
        return False
    return major == 4


def _meta(pairs: Mapping[str, Any]) -> dict[str, str]:
    """The privacy allowlist → ``dict[str, str]`` metadata for SDK v4.

    Non-string scalars stringify, everything clips to 200 chars, empty values
    drop. This is the ONLY place run/step data becomes wire data in this
    module — callers pass scalars, nothing else is read.
    """
    out: dict[str, str] = {}
    for key, value in pairs.items():
        if value is None:
            continue
        name = str(key)[:_META_MAX]
        text = str(value)[:_META_MAX]
        if name and text:
            out[name] = text
    return out


# ── one client per process (SDK v4 pins the exporter process-wide) ───────────


_client: Any | None = None
_client_config_key: tuple[str, str, str, float] | None = None
_clients_lock = threading.Lock()
#: One-time refusal notice per process — a divergent config must be loud, but
#: an embedding that calls with mismatched configs in a loop must not spam.
_mismatch_warning_emitted = False


class SdkConfigMismatchError(RuntimeError):
    """A divergent Langfuse configuration arrived after the client was pinned.

    Raised instead of silently reusing the pinned client: the SDK exports to
    the FIRST construction's endpoint regardless of what a later client
    object claims, so reuse would send this run's trace to the FIRST
    configuration's project — a destination its operator did not configure.
    The caller (:mod:`engine.langfuse`) treats this like any SDK-path
    failure and falls back to the direct OTLP writer, which targets the
    REQUESTED configuration. Carries no host, URL, or key material.
    """


def get_sdk_client(config: Any) -> Any:
    """THE process-wide Langfuse SDK client — first configuration wins.

    SDK v4 reality (verified live against 4.18.0): the OpenTelemetry exporter
    endpoint is pinned process-wide at FIRST client construction. A second
    ``Langfuse(host=...)`` returns a distinct Python object whose spans still
    export to the FIRST client's endpoint — so a per-config client cache
    would silently misroute every run after a config change, exporting one
    project's telemetry into another project. The cache therefore keeps
    exactly one client: the SAME configuration reuses it; a DIVERGENT one
    (different host, keys, or timeout) is refused with
    :class:`SdkConfigMismatchError` after a one-time WARNING — no URLs, no
    key material, no destination values in the message. The refusal happens
    BEFORE any span exists, so nothing is enqueued for the earlier
    destination; the caller falls back to the direct OTLP writer keyed by
    the requested configuration, which is a different transport with its own
    per-config exporter — the correct destination, not a reroute.

    May raise (the refusal above, and SDK init is not guaranteed to succeed
    in every environment); the caller in :mod:`engine.langfuse` treats any
    exception as "SDK backend unavailable" and falls back to the direct
    writer. Key material is held in memory only — the same way the direct
    exporter holds its Basic header — and is never logged.
    """
    global _client, _client_config_key, _mismatch_warning_emitted
    key = (config.host, config.public_key, config.secret_key, config.timeout_s)
    with _clients_lock:
        if _client is None:
            _client = _Langfuse(
                host=config.host,
                public_key=config.public_key,
                secret_key=config.secret_key,
                timeout=config.timeout_s,
                # Export eagerly: a one-shot CLI judge run must ship its trace
                # like the direct writer does — on span end, not on the SDK's
                # default batch schedule (which a short-lived process exits
                # before). Verified against 4.18.0: without this, spans wait
                # for the default flush interval and die with the process.
                flush_at=1,
                flush_interval=0.2,
                # Ambient LANGFUSE_DEBUG must not flip an opted-in-but-quiet
                # deployment into verbose logging; pin the quiet default.
                debug=False,
                release=f"gitreins/{_engine_version}",
                additional_headers=dict(_INGESTION_HEADERS),
                # STRICT export filter: only spans the Langfuse SDK itself
                # created ever leave the process. v4's DEFAULT filter is not
                # this — it also exports any span carrying ``gen_ai.*``
                # attributes and any span from a known LLM instrumentation
                # scope (``is_default_export_span`` = is_langfuse_span or
                # is_genai_span or is_known_llm_instrumentor), and the
                # known-instrumentor spans (e.g.
                # ``opentelemetry.instrumentation.openai``) embed the
                # conversation itself in ``gen_ai.prompt``/``gen_ai.completion``.
                # A host with such instrumentation installed would otherwise
                # have its prompts exported INTO the Langfuse project this
                # opt-in targets. Every GitReins observation is created by the
                # SDK's own tracer, so the strict filter exports all of them
                # (verified on the wire by the integration suite).
                should_export_span=_is_langfuse_span,
            )
            _client_config_key = key
        elif key != _client_config_key:
            # Never route a run through a client pinned to another
            # destination: reuse would export it to the FIRST config's
            # host/project. Refuse before any span is created.
            if not _mismatch_warning_emitted:
                _mismatch_warning_emitted = True
                logger.warning(
                    "langfuse SDK client is pinned to its first configuration; "
                    "a divergent one (different host, keys, or timeout) was "
                    "requested and is refused rather than rerouted — no data "
                    "was sent to the earlier destination"
                )
            raise SdkConfigMismatchError(
                "langfuse sdk client pinned to a divergent configuration; refusing to reuse it"
            )
        return _client


def flush_clients(timeout: float = 5.0) -> bool:
    """Bounded best-effort drain of the process's SDK client; never raises.

    Each client's blocking ``flush()`` runs in a helper thread joined with a
    hard ``timeout`` bound, so an unreachable endpoint delays shutdown by at
    most ``timeout`` — never indefinitely. False means the client did not
    drain in time (or raised).
    """
    with _clients_lock:
        clients = [_client] if _client is not None else []
    drained = True
    for client in clients:
        try:
            helper = threading.Thread(
                target=client.flush, daemon=True, name="gitreins-langfuse-sdk-flush"
            )
            helper.start()
            helper.join(max(timeout, 0.0))
            if helper.is_alive():
                drained = False
                logger.debug("langfuse sdk flush exceeded %ss bound (non-fatal)", timeout)
        except Exception:
            logger.debug("langfuse sdk flush failed (non-fatal)", exc_info=True)
            drained = False
    return drained


# ── judge-run trace: same surface as the direct writer's JudgeRunTrace ───────


class SdkJudgeRunTrace:
    """One judge run's trace via the Langfuse SDK.

    Duck-type twin of :class:`engine.langfuse.JudgeRunTrace` — the pipeline
    calls the same ``note_usage_row`` / ``finish`` methods without knowing
    which transport is underneath. The root observation is the CURRENT span
    on the calling thread for the run's lifetime, so usage rows recorded by
    parallel stage steps (their own ``contextvars.copy_context()``) attach as
    its children.
    """

    def __init__(
        self,
        workdir: str,
        task: Any,
        trigger: str,
        config: Any,
        client: Any,
    ) -> None:
        self._client = client
        self.task_id = ""
        if isinstance(task, dict):
            task_id = task.get("id")
            if isinstance(task_id, str) and task_id:
                self.task_id = task_id[:_META_MAX]
        self.trigger = str(trigger)[:_META_MAX]
        self.repo = os.path.basename(os.path.abspath(workdir or "."))[:_META_MAX]
        self._started_ns = time.time_ns()
        self._finished = False

        self._root_cm = client.start_as_current_observation(name=RUN_SPAN_NAME)
        self._root = self._root_cm.__enter__()
        # Trace-level attributes (v4 observations-first model): trace name,
        # session grouping (one session per task id) and run metadata ride
        # OTel context and land on this root AND every child — including the
        # children created inside parallel stage worker threads, because the
        # pipeline hands each of those a copy of this context.
        try:
            self._propagate_cm = _propagate_attributes(
                trace_name=RUN_SPAN_NAME,
                session_id=self.task_id or None,
                metadata=_meta(
                    {
                        "gitreins.task_id": self.task_id,
                        "gitreins.trigger": self.trigger,
                        "gitreins.repo": self.repo,
                    }
                ),
            )
            self._propagate_cm.__enter__()
        except BaseException:
            # The root observation is already ENTERED and CURRENT on this
            # thread. If the propagate context cannot be established, the
            # caller (engine.langfuse) treats the whole start as failed and
            # falls back to the direct writer — but the entered root would
            # stay current forever, silently parenting every later run in
            # this process to an aborted trace. End it before re-raising.
            # Exit CLEAN — handing the exception to __exit__ would make the
            # SDK record its text on the observation, and exception text
            # never leaves the checkout (the direct writer exports the run).
            try:
                self._root_cm.__exit__(None, None, None)
            except Exception:
                logger.debug("langfuse sdk root context cleanup failed (non-fatal)", exc_info=True)
            raise

    def note_usage_row(self, row: dict[str, Any]) -> bool:
        """Export one usage row as a point-in-time child observation.

        Same allowlist and same zero-length semantics as the direct writer's
        span: measured counters at an instant, never a duration. Tokens ride
        observation metadata (the SDK drops ``usage_details`` on span-type
        observations — verified), the model name and provenance *sources*
        ride with them, and an error outcome sets level ERROR with the
        outcome string only. Never raises.
        """
        try:
            step = str(row.get("step") or "step")[:_META_MAX]
            outcome = row.get("outcome")

            def _count(key: str) -> int:
                try:
                    return int(row.get(key) or 0)
                except (TypeError, ValueError):
                    return 0

            metadata: dict[str, str] = _meta(
                {
                    "gitreins.step": step,
                    "gitreins.tokens_in": _count("tokens_in"),
                    "gitreins.tokens_out": _count("tokens_out"),
                    "gitreins.cache_read": _count("cache_read"),
                    "gitreins.cache_write": _count("cache_write"),
                    "gitreins.outcome": outcome,
                    "gitreins.model": row.get("model"),
                    "gitreins.base_url_source": row.get("base_url_source"),
                    "gitreins.api_key_source": row.get("api_key_source"),
                }
            )
            observation = self._client.start_observation(
                name=f"gitreins.step.{step}",
                as_type="span",
            )
            try:
                observation.update(
                    metadata=metadata,
                    level="ERROR" if outcome == "error" else None,
                )
            except Exception:
                logger.debug("langfuse sdk row update failed (non-fatal)", exc_info=True)
            observation.end()
            return True
        except Exception:
            logger.debug("langfuse sdk usage-row export failed (non-fatal)", exc_info=True)
            return False

    def finish(
        self,
        *,
        passed: bool | None = None,
        error: str | None = None,
        stages: dict[str, Any] | None = None,
    ) -> None:
        """Close the root observation with the run's outcome. Idempotent.

        ``error`` is the pipeline's CONSTANT marker string, never exception
        text. No flush here — export happens on the SDK's background thread
        and the judge's wall clock is never touched (bounded drains happen at
        atexit / explicit :func:`engine.langfuse.flush`).
        """
        if self._finished:
            return
        self._finished = True
        try:
            stage_dicts = [s for s in (stages or {}).values() if isinstance(s, dict)]
            self._root.update(
                metadata=_meta(
                    {
                        # Run identity is mirrored at observation level too —
                        # the same fields the direct writer puts on the root
                        # span's attributes (propagate_attributes already put
                        # the trace-level copies on every child).
                        "gitreins.task_id": self.task_id,
                        "gitreins.trigger": self.trigger,
                        "gitreins.repo": self.repo,
                        "gitreins.duration_ms": round(
                            (time.time_ns() - self._started_ns) / 1_000_000, 3
                        ),
                        "gitreins.passed": None if passed is None else bool(passed),
                        # Constant marker only; exception bodies are untrusted
                        # content and must not leave the checkout.
                        "gitreins.error": error,
                        "gitreins.stages_passed": sum(1 for s in stage_dicts if s.get("passed")),
                        "gitreins.stages_failed": sum(
                            1 for s in stage_dicts if not s.get("passed")
                        ),
                    }
                ),
                level="ERROR" if error else None,
            )
        except Exception:
            logger.debug("langfuse sdk root update failed (non-fatal)", exc_info=True)
        finally:
            for cm in (self._propagate_cm, self._root_cm):
                try:
                    cm.__exit__(None, None, None)
                except Exception:
                    logger.debug("langfuse sdk context exit failed (non-fatal)", exc_info=True)
