# Agentic Evaluator — Implementation Guide

The evaluator is **not** a single LLM call. It's an agentic loop — the LLM iterates, calling tools and incorporating results, until it has enough evidence to deliver a verdict.

## Loop Architecture

```
LOAD CONTEXT → LLM CALL → TOOL CALL? → (yes) Execute → Back to LLM
                                     → (no) → VERDICT: COMPLETE / INCOMPLETE
```

The loop terminates when the LLM issues no tool calls — it has decided it has sufficient evidence.

## Caps: iterations, time, tokens

Caps come from `engine/config.py` (`GitReinsDefaults`) and are overridable per
repo in `.gitreins/config.yaml` under `evaluator:` — or per call for MCP
`judge.evaluate`. They are checked **before** each call, so a run can end
slightly above its cap (the final call is allowed through).

| Cap | Default | Meaning |
|---|---|---|
| `max_iterations` | `100` | LLM reasoning turns; every tool call additionally costs `tool_call_weight` |
| `max_input_tokens` | `10_000_000` (10M) | prompt budget per context window; `"200k"` / `"1.5M"` forms accepted |
| `max_output_tokens` | `131_072` (128K) | output-token budget |
| `max_time` | `45m` (default) | wall-clock cap (`30s`, `5m`, `2h`); **applied as a 45-minute default when NO `max_time` source is configured anywhere** — an explicit value (including `"0s"` / `-1` = unlimited) always wins [TRBL-135] |
| `max_tokens_per_call` | `16384` | per-request output cap (separate from the session budget) |
| `tool_call_weight` | `0.1` | iterations charged per tool call |
| `compaction_threshold` | `0.90` | compact once the **cumulative** input tokens consumed since the last compaction exceed this share of `max_input_tokens` — the same quantity the cap meters |

### Scope and context keys

Four more `evaluator:` keys shape what the judge may touch and how much code
is pre-loaded. Defaults are confirmed in both `engine/config.py`
(`GitReinsDefaults`) and the evaluator's own config reads; where wording
differs, the evaluator's read is what runs.

| Key | Default | Effect |
|-----|---------|--------|
| `file_scope` | `"full"` | **GR-170: repo-wide review is the default.** `"full"` lets the judge read any file inside the worktree and search the whole repository, which is what makes reachability checkable ("is this new flag called from an entrypoint?"). Reads are still confined to the worktree root (no `..` escapes, no absolute paths outside it) and credential stores (`SENSITIVE_PATH_PATTERNS`: `.env`, `*.pem`, `credentials*`, `.netrc`, …) are refused with *"Refusing to read sensitive path: <path>…"*; test fixture dirs (`tests/`, `fixtures/`) keep the guard's exemption. `"changed"` is the explicit opt-out: the judge may only read changed files plus their mapped test files, always-allowed config files (`pyproject.toml`, `go.mod`, `Makefile`, …) and `.gitreins/config.yaml`, and any other read returns *"File not in scope: <path>. Evaluator is scoped to changed files only. Set evaluator.file_scope: full in .gitreins/config.yaml to allow all files."* Choose `changed` when the diff genuinely is the whole question and the input budget is tight. |
| `code_context_budget` | `0.70` | Caps the pre-loaded code-context block to this share of `max_input_tokens`; a larger block is line-trimmed to fit with a truncation notice. The judge can still read individual files afterward. |
| `max_file_bytes` | `131072` (128 KB) | Caps what a single `read_file` result may return: content above the cap is cut at the limit with a `[capped at N bytes, M total — use offset/limit …]` notice, so one huge file cannot eat the context window (range reads let the judge reach the rest). The injected context block uses its own separate caps (500-line diff; 20 files × 200 lines; >500 KB files skipped). |
| `max_read_bytes` | `524288` (512 KB) | GR-170: a **whole-file** `read_file` above this size is refused, not truncated — *"File too large to read whole: … (cap N, evaluator.max_read_bytes). Read a range instead …"*. Truncation would let a judge grade a half-read lockfile or bundle and believe it saw the file. Range reads (`offset`/`limit`, `mode='bytes'` with `byte_offset`/`byte_limit`) are still allowed at any file size. Distinct from `max_file_bytes`, which truncates an accepted result. |
| `fast_track` | `"auto"` | `"on"`/`"true"` → fast track on: the prompt tells the judge to verify changed lines and immediate callers and skip deep call-graph expansion, while still doing ONE targeted search for entrypoint reachability (GR-170 kept that step mandatory). `"off"`/`"false"` → normal mode. `"auto"` (the default) counts top-level source packages (excluding hidden/test/venv/build dirs) and turns fast track ON at ≥ 20 packages; on detection failure it is OFF. Fast-track judgments of out-of-diff behavior stay shallow by design. |

### When a cap is hit

There is no forced "deliver your verdict now" prompt. On cap exhaustion the
evaluator makes a best-effort recovery instead:

1. **Partial verdict from the sandbox.** If the LLM recorded criterion
   evidence under the scratch keys `verified_<index>`, that evidence is turned
   into a verdict: `PASS…` evidence → PASS, anything else → FAIL, and criteria
   with no `verified_<index>` key become FAIL with *"Not verified — evaluation
   terminated before this criterion was checked"*. The run is COMPLETE only if
   **every** criterion came back PASS — one PASS plus a FAIL is INCOMPLETE, so
   a capped run can never pass a task it did not finish verifying.
2. **Otherwise INCOMPLETE** with `summary` = `Cap exceeded: <reason>`, which
   names the cap and how much was used.

### The wall-clock ceiling is a first-class timeout (TRBL-135)

