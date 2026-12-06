# GitReins MCP API Reference

The GitReins MCP server (`gitreins mcp-server`, source `gitreins_mcp/server.py`) exposes a
**15-tool** surface over JSON-RPC 2.0 on stdio. This reference documents every tool with its
input schema, return shapes, the async judge-job lifecycle, and the error taxonomy.

For the full wire-protocol specification (transport framing, lifecycle, security model) see
[`specs/02-MCP-Protocol.md`](../specs/02-MCP-Protocol.md).

## Transport

- **Protocol:** JSON-RPC 2.0, line-delimited JSON over stdin/stdout (`Content-Type`-free,
  one response per line). Multi-line JSON requests are buffered with a brace-count parser.
- **Handshake:** `initialize` → `notifications/initialized` → `tools/list` → `tools/call`.
- **Keepalive:** `ping` is answered on every advertised revision — a request with an `id`
  gets `{"jsonrpc": "2.0", "id": <same id>, "result": {}}`, the base protocol's empty-result
  liveness check.
- **Protocol version (negotiated):** `initialize` answers with the client's requested
  revision when this server implements it, and otherwise with the newest revision it
  does implement — `2025-11-25` — plus one explanatory line on stderr (stdout stays
  protocol-pure). The supported set, newest first, is `2025-11-25`, `2025-06-18`,
  `2025-03-26`, `2024-11-05`: all four share the session handshake and the tools-only
  capability surface this server offers (`initialize` result carries
  `capabilities: {"tools": {}}`), while the additions each revision brought are
  optional for a tools-only server. The current spec revision, **`2026-07-28`, is
  deliberately not advertised**: it removed the `initialize` handshake, made MCP
  stateless, moved the version into each request's `_meta`, and made `server/discover`
  mandatory. A `2026-07-28` client probes with `server/discover` (answered `-32601`
  here, as any unknown method is) and should then fall back to `initialize` with a
  revision from the list above. Invalid or absent `protocolVersion` values never fail
  the handshake — they get the newest implemented revision and a stderr note naming
  what was requested.
- **Notifications are never answered:** a JSON-RPC message without an `id` gets no
  response, including revision-specific notifications this server does not implement
  (`notifications/cancelled`, `notifications/progress`,
  `notifications/roots/list_changed`). An unknown *method* with an `id` is still a
  `-32601` error.
- **Server info:** `{"name": "gitreins", "version": "<installed version>"}` — the
  `initialize` result reports the **installed release** (`engine.version`, the same
  source `gitreins --version` reads), so a client can trust `serverInfo.version` when
  reasoning about the tool surface. It is not a frozen constant; on a source checkout
  with no installed metadata it falls back to the version declared in `pyproject.toml`.
- **Startup acknowledgement (stderr):** the server writes exactly one line when it
  starts and one when it stops, to **stderr** — stdout stays protocol-pure, because an
  unsolicited line there would corrupt the JSON-RPC stream. The protocol it names is
  the newest revision it implements, not the one a given client negotiated. Shown
  indented (raw output, not an invocation):

      gitreins MCP server <version> — stdio, protocol 2025-11-25 (negotiated per client request), 15 tools, workdir=/path/to/repo
      gitreins MCP server <version> — stdin closed (EOF), exiting 0

  `<version>` is the installed release, so a client log is self-identifying without
  the doc pinning a number that goes stale. A client that sends a request and reads
  nothing back can tell "still starting" from "died before reading stdin" by reading
  its server log. Ask the version without opening the transport with
  `python -m gitreins_mcp.server --version`.
- **Capability discovery:** `tools/list` returns the 15 schemas below. Tool names use
  dotted notation (`task.create`, `guard.run`, `judge.evaluate`).

## Invocation

Two entry points serve the same server:

```bash
gitreins mcp-server           # from a repo checkout — no flags, workdir = the CLI's workdir
python -m gitreins_mcp.server [--workdir PATH]
```

The module form is what an MCP client's config usually names (it needs no
`gitreins` on `PATH`):

| Invocation | Workdir used |
|------------|--------------|
| `python -m gitreins_mcp.server` | the current directory |
| `python -m gitreins_mcp.server --workdir /path/to/repo` | `/path/to/repo` |
| `python -m gitreins_mcp.server -w /path/to/repo` | `/path/to/repo` (`-w=PATH` / `--workdir=PATH` also work) |
| `python -m gitreins_mcp.server /path/to/repo` | `/path/to/repo` — **positional form, kept for backward compatibility** |
| `python -m gitreins_mcp.server stdio` | the current directory (the legacy `stdio` transport token means "no override") |

