# GitReins CLI Reference

User-facing reference for the `gitreins` command-line interface. This
covers every subcommand, its options, and its exit codes. For the MCP
server surface, see [mcp-api.md](mcp-api.md). For installation and
general usage, see the README.

## Global

```
gitreins [--version] <command> [options]
```

| Flag | Description |
|------|-------------|
| `--version` | Print the installed GitReins version and exit 0 |
| `-h` / `--help` | Print help for the command (argparse standard) |

Running `gitreins` with no command prints the top-level help and exits
**0**. An unknown command exits **2** (argparse behavior for
unrecognized arguments).

There are **26 top-level subcommands**:

| # | Command | Purpose |
|---|---------|---------|
| 1 | `install` | Install hooks and config in the current repo |
| 2 | `init` | Smart init — detect language, size, optimal config |
| 3 | `task` | Task management (create / start / complete / list / delete / worktree) |
| 4 | `worktree` | Task worktrees, disposal, repro, dogfood, fleet, merge |
| 5 | `guard` | Run Tier 1 guards (secrets, lint, tests, static analysis) |
| 6 | `judge` | Evaluate a task (Tier 1 + Tier 2 LLM judge) |
| 7 | `commit` | Commit with guard checks |
| 8 | `commit-audit` | Validate commit message against staged diff (commit-msg hook) |
| 9 | `resolve` | Resolve a question against the repo's code (Jev resolution gate) |
| 10 | `preflight` | Pre-dispatch premise check — resolve a row, get a dispatch decision (Jev resolution gate) |
| 11 | `mcp-server` | Run the MCP stdio server |
| 12 | `security-scan` | Run the Antares CVE localization scanner (opt-in) |
| 13 | `setup-tools` | Show available static analysis tools and install instructions |
| 14 | `report` | Show verdict history |
| 15 | `qa` | QA run ledger — record and read QA run outcomes |
| 16 | `serve` | Live judgment browser (local web server) |
| 17 | `doctor` | Repo health (config, hooks, tools, manifest, version) plus `.gitleaks.toml` validation |
| 18 | `push-check` | Refuse outgoing commit history containing credentials |
| 19 | `quality-ensure` | Run the repo's quality producer to completion and enforce block-mode (pre-push) |
| 20 | `fingerprint` | Hash final Git-visible workspace content without mutating the checkout or real index |
| 21 | `config-validate` | Check `.gitreins/config.yaml` (and `.gitreins/review.yaml` when present) for unknown keys, wrong types and bad values |
| 22 | `setup` | Guided setup: smart config → hooks → health check that decides done (`--json`, `--with-tools`) |
| 23 | `disable` | Disarm the managed hooks without removing config or history |
| 24 | `enable` | Re-arm the hooks `disable` removed |
| 25 | `uninstall` | Remove the hooks and config GitReins installed (dry-run; `--apply`, `--purge`) |
| 26 | `review` | Manage persistent review findings (`dismiss <fingerprint> --reviewer <name> [--reason]`) |

## 1. `gitreins install`

One-command GitReins activation for the current repo. Creates
`.gitreins/config.yaml` (if missing), installs the `pre-commit` hook,
and adds the GitReins runtime exclusions to `.gitignore`: `.gitreins/tasks.yaml`,
`.gitreins/config.yaml.bak`, `.gitreins/usage.jsonl`, `.gitreins/logs/`,
`.gitreins/qa-ledger.jsonl`, `.gitreins/worktrees.json`,
`.gitreins/worktrees.lock`, `.gitreins/disposable.json`,
`.gitreins/disposable.lock` and `.gitreins/tasks.yaml.lock` (Python projects
also get `__pycache__/`; existing
entries are preserved and never duplicated).

```
gitreins install
```

No options.

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Installed (files created or skipped) |
| 1 | Current directory is not a git repository |

## 2. `gitreins init`

Smart project initialization — detects language, test command, project
size, and available static-analysis tools, then writes or merges
`.gitreins/config.yaml`. Re-runnable: never overwrites existing config
values, only adds missing sections.

```
gitreins init [--reset]
```

| Option | Description |
|--------|-------------|
| `--reset` | Reset config to smart defaults (discards existing config) |

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Config written/merged successfully |
| 1 | Config file exists but could not be parsed (fix YAML, or use `--reset`) |

## 3. `gitreins task`

Task management. Subcommands:

```
gitreins task create <id> <title> [criteria...] [--depends-on <id>]...
gitreins task start <id>
gitreins task complete <id> [--force]
gitreins task list [--status <status>]
gitreins task delete <id>
```

### `task create`

| Argument | Description |
|----------|-------------|
| `id` | Task ID (required, positional) |
| `title` | Task title (required, positional) |
| `criteria` | One or more acceptance criteria (variadic positional) |
| `--depends-on <id>` | Task ID that must complete first; repeatable |
| `--allow-thin` | Create the task even when a criterion is thin (downgrades the refusal to a warning for this call) |

Exit **0** on success; exit **1** when the create is refused.

Each criterion must carry a **failure condition** (`FAILIF: <condition>`, also
accepted as `FAILS WHEN:` or `FAILURE CONDITION:`) and a **proof** (`PROOF:
<command or path:line>`, also accepted as `PROOF COMMAND:`). The proof payload
must be non-empty and look like a command or a locator — e.g.
`PROOF: tests/test_login.py::test_401`, `PROOF: .venv/bin/python -m pytest -q
tests/test_login.py`, or `PROOF: make test`. Markers are case-insensitive and
may follow leading prose (`Accepts JSON; FAILIF: returns 200 on bad
credentials. PROOF: tests/test_login.py::test_401`).

Enforcement is resolved per call (first match wins): the explicit
`--allow-thin` flag (→ warn), then the `criteria.enforce` key of
`.gitreins/config.yaml` (`refuse` | `warn` | `off`), then the built-in default
**`warn`**. `refuse` prints a message naming the missing field(s) and the
criterion index and creates nothing; `warn` creates the task and prints one
`criteria warning:` line per thin criterion; `off` skips validation. After
every successful create, one `criteria audit:` line reports how many EXISTING
tasks still carry a thin criterion — existing rows are counted, never
rewritten.

Put `--depends-on` **after** the criteria: `criteria` is a variadic positional
argument, so argparse rejects criteria written after an option (the error is
`unrecognized arguments: <criterion text>`). The flag is repeatable —
`--depends-on build --depends-on lint` — and dependency checks are enforced at
`task complete` (bypass with `--force`).

### `task start`

| Argument | Description |
|----------|-------------|
| `id` | Task ID (required, positional) |

Exit **0** on success.

### `task complete`

Marks the task complete and runs the Tier 2 LLM judge, then persists
the verdict.

Persisting also embeds **worker evidence** next to `verdict.json` when the
sources exist (best-effort — evidence never fails a verdict):

| Artifact | Source | Bound |
|----------|--------|-------|
| `worker-brief.md` | `GITREINS_WORKER_BRIEF` (path), else `<checkout>/.gitreins/worker-brief.md` | first 32 KiB |
| `driver-log.tail.txt` | `GITREINS_DRIVER_LOG` (path) | last 16 KiB |
| `commit.patch` | the diff of the commit the verdict stamped ONLY — NOT necessarily the full task fix (`git show <stamped commit>`, else `git show HEAD`) | first 256 KiB |
| `worktree.patch` | `git diff HEAD` — what was uncommitted when the verdict was written, i.e. what the judge read | first 256 KiB |