A tier-2 run ended by the **time cap** (the default 45 minutes, or the lane's
own `evaluator.max_time`) is not just an `INCOMPLETE` with a cap message — the
verdict carries a dedicated outcome:

* the in-memory `Verdict` (and every step-data / stage-dict copy) carries
  `outcome: "timeout"`; the persisted `verdict.json` stamps it at the TOP
  level as `outcome: "timeout"` plus `tier2_timeout: true`, next to
  `passed` / `pass_class` — a reader answers *judging or dead?* from the
  document without walking stages.
* the timeout verdict is persisted like any verdict: because the ceiling
  trips **inside** the evaluator, the pipeline still receives the (partial)
  verdict and `gitreins task complete` / `gitreins judge` write it to
  `.gitreins/history/<date>/<id>/verdict.json`. A run that *cannot* persist
  anymore is one that was killed externally — the default ceiling exists so
  that should not have to happen.
* iteration- and token-cap runs do NOT carry the outcome (absent, never an
  empty string), so everything except a genuine timeout serializes exactly
  as before.
* the default is applied at `eval_cap_from_config` only when NO time source
  was ever present: neither `evaluator.max_time`, `defaults.max_time`, a
  legacy `cap` string with a time component, nor `GITREINS_MAX_TIME`. Any of
  those (including explicit `"0s"` / `-1` = unlimited) disables the default —
  explicit configuration keeps full authority.

### Grading a merge commit: the first-parent diff and the context census (TRBL-135)

A merge commit's own change set is empty to the judge's default context:
`git show <merge>` prints no patch and `git diff HEAD` on the clean tree a
merged wave leaves shows nothing. Measured on the trouble board (commit
fd1b52f), the tier-2 prompt was 1146 bytes and the judge spent 166
iterations / 249,160 tokens verifying production wiring the prompt never
contained.

* `AgenticEvaluator._build_code_context` detects a merge (`git rev-parse
  --verify HEAD^2`) and builds the diff from `git diff --first-parent
  HEAD~1 HEAD` — the worker commits as seen from the base they changed.
  Data-file hunks are filtered like working-tree diffs; uncommitted work,
  when present, is appended after the first-parent section.
* every run records a **context census** on the verdict — `diff_source`
  (`first-parent-merge` / `first-parent-merge+working-tree` /
  `working-tree`), `diff_bytes` and `prompt_bytes` — persisted at the top
  level of `verdict.json` as `context_stats` and folded flat onto
  `stages.tier2.context_stats`. The audit question "did the judge actually
  SEE the change?" is answered by the record itself.

### What Tier 1 alone can prove: `pass_class`

`gitreins task complete` and `gitreins judge` persist a `pass_class` on
every verdict:

| `pass_class` | Meaning | Merge gate |
|---|---|---|
| `judged` | Tier 2 ran and produced a verdict (pass or fail) | A `passed=true, judged` verdict satisfies a judge-gated merge |
| `tier1-only` | Tier 2 did NOT run (`--skip-tier2`, tier-1 failure short-circuit): the run grades lint/tests/secrets alone | **Cannot satisfy a judge-gated merge on its own.** An owner waiver (`gate.tier2_waiver` in `.gitreins/config.yaml` / `GITREINS_TIER2_WAIVER`, digested into `tier2_waiver_digest`) is the only recorded escape — the gate itself keys on `pass_class`, never on the waiver value |
| `unverified-never-pass` | The record claims to be judged but carries no tier-2 artifact | Treated as unproven |

A tier1-only close therefore reports `pass_class=tier1-only` in the verdict
record and in every machine-readable status dict.

### The owner Tier-2 waiver: `GITREINS_TIER2_WAIVER` / `gate.tier2_waiver`

A `tier1-only` record can be merged past a judge gate only by the repository
owner — the author cannot mint the waiver. `engine/gate.py::configured_waiver`
reads the token from the `GITREINS_TIER2_WAIVER` environment variable first,
then from `gate.tier2_waiver` under `.gitreins/config.yaml`. **The environment
variable wins over the config key** when both are set; an empty or
whitespace-only value counts as unset. The waiver is deliberately not read from
the commit message, a trailer, or the verdict — all three are
author-controlled, and the point of the waiver is that the author cannot mint
it.

The verdict never stores the token. When a waiver is present at run time the
verdict records only its SHA-256 digest as `tier2_waiver_digest`
(`engine/persist.py` writes it via `engine/gate.py::waiver_digest`), so a
reader who holds the token can hash it and confirm the waiver that was
consumed, while the repository never carries the secret itself.

The limit is the whole point: the waiver satisfies a judge-gated merge for a
`tier1-only` record and nothing else. It is **never a judged PASS** —
`pass_class` stays `tier1-only` in the verdict and in every machine-readable
status dict, and the gate keys on `pass_class`, never on the waiver value.
`engine/gate.py::waiver_satisfied` requires both halves: a verdict that records
a digest AND a token currently configured for that workdir. A newly configured
token does not retroactively waive an older verdict, and removing the token
stops satisfying one it once matched.

### Async quality producers are accounted for (TRBL-135)

A judge configured with `quality.*` can detach the repo's producer
(`gitreins guard --quality-async`) so the commit path never waits on the
measurement. That detachment is exactly how a killed run orphaned the
producer (RELEASE-014). The spawn is now registered in a process-wide
registry (`engine/quality_metrics.spawned_producers`), and every judge run
ends with a teardown:

* tier-2 ended on the wall clock → every still-running producer is
  terminated (SIGTERM to its detached session), the report is persisted as
  `producer_reap` in `verdict.json`, and a loud warning names the pids;
* any other exit → still-running producers are reported in the log, not
  killed (a healthy run's producer may still be writing the artifact a
  later surface reads).

### Environment variables

