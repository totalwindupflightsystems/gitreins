# Langfuse

Optional, opt-in remote tracing of GitReins judge runs to a
[Langfuse](https://langfuse.com) project, via the Langfuse OpenTelemetry
endpoint (OTLP/HTTP). GitReins already records every judge run's token and
cost telemetry locally in `.gitreins/usage.jsonl`; the Langfuse export is a
viewer over that same accounting path, not a second one. With no Langfuse
keys configured nothing changes: no thread, no queue, no network call.

## Configuration

Environment variables, read when a judge run starts:

| Variable | Default | Meaning |
| --- | --- | --- |
| `LANGFUSE_PUBLIC_KEY` | empty | Langfuse project public key. |
| `LANGFUSE_SECRET_KEY` | empty | Langfuse project secret key. Both keys are required; without either, export stays off. |
| `LANGFUSE_HOST` | `https://cloud.langfuse.com` | Langfuse base URL (EU region shown; use `https://us.cloud.langfuse.com` for US, or your self-hosted URL). Must be HTTPS: plain `http://` is accepted only for loopback hosts (`localhost`, `127.0.0.1`, `[::1]`) so tests and self-hosted instances keep working; any other non-HTTPS host disables export. A URL that already contains `/api/public/otel` is honored as given. |
| `GITREINS_LANGFUSE` | unset | **Required explicit opt-in:** `1`/`true`/`yes`/`on` turns export on (both keys are still required). Unset, blank, `0`/`false`/`no`/`off`, or any unrecognized value keeps it off — ambient `LANGFUSE_*` keys set in the environment for some other tool never enable export on their own. |
| `GITREINS_LANGFUSE_TIMEOUT` | `3` | Per-POST timeout in seconds, clamped to [0.1, 30]. |
| `GITREINS_LANGFUSE_BACKEND` | `otlp` | Which transport exports the traces: `otlp` (default — GitReins' own OTLP/JSON writer, no extra dependency) or `sdk` (the Langfuse Python SDK v4, optional `langfuse` extra — see below). Values are case-insensitive; anything unrecognized fails SAFE back to `otlp` with a one-time warning. This changes the transport only — the opt-in, transport policy, privacy allowlist, and fail-open behavior are identical under both. |

Keys come from your Langfuse project settings (Project Settings → API Keys).
They are sent only as the `Authorization: Basic` header of the trace POST.

## Transport security

The trace POST is refused to any non-HTTPS host except loopback: the
`Authorization: Basic` header carries the project's secret key, so it must
never ride an unencrypted or unverifiable transport. Loopback
(`localhost`/`127.0.0.1`/`[::1]`) may use plain `http://` for tests and
self-hosted instances on the same machine; a near-miss spelling such as
`localhost.example.com` does not count as loopback and is refused. The POST
is also sent with redirects disabled (`allow_redirects=False`): OTLP
ingestion never redirects, and following a 3xx could forward the Basic
credentials to another origin, so a redirect response is simply dropped.

## What a judge run exports

One OTLP trace per `Pipeline.run`, POSTed to
`<host>/api/public/otel/v1/traces` as JSON with
`x-langfuse-ingestion-version: 4`:

- A root span `gitreins.judge` carrying: task id (`gitreins.task_id`, also
  used as the Langfuse session id so one task's runs group together),
  trigger (`pre-commit`/`pre-eval`), repository directory name, duration,
  stage pass/fail counters, `gitreins.passed`, and the engine version as
  `langfuse.release`. The trace name is `gitreins.judge`
  (`langfuse.trace.name`).
- One child span per usage row the RUN appended while its trace was
  current — the judge's own `ai_eval`/`tier2` steps, including the steps a
  parallel stage runs on pool threads (each submitted step runs in its own
  copy of the run's context, so its row still attaches to the root span).
  Rows appended outside a judge run — the Jev resolution gate's
  `resolution` rows and every other non-judge producer — stay in the local
  ledger and are never exported. Each child span carries: step name, token
  counters (`tokens_in`/`tokens_out`/`cache_read`/`cache_write`), outcome
  (`graded`/`error`), the resolved model name, and the credential-free
  provenance sources (`base_url_source`/`api_key_source`). These are
  point-in-time event spans (`langfuse.observation.type=event`); durations
  and costs remain in the local ledger. The token counters ride as plain
  `gitreins.*` span attributes — metadata, not Langfuse usage fields — so
  they do NOT populate Langfuse's native token-usage or cost panels; read
  them off the span attributes in the trace view.

A run that raises still exports its root span, marked ERROR with the constant
string `gitreins.error: "pipeline raised"` — exception text never leaves the
checkout.

## SDK backend (`GITREINS_LANGFUSE_BACKEND=sdk`)

The optional `langfuse` extra routes the SAME traces through the real
[Langfuse Python SDK v4](https://pypi.org/project/langfuse/) instead of the
built-in OTLP/JSON writer:

```bash
pip install "gitreins[langfuse]"   # langfuse>=4,<5 — v4 is deliberate; v5 is a separate major
export GITREINS_LANGFUSE_BACKEND=sdk
```

Everything else is identical — same `GITREINS_LANGFUSE` opt-in, same keys,
same `LANGFUSE_HOST` HTTPS/loopback policy, same privacy allowlist, same
fail-open behavior. What the SDK transport changes:

- **Real OpenTelemetry spans** under the SDK's own tracer, POSTed as
  protobuf to `<host>/api/public/otel/v1/traces` with Basic auth and the
  `x-langfuse-ingestion-version: 4` header re-attached via the client's
  `additional_headers` (the bare SDK does not send it).
- **v4 observations-first model**: the run's task id rides as the Langfuse
  session id (`session.id`) and its metadata as trace-level metadata on the
  root AND every child observation; run identity is mirrored at observation
  level so the payload matches the direct writer one-for-one.
- **Strict Langfuse-SDK span filter**: the client is constructed with
  `should_export_span=langfuse.is_langfuse_span`, so ONLY spans the Langfuse
  SDK itself created are exported. The SDK's default filter is deliberately
  NOT used: it also exports any span carrying `gen_ai.*` attributes and any
  span from a known LLM instrumentation scope (e.g.
  `opentelemetry.instrumentation.openai`) — and those spans embed the
  conversation itself (`gen_ai.prompt`/`gen_ai.completion`), so the default
  would export a host's LLM prompts into the Langfuse project this opt-in
  targets. Every GitReins observation is created by the SDK's own tracer, so
  the strict filter still exports all of them (verified on the wire).
- **Eager export** (`flush_at=1`, `flush_interval=0.2`): spans ship on end,
  like the direct writer, instead of waiting on the SDK's batch schedule a
  one-shot CLI process would exit before.
- **One client per process, first configuration wins**: the SDK pins its
  exporter endpoint process-wide at first construction (a second
  `Langfuse(host=...)` re-exports to the first client's endpoint — verified
  live against 4.18.0), so the backend caches exactly one client and a later
  divergent config reuses it. Within a GitReins process the config is
  constant, so this is unobservable in production.
- **Tokens ride observation metadata, not `usage_details`**: the SDK
  silently drops `usage_details` on span-type observations (verified), and a
  usage row is a point-in-time counter, not an LLM generation — so the
  counters export as `langfuse.observation.metadata.gitreins.tokens_*`,
  exactly mirroring the direct writer's attribute payload. They do NOT
  populate Langfuse's native token-usage/cost panels under either backend.
- **Degradation, not disappearance**: if the extra is not installed, the
  installed package is not a v4 SDK, or the SDK path raises, the run falls
  back to the direct writer (one-time warning, no URLs or key material in
  the log) — an opted-in run still exports.
- **Bounded shutdown drain, with a disclosed SDK caveat**: GitReins' own
  drain is bounded — the SDK's blocking `flush()` runs in a helper thread
  joined against the atexit bound (≤3s, `GITREINS_LANGFUSE_TIMEOUT` capped),
  and an unreachable endpoint cannot hang it. The bound covers GitReins'
  WAIT, not the whole exit path: the Langfuse SDK registers its OWN `atexit`
  shutdown (queue drain plus consumer-thread joins through the OTel batch
  processor's retry policy) that GitReins cannot bound, so under the SDK
  backend a stalled endpoint can delay interpreter exit by MORE than 3s —
  the ≤3s figure is our drain, not an end-to-end guarantee.

**Python support**: the SDK v4 line requires Python ≥ 3.10 and < 4.0 —
exactly this project's floor (`requires-python = ">=3.10"`), so the extra
needs no extra marker. The integration suite runs the real SDK against a
local receiver on both counts (see below).

## Privacy contract

Spans carry only the allowlisted metadata above, built from the same fields
`engine.usage` already stores locally. Prompts, diffs, source contents,
config bodies, verdict text, tool outputs, and API keys are never read by the
exporter — there is no code path that receives them. Attribute strings are
clipped to 200 characters. Failure paths export constants, not exception
messages.

## Fail-open contract

Export runs on a daemon worker thread behind a bounded, drop-on-full queue:
emitting never blocks the judge, and every entry point swallows every
failure. An unreachable host, a 5xx response, or a slow network cannot fail,
delay, or change a verdict; the local `.gitreins/usage.jsonl` ledger write is
unaffected. Export happens asynchronously; a short drain runs at interpreter
exit so one-shot CLI judges do not lose their trace. Under the default direct
writer that drain is bounded by `GITREINS_LANGFUSE_TIMEOUT` (capped at 3
seconds) and is the only exit latency opting in can add. Under the SDK
backend (`GITREINS_LANGFUSE_BACKEND=sdk`) the same bound covers GitReins'
drain, but the Langfuse SDK additionally registers its own atexit shutdown
which GitReins cannot bound — see the SDK backend section above. The judge
run itself never waits on any of this. A `kill -9` or crash may drop
whatever is still queued.

## Backend pinning and misroute refusal

The Langfuse v4 SDK pins its exporter endpoint process-wide at the FIRST
client construction, so `engine.langfuse_sdk` keeps exactly one SDK client
per process. A configuration that arrives with a different host, project
keys, or timeout is refused (`SdkConfigMismatchError`) instead of silently
reusing the pinned client — reuse would export the run's trace to the FIRST
configuration's project, a destination its operator did not configure. The
refusal happens before any span exists, a one-time warning explains it (no
URLs, no key material), and the run still exports through the direct OTLP
writer, which targets the REQUESTED configuration. Identical configurations
keep reusing the pinned client as before.

## Verification

`tests/test_langfuse.py` exercises all four contracts: inert-unless-explicitly-
opted-in (ambient keys alone enable nothing — no threads, no network), transport
and redirect safety (non-HTTPS hosts refused except loopback; a 3xx response is
never followed and the redirect target is never contacted), canonical OTLP/JSON
payloads and live delivery against a local HTTP server (endpoint path, Basic
auth, ingestion header, trace/parent linkage), and noninterference under
exporter failure (connection refused, HTTP 500, gated/hanging POST). A
production-path regression runs a REAL `Pipeline.run` over a parallel stage
of two judge steps twice and proves each run's usage rows attach to that
run's root span by trace id and parent span id — pre-fix, rows appended on
a parallel stage's pool threads exported with no parent — with no
cross-run trace mixing.

`tests/test_langfuse_sdk.py` does the same for the SDK backend with the REAL
installed SDK v4 (it skips cleanly when the `langfuse` extra is absent):
backend selection and safe fallbacks, opt-in unchanged, live protobuf export
decoded with `opentelemetry-proto` against a local OTLP receiver (endpoint,
auth, ingestion header, root/child linkage, session id), parent-child
parallel context across `copy_context()` workers plus concurrent and
successive runs, the privacy allowlist (planted prompt/source/secret fields
never reach the wire; values clipped to 200 chars; a REAL third-party OTel
span carrying `gen_ai.prompt`/`gen_ai.completion` — the
`opentelemetry.instrumentation.openai` shape — never exports while GitReins
spans still do, the strict `is_langfuse_span` filter), fail-open under a 500
and a stalling endpoint, the missing-SDK fallback to the direct writer, the
failed-start cleanup (a propagate enter that raises ends the entered root
cleanly, so a later run starts a fresh root with no parent), and the
config-mismatch refusal (two independent configurations: the second run
lands only at its own destination, never at the first's).
`tests/test_langfuse_sdk_config_mismatch.py` proves that refusal contract in
environments WITHOUT the extra installed: the client constructor is the only
stub, and two real loopback receivers show a divergent second configuration
falling back to the direct writer with its own auth — the first destination
captures nothing — plus same-config reuse, per-field refusal (host, public
key, secret key, timeout), and the same failed-start root cleanup at unit
level.