The workdir is echoed back in the startup line on stderr
(`… workdir=/path/to/repo`), so a client log proves which repo a server is
serving before any tool call.

**Unknown options fail closed, never silently.** An unrecognised flag, a
`--workdir` with no value, or a second positional argument writes a usage line
to **stderr** (stdout stays protocol-pure) and exits **1** — the process never
reaches the transport, so a client's first request gets a dead pipe rather than
a server bound to the wrong repo:

```
$ python -m gitreins_mcp.server --bogus
error: unknown option --bogus — usage: python -m gitreins_mcp.server [--workdir PATH]
$ echo $?
1
```

A second positional path is refused for the same reason (`error: unexpected
argument '/var' — usage: …`): silently ignoring it would serve one repo while
the command line named another. `--` ends option parsing, for a workdir whose
name begins with `-` (`python -m gitreins_mcp.server -- --weird-dir`).

`--version` (`-V`) prints the installed release to stdout and exits 0 without
opening the transport; `--help` (`-h`) prints the usage line and exits 0.

## Client Quick Start (raw JSON-RPC, no MCP SDK)

The transport is plain line-delimited JSON, so any shell or script can drive it. Three
requests in sequence, one process, with the server's stderr kept visible:

```bash
$ cd /path/to/repo
$ { echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"demo","version":"1.0"}}}';
    echo '{"jsonrpc":"2.0","method":"notifications/initialized"}';
    echo '{"jsonrpc":"2.0","id":2,"method":"tools/list"}';
    echo '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"task.list","arguments":{"status":"pending"}}}';
  } | python -m gitreins_mcp.server
```

A minimal client in Python (same three calls, plus the -32601 check):

```python
import json, subprocess

proc = subprocess.Popen(
    ["python", "-m", "gitreins_mcp.server"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)

def call(method, **params):
    req = {"jsonrpc": "2.0", "id": next(counter), "method": method}
    if params:
        req["params"] = params
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())   # one response per line

counter = iter(range(1, 100))
call("initialize", protocolVersion="2025-11-25", capabilities={})
call("notifications/initialized")
print(call("tools/list")["result"]["tools"][0]["name"])
print(call("tools/call", name="task.list", arguments={})["result"]["content"][0]["text"])

proc.stdin.close()          # EOF → the server logs its exit line and exits 0
print(proc.stderr.read())   # startup + exit acknowledgement lines
```

Notes that save a debugging session:

- **One response per line, in order.** Do not read more than one line per request.
- **`notifications/*` never answers.** `notifications/initialized` returns no response
  (`None` internally), so a client that waits for it hangs.
- **Unknown method or tool → `-32601`**, as a JSON-RPC error object (not a tool result);
  see the error taxonomy below.
- **stdout is protocol-only.** Logs, warnings and the startup acknowledgement go to
  stderr; a client that merges the two streams will try to parse prose as JSON.
- **Read `result.protocolVersion` from `initialize`, don't assume it.** A request this
  server does not implement (for example `2026-07-28`) is answered with `2025-11-25`
  and the mismatch is logged on stderr, so a client that hardcodes a revision it asked
  for will disagree with the wire. Send `notifications/initialized` only after reading
  the answer, and treat a notification as fire-and-forget: nothing comes back, by
  design.

## Tool Catalog

### The `workdir` contract (every tool that takes one)

Eleven tools accept an optional `workdir`: `repo.init`, `task.create`, `task.start`,
`task.complete`, `task.list`, `task.get`, `task.delete`, `commit`, `guard.run`,
`judge.evaluate` and `quality.status`. Omitted, it defaults to the MCP server's own
workdir — the `workdir=<path>` in its startup line on stderr.

The path must exist and be a directory. Anything else is refused **before any other logic
runs**: the task store is never read, nothing is written, no guard or evaluation runs.

```json
{"error": "workdir '/tmp/gitreins-typo' does not exist", "workdir": "/tmp/gitreins-typo"}
```

