# Operations — running GitReins

Audience: the operator who has to keep this thing running, restart it, and know
what is safe to lose. Everything below is measured against this checkout
(`gitreins 0.18.0`) — commands are runnable as written, and every claim about the
codebase names the file it comes from.

Two surfaces exist and they are different animals:

| surface | what it is | lifetime |
|---|---|---|
| `gitreins` CLI | one-shot commands (`guard`, `judge`, `task`, `commit`, `report`) | exits when the command finishes |
| `gitreins serve` | live judgment browser: an HTTP server over `.gitreins/history/` | long-lived, operator-launched |
| `gitreins mcp-server` | stdio MCP bridge for an agent harness (no port, no daemon) | lives as long as the harness that spawned it |

The separate GitHub App webhook receiver is also a resident network service;
see *Hosting the webhook service* below. The judgment viewer remains an
operator-launched service — see *Supervision*.

## Seeded-defect canary runner

`scripts/canary.py` measures the installed external GitReins judge. It creates
separate disposable repositories, seeds deterministic `runtime-error` and
`assertion-error` defects, invokes `gitreins judge --ephemeral
--persist-verdict --skip-tier2 --scope working-tree`, and reads the persisted
`.gitreins/verdicts/verdict.json`. A record is appended only after the task id,
judged commit, absolute worktree, and SHA-256 digest all match the artifact.
Scratch trees are retained; their paths and artifacts are part of the ledger
provenance and must not be deleted before reporting.

Run one cycle (two independent defects):

```bash
.venv/bin/python scripts/canary.py /path/to/canaries.jsonl --run \
  --binary .venv/bin/gitreins --scratch-root /path/to/canary-scratch
```

The runner is cadence-agnostic. This repository does not ship a scheduler; an
external caller may schedule the command and must retain the scratch root.
`--defects-per-cycle N` and `--cycles N` are available for larger batteries;
the default is two defects per cycle.

Each JSONL line has this schema:

```json
{"canary_id":"canary-1-1","defect_class":"runtime-error","expected_outcome":"caught","actual_verdict_outcome":"caught","judged_commit":"<sha>","status":"verified","artifact":"<absolute path>","provenance":{"artifact_path":"<absolute path>","artifact_sha256":"<64 hex>","task_id":"canary:canary-1-1","judged_commit":"<sha>","worktree":"<absolute path>"}}
```

`report(path)` returns `caught`, `missed`, `excluded`, and `recall`. Invalid
records are excluded and never counted as misses. Missing or empty ledgers, or
ledgers with no verifiable must-catch records, fail loudly with a non-zero CLI
exit; recall `0.0` is therefore a real result only when at least one verified
record was judged missed.

Trace: ch:trace row=GR-209-R2 spec=.coding-hermes/board/tasks.jsonl#GR-209 wave=none:serial test=tests/test_canary.py::test_multiple_defects_append_one_record_each doc=docs/operations.md evidence=scripts/canary.py witness=none:worker-local-external-binary-test verdict=none:foreman-judge-after-merge commit=none:foreman-final-sha memory=none:foreman-managed

## Hosting the webhook service

This service is `python -m apps.github_app`, not `gitreins serve` (the
judgment viewer). It listens on container port 8080. The root
`docker-compose.yml` publishes it only on host loopback port 8080; place a
TLS-terminating reverse proxy in front of it for GitHub delivery. The bundled
WSGI server is single-threaded and has no durable delivery deduplication;
restarts or multiple replicas can process a delivery again. See
[the GitHub App guide](../apps/github_app/README.md) for permissions and events.

Configure these environment variables before starting Compose:

| Variable | Purpose |
|---|---|
| `GITHUB_WEBHOOK_SECRET` | Required nonempty GitHub webhook HMAC secret. |
| `GITHUB_APP_ID` | Required GitHub App ID. |
| `GITHUB_APP_PRIVATE_KEY_FILE` | Required host path of the App PEM file; Compose mounts it at `/run/secrets/github-app.pem` and sets the receiver's required `GITHUB_APP_PRIVATE_KEY_PATH` to that path. |
| `GITREINS_LLM_API_KEY` | Required by this Compose deployment for the configured LLM provider. |
| `GITREINS_LLM_BASE_URL` | Optional provider endpoint; defaults to `https://api.deepseek.com/v1`. |
| `GITREINS_LLM_MODEL` | Optional model; defaults to `deepseek-v4-flash`. |
| `GITREINS_LLM_PROVIDER` | Optional protocol, `openai` or `anthropic`; Compose defaults to `openai`. Match it to your endpoint. |
| `GITHUB_API_URL` | Optional GitHub API endpoint, default `https://api.github.com`. |

