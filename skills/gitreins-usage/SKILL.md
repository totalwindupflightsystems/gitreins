---
name: gitreins-usage
description: >-
  How to use the GitReins quality harness in this repo (and any repo it's
  installed in): task lifecycle, guards, LLM judge, MCP tools, and the known
  pitfalls that will bite you. Load this before committing or creating tasks.
version: 1.21.0
category: software-development
---

# GitReins Usage — Task Lifecycle, Guards, Judge, MCP

> **Reading the ids.** References like `DF-010`, `GR-GAP-055`, `POC-12` or `INT-CI-8` are rows on this project's own
> internal work board. They are kept so a claim can be traced to the incident that produced it;
> nothing in this skill requires knowing what they contain.

GitReins is a git-native quality harness: tasks with completion criteria, Tier-1
static guards (secrets/lint/tests) on every commit, and an agentic LLM evaluator
that judges task completion per-criterion. This repo (gitreins) both BUILDS
GitReins and uses it as its own quality gate (dogfood).

## Entry points

| Entry | What it is | Use when |
|---|---|---|
| `gitreins` CLI (`.venv/bin/gitreins`) | full harness | scripts, humans, non-MCP agents |
| `gitreins mcp-server` | MCP stdio server | AI agents with MCP tool access (`configure`, `task.create`, `task.start`, `task.complete`, `task.list`, `task.get`, `task.delete`, `commit`, `guard.run`, `judge.evaluate`, `judge.status`, `quality.status`, `propagate`, `context.resolve`, `repo.init`) |
| pre-commit hook (`.git/hooks/pre-commit`) | runs `gitreins guard` | every `git commit` — cannot be skipped via `--no-verify` for code changes (AGENTS.md) |
| `gitreins report` | verdict history browser | after judge runs |

## Quick workflow (the right way)

```bash
# 1. Create a task with explicit, verifiable criteria
gitreins task create my-task "Do the thing" \
  "file X exists with feature Y" "tests pass"

# 2. Mark in progress, do the work
gitreins task start my-task
# ... implement ...

# 3. Run the judge — agentic LLM evaluates each criterion
gitreins task complete my-task        # triggers evaluation

# 4. Commit — the hook runs Tier 1 guards and BLOCKS on failures
git commit -m "feat: done"
# or: gitreins commit "feat: done"    # same guard, explicit

# 5. Browse verdicts
gitreins report
```

MCP agents: `task.create` → `task.start` → (work) → `task.complete` → `commit`.
The MCP `commit` tool runs guards first and rejects the commit if they fail.

## Guards (Tier 1) — what blocks, what warns

- **secrets** (BLOCKS): gitleaks first, built-in regex scanner fallback. Covers
  sk-/ghp_/glpat-/AKIA/AIza/slack/JWT/password patterns; whitelists common
  false positives (os.getenv, ${VAR}, placeholders).
- **lint** (WARNS): ruff. `*.md` docs-only changes are exempt in practice.
- **tests** (BLOCKS): full or diff mode. Diff mode maps changed files to test
  files by basename; config changes / unmapped files → full suite fallback.