A path that exists but is not a directory says so instead
(`"workdir '<path>' is not a directory"`), and a non-string argument is refused as
`"workdir must be a string, got int"`. The message names the RESOLVED absolute path, so a
relative argument is reported where it actually pointed.

**Why it fails loud (DF-GITREINS-POC-93).** The task store used to be resolved by simply
reading `<workdir>/.gitreins/tasks.yaml`, and a missing file reads as an EMPTY store. So a
typo'd path answered `task.list` with `{"tasks": []}` — indistinguishable from a repo with
no tasks — `task.get` replied `Task not found`, and `task.create`/`task.start` **created**
`<workdir>/.gitreins/tasks.yaml` under the typo: a phantom store whose tasks the caller can
never find again. A typo must never read as an empty repo, and must never write.

### 1. `configure` — hot-reload LLM config at runtime

Sets environment variables and recreates the LLM client + Judge so all subsequent tool
calls use the new config. No config file editing or server restart needed.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `env` | object | no | Dict of env vars to set, e.g. `{"DEEPSEEK_API_KEY": "sk-..."}` (pushed into `os.environ`) |
| `model` | string | no | Override default model (sets `GITREINS_LLM_MODEL`) |
| `base_url` | string | no | Override API base URL (sets `GITREINS_LLM_BASE_URL`) |
| `provider` | string (`openai`\|`anthropic`) | no | Override provider detection (sets `GITREINS_LLM_PROVIDER`) |

**Returns:** `{"configured": true, "previous": {...}, "current": {...}, "note": "..."}` where
each config snapshot is `{model, provider, api_key_configured, api_key_prefix, base_url, env_keys}`.

**Validation behavior:** `configure` performs **no validation** of the model name or the
base URL — it accepts any string and hot-reloads it; a bad model name or unreachable
`base_url` surfaces as an error when `judge.evaluate` / `task.complete` first uses the
client, not when `configure` is called. `provider` is the exception: the client it builds
validates `GITREINS_LLM_PROVIDER`, so an unsupported value (anything but `openai` /
`anthropic`, whitespace-stripped and case-insensitive) raises `ValueError` **inside the
`configure` call** and that invalid value stays set in the process environment — every
later client construction keeps failing until it is replaced by a supported value
(`configure` with a valid `provider` does that, since the variable is rewritten before the
rebuild) or the server is restarted.