Since v0.10.2, four environment variables override the evaluated layer's
caps without editing `.gitreins/config.yaml` (useful for CI/docker/one-off
runs). They govern the iteration, wall-clock and token budgets:

| Env var | Overrides | Accepted values |
|---|---|---|
| `GITREINS_MAX_ITERATIONS` | `max_iterations` | plain number (float; `0` or negative = unlimited) |
| `GITREINS_MAX_TIME` | `max_time` | duration (`30s`, `5m`, `2h` — same forms as the config cap) |
| `GITREINS_MAX_INPUT_TOKENS` | `max_input_tokens` | token count (`200k`, `1.5M`, or plain integer — same forms as the config cap) |
| `GITREINS_MAX_OUTPUT_TOKENS` | `max_output_tokens` | token count (same forms) |

When a run dies with `Cap exceeded: Input token budget`, the fastest fix is to
raise the matching env var a rung for that one run (e.g.
`GITREINS_MAX_INPUT_TOKENS=1.5M gitreins task complete <id>`) — no config
edit or code change needed.

When set, an env var **wins over any config-defined cap for that layer** — it
is applied last, so it overrides both the `GitReinsDefaults` defaults and a
per-repo `.gitreins/config.yaml` `evaluator:` setting. The cap's
`EvalCap.source` string records the override (e.g.
`config + GITREINS_MAX_INPUT_TOKENS`). An invalid value is silently ignored
(the underlying cap stays in force). Use these to raise the tier-2
input/output cap a rung for a single run, or to lower it for a smoke test.

### Context compaction

Compaction is proactive: when the **cumulative input tokens consumed since the
last compaction** exceed `compaction_threshold` of `max_input_tokens` — the
same quantity the hard input cap enforces (`EvalCap.cumulative_input_tokens`),
not the size of any single prompt — the conversation is rebuilt (at most
`MAX_COMPACTIONS = 3`
per evaluation — the same ceiling covers provider context-length errors). A
compaction resets the per-turn loop counter and the token counters
(`reset_context_tracking`), but **not** the iteration/time caps: those span the
whole evaluation, so a compacted run can issue more LLM calls than
`max_iterations` while still being capped overall. Judge token telemetry
(.gitreins/usage.jsonl, below) shows the reset as a counter that drops.

## Mandatory test verification (hard rule)

The judge is not allowed to PASS a criterion on code reading alone. For any
criterion that mentions tests, build, lint, type-checking, or "the code
works/runs", the prompt requires actual command output:

> You MUST NOT report PASS on any criterion that mentions tests, build, lint,
> type-checking, or "the code works/runs" unless you have ACTUAL command output
> proving it. Reasoning from the code alone is NOT sufficient — the suite can be
> red while the code looks fine (cached test results and pre-loaded context are
> not evidence of a passing run).

The prescribed sequence is: read `guards.test_command` from
`.gitreins/config.yaml` (falling back to a language default), run that command
**fresh** (cache-defeating flags such as `go test -count=1 ./...` where the
toolchain has one), then quote the `exit_code` and the decisive output line in
the criterion's `detail`. A detail of just "tests pass" with no command output
is a FAIL, and the rule is explicit that a criterion whose verification should
have run tests but whose detail shows no output **must be marked FAIL, not
PASS**. The only exception is a project with no test suite at all (docs-only
repo, `test_command: true`), which must be recorded as
*"no test suite — verified <command or none>"*.


## Review posture, and criteria the judge derives (GR-176)

The judge is prompted as a reviewer that explores first and sets part of its
own bar, not as a compliance checker over the diff:

1. **EXPLORE FIRST** — changed files in full → call sites of every changed
   symbol (`search_pattern`) → the entrypoint that must reach the new behaviour
   (main, CLI registration, HTTP route, exported API, settings loader) → the
   tests. Only then grade. A diff-only judge cannot distinguish "works" from
   "exists".
2. **DERIVE ITS OWN CRITERIA** — after reading the task and the diff the judge
   proposes additional criteria *this change* needs (reachability from an
   entrypoint, failure path returns an error instead of silently succeeding,
   idempotency on re-run, back-compat for existing callers, the write/read
   seam), capped at `MAX_DERIVED_CRITERIA = 5`. It records each as
   `sandbox_write("derived_<k>", "<text>")` before grading and marks it
   `"derived": true` in the verdict item.
3. **NOT UNIVERSALLY STRICT** — a missing TODO, a style preference or an
   unrequested refactor is not a failure, and the judge must not invent
   requirements the task never implied. One correct, evidenced complaint beats
   five speculative ones.
4. **EVIDENCE PER ITEM** — every item, given or derived, must name a
   `file:line`, command output or tool result; an item with no evidence is
   INCOMPLETE, not PASS.

Derived criteria are graded exactly like given ones and share the same
`items` list. Two guarantees are enforced in code, not just requested in the
prompt:

* **A derived FAIL fails the verdict.** `_parse_verdict` downgrades a
  `COMPLETE` that carries any non-PASS item to `INCOMPLETE` (logged), so a model
  cannot grade its own criterion FAIL and still ship a pass.
* **A capped run still names them.** `_extract_partial_verdict` appends one item
  per derived criterion from the sandbox — `PASS`/`FAIL` if it was graded,
  `UNVERIFIED` ("not examined") if the budget stopped first — and the verdict
  stays `INCOMPLETE`. Compaction re-states the derived criteria in the resume
  prompt (`_build_compacted_prompt`) so a fresh context does not silently drop
  the bar it set.

Persisted items carry `"derived": true` only when set, so a verdict with no
derived criteria serializes byte-identically to the pre-GR-176 shape.

## What the judge could NOT verify routes to a human (GR-178)