Inject credentials at runtime from your secret manager or protected environment;
no secret is baked into the image or compose file. Keep the PEM outside the build
context and restrict its host permissions. This build uses explicit COPY sources,
but the repository has no `.dockerignore`: build from a clean checkout without
credentials or unrelated sensitive files in the build context, especially when
using a remote Docker builder. Docker administrators can inspect container
environment variables; use a trusted host and rotate exposed credentials.

```bash
docker compose build
docker compose up -d
# Check logs without printing environment variables:
docker compose logs webhook
```

The receiver checks the webhook signature, but does not provide TLS itself.
Configure your proxy to forward GitHub requests to loopback port 8080 and limit
access appropriately. A successful process start or CLI version check does not
prove a GitHub installation or provider credential is usable.

## Run it: start the judgment viewer

```bash
pipx install gitreins
gitreins serve --port 8616
```

Flags (from `gitreins/cli.py`, the `serve` subparser):

| flag | default | meaning |
|---|---|---|
| `--port` | `8616` | TCP port to bind |
| `--host` | `127.0.0.1` | bind address; anything else exposes judgment data with no auth |
| `--repo` | cwd's repository | browse another checkout's judgments by path |
| `--project` | *(empty)* | scheduler project name for the tick ledger, e.g. `gitreins` |
| `--open` | off | open a browser on start |

The server is a `ThreadingHTTPServer` (`gitreins/serve.py`) that re-reads the
verdict store on each request and holds no state of its own, so there is nothing
to drain before a stop.

Health and metrics, no browser required:

```bash
curl -sS http://127.0.0.1:8616/health | jq -r .status      # -> ok
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8616/metrics
```

`/health` is a pure liveness probe (status, version, repo — it triggers no scan);
`/metrics` serves the Prometheus exposition described in
`docs/observability-spec.md`. Both must answer 200 even when the job store is
empty or unreadable by design.

## Stop and restart it

```bash
# graceful stop: Ctrl-C in the foreground, or by pid
pgrep -af 'gitreins serve'          # identify the exact process first
kill <pid>                          # SIGTERM; the HTTP server exits cleanly
```

Restart is just a re-run — there is no warm state to restore:

```bash
gitreins serve --port 8616 --project gitreins
```

Diagnose a refused start by the port, not by the process name — a second
instance silently loses the bind:

```bash
ss -ltnp | grep ':8616 '
```

Confirm the listener is gone after a stop (`ss -ltn` must print nothing on the
port) instead of trusting `kill`'s exit status: a wrapper shell can exit while
the server child keeps the port.

## Logs

`serve` writes to stdout only. `BaseHTTPRequestHandler.log_message` is
deliberately a no-op (`gitreins/serve.py`), so **no request log is persisted** —
an operator who needs one must redirect at launch:

```bash
gitreins serve --port 8616 > ~/gitreins-serve.log 2>&1 &
```