The other three LLM runtime controls — `GITREINS_LLM_TIMEOUT`,
`GITREINS_LLM_REASONING` and `GITREINS_ANTHROPIC_VERSION` — have no dedicated parameter
here; set them through the `env` dict. Each control's accepted values and defaults are in
[cli-reference.md](cli-reference.md#llm-runtime-environment), together with the rule that
API keys never belong in docs, logs or prompts. If an evaluation fails after a
`configure`, check the model/base_url values you set here first.

### 2. `task.create` — create a task with criteria

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Unique task ID (e.g. `login-endpoint`) |
| `title` | string | yes | Human-readable title |
| `criteria` | array<string> | yes | Completion criteria — each must be verified |
| `workdir` | string | no | Absolute repo path; tasks live in `<workdir>/.gitreins/tasks.yaml`. Defaults to server workdir |

**Returns:** the task dict (`id`, `title`, `status`, `criteria`, timestamps).

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 3. `task.start` — mark a task in-progress

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Task ID to start |
| `workdir` | string | no | Repo containing the task |

**Returns:** the updated task dict.

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 4. `task.complete` — complete a task, trigger evaluation

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Task ID to complete |
| `workdir` | string | no | Repo containing the task |

**Returns:**
- With LLM configured: `{"task": {...}, "job_id": "<id>", "status": "running", "note": "evaluation running in background — poll judge.status"}`
- Without LLM: `{"task": {...}, "note": "LLM not configured — skipping evaluation"}`
- Task not found: `{"error": "Task not found: <id>"}`

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

"Configured" means the credential LLMClient resolves RIGHT NOW (the main
`GITREINS_LLM_API_KEY` or one of its provider fallback keys) — not merely that
the env var existed at server start (DF-GITREINS-POC-78: a credential that was
rotated away mid-session used to still dispatch jobs that never completed). A
dispatched job whose key is REJECTED by the provider fails fast to
`status: "error"` (poll `judge.status` for the message); it never sits in
`running` forever, and every background job carries a 1h wall-clock ceiling so
a hung network connect cannot stall it either.

### 5. `task.list` — list tasks, optionally filtered

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `status` | string (`pending`\|`in_progress`\|`complete`) | no | Status filter |
| `workdir` | string | no | Repo to list |

**Returns:** `{"tasks": [...]}`.

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 6. `task.get` — fetch one task

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Task ID |
| `workdir` | string | no | Repo containing the task |

**Returns:** the MCP result envelope — `{"content": [{"type": "text", "text": "<json>"}]}` — whose
`text` is the task dict serialized as a JSON string (indent 2). Clients must parse `text`; the
envelope is the wire shape for **every** tool, not just this one. Task not found → the same
envelope with `{"error": "Task not found: <id>"}` as the payload.

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 7. `task.delete` — delete a task

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Task ID to delete |
| `workdir` | string | no | Repo containing the task |

**Returns:** `{"deleted": "<id>"}`, or `{"error": "Task not found: <id>"}`.

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 8. `commit` — the only git commit path

Runs Tier 1 guards first; rejects the commit if guards fail or any task is in-progress.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `message` | string | yes | Commit message |
| `workdir` | string | no | Repo to commit in; the in-progress gate, the Tier 1 guard and the `git commit` all resolve against it (defaults to server workdir) |

**Returns:** `{"committed": true, "output": "..."}` on success.
Blocked by in-progress tasks: `{"error": "Tasks still in progress: <ids> — ...", "tasks": [...]}`.
Blocked by guard failure: `{"error": "Tier 1 guards failed — commit blocked", "details": "..."}`.

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 9. `guard.run` — run Tier 1 static guards

**Prerequisite:** the target repo needs a `.gitreins/config.yaml`. MCP-only clients create
one with `repo.init` (tool 10) — no CLI required; that tool removes the former
"run `gitreins init` first" CLI prerequisite entirely.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `workdir` | string | no | Repo to guard (cross-repo supported) |
| `dead_code` | boolean | no | Force dead-code detection (Python AST), overrides config. Default `false` |

**Returns:** `{"passed": bool, "workdir": "...", "results": [{"name", "passed", "output"}]}`
(output truncated to 500 chars per guard).

**Errors:** `{"error": "no .gitreins/config.yaml in <workdir> — run `gitreins init` first. ..."}` —
never a false green: a config-less repo refuses instead of running guards on built-in
defaults (GR-GAP-054).

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 10. `repo.init` — create the default guard config (MCP-only init)

Writes the same default `.gitreins/config.yaml` the CLI's `gitreins init` writes, so the
workflow **repo.init → guard.run → judge** works entirely over MCP (DF-GITREINS-POC-77).
Read-only elsewhere: it never touches tracked files, and an existing config is never
parsed or overwritten.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `workdir` | string | no | Git repo to initialize. Defaults to the MCP server's workdir |

**Returns:**
- Created: `{"created": true, "config_path": "<wd>/.gitreins/config.yaml", "workdir": "..."}`
- Idempotent: `{"created": false, "config_path": "...", "workdir": "...", "note": "config already present — not overwritten"}`
- Error: `{"error": "<wd> is not a git repository (no .git directory)", "workdir": "..."}` —
  the tool writes NOTHING when the target is not a git repo (no `.gitreins/` directory is
  created).
- Workdir missing/not a directory: `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` — checked before the git check above (see the `workdir` contract above).

### 11. `judge.evaluate` — run the full evaluation pipeline (Tier 1 + Tier 2)

**Async by default.** With `wait=false` (default) the evaluation is dispatched to a background
job and the call returns immediately; poll `judge.status` with the returned `job_id`. Pass
`wait=true` for the legacy blocking behavior (full result in the response — risks MCP client
tool-call timeouts on slow suites).

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | yes | Task ID to evaluate |
| `workdir` | string | no | Repo containing the task |
| `wait` | boolean | no | Block until done (legacy sync). Default `false` |
| `max_iterations` | number | no | Max LLM reasoning turns (`-1` = unlimited). Tool calls cost `tool_call_weight` each |
| `max_time` | string | no | Wall-clock cap, e.g. `"30s"`, `"5m"`, `"2h"` |
| `max_input_tokens` | string | no | Input token budget, e.g. `"200k"`, `"0.1M"` |
| `max_output_tokens` | string | no | Output token budget, e.g. `"50k"`, `"0.05M"` |
| `tool_call_weight` | number | no | Fraction of an iteration per tool call (default `0.1`) |
| `eval_cap` | string | no | Legacy combined cap `"<iter>/<time>/<in>/<out>"`; individual params take priority |

**Async returns:** `{"job_id": "<id>", "status": "running", "task_id": "<id>", "workdir": "..."}`.
**Sync returns:** full result dict (see `judge.status` below).
**Errors:** `{"error": "LLM not configured — set GITREINS_LLM_API_KEY"}`, or
`{"error": "Task not found: <id>"}` / `{"error": "Task not found: <id> in <workdir>"}`.
A missing/not-a-directory `workdir` is refused FIRST — before this LLM-config gate, before the task lookup, and before any job is dispatched: `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` (see the `workdir` contract above).

**Verdict persistence.** An MCP-dispatched evaluation persists its verdict into the workdir's
`.gitreins/history` exactly like a CLI run — the async job (and `task.complete`, which dispatches
one) and the `wait=true` sync call both write the browsable record, so `gitreins serve`,
`gitreins report` and the static judgment page show MCP-driven runs. The record carries the
producing `job_id` (`null` for the sync path) and a `source` marker (`"mcp"` for the async job,
`"mcp-sync"` for `wait=true`) alongside the task id, graded items and summary. Persistence
respects `history.enabled` (nothing is written when history is switched off) and is non-fatal: a
persistence failure is logged, never raised, and never changes the job's terminal state.

### 12. `judge.status` — poll a background evaluation job

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `job_id` | string | yes | Job ID from `judge.evaluate` or `task.complete` |

**Returns:**
- `{"job_id": ..., "status": "running", "running": true}` — still evaluating
- `{"job_id": ..., "status": "complete", "running": false, "result": {"task_id", "passed", "workdir", "tier1_passed", "verdict", "items", "summary"}}`
- `{"job_id": ..., "status": "error", "running": false, "error": "..."}`

**The `running` field:** every payload also carries a boolean `"running"` — `true` while
the job is dispatched/running, `false` once terminal. The field is additive: the three
`status` strings above are unchanged, and a job record written by an older build (no
`running` key on disk) is reported as `"running": false`.

**Worked poll loop** — key the loop on the TERMINAL SET of `status` strings, not on a
bare `running` field:

```python
import time

def poll_until_terminal(status_fn, job_id, timeout_s=1800):
    """status_fn(job_id) -> one judge.status payload dict."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        payload = status_fn(job_id)
        status = payload.get("status")
        running = payload.get("running", False)  # absent on old builds -> not running
        if not running and status in {"complete", "error"}:
            return payload  # terminal: `complete` carries `result`, `error` carries `error`
        time.sleep(5)
    raise TimeoutError(f"job {job_id} did not finish within {timeout_s}s")
```

**Warning:** do NOT poll a bare `running` field (`while payload["running"]: ...`) —
builds older than the `running` field never send it, so that loop either raises
KeyError or never terminates. `status in {"complete", "error"}` is the only
termination signal guaranteed on every build. Terminal means `running == false` AND
`status` in `{"complete", "error"}`; `"running": true` is informational (a fresh
payload also carries `pid` and `started_at`).

**Durability:** jobs are disk-backed (`~/.local/share/gitreins/jobs/`, override
`GITREINS_JOB_DIR`). They survive MCP server restarts; a `running` job whose process died is
auto-resumed on the next poll. CLI `gitreins judge <id> --async` dispatches are visible here.

### 13. `quality.status` — read the run's quality snapshot (read-only)

Reports the repo-produced quality snapshot this run has already computed — the SAME dict
`guard.run` (response field `quality_snapshot`), `judge.evaluate` / `judge.status`
(result field `quality_snapshot`) and `gitreins doctor` surface. One authority per run:
the first surface runs the repository's producer once, every other surface reads that
computed snapshot (GR-143). This tool never triggers the producer.

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `workdir` | string | no | Repo to read (defaults to server workdir) |

**Returns:**
- `{"workdir", "status": "available", "quality_snapshot": {...}}` — the run's snapshot
  (identical object to the guard's; see [docs/quality-metrics.md](quality-metrics.md)
  for the metric shape)
- `{"workdir", "status": "not-computed", "note": "...call guard.run (or judge.evaluate)
  first"}` — quality is enabled here but no surface has computed it yet in this run
- `{"workdir", "status": "disabled"}` — the repo has no enabled quality config

**Errors:** `{"error": "workdir '<path>' does not exist", "workdir": "<path>"}` when `workdir` is missing or is not a directory — nothing is read or written (see the `workdir` contract above).

### 14. `propagate` — propagate guard config to sibling repos

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `source` | string | no | Source repo path (defaults to server workdir) |
| `targets` | array<string> | yes | Target repo paths to propagate config to |

**Returns:** `{"source": "...", "results": [...]}`.

### 15. `context.resolve` — resolve a question against the repo's code (Jev resolution gate)

Asks the Jev resolution gate (JEVRES-001, `engine/resolution.py`) whether the code
already answers a question. The gate traces the question to seed files with Hilo,
assembles a bundle inside a measured token budget, asks the Jev decisions model for a
calibrated probability that the evidence resolves the question, and bands the answer in
code — the probability, the bundle manifest and both token counts are part of the
verdict, so an answer with no traceable evidence is never returned. This is the
context-saving primitive: an agent asks the repo instead of reading it (spec:
`docs/jev-resolution-gate.md`).

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `question` | string | yes | The question to resolve, e.g. `"Does engine/evidence_bounds.py truncate text?"` |
| `budget` | integer | no | Max bundle tokens (defaults to the engine's measured 28,000-token ceiling) |

**Returns:** the full verdict object — `{"question", "verdict", "probability",
"missing_kind", "evidence_quality", "manifest": [{file, provenance, score, bytes,
truncated, source, lines}], "model", "input_tokens", "tokens_estimated",
"cost_usd", "abstain_reason", "exit_code", ...}`.

`named_excluded_paths`, when present, is a list of question-named paths excluded
by the egress policy. It is omitted when none are detected; excluded contents are
not included in the evidence. The verdict band itself is unchanged.

`verdict` bands in code (thresholds are engine config, not the model): **RESOLVED**
(≥ 0.85 — the evidence is sufficient), **REVIEW** (0.50–0.85 — a human or the full
judge looks), **UNRESOLVED** (< 0.50 — `missing_kind` names what is absent), and
**ABSTAIN** for any failure. An ABSTAIN is fail-closed, never "looks fine": it carries
a named `abstain_reason` (`surface-disabled`, `no-credentials`, `all-credentials-rejected`,
`transport-error`, `http-error`, `malformed-response`, `bundle-over-server-ceiling`,
`budget-exhausted`, `empty-bundle`, `empty-question`) and an `abstain_action`
suggesting the fix. The same object is what `gitreins resolve --json` prints; the
CLI's non-zero exit on UNRESOLVED/ABSTAIN corresponds to `exit_code: 1` here.

A run that produced a real band (RESOLVED/REVIEW/UNRESOLVED) is also filed in the
server workdir's `.gitreins/history` as a resolution record (`kind: "resolution"`,
`source: "mcp"`) through the same shared writer the CLI and `gitreins preflight` use, so
`gitreins report` and `gitreins serve` show the gate's decisions rather than a hole. An
ABSTAIN files nothing. The tool never writes to stdout except its JSON-RPC reply.

**Disabled by default.** Like every surface of the gate, this tool runs only when
`resolution.enabled.mcp: true` is set in the repo's `.gitreins/config.yaml` — absent, the
tool returns `ABSTAIN` with `abstain_reason: surface-disabled` (never a guess) and an
`abstain_action` naming the enabling fix. It is an explicit act because the bundle then
leaves the host for OpenRouter → TypeSafe; `gitreins init` writes the block with every
surface disabled and never flips one for you. The complete block — all four surfaces,
`model`, `tokens_max`, `bands` and `egress_exclude` — is in
`docs/jev-resolution-gate.md` §9.

## Async Judge-Job Lifecycle

```
judge.evaluate(id=..., wait=false)
        │
        ▼
{"job_id": "J-…", "status": "running", "task_id": …, "workdir": …}
        │
        ▼  (background: Tier 1 re-run + Tier 2 LLM evaluation; ~14 min on large suites)
judge.status(job_id=…)  ──▶  {"status": "running", "running": true}  (poll until complete/error)
        │
        ▼
{"status": "complete", "running": false, "result": {task_id, passed, workdir,
  tier1_passed, verdict, items, summary}}
```

- **Serialization:** evaluation jobs run ONE at a time per server instance — concurrent
  judges contend on ports/tmp (LSP integration tests run real servers) and on the shared
  `.gitreins/history` git storage.
- **`task.complete` with an LLM key** also dispatches a background job and returns `job_id`.
- **Job store:** disk-backed (survives restarts), auto-resume of orphaned `running` jobs,
  shared with the CLI (`gitreins judge --async` / `gitreins judge <job_id> --status`).

## Error Taxonomy

### JSON-RPC standard errors

| Code | Name | Condition | Example |
|------|------|-----------|---------|
| `-32600` | Invalid Request | `jsonrpc` field missing or not `"2.0"` | `"Invalid Request: jsonrpc field must be '2.0'"` |
| `-32601` | Method Not Found | Unknown `method` **with an `id`**, or unknown `tool` name | `"Unknown method: foo"` / `"Unknown tool: foo"` |
| `-32602` | Invalid Params | `tools/call` arguments that cannot bind to the tool's parameters — missing or unexpected arguments, a non-object `arguments` value, or an argument not bindable by the handler's signature. The message names the tool and the offending arguments (never the Python signature); `data` carries `{"tool": "<name>"}` (DF-GITREINS-POC-92) | `"tool 'task.complete' validation failed: missing required argument(s): id"` |
| `-32000` | Server Error | Unhandled exception in handler | sanitized `<exception message>` |

### Domain errors (in tool result text, NOT JSON-RPC errors)

Returned as successful JSON-RPC responses with `{"error": "..."}` in the result text:

| Condition | Tool(s) | Result shape |
|-----------|---------|--------------|
| Task not found | task.start, task.complete, task.get, task.delete, judge.evaluate | `{"error": "Task not found: <id>"}` |
| Task not found (cross-repo) | judge.evaluate | `{"error": "Task not found: <id> in <workdir>"}` |
| In-progress tasks blocking commit | commit | `{"error": "Tasks still in progress: <ids> — commits are blocked while a task is in_progress because task.complete runs the quality judge against the committed state. Complete them via task.complete, or delete them via task.delete, then retry commit.", "tasks": [...]}` |
| Tier 1 guards failed | commit | `{"error": "Tier 1 guards failed — commit blocked", "details": "..."}` |
| Evaluation failure | task.complete | `{"task": {...}, "verdict": {"error": "..."}}` |
| LLM not configured | task.complete | `{"task": {...}, "note": "LLM not configured — skipping evaluation"}` |
| LLM not configured | judge.evaluate | `{"error": "LLM not configured — set GITREINS_LLM_API_KEY"}` |

### Server exit codes

| Code | Condition |
|------|-----------|
| `0` | Clean shutdown (SIGTERM or stdin EOF) |
| `1` | Uncaught exception during startup |

## Cross-Repo Semantics

Every tool that touches a repo accepts an optional `workdir` (absolute path) and defaults to
the server's workdir. Tasks are stored in `<workdir>/.gitreins/tasks.yaml`; guard config is
loaded from `<workdir>/.gitreins/config.yaml`; `judge.evaluate` builds a fresh `Judge` with a
captured `EvalCap` on a non-default workdir, and on the server's own workdir too whenever that
repo has a guards config.

The guard config from `<workdir>/.gitreins/config.yaml` is the Tier 1 gate for **every** tool
that runs it — `guard.run`, `commit` (default and cross-repo workdirs), `judge.evaluate`, and
the background evaluation `task.complete` dispatches. These paths all bind the same loader
(`gitreins.cli.load_config`), so the repo's `guards.test_command`, `guards.test_timeout` and
`guards.hook_timeout` decide the lane outcomes and budgets on both surfaces. The config is
re-read at **call time**, not once at server start: a `.gitreins/config.yaml` created or edited
while the server is running (`repo.init`, a CLI `gitreins init`, a hand edit) governs the next
`commit` / `judge.evaluate`, so a repo cannot be graded on the defaults it had before it was
configured. A repo with no config keeps `GuardManager`'s built-in defaults for judge-driven
Tier 1 (judging an unconfigured repo is not an error), while `guard.run` and a cross-repo
`commit` refuse it (see `guard.run` above).