- Config: `.gitreins/config.yaml` → `guards:` (secrets/lint/tests/test_mode/
  test_command/test_timeout). Test command here: `uv run pytest -x --tb=short`,
  timeout 900s (full suite takes ~11 min — don't lower the timeout).

## Judge (Tier 2) — agentic evaluator

- `task complete` runs the evaluator automatically; `gitreins judge <id>` standalone.
- Reads files, runs tests, delivers per-criterion PASS/FAIL, persists verdicts to
  `.gitreins/history/` (git-stored).
- LLM config: `GITREINS_LLM_BASE_URL` / `GITREINS_LLM_API_KEY` / `GITREINS_LLM_MODEL`
  (fallback: OPENAI/ANTHROPIC/DEEPSEEK keys). Model default: deepseek-v4-flash.
- Caps: `evaluator:` config or `GITREINS_MAX_ITERATIONS`, `GITREINS_MAX_TIME`,
  `GITREINS_MAX_INPUT_TOKENS`, `GITREINS_MAX_OUTPUT_TOKENS` env (highest priority).
  For quick tasks bound them (e.g. `GITREINS_MAX_ITERATIONS=12 GITREINS_MAX_TIME=8m`).
- `judge.evaluate` MCP tool accepts eval_cap like `"20/5m/200k/50k"`.

## Pitfalls (learned the hard way — 2026-08-03 dogfood run)

1. **`gitreins init` writes a broken `.gitleaks.toml`** — allowlist contains invalid
   regexes (`*.log`, `*.egg-info/`, `*.spec.md`, `*.md`). If gitleaks is installed,
   it PANICS on every run → `✗ secrets — ○` → commits blocked. Fix: edit those
   entries to `.*\.log` etc., or delete the file (built-in scanner runs). Generator
   fix tracked as task (see board / findings in tasks).
2. **Bare `pytest` may not import your root package** (pytest 9 importlib mode).
   If `gitreins guard` says `✗ tests` but `python3 -m pytest` passes, add
   `[pytest] pythonpath = .` to `pytest.ini`/`pyproject.toml`, or change
   `test_command` to `python3 -m pytest -x --tb=short`.
3. **Guard summaries truncate failure output** (last 2000 chars, summary shows the
   FIRST line). When a guard fails, re-run the failing command yourself to see the
   real error.
4. **`gitreins init` reports `Language: unknown` for plain-Python repos** without
   pyproject.toml — add one first so Python exclusions/tuning apply.
5. **Never commit `.gitreins/tasks.yaml`** — local state. Add `__pycache__/` and
   `.venv/` to your own `.gitignore` before the first `git add -A`.
6. **Never use `os.kill()`/`os.killpg()` without PID validation** in this codebase
   (`int(mock.pid) == 1` kills init — see AGENTS.md, engine/lsp.py:408-428).
7. **MCP `judge.evaluate`/`task.complete` calls time out at 300 s** while the
   server-side evaluation keeps running (tier-1 runs the full suite; this repo's
   suite is ~11 min). For slow-suite repos: run the judge via CLI (`gitreins task
   complete <id>`) or in the background and poll `.gitreins/tasks.yaml` / history.
8. **MCP `commit` refuses while any task is `in_progress`** — "Tasks still in
   progress — complete or delete them first". Complete (judge) the task first, then
   commit. The pre-commit hook does not have this rule.
9. **`gitreins report` only sees verdicts on the history ref** — with
   `history.storage: git`, verdicts commit to a separate ref (`refs/gitreins/history`
   since POC-52; older repos also have them on the legacy `gitreins` branch, which the
   reader still checks); on `main` the report says "No verdict history found" when
   neither ref is readable. Read the verdict files via
   `git show refs/gitreins/history:.gitreins/history/...`.
10. **PyPI is 11 days behind HEAD (2026-08-14): 0.11.0 predates the DF-001
    gitleaks-regex fix.** `pip install gitreins` → `gitreins init` writes a
    BROKEN `.gitleaks.toml` (bare `*.log` globs) → `gitreins guard` = `✗ secrets
    — ○` forever. Fix: use the repo `.venv/bin/gitreins` (HEAD) for real work,
    or fix the generated config by hand; track the release in DF-010. Always
    verify a dogfood target by what's ON PYPI, not just repo HEAD — a green
    repo can ship a broken package for weeks.
11. **The pre-commit hook calls bare `gitreins` — PATH shadowing runs a
    DIFFERENT version.** On the machine this was found, an unrelated board venv
    (carrying gitreins 0.8.1) preceded `.venv/bin` (0.11.0) on PATH, so the hook
    silently ran 0.8.1 and let real `sk-`/`ghp_` secrets through. Before
    trusting a commit gate: `which gitreins` from the hook's perspective, or
    prepend the target venv: `PATH="$HOME/<repo>/.venv/bin:$HOME/go/bin:$PATH"`.
12. **gitleaks (default rules AND the generated config) reports `no leaks
    found` for `sk-...` and `ghp_...` patterns** — the built-in regex scanner
    catches both, gitleaks doesn't. "gitleaks clean" is not proof of clean;
    the guard's binary coverage (gitleaks-first vs fallback) is a known hole
    (DF-012).
13. **GR-099 is correctly blocked (pydantic 2.13.4 pins pydantic-core==2.46.4
    exactly; `pip install gitreins pydantic-core>=2.47.0` → ResolutionImpossible)
    — do NOT re-verify it every tick.** Park it with a recheck date; idle
    audits should skip recently-verified blocked tasks (DF-013).

## Fresh install on PyPI 0.12.0 (2026-08-27 dogfood run) — what changed

Verified against the RELEASED wheel in a fresh venv, not repo HEAD:

- **0.12.0 is on PyPI** (08-14) — the 11-day release lag (pitfall 10) is over.
  BUT the wheel's `engine/version.py` statically says 0.11.0 → every command
  prints `Update available: 0.11.0 → 0.12.0` on the already-current install
  (DF-015). `gitreins --version` is NOT trustworthy on the 0.12.0 wheel.
- **The pre-commit hook now pins the installing binary's absolute path**
  (pitfall 11 fixed in the wheel) — no PATH shadowing on fresh installs. If
  the venv moves later, the hook fails with `command not found` (confusing
  but loud).
- **DF-001 gitleaks-regex fix is in the wheel** — a fresh `.gitleaks.toml`
  is valid; gitleaks runs without panicking (pitfall 1 closed for fresh
  installs).
- **Secrets scan reports only the FIRST finding per file** (DF-016): a file
  with `sk-` AND `ghp_` shows one finding. Each pattern is caught in
  isolation. Don't trust "N finding(s)" as the full count for a file.
- **uv on PATH + root-package layout still breaks the tests guard** (DF-017):
  init writes `uv run pytest -x --tb=short`, which cannot import root
  packages (no `pythonpath`). If guard fails with a bare pytest summary,
  run `uv run pytest` yourself and add
  `[tool.pytest.ini_options] pythonpath = ["."]` to pyproject.toml.
- **Guard failure output still won't tell you WHICH test failed** (DF-018) —
  it shows only the last pytest summary line. Re-run pytest directly to see
  failures; MCP `guard.run` returns the full pytest log.
- **init claims "Static analysis: enabled (mypy, pyright)" but writes no
  tools** (DF-019) — the guard no-ops. Don't assume mypy/pyright run.
- Tier-2 judge on a tiny repo: ~3.5 min, evidence-cited per-criterion PASS
  (deepseek-v4-flash). MCP `guard.run`/`judge.evaluate` accept a `workdir`
  param for cross-repo use — verified against an external repo.

## Config reference (quick)

```yaml
guards: { secrets: true, lint: true, tests: true, test_mode: diff,
          test_command: "uv run pytest -x --tb=short", test_timeout: 900 }
evaluator: { max_iterations: 200, max_time: 45m, max_input_tokens: 10M,
             max_output_tokens: 1M, tool_call_weight: 0.1, fast_track: auto }
defaults: { model: deepseek-v4-flash }
```

## Verifying a run is healthy

```bash
PATH="$HOME/go/bin:$HOME/gitreins/.venv/bin:$PATH" gitreins guard   # must PASS
gitreins task list                                                      # board state
gitreins report -n 3                                                    # recent verdicts
```

More detail: `docs/dogfood/2026-08-03-integration.md` (real-use report),
`docs/dogfood/2026-08-14-integration.md` (PyPI consumer path),
`docs/dogfood/2026-08-27-integration.md` (fresh 0.12.0 wheel path),
`docs/dogfood/2026-09-15-integration.md` (fresh-machine bunker leg + HEAD consumer leg),
`docs/dogfood/2026-09-16b-integration.md` (0.13.0 wheel-verification run),
`docs/dogfood/diagnostics.md` (build/error trail).

## Disposable verification — worktree (2026-09-15: verify claims in clean trees)

Throwaway checkouts under `.disposable/`, from HEAD (WORKTREE-006; on the PyPI
wheel since 0.13.0 — see pitfall 14):

```bash
gitreins worktree fresh --cmd ".venv/bin/python -m pytest tests/test_version.py -q" --json /tmp/wf.json
gitreins worktree repro  --cmd ".venv/bin/python -m pytest tests/test_config.py -q" -k 3 --concurrency 2 --json /tmp/wr.json
gitreins worktree dogfood --skip-judge --json /tmp/wd.json   # init+task+guard+judge flow in a throwaway tree
```

- `fresh` = one clean tree; `repro -k N` = N copies (catches flaky/order-dependent
  tests); `dogfood` = the harness's own self-test. Exit 0 pass, 1 command failure,
  2 infrastructure. JSON records match `docs/cli-reference.md` shapes.
- `worktree dogfood --skip-judge` passes even on pylsp-less machines (clean config
  → diff mode) — use it as the quick sanity check that dodges pitfall 15.

## QA run ledger — where QA verdicts land (0.13.0+)

Every QA run records its own outcome, so the verdict outlives the reaped tree
and the gitignored registry:

```bash
gitreins qa list --json          # newest runs: verdict, cells, exit code, commit
gitreins qa record --project <repo> --kind bunker --verdict PASS --exit-code 0 \
  --cell launch=OK --evidence /tmp/evidence.jsonl --note "fresh-system battery"
```

- `worktree fresh|repro|dogfood` append their own row (`kind` = fresh/repro/dogfood);
  `qa record` is for a run produced outside the harness — a fleet QA lane, a
  bunker battery, a manual audit.
- Rows carry the fleet QA-ledger keys (`ts`, `project`, `status`, `cells`,
  `findings`, `evidence`, `note`) plus harness extras (`kind`, `verdict`,
  `run_id`, `exit_code`, `commit`, `harness_version`, `detail`). The two schemas
  are merged on purpose: a consumer that already parses fleet QA ledgers reads a
  harness-written one with no translation layer.
- Location: `GITREINS_QA_LEDGER` (a file, or a directory) > `qa_ledger.path` in
  `.gitreins/config.yaml` > `<repo>/.gitreins/qa-ledger.jsonl`.
  `qa_ledger.enabled: false` stops recording — announced on stderr, exit 1, never
  a failure of the run it records.
- `gitreins report` prints a QA block after the task verdict history.
- **ALWAYS pass `--verdict` (and `--exit-code`).** Omitting both writes
  `"status":"unknown","verdict":"UNKNOWN"` with exit 0 (measured 2026-09-20b on
  HEAD and on the 0.14.0 wheel), although `docs/cli-reference.md` says they
  default to "a passing verdict". An UNKNOWN row renders with neither a tick nor
  a cross, so it is indistinguishable from an undecided run — POC-29.
- `--evidence <path>` is stored verbatim **without checking the path exists**
  (exit 0, dangling pointer). Verify the path yourself before recording — POC-29.
- `max_entries` (default 1000) keeps the newest rows, and the eviction is silent:
  at a full ledger, the next `qa record` still prints "recorded" and exits 0 while
  the count stays put — POC-32. Raise the cap before a long battery.
- `gitreins install` does **not** add `.gitreins/qa-ledger.jsonl` to the consumer's
  `.gitignore` on the **0.14.0 wheel** (only this repo's own .gitignore has it), so a
  `git add -A` commit will sweep fleet QA rows — agent ids, server names, evidence
  paths — into user history. Add the ignore yourself — POC-31. Fixed at HEAD
  (2026-09-21): the installer's `GITREINS_GITIGNORE_ENTRIES` template carries the
  entry, so a wheel built from HEAD needs no manual line.

## Driving the MCP server as a real client (2026-09-20 dogfood run — verified at HEAD 0.14.0)

No SDK needed. `gitreins mcp-server` speaks line-delimited JSON-RPC 2.0 on stdio:

```python
p = subprocess.Popen(["gitreins", "mcp-server"], cwd=repo,
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE, text=True, bufsize=1)
# handshake: initialize -> notifications/initialized -> tools/list
# tool call: {"jsonrpc":"2.0","id":N,"method":"tools/call",
#             "params":{"name":"task.create","arguments":{...}}}
# result payload = json.loads(resp["result"]["content"][0]["text"])
```

Client-side rules the hard way:

- **Tool errors live INSIDE the result text** as `{"error": "..."}` — only unknown tools
  (-32601) and handler crashes (-32000) are JSON-RPC errors. Always check the parsed payload
  for an `error` key.
- **Poll `judge.status` until `status` is `"complete"` or `"error"`** — there is no
  `running` boolean anywhere in the payload (POC-24). "Poll until running == false" loops
  forever. The background judge takes minutes (deepseek-v4-flash: ~7 min for a 6-test task).
- **The background judge survives your process.** Jobs persist to
  `~/.local/share/gitreins/jobs/` with their own workdir+pid; the next `judge.status` from
  any server instance resumes an orphaned job. A per-tool-call server pattern works.
- **MCP-judged verdicts are NOT browsable** (POC-23, open at 0.14.0): the async path never
  writes `.gitreins/history/`, so `gitreins serve`/`report` show nothing for MCP-driven
  runs. The full verdict lives in `~/.local/share/gitreins/jobs/job-<id>.json`. Read it
  from there until POC-23 lands.
- The live `tools/list` is the wire truth — 15 dot-named tools as of 0.22.0
  (`configure`, `repo.init`, `task.create`, `task.start`, `task.complete`,
  `task.list`, `task.get`, `task.delete`, `commit`, `guard.run`,
  `judge.evaluate`, `judge.status`, `quality.status`, `propagate`,
  `context.resolve`). `docs/mcp-api.md` documents the same 15 (tool catalog
  §1–§15) — but earlier dogfood runs verified it at 12/13 tools, and the
  registry moves faster than the docs table; when a name is not in the docs,
  verify it against the server's `tools/list`, not this skill.
- The `commit` tool runs Tier 1 in-process and returns the guard output inside the tool
  result — and it refuses while any task is in_progress. Land work: complete/delete tasks
  first, then commit.

## Pitfalls 14–17 (2026-09-15 dogfood run)

14. **(Updated 2026-09-18) PyPI wheel vs HEAD — 0.14.0 IS the wheel to trust now.**
    0.14.0 (2026-09-18) carries everything 0.13.0 shipped (worktree subcommand,
    POC-3/D init persistence, POC-16 multi-finding secrets, DF-011 hook pin, POC-10
    exit codes, correct --version) plus the fixes the 0.13.0 wheel still lacked: the
    runnable `python -m gitreins` form the installed hook pins (a 0.13.0 wheel dies
    with `No module named gitreins.__main__` and blocks every commit), a truncated
    `.gitreins/tasks.yaml` reported and preserved instead of loading as a silent
    partial list, zero-work guard skips reported as a DEGRADED PASS instead of a
    vacuous green, and an MCP `initialize` that reports the installed release and
    negotiates a protocol revision.
    Older 0.12.x wheels lack all of these (POC-7). Still missing from ANY wheel AND
    HEAD: the judge tier1 tests/lint gap (pitfall 20).
15. **`task complete` fails in fresh consumer envs: the pylsp test trap (POC-6).**
    If `.gitreins/config.yaml` is dirty (init just edited it), the tier1 tests step
    runs the FULL suite; `tests/test_lsp.py` FAILS (not skips) where pylsp is not
    installed, so the whole task FAILS although criteria and judge PASS.
    Workarounds: `uv pip install python-lsp-server` in the env that runs
    `task complete`, commit/revert the config before completing, use a clean
    checkout (diff mode), or `--skip-tier2` when Tier 1-only is intended.
16. **Tier1 failure evidence in `task complete` is 500 head-chars (POC-8)** —
    pytest prints failing test names at the END, so the stored output never names
    the failure. Re-run the suite yourself (`pytest -n 4 --maxfail=1 -q`) or call
    MCP `guard.run` (full logs) to see what actually failed.
17. **Fresh minimal machines can't follow the README quickstart.** No pip/pipx/
    sudo and `python3 -m venv` broken (no ensurepip) on bare Debian 13.
    Working no-root path: `curl -LsSf https://astral.sh/uv/install.sh | sh && uv tool
    install gitreins` (5 s; hook pin + secrets multi-finding fixes verified on
    that wheel).

## Pitfalls 18–20 (2026-09-16b qa-lane run — verified on the 0.13.0 wheel + HEAD)

18. **Fresh Debian 13 machines: the README's literal `pip install gitreins` hits the
    PEP-668 wall** (externally-managed environment; pip 25+). Working quickstart:
    `python3 -m venv ~/.venvs/gr && ~/.venvs/gr/bin/pip install gitreins` → working
    CLI in ~13 s. Also budget for `pip install pytest` in that same venv — the tests
    guard shells out to `pytest` and fresh venvs don't have it (`✗ tests — pytest:
    not found`). The wheel is py3-none-any; version self-report is correct on 0.13.0.
19. **A green `✓ secrets` badge does not name its scanner — coverage differs by
    machine (POC-15).** gitleaks' official github-pat rule requires the exact 40-char
    token shape (36-char suffix); the built-in regex fallback is looser in some spots
    and stricter in others. A shape-strict `ghp_` token FAILs guard only where
    gitleaks is installed/on PATH. When auditing, check which scanner actually ran
    (the fallback warning prints only when gitleaks is MISSING). And when building
    canary fixtures: generate exact-shape tokens programmatically — a hand-typed
    33-char `ghp_...` correctly passes both scanners and will fabricate a P0.
20. **Judge tier1 is secrets-only — it does not run tests or lint (POC-12, still
    open).** `task complete` / `gitreins judge` PASS a tree with staged failing tests
    (verdict.json `stages.tier1.steps == ['secrets']`). The 09-15 "fixed at HEAD"
    note was wrong — the scratch repo had untracked secrets, and the judge scans the
    whole worktree (guard scans staged scope), so the secrets step failed and masked
    the gap. Rule: judge = criteria + secrets; gate merges on guard (hook/CI), never
    on judge exit code alone.

## commit-msg audit — OFF until you declare a stage (2026-09-20b dogfood run)

`gitreins install` does **not** install a commit-msg hook (docs/cli-reference.md says
so; verified on a fresh box — only `pre-commit` exists). You create it:

```bash
cat > .git/hooks/commit-msg <<'HOOK'
#!/usr/bin/env bash
exec gitreins commit-audit
HOOK
chmod +x .git/hooks/commit-msg
```

**That hook only runs the audit when a stage is declared and armed for
`commit-msg`.** `gitreins install` + `init` write no such stage, so
`commit-audit "any message"` prints the named skip line and exits 0 — no audit:

```
commit audit: no pipeline stage with type commit_audit for trigger commit-msg — audit NOT run
```

Declare the stage, and put `mode` where you mean it:

```yaml
pipeline:
  stages:
    - id: commit_audit
      type: commit_audit
      on: [commit-msg]
      mode: block            # stage level — most specific, wins over everything

defaults:                    # wins only when the stage sets no `mode`
  commit_audit:
    mode: warn

commit_audit:                # legacy placement — still honored, lowest precedence
  mode: block
```

- `mode` precedence (highest first): `pipeline.stages[].mode` →
  `defaults.commit_audit.mode` → top-level `commit_audit.mode` → `warn`.
  All three placements are live; before DF-GITREINS-POC-30 only the top-level
  key was read (`_load_commit_audit_config` returned `cfg.get("commit_audit", {})`),
  so a stage-level `mode: block` stayed "(Warning only — commit will proceed)"
  with exit 0 and `defaults.commit_audit.mode` was dead config entirely.
- Only `block` exits 1 ("(Commit BLOCKED — fix message or set
  commit_audit.mode=warn)"); `warn`/`suggest` report and exit 0. A value outside
  `warn`/`block`/`suggest` is ignored at that level and resolution continues.
- Once reachable the audit is genuinely good: it cites the staged diff by name
  ("the diff adds a new file f.md … the message does not mention adding
  documentation") rather than emitting generic style advice.
- It needs an LLM credential and skips on a `gitreins.skip-tier2` trailer.

## Disposable batteries need `.coding-hermes/board/` (2026-09-20b)

`worktree fresh|repro|dogfood` raise

```
WorktreeResolutionError: canonical board directory does not exist:
  <repo>/.coding-hermes/board; create .coding-hermes/board in the main checkout
```

with a raw traceback and exit **1** (the doc page reserves exit 2 for infrastructure
failures) unless that directory exists — it is the Hermes fleet scheduler's board
layout, not anything `gitreins install` creates, and no user-facing doc lists it as
a prerequisite. `mkdir -p .coding-hermes/board` and the same command passes
(`fresh: exit 0 in 0.191s`) and self-records in the QA ledger — POC-27.

## Pitfalls 21–25 (2026-09-20b run — QA ledger / commit audit / fresh machine)

21. **The documented `qa record` default is not what runs (POC-29).** Neither
    `--verdict` nor `--exit-code` → `status: unknown`, `verdict: UNKNOWN`, exit 0.
    Always pass both. `--evidence` is also accepted for a path that does not exist,
    so the audit trail can point nowhere; validate it yourself.
22. **Ledger rotation is silent (POC-32).** At `max_entries` the next record exits 0
    and the oldest row is dropped with no message. With the default 1000 that is
    minor; for a shared fleet ledger (`GITREINS_QA_LEDGER` → one path, many
    projects — the configuration the docs recommend) it means anyone's next write
    can truncate history invisibly.
23. **The QA ledger is not gitignored in consumer repos (POC-31).** `install` covers
    `tasks.yaml`, `config.yaml.bak`, `usage.jsonl`, `logs/` — not
    `qa-ledger.jsonl`. A `git add -A` commit lands the rows (agent, server,
    findings, evidence paths) in user history. Add `.gitreins/qa-ledger.jsonl` to
    `.gitignore` in every repo that records QA. Fixed at HEAD (2026-09-21): the
    installer's template now carries the entry.
24. **A fresh-machine venv must be ACTIVATED before guard/commit (POC-28).** On bare
    Debian: PEP-668 blocks the README's `pip install`; the venv path works (32 s);
    but `gitreins guard` from the unactivated venv — even with pytest installed
    *into that venv* — fails `✗ tests (full) — /bin/sh: 1: pytest: not found`
    (the guard shells out via `sh -c` with the ambient PATH), and the README's
    documented first commit is **blocked**. `source .venv/bin/activate` first, then
    `Tier 1: DEGRADED PASS`, `✓ tests`, exit 0, commit lands. Same class as the
    uv-runner fallback the 0.14.0 notes fixed — it just does not cover the
    interpreter that launched gitreins.
25. **Before filing "command X is broken", check whether it needs a declared stage
    or config placement.** Three of this run's four surfaces were *inert*, not
    broken, and the difference is one YAML block. Read
    `engine/pipeline.py:253` (stages) and `_load_commit_audit_config` (top-level
    `commit_audit`) before concluding a capability is missing — and prefer
    `gitreins <cmd> --help` plus a controlled re-run over a confident bug report.

## The resolution gate — resolve / preflight / context.resolve (2026-09-23 dogfood run 7 — verified at 0.15.0)

The v0.15.0 flagship answers "does the repo already answer this?" (the Jev resolution
gate, JEVRES-001..006, spec docs/jev-resolution-gate.md).

**Pitfall 26 — every surface ships OFF, and nothing but this skill says so (POC-35).**
`surface_enabled()` (engine/resolution.py:238-260) requires an explicit block in
`.gitreins/config.yaml`; absent/empty/wrong-typed all mean disabled, and the first
flagship call dies in ~0.1s with `abstain_reason: surface-disabled`. The error's hint
points at a nonexistent "docs/jev-resolution-gate.md §9". The fix that works:

```yaml
resolution:
  enabled:
    cli: true
    mcp: true
    predispatch: true
```

**Pitfall 27 — the gate keeps no record of what it told you (POC-36).** Verdicts are
never persisted: no .gitreins/history entry, no usage.jsonl line, nothing in
`gitreins report`/`serve`. If you need the verdict later, capture `--json` output
yourself. The records themselves are excellent (cost_usd, tokens, manifest, model
build, attempts) — they just evaporate.
*(Stale as of the POC-36 fix: a real band IS filed in `.gitreins/history` with
`source: cli|mcp|predispatch` plus one `step: "resolution"` usage row, so `report`
and `serve` show it. An ABSTAIN still writes nothing.)*

**Pitfall 28 — two JSON shapes for one gate (FIXED in POC-37).** In 0.15.0
`resolve --json` → the verdict object (verdict/probability/manifest/…), while
`preflight --json` → a dispatch RECORD {band, decision, probability, missing_kind,
question, abstain_reason, verdict_json} where `verdict_json` was an embedded JSON
STRING you had to parse twice; scripts keyed on `verdict` found nothing in a
preflight record and had to fall back to `band`. Since DF-GITREINS-POC-37 the
record is {band, decision, probability, missing_kind, question, reason,
demotion_reason, abstain_reason, **verdict**}, with `verdict` the SAME object
`resolve --json` prints (`ResolutionVerdict.to_dict()`) — one shape, one parse on
both surfaces. (`demotion_reason` is additive, JEVRES-007: null unless the
evidence floor demoted a ≥0.85 probability — see pitfall 62.)

Verified behavior worth trusting (measured live, 0.15.0): real discrimination on real
premises — true premise → RESOLVED 0.85 / skip-dispatch; open premise → UNRESOLVED
0.29 / dispatch; nonsense question → 0.05; `--budget 2000` enforced (1963 est tokens,
1-file manifest) and the verdict IMPROVED to 0.92 (precision beats volume); truncation
always disclosed (`clipped` + `chars_dropped`); resolve fail-CLOSED (dead transport →
ABSTAIN exit 1, named reason+action — rehearse with
`HTTPS_PROXY=http://127.0.0.1:9`, NOT by touching real keys); preflight fail-OPEN
(ABSTAIN → exit 0, decision dispatch, reason carried); MCP `context.resolve` live on
the 13-tool surface (client notes in the MCP section — remember: the initialized
notification gets NO response). Exit codes exactly as documented. Cost ≈ $0.0005/call;
~2.3s warm (hyperfine 10 runs). Doc shapes: mcp-api.md §13 documents the tool; the CLI
sections are §15 (resolve) / §16 (preflight).

## The security-scan guard — the Antares CVE scanner (2026-09-23b run 8 — verified at 0.15.0)

`gitreins security-scan` localizes known CVEs against staged Python (opt-in).
Heuristic mode (default; no ML deps) matches keyword lines ("CVE", "injection",
"exploit", "unsafe", "deserialization", "hardcoded", "vulnerability" —
`engine/antares.py:48`) and emits `CVE-SIMULATED conf=0.00` findings; ML mode
(`--force-ml`) needs huggingface_hub AND transformers and runs Antares-1b locally.

**Pitfall 29 — the README's config home is DEAD for the guard (POC-38).**
The README/cli-reference/onboarding block puts `security_scan:` under
`defaults:` — that is where the manual CLI reads it (`cli.py:2941`). The
commit-gate guard reads **`guards.security_scan.enabled`**
(`guard_manager.py:950`). Following the README verbatim → `Tier 1 Guards:
PASS` with NO `security_scan` line — the guard you enabled never runs, and
nothing tells you. The working shape (verified locally + on a fresh bunker
box; proven both shapes side-by-side):

```yaml
defaults:
  security_scan:        # feeds ONLY `gitreins security-scan`
    enabled: true
guards:
  security_scan:        # feeds the `gitreins guard` gate — the documented one is dead
    enabled: true
  secrets: true
  lint: false
  tests: false
```

Verify enablement by the LANE LINE (`✓/✗ security_scan ...`), never by the
PASS header — a silently-absent lane looks like success.

**Pitfall 30 — `min_confidence` is a no-op on findings (POC-39).** It filters
only the CVE advisory FEED (`cve_feed.py:221`). Heuristic findings are
hard-coded conf 0.0 (`antares.py:258`) and the guard fails on ANY finding
(`guard_manager.py:2416`) — so the word "injection" in a COMMENT fails a real
commit at the documented `min_confidence: 0.7`. Until POC-39 closes, keep the
keyword vocabulary out of comments, or treat the lane as a canary not a filter.
It starts meaning something only with the ML stack installed (real inference
carries model confidences).

**Pitfall 31 — ML-mode dep hint is half-written (POC-40).** `--force-ml`'s
error names only `huggingface_hub` (the DOWNLOAD dep); inference additionally
needs `transformers`. Install both up front: `pip install huggingface_hub
transformers`. The guard-path config keys `model:`/`cve_source:` are read by
nothing on the guard path (scanner constructed bare, `use_ml=False`
hard-coded, `guard_manager.py:2395`) — ML on the GUARD path is not reachable
via config at all today; `--force-ml` on the CLI is the only way in.

Measured trust (0.15.0, fresh repo): exit codes 0/1/2 exactly as the README
table promises (verify with `${PIPESTATUS[0]}` — `$?` after a pipe lies);
text and json findings agree line-for-line; 0.096s warm per staged scan, no
model download, no network in heuristic mode; gitleaks-absent degradation
names the fallback and keeps the secrets lane honest. Fresh-box install: 20s
pip venv install → guard reproduces the finding end-to-end on bare Debian.

## The Go guard lane (2026-09-23c run 9 — verified at 0.15.0, HEAD beda743)

`gitreins init` on a repo with `go.mod` detects Go reliably and writes the lane's
defaults (Python lanes correctly off):

```yaml
guards:
  secrets: true
  lint: false        # Python lint — no-op on a Go repo
  tests: false       # Python tests — no-op
  test_mode: full
  go:
    build: true      # go build ./...
    lint: true       # golangci-lint, falling back to go vet (see pitfall 30)
    tests: true      # go test -count=1 -short ./...
  allow_skips: true
```

What actually works: a **staged** uncompilable `.go` file FAILs the run (all
three lanes), exit 1, and the pre-commit hook refuses the commit with the real
compiler text; `guards.go.lint: false` / `guards.go.tests: false` really do drop
those lanes; a no-scope run is honest in the log (`No Go files staged`) and does
not crash. Whole-run cost on a small repo: ~0.8s warm (nothing worth optimizing).

**Pitfall 29 — a lane's SCOPE must be the scope it graded (POC-42, fixed).**
The Go lanes originally graded the INDEX: `_changed_go_files`
(`engine/guards.py`) fell back to `git diff --cached` whenever the caller passed
no scope, and `GuardManager._scope_files_or_none()` passed `None` for every
scope except `working-tree`. With an empty index all three lanes returned
`passed=True, output="No Go files staged"` **before running any tool** — in
`--full`, and in a bare `gitreins guard` — so a Go tree that does not compile
printed `Tier 1 Guards: PASS` / `✓ go_build — ok` and exited 0. Fixed:
`GuardManager._go_scope_files_or_none()` now resolves the scope — an explicit
`--scope working-tree` hands over the collected set, a non-empty index of `.go`
files keeps the lanes' own index discovery (byte for byte, what the pre-commit
hook grades), and otherwise `--full` hands them the whole-tree listing
(`_tree_go_files`, the Go twin of `_tree_python_files`). The general lesson
outlives the fix: a lane whose scope was empty must SAY so — `No Go files
staged` (the index was the scope) vs `No Go files in scope` (a working-tree or
whole-tree scope held none) — and that is now a SKIP (`~ go_build — skipped
(...)`), never `✓ ... ok`. `gitreins guard --scope working-tree` remains the
escape hatch when the files you care about are neither staged nor committed.
(The judge's Tier-1 `tests` step sees the file that the guard missed — guard and
judge disagree on the same tree, POC-12/POC-16's class.)

**Pitfall 30 — `✓ go_lint — ok` may mean "golangci-lint found things and
`go vet` disagreed" (POC-43).** `engine/guards.py:111-147` treats **any**
non-zero golangci-lint exit as "linter unavailable" and falls through to
`go vet ./...`, whose verdict becomes the lane's verdict. A non-zero exit caused
by real findings is indistinguishable from a missing binary, so an
errcheck-class error (`os.Mkdir` ignored — compiles, vets clean, golangci-lint
exit 1) reports `✓ go_lint — ok`. The run log names the fallback
(`output: go vet: clean`) but the console does not. Read `go_lint`'s detail line
in `.gitreins/logs/guard-*.log` before trusting it; the lane as shipped is a
`go vet` lane, and `go_build` already covers what that catches. Bonus sharpener:
`--new-from-rev=HEAD~1` cannot resolve in a single-commit repo
(`fatal: bad revision 'HEAD~1'`), which disables golangci-lint's diff processor
(it does not by itself change the exit code).

**Pitfall 31 — the DEGRADED-PASS machinery now sees the Go lane names (POC-44,
fixed for the Go lanes).** `_SUBSTANTIVE_STEPS = {"lint", "tests", "lsp"}`
(`engine/types.py`) keys the net on the PYTHON lane names; the Go lanes are
`go_lint`/`go_tests`/`go_build`, so a Go run in which a lane did no work was
**not** flagged, never printed `Tier 1: DEGRADED PASS`, and exited 0 even with
`allow_skips: false` — combined with pitfall 29, `Tier 1 Guards: PASS (test
mode: full, whole tree)` on a Go repo carried no evidence.
`_SUBSTANTIVE_STEP_ALIASES` + `_is_substantive_step()` now extend the
substantive-id mapping to the Go lane names (minimal surgery — `Tier1Result` is
not restructured), so the three lanes ride the same TRUST-001 machinery:
`Tier 1: DEGRADED PASS (skips: go_build=No Go files staged, ...)`, `~` markers
per lane, and exit 2 unless `guards.allow_skips: true`. The guard log's
`guards: N (0 failed, N skipped)` plus the per-lane `[SKIP]` entries and their
`skip_reason` remain the honest read of which lanes graded nothing.

**Pitfall 32 — `guards.test_command` is not the Go test command (POC-45).**
`init` prints `Test cmd: go test -short -count=1 ./...` but writes no
`test_command` key for a Go repo, and the Go lane hard-codes its argv
(`guards.py:168-173`) — nothing on the Go path reads `guards.test_command`. To
change how Go tests run you must change the lane's argv (a code change), not the
config.

**Pitfall 33 — no Go toolchain reads as broken code (POC-46).** With no `go` on
`PATH`, staged `.go` files FAIL all three lanes; the console shows a bare
`✗ go_build` / `✗ go_lint` / `✗ go_tests` and only the run log carries the cause
(`error: [Errno 2] No such file or directory: 'go'`). On a fresh machine, read
the log before believing the code is at fault.


## The parallel worktree fleet (2026-09-24 run 10 — verified at HEAD 412067d, 0.15.0)

`gitreins worktree fleet lanes.json [--merge]` runs manifest lanes in
branch-backed worktrees. The guard engine inside it is solid; the merge path
on a STOCK install cannot succeed. Rows POC-47..53.

**Pitfall 34 — commit the harness config BEFORE the first fleet run (POC-47/53).**
`init` leaves `.gitreins/config.yaml` untracked; worktrees branch from HEAD, so
lane guards die with "no .gitreins/config.yaml — run `gitreins init` first"
(a hint that cannot fix it inside the tree). Commit config + `.gitleaks.toml`
first, and commit the manifest itself too — the merge gate counts it.

**Pitfall 35 — the harness's own runtime files jam the merge gate (POC-47).**
The gate is `git status --porcelain -uall` minus a hardcoded ignore list
(worktrees.json/lock, board events, history//logs/). NOT exempted and written
by every fleet run: disposable.json, disposable.lock, tasks.yaml.lock; inside
the worktree also the `.venv` symlink + `uv.lock` (created by the guard's
`uv run pytest`). The installer's gitignore template misses all of them.
Fix as a user: gitignore `.gitreins/worktrees.*`, `.gitreins/disposable.*`,
`.gitreins/tasks.yaml.lock`, `.venv/`, and commit your manifest.

**Pitfall 36 — judge-gated --merge is effectively unreachable (POC-48/49).**
The gate needs a persisted PASS verdict for the exact lane commit. The
README's example judge phase (`gitreins judge <id>`) fails in-tree
("Task not found" — tasks.yaml is gitignored); `judge --ephemeral` persists
nothing so it can never satisfy the gate; and even with the working pattern
(lane command runs `gitreins task create <id> ...` in-tree, judge phase runs
`gitreins judge <id>`) the judge's Tier 1 grades pytest exit-5 as a hard FAIL
(pipeline.py:663 exit-code-only; the guard's benign exit-5 PASS at
guard_manager.py:2081 is not consulted) — a repo without tests cannot get a
PASS verdict while its hook passes. Also: judge-failed lanes report
`error: null` with the refusal reason dropped — read `stages[].output`.

**Pitfall 37 — failed lanes are a tarpit (POC-50).** `worktree clean` keeps
failed lanes forever (exit 0, "Nothing to reap"); --confirm-stale-orphan does
not reap them either; the reconcile error hint names plain `clean`; and a
fleet re-run REUSES the failed lane's stale-HEAD tree. Recovery:
`git worktree remove --force` each tree + `git branch -D gitreins/task/<id>`
+ `gitreins worktree clean --confirm-stale-orphan`. Make lane commands
idempotent: `git add -A && (git diff --cached --quiet || git commit -m ...)`.

**Pitfall 38 — fresh box, no pytest: the hook blocks commit #1 (POC-51).**
On a bare machine, `pip install gitreins` is PEP-668 blocked (use
`python3 -m venv`), and the pre-commit hook FAILs the first commit with
`pytest: not found` (exit 127 = hard FAIL, not the benign exit-5 skip).
Install pytest before your first commit, or expect the block. venv install
measured 17 s on las-bunker-03 (Debian 13, Python 3.13).

**Pitfall 39 — verdict history fails to commit in fleet repos (POC-52). FIXED.**
The history ref used to be the branch `refs/heads/gitreins`, which collides with
the fleet's own `gitreins/task/<id>` branches (ref-lock prefix conflict):
"Verdict saved to disk but not committed (git unavailable)". History now lives
on `refs/gitreins/history` — outside `refs/heads/`, so no branch name can
prefix-collide with it. Read it via `git show refs/gitreins/history:<path>` (the
shorthand `gitreins/history:<path>` resolves the same ref); a repo whose old
history is still on the legacy branch keeps it, because reads union both refs
and the first write after the upgrade chains onto the legacy tip. One-ref
migration, if you want it:
`git update-ref refs/gitreins/history refs/heads/gitreins`.

## Dogfood 2026-11-27 — install surface and honest Tier-1 wording

A fresh consumer workflow at GitReins 0.22.0 reached install → init → doctor → guard → fingerprint → task create/start/complete/list → report and a guarded commit. The completion used `--skip-tier2`; its PASS is Tier-1-only, not a judged pass. A guarded docs commit took 1.06 seconds and reported a DEGRADED PASS because lint and static analysis had no staged matching files; that is expected scope behavior, not full coverage.

The live install output created both `.git/hooks/pre-commit` and `.git/hooks/pre-push` and added 17 `.gitignore` entries. Do not rely on the onboarding sentence that says install writes only pre-commit and exactly eleven exclusions; that documentation drift is tracked by recurrence row DF-GITREINS-POC-63-R2-R2.

For a small consumer, `doctor --json` may warn about an unwired test symbol. Treat the warning as consumer-tree diagnostics, not as a failed installation. Fingerprint timing in this run was 0.31/0.34/0.40 seconds warm and 0.29 seconds in an isolated HOME/XDG cold-import arm; this is below the user-noticeable threshold, so no PERF row was filed.

## Pitfalls 40–43 (2026-09-24b run — `gitreins serve`, the judgment browser)

**Pitfall 40 — the serve detail pane shows ONLY the header (POC-56, P0).**
`show()` in `gitreins/serve.py` composes
`header + criteria-join || fallback + tier1 + tier2 + summary + telemetry +
evidence`; `||` sees the whole left chain (always truthy) and drops the
right side, so no verdict ever renders its gates, judge summary, cost or
evidence. Until fixed: use `gitreins report`, the static
`scripts/judgment_viewer.py`, or the `/api/verdicts/<date>/<hash>` JSON —
the API serves everything correctly.

**Pitfall 41 — the SPA search box matches task_id + title only.** Searching
a verdict hash matches nothing; locate rows by their rendered text (row
innerText contains `date · hash`). The list is newest-LAST, so "first
matching row" for a title can be a different verdict than you assume.

**Pitfall 42 — `--project` is the scheduler project name, case-sensitive,
and the project was renamed.** The scheduler project has been `gitreins` since
09-22; ledger rows recorded before the rename still say `gitreins-poc`, so
`--project gitreins-poc` shows "no ticks recorded" forever. Ticks come from the
scheduler DB on the host running `serve`.

**Pitfall 43 — a fresh clone carries two stale verdicts and no verdict
branch (POC-58).** `2026-08-17/96dd2464` and `2026-08-18/9b129d91` are
git-TRACKED despite `.gitignore`, so a fresh clone's serve/report shows
those two (and nothing else locally); and `refs/heads/gitreins` is pushed
nowhere, so the documented branch-fallback for `report` is empty. Prefer
the API (`serve --repo`) against a checkout that actually has history, or
fetch the branch if it ever lands on a remote.

## QA ledger (`gitreins qa`) — pitfalls 44–45 (2026-09-25 dogfood run 12)

`gitreins qa list [-n N] [--json]` reads the QA ledger; `gitreins qa record ...` appends a
row for a run produced OUTSIDE the harness (fleet lane, bunker battery, dogfood tick).
Ledger resolution: `GITREINS_QA_LEDGER` (file or dir) > `qa_ledger.path` in
`.gitreins/config.yaml` > `<repo>/.gitreins/qa-ledger.jsonl`. Recording off when
`qa_ledger.enabled: false` (stderr notice, run still succeeds).

```bash
gitreins qa record --kind bunker --cell clone=passed --cell install=passed \
  --cell smoke=passed --server las-bunker-03 --agent <lane-id> \
  --evidence docs/dogfood/evidence/<run>/log.txt --note "what ran"
```

**Pitfall 44 — cell denominators exclude skipped/unknown.** A cell marked `skipped` does
not count in "N/M passed": `{smoke: failed, judge: skipped}` renders `0/1 passed, 1
skipped`, and all-UNKNOWN renders `no graded outcome, 1 unknown`. Don't "fix" this — it is
correct. Also: a missing `--evidence` path is stamped `evidence_missing: true` with a
stderr warning, not dropped; bad `--cell` (not `NAME=STATUS`) exits 2.

**Pitfall 45 — `security-scan` without the ML stack is a keyword grep (POC-59).** No
transformers installed (the fresh-box default) → `_scan_with_heuristic`
(engine/antares.py:236) flags only lines containing one of 7 keywords (CVE, vulnerability,
injection, exploit, unsafe, deserialization, hardcoded), as `CVE-SIMULATED conf=0.00`.
`subprocess.call(input(), shell=True)` scans CLEAN; a comment saying "vulnerability" is a
finding. Read "clean" as "heuristic ran, nothing matched" unless the ML stack is present.

**Project identity in the ledger is the directory name at record time.** Rows recorded
before the gitreins-poc→gitreins rename say `gitreins-poc` (POC-60); group/normalize by
this field knowing both spellings exist in history.

## Onboarding surface — pitfall 46 (2026-09-25 dogfood run 13)

docs/onboarding.md §1–§8 was walked verbatim from the PyPI wheel (0.15.0): 15/17
steps work exactly as written, TTFS ~3 min, guard warm 259ms. Load this before
teaching a new user the harness.

**Pitfall 46 — the default verdict branch kills task worktrees (POC-62).**
`history.storage: "git"` (install/init default) auto-commits verdicts to an orphan
branch named `gitreins`; task worktrees want `gitreins/task/<id>` — a child ref
path. Git cannot lock `refs/heads/gitreins/task/x` while `refs/heads/gitreins`
exists, so `gitreins task worktree <id>` fails 100% of the time once ONE task has
been completed (the order the guide teaches). Workaround today: set
`history.storage: "filesystem"` before your first verdict, or manually rename the
branch. Real fix = one namespace rename (board row DF-GITREINS-POC-62).

Also known (rows 63–65): `install`'s .gitignore list is shorter than the onboarding
doc promises (worktree/disposable lock files appear untracked later); literal
`pip install gitreins` is PEP-668-blocked on stock Debian/Ubuntu — use a venv;
`--depends-on` ids are not validated at create time, so doc examples can point at
tasks that never exist.

## Report / commit / setup-tools — run 14 (2026-09-25, dogfood)

The maintenance loop — `gitreins report`, `gitreins commit`, `gitreins
setup-tools` — walked in a fresh consumer clone (fresh clone → report → task →
guard-blocked commit → re-stage → `gitreins commit` → verdict → report).
TTFS ~1 min; every blocking path blocks with the right exit code; a
self-built 37-line app (`consumer-app.py`, reads `report --json`) passed its
criteria via `task complete --skip-tier2`. If you maintain this repo, load
this section before touching commit/report surfaces.

**Pitfall 47 — the two commit doors disagree (POC-66).** MCP `commit` refuses
while any task is `in_progress` (re-verified at HEAD, 13-tool server); CLI
`gitreins commit` runs the same guards and commits the same tree with zero
mention of the open task. The README's "MCP commit rule" names only one door.
If you script agents on the CLI quickstart, know that the judge-skip protection
is MCP-only today (row DF-GITREINS-POC-66).

**Pitfall 48 — `test_targets=None` is a two-meaning sentinel (POC-67).**
`cli.py:2087-2088` prints "full suite — safety trigger" whenever diff-mode
discovery found no test targets, but guard_manager sets that same `None` both
for a REAL full-suite fallback and for "no test files matched → skipped" — so
the banner (and the run log via `_log_test_scope`) can say "full suite" on a
run whose tests lane never executed anything. Grep-proof: match the lane line
(`~ tests — skipped`), not the banner.

**Pitfall 49 — fresh-clone verdict fallback is still dead, twice over (POC-68,
updated POC-58).** (1) The 2 stale git-TRACKED history dirs are STILL tracked
at HEAD, so `report` serves 2 August verdicts instead of the fallback; (2)
after untracking them (scratch probe), `report` reads ONLY a local
`refs/heads/gitreins` — a fresh clone has none, so "No verdict history found."
even though `origin/gitreins` carries 617 verdicts (manually
`git branch gitreins origin/gitreins` to activate it); (3) canonical storage
moved to `refs/gitreins/history` (POC-52, 626 entries), which `git clone`
never fetches, and the legacy branch is 9 verdicts behind. For a fresh-clone
tour today: create the local branch from origin, then report/serve.

**Pitfall 50 — setup-tools' header overpromises and its pip hint PEP-668-fails
(POC-69).** The banner prints the detected language NAME ("Python + C + SQL")
while the tool list keys on the primary type only (cli.py:3114-3126) — no C/SQL
tools are ever listed. Missing-tool guidance is a bare `pip install mypy` —
the exact line PEP-668 blocks on stock Linux (same class as POC-64). Honest
zero-state is fine: unknown-language repos print "No static analysis tools are
tracked for unknown" exit 0.

Also known (row 70): `gitreins commit` with nothing staged prints the green
"Tier 1 PASSED — committing..." first, then git's "nothing to commit", exit 1,
guard summary last — a fresh user reads a green gate, a red exit, and the
cause in the middle. Run `git status` first.


## Disposable verification (`worktree fresh` / `repro` / `dogfood`) — pitfall 51 (2026-09-26 dogfood run 15)

- **A kept failure tree is a directory, not a reproduction.** Disposable-run children inherit the
  *parent session's PATH*, so re-running a failed command inside a `--keep-failures` tree resolves a
  different interpreter (proved: `fresh --cmd "which pytest"` printed the home checkout's pytest) and
  can PASS where the run FAILED. Treat kept trees as evidence-of-exit-code, not repro environments.
- **`repro` beats sequential runs from k≈10** on this host: k=10 `--concurrency 3` = 1.26s vs 2.18s
  for 10 sequential pytest runs on a 1-test repo. Per-run harness overhead ≈0.27s (0.35s fresh vs
  0.08s raw pytest at toy scale) — amortized at real test sizes. Size `-k` accordingly.
- **`--skip-judge` human summary says "3/4 steps passed"** — that is a skip, not a failure (exit 0,
  JSON `steps[].status == "skipped"` with reason). Grade CI consumers on the JSON, not the line.
- **Exit contract is the API**: child failure propagates unchanged (1), harness infra failure = 2.
  Never "normalize" a nonzero `--cmd` exit into 2, and never read exit 1 as harness breakage.
- **After a repo rename, `uv venv --recreate`**: stale `.venv/bin/*` shebangs pointing at the old path
  make guard-graded lanes unrunnable by hand (`bad interpreter`) — guard passes, hand-run fails.

## Resolution gate (`resolve` / `preflight`) — pitfalls 52-54 (2026-10-09 dogfood run 18)

- **Never trust a preflight skip-dispatch without a false-premise control probe.** The
  gate's calibration inverts on premise-shaped lexical overlap: "Does the repo implement
  its guard engine in Go/Rust?" scored RESOLVED 0.87/0.89 → skip-dispatch on a Python
  repo, while a true control ("does the secrets lane block API keys") scored only 0.63.
  Before acting on a skip-dispatch, run one obviously-false premise with the same
  keywords; if it comes back RESOLVED, the signal is inverted for that vocabulary and
  the row must be dispatched (POC-84).
- **`gitreins resolve` needs the external `hilo` binary — it is NOT a pip dependency.**
  On a fresh install the first resolve ABSTAINs `empty-bundle` with a hint naming hilo;
  install hilo (Rust binary; engine/resolution.py:498 searches PATH then
  ~/.cargo/bin/hilo) before expecting any verdict. This is POC-86 pending a docs fix.
- **`gitreins commit-audit` in block mode is best-effort, not a guarantee (POC-85).**
  A demonstrably mismatched message passed ("looks good", exit 0) over a docs-only diff
  while the identical class was blocked over a planted diff — the audit is LLM-driven
  and nondeterministic. Scripted consumers must not treat exit 0 as proof the message
  is honest; the deterministic secret-scan still applies at push (push-check, ~90 ms).
- **Config for the probes (what a user must type):** enable `resolution.enabled.cli`
  and, for preflight, `predispatch: true` in `.gitreins/config.yaml`; commit-audit needs
  an explicit `pipeline.stages` entry `type: commit_audit, on: [commit-msg], mode: block`
  (install/init write none — the named-skip exit 0 is the un-armed contract). All three
  documented placements were verified live.
- **Fresh-box install numbers for this repo:** https clone ~6 s, `python3 -m venv +
  pip install -e .` 13 s (bunker-mvp agent, 2026-10-09). SSH clone of the github origin
  fails on a fresh box (Host key verification) — use https (POC-87).

## Commit-audit floor — pitfalls 55-56 (2026-10-12 dogfood run 20)

- **Keep the commit_audit stage id literal `commit_audit` (POC-55/88).** cli.py reads the
  Pipeline result by that hardcoded key; a custom id (`{id: ca, ...}`) runs and blocks in
  the engine but the CLI prints "skipped (condition not met) — audit NOT run" and exits 0.
  Your block gate is decorative until the id matches. (Board row DF-GITREINS-POC-88.)
- **mode: block fails OPEN when the LLM credential is absent or 401 (POC-56/89).** The
  floor (feat:/docs: vs docs-only/source-only) needs no credential and blocks reliably;
  every other message degrades to "✓ Commit message looks good." rc=0 with only a WARNING
  line. If your gate must hold, check the credential first or grep output for the 401
  warning. (Board row DF-GITREINS-POC-89.)
- **The deterministic floor re-proves green (run 20):** docs' five-run smoke 10/10 on a
  fresh box; inverse docs:-over-source also blocks; median 164 ms, no LLM call. The
  surface itself is trustworthy — the two pitfalls above are in the CLI wrapper and the
  credential-failure path.

## Repo-produced quality metrics (`quality:`) — pitfalls 57–61 (2026-10-20 dogfood run 23)

`docs/quality-metrics.md` lets the repository own one measurement command; GitReins runs it
and shows the artifact's snapshot on the guard, judge, `doctor`, CLI and MCP surfaces.
Verified end to end (scratch consumer repo, doc's own example producer + config, HEAD
`672bcfc` **and** the released 0.17.0 wheel on a fresh box). What works exactly as
documented: the snapshot line on `guard`/`doctor`, `warn` never failing anything, `block`
failing only a present numeric metric below target, every `unavailable` reason
(non-zero exit, timeout, malformed JSON, missing artifact, non-numeric metrics), the
diff-scope `surfaces`/`class_floor` report, and the whole MCP `quality.status` contract
(`not-computed` before any run, identical dict after `guard.run`, producer never
re-triggered, `disabled`, workdir refusal). Five facts that are not.

- **57 — a `block` miss prints the WRONG LINE on the console (POC-94).** The guard's ✗
  line is built from the *last* line of the check output (`engine/types.py:646-662`, a
  pytest-tail heuristic), but quality output puts the metric first and diff-scope after
  (`engine/quality_metrics.py:249-291`). So a blocked commit reads
  `✗ quality — diff-scope: unavailable (producer artifact has no surfaces model)` — or,
  with a `surfaces` model, a per-surface row or a `WARNING:` line. **Read the metric from
  `gitreins guard --json`** (`checks[].summary`, `id: quality`), the guard log, or
  `gitreins doctor`; the console line will not tell you which metric missed its target.
- **58 — `quality.targets_source` is never read: the artifact's own target governs
  blocking (POC-95).** The key is parsed and echoed into the snapshot and nothing opens
  the ladder file. Setting the ladder to 80 while the artifact says `"target": 10` with
  `per_metric_mode: {type_hint_pct: block}` produces `target 10%` and **PASS**; omitting
  `target` yields `target n/a` → `met_target: null` → it never blocks. The doc's "Targets
  must be numeric values from the repository's ladder" is a convention, not an invariant.
  Keep the ladder as the producer's *input* and treat the committed artifact as the
  reviewable authority; if the gate must be tamper-evident, verify the artifact yourself.
- **59 — `install` does not ignore the quality artifact (POC-96).** Eleven `.gitreins/…`
  entries are ignored, `quality.json` is not (`git check-ignore` rc=1), and the artifact
  contract's `produced_at` is a timestamp — so a conforming producer leaves a tracked
  `.gitreins/quality.json` modified after **every** guard/judge/doctor run and
  `git add -A` commits build output. Either add the path to `.gitignore` yourself or make
  `produced_at` deterministic (the doc's sample producer uses `"local"`, which is why its
  own example stays clean).
- **60 — the diff-scope "N changed files" counts the harness's own state (POC-97).**
  `_diff_scope` (`engine/quality_metrics.py:119-146`) diffs `HEAD` with no harness-state
  exclusion, so the rewritten artifact is counted: one real staged change + a timestamped
  producer reads `2 changed files, 1 surfaces touched`, and a `verdict.json` recorded
  `diff_files: 2` with no user change at all. The secrets lane in the same run prints
  `(excluded harness state: .gitreins/**)` — subtract the artifact yourself before
  trusting the number.
- **61 — the judge surface reads differently (POC-98).** A quality-blocked stage prints
  the quality block **twice**, all three lanes still show `✓`, and nothing marks the
  quality gate (only `mode=block` + a below-target value imply it). `judge --json` carries
  no `quality_snapshot` field anywhere in the envelope (`checks: [{id: stage-tier1}]`,
  `data: null`) — the structured snapshot exists only in the persisted
  `.gitreins/history/<date>/<short-id>/verdict.json`. Scripted consumers must read that
  file, not the CLI JSON. Control: the same artifact under `warn` makes the judge PASS,
  so a `--skip-tier2` FAIL with all lanes ✓ is attributable to the quality gate.
- **Cost on the commit path (PERF-1):** the producer runs synchronously on every guard
  invocation, and the pre-commit hook runs the same command, so `gitreins guard && git
  commit` runs it twice. Measured (16-core box, load 8.25): quality disabled
  `480.5 ms ± 116.0` (n=20); the doc's example producer `500.3 ms ± 114.5` (**inside the
  noise — nothing a user feels**); a 2 s repo-owned producer `2.586 s ± 0.239` (n=5, user
  time 0.26 s — the wait is the child). A wedged producer occupies the commit path for its
  whole `quality.timeout` (measured 2.28 s at `timeout: 2`; the **default 300 s** means up
  to 5 minutes per commit). Keep the producer cheap or cache the heavy measurement.
- **Doc corrections:** `install` already writes a `quality:` block (`enabled: false`) — if
  you *append* the doc's block you end up with a duplicate YAML key and edit-order
  dependent behaviour, so **edit** the block instead; and the sample line's
  `via repo-producer` is not what any build prints (it prints `via <command>`, as line 70
  of the doc says).

## Resolution gate + push-check, verified on 0.17.0 — pitfalls 62-65 (2026-10-23 dogfood run 24)

Re-verified in real use (scratch consumer repo + bunker fresh-box): POC-35/36/37
are FIXED on 0.17.0 — the init block is complete and documents §9 correctly,
verdicts persist (kind:resolution + one usage.jsonl row per Jev call), and
`preflight --json` carries a top-level `verdict` OBJECT (same dict as
`resolve --json`). Working quickstart for the gate:

```bash
gitreins install && gitreins init
# one literal edit: .gitreins/config.yaml resolution.enabled.cli: true
# no hilo setup needed: resolve warms a missing/stale index itself (GR-225, pitfall 63)
gitreins resolve "<question>"         # RESOLVED 0.6-1.1 s warm on a consumer repo
gitreins preflight "<premise>" --surface cli   # default surface predispatch ships off
```

- **62 — preflight can hand back REVIEW at probability 0.97 (JEVRES-007).**
  The engine bands by probability, then `effective_band_for`
  (`engine/preflight.py` → `engine/resolution.py:1530/182`) demotes any
  RESOLVED whose rubric `evidence_quality < 3` ("3 = exact code path together
  with its test") or whose manifest lacks a ≥0.80 ast_exact/bounded-read entry.
  The demotion is SILENT on the CLI surface unless you read the new
  `demotion_reason` field (JEVRES-007): it names `evidence_quality`, the observed
  score and the floor — e.g. `evidence_quality 2 is below
  MIN_RESOLVED_EVIDENCE_QUALITY (3)` — or the provenance/clipping/budget
  condition that actually failed, and `reason` repeats that cause instead of
  claiming the evidence is merely partial. Read
  `verdict.evidence_quality` in the JSON before concluding the gate misfired;
  a repo whose tested module lacks tests can never produce skip-dispatch.
- **63 — FIXED (GR-225): resolve now bootstraps the code graph itself.** A fresh
  checkout used to inherit a graph index frozen at the commit that produced it
  (`.vfs/graph/edges.jsonl` was tracked), so a module added since could not be
  seen and the gate graded a tracked file "missing"; the old workaround was
  `hilo init && hilo graph warm` by hand. Since GR-225 the index is derived state
  (gitignored, not shipped) and `resolve`/`preflight` warm it on the first run:
  full warm when the index is missing or carries no warm record, `hilo graph
  warm --changed` when only HEAD moved, and the outcome is named in
  `verdict.notes` ("graph index rebuilt before tracing (...)"). One warm per
  checkout, not per question. If the warm itself fails, the ABSTAIN detail names
  the failing command instead of blaming a missing install.
- **64 — push-check misses a credential whose literal is split by string
  concatenation (DF-026).** `"ghp_" + "<40-char body>"` on an added line reads
  PUSH SECRET CHECK: clean and the push publishes the token, while the joined
  form is refused (verified A/B, single-commit ranges:
  docs/dogfood/2026-10-23-resolution-gate-integration.md). All six
  `engine/push_secrets.py` classes are defeated by the same glue: token regexes
  need a contiguous body after the prefix; the assignment class stops at the
  first space (`"ghp_"` = 6 non-space chars). Before trusting a clean
  push-check on code that assembles credentials from chunks, join-check by hand.
- **65 — `guard --full` used to NOT extend the secrets lane (DF-027, FIXED).**
  The banner said "whole tree" but secrets kept scanning the staged diff
  (`gitleaks protect --staged` + builtin staged scan), so a COMMITTED
  credential was invisible under `--full` (`✓ secrets — clean`) and visible
  only to `gitreins guard --scope working-tree`. `--full` now runs the
  secrets lane over the whole tree (`gitleaks detect --no-git` + the
  whole-tree builtin cross-check, the same scanners the Tier 1 judge step
  runs) and the console line names the scope it graded — `✓ secrets — clean
  (gitleaks + builtin cross-check; scope: working-tree)`. A bare
  `gitreins guard` still grades the index and prints no `scope:` clause, so
  the two verdicts can no longer be confused. On a build older than the fix,
  run `--scope working-tree` instead.

Measured on this 0.17.0 build (16-core host): guard 264-283 ms, push-check
126-168 ms, resolve 0.57-1.08 s warm consumer-scale / 2.3-3.2 s at this repo's
scale, preflight 0.64-0.66 s, per-call Jev cost $0.0000395 — all fast enough
that nothing justifies profiling (PERF-2).

## Dogfood 2026-10-29: scratch-consumer workflow and open bunker leg

A real scratch Git repository successfully exercised the current CLI composition: `gitreins install`, `gitreins init`, `gitreins guard --full`, `gitreins fingerprint --json`, task create/start/complete with `--skip-tier2`, task list, and report. `install` and `init` are fast (<0.2s cold in this run); `guard --full` is about 1.1s on a repository with no source/tests and honestly reports DEGRADED skips. A Tier-1-only task can still save a PASS verdict while explicitly labeling the missing lint/tests coverage as DEGRADED. Do not describe that as a full quality pass.

The fresh-machine leg is separate evidence. On 2026-10-29 at HEAD d8f0b159, `bunker-qa.sh launch` spawned a02aef60 on bunker-mvp; the first collect returned RUNNING with only launch rows and the agent's Docker state degraded. A later collect harvested 22 evidence rows plus teardown: fresh install, upgrade, native suite, disconnect chaos, resource-cap, and missing-config error path were successful; local `act` remained UNVERIFIED because Docker could not copy the setup-python action fixture. The agent was destroyed and absent from the final list. Grade the completed cells, not the launch summary.

## Dogfood 2026-10-26: battery identity and storage boundaries

The local control path was healthy at HEAD 05dccc3: version, doctor, setup-tools, report JSON, push-check, quality-ensure, preflight JSON, and disposable worktree dogfood all executed. The fresh-machine battery exposed two evidence-boundary failures. First, the `fresh-install` cell said `install rc=0 but no artifact found (toolsd not in PATH, PREFIX/bin/toolsd missing, or zero-size)` even though its install transcript recorded `gitreins-0.17.1`; the detector was looking for another product's artifact. Never grade that row as a GitReins install failure. Derive the expected console script from the target package and assert `gitreins --version`.

Second, the agent's native suite ended with rc 120 and `OSError: [Errno 28] No space left on device` while writing output. That is storage/environment pressure, not a clean suite verdict. Preserve the complete stderr/log, classify the cell as environment-blocked or infrastructure-failure, and leave dependent chaos cells UNVERIFIED when their prerequisite suite failed. A controller collect that loses the agent after the agent completed is partial evidence; the agent-side cell ledger is the stronger artifact when captured before teardown.

## Dogfood 2026-11-06: the staged `security_review` lane in real use — pitfalls 66–70

Verified on a fresh consumer repo with the source-HEAD CLI (0.18.0). The gate itself is sound: a
staged `ghp_…` token produced `Tier 1 Guards: FAIL` (rc 1) and the installed pre-commit hook refused
the commit with HEAD unmoved. The staged security pipeline is the rough part.

**Pitfall 66 — a missing *optional* rules tool voids the whole stage.** Stage 1 wants both
`semgrep` and `ast-grep`. With `semgrep` present and `ast-grep` absent (the normal Python shape —
pip vs cargo) and `missing_tool_policy: fail` (the default), every commit is refused with
`rules (missing_tool): ast-grep not on PATH`, even when semgrep already produced a real finding.
Switch the policy to `skip` and the lane reports `skipped … ast-grep not on PATH` while semgrep ran,
so the deterministic scan you installed semgrep for is graded not-run. The docs' "semgrep and/or
ast-grep … neither required" does not hold. Install both tools if you want the lane to grade at all
(`cargo install ast-grep`), and do not read a `security_review` PASS on a semgrep-only host.
Rows: GR-GAP-067.

**Pitfall 67 — green is narrow.** The bundled tables are four semgrep rules (`eval`, `exec`,
`pickle.loads`, `yaml.load`) and one ast-grep rule (`os.system`). A staged module with
`"… WHERE name = '%s'" % name`, `subprocess.run(…, shell=True)` and an unvalidated
`os.path.join` produced NO finding and rc 0. Treat `security_review` as "these five patterns", not
"security", and keep real review for injection classes. Row: GR-GAP-068.

**Pitfall 68 — the console does not show the security finding.** A blocked commit printed only
`✗ security_review — localize: Antares ran the keyword fallback … heuristic findings carry con...`;
the actual `file:line conf=1.00` finding lives in `.gitreins/logs/guard-*.log`. Always open the run
log named at the bottom of the guard output before deciding what blocked you, and expect the reason
text to be cut mid-word. Row: GR-GAP-070.

**Pitfall 69 — the product's own config can drift from its validator.** `gitreins install` wrote
`defaults.worktree_venv_source` / `_name` and a top-level `worktree_fleet`, and `gitreins
config-validate` flagged all three as unknown on every command — three warnings in every hook run.
The "dead keys" half of that report was WRONG: the loader read the writer's spellings all along
through the `_worktree_fleet_value` alias map (`defaults.worktree_venv_source` → the worktree fleet
knobs); only the validator was behind. GR-GAP-069 fixed the validator: the schema now knows the
writer spellings and the `worktree_fleet` section, and `test_install_generated_config_is_clean`
pins the generated config to zero issues. Lesson: any key a bundled writer emits must be
schema-known, or the validator lies about the product's own file. Row: GR-GAP-069.

**Pitfall 70 — the commit gate is not free.** `harness`: 22.05 s ± 3.57 s warm (5 runs) on a six-file
repo at loadavg 33, first run 27.46 s. Only ~2.0 s was attributable (pyright 1.72 s, mypy 0.29 s);
one run spawns 63 children (git ×23, semgrep ×8 incl. core, ruff ×3, node/pyright) and makes 1174
execve attempts, 1113 of them ENOENT. On a small repo the hook is felt; do not enable extra lanes
"just in case" without measuring. Row: PERF-3.

Also re-proved as DOCUMENTED-CORRECT (do not re-file): `gitreins security-scan` without the ML stack
prints `[CVE-SIMULATED conf=0.00]` plus `[heuristic mode (no ML stack installed) — keyword fallback,
NOT a full scan]`, and in this run its only hit was a *comment* containing "vulnerability" while the
real injection lines passed clean — exactly the limitation `docs/cli-reference.md` discloses.

## Pitfalls — observed 2026-11-09 (gitreins 0.20.0, tick `gitreins-dogfood-2026-11-09-12-54-05`)

18. **`✓ static_analysis` does not mean static analysis ran.** `find_tool()` accepts the `npx pyright`
    candidate whenever `npx` exists, and a failed fetch degrades to an empty ("clean") diagnostic list. On a
    machine without pyright and without a warm npm cache you get a green lane and a `pyright — clean` line in
    `.gitreins/logs/guard-*.log` for a check that never executed. Before trusting the lane, install the tool
    you expect (`pyright` on PATH, or `npx pyright --version` once to warm the cache) and confirm the log's
    wording; if "clean" appears with no tool, treat it as unchecked (DF-028).

19. **The tests lane follows your PATH, not your repo.** Guard resolves a bare `python3` with the first
    `shutil.which` hit; if that interpreter lacks pytest the lane *skips* (DEGRADED) instead of failing, so
    the same commit is tested or untested depending on which venv dirs precede `/usr/bin`. Run
    `gitreins guard` with the project's own venv first on PATH (or set `guards.test_command`) and read the
    `tests (full)` line — `~` means your tests did not run (DF-030).

20. **Budget ~6-11 s per guarded commit on a small repo.** Analyzers cost ≈1.3 s (ruff 0.01, gitleaks 0.04,
    pyright 0.59, mypy 0.62); the rest is discovery and grows with PATH length (4.20 s at 5 PATH entries vs
    10.07 s at 45). Use `gitreins guard --no-tests` (0.18 s in that measurement) while iterating and let the
    hook pay the full cost on real commits (PERF-3-R2).

21. **`install` writes more than the docs say.** On 0.20.0 it writes both `pre-commit` and `pre-push` hooks and
    appends twelve `.gitignore` entries (including `quality.json`), while `docs/onboarding.md` §1 still says
    "the pre-commit hook only" and "exactly eleven". Check `ls .git/hooks/` and `git diff .gitignore` after
    install instead of trusting the section (DF-GITREINS-POC-63-R2).

22. **Board tooling in this repo ships no reader.** `scripts/board_read.py` does not exist; use
    `git show HEAD:.coding-hermes/board/tasks.jsonl | jq` for the committed board, mint ids with
    `python3 ~/.hermes/scripts/board_next_id.py .coding-hermes/board/tasks.jsonl <FAMILY>`, and verify with
    `python3 scripts/check_board_ids.py`.

## 2026-11-24 addendum — 0.22.0 nested-repo fingerprints and consumer pitfalls (dogfood tick 2026-11-24-19-47-57)

23. **Nested-repo fingerprints (0.22.0).** A checkout whose outer index tracks files under a
    nested `.git` (e.g. a vendored tool or app project store) fingerprints `unavailable
    (state=nested-repository)` by default. Opt in with `fingerprint.allow_nested_repositories:
    true` — then the digest covers the subtree files as ordinary content and the nested `.git`
    contributes nothing, verified bit-identical with it moved out of the workspace.
    Index pitfall: you cannot `git add` files UNDER an embedded repo (silently stages nothing,
    rc=0). Track the subtree via paths while the nested `.git` is parked aside (or before it is
    checked out in place), then restore `.git`.

24. **`gitreins commit` is positional.** MESSAGE is an argument, not `-m`; `-m` answers rc=2
    `unrecognized arguments: -m` with a bare usage dump (DF-033).

25. **Tier-2 needs a key before the first `task complete`.** Export `GITREINS_LLM_API_KEY`
    (docs/model-keys.md); `GITREINS_LLM_BASE_URL`/`GITREINS_LLM_MODEL` for non-default lanes,
    `GITREINS_MAX_TIME`/`GITREINS_MAX_ITERATIONS` to bound it. The run prints ONLY the tier-1
    block while the evaluator works — minutes of silence is normal, not a hang (DF-034); a weak
    judge lane grades INCOMPLETE and holds the task in_progress, which is the contract working.

26. **Fresh `init` repos warn on every guard run.** `init` writes neither `hook_timeout` nor
    `test_timeout`; the guard warns `hook_timeout=300s <= test_timeout=1200s` each time. Write
    an explicit coherent pair in `guards:` to silence it (DF-032). `config-validate` reports OK.

## 2026-11-30 addendum — 0.22.0 tier-2 judged pass (dogfood tick 2026-11-30-22-01-19)

27. **A judged pass is not proof the tests lane ran.** The second-pass verdict can mark
    `stages.tier1.coverage: secrets+lint+tests` with no `degraded`/`skipped_steps` even when
    `steps[tests].data.skip_reason` says pytest was unavailable in the resolved interpreter.
    `task complete`'s console shows the honest `~ tests: skipped` line — trust that, or
    `jq '.stages.tier1.steps[] | {id, passed, skip_reason: .data.skip_reason}'`.
    Row: DF-GITREINS-POC-105.

28. **The criteria validator wants a pytest path, not any runnable proof command.**
    `PROOF: grep -n "pattern" README.md` triggers `criterion N is missing proof`
    (no `/` and no `::` payload, `grep` outside `RUNNER_TOKENS`); the judge still runs
    whatever proof you author. Prefer `tests/test_x.py::test_y` proofs until
    DF-037 lands.

29. **`gitreins task complete` is quiet but not silent since DF-034's fix landed.** The
    evaluator prints `tier-2 evaluating`, `tier-2 iteration N/…`, `second-pass review`
    and the criteria verdicts; poll `gitreins judge --status <job-id>` from the first
    line if you need to leave it running.

## 2026-11-30 fire-3 addendum — serve/judgment-browser (same tick)

30. **`serve` pays the full history per read.** On a 648-verdict store the detail
    click and the header stats each re-read and JSON-parse every `verdict.json`
    (`load_usage`; cProfile 1946 opens / 2475 decodes, CPU 0.35s for one detail;
    warm `/api/stats` median 1.56s under host load 90-100). Keep `--host
    127.0.0.1` and prefer short probing sessions until PERF-4 lands; do not
    leave a public `serve` in a hot path expecting it to scale linearly.

31. **The browser's filter tabs and verdict rows are pointer-only.** They are
    `div[onclick]`, not tabbable controls: a keyboard user can type in the
    search box, but cannot switch All/PASS/FAIL or open a detail without a
    mouse (JVIEW-008). Until fixed, drive the browser programmatically or point
    keyboard/AT users at `gitreins report --json` for the same data.

32. **`evidence/patch` is the stamped-commit patch, not automatically the fix.**
    If a verdict was recorded on a later tip (for example docs/count sync after
    the fix merged), the patch artifact can show only that follow-up commit
    while the real fix lives in an earlier ancestor (GR-202). JVIEW-009 now
    discloses this: the label, the detail pane and the docs state the artifact
    is the stamped commit's diff only — NOT necessarily the full task fix — and
    point at `git log <stamped commit>` / the row's product commit.

33. **Header counts and tabs mean different record sets.** On one live load the
    header said 648 Judgments / 379 Passed / 258 Failed, while PASS showed 374
    and FAIL 251 rows; 23 resolution records sit behind the delta and 11
    neutral records have no pass/fail outcome. Reconcile with the API's
    `resolution_records` or the tab counts themselves until
    DF-GITREINS-POC-57-R2 adds the explanation.
34. **`resolve` waits a remote round-trip, budget ~15 s, and its manifest can
    cite `build/lib/**`.** One resolve costs 12-15 s wall with local CPU well
    under 1.5 s — the wait is the remote Jev call, so there is no local
    flamegraph to hunt. Until DF-GITREINS-RES-1 is fixed, the evidence
    manifest may repeat every source file as its stale git-ignored
    `build/lib/<real path>` twin (`provenance=ast_exact` on generated
    residue, bundle budget double-counted); trust the real tracked path over
    the `build/lib` citation and dedupe by content before quoting evidence.
35. **`resolve --json` is the scriptable verdict shape.** It returns
    verdict/probability/missing_kind/evidence_quality plus the per-file
    manifest; bands are exit-coded (0 = RESOLVED/REVIEW, 1 = UNRESOLVED and
    ABSTAIN), so a cron can branch on exit alone and still re-read
    `abstain_reason` from the JSON when it fails.

## 2026-11-30 fire-5 addendum — surface-disabled abstain and the named-path exclusion trap (same tick)

36. **A disabled surface fails closed with a complete, actionable message —
    trust it and just enable.** `gitreins resolve` on the init-default config
    (all four `resolution.enabled.*` false) exits 1 in ~0.3-0.6 s with the
    reason naming the exact key and config path, plus a Fix line with the
    enable snippet, a runnable `gitreins preflight` example, and the
    `jev-resolution-gate.md §9` pointer (that section exists). `--json` gives
    the same as `abstain_reason` / `abstain_detail` / `abstain_action`. There
    is no need to read source to get unblocked — unlike 0.15 (POC-35).

37. **Surfaces are independent: enabling `mcp` does NOT open `cli`.** With
    only `resolution.enabled.mcp: true`, `gitreins resolve` still abstains
    with surface-disabled. Enable exactly the surface your client uses.

38. **A resolve question that NAMES an excluded path answers UNRESOLVED
    without telling you why (DF-GITREINS-RES-2).** `.gitreins/**` (with
    `.git`, `.venv`, secrets files, DBs...) never enters the bundle —
    `engine/resolution.py:497 _EXCLUDED_DIR_PARTS`, a deliberate egress floor.
    So "is X enabled in .gitreins/config.yaml" returns UNRESOLVED with a
    manifest of lexically-similar but unrelated files and `missing_kind=none`.
    Do not treat that UNRESOLVED as "the repo lacks the answer" when the
    question names a config/key/db path — read the file yourself; and when
    scripting, treat questions naming excluded paths as out-of-scope for the
    gate until the row adds a `named_excluded_paths` disclosure.

## 2026-11-30 fire-6 addendum — `serve --repo` and the record census (same tick)

39. **`gitreins serve --repo <dir>` is the supported way to browse another
    checkout, and it really repoints the data source — not just the UI.**
    Verified on 0.22.0 from a cwd whose own history holds 652 records, against
    a 139-record clone: total came back 137 (the clone's), `/api/tasks` came
    back the clone's board, and the control run without `--repo` still showed
    652. Accepted shapes: the work-tree root, any path *inside* it (normalised
    to the root), and a plain non-git directory that merely holds
    `.gitreins/history` (that last one renders with
    `stats.board.configured:false` + a "fleet board not configured" message and
    `/api/tasks` 200 `[]` — expected, not a bug). `--repo <missing>` exits 2
    before binding (`error: --repo is not a directory: …`), and `--port 0`
    prints the port it actually bound.

40. **Do not trust the viewer's total as a record count for records you care
    about (JVIEW-010).** `serve` only lists history directories whose *name* is
    4-16 lowercase hex chars (`serve.py:82`, scan `:415-431`, detail `:447`).
    A lane that preserves a run by renaming its directory — e.g.
    `3402865f-token-cap-partial`, `29dedd97-canonical` — silently drops that
    record: it never appears in the list, and `/api/verdicts/<date>/<hash>`
    404s it because the URL segment hits the same regex. Measured rate on this
    host: 102 records hidden across 55 of 271 checkouts (45,771 on disk vs
    45,669 served). When the count matters, reconcile before quoting:
    `find <repo>/.gitreins/history -name verdict.json | wc -l` vs
    `curl -s localhost:<port>/api/stats | jq .total` — a gap means records
    exist that no URL can reach; open them on disk instead.

41. **Evidence 404s usually mean an empty manifest, not a broken route.** Every
    artifact named in a verdict's `declared[]` serves 200 with its byte count;
    records whose manifest is `declared: []` only have `summary.md` and
    `verdict.json` on disk, so `commit.patch` / `worktree.patch` legitimately
    404. Check `declared` first, and do not read a traversal-shaped path's 400
    as evidence of a routing fault — that is the guard working.

42. **`gitreins preflight` demotes on the evidence floor — and the persisted
    record does not say so (DF-GITREINS-RES-3).** When probability is ≥ 0.85 but
    evidence_quality < 3 or the bundle was clipped, the policy band is REVIEW /
    dispatch-with-note with a `demotion_reason` naming the cause — that mapping
    is honest and live (an 0.87-probability verdict on a clipped bundle was
    demoted correctly, 2026-12-01). But `persist_resolution` writes the RESOLVER's band only
    (`engine/persist.py:1568`, band `:1514`): the record and `gitreins report`
    read RESOLVED 0.87 with no decision/demotion field. Consequence: a foreman
    reconstructing a dispatch decision from the store — the annotated-row audit
    path — sees the band that maps to skip-dispatch, not the demotion. Read the
    demoted truth from `preflight --json` stdout, not from history/report, until
    a row closes this seam. The console/`--json` record itself is exactly nine
    fields with `verdict` as an object (POC-37's escaped-string shape is gone).

43. **ABSTAINs write nothing, real bands write exactly one record + one usage
    line — verify that, don't assume it.** Live-checked on 0.22.0: a
    surface-disabled ABSTAIN (exit 0, decision dispatch — fail open) left
    `.gitreins/usage.jsonl` and `.gitreins/history/` untouched
    (census before/after: 536 → 536 lines, 0 new records), and each real band
    (REVIEW or RESOLVED or UNRESOLVED) appended exactly one `step: "resolution"`
    usage line plus one `verdict.json`/`summary.md` pair filed with
    `source: <the surface that gated the run>` (cli preflight files `cli`,
    not "preflight"). An absent or disabled surface therefore never egresses —
    treat an unchanged record store after a failed gate as the EXPECTED state,
    not a silent loss.

44. **Absurd premises do not reliably hit `UNRESOLVED` in a tiny repo.** "Does
    this repo implement the Delorean flux capacitor charge controller?" scored
    REVIEW 0.58 on a two-file consumer (2026-12-01) — dispatch-with-note, the
    safe band, but a calibration reminder: `UNRESOLVED` (<0.50 → plain
    dispatch) is not guaranteed on obviously false questions at small corpus
    size. POC-84's worse failure (0.87-0.89 RESOLVED on false premises) did NOT
    reproduce on 0.22, but design briefs on tiny repos should expect the
    review band, not the dispatch band, for junk premises.

45. **A loopback LLM endpoint inherits `HTTP(S)_PROXY` — set `NO_PROXY` for
    local servers.** `engine/llm.py` calls `requests`, which honors proxy env
    vars even for `127.0.0.1`. On a machine with `HTTP_PROXY`/`HTTPS_PROXY`
    exported, a local OpenAI-compatible lane (LM Studio, a mock, `127.0.0.1:…`)
    can fail with `ProxyError('Unable to connect to proxy', ... port=9)` after
    three retries instead of reaching the server. Export
    `NO_PROXY=localhost,127.0.0.1,::1` and `no_proxy` to the same value for the
    process that runs `gitreins` (observed 2026-12-01 when the disconnect test
    cut set a dead proxy with no bypass; the harness row QA-GITREINS-18 covers
    the cut, this is the consumer-side workaround).


## MCP consumer notes (2026-12-01 dogfood walk, tick gitreins-dogfood-2026-12-01-04-40-53)

Verified against HEAD 0c513d01 with both the official `mcp` python SDK client
and a raw newline-delimited JSON-RPC client (evidence:
`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/`):

- All dot-named tool names above are live (15/15); DF-GITREINS-POC-106
  verified against behavior. serverInfo/CLI/pyproject all read 0.23.0.
- **Health-check the server with `tools/list`, never `ping`** — the server
  answers -32601 "Unknown method: ping" on every advertised revision until
  DF-GITREINS-MCP-1 lands (`session.send_ping()` raises MCPError).
- **Do not expect repo guard config under judge-driven tier-1** — until
  DF-GITREINS-MCP-2 lands, `judge.evaluate` / `task.complete` / default-
  workdir `commit` run guards with built-in defaults (300s hook / 1200s test,
  engine-wide test_command); only `guard.run` and cross-repo `commit` read
  the repo's `.gitreins/config.yaml` guards block. For a config-faithful
  guarded run: `guard.run` + CLI `gitreins task complete <id>`.
- Error shapes you can code against (re-verified both clients): missing
  required argument -> JSON-RPC `-32602` "tool '<name>' validation failed:
  missing required argument(s): <args>"; unknown tool/method -> `-32601`.
- Boot is fast and not your bottleneck: 0.3-0.7s to banner, tools/list
  ~0.3ms, task calls 1-27ms.