A criterion that code review alone cannot settle — a UI that must render in a
browser, an external API contract, a migration against real data — gets its
own status: `NOT_VERIFIABLE`, with a `not_verifiable_reason` naming what would
settle it (the exact command, the environment it needs, or the human check to
perform). It is a fourth claim, distinct from `UNVERIFIED` ("the budget
stopped before I reached this"): the judge looked, and looking at code cannot
answer it. Grading it PASS by absence of complaint is the slop this exists to
kill, so it fails closed and routes:

* The parser keeps `NOT_VERIFIABLE` through verdict parsing instead of
  coercing it to `FAIL`, and a `COMPLETE` carrying one is downgraded to
  `INCOMPLETE` (it is non-PASS).
* `engine.gate.check_coverage` puts it in its own `Coverage.not_verifiable`
  bucket — never counted as PASS, listed separately from `failing` — and
  `Coverage.complete` is False while one exists.
* `engine.gate.merge_recommendation` degrades to `needs_review` while any
  `NOT_VERIFIABLE` item exists. The recommendation is advisory only: the
  merge gate still keys on `pass_class`, so this cannot become a bypass.
* The judge summary and the persisted `summary.md` list these items in their
  own "Could NOT verify — needs human review" section, so a human is shown
  exactly what was not verified and what would settle it.


## What the review did NOT cover is declared on the verdict (GR-214)

A per-criterion pass says nothing about the surface the criteria never
reached, so every emitted Tier-2 verdict carries a **coverage-honesty block**:
`not_reviewed`. It is the reviewer model's own declaration of its blind spots,
filled from what the review actually saw — never invented by the engine:

```json
{
  "not_reviewed": {
    "reason": "context budget forced a stop before the LSP fixture files",
    "areas": ["tests/fixtures/lsp/**", "engine/lsp.py:reload timing"]
  }
}
```

* `areas` (at most 10; the parser truncates beyond the bound) lists the files,
  functions, symbols or areas the review did not cover.
* `reason` says what bounded the review — or, when `areas` is empty, what the
  full-coverage claim rested on ("full coverage — every changed file read and
  every graded criterion had tool evidence").
* Honesty rules: the prompt forbids fabricating a gap and forbids padding —
  naming a non-existent gap manufactures a finding nobody made. The parser
  never fabricates either: a verdict with no block (or a malformed/empty
  block) carries `None`, and every consumer treats that as *absent*, never as
  an empty claim, so historical verdicts serialize byte-identically.
* Surfaces: the judge summary renders a "Not reviewed (coverage honesty)"
  section, the machine-readable judge status dict and the persisted
  `verdict.json` carry `{"reason", "areas"}` additively, and the
  pipeline-path verdict reconstruction (`_find_pipeline_verdict`) keeps it so
  a reader of any surface sees the declared blind spots next to the grades.


## Fix verification of the first round's findings (GR-235)

The `fix_verification` stage (registered after `tier2` in the default
pipeline) verifies — deterministically, no LLM call — that the immediately
preceding review stage's findings (`StageContext.prior_findings`, GR-234)
were actually handled by the judged diff. Each finding gets a disposition
(`fixed` / `not_fixed` / `partially_fixed` / `superseded`) with file:line
evidence, and a `not_fixed`/`partially_fixed` finding on a
critical/high/medium severity caps the verdict at `needs_review` (and the
worktree merge gate holds). Full semantics, config precedence and the
verdict.json shape: [docs/fix-verification.md](fix-verification.md).


## The author-independent second pass (GR-171)

GR-176 lets the judge set its own bar *on top of* the author's criteria — but
those criteria still anchor everything it reads. GR-171 adds a reviewer that
runs BESIDE the criteria grading and never sees them: it is constructed
without any criteria parameter, and its prompt is assembled from the diff
alone. By construction it cannot quietly become a re-grade of the author's
rubric.

What it does (`engine.review_profiles.SecondPassReviewer`):

1. **Input** — the diff of the change under review (working tree vs HEAD, or
   the last commit when the tree is clean — the same GR-GAP-046 anchor the
   evaluator uses). Nothing else.
2. **Concerns** — correctness defects, missing wiring, missing failure-path
   tests, convention drift relative to the surrounding code.
3. **No-speculation rule** — report only findings the diff can evidence;
   a silent non-finding is the correct answer to a guess; findings capped at
   `MAX_SECOND_PASS_FINDINGS = 10`.
4. **Output** — structured findings, each carrying `severity` (the canonical
   set), `file:line`, and a `detection` rule; malformed findings are dropped
   with a logged reason, never coerced. critical|high are the blocking
   severities (`blocking_second_pass_findings`); lower ones are advisory.

Reviewer identity (the AC the PR-Agent contrast exposed): every run — even a
failed one — records the judging environment's git identity next to the HEAD
commit author's and flags `self_review` when the two are the same person.
Unknown identities record `self_review: null`; unknown is never recorded as
"independent".

It is opt-in — `.gitreins/config.yaml`:

```yaml
review:
  second_pass: true   # default off; existing runs change nothing
```

When enabled, the judge attaches the review to the verdict record as a
`review` block (same key in the machine-readable judge status), absent when
the pass does not run. A review failure lands on the block as `error`: the
second pass can never fail the judge run it accompanies.
`scripts/review_dry_run.py --repo . --n 20 --out report.md` produces the
AC4 precision sample — findings per landed commit, with TP/FP labeling
columns a HUMAN fills in; the precision number is never self-reported.


## Evaluation Tools (12)

All 12 tools are defined in `engine/evaluator.py` (`EVALUATOR_TOOLS`) as OpenAI
function-calling definitions. Each tool call returns a JSON dict. The judge
advertises **11** of them by default: `read_static_analysis` is dropped from the
schema unless `evaluator.static_analysis_diagnostics: true` is set.

### Repo Inspection (5 tools)

| Tool | Signature | Description |
|---|---|---|
| `read_file` | `(path: str, offset?: int, limit?: int, byte_offset?: int, byte_limit?: int, mode?: str) → dict` | Read any file in the working tree; line-based ranges by default, byte-level access with `mode="bytes"` |
| `run_command` | `(cmd: str) → dict` | Run a shell command (tests, lint, build) with a 30s timeout |
| `search_pattern` | `(regex: str, file_glob?: str) → dict` | Search the codebase for a Python regex pattern |
| `read_diff` | `() → dict` | Show staged and unstaged git diff summaries |
| `get_task_item` | `(id: str) → dict` | Fetch a task's full definition and criteria |

### Diagnostics (4 tools)

| Tool | Signature | Description |
|---|---|---|
| `read_static_analysis` | `(path?: str) → dict` | Type errors and warnings from the configured analyzers (mypy and friends) |
| `read_lsp_diagnostics` | `() → dict` | LSP findings collected during the Tier 1 guard run — file, line, severity, message (undefined names, syntax errors, type mismatches, import errors) |
| `detect_dead_code` | `() → dict` | AST-based Python dead code: unreachable code, unused functions/imports, empty functions |
| `skylos_scan` | `() → dict` | Multi-language dead code / AI-mistake scan via the `skylos` binary (unused symbols, unreachable code), returned with a letter grade |

### Security / Sandbox (3 tools)

| Tool | Signature | Description |
|---|---|---|
| `scan_security` | `(path?: str) → dict` | Deterministic, syntax-aware ast-grep scan against the bundled CodeRabbit essential rules — hardcoded secrets, weak crypto, SQL injection, XSS, unsafe deserialization, and similar, without relying on the LLM |
| `sandbox_write` | `(key: str, content: str) → dict` | Write to an in-memory scratch dict |
| `sandbox_read` | `(key: str) → dict` | Read from an in-memory scratch dict |

**`mcp_call` is NOT implemented.** The MCP allowlist exists in config but the
evaluator does not expose an MCP bridge tool. Only these 12 tools (11 with
static analysis off) are available.

Tools backed by an external binary degrade with an `error` field rather than
skipping silently: `skylos_scan` returns `{"error": "skylos not installed — pip
install skylos"}`, and `scan_security` names either `ast-grep` or the missing
rule set (`~/.gitreins-rules/rules`, cloned from `coderabbitai/ast-grep-essentials`).
An error result is evidence the check did not run — never treat it as a clean
scan.

The scratch dict is also how a capped run recovers: an LLM that stores
`verified_<index>` entries there before the cap is hit gets a partial verdict
(see *When a cap is hit* above).


---

### Tool Details

#### `read_file(path, offset?, limit?)`

Reads a file relative to the repo root.

- **Path safety**: Rejects paths that escape the working tree via `os.path.realpath` check.
- **Large files**: Auto-truncates to first 400 lines when total chars > 12KB and no range was requested. Shows a truncation notice with total_lines and total_chars.
- **offset** (1-indexed): Start from a specific line. If `offset > total_lines`, returns an error.
- **limit**: Max lines to return. 0 (default) = no limit.

```json
// Read a specific range
{"path": "src/routes.py", "content": "...", "total_lines": 340,
 "total_chars": 12300, "shown_lines": 50, "has_more": true}

// File not found
{"error": "File not found: missing.py"}

// Path escape attempt
{"error": "Path outside working tree: ../../etc/passwd"}
```

#### `run_command(cmd)`

Runs a shell command with `subprocess.run(shell=True)`.

- **Timeout**: 30 seconds. Returns error on expiry.
- **Output truncation**: Capped at 4KB. Shows `[truncated]` notice if exceeded.
- **Return fields**: `cmd`, `exit_code`, `output` (or `error` on failure).

```json
{"cmd": "pytest tests/", "exit_code": 0,
 "output": "===== 5 passed in 0.45s ====="}

{"cmd": "pytest tests/", "exit_code": 1,
 "output": "FAILED test_auth.py::test_login ... AssertionError"}

{"cmd": "sleep 60", "error": "Command timed out after 30s"}
```

#### `search_pattern(regex, file_glob?)`

Grep-style regex search using `os.walk`.

- **Skip dirs**: `.git`, `venv`, `.venv`, `node_modules`, `__pycache__`, `.gitreins-sandbox`, `.pytest_cache` (and any hidden `.` dirs).
- **File size skip**: Files > 500KB are silently skipped.
- **200-match cap**: Results truncated at 200 matches with a `[truncated]` notice.
- **file_glob**: Optional `fnmatch` filter (e.g., `"*.py"`).

```json
{"regex": "def handle_", "matches": [
  "src/handlers.py:12: def handle_login():",
  "src/handlers.py:45: def handle_logout():"
], "count": 2}

{"regex": "(invalid", "error": "Invalid regex: (invalid"}
```

#### `read_diff()`

Runs `git diff --cached --stat` (staged) and `git diff --stat` (unstaged). No parameters.

```json
{"staged": "src/routes.py | 3 ++-\n1 file changed, 2 insertions(+), 1 deletion(-)",
 "unstaged": "(no unstaged changes)"}
```

#### `get_task_item(id)`

Returns the full task dict from the in-memory task index. Tasks are registered at the start of `evaluate()`.

```json
{"id": "task-42", "title": "Add login endpoint",
 "criteria": ["POST /login returns 200 on valid credentials",
              "POST /login returns 401 on invalid credentials",
              "Password stored as bcrypt hash"]}
```

#### `read_static_analysis(path?)`

Runs the analyzers configured under `guards.static_analysis_tools` against a
directory (the given path's parent, or the repo root) and returns their
diagnostics.

```json
{"diagnostics": [{"tool": "mypy", "file": "src/x.py", "line": 12, "severity": "error",
                  "message": "Incompatible types", "code": ""}],
 "count": 1, "tools_used": ["mypy"]}
```

Two guards on this tool: it returns
`{"error": "static_analysis_diagnostics is not enabled in .gitreins/config.yaml"}`
when the evaluator toggle is off, and
`{"diagnostics": [], "note": "No static analysis tools configured"}` when no
tool is configured. A tool that crashes contributes a diagnostic with
`severity: "error"` rather than aborting the call.

#### `read_lsp_diagnostics()`

Returns the diagnostics LSP tools (`pylsp` and friends) produced during the
Tier 1 guard run — no new LSP check is triggered, this is the cached Tier 1
result.

```json
{"diagnostics": [{"file": "engine/x.py", "line": 9, "severity": "error",
                  "message": "Undefined name 'foo'"}], "count": 1}
```

An empty list means LSP did not run for this evaluation (no server on PATH, or
the lane was skipped) — absence of diagnostics is not evidence of clean code.

#### `detect_dead_code()`

AST-based Python dead-code scan (reuses `engine.dead_code.DeadCodeDetector`),
grouped by category with at most 20 findings per category:

```json
{"total_findings": 3, "passed": false,
 "by_category": {"unused_function": {"count": 2, "items": [...]}}}
```

#### `skylos_scan()`

Shells out to the `skylos` binary (120s timeout, `--no-grep-verify`) for a
multi-language dead-code / AI-mistake scan, returning a letter grade plus
unused functions, unused imports and dead symbols. Missing binary →
`{"error": "skylos not installed — pip install skylos"}`; a nonzero exit →
`{"error": "skylos exited <code>", "stderr": "..."}`.

#### `scan_security(path?)`

Deterministic ast-grep scan against the CodeRabbit essential rule set — one
ast-grep invocation per rule file, because bulk loading aborts on rules stock
ast-grep cannot parse (those are skipped; the rest are aggregated). Findings
are SARIF-derived (`file`, `path`, `line`, `message`, `rule`). Two
infrastructure errors are reported instead of an empty result:
`{"error": "ast-grep not installed — cargo install ast-grep"}` and
`{"error": "gitreins security rules not installed (~/.gitreins-rules/rules —
clone coderabbitai/ast-grep-essentials)"}`.

#### `sandbox_write(key, content)`

Writes to `self._sandbox: dict[str, str]` — a plain in-memory dict. Cleared at the start of every `evaluate()` call.

```json
{"key": "checked-ready", "written": 5}
```

#### `sandbox_read(key)`

Reads from `self._sandbox`. Values > 4KB are truncated with a notice.

```json
{"key": "checked-ready", "content": "... evidence ..."}
```

---

## Deduplication

The evaluator tracks calls to prevent the LLM from repeating itself:

| Tool | Dedup Key | Tracked In |
|---|---|---|
| `read_file` | `path` string | `self._files_read: set[str]` |
| `run_command` | `cmd` string | `self._commands_run: set[str]` |
| `search_pattern` | `regex` string | `self._searches_done: set[str]` |

When the LLM repeats a call, the tool **still executes**, but a `_dedup_warning` field is injected into the result dict:

```json
{"path": "src/routes.py", "content": "...",
 "_dedup_warning": "You already used read_file with these arguments. See previous result above. Move on to unchecked criteria."}
```

The system prompt also reinforces this:

> Do not re-read the same file twice. Do not re-run the same command. Do not search for the same pattern twice.

`read_diff`, `get_task_item`, and sandbox tools are **not** dedup-tracked (they are idempotent or cheap). The diagnostics and security tools
(`read_static_analysis`, `read_lsp_diagnostics`, `detect_dead_code`,
`skylos_scan`, `scan_security`) are not dedup-tracked either — they re-run on
every call, and `skylos_scan` / `scan_security` shell out, so a repeat costs
real time. Only the three tracked tools inject a `_dedup_warning`.

## Tier 2 pre-screen (optional Jev pass)

Before the judge loop starts, `evaluate()` may run a **pre-screen**: one cheap
Jev call (`engine/prescreen.py` `run_prescreen`) that resolves the task's
criteria against the repo and returns per-criterion probability bands plus
disclosures. The result is injected into the judge prompt as **context only**
(`assemble_prescreen_task` — the block names the judge's authority explicitly,
because a confident number in a prompt is exactly the shape of a signal that
could quietly become a verdict). It can never skip the loop.

- **On/off:** `evaluator.prescreen` — default **`true`**. Set `false` to skip
  the pre-screen entirely (no Jev egress). There is no `prescreen` key in
  `GitReinsDefaults`; the evaluator's own read (`engine/evaluator.py:1077`)
  is the effective default.
- **Abstain:** any ABSTAIN — no criteria, every key refused, transport error,
  malformed answer — logs one warning line and continues with **today's
  normal evaluation path**: no injected block, no behavior change.
- **Forward hook:** a caller (pipeline/MCP) may pass a pre-computed
  `PrescreenResult` on the task dict under the key `prescreen`
  (`PRESCREEN_KEY`); it is used as-is. Nothing in the tree currently injects
  it — it is a hook for integrators.
- **Not the resolution gate's pre-screen:** this is the Tier 2 judge's
  optional Jev pass (`evaluator.prescreen`, default **true**). It is a
  different knob from `resolution.enabled.judge_prescreen` (default
  **false**), the resolution gate's tier-1.5 pre-screen surface — see
  `docs/jev-resolution-gate.md` and `docs/onboarding.md`. The resolution gate
  ships disabled; only an explicit `judge_prescreen: true` opens it.

## Judge token telemetry (`.gitreins/usage.jsonl`)

The pipeline appends one JSON line per evaluation step to
`<workdir>/.gitreins/usage.jsonl` (best-effort — a write error is swallowed and
never fails the evaluation):

```json
{"ts": 1757973600.42, "tokens_in": 41250, "tokens_out": 1863, "cache_read": 0, "cache_write": 0, "step": "ai_eval"}
```

The counters come from the evaluation's `EvalCap` and are cumulative for the
current context window, so:

- sum line-to-line **deltas** to get spend — the last line is a run total only
  when no compaction reset the window;
- **counters reset on compaction** (`reset_context_tracking`), so a later line
  can be smaller than an earlier one;
- the file carries no task id, model, or credentials — join it with
  `.gitreins/history/<date>/<hash>/verdict.json` by timestamp when you need
  per-task attribution.

The file is runtime state (gitignored by `install`/`init`), and it exists
because GitReins calls its own LLM client: judge spend never appears in the
telemetry of the agent that invoked the judge.

## Verdict Parsing

When the LLM stops making tool calls, its response is parsed by `_parse_verdict()`:
a markdown-fence strip, then ONE JSON strategy with a fail-closed default.

### Strategy 1: Strip Markdown Fences

If the response starts with ` ``` `, remove the fence markers (optional `json` language tag):

```
```json
{"verdict":"COMPLETE",...}
```
```

Stripped to raw JSON.

### Strategy 2: First Complete JSON Object

`json.JSONDecoder().raw_decode()` consumes exactly ONE JSON value starting at
the first `{`. Trailing text after that object — a duplicated verdict, an
echoed example, a trailing note — is ignored instead of poisoning the parse
(GR-GAP-059): the old first-`{`-to-last-`}` slice turned such trailing data
into an `Extra data` error and silently degraded to an empty-item verdict that
could no longer name which criterion failed.

Validates:
- `verdict` must be `"COMPLETE"` or `"INCOMPLETE"` (defaults to `INCOMPLETE` if invalid)
- `items` must be present
- Each item's `status` must be `"PASS"`, `"FAIL"` or `"NOT_VERIFIABLE"`
  (GR-178); anything else — including a missing field — defaults to `FAIL`
- A `NOT_VERIFIABLE` item rides through parsing with its optional
  `not_verifiable_reason` naming what would settle it

### No Keyword Fallback

An unparseable reply is NOT evidence of completeness (GR-168). The keyword
path this section once documented — the word `"complete"` (or `"all criteria"`
+ `"pass"`) in the text producing `COMPLETE`, with an EMPTY item list — is
removed: prose is not a verdict, and a parse failure means nothing was graded.
A parse failure has one outcome: `INCOMPLETE`, with the parse reason recorded
and the first 300 characters of the raw response in the summary, so the
persisted record explains itself instead of looking like a criterion failure.

### Verdict Schema

```json
{
  "verdict": "INCOMPLETE",
  "items": [
    {"criterion": "error-handling", "status": "FAIL",
     "detail": "No 401 for invalid credentials — routes.py:65 missing"},
    {"criterion": "tests", "status": "FAIL",
     "detail": "Missing 3 required tests — test_login.py only has happy-path"},
    {"criterion": "login-endpoint", "status": "PASS",
     "detail": "POST /login confirmed at routes.py:42-68"},
    {"criterion": "the new session cookie is read by the middleware",
     "derived": true, "status": "FAIL",
     "detail": "middleware.py:31 reads 'sid'; auth.py:70 writes 'session_id'"},
    {"criterion": "the OAuth popup renders in the browser", "status": "NOT_VERIFIABLE",
     "not_verifiable_reason": "code review alone cannot settle this — open the page and check the popup; a Playwright run against a staging URL would settle it"}
  ],
  "summary": "2 of 4 given criteria fail; 1 needs human review"
}
```

`"derived": true` marks a criterion the judge proposed itself (GR-176). It is
absent on given criteria and on every pre-GR-176 artifact. `NOT_VERIFIABLE`
(GR-178) marks a criterion code review alone cannot settle; it is never
counted as a pass. `COMPLETE` requires every item to be PASS; one non-PASS
item — FAIL, `NOT_VERIFIABLE`, derived or given — makes the artifact
`INCOMPLETE` even if the model wrote `COMPLETE`.

### Persisted verdict evidence (GR-184)

The persisted `verdict.json` carries the graded per-criterion evidence in its
top-level `items` field. `build_verdict_data` reads the judge's
`result.verdict`, and when that is unset — the staged-pipeline path, which is
every modern judge run, constructs its result without one — it falls back to
the pipeline's own verdict, where the graded evidence lives
(`stages.tier2` step data). Without that fallback every pipeline-run verdict
persisted `items: []` while the judge had graded and named its proof;
dashboards, quality gates and coverage readers of the items contract now see
the graded items. The legacy `result.verdict` path keeps its exact shape.

## State Lifecycle

1. **`evaluate()` called** — `_sandbox`, `_files_read`, `_commands_run`, `_searches_done` are cleared.
2. **Task prompt built** — criteria are injected as numbered items. LLM is told to call `get_task_item()` first.
3. **Loop runs** — one LLM call per turn, each turn appending tool results; iterations and tool calls are charged against `EvalCap` (see *Caps* above).
4. **Verdict or exhaustion** — the LLM stops calling tools → verdict parsed. Or a cap is hit → partial verdict from the sandbox if any criterion was recorded, otherwise INCOMPLETE with `Cap exceeded:`.
5. **Return** — `Verdict` dataclass with `verdict`, `items[]`, `summary`.

## Tier System

```
Tier 1: Static Guards (no LLM)
  ├── secrets (gitleaks and/or the built-in scanner)
  ├── lint
  ├── tests (full or diff mode)
  └── static analysis / LSP (only when configured and the tool is on PATH)
      ↓ PASS (DEGRADED skips are named; they block unless guards.allow_skips)
Tier 2: Agentic Evaluator (LLM)
  ├── reads code
  ├── runs tests
  ├── searches patterns
  └── delivers verdict
      ↓ PASS
git commit ✓
```

Tier 1 runs first because it's fast and free. Tier 2 only fires if Tier 1 passes.

## Tier 1 / Guard Parity Contract (DF-GITREINS-POC-16)

A green Tier 1 must mean the same thing the repo's own gate means:

> **`gitreins judge` Tier 1 grades the same check set, with the same commands,
> that `gitreins guard` grades on the identical tree.** If the guard would run
> lint and tests for this repo, Tier 1 runs lint and tests.

How it is enforced:

1. **One language-detection source of truth — `engine/lang_detect.py`.** The
   signature-file table, the source-extension fallback and the
   `language -> (lint_command, test_command)` map live there and nowhere else.
   Consumers: the judge's `tier1_plan` (`engine/pipeline.py`), the guard
   (`engine/guard_manager.py`) and `gitreins init`/`install`
   (`gitreins/cli.py`). Three independent detectors used to disagree — a plain
   `.py` repo was Python to `init` and language-less (secrets-only) to the judge.
2. **Detection order:** signature file → source-extension fallback (tracked +
   untracked-not-ignored files via `git ls-files`, else a bounded `os.walk`) →
   nothing. Test directories never satisfy the fallback (a tree whose only
   sources are tests has no product code to grade); tool/build dirs and
   dot-directories are pruned.
3. **Commands:** the tests step runs `guards.test_command` when configured,
   otherwise the detected language's default, resolved through the guard's own
   `_resolve_test_command` (so a configured `uv run pytest` on a machine
   without `uv` degrades to `python -m pytest` in both engines). `guards.lint:
   false` and `guards.test_timeout` are honoured exactly as before.
4. **Verdict semantics match the guard:** a missing linter binary is a SKIP
   (guard: "No linter found — skipped"), not a failure; a missing test runner is
   a FAILURE (non-zero exit).

### Loud degradation

When Tier 1 ends up *narrower* than the guard gate — genuinely nothing
detectable — the run is marked degraded instead of passing silently:

* the CLI prints a warning naming the skipped checks and the reason:

```
WARNING: coverage is secrets-only — lint, tests did not run (no language
detected in <workdir>); run `gitreins guard` for the full gate
```

* `verdict.json` carries the machine-readable marker on the tier1 stage:

```json
"tier1": {
  "passed": true,
  "coverage": "secrets-only",
  "degraded": true,
  "skipped_steps": ["lint", "tests"],
  "degradation_reason": "no language detected in /path/to/repo"
}
```

A non-degraded stage carries `"coverage": "secrets+lint+tests"` (or
`"secrets+tests"` when `guards.lint: false`) and no `degraded` key. The marker is
**additive**: a degraded stage may still be `passed: true` — that combination is
exactly what the marker is for.

### Reading a failing Tier 1 tests step (INT-FLAKE-2)

`exit_code` alone does not say **why** pytest ended, and the missing half is
the dangerous half. With `-x` (maxfail) **and** pytest-xdist, the master
raises xdist's own `Interrupted(KeyboardInterrupt)` as soon as maxfail is
reached, and pytest maps `KeyboardInterrupt` onto `ExitCode.INTERRUPTED` — so
a suite with a real failing test exits **2**, the same code an externally
signalled run exits (without xdist the same failure exits 1). Reading that `2`
as "the harness interrupted the run" cost a filed flake row and six verdicts
of wrong triage.

The tests step therefore records a classification next to the exit code:

```json
"steps": [
  {"id": "tests", "type": "script", "passed": false,
   "data": {"exit_code": 2,
            "pytest_outcome": {
              "kind": "maxfail",
              "detail": "real test failure(s): maxfail stopped the run after 1 failure(s) — pytest exit 2 here is xdist's Interrupted, not an interruption of the run; first: tests/test_x.py::test_broken",
              "first_failing_test": "tests/test_x.py::test_broken",
              "failures": 1,
              "interrupted": false}}}
```

`kind` is one of `passed`, `failed`, `maxfail`, `interrupted`,
`interrupted-unclassified`, `internal-error`, `usage-error`,
`no-tests-collected`, `unknown` (enumerated as
`engine.types.PYTEST_OUTCOME_KINDS`). Two rules of thumb:

* `maxfail` means **tests failed** — triage the failing test, do not re-run
  the judge looking for an environment problem. `interrupted` (a
  `KeyboardInterrupt` banner with no failing test) is the only kind that means
  the run was cut short from outside; `interrupted-unclassified` means the
  captured output is too short to say — capture more before concluding
  anything.
* The step keeps the **whole** captured output; bounding happens once at
  serialization (`MAX_STEP_EVIDENCE_CHARS`, head+tail, FAILED/ERROR lines
  hoisted). A head-only capture slice is what made the pre-fix record unable
  to name its own cause.

### Known residual divergence

`pytest` exit 5 ("no tests collected") is a pass-with-warning in the guard
(`_pytest_no_tests_benign`) but a failure in the judge's tests step, which
grades the raw exit code. Tier 1 is therefore *stricter* than the guard on a
test-less Python repo — never more permissive, which is the direction that
matters for a green verdict.