The artifacts are listed in `verdict.json → evidence.items` and rendered by
`gitreins serve` (see [Judgment Viewer](judgment-viewer.md#worker-evidence-in-a-verdict-directory)).

When the Tier 2 judge ran an agentic evaluation, the proof it observed — one
entry per tool call with `tool`, `command`, `exit_code`, `output` (the command's
stdout+stderr, or the tool's result) and `output_truncated` — is written as
`proofs.json` in the same entry directory, bounded to 50 entries (the last ones)
and 4 096 characters per output. `verdict.json → proofs` names it
(`{"path": "proofs.json", "entries": N, "bytes": N}`), so a proof citation
resolves after the run — including from the history ref, which commits the whole
entry. A run that observed nothing adds no `proofs` key and writes no file.

| Argument | Description |
|----------|-------------|
| `id` | Task ID (required, positional) |
| `--scan-root <directory>` | Source tree used for Tier 1 secret scans and Tier 2 source context. Task records and GitReins configuration remain at the control root. Required unless invoked from the exact control root; the filesystem root, home directory, and their ancestors are rejected. |
| `--force` | Skip dependency checks |
| `--skip-tier2` | Grade Tier 1 only — no LLM call |

`task complete` uses a cross-process lease keyed by task, control/source roots, revisions, and configuration. A matching concurrent request fails fast with a retry message instead of launching a second Tier 1 scan. The synchronous `judge` CLI and MCP `judge` retain their existing in-flight-job reuse behavior; `judge --json` has the documented exception below.

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Task completed and judged |
| 1 | Unknown task id (`Task not found: <id>`), blocked by incomplete dependencies (unless `--force`), no LLM credential, or a failed verdict |

An unknown id is resolved **before** the credential check, so it reports
`Task not found: <id>` even on a machine with no provider key configured.
When Tier 2 cannot reach the provider, the verdict says so and the CLI names
the resolved `provider=… model=… url=… key=<source env var>` plus the retry
commands; see `docs/onboarding.md` section T5 for the full recovery path.

### `task list`

| Option | Description |
|--------|-------------|
| `--status <status>` | Filter by status: `pending`, `in_progress`, or `complete` |

Exit **0** (prints "No tasks found." when the list is empty).

### `task delete`

| Argument | Description |
|----------|-------------|
| `id` | Task ID (required, positional) |

Exit **0** on success; exit **1** with `Task not found: <id>` for an
unknown id.

## 4. `gitreins guard`

Run the Tier 1 guards (secrets, lint, tests, static analysis). This is
the quality gate enforced by the pre-commit hook; it can also be run
manually at any time.

```
gitreins guard [--dead-code] [--staged-only] [--full] [--scope staged|working-tree|tree] [--json]
```

| Option | Description |
|--------|-------------|
| `--dead-code` | Enable Python dead-code detection (overrides config) |
| `--staged-only` | Run tests in diff mode — only packages with staged changes (overrides `guards.test_mode`) |
| `--full` | Grade the whole tree even with an empty index: the tests lane runs, lint covers tracked+untracked Python files, and the secrets lane scans every file (`gitleaks detect --no-git` + whole-tree builtin cross-check, line named `; scope: working-tree`) instead of the staged diff. On a Go project (`go.mod`) the same rule lands on the `go_build`/`go_lint`/`go_tests` lanes — they grade the whole tree instead of the index |
| `--scope staged\|working-tree\|tree` | File scope to grade: `staged` (default) is the Git index; `working-tree` adds unstaged and non-ignored untracked files; `tree` grades every tracked file, including unchanged files, and excludes untracked files |
| `--json` | Emit one bounded, redacted [evidence v1](evidence-contract-v1.md) JSON document on stdout instead of the human summary (exit 0 pass, 1 non-pass) |

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | All guards PASS (or a DEGRADED pass with `guards.allow_skips: true`) |
| 1 | One or more guards FAIL (fix issues and re-run) |
| 2 | DEGRADED PASS — a substantive gate (`lint`/`tests`/`lsp`, or a Go project's `go_lint`/`go_tests`/`go_build`) did no work and `guards.allow_skips` is false |

Warnings are printed to stderr and do not affect the exit code. The
output includes the active test mode (`diff` or `full`) and the tested
targets.

**`--scope` selects the file set (read-only).** `staged` is the index —
what the pre-commit hook has always graded. `working-tree` grades the union of
staged, unstaged and non-ignored untracked files, while `tree` grades every
tracked file, including unchanged files, and excludes untracked files. All
scopes use read-only git commands (`git diff`, `git status`, `git ls-files`);
the guard never runs `git add`, `reset`, `stash` or `checkout`, so it cannot
disturb what you staged. The mode note names non-default scopes, and
`--scope` composes with `--full`/`--staged-only`, which choose WHICH tests run
over that file set. Unlike `--full`, `tree` changes the file scope only; it does
not change test selection.

**`--json` is the automation surface.** It writes exactly one UTF-8 JSON
document to stdout — the update check, the mode note and the guard-log line are
suppressed, and any narration a failing run produced goes to stderr instead. The
document validates against
[`schemas/evidence-v1.schema.json`](../schemas/evidence-v1.schema.json) (see the
[evidence contract](evidence-contract-v1.md)), is capped at 32 KiB with
truncation reported in `metadata.truncated`, and every string crosses the
secret-redaction boundary (`metadata.redacted` is always true). Exit codes on
this surface are `0` for a passing result (including a DEGRADED pass, which the
document reports per check via `outcome: unknown` plus `metadata.degraded`), `1`
for a non-passing one, and `2` for a usage error such as an unknown `--scope`.
A run that does no work still exits 2 on the human surface when
`guards.allow_skips` is false — read the JSON surface's `metadata.degraded`.

**Degraded pass (`guards.allow_skips`, TRUST-001)**

A guard that does no work — nothing staged, no linter on PATH, zero tests
collected, or no Go files in the selected `staged`/`working-tree` scope — is not a gate that passed. Use `--scope tree` when the intended gate is every tracked file, including unchanged Go files; untracked files remain excluded. Those runs print
`Tier 1: DEGRADED PASS (skips: lint=no staged files, tests=no staged files)`,
mark the skipped steps with `~`, and exit **2** unless the repo sets
`guards.allow_skips: true`:

```yaml
guards:
  allow_skips: true   # accept zero-work skips (gitreins init writes this)
```

A degraded run never prints `Tier 1 Guards: PASS`, so CI and merge-back —
which both consume the exit code as truth — can tell a gate that never ran
from one that passed. The skipped steps are also persisted in the guard run
log (`.gitreins/logs/`), in the judge's Tier 1 stage, and in
`verdict.json` (`stages.tier1.skipped_steps`); `gitreins worktree merge`
refuses a verdict whose Tier 1 carries skips.

**`--full` grades the whole tree (empty index included).** A `--full` run
does not produce skips on a clean tree: the tests lane runs the configured
`guards.test_command`, lint covers tracked + untracked-but-not-ignored
Python files (the lint line names the scope, `ruff: clean (N tracked
files)`), and the secrets lane widens from the index to every file in the
tree — `gitleaks detect --no-git` plus the whole-tree built-in cross-check,
the same scanners the Tier 1 judge step runs. The secrets line names the
scope it graded (`✓ secrets — clean (gitleaks + builtin cross-check; scope:
working-tree)`), so a credential committed to HEAD can no longer print
`clean` under a flag that advertises the whole tree. The mode note reads
`(test mode: full, whole tree)` so a whole-tree run is distinguishable from
a staged run, and the plain PASS header is only printed when the gates
actually ran. Test mode (which tests would run) and the graded scope are
different dimensions: a full test mode over the DEFAULT index scope names
the scope it graded — `(test mode: full, scope: staged (index))` — so an
index-scoped run can never read as a whole-tree claim next to `no staged
files` skips. `--staged-only` and a bare `gitreins guard` keep the
degraded-pass semantics above and grade the index; when the index is
non-empty, staged files are graded rather than the whole tree.

**Go projects are graded by the same rule.** On a repo with a `go.mod`, three
Go-native lanes replace the Python ones: `go_build` (`go build ./...`),
`go_lint` (golangci-lint, falling back to `go vet`) and `go_tests`
(`go test -count=1 -short ./...`). Their scope follows `--scope` and `--full`
exactly like the Python lanes: under `--full` they grade the whole tree —
tracked plus untracked-but-not-ignored `.go` files — so an uncompilable file
that was never staged still fails the run, and its compiler text is in the lane
output. A non-empty index of `.go` files keeps grading the staged set, which is
what the pre-commit hook grades. When the files you are worried about are
neither staged nor committed, `gitreins guard --scope working-tree` grades what
is on disk — the escape hatch when a bare `gitreins guard` reports a clean
index. A Go run in which no `.go` file was in scope is a DEGRADED pass —
`~ go_build — skipped (No Go files in scope)`, never `✓ go_build — ok` — and
exits 2 unless the repo sets `guards.allow_skips: true`. The reason names which
scope was empty: `No Go files staged` (the index) or `No Go files in scope`
(`working-tree` with no Go files). Use `gitreins guard --scope tree` to grade
every tracked Go file, including unchanged files; untracked Go files are
excluded and `--full` remains a test-selection flag rather than a file-scope
flag.


## Optional Auger spec-alignment guard (GR-154)

The pre-commit hook can call an external Auger checker over the Git index
without changing the existing guard behavior. The generated configuration is
disabled by default; leaving `spec_alignment.enabled: false` preserves the
legacy hook byte-for-byte and does not invoke a checker.

```yaml
spec_alignment:
  enabled: false
  command: "auger check-spec-alignment"  # command reads the staged diff on stdin
  endpoint: ""                            # alternative JSON POST endpoint
  spec_root: "specs"
  mode: "warn"                            # confirmed fail: warn or block
  missing_checker: "warn"                 # unavailable/invalid: warn or block
  timeout: 30                              # seconds
  protocol_version: "1"
  min_checker_version: "1.0.0"
```

The command form is invoked without a shell and receives
`--repo-root <absolute-repository-root>`, `--spec-root <absolute-spec-root>`,
`--protocol-version <value>`, and `--diff-stdin`; the exact staged binary diff
is sent on stdin. The endpoint form receives a JSON POST with `protocol`,
`version`, `repo_root`, `spec_root`, and `diff`. Auger must return one JSON
object with `protocol`, `version`, and `status` (`pass`, `warn`, or `fail`;
`block` remains accepted as a backwards-compatible alias for `fail`). The
configured protocol and minimum checker version are a compatibility handshake;
incompatible responses are treated as an invalid checker result. A process exit
without a parseable, compatible handshake and valid status does not infer a
verdict from the exit code.

Only staged content is sent. The adapter does not parse XML/specifications,
run an LLM, or write source, spec, board, or evidence files. Commands are
bounded and their process groups are joined on timeout. Checker output is
redacted before it is printed or persisted, including token, password,
authorization, and common API-key forms.

| Result | `mode: warn` | `mode: block` |
|--------|--------------|---------------|
| `pass` | exit 0 | exit 0 |
| `warn` | warning; exit 0 | warning; exit 0 |
| confirmed `fail` (or `block` alias) | warning; exit 0 | fail; exit 1 |

`mode` governs confirmed checker findings only. The compatibility-named
`missing_checker` setting is the explicit policy for every unavailable or
invalid checker outcome: a missing command, timeout, crash/unreachable checker,
unparseable output, incompatible handshake, or invalid status. Its default
`warn` records a warning (a missing command is shown as degraded/skipped) and
preserves exit 0; `block` fails the gate. This keeps infrastructure failures
separate from Auger's `pass`/`warn`/`fail` verdict vocabulary.

ch:trace row=GR-154 spec=docs/traceability-doctrine.md#2-the-marker wave=none:serial-rework test=tests/test_spec_alignment.py::test_enabled_pass_warn_and_confirmed_block doc=docs/cli-reference.md prompt=/tmp/gitreins-foreman-2026-10-31-GR154-rework-brief.txt evidence=none:gate-logs-remain-local witness=none:worker-no-hosted-ci verdict=none:foreman-runs-judge-after-merge commit=none:worker-commit-sha-is-reported-after-commit memory=none:foreman-managed

## 6. `gitreins judge`

Evaluate a task: runs Tier 1 guards, then the Tier 2 LLM judge
(unless skipped), and persists the verdict. With `--ephemeral` the criteria are
supplied inline and NOTHING is persisted — see
[ephemeral runs](#ephemeral-runs-judge---ephemeral).

```
gitreins judge <id> [--skip-tier2] [--async] [--status <job_id>] [--scope staged|working-tree] [--json]
gitreins judge [<id>] --ephemeral --title <title> --criterion <criterion> [--persist-verdict] [--skip-tier2] [--scope staged|working-tree] [--json]
gitreins judge rorca-run-42-US-001 --ephemeral --title "Story gate" --criterion "Acceptance criteria are satisfied" --json
```

| Option | Description |
|--------|-------------|
| `id` | Task ID (or job ID with `--status`). Optional with `--ephemeral`, where the task exists only for this invocation |
| `--skip-tier2` | Skip Tier 2 LLM evaluation; Tier 1 guards only |
| `--ephemeral` | Evaluate inline `--title`/`--criterion` values and persist nothing (EVID-003) |
| `--title <title>` | Ephemeral task title (required with `--ephemeral`) |
| `--criterion <text>` | Ephemeral criterion — repeatable, one flag per criterion (required with `--ephemeral`) |
| `--persist-verdict` | With `--ephemeral`: also write the merge-gate verdict document `.gitreins/verdicts/verdict.json` in the graded tree, so a judge-gated `worktree merge` can find it. Still no history entry, task store or branch commit (DF-GITREINS-POC-48) |
| `--async` | Dispatch evaluation as a detached background job; returns a job ID. Refuses with exit 1 when no LLM credential is resolvable — no worker is spawned and no job record is created (DF-GITREINS-POC-78) |
| `--status <job_id>` | Show status/result of a background job (id = job id, not task id) |
| `--scope staged\|working-tree` | Change set the Tier 1 guards grade — same semantics as `gitreins guard --scope` (default `staged`) |
| `--json` | Emit one bounded, redacted [evidence v1](evidence-contract-v1.md) JSON document on stdout: the subject (task id/title/ephemeral), one check per Tier 2 criterion plus the Tier 1 stage evidence, and `metadata.historyPersisted` |

`--json` captures the evaluator's and the persister's stdout narration, so the
document is the ONLY thing on stdout (a FAIL verdict echoes that narration on
stderr). The verdict is still persisted and the exit code is `0` for a passing
result, `1` for a non-passing one. The single-flight guard that points a second
synchronous run at an in-flight job is skipped in JSON mode: the caller asked
for a document for this run.

### Ephemeral runs (`judge --ephemeral`)

A per-story execution gate has to grade a task that exists NOWHERE: no task
store entry, no verdict history, nothing to undo afterwards. `--ephemeral`
builds the task in memory from `--title` and the repeated `--criterion` values
and leaves the repository exactly as it found it:

- no `TaskManager`, so `.gitreins/tasks.yaml` is never opened — a corrupt or
  absent store cannot fail the gate, and a run cannot create one;
- no `VerdictPersister` and no `.gitreins/history` entry, so nothing is
  attributed to a task that does not exist;
- no commit on the `gitreins` branch, no branch create/switch, no stash;
- no tier-1 guard run log and no `.gitreins/usage.jsonl` line either: both are
  files INSIDE the judged tree (`persist_log`/`persist_telemetry` off), and a
  gate that may not mutate the repository may not leave them behind.

An explicit `id` (as in the third example above) is used verbatim as the
document's `subject.taskId`; without one the id is `ephemeral:<slug-of-title>`.
`--ephemeral` requires a non-empty `--title` and at least one non-empty
`--criterion` (a gate with no criteria would pass vacuously), and it cannot be
combined with `--async`/`--status`/`--run-job` — those modes read and write the
task/job stores an ephemeral run deliberately has no part in. Both are usage
errors: exit `2`, like a missing `id` without `--ephemeral`.

**`--persist-verdict` (DF-GITREINS-POC-48)** is the one opt-in exception to "no
artifacts", because an ephemeral verdict used to be able to satisfy nothing: a
judge-gated `worktree merge` needs a verdict that mentions the lane's exact
worktree, branch and commit, and a run that writes nothing can never produce
one. The flag writes exactly one file —
`.gitreins/verdicts/verdict.json` in the graded tree, a runtime artifact (the
installer's `.gitignore` covers it and the merge gate exempts it from
cleanliness) — carrying the same payload `gitreins judge` persists
(`engine.persist.build_verdict_data`: `task_id`, `passed`, `worktree`, `branch`,
`commit`, `stages`). It is deliberately NOT history: nothing lands in
`.gitreins/history`, no commit is made on the `gitreins` branch, a re-run
overwrites the document, and the gate still refuses a PASS whose Tier 1 carries
skipped checks. The flag requires `--ephemeral` (a sync run already writes
durable history) and its path is printed on stderr, so `--json` stdout still
holds exactly one document.

Operator-configured pipeline commands still run as configured (see
[the evidence contract](evidence-contract-v1.md)), and so does tooling the
graded toolchain itself runs — a linter's own cache directory is written by the
linter, exactly as in a `gitreins guard` run.

**Exit codes (sync mode)**

| Code | Meaning |
|------|---------|
| 0 | Evaluation complete and the verdict PASSED (persisted) |
| 1 | Task not found, or the evaluation verdict FAILED |
| 2 | Usage error: a missing `id` without `--ephemeral`, `--ephemeral` without `--title`/`--criterion`, or `--ephemeral` combined with `--async`/`--status` |

Sync `judge` propagates the verdict to the shell (DF-GITREINS-POC-16): a FAIL
verdict exits 1, matching `gitreins guard` on the same tree, so a red gate can
never be read as success by a script. Tier 1 grades the same check set the
guard grades — see [the Tier 1 / guard parity contract](evaluator-loop.md#tier-1--guard-parity-contract-df-gitreins-poc-16)
— and a tier1 narrower than the guard gate (nothing detectable) is marked
degraded in `verdict.json` and warned about on the CLI. An ephemeral run keeps
the same exit codes and, without `--json`, the same summary on stdout, plus a
line on stderr saying that nothing was written.

**Exit codes (`--status` mode)**

| Code | Meaning |
|------|---------|
| 0 | Job complete (result printed) |
| 1 | Job errored, or job not found |
| 2 | Job still running (poll again later) |

## 6. `gitreins commit`

Run Tier 1 guards, then commit with the given message. If the guards
fail, the commit is aborted.

```
gitreins commit <message> [--skip-tier2] [--allow-in-progress]
```

| Argument/Option | Description |
|-----------------|-------------|
| `message` | Commit message (required, positional) |
| `--skip-tier2` | Skip any Tier 2 processing; Tier 1 guards only |
| `--allow-in-progress` | Allow committing while tasks are in_progress (prints a warning) |

**In-progress block.** `commit` refuses to run while any task is
`in_progress`: it names the offending task ids and exits 1, because
`task.complete` runs the quality judge against the committed state — a
commit made in the middle of a task would be judged as its result.
Complete the tasks (`gitreins task complete <id>`) or delete them
(`gitreins task delete <id>`) and retry. `--allow-in-progress` overrides
the block: the commit proceeds and a `WARNING` naming the still
`in_progress` task ids is printed to stderr. Use it only for commits that
are deliberately not a task's deliverable.

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Guards passed and commit created |
| 1 | Tier 1 guards FAILED, or tasks are `in_progress` without `--allow-in-progress` — nothing committed |

## 7. `gitreins commit-audit`

Validate a commit message against the staged diff (used by the
commit-msg hook). Reads the message from the argument, or falls back
to `.git/COMMIT_EDITMSG` when omitted.

```
gitreins commit-audit [--review-profile <profile>] [--review-effort <key=value> ...] [message]
```

| Argument | Description |
|----------|-------------|
| `message` | Commit message; omitted → read from `COMMIT_EDITMSG` |

| Option | Values | Description |
|--------|--------|-------------|
| `--review-profile` | `quick`, `standard`, `deep` (default `standard`) | Review policy preset: `quick` (single-pass triage, critical-only), `standard` (findings + fix estimates), `deep` (multi-pass: findings, estimates, remediation brief). Overrides the repo-config profile |
| `--review-effort` | `key=value`, repeatable (e.g. `--review-effort max_llm_calls=4 --review-effort time_budget_s=240`) | Per-invocation effort override. Budget keys: `max_passes`, `max_llm_calls`, `max_tokens`, `time_budget_s`, `max_tool_calls` |

**Precedence** (highest first): the CLI flags override the repo config
(`review_profile` / `review_effort` in the merged `commit_audit` section of
`.gitreins/config.yaml` — `defaults.commit_audit` and a top-level
`commit_audit` block merged, top-level keys winning), which overrides the
built-in profile default. Profiles, effort levels and their pass contracts
are documented in [docs/review-profiles.md](review-profiles.md).

**The audit only runs for a pipeline stage of type `commit_audit` that is
armed for the `commit-msg` trigger.** `gitreins install` and `gitreins init`
write no such stage, so on a fresh repo the command prints a named skip and
exits 0:

```
commit audit: no pipeline stage with type commit_audit for trigger commit-msg — audit NOT run
```

To audit, declare the stage:

```yaml
pipeline:
  stages:
    - id: commit_audit
      type: commit_audit
      on: [commit-msg]
      mode: block          # warn (default) | block | suggest
```

**`mode` precedence** (highest first) — the stage's own `mode`, then
`defaults.commit_audit.mode`, then a top-level `commit_audit.mode` (the legacy
placement, still honored), then `warn`:

| Placement | Effective when |
|-----------|----------------|
| `pipeline.stages[].mode` | the stage is the one running — most specific, wins over everything |
| `defaults.commit_audit.mode` | no stage-level `mode` |
| `commit_audit.mode` (top level) | neither of the above is set (legacy, kept for compatibility) |
| unset | `warn` |

Only `block` makes the command exit 1; `warn` and `suggest` report and exit 0.
A value outside `warn`/`block`/`suggest` is ignored at that level and
resolution continues to the next one.

The audit is also skipped (exit 0) when a `gitreins.skip-tier2` trailer is
present in the message.

**Audit knobs** — read from `.gitreins/config.yaml` only: the merged
`commit_audit` section (a merge of `defaults.commit_audit` and top-level
`commit_audit`, top-level keys winning — the same sources as `mode` above).
One knob IS also read from the pipeline stage definition: `enabled` (a
stage-level boolean wins over the config placements). The rest are not
read from the stage; a knob written there is dead config:

```yaml
# .gitreins/config.yaml
commit_audit:
  enabled: false
  review_mode: review
  review_score_threshold: 8.0
```

| Key | Type | Default | Effect |
|-----|------|---------|--------|
| `enabled` | bool | `true` | `false` = the audit step reports a named skip and calls no LLM; the commit is not failed. Placement precedence: the stage's own `enabled` → the merged `commit_audit` section → `true`. YAML string forms (`"false"`, `"no"`, `"0"`) are normalized; an unrecognized value is treated as unset (default `true`) |
| `strictness` | string | `"standard"` | Prompt-instruction set for message checking: `"lenient"`, `"standard"`, or `"strict"` (an unknown value falls back to standard wording) |
| `max_iterations` | int | `3` | LLM exploration rounds before the audit reports exhaustion (`0` = no tools, single call) |
| `suggest_message` | bool | `true` | On a rejected message, attach a suggested replacement |
| `review_mode` | string | `"message"` | `"message"` audits the commit message; `"review"` runs a single-call code review of the diff; `"agent"` runs the review with tool access over multiple turns |
| `review_checks` | map | `null` | Which review categories are active. Unset → the auditor's built-in default: `bugs: true`, `security: true`, `anti_patterns: true`, `style: false`, `performance: false` |
| `review_severity` | string | `"standard"` | Review reporting floor: `"critical-only"`, `"standard"` (medium+), or `"all"`; an unknown value falls back to standard |
| `review_suggest_fix` | bool | `true` | Include actionable fix suggestions for every review issue |
| `review_score_threshold` | float | `8.0` | GR-066 scoring: an issue's effective score (`score × review_score_offset`) at or above this is marked BLOCK (at ≥ 75% of it, WARN) |
| `review_score_offset` | float | `1.0` | GR-066 multiplier applied to each issue's raw score before comparison against the threshold |

`mode: block` still decides the exit code: a review issue only blocks when its
effective score reaches `review_score_threshold` **and** `mode` is `block`.

### Deterministic floor and limits

Before the LLM is called, message mode applies a conservative deterministic
floor to conventional-commit prefixes and file paths. An unambiguous mismatch
such as `feat:` (or another code-change prefix) over a docs-only staged diff is
rejected immediately; `docs:` over docs-only changes is allowed to continue to
LLM review. Mixed or unknown paths are intentionally not classified by this
floor and retain the existing LLM behavior.

This is best-effort even with `mode: block`: it guarantees rejection only for
contradictions recognized by the deterministic floor. Residual LLM review is
nondeterministic, so a message outside that floor can still be accepted or
rejected differently across runs. However, if the LLM audit is unavailable (for
example, credentials are missing or rejected), `mode: block` fails closed with
exit 1 and reports `BLOCK-UNVERIFIED`; `warn` and `suggest` retain fail-open
behavior. The deterministic floor runs before the LLM and remains credential-free.
`mode: block` is not a guarantee that every misleading message will be caught.

For a repeatable five-run smoke check, use a scratch repository and stage either
an edited README or a newly planted documentation file. Both commands must
return exit 1 and report `documentation-only` every time; no LLM credential is
needed because the deterministic floor runs first:

```bash
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
setup_case() {
  git -C "$scratch" init -q
  git -C "$scratch" config user.email test@example.invalid
  git -C "$scratch" config user.name test
  mkdir -p "$scratch/.gitreins" "$scratch/docs"
  cat > "$scratch/.gitreins/config.yaml" <<'YAML'
pipeline:
  stages:
    - {id: commit_audit, type: commit_audit, on: [commit-msg], mode: block}
YAML
}

setup_case
printf 'baseline\n' > "$scratch/README.md"
git -C "$scratch" add README.md && git -C "$scratch" commit -qm baseline
printf 'changed\n' > "$scratch/README.md"
git -C "$scratch" add README.md
for run in 1 2 3 4 5; do
  output=$(cd "$scratch" && gitreins commit-audit 'feat: rewrite guard engine in Rust with new parser' 2>&1)
  status=$?
  if [ "$status" -ne 1 ] || ! grep -q 'documentation-only' <<<"$output"; then
    echo "README case failed on run $run" >&2
    exit 1
  fi
done

# Planted-file case: a new docs file is also unambiguously documentation-only.
git -C "$scratch" reset -q
printf 'new documentation\n' > "$scratch/docs/planted.md"
git -C "$scratch" add docs/planted.md
for run in 1 2 3 4 5; do
  output=$(cd "$scratch" && gitreins commit-audit 'feat: rewrite guard engine in Rust with new parser' 2>&1)
  status=$?
  if [ "$status" -ne 1 ] || ! grep -q 'documentation-only' <<<"$output"; then
    echo "planted-file case failed on run $run" >&2
    exit 1
  fi
done
```

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Message OK, audit skipped (including "no armed stage"), or no message to audit |
| 1 | Commit message rejected by the audit stage (`mode: block` only) |

## 8. `gitreins mcp-server`

Run the MCP stdio server. No flags required; configuration is via
environment variables:

> The module form `python -m gitreins_mcp.server` accepts `--workdir PATH`
> (`-w PATH`), and keeps the older positional form `… /path/to/repo`; an
> unknown option prints a usage line to stderr and exits 1. See
> [docs/mcp-api.md](mcp-api.md#invocation).

| Env var | Default | Description |
|---------|---------|-------------|
| `GITREINS_LLM_API_KEY` | none | API key for the LLM provider |
| `GITREINS_LLM_BASE_URL` | `https://api.deepseek.com/v1` | Base URL of the LLM API |
| `GITREINS_LLM_MODEL` | `deepseek-v4-flash` | Model name |
| `GITREINS_LLM_PROVIDER` | auto-detect | Force the wire protocol: `openai` or `anthropic` |
| `GITREINS_LLM_REASONING` | `disabled` | DeepSeek thinking mode: `enabled` or `disabled` |
| `GITREINS_LLM_TIMEOUT` | `120` | Per-attempt request timeout, in seconds |
| `GITREINS_ANTHROPIC_VERSION` | `2023-06-01` | `anthropic-version` header (Anthropic path only) |
| `GITREINS_ALLOW_AMBIENT_KEYS` | unset | Opt-in: when set non-empty and `GITREINS_LLM_API_KEY` is unset, fall back to ambient provider keys (`NEURALWATT_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`) |

Accepted values, precedence, and how the MCP `configure` tool interacts with
these controls: [LLM Runtime Environment](#llm-runtime-environment).

Evaluator cap overrides (`GITREINS_MAX_INPUT_TOKENS`, `GITREINS_MAX_OUTPUT_TOKENS`
and the iteration/time twins) are documented in
[docs/evaluator-loop.md](evaluator-loop.md#environment-variables) — they beat
config-defined caps for that layer.

The MCP tool `mcp_gitreins_configure` can hot-reload the LLM config at
runtime. Exits **0** on clean shutdown (stdin EOF); **1** on fatal errors.

On startup the server writes one acknowledgement line to **stderr** (stdout is
protocol-pure), naming its identity and the workdir it resolved — raw output,
not an invocation:

    gitreins MCP server <version> — stdio, protocol 2025-11-25 (negotiated per client request), 15 tools, workdir=/path/to/repo

The protocol named there is the newest revision the server implements — the same
one it answers with when a client asks for a revision it does not implement.
`initialize` echoes a supported request (`2025-11-25`, `2025-06-18`, `2025-03-26`,
`2024-11-05`) and logs the mismatch on stderr otherwise; the current spec revision
(`2026-07-28`) removed the `initialize` handshake this server speaks, so it is not
advertised. See `docs/mcp-api.md` for the negotiation rules and a copy-pasteable
raw JSON-RPC client.

`<version>` is the installed release — the same value `gitreins --version`
prints and the same value the `initialize` result reports in
`serverInfo.version`. A named exit line follows on stdin EOF
(`gitreins MCP server <version> — stdin closed (EOF), exiting 0`). The module
form answers the version without opening the transport:
`python -m gitreins_mcp.server --version`. See `docs/mcp-api.md` for a
copy-pasteable raw JSON-RPC client.

## 9. `gitreins security-scan`

Run the Antares CVE localization scanner (opt-in) over staged files or
a directory.

```
gitreins security-scan [-d <dir>] [--output text|json] [--force-ml]
```

| Option | Description |
|--------|-------------|
| `-d`, `--directory <dir>` | Scan a directory recursively instead of staged files |
| `--output <fmt>` | Output format: `text` (default) or `json` |
| `--force-ml` | Require ML inference (fails if `huggingface_hub`/`transformers` missing) |

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | Scan clean — no findings **in the mode that ran** |
| 1 | Findings reported (or scan failed) |
| 2 | Required ML dependencies missing (with `--force-ml`) |

The exit code does **not** distinguish the mode (REVIEW-GITREINS-021): in
heuristic mode `0` means "no keyword matched", not "no vulnerabilities", so a
CI gate that keys on the exit code alone is reading a weaker claim than it
thinks. The mode is rendered on the result line (`text`) and on stderr
(`json`, which keeps stdout a bare list). Pass `--force-ml` when the exit code
itself has to gate.

**Limitations** — ML inference runs only when the `huggingface_hub` +
`transformers` (+ `torch`) stack is installed. Without it the scanner falls
back to a 7-keyword substring heuristic (`CVE`, `vulnerability`, `injection`,
`exploit`, `unsafe`, `deserialization`, `hardcoded`), so a file with a real
command injection but none of those keywords scans clean, while a comment
merely mentioning a keyword is reported. Findings from the fallback carry the
`CVE-SIMULATED` id with `conf=0.00`, and text output carries an explicit
`[heuristic mode (no ML stack installed) — keyword fallback, NOT a full scan]`
suffix on the result line itself — `Antares: clean — no findings in <target>
[heuristic mode …]` — rather than a separate line above it, so "clean" can never
be read without the mode next to it. In `--output json` the same line goes to
stderr and stdout stays a bare list. Use `--force-ml` to require real ML
inference (exit 2 instead of falling back).

## 10. `gitreins setup-tools`

Show available static analysis tools for the detected language and
print install instructions for missing ones.

```
gitreins setup-tools
```

No options. Exits **0** when all tracked tools for the detected
language are installed; **1** when tools are missing (and lists the
install instructions).

## 11. `gitreins report`

Show recent verdict history.

```
gitreins report [-n <count>] [--interactive] [--json]
```

| Option | Description |
|--------|-------------|
| `-n <count>` | Number of recent verdicts to show (default 10) |
| `-i`, `--interactive` | Interactive TUI mode (requires `textual`; falls back to text) |
| `--json` | Emit one bounded, redacted [evidence v1](evidence-contract-v1.md) JSON document on stdout: `scope: history`, `passed: null` (history holds no single verdict), one check per recent verdict, and `metadata.storage` from the persister |

A short QA-run block is printed after the verdict history when the QA ledger
has rows (see section 13); with no recorded QA runs the output is unchanged.
The QA block is a human surface and stays out of the `--json` path.

Resolution-gate records (`kind: "resolution"` — see sections 15/16) share the
same store and are listed in their own `Resolution gate (N)` section, never
counted in the `Recent`/`Pass`/`Fail` rollup: a resolution band is not a
passed or failed judgment. With no such records the output is unchanged.

Exit **0** on success. `report --json` exits `0` whenever it emitted a document,
including for an empty history (`checks: []`, `outcome: unknown`), so a consumer
distinguishes "no verdicts yet" from a failure by the document, not the code.

## 12. `gitreins worktree`

Worktree lifecycle and disposable verification commands. Task worktrees are
branch-backed; disposable worktrees are detached and live under a separate
`.disposable` directory.

| Subcommand | Purpose |
|---|---|
| `doctor` | Validate the shared canonical registry resolution before trusting it |
| `list` | List registered task worktrees (task, branch, state, phase, age, cap) |
| `fleet <manifest>` | Run explicit task lanes concurrently in isolated worktrees (JSON/YAML manifest; `--merge` applies successful lanes) |
| `fresh` | Run one command in a fresh detached worktree |
| `repro` | Run a command repeatedly in fresh detached worktrees (flakiness measurement) |
| `dogfood` | Exercise `init`, task, `guard`, and `judge` in a throwaway tree |
| `clean` | Reap merged worktrees immediately; stale/orphan only with confirmation |
| `merge <id>` | Judge-gated fast-forward merge of a task worktree into canonical main |

Task worktrees themselves are created with `gitreins task worktree <id>`
(idempotent: an existing tree for the task is reused).

### `worktree doctor`

```bash
gitreins worktree doctor
```

Prints and validates the shared canonical board resolution for the checkout
you invoked it from: the worktree root, the git common dir, the canonical main
checkout, the canonical board path (with whether the board actually exists),
and whether the ignored local worktree board copy is present. Exit **0** means
the resolution is valid; exit **1** means it is not (`worktree doctor: invalid`
with the reason on stderr). An absent `.coding-hermes/board/` is not an error —
it is a Hermes fleet artifact that `install`/`init` never create, so `doctor`
reports `board absent` and says so explicitly.

### `worktree list`

```bash
gitreins worktree list
```

Lists every registered task worktree (task id, branch, state, phase, age, cap)
and prints the configured fleet cap. Read-only, no options; exit **0** even
when nothing is registered (`No worktrees registered.`).

### `worktree fleet`

```bash
gitreins worktree fleet <manifest> [--max-concurrent-worktrees <n>] [--tick <id>]
  [--merge] [--force-merge --actor <identity>]
```

Runs the explicit lanes in a JSON/YAML manifest (a `lanes` list) concurrently
in isolated worktrees and prints the tick report as JSON.

| Option | Description |
|--------|-------------|
| `--max-concurrent-worktrees <n>` | Override the configured fleet cap for this run (positive integer) |
| `--tick <id>` | Optional tick/job id recorded with the run |
| `--merge` | Apply successful lanes serially after execution |
| `--force-merge` | Bypass verdict gates when used with `--merge` |
| `--actor <identity>` | Identity required by `--force-merge` |

Each lane may carry optional `guard` and `judge` argv arrays, run in the lane's
own tree after `command`. A lane's judge phase can name the lane's task id
(`"judge": ["gitreins", "judge", "API-1"]`): the fleet copies that task from the
canonical checkout into the lane's store before the phase runs, because
`.gitreins/tasks.yaml` is per-checkout and untracked, so a fresh worktree starts
empty (DF-GITREINS-POC-48). A lane that must not write task or verdict state can
judge with `judge --ephemeral --persist-verdict` instead: no history, but the
one document the merge gate reads.

`--merge` applies each completed lane in priority/task-id order under the
inter-process merge lock, and only when a PASS verdict exists for the lane's
exact worktree, branch and commit — a verdict whose Tier 1 carries skipped
checks is held back, not merged. Every lane that did NOT merge is named in
`merge_errors` with its reason, including a lane that failed its own phases (its
`error` says which phase failed and why), so a tick report never shows a lane
that silently went missing.

Exit **0** prints the report; exit **1** means the manifest or a lane failed
validation (`worktree fleet: failed` with the error on stderr).

### `worktree fresh`

```bash
gitreins worktree fresh --cmd "<shell command>" [--json <path>] [--keep]
  [--timeout <seconds>]
```

Runs the command with `sh -c` in one clean tree. Exit 0 means the command
passed; a nonzero command exit is propagated unchanged; exit 2 means GitReins
could not create/reap the tree or write evidence. `--keep` retains the tree
and `--json` writes a machine-readable run record. The outcome is also appended
to the QA ledger (`gitreins qa list`), so a QA verdict outlives the reaped
tree.

Performance envelope, measured with hyperfine (10 runs, warm cache, this
host, toy repo with 1 test): one `worktree fresh` run of
`pytest test_flaky.py -q` takes 0.3505s +/- 0.0127 vs 0.0800s +/- 0.0121 for
running pytest directly in an existing checkout — ~4.4x per-run
overhead (tree creation + reaping + env). There is no cold-cache cliff on
this host (fresh run 1 0.61s settles to run 4 0.57s, no warm-up anomaly);
cold-cache (dropped page cache) numbers were not measured because dropping
caches needs root, so this envelope is warm-cache only, stated as such.

### `worktree repro`

```bash
gitreins worktree repro --cmd "<shell command>" -k <N>
  [--concurrency <C>] [--timeout <seconds>] [--keep-failures] [--json <path>]
```

Runs N copies from the same captured `HEAD`. Concurrency defaults to
`worktree_fleet.max_concurrent_worktrees`. Exit 0 means all passed, exit 1
means one or more command failures, and exit 2 means infrastructure failure.
The JSON record has this shape:

```json
{"command":"<cmd>","k":3,"concurrency":2,"head":"<sha>",
 "passes":3,"failures":0,"pass_rate":1.0,
 "runs":[{"index":1,"exit_code":0,"duration_s":0.1,
           "tree":"<path>","kept":false}],
 "started_at":0.0,"finished_at":0.0}
```

`--keep-failures` keeps failed trees only; successful trees are always reaped.

Performance envelope, measured with hyperfine (10 runs, warm cache, this
host, toy repo with 1 test): `worktree repro -k 10 --concurrency 3` finishes
in 1.258s +/- 0.116 wall, while 10 sequential raw pytest runs of the same
command take ~2.18s — at k=10 the harness is FASTER than raw sequential
runs despite the ~4.4x per-run overhead, because fresh trees run concurrently.
That crossover is the sizing rule of thumb: for small k (roughly k <= 3), a
bare loop of raw runs is cheaper unless you need the hermetic fresh tree or
the recorded pass rate; for larger k, raise `--concurrency`. Internally the
k runs are distributed over a thread pool of `min(--concurrency, k)` workers,
each running one full fresh cycle (tree creation + command + reap), so the
wall is roughly `ceil(k / C)` cycles: set C near your CPU core count when the
command is light, and lower (or leave the default cap) when the command
itself is multithreaded and already saturates the cores. The numbers above
are warm-cache only (cold-cache drop needs root to measure), stated as such.

### `worktree dogfood`

```bash
gitreins worktree dogfood [--keep] [--skip-judge]
  [--test-command "<cmd>"] [--timeout <seconds>] [--json <path>]
```

Runs `init`, task creation/start, `guard`, and the Tier 2 judge flow in a
throwaway checkout. `--skip-judge` skips Tier 2 deterministically. If no LLM
key is configured, the judge is recorded as skipped rather than passed.
`--test-command` overrides only the guard test command inside the tree. Exit
0 means executed steps passed or judge was skipped, exit 1 means a step
failed, and exit 2 means GitReins infrastructure failed. Evidence contains
`steps`, a `judge` object, timestamps, the tree path, and keep status.

Performance envelope, measured with the same hyperfine method as
`worktree fresh` (10 runs, warm cache, this host, toy repo with 1 test):
dogfood runs a single disposable tree, so it carries the same fresh-cycle
overhead (~4.4x the raw command at toy scale) on top of its scripted steps
(`init`, task creation, `guard`, and the Tier 2 judge). It takes no `-k`, so
k-scaling and the concurrency sweet spot are the `worktree repro`
envelope above. `--skip-judge` bounds the top end: with it, dogfood is
roughly one fresh cycle plus a guard run; without it, the judge is an LLM
network call whose latency varies with the model backend and is not part of
the local warm-cache envelope here. Warm-cache only (cold-cache drop needs
root to measure), stated as such.

### `worktree clean`

```bash
gitreins worktree clean [--confirm-stale-orphan]
```

Reaps merged and **failed** task worktrees immediately and finished
disposable runs, then reports what it kept. A failed lane is terminal (a fleet
re-run is expected to start from a fresh tree), so plain `clean` removes its
tree and branch like a merged one — *unless* the tree still holds uncommitted
files, which are kept and reported as the reason. Stale (>24h without a
heartbeat) and orphan trees are **reported and kept** unless you pass
`--confirm-stale-orphan`, which also removes them. Exit **0** whether or not
anything was reaped (it prints `Nothing to reap.`); exit **1** means the reap
itself failed (`worktree clean: failed`).

Every disposable registry entry is then reported per entry — reaped, forgotten
(its tree directory no longer exists), or **kept** with its status and the
reason it survived:

```text
Reaped 3 disposable run(s): run-a, run-b, run-c
  interrupted run(s) reaped: run-c
Forgot 1 disposable run(s) whose tree was already gone: run-d
Kept 1 disposable run(s):
  run-e [running] — run is still active (pid 4242)
```

Statuses are `running`, `kept`, and `kept-failure` (a retained failure tree,
with `exit_code`); a `running` entry whose process is gone is an interrupted
run and is reaped. See [disposable-verification.md](disposable-verification.md)
for the registry contract.

### `worktree merge`

```bash
gitreins worktree merge <id> [--force --actor <identity>] [--reason <text>]
```

Judge-gated fast-forward merge of a task worktree into canonical main, then
reaps the tree.

| Option | Description |
|--------|-------------|
| `--force` | Bypass only the verdict gate; all Git safety checks still apply |
| `--actor <identity>` | Required identity recorded when `--force` bypasses the verdict gate |
| `--reason <text>` | Reason recorded for a `--force` override |

Exit **0** merges and prints the destination commit; exit **1** means the merge
was refused (`worktree merge: refused` with the reason on stderr).

## 13. `gitreins qa`

QA run ledger — the record of what QA runs actually did. `worktree fresh`,
`worktree repro`, and `worktree dogfood` append their own outcome, and
`gitreins qa record` accepts a run produced outside the harness (a fleet QA
lane, a bunker battery), so QA verdicts land in the harness record instead of
only in stdout and the gitignored disposable registry.

```
gitreins qa list [-n <count>] [--json]
gitreins qa record [--project <name>] [--kind <kind>] [--verdict PASS|FAIL|UNKNOWN]
  [--exit-code <code>] [--cell <name>=<status> ...] [--finding <id>:<title> ...]
  [--evidence <path>] [--note <text>] [--agent <id>] [--server <name>]
  [--commit <sha>] [--ts <iso>] [--status <word>]
```

### `qa list`

| Option | Description |
|--------|-------------|
| `-n <count>` | Number of recent runs to show (default 20) |
| `--json` | Emit the ledger rows as JSON |

Read-only. Exit **0** on success; an unknown option is an argparse usage error
and exits **2**.

### `qa record`

```bash
gitreins qa record [--project <name>] [--kind <kind>] [--verdict PASS|FAIL]
  [--exit-code <code>] [--cell <name>=<status> ...] [--finding <id>:<title> ...]
  [--evidence <path>] [--note <text>] [--agent <id>] [--server <name>]
  [--commit <sha>] [--ts <iso>] [--status <word>]
```

Records one row. `--project` defaults to the repository directory name,
`--kind` to `lane`, `--verdict`/`--exit-code` to a passing verdict when
neither is given (with no `--verdict`, `--exit-code` or `--status` at all, the
row records verdict `PASS` / status `pass` — an explicit `--verdict UNKNOWN`
marks a genuinely undecided run), and `--commit` to the repository's `HEAD`.
`--cell` and `--finding` are repeatable. Status defaults to `pass`/`fail`
derived from the verdict.

A non-empty `--evidence` path that does not exist on disk is accepted but
stamped on the row as `evidence_missing: true`, with a
`qa record: evidence path not found: <path>` warning on stderr — the run is
kept, but the ledger never silently points at nothing.

Exit **0** on success, **2** when `--cell` is not `NAME=STATUS`
(`qa record: --cell expects NAME=STATUS (got '<value>')` on stderr), and
**1** when the row could not be recorded (an unreadable or unwritable ledger,
or `qa_ledger.enabled: false`). Cell validation belongs to `record`: `list`
takes no cell flag.

A row carries the fleet QA-ledger keys — `ts`, `project`, `status`, `cells`,
`findings`, `evidence`, `note` — plus harness extras: `kind`, `verdict`,
`run_id`, `exit_code`, `commit`, `harness_version`, `detail` (and
`evidence_missing: true` when the `--evidence` path was missing). The
`project` key defaults to the repository directory name AT RECORD TIME, so
renaming the repo directory splits one ledger across two project identities
(e.g. `gitreins-poc` rows before a rename to `gitreins`, and `gitreins` rows
after) — an identity fork, not a functional defect. A process
that already reads the fleet schema can therefore read a harness-written
ledger.

Ledger location, first match wins:

1. `GITREINS_QA_LEDGER` — a file path, or a directory (existing, or ending with
   a separator) that receives `qa-ledger.jsonl`. Point it at a fleet ledger to
   append there.
2. `qa_ledger.path` in `.gitreins/config.yaml` (relative paths resolve against
   the repo root).
3. `<repo>/.gitreins/qa-ledger.jsonl`.

```yaml
qa_ledger:
  enabled: true
  path: ".gitreins/qa-ledger.jsonl"
  max_entries: 1000
```

`qa_ledger.enabled: false` stops recording — the QA run still succeeds and
prints `qa ledger: <kind> run not recorded (qa_ledger.enabled is false)` on
stderr. `qa_ledger.max_entries` (default 1000) keeps the newest rows; when a
record evicts older rows it announces
`qa ledger: rotation evicted N row(s) (max_entries=...)` on stderr, so an
append-only ledger never shrinks silently (stdout is unchanged). A ledger
write failure never fails the QA run it records; it is reported on stderr
instead. `gitreins report` prints a short QA block after the task verdict
history.

## 14. `gitreins serve`

Live judgment browser — a local web server that renders the verdict history
(the same `.gitreins/history/<date>/<hash>/verdict.json` directories and the
`gitreins` branch fallback that `report` reads). Ctrl-C stops it. Design
review, API contract, data sources and the security decision live in
[judgment-viewer.md](judgment-viewer.md).

```
gitreins serve [--repo <path>] [--port <port>] [--host <host>] [--project <name>] [--open]
```

| Option | Description |
|--------|-------------|
| `--repo` | Browse another checkout's judgment history by path (default: the repository you run from). A path inside a checkout resolves to that work tree's root; a path that is not a directory exits 2 |
| `--port` | Port to bind (default `8616`; `0` binds an ephemeral port and prints it) |
| `--host` | Bind address (default `127.0.0.1` — local-only unless you change it; a non-loopback host warns that the data is served without authentication) |
| `--project` | Scheduler project name for the tick ledger (e.g. `gitreins`) |
| `--open` | Open the browser automatically |

The server is read-only and re-reads the repository on every request, so a
refresh shows new judgments. A static variant for publishing history without a
server is `scripts/judgment_viewer.py`.

## 15. `gitreins resolve`

Resolve a question against the repository's code using the Jev resolution gate
(JEVRES-001, `engine/resolution.py`; spec `docs/jev-resolution-gate.md`). The gate
traces the question to seed files with Hilo, assembles a bundle inside a measured
token budget, asks the Jev decisions model once for a calibrated probability that the
evidence resolves the question, and bands the answer in code.

```
gitreins resolve "<question>" [--budget N] [--json]
```

| Option | Description |
|--------|-------------|
| `<question>` | The question to resolve, quoted (e.g. "Does engine/evidence_bounds.py truncate text?") |
| `--budget N` | Max bundle tokens (default: the engine's measured 28,000-token ceiling) |
| `--json` | Emit the full verdict object as JSON for scripting |

Human output names the verdict band, the probability, `missing_kind` (what is absent
when the answer is UNRESOLVED) and the bundle manifest — every file that was sent as
evidence, with its provenance, score and size. `--json` emits the same verdict object
the MCP `context.resolve` tool returns (see `docs/mcp-api.md`).

**Recorded.** A run that produced a real band is filed in `.gitreins/history` as a
resolution record — `kind: "resolution"`, `source: "cli"`, the band, probability and
question, and the full verdict object — written by the SAME shared helper the judge
verdicts use, so `gitreins report` lists it (section 11) and `gitreins serve` shows it
with no second store. One Jev call also appends one `step: "resolution"` row to
`.gitreins/usage.jsonl` carrying the token counts the response reported. An ABSTAIN
writes nothing — it is a non-event, not a verdict — and `history.enabled: false` means
no record and no usage line.

| Verdict | Meaning |
|---------|---------|
| `RESOLVED` | probability ≥ 0.85 — the evidence is sufficient |
| `REVIEW` | 0.50–0.85 — a human or the full judge looks |
| `UNRESOLVED` | probability < 0.50 — `missing_kind` names what to build |
| `ABSTAIN` | any failure: surface disabled by config (`surface-disabled`), no key, dead key, transport, exhausted budget, empty bundle — fail closed, with a named reason and a suggested fix |

The Jev call requires an OpenRouter key: `GITREINS_OPENROUTER_KEY` in the
environment or in a known `.env` file (`~/.hermes/.env`, `./.env`,
`~/.hermes/env-file`). Hilo must be installed for the bundle assembly.

**Enabling.** The surface ships disabled. With no `resolution.enabled.cli: true` in
`.gitreins/config.yaml` — a missing key, a `false` value and a wrong-typed block all read
as OFF — the command fails closed with `abstain_reason: surface-disabled`, exit 1, and
never reaches Hilo, the key ring or the network. Enabling is your explicit act, because the
bundle then leaves the host for OpenRouter → TypeSafe; `gitreins init` writes the block with
every surface disabled and never flips one for you. The complete block — all four surfaces,
`model`, `tokens_max`, `bands`, `egress_exclude` — is in
[docs/jev-resolution-gate.md](jev-resolution-gate.md) §9:

```bash
# with resolution.enabled.cli: true in .gitreins/config.yaml:
gitreins resolve "Does engine/evidence_bounds.py truncate text?"
```

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | RESOLVED or REVIEW |
| 1 | UNRESOLVED (low score) or ABSTAIN (named failure) |

UNRESOLVED and ABSTAIN are both exit 1 by design — a gate that failed must not read
as a gate that passed — and are distinguishable in `--json`: an UNRESOLVED verdict
carries a real `probability` with `abstain_reason: null`, while an ABSTAIN carries
`verdict: "ABSTAIN"`, a named `abstain_reason` (e.g. `surface-disabled` when nobody
enabled the surface, vs `no-credentials` vs `budget-exhausted` vs a dead key) and an
`abstain_action` suggesting the fix.

```
gitreins resolve "Does engine/evidence_bounds.py truncate text?" --json
```

## 16. `gitreins preflight`

The pre-dispatch premise check (JEVRES-003; spec `docs/jev-resolution-gate.md`
§4 row 1). Resolves a board row's premise against the repository's code with
the Jev resolution gate (JEVRES-001, `engine/resolution.py`) and maps the
verdict onto a DISPATCH DECISION with `engine/preflight.py` — so a foreman can
annotate work that is already done instead of spawning a worker for it.

```
gitreins preflight "<question>" [--surface <name>] [--json]
```

| Option | Description |
|--------|-------------|
| `<question>` | The row's premise to resolve, quoted (e.g. "Is JEVRES-003 already implemented?") |
| `--surface <name>` | The resolution surface whose enable flag (`resolution.enabled.<surface>`) gates this run — one of `cli`, `mcp`, `predispatch` (default), `judge_prescreen` |
| `--json` | Emit the full machine record as JSON (foremen consume this) |

| Verdict band | Decision | Meaning |
|--------------|----------|---------|
| `RESOLVED` (probability ≥ 0.85 **and** `evidence_quality` ≥ 3) | `skip-dispatch` | the evidence already resolves the row — annotate it, do NOT spawn a worker |
| `REVIEW` (0.50–0.85, **or** ≥ 0.85 with the evidence floor unmet) | `dispatch-with-note` | dispatch at the full probability, carrying `missing_kind` + probability into the worker brief |
| `UNRESOLVED` (probability < 0.50) | `dispatch` | nothing changes — `missing_kind` names what to build |
| `ABSTAIN` (any failure) | `dispatch` | **fail open, by design**: the reason is recorded, work proceeds |
| evidence floor (inside `RESOLVED`: rubric floor 3 + a provenance block at ≥ 0.80) | floor unmet ⇒ `REVIEW` | the 0.85 probability threshold alone is insufficient — see the evidence-floor paragraph below |

**The evidence floor (`MIN_RESOLVED_EVIDENCE_QUALITY = 3`).** A probability of
0.85 or more is not sufficient on its own: `RESOLVED` also requires the Jev
evidence rubric to reach its strongest position — `3`, "the exact path plus its
test" (0 = mentions only, 1 = adjacent code, 2 = the exact code path) — *and* a
non-empty bundle manifest with at least one block whose provenance is recognized
(`ast_exact` / `bounded-read`) scoring ≥ 0.80, with no clipping and no budget
exhaustion. Lexical overlap can push the probability high while the bundle only
mentions the premise, so a would-be `RESOLVED` that misses any of those
conditions is demoted to `REVIEW`: the decision stays `dispatch-with-note` at the
full probability, and the record names the cause in `demotion_reason` (e.g.
`evidence_quality 2 is below MIN_RESOLVED_EVIDENCE_QUALITY (3)`, or a provenance
failure when the rubric position was fine). The `reason` field repeats that cause
in one line — it never claims the evidence is merely partial when the real cause
is the floor.

The asymmetry with `gitreins resolve` is deliberate doctrine: the gate itself
fails CLOSED (an ABSTAIN is never read as a pass) because it guards a merge
decision; this policy consumes the same verdict as a DISPATCH signal, where
the dangerous failure is the opposite one — a dead key or a transport blip
must never be the reason work silently stops. Only a real RESOLVED probability
is ever allowed to skip a dispatch, and every record — including the skip —
carries the probability, `missing_kind` and the full verdict OBJECT (`verdict`)
— the same dict `gitreins resolve --json` prints
(`ResolutionVerdict.to_dict()`), never an escaped JSON string: no skip is
blind, and every row can be annotated with what the gate saw. The `--json`
record is exactly `{question, band, probability, missing_kind, decision,
reason, demotion_reason, abstain_reason, verdict}`.

| Field | Type | Meaning |
|-------|------|---------|
| `question` | string | the premise, as passed on the command line |
| `band` | string | `RESOLVED` / `REVIEW` / `UNRESOLVED` / `ABSTAIN` |
| `probability` | number or `null` | the gate's resolution probability — `null` on an ABSTAIN |
| `missing_kind` | string or `null` | what the evidence lacks (`none` / `implementation` / `test` / …) |
| `decision` | string | `skip-dispatch` / `dispatch-with-note` / `dispatch` |
| `reason` | string | the policy's one-line why for that decision; on a floor demotion it names the cause |
| `demotion_reason` | string or `null` | why a probability ≥ 0.85 was demoted to `REVIEW` — names `evidence_quality`, the observed score and `MIN_RESOLVED_EVIDENCE_QUALITY` (3), or the provenance/clipping/budget condition that actually failed; `null` when nothing was demoted |
| `abstain_reason` | string or `null` | why the gate abstained (`no-credentials`, `surface-disabled`, …); `null` for a real band |
| `verdict` | object | the full verdict — the SAME object `gitreins resolve --json` prints (`ResolutionVerdict.to_dict()`) |

An ABSTAIN is not a second record shape: no credentials, a dead transport and
the `surface-disabled` gate all return the same nine fields, with `probability`
`null`, `demotion_reason` `null` and the reason spelled out inside
`verdict.abstain_detail`, so a consumer keying on `.verdict` needs no ABSTAIN
branch of its own.

**`--surface`: the enable flags are per surface, and independent.** The four
surfaces (`cli`, `mcp`, `predispatch`, `judge_prescreen`) are switched on one by
one in `.gitreins/config.yaml`, and this command defaults to `predispatch`. A
repo that enables only `cli` — enough for `gitreins resolve` to answer — therefore
gets `ABSTAIN` / `abstain_reason: surface-disabled` from every `preflight` call:
nothing in the resolver is wrong, that surface was simply never turned on.
`--surface <name>` names the flag that gates this run, so such a repo can run the
same check on the surface it already enabled:

```bash
# resolution.enabled.cli: true, predispatch left off (this repo's own config):
gitreins preflight --surface cli "Is JEVRES-003 already implemented?"
```

`--surface` selects a gate, it never enables one: naming a surface that is also
false (or a name outside the four) is a usage error or another `surface-disabled`
ABSTAIN — never a silent fall-through to an enabled surface. The disabled record
says which: `verdict.abstain_detail` names the surface that did not run AND the
ones that ARE enabled, so "resolution is off" is never the only reading.

**Upgrading from 0.15.0.** Before DF-GITREINS-POC-37 this record nested the
verdict as an ESCAPED JSON STRING under `verdict_json`, so a script had to parse
it twice (`jq -r '.verdict_json | fromjson'`) while `resolve --json` printed the
object directly. That field is no longer emitted — one shape for one gate.
A script written against 0.15.0 reads `.verdict` instead (and `.verdict.manifest`
then works identically on `preflight --json` and `resolve --json`).

This is a signal, not a gate: a skip annotates a row, it is never the sole
authority for a merge or a commit (spec §6.5).

**Recorded.** A run that produced a real band is filed in `.gitreins/history` as a
resolution record with `source: "predispatch"` — the band, probability, question and
the full verdict object — through the same shared helper `gitreins resolve` uses, so a
skip-dispatch (no worker spawned) always leaves the audit trail that decision needs
(`gitreins report`, `gitreins serve`). The `source` is the surface that gated the run, so
`--surface cli` files `source: "cli"` — the enable flag that permitted the egress, named
honestly rather than hidden behind the command name. An ABSTAIN — including the
`surface-disabled` one described below — writes nothing: a disabled surface does not even
touch the store.

**Enabling.** `predispatch` ships disabled too — and its failure mode is the opposite one:
with `resolution.enabled.predispatch` absent or `false` the gate never runs and the record
is an ABSTAIN mapped to plain `dispatch` (fail open, above). Set
`resolution.enabled.predispatch: true` in `.gitreins/config.yaml` to run the real policy;
the complete block is in [docs/jev-resolution-gate.md](jev-resolution-gate.md) §9. If the
repo deliberately keeps this surface off, run the check on one it has enabled instead
(`--surface cli`, above) rather than enabling a surface whose calibration numbers are not
in yet. Do not enable it to "fix" a dispatch that is blocked for another reason — the
ABSTAIN record already says the gate did not run.

```bash
# with resolution.enabled.predispatch: true in .gitreins/config.yaml:
gitreins preflight "Is JEVRES-003 already implemented?"
```

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | every verdict, INCLUDING an ABSTAIN (a valid dispatch outcome — read the record) |
| 2 | hard usage error (unknown flag, missing question — argparse) |

```
gitreins preflight "Is JEVRES-003 already implemented?" --json
```

## 17. `gitreins doctor`

**Repo health first.** When GitReins is installed in this repo (a manifest, or a
managed hook, is present) `doctor` runs seven checks and prints one screen:

| Check | Fails when |
|-------|-----------|
| `config` | `.gitreins/config.yaml` does not parse (warns on keys this version does not read) |
| `hooks` | a managed hook is missing, not executable, or `core.hooksPath` points at a directory git will use instead |
| `tools` | `git` is absent (warns when `gitleaks` is absent: the lane falls back to the builtin scanner) |
| `manifest` | a recorded config artifact has disappeared (hooks are expected to be gone when the install is disabled) |
| `version` | the installed distribution differs from this checkout's `pyproject.toml` — the commit hook runs the INSTALLED version |
| `history` | `.gitreins/` is not writable, so verdicts cannot be recorded |
| `wiring` | a definition is unreachable from any entry point, or a dispatched tool is absent from every consumed registry (GR-165) — **warns** by default; only `--strict` fails |

The `hooks` check is the one that matters most: a `core.hooksPath` override
displaces `.git/hooks` entirely, disarming every guard without touching a single
hook file. A repo in that state used to pass `doctor` while enforcing nothing.

The `wiring` check (GR-165) asks what call counting cannot: is every CLI
command in its dispatch table, is every handler mounted, is every tool
registered somewhere reachable, and is every definition reachable from an entry
point? Findings list `file:line`, the symbol and the reason (including the
config keys an uncalled path reads). Exemptions — the dead-code whitelist names
(`main`/`run`/`handle`/`process`/`execute`/`dispatch`, dunders, test hooks) and
the repo's own known-unwired set (`REPO_EXEMPTIONS` in `engine/wiring.py`) —
are always REPORTED in the detail, never silently dropped. `--strict` upgrades
findings from warn to fail so CI can gate on wiring:

```
gitreins doctor            # wiring findings are a WARN — exit code unchanged
gitreins doctor --strict   # wiring findings FAIL (exit 1)
```

`--json` emits the checks as machine-readable objects and exits without running
the allowlist section. A `fail` in any check exits **1**; warnings never do.
A repo that is configured but not installed (`gitreins init` without `install`)
is left alone — config alone is a legitimate state, not a broken install.

**Then the allowlist check.** Validates the repo's `.gitleaks.toml` and migrates
the allowlist entries that break gitleaks. gitleaks compiles every `[allowlist] paths` entry as a **Go
regexp**, so a bare glob (`'*.log'`, `'*.egg-info/'`) makes it abort with
`panic: regexp: Compile(...): error parsing regexp: missing argument to
repetition operator` and exit code **2** — before scanning anything.

`gitreins init` never overwrites an existing `.gitleaks.toml`, and the generator
fix for this (DF-001) only affected **newly** written configs, so a repo
initialised earlier kept the invalid globs with no migration path. Those repos
are exactly the ones the guard then reported as `✗ secrets — CONFIG ERROR
(gitleaks config failed to compile: <pattern>)`.

```
gitreins doctor [--fix] [--config <path>] [--json] [--strict]
```

| Option | Description |
|--------|-------------|
| `--fix` | Rewrite invalid `[allowlist] paths` entries in place (default: dry-run report) |
| `--config` | Path to the `.gitleaks.toml` to check (default: `<repo>/.gitleaks.toml`) |
| `--json` | Emit the health checks as JSON and exit (GR-162) |
| `--strict` | Fail (exit 1) on wiring findings: unwired commands, handlers, tools (GR-165) |

The report is per entry — line number, the entry as written, and (for an
invalid one) the corrected regexp the package's own `_glob_to_regex` emits:

```
gitleaks config doctor: /repo/.gitleaks.toml
  ✓ line    8  '''.git/'''
  ✗ line    9  '''*.log'''  →  '.*\\.log'
  ✗ line   10  '''*.egg-info/'''  →  '.*\\.egg-info/'
Summary: 2 of 4 entries are not valid Go regexps (dry run — re-run 'gitreins doctor --fix' to rewrite)
```

Only invalid entries are rewritten; valid ones (including a hand-edited
`'.venv/'`) and every other byte of the file are left as written, and a
`.gitleaks.toml.bak` copy is created by the same safe-overwrite helper `init`
uses.

**Exit codes**

| Code | Meaning |
|------|---------|
| 0 | every entry compiles, or `--fix` repaired them all (and no config = nothing to check) |
| 1 | an invalid entry remains (a dry-run report, or `--fix` could not repair it) |
| 2 | the config path exists but could not be read |

## 18. `gitreins push-check`

Credential gate for outgoing pushes: it scans the commits a push would publish
and refuses the push when an added line in that range carries a credential.
`gitreins install` writes a `pre-push` hook that calls it once per ref update,
so nothing leaves the repo unless this check passes. The hook is the same
command a human can run — `install` substitutes the resolved
binary/interpreter path for `<gitreins>`:

```sh
#!/bin/sh
<gitreins> quality-ensure || exit $?
while read local_ref local_sha remote_ref remote_sha; do
  <gitreins> push-check "$local_sha" "$remote_sha" || exit $?
done
```

The invocation is `gitreins push-check <local_sha> <remote_sha>` — two required
positionals and no options beyond `-h` / `--help`, which prints
`usage: gitreins push-check [-h] local_sha remote_sha`. Git fills both
positionals from the ref-update line it writes to the hook's stdin; from a
terminal, resolve them yourself:

```sh
gitreins push-check "$(git rev-parse HEAD)" "$(git rev-parse origin/main)"
```

### The ref pair

| Argument | Meaning |
|----------|---------|
| `local_sha` | Tip of the range being pushed — the commit the remote's ref would end up at |
| `remote_sha` | The sha that ref has on the remote **now** — the base the push is compared against |

The check builds the range `<remote_sha>..<local_sha>` and reads the patch of
every commit inside it (`git log --no-ext-diff --diff-merges=first-parent -p`),
inspecting only **added** lines (`+`, excluding `+++` headers). It counts the
commits in that range (`git rev-list --count` over the same revision args) and
names the count and the range in every clean and refusal message. Three
consequences follow from that pair:

- It reports credentials **introduced by this push**. A secret already
  published on the remote sits outside the range and does not trip it.
- `remote_sha` all zeros is git's spelling for "this ref does not exist on the
  remote yet" (a new branch); the range then becomes only the commits **not
  reachable from any remote-tracking ref** (`git log <local_sha> --not
  --remotes`), so long-published history — a repository's own scanner fixtures
  included — cannot block a clean new-branch push. Only the commits the push
  actually introduces are scanned.
- Order matters: the first positional is the newer end. Swapping them scans an
  empty range and prints `PUSH SECRET CHECK: clean`.

Scanned classes (one finding line per class): private keys
(`BEGIN … PRIVATE KEY`), GitHub personal access and OAuth tokens, GitLab
personal access tokens, `sk-…` API keys, Slack tokens, and credential
assignments (`*PASSWORD*=` / `*TOKEN*=` / `*SECRET*=` / `*API_KEY*=` with a
12+ character value).

### Success and refusal

A clean range prints exactly one line — naming the scanned commit count and
the range used — and exits 0 (measured in this repo, HEAD one commit ahead of
`HEAD~1`):

```
PUSH SECRET CHECK: clean (scanned 1 commit in HEAD~1..HEAD)
```

A range that introduces a credential prints one `PUSH REFUSED:` line per
finding class, a scope line reporting how many commits were scanned and the
range used, and the remediation line, and exits 1 — the push is refused
(measured in a scratch repo whose remote tip sat one commit below a new branch
carrying two commits, the newest holding a planted token):

```
PUSH REFUSED: GitHub personal access token found in outgoing commit history.
Scanned 2 commits in be44c89026b3 --not --remotes.
Rotate the exposed credential and have a human rewrite the affected history before retrying.
```

An unreadable range is refused as well — fail-closed, because an unverifiable
push is not a clean push. The underlying `git` error is quoted so the cause is
named:

```
PUSH REFUSED: secret scan could not verify the outgoing history: fatal: ambiguous argument 'nosuchref..HEAD': unknown revision or path not in the working tree.
```

**Exit codes** — measured by running the command against this build, not copied
from a run report:

| Code | Meaning |
|------|---------|
| 0 | range inspected, no credential in any added line |
| 1 | a credential was found, or the range could not be inspected (fail-closed) |
| 2 | argument error — a required positional missing, or extra arguments (argparse) |

Measured on the 0.18.0 build (`./.venv/bin/gitreins`), clean ranges in this
repo plus a scratch repo with a remote-published fixture token and planted
tokens on new branches:

| Invocation | Observed |
|------------|----------|
| `gitreins push-check HEAD HEAD` | empty `<sha>..<sha>` range → `PUSH SECRET CHECK: clean (scanned 0 commits in HEAD..HEAD)`, rc **0** |
| `gitreins push-check HEAD HEAD~1` | clean follow-up commit → `PUSH SECRET CHECK: clean (scanned 1 commit in HEAD~1..HEAD)`, rc **0** |
| `gitreins push-check <new-branch-sha> 0000…0` | clean new branch over a remote-published fixture token → `PUSH SECRET CHECK: clean (scanned 1 commit in f6f5f256246e --not --remotes)`, rc **0** |
| `gitreins push-check <new-branch-sha> 0000…0` (newest commit holds a planted token) | `PUSH REFUSED: GitHub personal access token …` + `Scanned 2 commits in be44c89026b3 --not --remotes.` → rc **1** |
| `gitreins push-check <sha-with-planted-token> <base-sha>` | `PUSH REFUSED: GitHub personal access token …` + `Scanned 2 commits in 73554c7871aa..914d8f214874.` → rc **1** |
| `gitreins push-check <newest-sha> <older-sha>` (order swapped) | nothing outgoing → `PUSH SECRET CHECK: clean (scanned 0 commits in HEAD..HEAD~1)`, rc **0** |
| `gitreins push-check HEAD nosuchref` | `PUSH REFUSED: secret scan could not verify the outgoing history: fatal: …` → rc **1** |
| `gitreins push-check` | `error: the following arguments are required: local_sha, remote_sha` → rc **2** |
| `gitreins push-check HEAD HEAD HEAD` | `error: unrecognized arguments: HEAD` → rc **2** |

One shape worth knowing about: a ref **deletion** passes `local_sha` as all
zeros. There are no outgoing commits to scan, but `<remote_sha>..<zeros>` is not
a resolvable revision, so the command refuses with
`PUSH REFUSED: secret scan could not verify the outgoing history: fatal: Invalid revision range …`
and exits 1 (measured).

## 19. `gitreins quality-ensure`

The pre-push surface for the repo-owned quality producer (PERF-1). The commit
path (`pre-commit` hook) launches the producer in the background via
`gitreins guard --quality-async` so a slow measurement never delays a commit;
this command runs the same producer to completion so fresh numbers exist before
the refs leave the machine, and enforces an opt-in block-mode miss the way the
commit used to. Disabled or unavailable quality exits 0 — the pre-push hook's
blocking authority stays with `push-check` (secrets).

The invocation is `gitreins quality-ensure` — no options beyond `-h` / `--help`.
Exit codes:

| Code | Meaning |
|------|---------|
| 0 | quality disabled, unavailable, or present with no block-mode miss |
| 1 | a block-mode metric is below its effective target |

## 20. `gitreins fingerprint`

Compute a SHA-256 binding for the final Git-visible workspace content: committed
and indexed paths with the working-tree and untracked overlays applied. The
command is read-only; it does not write the checkout or the real index.

```bash
gitreins fingerprint [--json]
```

Human output is `fingerprint: <64hex> (dirty=N, state=authoritative)`.
`--json` emits exactly `digest`, `dirty_count`, and `state`. Exit **0** only for
an authoritative observation. Unsupported transformations or repository states
exit **1** and name the refusal state instead of falling back to `HEAD^{tree}`.
The digest observes workspace content; it is not an atomic snapshot or protection
against an adversary restoring previously observed state.

### Nested repositories: opt-in

By default a path that lives in — or under — a directory carrying its own `.git`
refuses the observation with `state=nested-repository`, because the outer index
cannot speak for bytes another repository owns. A repo whose outer index
legitimately tracks such a subtree (an application's own git-backed project
store, a vendored tool) can declare it acceptable for that target repo:

```yaml
fingerprint:
  allow_nested_repositories: true    # default: false
```

With the flag on, the fingerprint is authoritative and covers exactly the paths
the outer repository defines — its index plus its untracked, non-ignored set.
Files under the nested subtree are hashed as ordinary content; the nested `.git`
directory is a directory and contributes nothing. The nested repository's own
history, modes and ignore rules are never consulted, so committing inside it does
not move the digest. Only a literal YAML `true` opts in: a missing, unreadable or
malformed config, or any non-boolean value, keeps the refusal.

## Hooks

- **pre-commit**: installed by `gitreins install`; runs `gitreins guard
  --quality-async` on staged changes. A guard failure blocks the commit (exit
  1); a DEGRADED pass
  (exit 2) also blocks unless `guards.allow_skips: true` — stage a gradable file
  or accept skips in config.
- **commit-msg**: **not installed by `gitreins install`.** The CLI ships
  `gitreins commit-audit` for that slot (no argument needed — it reads
  `.git/COMMIT_EDITMSG`), but you must create the hook yourself:

  ```bash
  cat > .git/hooks/commit-msg <<'HOOK'
  #!/usr/bin/env bash
  exec gitreins commit-audit
  HOOK
  chmod +x .git/hooks/commit-msg
  ```

  It needs an LLM credential and skips on a `gitreins.skip-tier2` trailer. It
  **only runs the audit when your config's pipeline declares a stage of type
  `commit_audit` armed for the `commit-msg` trigger** — `install`/`init` write
  no such stage, so add one (see §7 above for the full config and the `mode`
  precedence: stage level → `defaults.commit_audit` → top-level
  `commit_audit` → `warn`). With no armed stage the command says so instead of
  passing quietly:

  ```
  commit audit: no pipeline stage with type commit_audit for trigger commit-msg — audit NOT run
  ```

  A skip still exits 0; only `mode: block` exits 1. The command also exits 0
  with "No commit message to audit." when there is nothing to read.

## LLM Runtime Environment

Every LLM call GitReins makes — the Tier 2 judge (`gitreins judge`,
`task complete`), `commit-audit`, `resolve` / `preflight` (the Jev gate), and
the MCP server's evaluation tools — goes through one client (`engine/llm.py`)
that resolves its configuration from environment variables when it is
constructed. Four of them are operator controls: they change provider
selection, request timeout, reasoning mode, and Anthropic compatibility
without editing code or `.gitreins/config.yaml`.

| Variable | Purpose | Accepted values | Default |
|----------|---------|-----------------|---------|
| `GITREINS_LLM_TIMEOUT` | Per-attempt HTTP timeout for each provider request | integer seconds | `120` |
| `GITREINS_LLM_REASONING` | DeepSeek thinking mode | `enabled` = on; any other value = off | `disabled` |
| `GITREINS_LLM_PROVIDER` | Force the wire protocol instead of auto-detecting it | `openai` or `anthropic` (whitespace-stripped, case-folded) | unset → auto-detect |
| `GITREINS_ANTHROPIC_VERSION` | Value of the `anthropic-version` request header | Anthropic API version date, e.g. `2023-06-01` | `2023-06-01` |

### `GITREINS_LLM_TIMEOUT`

Per-attempt read timeout, in **seconds**, for the single HTTP request each
provider call makes — the OpenAI-compatible `/chat/completions` path and the
Anthropic `/messages` path alike. It exists because the former hard-coded 120 s
killed Tier 2 judge calls against slow local gateways: three read timeouts, no
verdict.

- **Values:** any integer `int()` accepts (`45`, `120`, `300`). A non-numeric
  value raises `ValueError` when the client is constructed, so a typo fails
  loudly instead of silently reverting to the default.
- **Default:** `120`.
- **Scope:** per *attempt*, not per call. A call retries at most 3 times (4xx
  other than 429 fails fast; 429, 5xx and network errors retry after 1 s then
  2 s), so the worst-case wall time for one call is roughly
  `3 × GITREINS_LLM_TIMEOUT + 3 s`. This is not the evaluator's own time budget
  — those caps live in
  [evaluator-loop.md](evaluator-loop.md#environment-variables).

### `GITREINS_LLM_REASONING`

Controls DeepSeek thinking mode. When the client detects DeepSeek, the request
carries an explicit `thinking` field — `{"type": "enabled"}` for `enabled`,
`{"type": "disabled"}` for anything else.

- **Values:** `enabled` turns reasoning on. Any other value, including the
  default `disabled`, sends `disabled`; the comparison is exact.
- **Default:** `disabled`.
- **Applies only to DeepSeek.** Detection is the model name or the provider
  string containing `deepseek` (e.g. `GITREINS_LLM_MODEL=deepseek-v4-flash`).
  On any other model the `thinking` field is omitted from the request entirely.
- **Precedence:** an explicit `llm_reasoning=` constructor argument beats the
  environment variable; the variable is read only when the argument is unset.

### `GITREINS_LLM_PROVIDER`

Forces which wire protocol and endpoint the client speaks, instead of inferring
it from the base URL.

| Setting | Endpoint | Authentication |
|---------|----------|----------------|
| `openai` | `POST <base>/chat/completions` | `Authorization: Bearer <key>` |
| `anthropic` | `POST <base>/messages` | `x-api-key` + `anthropic-version` |

- **Values:** `openai` or `anthropic`. The value is whitespace-stripped and
  case-folded, so `" ANTHROPIC "` works; a blank or whitespace-only value
  counts as unset.
- **Default:** unset → auto-detect.
- **Precedence:** `GITREINS_LLM_PROVIDER` → explicit `provider=` constructor
  argument → base-URL detection (Anthropic when the base URL contains
  `anthropic.com` or `claude`, otherwise OpenAI). The environment variable wins
  over the argument.
- **An invalid value fails loudly:** a non-empty unsupported value raises
  `ValueError: Invalid GITREINS_LLM_PROVIDER='…': supported providers are
  openai, anthropic` rather than silently falling back to detection.

**Interaction with the MCP `configure` tool.** `configure(provider=…)` sets
`GITREINS_LLM_PROVIDER` in the server process and recreates the LLM client and
Judge, so every later `judge.evaluate` / `task.complete` uses the chosen
protocol with no restart. Two behaviours are worth knowing before using it:

- The value **is** validated, indirectly: `configure` rebuilds the client, so an
  unsupported provider raises the `ValueError` above **inside the `configure`
  call** — not later, at evaluation time.
- That invalid value is **left set** in the process environment, so every
  subsequent client construction keeps raising (the server cannot evaluate)
  until `GITREINS_LLM_PROVIDER` is set to a supported value — `configure` with
  a valid provider does this, because the variable is rewritten before the
  client is rebuilt — or the server is restarted.

The other three controls have no dedicated parameter on `configure`; set them
through its `env` dict (e.g. `{"GITREINS_LLM_TIMEOUT": "300"}`), which writes
them into the process environment before the rebuild.

### `GITREINS_ANTHROPIC_VERSION`

Value of the `anthropic-version` header on the Anthropic path, which Anthropic
requires on every request.

- **Values:** an Anthropic API version date, e.g. `2023-06-01` (default) or
  `2024-01-01`.
- **Default:** `2023-06-01`.
- **Read only when the resolved provider is `anthropic`.** On the
  OpenAI-compatible path no `anthropic-version` header is sent, and setting the
  variable there has no effect.

### API keys

**Never paste a key into docs, commit messages, logs, tickets, prompts, or
screenshots.** Key material that reaches a repo, log or transcript is burned —
the secrets guard blocks the commit, and anything already exposed must be
rotated, not deleted.

GitReins reads credentials only from the environment — `GITREINS_LLM_API_KEY`,
and, ONLY when `GITREINS_ALLOW_AMBIENT_KEYS` is set non-empty, falling back in
order to the first non-empty of `NEURALWATT_API_KEY`, `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `KIMI_API_KEY`, `GROQ_API_KEY`,
`OPENROUTER_API_KEY` — and never prints their value. What it
does record is the **name** of the variable that supplied the key, so a
rejected credential can be traced to its source; the MCP config snapshot
reports only `api_key_configured` (a boolean) plus a short `api_key_prefix`.
Without the opt-in, a shell that exports a provider SDK's key is never picked
up: gitreins spends no ambient provider credits by accident. When the opt-in
is enabled, set `GITREINS_LLM_API_KEY` explicitly when a provider SDK shares
the environment: the chain takes the first non-empty match, not the one
that belongs to the configured base URL.

## Configuration

Runtime behavior is controlled by `.gitreins/config.yaml` in the repo
root (created by `gitreins install` / `gitreins init`). Key settings:
`test_command`, `test_mode`, `test_on_clean`, `allow_skips`,
`max_input_tokens`, guard enable/disable toggles, and
history persistence. Repo-produced metrics are configured in the optional
`quality:` block; see [quality-metrics.md](quality-metrics.md). There are no
quality-specific environment variables, and the LLM runtime controls — provider,
request timeout, reasoning mode and the Anthropic API version — are environment
variables rather than config keys, documented in
[LLM Runtime Environment](#llm-runtime-environment). See
`docs/architecture.md` for the config schema.

### `guards.test_on_clean`

```yaml
guards:
  test_on_clean: false   # default
```

Runs the configured `test_command` even when the index is empty (nothing
staged). The default `false` means the tests lane is a SKIP with the named
reason `no staged files` — under `guards.allow_skips: false` the whole run is
then a DEGRADED pass (exit 2). Set it to `true` when the suite must run on
clean-tree guard runs too: chained suites where a clean tree still needs
executing, post-hoc audits, or repos whose commits land through another tool.
`gitreins guard --full` is the per-run override and additionally lints
tracked+untracked Python files.

### `guards.allow_skips`

Accepts a DEGRADED run as exit 0 (see the guard exit-code table). `gitreins init`
writes `true` for new repos; CI should normally keep `false` so a gate that did
no work can never read as a gate that passed.

### `guards.scanner_nice`

```yaml
guards:
  scanner_nice: 10   # default — 0 disables the prefix entirely
```

Priority (`nice(1)`) level for **every external scanner GitReins spawns**:
gitleaks, `golangci-lint` / `go build` / `go test`, ruff (check, format and
scope resolution), the configured `test_command` (pytest), and the LSP servers.
Scans are background verification, not interactive work, so they run as the
least urgent CPU consumer and cannot starve an editor or a sibling agent on a
loaded box. Being nice is verdict-neutral: `nice(2)` changes scheduling
priority only, never a result, and a planted secret still FAILs the secrets leg
at every level.

Resolution order (first usable value wins):

| Layer | Value | Example |
|---|---|---|
| 1 | `GITREINS_SCANNER_NICE` (environment) | `GITREINS_SCANNER_NICE=19 gitreins guard` |
| 2 | `guards.scanner_nice` (config) | `guards: {scanner_nice: 5}` |
| 3 | built-in default | `10` |

`0` turns the prefix **off**: the command is byte-identical to the unprefixed
one, no probe runs and no note is printed.

**Fail-open.** A scheduling nicety must never become a scan failure. If `nice`
is missing from `PATH`, or present but refusing to run (a shim exiting 127), the
scan runs **unprefixed** and one honest line says so:

```
scanners: nice unavailable (nice -n 10 did not run); running at default priority
```

The applied prefix is named in the evidence instead, following the TRUST-003
scanner-attribution precedent — in the step's own output for shell steps, and in
the guard's per-lane line and run log (`scanner_nice:`) for argv spawns:

```
  ✓ secrets — clean (gitleaks + builtin cross-check); scanners: nice=nice -n 10
```

Accepted values are integers `0`–`19`. Anything else (a non-numeric value, a
negative number above the ceiling, a boolean) is **ignored** with a logged
warning and the next layer decides — a typo in this knob can never fail a run.
Values are resolved per invocation, so one host can keep the default while a
specific run opts out (`GITREINS_SCANNER_NICE=0 gitreins judge …`). Out of scope
by design: `ionice` and cgroup-level limits (host policy, not per-spawn), and
re-nicing GitReins' own interpreter and LLM calls — only spawned scans move.

### `guards.lsp_tools`

```yaml
guards:
  lsp_tools: ["pylsp"]   # default
```

Language servers the `lsp` guard lane runs. The lane itself is opt-in via
`guards.lsp: true`, and is skipped entirely on Go repos (the compiler already
covers static analysis). Only tools present on `PATH` actually run: a
configured server whose binary cannot be found is recorded as not-installed
and skipped — it is never counted as a clean scan.

### `guards.lsp_timeouts`

```yaml
guards:
  lsp_timeouts:
    init: 60        # seconds allowed for server initialization
    per_file: 30    # seconds allowed per analyzed file
```

Timeout map for the LSP lane, in seconds. Both keys are optional; unset keys
select the language-aware defaults from `engine/lsp.py` — 60s init / 30s per
file generically, 300s / 120s for `clangd` and `ccls`, 30s / 120s for
`rust-analyzer`, and 180s / 90s when the repo sniffs as C/C++/Rust. `init`
overrides the server-initialization cap; `per_file` overrides the per-file
analysis cap — distinct knobs, each falling back independently.

### `evaluator.static_analysis_diagnostics`

Advertises `read_static_analysis` to the Tier 2 judge and lets it return the
configured analyzers' diagnostics. Off by default; `gitreins init` enables it
for detected dynamic-language projects.

### Judge token telemetry

`.gitreins/usage.jsonl` — one JSON line per evaluation step (`ts`, `tokens_in`,
`tokens_out`, `cache_read`, `cache_write`, `step`), appended best-effort and
gitignored by `install`/`init`. Counters are cumulative per context window and
reset on compaction, so sum deltas rather than reading the last line. See
README ("Judge token usage") and `docs/evaluator-loop.md` for consumers.

