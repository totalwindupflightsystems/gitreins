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
exit so one-shot CLI judges do not lose their trace — the drain is bounded by
`GITREINS_LANGFUSE_TIMEOUT` (capped at 3 seconds), which is the only exit
latency opting in can add, and the judge run itself never waits on it. A
`kill -9` or crash may drop whatever is still queued.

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
