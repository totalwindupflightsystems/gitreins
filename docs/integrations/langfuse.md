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
| `LANGFUSE_HOST` | `https://cloud.langfuse.com` | Langfuse base URL (EU region shown; use `https://us.cloud.langfuse.com` for US, or your self-hosted URL). A URL that already contains `/api/public/otel` is honored as given. |
| `GITREINS_LANGFUSE` | unset | Optional switch: `0`/`false`/`no`/`off` (or any unrecognized value) disables export even with keys present. `1`/`true`/`yes`/`on` still requires both keys — it cannot enable export alone. |
| `GITREINS_LANGFUSE_TIMEOUT` | `3` | Per-POST timeout in seconds, clamped to [0.1, 30]. |

Keys come from your Langfuse project settings (Project Settings → API Keys).
They are sent only as the `Authorization: Basic` header of the trace POST.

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
- One child span per usage row the run appended through
  `engine.usage.append_usage_row` (the tier-2 judge step, the resolution
  gate, and any other producer): step name, token counters
  (`tokens_in`/`tokens_out`/`cache_read`/`cache_write`), outcome
  (`graded`/`error`), the resolved model name, and the credential-free
  provenance sources (`base_url_source`/`api_key_source`). These are
  point-in-time event spans (`langfuse.observation.type=event`); durations
  and costs remain in the local ledger.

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
exit so one-shot CLI judges do not lose their trace, but a `kill -9` or crash
may drop whatever is still queued.

## Verification

`tests/test_langfuse.py` exercises all three contracts: inert-when-disabled
(no threads, no network), canonical OTLP/JSON payloads and live delivery
against a local HTTP server (endpoint path, Basic auth, ingestion header,
trace/parent linkage), and noninterference under exporter failure
(connection refused, HTTP 500, gated/hanging POST).