For an unattended deployment, that redirect (or the supervisor's own journal) is
the entire log surface today. Long-lived MCP servers started by an agent harness
log into the harness's own session, not here.

## State and backup

There is **no owned database**. The durable artifacts are files, and the two
that matter are already under version control:

| path | contents | durability |
|---|---|---|
| `.gitreins/history/<date>/<run>/verdict.json` | every verdict plus its evidence (`commit.patch`, `worktree.patch`, `summary.md`, driver log tail) | auto-committed to the non-branch ref `refs/gitreins/history` (`history.storage: git`) — see *Branch mechanics* in `README.md`; the pre-POC-52 `gitreins` branch is frozen and still read |
| `.gitreins/tasks.yaml` | live task ledger for this checkout | local file, **gitignored** — not backed up by git |
| `.gitreins/qa-ledger.jsonl`, `.gitreins/usage.jsonl` | QA history and judge token accounting | local files, gitignored |
| `.coding-hermes/board/{tasks,events,board}.jsonl` | the foreman board | git-tracked JSONL (the canonical store) |
| `~/.local/share/gitreins/jobs/` | async judge job records and logs (`GITREINS_JOB_DIR` overrides) | local, per-host |

The backup answer is therefore explicit and short:

```bash
git push github main                # board, code, docs
# Verdict history lives on a NON-BRANCH ref, so a plain branch push never
# carries it. Back it up with a bundle, or push the ref to an operator-
# controlled PRIVATE remote (the public repo is not the place for 2k+ verdict
# payloads). Inspect the ref and its reachable history for secrets before
# exporting; do not run the push while the gate is held:
git bundle create /path/to/off-host/gitreins-verdict-history-$(date +%Y%m%d).bundle refs/gitreins/history
git bundle verify /path/to/off-host/gitreins-verdict-history-$(date +%Y%m%d).bundle
git push gitlab-mirror refs/gitreins/history:refs/gitreins/history
```

Retired: the pre-POC-52 instruction pushed the legacy history branch, which
stopped receiving commits when storage moved to the dedicated ref. It is kept
here only so a reader of an older revision knows what changed.

```bash
# git push github gitreins          # RETIRED 2026-12-02 — frozen legacy branch, not the canonical store
```

As of 2026-12-09: `96834d599396d29d807b43251c6ca2318b851e6b` is the measured
`refs/gitreins/history` tip. The legacy `gitreins` branch is frozen and is not
its backup.

2026-12-09 secrets review: the ENTIRE reachable history of the ref (901
commits, ~102.9 MB of diffs) was scanned with gitleaks at pin `96834d59`; all
234 raw findings were dispositioned CLEAN — synthetic literals from the repo's
own secrets-guard test fixtures, obvious placeholders, or prose false
positives. See
`.coding-hermes/evidence/ops-gitreins-002-secrets-scan-2026-12-09.md`, which
supersedes the 2026-12-06 tip-tree scan
(`ops-gitreins-002-secrets-scan-2026-12-06.md`). The review hold is lifted:
nothing in the ref is a genuine credential.

The off-host push remains HELD on a different ground: `git push gitlab-mirror
refs/gitreins/history:refs/gitreins/history` is refused by the repo's own
pre-push gate (`gitreins push-check`), which flags 16 commits carrying the same
synthetic fixture values and offers no value-level suppression. Lifting that
needs an owner decision: an allowlist entry for `.gitreins/history/.*` in
`.gitleaks.toml` (a secrets-policy change) or explicit authorization to push
past the gate. `gitlab-mirror` did not carry the ref as of 2026-12-09.

A provisional local bundle script and user timer were created on 2026-12-07;
the timer stays disabled pending the push hold above and verification of the
upload and restore paths. The script is at
`~/.hermes/scripts/gitreins-history-offhost.sh`. The ref tip observed on
2026-12-07 was `655eb227b95eda6297efda9b0f7f75e64336dcda`; the tip measured on
2026-12-09 is `96834d599396d29d807b43251c6ca2318b851e6b`.

Also arrange host backup for the gitignored local ledgers (`tasks.yaml`,
`qa-ledger.jsonl`, `usage.jsonl`, the job store). None of those are reconstructible
from a clone: a restored host loses in-flight task records and job logs, not
verdicts.

**Root-level dev databases are not a datastore.** This checkout used to carry
`memory.db`, `dev.db`, `dagger.db` and `tasks.db` in the repository root. All four
were gitignored (`.gitignore`: `*.db`), referenced by no module in `gitreins/`,
`engine/` or `scripts/`, and dated from unrelated local experiments — dev residue,
not product state. They were deleted (`OPS-GITREINS-1`) so that a future census or
a curious operator does not mistake them for something worth backing up. Deleting
them loses nothing: the product never opened them.

## Async judge jobs: heartbeat and orphan reaping

Async judge runs (`gitreins judge --async`, and the MCP dispatcher) do not keep a
verdict store open while they evaluate: each run is a JSON record in a shared
jobs directory, default `~/.local/share/gitreins/jobs/`. The location is
overridable with `GITREINS_JOB_DIR` (`engine/job_store.py`, `job_dir()` /
`DEFAULT_JOB_DIR`). A job writes `<id>.json` (the record), `<id>.log` (the
worker's stdout/stderr) and `<id>.lock` (the per-job resume lease). The records
are host-local state — the backup table above already lists the directory.

### The two heartbeat knobs

Liveness of an async job is the EVALUATION WORKER's, never the dispatcher's
(JUDGE-JOB-001, `engine/job_store.py`). While a worker evaluates, a daemon
thread (`JobHeartbeat`, `engine/job_store.py`) re-stamps `heartbeat_at` on the
record every interval; each beat re-reads the record under the resume lease so
it can never resurrect a record a reaper already ended, and the last beat lands
before the worker's terminal write.

| env var | default | meaning |
|---|---|---|
| `GITREINS_JOB_HEARTBEAT_SECONDS` | `15.0` | seconds between worker heartbeats (`heartbeat_interval()`) |
| `GITREINS_JOB_HEARTBEAT_STALE_SECONDS` | `180.0` | heartbeat age after which the worker is an orphan (`heartbeat_stale_seconds()`) |

Both are read at call time from `engine/job_store.py` (invalid or unset values
fall back to the defaults). For unattended deployments that poll frequently,
tightening `GITREINS_JOB_HEARTBEAT_STALE_SECONDS` makes orphan detection faster;
leaving it at the default gives a worker up to three minutes of silence before
the next poll judges it dead.

### What an operator sees when a worker dies mid-grading

The record is live only while its `worker_pid` is alive AND its heartbeat is
younger than the stale cap (`worker_liveness()` in `engine/job_store.py`). A
running record whose worker died — or went silent past the cap — is an orphan:
nothing will ever write a terminal status for it, so the next `gitreins judge
<id> --status` poll (or any dispatcher calling `find_running_job()`) reaps it
under the resume lease and flips it to a terminal record:

```json
{"status": "error", "running": false, "error_kind": "orphaned_worker",
 "error": "worker heartbeat is stale: last update 245s ago (cap 180s), worker
 12345 stopped reporting (no verdict was written)", "finished_at": ...}
```

In practice the operator sees, from the status poll (`gitreins/cli.py`):

```
Job worker is GONE: worker process died before completing (pid 12345); no verdict was written
No verdict was written for this job — the record is marked error (orphan).
Re-dispatch with: gitreins judge <task-id>
```

and the poll exits 3 (exit 2 still means "running, poll again"). While the job
is healthy, the status banner shows the heartbeat age directly:

```
Worker:   12345 (process)
Heartbeat: 7s ago
```

A reaped job frees its single-flight key (one in-flight evaluation per
`task_id` + workdir), so the next dispatch for the same task is not blocked by
the dead record. Re-dispatch with the printed `gitreins judge <task-id>`
command; the failed record stays on disk as the audit of what happened.

## Upgrade

```bash
pipx upgrade gitreins
gitreins --version
```

For a working checkout, install it editable instead and re-run `init` so the
pre-commit hook is rewritten against the current entry point:

```bash
uv pip install -e '.[dev]'
gitreins init
```

Two traps worth knowing before an upgrade:

- **A pipx copy can be stale while reporting the same version.** Hooks and
  `gitreins task complete` resolve through the pipx console script, so a
  long-lived install can execute code older than the checkout. Prove identity by
  a symbol, not the version string — e.g. grep the pipx site-packages for a
  function your change introduced.
- **A `guard` run on a clean tree is not a test run.** With nothing staged the
  tests lane reports `No files staged — skipped`; the full suite is only
  exercised when files are staged or `guards.test_on_clean` is set.

## Supervision (open decision)

Nothing restarts `serve` today: no systemd unit, no container, no orchestrator is
shipped in this repository, and the fleet measured no supervisor on the host.
Whether it becomes a supervised service (systemd unit + `/health` probe) or stays
an on-demand operator tool is **not decided here** — it is tracked as
`OBS-GITREINS-5`, and until that decision lands the safe reading is:

- `serve` is an operator-facing viewer, started by hand;
- its metrics are live only while a human has it open;
- a deployment that needs it always-on must add supervision deliberately, not by
  copying a command out of this doc.

Related: `docs/judgment-viewer.md` (user-facing usage and API contract),
`docs/observability-spec.md` (metrics, scrape job and the monitoring decision),
`docs/onboarding.md` (§6 walks through `report` and `serve` for a first-time
operator).
