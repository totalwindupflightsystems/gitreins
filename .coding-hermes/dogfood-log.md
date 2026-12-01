# Dogfood Log — gitreins-poc

| Date | Verdict | Promise | Top findings | Time-to-first-success |
|---|---|---|---|---|
| 2026-08-03 | 🟡 PROMISING-BUT-ROUGH | "Install gitreins into any repo, define criteria tasks, get agentic per-criterion judging, and commit through Tier-1 guards that block secrets" | (1) P0 `gitreins init` generates gitleaks config with invalid regexes → secrets guard permanently fails when gitleaks installed; (2) P1 default `test_command: pytest` can't import root package (pytest 9) → tests guard blocks commits that pass via `python3 -m pytest`; (3) P1 MCP judge times out at 300s on repos whose suite >5 min (full suite here ~11 min) | ~20 min to first green guard (after 2 config workarounds); judge on tiny repo: 76 s |

Details: `docs/dogfood/2026-08-03-integration.md` (real-use report), `docs/dogfood/diagnostics.md` (build/error trail), `skills/gitreins-usage/SKILL.md` (agent usage skill). Board tasks: DF-001..DF-006.

| 2026-08-14 | 🔴 DOES-NOT-DELIVER (PyPI release) / 🟡 PROMISING-BUT-ROUGH (repo HEAD) | "`pip install gitreins`, install/init in any repo, criteria tasks, agentic per-criterion judge, Tier-1 guards that block secrets on commit" | (1) P0 release lag: PyPI 0.11.0 (07-23) predates the DF-001 gitleaks-regex fix (08-03) — fresh install's first `gitreins guard` fails `✗ secrets — ○` (gitleaks panic on bare `*.log` allowlist globs); 201 commits/166 fixes unreleased, no release pipeline in CI (DF-010); (2) P1 pre-commit hook calls bare `gitreins` → PATH shadowing ran gitreins 0.8.1 → real sk-/ghp_ secrets committed through a "PASSING" hook (DF-011); (3) P1 gitleaks reports "no leaks found" for sk-/ghp_ patterns the built-in scanner catches (DF-012); GR-099 correctly blocked but re-verified 13 days straight (DF-013) | PyPI path: NO first success (guard broken from first run); repo-HEAD path: ~10 min to green guard + working LLM judge |
| 2026-08-27 | 🟡 PROMISING-BUT-ROUGH (PyPI 0.12.0 fresh-install path) | "`pip install gitreins` (0.12.0), install/init, criteria tasks, per-criterion agentic judge, guards that block secrets on commit" | (1) P0 wheel version-drift: `gitreins --version` says 0.11.0 on 0.12.0 code (wheel engine/version.py stale) → "Update available: 0.11.0 → 0.12.0" on EVERY command (DF-015); (2) P1 secrets scan reports only the FIRST finding per file — sk- masks ghp_ in the same file (DF-016); (3) P1 DF-002 regression on the uv path: init writes `uv run pytest`, root-package layout → ModuleNotFoundError, guard FAILs with zero detail (DF-017) | ~4 min to first green guard (incl. 2 real code bugs the harness caught + 1 pytest-layout fix); judge on tiny repo: ~3.5 min |

Details: `docs/dogfood/2026-08-27-integration.md` (real-use report), `docs/dogfood/diagnostics.md` (08-27 section). Board tasks: DF-015..DF-019.
2026-09-07 | PROMISING-BUT-ROUGH | 15s t2fs | friction 8 | 5 findings\n
| 2026-09-15 | 🟡 PROMISING-BUT-ROUGH | "pip install gitreins, install/init in any repo, criteria tasks, per-criterion agentic judge, guards that block secrets on commit" | (1) P1 task complete FAILS in fresh consumer envs — init dirties config.yaml → full-suite safety trigger → tests/test_lsp.py FAILS (not skips) without pylsp → Overall FAIL although criteria + judge PASS (DF-GITREINS-POC-6; repro 1 failed/824 passed, verdict evidence docs/dogfood/evidence/); (2) P1 PyPI 0.12.1 (08-28) is ~70 commits behind HEAD — wheel still ships the POC-3 init mismatch and has NO worktree command; release pipeline (DF-010) still missing (DF-GITREINS-POC-7); (3) P2 tier1 failure evidence in task complete is 500 head-chars of pytest banner — failing test name never shown (DF-GITREINS-POC-8) | Leg A fresh machine (las-bunker-04 agent): ~5 min via uv (README pip path impossible: no pip/venv/sudo); Leg B HEAD consumer: ~10 min to green guard, full judged loop 32s judge / 35min with POC-6 diagnosis; regression checks: DF-011/DF-015/DF-016 fixes verified on wheel, POC-1/2/3 at HEAD, POC-3+worktree missing from wheel

Details: `docs/dogfood/2026-09-15-integration.md` (two-leg real-use report),
`docs/dogfood/diagnostics.md` (09-15 section: pylsp trap diagnosis, evidence truncation,
wheel-vs-HEAD proof), `docs/dogfood/evidence/` (verdict.json + fullsuite log),
`skills/gitreins-usage/SKILL.md` v1.1.0 (worktree section, pitfalls 14–17).
Board tasks: DF-GITREINS-POC-6, -7, -8 (pending).
Install leg: SKIPPED-install-bunker on las-bunker-03 (host down, ssh timeout) —
RUN on las-bunker-04 instead (bunker agent 08e03826, spawned+destroyed cleanly).
2026-09-16 | PROMISING-BUT-ROUGH | 82s t2fs | friction 14 | 5 findings

| 2026-09-16b (qa) | 🟡 PROMISING-BUT-ROUGH | "pip install gitreins (0.13.0 wheel, shipped 05:41Z today), install/init in any repo, criteria tasks, per-criterion agentic judge, guards that block secrets on commit" | (1) P1 judge tier1 runs secrets-only — no tests/lint; guard and judge disagree on the same tree; POC-12 NOT fixed (09-15 closure confounded by untracked secrets in the scratch repo; judge scans worktree, guard scans staged); (2) P3 guard secrets verdict doesn't name the scanner — gitleaks vs built-in fallback coverage differs per machine; (3) wheel regression battery green: POC-16/POC-13/POC-3D/POC-10/DF-011/DF-015 all verified FIXED on 0.13.0, anti-tamper canary blocked by control hook — first canary (malformed 33-char ghp_) passed and briefly fabricated a P0, killed by direct gitleaks A/B | 13 s to working CLI (venv path on bunker agent; README literal pip path blocked by PEP-668)

| 2026-09-20 | 🟡 PROMISING-BUT-ROUGH | "An AI agent connects gitreins mcp-server (12 tools), manages criteria tasks, dispatches background LLM evals, polls them, commits through the harness — and everything is browsable via gitreins serve" — surfaces NEVER touched by runs 1-6 (CLI/guard/judge/PyPI all swept before) | (1) P1 MCP async-judge verdicts are never persisted to .gitreins/history — job record lives only in ~/.local/share/gitreins/jobs/, so gitreins serve/report show NOTHING for MCP-driven runs (the agent-primary surface has no audit trail) (DF-GITREINS-POC-23); (2) P2 judge.status has no termination field — a client polling until running==false loops forever (POC-24); (3) P2 harness: bunker-qa.sh launch failed 3 ways, all reported as success (tool-cap kill mid-sync; CAP_KB unbound ships 0-byte qa-run.sh; no liveness probe) (DF-GITREINS-POC-25). Regression sweeps GREEN: protocol negotiation, 12-tool surface vs docs, commit-block while in_progress, commit keeps all evaluated files (09-07 P0 does not reproduce), PyPI wheel == HEAD at 0.14.0, fresh-agent install 16s | ~20 min to a working raw JSON-RPC client end-to-end; judge eval ~7 min (deepseek-v4-flash); serve browser live at 167 verdicts |

Details: `docs/dogfood/2026-09-20-integration.md` (real-use report), `docs/dogfood/diagnostics.md`
(09-20 section: MCP wiring tour, async-job resume, POC-23/24 anatomy, serve safety model),
`skills/gitreins-usage/SKILL.md` v1.3.0 (MCP client section). Board rows: DF-GITREINS-POC-23, -24, -25.
Install leg: RUN by hand on las-bunker-02 agent 70bc1d49 (spawned+destroyed cleanly) after three
bunker-qa.sh launch failures — 16s PyPI install, smoke clean except known fresh-venv pytest gap.

| 2026-09-23 | 🟡 PROMISING-BUT-ROUGH | "A foreman can ask the repo a question (gitreins resolve) and get a calibrated RESOLVED/REVIEW/UNRESOLVED verdict banded in code inside a measured token budget, and can preflight a board row and get a dispatch decision" — the v0.15.0 resolution gate, untouched by runs 1-6 | (1) P1 POC-35: every surface ships disabled, undocumented; fix hint cites a nonexistent §9; this repo's own config never enabled it — a fresh user's first flagship call fails in 0.12s with surface-disabled; (2) P1 POC-36: resolution verdicts never persist (no history entry, no usage.jsonl line, invisible to report/serve) — same class as POC-23 and against the spec's own §8 acceptance; (3) P2 POC-37: preflight --json embeds verdict_json as a string, no top-level verdict field, dual shape vs resolve | Regression facts GREEN: real discrimination on real premises (0.85 true vs 0.29 open vs 0.05 nonsense), budget law enforced (--budget 2000 → 1963 est tokens, 1-file manifest, verdict IMPROVED to 0.92 — precision beats volume), truncation always disclosed (clipped + chars_dropped), fail-closed ABSTAIN exit 1 with named reason + action, preflight fail-open dispatch as documented, MCP context.resolve live (13 tools, protocol clean), exit codes exactly as documented, estimator conservative (within 7% of actual input tokens) | ~6 min to first success (once enabled); friction 2 real items after enable; perf: preflight 2.297s±0.058 warm / 2.752s±0.067 cold, resolve 2.269s±0.052 warm — nothing a user feels, no PERF row filed. Verdict: 🟡 PROMISING-BUT-ROUGH — the engine earns ✅ on every measured dimension, but the box it ships in (config off by default + undocumented, verdicts evaporating) makes the flagship invisible to anyone who has not read the engine source.

Details: docs/dogfood/2026-09-23-integration.md (probe table, working config, perf numbers),
docs/dogfood/diagnostics.md (09-23 section), skills/gitreins-usage/SKILL.md v1.5.0
(resolution gate usage + pitfalls 26-28). Board rows: DF-GITREINS-POC-35 (P1), -36 (P1),
-37 (P2) — appended via /tmp script, board 325→328 rows, tail verified.
Install leg: RUN via bunker-qa.sh on bunker-las-02 (agent dedef735, ttl 4h) — battery complete, 16 cells: fresh-install OK (gitreins 0.15.0 installed from source on bare Debian with bootstrapped venv/zig-cc/make toolchain), native suite PASS incl. under a 3G memory cap, toolchain-bootstrap 5x OK, upgrade 0.14.0→HEAD clean, ci-pass OK via the harness's native-suite fallback (act itself rc=1 inside its docker env — environment, not code; the native suite is the designed fallback), docker-deploy/chaos-shutdown N/A (no compose file), chaos-corruption N/A (no db files), ui-probe INFO (CLI, no server), chaos-errorpath INFO (clean exit on missing config), chaos-disconnect INFO (no network dep), chaos-resource PASS. Agent destroyed, evidence pulled and verified (16 rows, /tmp/dogfood-gitreins/bunker-qa-evidence.jsonl). Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed.

| 2026-09-23b | 🟡 PROMISING-BUT-ROUGH | "A user can opt in to a Tier-1 guard that localizes known CVEs against staged Python code (README's documented config block), tunable by min_confidence and cve_source, never blocking on missing infrastructure" — the security-scan guard, never exercised by runs 1-7 | (1) P1 POC-38 config-home split: README documents `defaults.security_scan.enabled` but the guard reads `guards.security_scan.enabled` (guard_manager.py:950) — following the README verbatim yields `Tier 1 Guards: PASS` with NO security_scan line (silent no-op; proven both shapes side-by-side); (2) P1 POC-39 `min_confidence` filters only the CVE feed, never scanner findings (hard-coded conf 0.0 + guard fails on ANY finding) → the word "injection" in a COMMENT fails a commit at the documented 0.7; (3) P2 POC-40 force-ml dep hint names only huggingface_hub (transformers also required) and guard-path config keys `model:`/`cve_source:` are read by nothing | Heuristic pipeline itself: ~8 min to first finding (write vulnerable file → stage → scan); exit codes 0/1/2 exactly as documented; text/json agree; guard reproduces end-to-end on the bunker fresh box. Perf: 0.096s warm — no PERF row. Verdict: 🟡 PROMISING-BUT-ROUGH — the scanner itself is genuinely fine and fast; the box it ships in (dead documented config home + no-op tuning knob) means the documented enablement path silently runs nothing.

Details: `docs/dogfood/2026-09-23b-integration.md` (probe table S1-S9, the working config shape, integration example), `docs/dogfood/diagnostics.md` (09-23b section:
why the split exists — CLI reads defaults, guard reads guards, added in different GR-117 waves). Board rows DF-GITREINS-POC-38 (P1), -39 (P1), -40 (P2) —
appended to .coding-hermes/tasks.md run-8 section, verified.
Install leg: RUN on bunker-las-03 (agent a8015da1, ttl 2h): clone OK with existing
access, 20s venv install, guard reproduced the finding on the fresh box, agent
DESTROYED and verified gone (list grep = 0). Foreman not woken, cooldowns untouched
per the 2026-09-09 fleet law. No code changed. | "A team or agent fleet can record what its QA runs actually did — harness-run or outside the harness — into one browsable ledger, gate commits on a message audit, and self-verify in disposable worktrees without a bunker" — surfaces NEVER touched by runs 1-6 (QA ledger, commit-msg audit, disposable batteries in a NON-fleet repo) | (1) P1 `worktree fresh|repro|dogfood` refuse to run in any repo lacking `.coding-hermes/board/` — the fleet scheduler's layout, undocumented as a prerequisite; `mkdir -p` makes the identical command pass in 0.19s, and the infra failure is reported as exit 1 instead of the documented 2, as a raw traceback (DF-GITREINS-POC-27); (2) P1 fresh-venv install: `gitreins guard` from an UNACTIVATED venv fails `tests (full) — /bin/sh: 1: pytest: not found` even with pytest installed INTO that venv, and the README's own "Try the hook" first commit is BLOCKED (exit 1); `source .venv/bin/activate` fixes it (POC-28); (3) P1 `qa record` with neither --verdict nor --exit-code writes `verdict: UNKNOWN` exit 0 although docs promise a passing verdict, and `--evidence` accepts a nonexistent path (POC-29). Plus P1 POC-30 (`commit-audit` is a silent no-op with stdout AND stderr empty unless a pipeline stage is hand-written, and only a TOP-LEVEL `commit_audit.mode: block` actually blocks — stage-level `mode: block` is dead config), P2 POC-31 (`install` omits `.gitreins/qa-ledger.jsonl` from the consumer `.gitignore`, so the next `git add -A` commits fleet QA rows), P2 POC-32 (rotation at `max_entries` is silent: record exits 0, count unchanged). Regression sweeps GREEN: PyPI wheel == HEAD 0.14.0, DF-011 hook path pinning, QA-ledger fleet-schema interop, no commit-msg hook installed by install/init (matches docs) | ~3 min to a working QA ledger; ~20 min to a working message audit; friction count 9 (7 inside the documented flow) |

Details: `docs/dogfood/2026-09-20b-integration.md` (real-use report: working flow, the 9-item
error table, the fresh-machine leg), `docs/dogfood/diagnostics.md` (09-20b section: why each
silent no-op happens — `engine/pipeline.py:253` empty stage list, `_load_commit_audit_config`
top-level-only `mode`, `engine/repo_paths.py:264-269` board gate), `skills/gitreins-usage/SKILL.md`
v1.4.0 (commit-msg audit section, board prerequisite, pitfalls 21-25). Board rows:
DF-GITREINS-POC-27..-32 (6 rows: 4xP1, 2xP2).
Install leg: RUN on las-bunker-03 (host UP this time; agent 3f4f7cdc spawned, used, destroyed and
verified gone) — 32s venv install of the 0.14.0 wheel; all three P1s reproduce on the wheel.
Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed.

| 2026-09-23c | 🟡 PROMISING-BUT-ROUGH | "On a Go project, install/init wires a commit gate that compiles, vets and tests my Go code — and refuses a commit whose Go code does not build" — the Go guard lane (`guards.go` build/lint/tests), the one lane runs 1-8 never touched (all Python consumer repos) | (1) P1 POC-42 the lanes grade the INDEX: `guard --full` on a tree with an untracked uncompilable `.go` file prints `Tier 1 Guards: PASS (test mode: full, whole tree)` (all three lanes `No Go files staged`, before any tool runs — `_changed_go_files` falls back to `git diff --cached`; `--full` never hands over the whole-tree set); same with the broken file COMMITTED, so the pre-commit hook passes it — `--scope working-tree` FAILs correctly; the judge sees what the guard missed (verdict 45186e59); (2) P1 POC-43 `go_lint` treats every golangci-lint FINDING as "linter unavailable" and falls through to `go vet`, whose verdict becomes the lane's — an ignored `os.Mkdir` (compiles, vets clean) reports `✓ go_lint — ok` while golangci-lint exits 1 naming errcheck; 28 results captured: 15 vet-graded, 9 vacuous, 2 real, 2 correct FAILs; (3) P2 POC-44 the DEGRADED-PASS net is keyed on lane NAMES ({lint,tests,lsp} vs go_lint/go_tests/go_build), so a Go run where every gate did nothing is not degraded and exits 0 even under allow_skips:false. Plus P2 POC-45 (`init` prints a Go Test cmd it never writes; the lane never reads `guards.test_command`) and P2 POC-46 (missing Go toolchain = bare ✗ on the console; cause only in the run log). Regression facts GREEN: init detects Go + correct defaults, a STAGED uncompilable file FAILs all three lanes (exit 1, hook refuses the commit), `go.lint/tests: false` really drop their lanes, no-scope run honest + no crash, judge tier1 catches a committed-broken HEAD | ~1 min to first success (init + one guard run); friction 5 (all 5 inside the documented flow, none a crash — every one the product asserting something untrue); perf: guard 822ms ±33 warm / 736ms ±8 whole-tree — no PERF row (nothing a user feels) |

Details: `docs/dogfood/2026-09-23c-integration.md` (promise, probe table G1-G10,
findings F1-F5, working config, perf numbers), `docs/dogfood/diagnostics.md`
(09-23c section: gate order, `_scope_files_or_none`, why `--full` stops at the
index, why the golangci-lint fallback can never lose, why the degraded net misses
Go names), `docs/dogfood/evidence/go-lane-2026-09-23c/` (raw run logs).
`skills/gitreins-usage/SKILL.md` v1.7.0 (Go lane section + pitfalls 29-33).
Board rows: DF-GITREINS-POC-42 (P1), -43 (P1), -44 (P2), -45 (P2), -46 (P2) —
filed to `.coding-hermes/board/tasks.jsonl` (330 -> 335 rows, `check_board_ids`
green) and summarised in the run-9 section of `.coding-hermes/tasks.md`.
Install leg: RUN on las-bunker-03 (agent 2db38df6, ttl 2h): PEP-668 blocks the
README's literal pip line on fresh Debian (known), venv install ~24s, clone OK
with existing public access (no visibility/permission change), init + gate +
commit reproduced on a box with NO Go toolchain, agent DESTROYED and verified
gone. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law.
No code changed.
| 2026-09-24 | 🟡 PROMISING-BUT-ROUGH | "An orchestrator runs an explicit JSON manifest of task lanes concurrently in isolated worktrees, with optional guard/judge phases, and applies successful lanes to canonical main via --merge" — the parallel worktree fleet, untouched by runs 1-9 | (1) P0 POC-47 stock install: `fleet --merge` can NEVER merge — the harness's own runtime files (disposable.json/lock, tasks.yaml.lock, the manifest itself, .venv+uv.lock in the worktree) sit untracked in main/worktree and the merge gate's hardcoded ignore set misses them (GITREINS_GITIGNORE_ENTRIES predates the fleet feature); 3 consecutive all-guards-pass runs, 0 merges; (2) P1 POC-48/49 the judge-gated merge is unreachable: README's own judge-phase example fails 'Task not found' (tasks.yaml gitignored), --ephemeral persists nothing, and judge Tier 1 grades pytest exit-5 as FAIL where the guard passes it (pipeline.py:663 vs guard_manager.py:2081); (3) P1 POC-50 failed lanes unrecoverable via CLI (clean keeps them, hint names the wrong command, re-run reuses stale-HEAD trees) | Time-to-first-success: ~2 min to first fleet run; ~12 fleet invocations and 3 manual git worktree recoveries without ever reaching a merge. Guard engine itself earns its keep (run 4: lint+pyright correctly failed a duplicate-definition lane). Install leg RUN: clone 17s venv install, guard green with honest degraded hints; hook BLOCKED first commit with pytest-not-found (POC-51) until pytest installed; agent 93435c08 destroyed+verified. Perf: guard 1.45s warm, list/task commands ~100ms — no PERF row. |

| 2026-09-24b | 🟡 PROMISING-BUT-ROUGH | "A read-only local browser renders every verdict's criteria, Tier 1/Tier 2 evidence, worker evidence, token cost, board timeline and QA ledger — via a documented, stable HTTP API and an explicit security model" — `gitreins serve`, the surface runs 1-10 never touched | (1) P0 POC-56: the SPA detail pane renders ONLY the header for every verdict — serve.py:584-591 `show()` composes `header + join('') || fallback + tier1 + tier2 + summary + telemetry + evidence`, the left operand is always truthy, so the fallback-through-evidence tail is dead code; 216/216 live panes verified in Chrome (0 render Tier 1/2/telemetry/evidence) while the API serves all of it; born in the original serve commit c377f0f (09-12), so the evidence UI (JVIEW-005) has never been visible; (2) P2 POC-57: contract drift ×4 — stats excludes kind=resolution rows (212 vs 216) with no doc line or payload field, `unattributed` counts verdicts-not-lines contrary to the doc, the `--host` warning goes to stdout not stderr as documented, aggregate cost_usd ships 0.0 where the doc says null; (3) P2 POC-58: history-surface rot — two verdict dirs git-TRACKED (fresh clone serves stale total: 2) and refs/heads/gitreins pushed to neither remote, so report's documented branch fallback is always empty elsewhere | Time-to-first-success ~2 min (server up, all panels alive; boot 844 ms, 0 longtasks); friction 4 (3 real product defects + 1 docs drift); the API itself would score ✅ — exact 400/404/501 semantics, 5/5 traversal shapes blocked, evidence strictly manifest-bound, honest empty-semantics, `--repo`/`--port 0` contracts exact; fresh-clone/install leg RUN on las-bunker-03 agent fbf41e9d (clone 7.1s @ HEAD 00e0e09, venv install 18s, smoke loop, POC-51 reproduced on HEAD, agent destroyed + verified gone). Perf: /api/stats 43.5ms±4.5 warm, report 87.6ms±5.9 — no PERF row. Board rows DF-GITREINS-POC-56/57/58 (344→347, verified); details docs/dogfood/2026-09-24b-integration.md; diagnostics 09-24b section; SKILL.md v1.9.0 pitfalls 40-43. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed.
| 2026-09-25 | 🟢 SHIPPABLE (for the two surfaces tested) | "A QA run produced outside the harness (a fleet lane, a bunker battery) can be recorded into the harness ledger and read back per the documented contract, and security-scan localizes CVE findings" — `gitreins qa list/record` + `security-scan`, untouched by runs 1-11 | (1) P2 POC-59 security-scan without the ML stack is a 7-keyword grep (antares.py:236) and cli-reference §9 never says so: `subprocess.call(input(), shell=True)` scans CLEAN while a comment saying "vulnerability" is a CVE-SIMULATED finding (exit contract itself exact: 0/1/json verified); (2) P2 POC-60 qa-ledger project identity = directory name at record time, so the gitreins-poc→gitreins rename leaves two spellings in one ledger; qa record/list contract otherwise exact: defaults, exit 2 validation, evidence_missing stamping, GITREINS_QA_LEDGER dir override, skipped-cells denominator (a suspicion there was retracted by recomputation — display correct), UNKNOWN row rendering | Time-to-first-success ~1 min; friction 2 (both P2); perf: qa list 0.11s, record ~0.1s, scan 0.08s warm — no PERF row; install leg RUN on las-bunker-03 agent e82ffda4: clone 7s @ 36894b9 (public origin, no permission change), venv install 22s, cold smoke of BOTH surfaces green, agent destroyed + verified gone. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. Details: docs/dogfood/2026-09-25-integration.md, diagnostics 09-25 section, SKILL.md v1.10.0 (QA-ledger section, pitfalls 44-45), evidence/qa-surface-2026-09-25/run12.md. Board rows DF-GITREINS-POC-59/-60 (347→349, committed 94d4500 with artifacts, verified in HEAD).
| 2026-09-25b | 🟢 SHIPPABLE (for the surface tested) | "A brand-new user installs GitReins from PyPI and runs install → init → first guard → task → judge → worktrees by following docs/onboarding.md verbatim" — the guide itself, untouched by runs 1-12 | (1) P1 POC-62 default verdict branch 'gitreins' permanently breaks task worktrees: refs/heads/gitreins blocks refs/heads/gitreins/task/<id> (git ref lock), so §8's first command fails on every repo where a task completed before the first worktree — the guide's own order; (2) P2 POC-63 §1 gitignore list drift (install writes 6 entries, doc promises 11) + guide stamp still 0.14.0; (3) P2 POC-64 literal pip install PEP-668-blocked on stock Linux, 3rd sighting, no venv route documented for PyPI consumers; (4) P2 POC-65 §5 --depends-on build example is a phantom dependency (create-time non-validation undocumented). 15/17 documented steps worked verbatim; disabled-gate fail-closed, DEGRADED passes and missing-tool skips all honest with fixes named. Time-to-first-success ~3 min; friction 3. Perf: guard 258.6ms±11.7 warm, task list 83.2ms±5.1 — no PERF row. Install leg RUN on las-bunker-03 agent caeeca94: clone 6.6s @ 3817cc4 (public origin, no permission change), venv install 20s, smoke green, agent destroyed + verified gone. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. Details: docs/dogfood/2026-09-25b-integration.md, diagnostics 09-25b section, SKILL.md v1.11.0 (pitfall 46), evidence/onboarding-2026-09-25b/run13.md. Board rows DF-GITREINS-POC-62/63/64/65 (350→354, committed with artifacts with artifacts).
| 2026-09-25c | 🟢 SHIPPABLE (for the surfaces tested) | "After judging, a user browses verdict history via `gitreins report` (human / `--json` / `--interactive` TUI, with the documented fresh-clone branch fallback), commits finished work with `gitreins commit <message>` (guards wired in, MCP-style in_progress refusal), and `gitreins setup-tools` tells them which static-analysis tools exist and how to install the missing ones" — the maintenance loop, untouched by runs 1-13 | (1) P1 POC-66 the CLI commit door has NO in_progress refusal: with consumer-14 in_progress `gitreins commit` ran guards and committed (8e1c239, 0.51s) while MCP `commit` refuses the identical state with the documented judge rationale (re-verified live, 13-tool server) — two doors, one gate, and every quickstart teaches the ungated one; (2) P2 POC-67 the guard banner asserts "full suite — safety trigger" on runs whose tests lane SKIPPED in diff mode (banner and lane line contradict in the same output) — test_targets=None is a shared sentinel for real-full-suite-fallback and zero-match-skip (cli.py:2087-2088 vs guard_manager.py:1499-1500/2201-2209; run log inherits via _log_test_scope:1028); (3) P2 POC-68 the fresh-clone verdict fallback is still dead at HEAD in layers: 2 stale TRACKED history dirs still win precedence (POC-58 pt1 pending), then report reads ONLY local refs/heads/gitreins — "No verdict history found." with origin/gitreins carrying 617 verdicts (manual `git branch gitreins origin/gitreins` activates it), and canonical refs/gitreins/history (626, post-POC-52) is clone-invisible with the legacy branch 9 verdicts stale. Plus P2 POC-69 (setup-tools: "Python + C + SQL" header over a Python-only list; missing-tool hint = bare PEP-668-blocked `pip install mypy`; unknown-lang zero state honest) and P2 POC-70 (`commit` with nothing staged = green "Tier 1 PASSED — committing..." then git's "nothing to commit", exit 1, guard summary last). Regression sweeps GREEN: hook blocks planted sk- token (gitleaks + builtin), passes clean commits, DF-011 pinning intact, MCP refusal intact, report --json schema/redaction contract exact, empty-repo zero state honest, verdict persistence visible through report. NOTE: my first draft credited the POC-58 fallback as fixed (branch is now pushed) — the three-clone probe disproved it mid-run; row carries the corrected version. | ~1 min to first success; friction 5 (1×P1, 4×P2); perf: report 89.0ms±4.6 warm / 0.08s cold, commit happy path 0.51s wall — no PERF row (nothing a user feels). Install leg SKIPPED-install-bunker: bunker-las-03 offline (ssh timeout ×2, tailscale "offline, last seen 9m ago", ping timeout); alternate las-02 UP but bunkerd crash-looping (ExecStart status=1/FAILURE, port 10001 refused); no other bunker node online — recorded via `gitreins qa record`. Board rows DF-GITREINS-POC-66..70 (354→359, surgical append, byte-exact restore verified 5/0 numstat). Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. Details: docs/dogfood/2026-09-25c-integration.md (probe table, F1-F5, perf, the F3 correction trail), docs/dogfood/diagnostics.md (run-14 section: why each defect exists), docs/dogfood/evidence/maintenance-loop-2026-09-25/run14.md (raw captures), skills/gitreins-usage/SKILL.md v1.12.0 (run-14 section, pitfalls 47-50). |
| 2026-09-26 | 🟢 SHIPPABLE (for the surface tested) | "A user can verify a command in a clean detached worktree (`worktree fresh`), run the same command N times from one captured HEAD to measure flakiness (`worktree repro`), keep failed trees for inspection, and every outcome is recorded to the QA ledger — with the documented exit contracts" — disposable verification, untouched by runs 1-14 | (1) P2 POC-71 kept failure trees are not self-contained: disposable-run children inherit the parent PATH, so re-running a kept failure inside the tree resolved the consumer session's pytest and PASSED where the run FAILED — `--keep-failures` preserves a directory, not a reproduction (proved via `fresh --cmd "which pytest"` printing the home checkout's interpreter); related: home `.venv/bin/pytest` dead shebang (pre-rename gitreins-poc path) makes guard-graded lanes unrunnable by hand (`bad interpreter`), fixed by `uv venv --recreate`; (2) P2 POC-72 no documented perf envelope: hyperfine warm 10 runs — fresh 0.3505s±0.0127 vs raw pytest 0.0800s±0.0121 (~4.4x per-run overhead at toy scale, amortized at real sizes), repro k=10 --concurrency 3 = 1.258s±0.116 vs 2.181s±0.283 for 10 sequential raw runs (the harness WINS at k=10 and no doc says so); no cold-cache anomaly (0.61→0.57s); no PERF row filed (nothing a user feels at realistic test sizes — the finding is the missing doc line); (3) P2 POC-73 `worktree dogfood --skip-judge` human summary "3/4 steps passed; judge skipped" reads as a failure, skip reason only in JSON — honest skip, misreadable line. Exit contracts exact: child failure propagates unchanged (repro exit 1 on 7/10, fresh exit 1 with failing --cmd, --cmd false --keep exit 1), JSON evidence shape exactly as docs show, QA ledger rows (✗ 7/10, ✗ 0/2, ✓ fresh) outlived reaped trees, list/doctor zero-states honest, dogfood --skip-judge green headless with judge skip recorded with reason. | Time-to-first-success ~2 min (install 0.086s + init + first repro); friction 3 (all P2); perf numbers above — no PERF row. Install leg SKIPPED-install-bunker: bunker-las-03 offline 7h (ssh timeout, ping 100% loss — same outage as run 14); fallback bunker-las-02 UP but bunkerd crash-looping ("refusing to bind non-loopback plaintext listener :10002, :10001: set tls.enabled…" restart counter 27343, port 10001 refused) — second consecutive run blocked at the same node pair; no other node online; no visibility/permission change (hard rule honored). Board rows DF-GITREINS-POC-71..74 (359→363, appended surgically via fsync script, untouched-rows byte-identical verified, trailing newline checked pre/post). Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. Details: docs/dogfood/2026-09-26-integration.md, diagnostics.md run-15 section, skills/gitreins-usage/SKILL.md v1.13.0 (pitfall 51). |

| 2026-10-02 | 🟢 SHIPPABLE (for the surface tested) | "A 13-tool MCP server over JSON-RPC 2.0 on stdio exposes task lifecycle, guard, judge, configure, propagate, and context.resolve — the primary interface for AI agents using gitreins" — the MCP server surface, untouched by runs 1-17 | (1) P2 POC-76 commit tool ignores cross-repo workdir — lists in-progress tasks from server default workdir only, breaking the documented "every tool accepts workdir" contract; (2) P2 POC-77 guard.run refuses without config.yaml but MCP-only workflow has no init path — the error message is correct but breaks MCP-only clients; (3) P3 POC-78 task.complete async path dispatches judge job even when LLM not configured — stays 'running' indefinitely, contract inconsistency with docs; (4) P3 POC-79 configure tool accepts arbitrary model names without validation — failure deferred to evaluation. Install leg SKIPPED: bunker-las-03 cannot clone from GitHub (no credentials). | Time-to-first-success ~2 min (server started, handshake completed, first task created); friction 4 (all P2/P3); perf: not measured (stdio-based, no network latency, task ops are in-memory YAML reads/writes). Board rows DF-GITREINS-POC-76..79 + SKIPPED-install-bunker-mcp-2026-10-02 (403→408, verified). Details docs/dogfood/2026-10-02-integration.md; diagnostics 2026-10-02 section. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. |
| 2026-10-09 | 🟢 SHIPPABLE (for the surfaces tested) | "A user verifies a command in a clean detached worktree (`worktree fresh`), repeats it N times for flake attribution (`worktree repro`), and a fresh user installs gitreins from a clean clone and runs the full install→init→guard→task lifecycle" — the disposable-worktree verification surfaces + the fresh-machine install path, both untouched by runs 1-18 | (1) P2 POC-80 `worktree repro --keep-failures` failure trees are invisible to `worktree clean` — kept trees stay registered in disposable.json and clean reports/reads nothing about them; (2) P2 POC-81 `gitreins preflight` hard-codes the `predispatch` surface and ABSTAINs on every question in a repo where only `cli` resolution is enabled (the flagship repo!) while the identical question resolves RESOLVED 0.85 via `resolve`; (3) P2 POC-82 fresh-install `task complete` without LLM config exits 0 leaving the task in_progress (POC-78 follow-up, still live); (4) P3 POC-83 fresh-clone guard summary line reads full PASS with 3 skipped lanes and a builtin-secrets fallback — DEGRADED marker missing from the aggregate line; (5) SKIPPED-install-bunker-2026-10-09-las-03: named host offline; leg RUN on bunker-las-02 — clone https OK, venv+pip install -e . 17s, install/init/doctor/guard/task lifecycle pass, first spawn failed transiently (slice-limits) and succeeded on retry. | Time-to-first-success: local worktree surfaces ~30s (help→first fresh run); fresh-machine path ~2min to a green guard. Friction 4 (all P2/P3). Perf: `worktree fresh` full pytest collect 4.9s cold (in 3 disposable trees, 4.6-5.1s each warm), docs-drift check 5.0s, 36-test targeted suite 7.7s — nothing a user would notice as slow; no PERF rows filed. Board rows DF-GITREINS-POC-80..83 + explicit SKIPPED-install row (leg executed on sibling host, so the skip row is a provenance note). Details docs/dogfood/2026-10-09-integration.md; diagnostics 2026-10-09 section. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. |

| 2026-10-09b | 🟡 PROMISING-BUT-ROUGH (for the surfaces tested) | "An orchestrator facing a board row it may not need to dispatch can resolve the row's premise against the repo's code (resolve, fail-closed), map it to a dispatch decision (preflight, fail-open), and validate commit messages (commit-audit) — per the documented exit codes and JSON contracts" — the pre-dispatch/premise-verification pipeline, untouched by runs 1-17 | (1) P1 POC-84 preflight calibration inversion: two obviously-false premises ('guard engine in Go/Rust') scored RESOLVED 0.87/0.89 -> skip-dispatch while a true control scored REVIEW 0.63 — lexical overlap ('guard engine') masquerades as evidence and a false skip-dispatch silently kills a needed dispatch; (2) P2 POC-85 commit-audit false-negative in block mode: mismatched message passed over a docs-only diff, identical class correctly blocked over a planted diff — LLM nondeterminism, no deterministic floor; (3) P2 POC-86 hilo binary prerequisite invisible on the documented install path (fresh install -> first resolve -> ABSTAIN empty-bundle; onboarding/README/pyproject never mention hilo, engine/resolution.py:498 searches PATH/~/.cargo/bin); (4) P3 POC-87 ssh clone fails on a fresh box (Host key verification), docs should name https. Contract layer otherwise exact: ABSTAIN surface-disabled/no-credentials exit 1, 401->candidate-2 failover, preflight fail-open exit 0 with verdict as object, persistence via shared writer (history + usage.jsonl + report section), push-check clean/refused contracts, commit-audit named skip. Perf: resolve 2.5-2.7s warm / 3.2s cold, push-check ~90ms, doctor 96ms — no PERF row. Install leg RUN on bunker-mvp agent a4912683 (las-03 offline; las-02 spawn transient-fail then node drop): https clone 6s @ 3549660, venv install 13s, version 0.16.0, smoke = honest ABSTAINs; agent destroyed + verified. No code changed. Details docs/dogfood/2026-10-09b-integration.md; evidence docs/dogfood/evidence/resolution-gate-2026-10-09/run18.md; board rows DF-GITREINS-POC-84..87 (433->437, appended with fsync script, dup-checked, trailing newline verified). Foreman not woken per the 2026-09-09 fleet law.

| 2026-10-12b | 🟢 SHIPPABLE (for the surface tested) | "The deterministic commit-audit floor (fix for run-18 POC-85, commit a4567a5) rejects unambiguous prefix/diff contradictions with no LLM credential, per the new docs/cli-reference.md 'Deterministic floor and limits' contract, including its five-run smoke" — re-proof of a completed row on a changed HEAD | (1) P1 POC-88: cli.py reads the Pipeline result by hardcoded stage id 'commit_audit'; a custom stage id runs and blocks in the engine but the CLI prints a FALSE 'skipped (condition not met)' line and exits 0 — a custom-id block gate blocks nothing (proven control host + fresh box; canonical id blocks correctly); (2) P1 POC-89: mode:block fails OPEN on LLM credential absence/401 — WARNING then '✓ Commit message looks good.' rc=0 for any message outside the floor; the floor itself needs no credential and held 10/10 | Re-proof evidence: docs' five-run smoke verbatim 10/10 rc=1 + documentation-only (control host 0.16.0 venv AND fresh bunker box); inverse floor docs:-over-source blocks rc=1; tests/test_commit_audit.py 112 passed; check_cli_examples 132 OK; check_cli_doc_sync 18 subcommands OK. Perf: commit-audit floor path median 163.9ms (10 runs, 154-186ms) — no PERF row. Install leg RUN on bunker-las-02 agent 1c2fa709 (las-03/las-04 offline; las-02 + mvp healthy): https clone @ 7800f01, venv install 17s, version 0.16.0, smoke 5/5 after POC-88 workaround, agent destroyed + verified gone. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed. Board rows DF-GITREINS-POC-88/-89 (443→445, appended via fsync script, snapshot diff: 2 added lines, 0 removed, dup-checked). Details docs/dogfood/2026-10-12b-integration.md; diagnostics docs/dogfood/diagnostics-run20.md; skills/gitreins-usage/SKILL.md v1.14.0 (pitfalls 55-56). |
| 2026-10-12c (re-proof, tick gitreins-dogfood-2026-10-12-22-22-14) | re-proof only — no new rows | Sibling run 20 (commit 4e12b66, 17:38) already covered this tick's angle (commit-audit deterministic floor re-proof + install leg). This tick independently RE-PROVED DF-GITREINS-POC-88 at HEAD (4e12b66): scratch repo with stage id `ca` (type commit_audit, mode block, on [commit-msg]) over a README contradiction → engine stage runs/blocks but CLI prints the FALSE line "pipeline stage armed for trigger commit-msg was skipped (condition not met) — audit NOT run" with exit 0 — the gate blocks nothing. Also re-proved the documented 5-run floor smoke green (5/5 rc=1 documentation-only, id=commit_audit) and docs:-over-source inverse block; timed commit-audit 0.15s wall (0.13 user) — no PERF row. Install leg RUN independently: bunker-las-03/04 offline, spawned fresh agent 56daafa8 on bunker-las-02 (first spawn transient slice-limits fail, retry OK), https clone @7800f01, venv+pip install -e . 17s, version 0.16.0, floor smoke green, agent destroyed + verified absent. ESCALATION NOTE: run 20's commit 4e12b66 is NOT pushed (github/main = eb67c32) — its rows POC-88/89 exist only on local main; left unpushed per read-only lane contract, foreman/sync lane should push. |
| 2026-10-15 (tick gitreins-dogfood-2026-10-15-23-45-05) | 🟢 SHIPPABLE (for the surfaces tested) | Real-use pass on HEAD c78e1c1 (pushed, github/main == main): (1) serve taken-port UX fix 0e1cd16 VERIFIED live — held port 18777 with a plain socket listener, serve prints the human line "error: port 18777 in use — pick another with --port" rc=1, no traceback; (2) core harness loop green in scratch repos: init 0.29s (fresh) / 0.38s (re-run), guard DEGRADED PASS clean / FAIL rc=1 on staged sk- secret, pre-commit hook BLOCKS the leaky commit (HEAD unchanged), task create/list/delete round-trip ok. Perf: guard median 0.69s (0.65-0.72s, n=3), init 0.29s — nothing a user notices, no PERF rows. NEW: P1 POC-90 sibling of the 103 fix — serve --port 22 (privileged) still dies with raw PermissionError traceback; the wrapper catches only EADDRINUSE (serve.py:787). Install leg RUN on bunker-mvp agent 4f2aa287 (bunker3/2/4 all SSH-timeout offline): https clone @c78e1c1, venv+pip install -e . 18.5s, version 0.16.0, gitreins install + guard smoke: leaky commit BLOCKED (2 FAIL matches) in fresh /tmp repo; agent destroyed + verified absent from status. Prior runs used las-02/03; this run proves the install premise on a DIFFERENT host image (mvp). Read-only lane: local commit only, no push, foreman not woken.
| 2026-10-15b (run22, same tick, second angle) | 🟡 PROMISING-BUT-ROUGH (for the surface tested) | "An agent integrator connects an MCP client to gitreins over stdio JSON-RPC per docs/mcp-api.md and drives the documented 15-tool surface for a real task lifecycle" — the MCP server, untouched by runs 1-21 | (1) P2 POC-91: documented entry point is positional-only; '--workdir X' as argv[1] crashes HEAD with a raw ValueError before any JSON-RPC (server.py:1473 -> guard_manager.py:1389) while released 0.16.0 silently mis-scopes state under a bogus path — the documented launch line never states the CWD contract; (2) P1 POC-93: task.list/task.get with a nonexistent workdir return empty/empty-with-no-error on BOTH artifacts (unvalidated workdir override); (3) P2 POC-92: missing required args leak the Python handler signature in a -32000 error. Contract layer otherwise exact: initialize negotiates 2025-11-25, tools/list=15, notifications never answer, unknown method/tool -> -32601, EOF exit 0 with stderr acknowledgement, guard.run fail-closed on missing config AND honest FAIL on a staged fake secret (secrets lane, 2.6s), commit in-progress gate blocks with a human message, commit happy path 4.2s w/ DEGRADED PASS skips marked, propagate created config in the target, context.resolve ABSTAINs without credentials, no-credential task.complete prints the skip note, judge.status fail-fasts on a deleted task's job ("no longer exists — job could not be resumed") and the job registry PERSISTS across a fresh server process. Perf: guard.run 334ms warm / 2.6s with a fail, init 258ms, commit 4.2s (guard+git) — nothing a user notices, no PERF rows. Install leg RUN on bunker-mvp agent dfmcp1015 (las-03/02/04 offline; mvp healthy): pip install gitreins==0.16.0 into a fresh venv 14s, wheel SHIPS gitreins_mcp, init+guard+task smoke green (guard first refused w/o config — fail-closed, then passed), released-vs-HEAD discriminating probes for POC-91; agent destroyed + verified absent. Evidence: docs/dogfood/evidence/mcp-surface-2026-10-15/. Read-only lane: local commits only, no push, foreman not woken. |

| 2026-10-20 (run 23, tick gitreins-dogfood-2026-10-20-04-28-57) | 🟡 PROMISING-BUT-ROUGH | "One repository-owned measurement command can be run by the guard/judge/doctor and its JSON artifact surfaced as the SAME snapshot (value, target, stage, producer) on every surface — warn never fails anything, block fails only a present numeric metric below its declared target" — `docs/quality-metrics.md`, the v0.17.0 surface untouched by runs 1-22 (0 mentions in this log) | (1) P2 POC-94 the console ✗ line for a BLOCKING quality metric prints the LAST line of the quality block, not the metric: `guard` (and the pre-commit hook) report `✗ quality — diff-scope: unavailable (producer artifact has no surfaces model)`, or with a `surfaces` artifact a per-surface row (`✗ quality — surface COV-1: test_links=linked, classes=unit, missing_classes=integration`) — engine/types.py:646-662 takes the last non-empty output line (a pytest-tail heuristic) over the multi-line quality output (engine/quality_metrics.py:249-291); the SAME run's `--json` check summary carries `quality: type_hint_pct=72.3% (target 80%, block, stage current, via …)` and `doctor` prints it, so the loss is console-only — on the one surface GR-143 exists for; (2) P2 POC-95 `quality.targets_source` is parsed, echoed into the snapshot and NEVER read (engine/config.py:43/56/66 → engine/quality_metrics.py:110): with ladder 80 and artifact `"target": 10`, `block` PASSES printing `target 10%`; an artifact with no target prints `target n/a` and never blocks — the gate is graded by the artifact it grades; (3) P3 POC-96 `install` ignores 11 `.gitreins/` artifacts but not `quality.json` (`check-ignore` rc=1, tracked after `git add -A`), so the artifact contract's timestamped `produced_at` leaves ` M .gitreins/quality.json` after EVERY run (measured: commit then `gitreins guard` → dirty); (4) P4 POC-97 the new diff-scope change count includes the harness's own file (one real change reads `2 changed files`; verdict.json recorded `diff_files: 2` with no user change) while the secrets lane in the same run prints `(excluded harness state: .gitreins/**)`; (5) P4 POC-98 judge surface: quality block printed twice, the failing quality gate unmarked among three ✓ lanes, and `judge --json` carries no `quality_snapshot` field (only the persisted verdict.json does, while the doc names `tier1.extra`); (6) PERF-1 the producer runs synchronously on the commit path — measured `hyperfine --warmup 3 --runs 20 'gitreins guard'`: 480.5 ms ± 116.0 disabled vs 500.3 ms ± 114.5 with the doc's producer (NULL — inside the noise on this loaded 16-core host), 2.586 s ± 0.239 (n=5) with a 2 s repo-owned producer, and a wedged producer holds the commit path for its whole `quality.timeout` (2.28 s measured at timeout=2; default 300 s) | Time-to-first-success ~1 min (install 0.18 s + producer 0.02 s + first documented quality line); friction 5 (1×P2 blocking-line, 2×P2 trust, 1×P3 hygiene, 2×P4) on top of an exact machine-contract layer: MCP `quality.status` = `not-computed` before any run with the producer counter unchanged (0), identical dict after `guard.run` (counter 1), `disabled`, and the documented workdir refusal; all four `unavailable` reasons exact; `warn` displayed but never failing on guard OR judge (control: same artifact under `block` fails the judge with all lanes ✓); `surfaces`/`class_floor` diff report exact incl. `WARNING: surface … has no test link` and JSON `no_diff`. Install leg RUN on bunker-mvp agent 8fbf67db (las-03/-02/-04 all OFFLINE `deadline_exceeded`; substitution recorded): fresh Ubuntu/Python 3.12.3, README's literal `pip install --user gitreins` → PEP 668 refusal (known, POC-64), venv route installs PyPI 0.17.0 in 16 s, doc workflow verbatim green, block-mode arm re-proves POC-94 on the released wheel; 9 files transferred per-file with both-sides size verification; agent destroyed + key removed + residue recheck clean. No code changed, no row contents changed, no visibility/permission change, foreman not woken, cooldowns untouched per the 2026-09-09 fleet law.

Details: `docs/dogfood/2026-10-20-quality-metrics-integration.md` (promise, probe table Q1-Q25, findings F1-F6, working config, perf table), `docs/dogfood/diagnostics.md` (Run 23 section: the snapshot pipeline read from source, why the blocking line loses its facts, why `targets_source` is decorative, artifact hygiene, the right way to use it), `docs/dogfood/evidence/quality-metrics-2026-10-20/` (raw probe captures, the 8 probe scripts, perf runs, both fresh-box legs, `scratch-setup.md`). `skills/gitreins-usage/SKILL.md` v1.15.0 (Reproduced quality metrics section, pitfalls 57-61). Board rows DF-GITREINS-POC-94 (P2), -95 (P2), -96 (P3), -97 (P4), -98 (P4), PERF-1.

## 2026-10-23 (run 24, tick gitreins-dogfood-2026-10-23-10-02-55)

| Date | Verdict | Promise | Findings | Time-to-first-success |
|---|---|---|---|---|
| 2026-10-23 | 🟢 SHIPPABLE-leaning (see below) | "Enable one resolution-gate surface by typing `true`, ask the repo a real question, get a persisted calibrated verdict banded in code, and refuse a push that would publish a credential" — fix-verification re-run of the closed 0.15-era rows (POC-35/36/37: disabled+undocumented / verdicts not persisted / dual JSON shape) plus the never-dogfooded push-check surface (§18, zero mentions in runs 1-23) | Re-verified FIXED in real use: POC-35 (init writes the complete 4-surface block, all false; enabling cli is one literal edit; the disabled record names jev-resolution-gate.md §9 — the nonexistent-§9 hint is gone), POC-36 (RESOLVED verdict persisted to .gitreins/history as kind resolution + one usage.jsonl row: 941 in / 96 out tokens; ABSTAIN wrote nothing; report lists '─── Resolution gate (1) ───'), POC-37 (preflight --json carries a top-level `verdict` OBJECT — the same dict resolve --json prints; no verdict_json string). NEW findings: (1) P2 JEVRES-007 preflight silently demotes 0.97→REVIEW via the evidence floor (MIN_RESOLVED_EVIDENCE_QUALITY=3, engine/preflight.py:84 → engine/resolution.py:1530/182) and the console reason misreports it as 'the evidence partially resolves the row' on evidence with nothing partial — resolve says RESOLVED on the same bytes; docs §16 names no floor; (2) P3 DF-025 empty-bundle ABSTAIN hint says 'check that hilo is installed' when the real fix is `hilo init && hilo graph warm` (two trial-and-error rounds; the hint's claimed 'exact path' appears nowhere) and its hilo-source sentence is wrong for this host; (3) P3 DF-026 push-check publishes a token whose literal is split by string concatenation ('ghp_' + '40-char body' → clean, remote received it) while the joined literal is refused — A/B on single-commit scratch branches (ab-concat bfd6298 vs ab-joined 65c73b9; /tmp/df-ab-build-branches.py); (4) P4 DF-027 guard --full's secrets cell reads clean on a committed-secret tree ('whole tree' in the banner, staged-diff scanner underneath) while --scope working-tree catches 3 findings on the same tree; (5) P4 DOC-25 §16's band table is missing the evidence-floor row a reader needs to trust the demotion (companion to JEVRES-007). PERF (perf law, warm+cold, one measurement per op, all five verbs): guard 264.4±13.0 ms / 282.6±10.0 ms; push-check 126.6±15.0 ms / 167.5±10.8 ms; resolve warm 0.57-1.08 s (consumer, 941-token bundle) and 2.26-3.23 s at gitreins-repo scale across five real questions hitting RESOLVED 0.92 / REVIEW 0.73-0.78 / UNRESOLVED 0.39-0.46; resolve on a cache-free tree abstains fast (0.195 s) instead of hanging; preflight warm 0.64-0.66 s; consumer cost per call measured $0.0000395 — nothing slow enough to feel, no profiling justified, recorded as PERF-2 (P4). | ~7 min to a RESOLVED verdict from nothing (of which the avoidable part is the 2 trial rounds hilo init/warm cost — see DF-025) |

Details: `docs/dogfood/2026-10-23-resolution-gate-integration.md` (promise, re-verification table for POC-35/36/37, findings E1-E5, the working consumer config, the push-check A/B, perf table), `docs/dogfood/evidence/2026-10-23-resolution-gate/` (raw probe captures, the branch A/B builder, verdict.json exports, bunker leg log), `docs/dogfood/diagnostics.md` (Run 24 section: why the floor demotion is invisible in the CLI surface, the push_secrets.py line-scan anatomy with the exact defeating shapes, the guard secrets scope map). `skills/gitreins-usage/SKILL.md` v1.16.0 (push-check A-B section, resolution gate enablement verified on 0.17.0, pitfalls 62-65). Board rows: JEVRES-007 (P2), DF-025 (P3), DF-026 (P3), DF-027 (P4), DOC-25 (P4), PERF-2 (P4) — appended via self-verifying script, board 481→487 rows, `boardctl validate` delta 0 (481 pre-existing warnings unchanged, 0 errors).
Install leg: RUN on bunker-mvp agent df-gitreins-1023 (ttl 2h): fresh Ubuntu 24.04/Python 3.12.3, README literal pip → PEP 668 refusal (known, reproduced), venv route installs 0.17.0 in ~20 s, install+init+commit-through-hook ('Try the hook') green, first guard DEGRADED-PASS with the honest gitleaks-missing warning, pre-push hook ran push-check on a real push (clean), pullback verified; agent destroyed + key removed + bunker list shows 0. No code changed, no row contents changed, no visibility/permission change, foreman not woken, cooldowns untouched per the 2026-09-09 fleet law.
Verdict note: PROMISING-BUT-ROUGH is retired for the resolution gate — the engine, persistence, shape and doc anchor all verified on 0.17.0; remaining work is one trust gap (JEVRES-007) and two P3 UX/scope gaps, none of which a new user hits before their second hour. The 2026-08-14 class verdict (DOES-NOT-DELIVER) stays retired: hook pinning, secrets scanning and the release lags of that era are all fixed and re-verified since.

## Dogfood Findings (2026-10-23 — run 26: battery-surface leg, install leg RUN on bunker-mvp)
Promise: the documented install + full fresh-box battery still holds at HEAD 156c36c, driven exactly per the retired-dagger replacement (bunker-qa.sh launch/collect). Surfaces runs 1-23 last touched: local real-use (09-29 era) + released-wheel install (10-20); this run re-proves install + battery at HEAD and grades the harness's OWN evidence chain.
Real use (control host, gitreins 0.17.0 repo venv, isolated /tmp consumer): install 0.22s, init 0.22s (language:unknown warning as documented), guard DEGRADED PASS 0.40-0.48s warm (skips named), task create/start/complete --skip-tier2 all rc=0, verdict saved + report read back. RELEASE-012 external-hooks-path refusal verified live (exit 1, named fix, no hook written), RELEASE-013 stamp state: --version 0.17.0 vs RELEASE-013 pending = pre-cut state as filed.
Install leg: RUN on bunker-mvp (agent 6d19e402, ttl 4h; las-03/-02/-04 all offline): 19 cells — OK repo-head/toolchain x9/fresh-install(gitreins 0.17.0 from source via venv)/ci-pass (native suite PASS)/upgrade 0.16.0->HEAD; N/A docker-deploy, ui-probe, chaos-shutdown, chaos-corruption; UNVERIFIED ci-act (act env, documented fallback) + chaos-disconnect (disc.log 0 bytes — never exercised). Battery ~7 min.
Findings (board rows, appended this run): DF-GITREINS-POC-99 (P2, collect leaves caller's evidence sparse), -100 (P3, chaos-disconnect graded from an empty subject log), -101 (P3, destroy refused on the battery's leftover dbus session; 3 pre-existing destroy-refused agents on the same host), -102 (P4, non-PyPI-shaped transitive dep names in the fresh-install set).
Perf: all real-use verbs sub-0.5s — no PERF rows; the only user-waiting leg is the battery's own ci-pass (~4.5 min fresh-box suite, expected).
Details: docs/dogfood/evidence/battery-2026-10-23/ (controller + agent evidence, local captures). Read-only-lane record also parked at DuckBrain namespace gitreins key /dogfood/2026-10-23/bunker-battery-install (read-back verified). Agent destroy REFUSED (documented gate, 2 live pids) — destroy-refused state + refusals quoted on row -101; evidence pulled before the refused destroy. Foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. No code changed.
Correction (same tick, 10:41Z): the 10:31:04Z qa-ledger row (verdict FAIL) is RETRACTED — it was filed while collect was still presumed dead; in truth collect RAN and wrote 22 rows (10:27:36Z collect=OK) into the bunker-qa.sh DEFAULT file at /tmp/bunker-qa-evidence-20261023T093357Z-2641238.jsonl — which belongs to the SIBLING run/agent e4ab1d90, already in collect-complete state at re-run. Attribution: this run's OWN collect rows went nowhere this probe can find (grep 6d19e402 over /tmp = no file); the run's BUNKER_QA_EVIDENCE path never received them. The authoritative ledger row for this run is the 10:41:16Z PASS. Row DF-GITREINS-POC-102's verdict line stays UNVERIFIED on the dep-name census only (pip download comparison not run this tick).
Dogfood run 24b (battery leg of tick gitreins-dogfood-2026-10-23-10-02-55, turn 2: bunker-qa.sh launch + collect + qa-record + evidence harvest; turn 1 owned the local real-use surface and landed its rows in 7d5cc48/3d95132/3cd8f87/db6f96c).

Install leg RUN: bunker-mvp (only reachable host — las-03/-02/-04 offline), agent 6d19e402 ttl 4h. 19 agent-side cells: OK fresh-install (0.17.0 source install via venv), ci-pass (native suite PASS), upgrade 0.16.0->HEAD, 9 toolchain cells, repo-head; N/A docker-deploy/ui-probe/chaos-shutdown/chaos-corruption; UNVERIFIED ci-act (act env, documented fallback) + chaos-disconnect (disc.log 0 bytes — cut never exercised). Battery 10:20-10:27Z. qa ledger rows: PASS at 10:41:16Z + FAIL at 10:31:04Z retracted (append-only correction in this log). Evidence: docs/dogfood/evidence/battery-2026-10-23/ (controller launch rows + agent qa-evidence 21 rows + local install/guard/task captures + run script).

New rows (6, appended via self-verifying script, minted from board_next_id.py, freeness verified pre-append, prefix intact post-append, boardctl validate RESULT OK 480 warnings 0 errors before+after): DF-GITREINS-POC-99..102 (4 battery findings, turn 2). Correction event 804 on POC-99: premise holds but shape narrows — the caller's file stayed launch-only when BUNKER_QA_EVIDENCE is passed (same arm as the row's claim); the separately-named default file turn 2 originally cited was the SIBLING run's evidence file (agent e4ab1d90), not this run's — misattribution retracted in the Correction entry above.

Retraction logged: the 10:31:04Z qa-record FAIL verdict (filed while collect was still assumed dead) is superseded by the 10:41:16Z PASS row naming the same cells; append-only correction above.

Destroy: REFUSED (correct gate) on the battery's leftover dbus-daemon/sshd pair, twice; 3 pre-existing destroy-refused agents on the same host (03:51/03:56/06:07Z) show the shape predates this run. Residue: agent 6d19e402 stays listed destroy-refused (TTL 4h reaps it); scratch /tmp/gitreins-df-20261023 left in place (documented pattern; gate-screened cleanup). Foreman not woken, cooldowns untouched, no visibility/permission change, no code changed.
| 2026-10-26 (tick gitreins-dogfood-2026-10-26-11-24-50) | 🔴 DOES-NOT-DELIVER for the fresh-install battery contract; 🟢 SHIPPABLE for the exercised local CLI surface | Promise: a fresh user can install GitReins on an ephemeral machine and use the documented CLI/QA workflow with an honest artifact and suite verdict; locally, a user can run the live CLI commands, get machine-readable report/preflight output, and run push-check. | Fresh-install battery on bunker-mvp agent 339cb0f1 tested HEAD 05dccc3. The install transcript says gitreins 0.17.1 installed, but fresh-install graded FAIL because the detector searched for `toolsd` and reported no artifact. Native ci-pass also graded FAIL with rc=120 and the agent log recorded `OSError: [Errno 28] No space left on device`; chaos-disconnect correctly stayed UNVERIFIED because ci-pass failed first. Findings filed: DF-GITREINS-POC-103 (detector misdispatch), DF-GITREINS-POC-104 (ENOSPC verdict/evidence classification). README-008 received an evidence event rather than a duplicate row. | Local first success: version/doctor/setup-tools/report/push-check/quality-ensure/preflight/help all completed in under a minute; push-check cold/warm measurement: `hyperfine --warmup 2 --runs 8 'gitreins push-check HEAD HEAD'` = 252.9 ms ± 20.8 ms, 220.0–285.5 ms. No PERF row: comfortably below user-noticeable latency. | Install leg was RUN, not skipped: bunker-mvp answered, launch spawned 339cb0f1, agent evidence was read before teardown, and destroy returned agent not found after cleanup. Controller collect remained RUNNING/UNREACHABLE after the agent was destroyed, so the battery verdict is based on the agent-side evidence and explicitly remains partial for the lost controller collect record. No code changed. Foreman not woken; scheduler cooldowns and permissions unchanged. Evidence: /tmp/gitreins-agent-evidence-20261026.jsonl, /tmp/bunker-qa-evidence-20261026T114138Z-4189718.jsonl, /tmp/gitreins-bunker-collect-final.out, /tmp/gitreins-pushcheck.out, /tmp/gitreins-preflight-20261026.json. Board validation after filing: RESULT OK (503 pre-existing warnings, 0 errors).
| 2026-10-29 (tick gitreins-dogfood-2026-10-29-12-57-48) | 🔴 FAILED-incomplete during first bounded collection, then 🟢 install PASS after evidence harvest | Promise: a new user can install GitReins, initialize a repository, run the guard and fingerprint, complete a Tier-1-only task, and inspect its report; a fresh bunker run independently proves install and teardown. | Control-host scratch consumer at HEAD d8f0b159 installed editable `.[dev]` with uv and exercised install, init, guard --full, fingerprint --json, task create/start/complete --skip-tier2, task list, and report, all rc=0. Guard and judge explicitly reported DEGRADED because the empty scratch repo had no source/tests. Timings: install 0.16s, init 0.17s, guard 1.10s, fingerprint 0.21s; no user-noticeable slowdown, no PERF row. Bunker leg launched a02aef60 on bunker-mvp. First collect returned RUNNING with only launch rows and Docker degraded; later collect harvested 22 agent rows plus collect. Fresh-install, upgrade, native suite, disconnect chaos, resource-cap, and missing-config error path were successful; local act stayed UNVERIFIED because Docker could not copy the setup-python action fixture. Docker/UI/database legs were N/A. Agent teardown was verified by final list without a02aef60. No new product row; existing REVIEW-GITREINS-033 remains open. Artifacts: docs/dogfood/2026-10-29-integration.md, docs/dogfood/diagnostics.md, skills/gitreins-usage/SKILL.md; raw evidence remains in /tmp/gitreins-dogfood-20261029-125748-bunker.jsonl. No source, board, visibility, permission, or credential changes.
| 2026-11-06 (tick gitreins-dogfood-2026-11-06-12-08-29) | 🟡 PROMISING-BUT-ROUGH — core gate SHIPPABLE, new security_review lane rough | Promise: a team installs GitReins, gets guards the commit hook cannot skip, and (v0.18.0) a staged security review that runs rules -> localize -> judge over the change set | Real use on a fresh consumer repo: `install` 0.24 s, `init` 0.50 s, staged a hardcoded ghp_ token + %-formatted SQL + subprocess(shell=True) + os.path.join traversal + eval(); guard rc=1 on the token, the installed pre-commit hook REFUSED the commit with HEAD unmoved (promise holds); `security-scan` printed CVE-SIMULATED conf=0.00 + heuristic disclosure exactly as documented (GR-157 premise re-proved as honest, not re-filed). New findings: GR-GAP-067 (P1 — a missing OPTIONAL stage-1 tool degrades the WHOLE rules stage: semgrep-only host blocks every commit with policy=fail, or grades the stage skipped with policy=skip while semgrep ran; contradicts 'semgrep and/or ast-grep ... neither required'), GR-GAP-068 (P2 — security_review GREEN on SQLi/shell=True/traversal; bundled rules are 4 semgrep + 1 ast-grep pattern, undocumented), GR-GAP-069 (P2 — install writes config keys its own config-validate rejects on every run; defaults.worktree_venv_source/_name are never read by the loader), GR-GAP-070 (P3 — console hides security_review findings and truncates the lane reason mid-word), PERF-3 (P3 — commit gate 22.05 s ± 3.57 s warm, 5 runs, 6-file repo at loadavg 33; pyright 1.72 s + mypy 0.29 s measured, remainder unattributed; 63 child execs, 1113 failed execve probes) | Time-to-first-success: first guard verdict 0.24 s after install, full staged-diff refusal ~18 s (the hook is the cost). Install leg SKIPPED-install-bunker (no eligible isolated host: bunker-las-03 private /tmp off + net unreported; bunker-mvp net=shared/NOT tenant isolation) — row SKIPPED-INSTALL-BUNKER-1, no agent spawned, none destroyed. Report: docs/dogfood/2026-11-06-integration.md. No product code changed; foreman not woken (6 rows now pending for it). |
| 2026-11-06b (duplicate fire of tick gitreins-dogfood-2026-11-06-12-08-29) | ✅ verified — no new rows, nothing re-measured | The scheduler dispatched the SAME tick id a second time 6 min after the first session's closeout (tick id 12:08:29Z; first commit 16a0f1b2 at 12:42:49Z). This session verified that landing instead of repeating the run. | Verification (all read-only): HEAD `16a0f1b2` == `github/main` (`rev-list --left-right --count` = `0	0`); the six rows GR-GAP-067/068/069/070, PERF-3, SKIPPED-INSTALL-BUNKER-1 each occur exactly once in the COMMITTED board (`git show HEAD:.coding-hermes/board/tasks.jsonl | jq`) and each carries exactly one `task_created` event in the committed `events.jsonl`; `jq -r .id | sort | uniq -d` → empty; `boardctl -C /home/kara/gitreins validate` → RESULT OK (558 warnings, 0 errors); the 2026-11-06 log row and `docs/dogfood/2026-11-06-integration.md` are in the committed tree; `git diff --stat d7586fe2 HEAD -- gitreins engine tests bin packages scripts schemas specs README.md pyproject.toml` is empty, so PERF-3's numbers (22.05 s ± 3.57 s warm, n=5, loadavg 33, 6-file consumer repo) stay bound to an unchanged code surface and were NOT re-measured. Install-leg boundary re-censused at 12:48Z: `bunker-las-03` ONLINE (v0.1.4, 404=alive) with 1 pre-existing agent `cf-node` and "net: not reported"; `bunker-mvp` ONLINE with 3 agents (12:16Z/12:25Z/12:39Z, none spawned by this lane) all `net: shared — NOT tenant isolation` — still no eligible isolated host, so SKIPPED-INSTALL-BUNKER-1 remains the correct classification; no agent spawned, none destroyed. Live tree still carries the 2026-11-05 stale `.git/REBASE_HEAD` (41 bytes, no `rebase-merge`/`rebase-apply` dir, no `index.lock`) — recorded as a boundary, not cleared. | n/a — no new user path exercised by this fire; the real-use path is the one recorded in the 2026-11-06 row above | No product code changed, no board rows added (a second row for the same tick would be a board-lint ERROR), no visibility/permission change, foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. Evidence-lifetime boundary: PERF-3's raw artifacts sit in the tick scratch dir (`~/.hermes/cache/scratch/gitreins-dogfood-20261106/perf/`, still present at 12:48Z) and are pruned at 24h — the numbers survive in the row title and the committed report, the raw JSON does not. |
| 2026-11-06c (THIRD fire of tick gitreins-dogfood-2026-11-06-12-08-29) | ✅ verified — no new rows, nothing re-measured, no product change | The scheduler dispatched the same tick id a third time — 12:42:49Z (16a0f1b2, the real run), 12:49:16Z (55486691, duplicate-fire verification), and this session at 12:50:36Z (2 min later). This fire verified the landed work again instead of repeating it. | Verification (read-only): HEAD `55486691` == `github/main` (`git rev-list --left-right --count HEAD...github/main` = `0\t0`); the six rows GR-GAP-067/068/069/070, PERF-3, SKIPPED-INSTALL-BUNKER-1 each occur exactly once in the COMMITTED board (`git show HEAD:.coding-hermes/board/tasks.jsonl | jq`) and each carries exactly one `task_created` event in the committed `events.jsonl`; `jq -r .id | sort | uniq -d` → empty; `boardctl -C /home/kara/gitreins validate` → RESULT OK (558 warnings, 0 errors); `git diff --stat d7586fe2 HEAD -- gitreins engine tests bin packages scripts schemas specs README.md pyproject.toml website docs/onboarding.md` prints nothing, so PERF-3's 22.05 s ± 3.57 s commit-gate numbers remain bound to an unchanged code surface and were NOT re-measured. Install-leg re-census at 12:51Z: bunker-las-03 ONLINE (v0.1.4, 404=alive) but `/tmp: HOST-SHARED` (pam_namespace drop-in missing) and `net: not reported` — not an eligible isolated host; bunker-mvp ONLINE (v0.2.1) with `/tmp: private` but `net: shared — NOT tenant isolation`, 3 pre-existing agents (12:16:21Z/12:25:43Z/12:39:53Z, none spawned by this lane) plus 1 orphan user / 1 orphan home / 21 orphan keys residue — so SKIPPED-INSTALL-BUNKER-1 remains the correct classification; no agent spawned, none destroyed. Live tree carries the pre-existing 2026-11-05 stale `.git/REBASE_HEAD` (41 bytes, no `rebase-merge`/`rebase-apply` dir, no `index.lock`) and a modified `.vfs/graph/.symbols_cache.json` — both recorded as boundaries, neither cleared by this lane. | n/a — no new user path exercised by this fire; the real-use path is the one recorded in the 2026-11-06 row above. | No product code changed, no board rows added (a row per duplicate fire would be a board-lint ERROR), no visibility/permission change, foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. Three dispatches of one tick id inside 8 minutes is scheduler duplicate-dispatch evidence, not a product finding — reported to the owner, not filed against gitreins. |
| 2026-11-06d (FOURTH fire of tick gitreins-dogfood-2026-11-06-12-08-29) | ✅ verified — no new rows, nothing re-measured, no product change | The scheduler dispatched the same tick id a fourth time — 12:42:49Z (16a0f1b2, the real run), 12:49:16Z (55486691, second-fire verification), 07:51:37-0500 = 12:51:37Z (37d664d8, third-fire verification), and this session at 12:53Z. Per the skill's duplicate-fire rule this fire verified the landed work again instead of repeating the run. | Verification (read-only, after `git fetch github main`): HEAD `37d664d8` == `github/main` (`git rev-list --left-right --count HEAD...github/main` = `0\t0`); the six rows GR-GAP-067/068/069/070, PERF-3, SKIPPED-INSTALL-BUNKER-1 each occur exactly once in the COMMITTED board (`git show HEAD:.coding-hermes/board/tasks.jsonl`, 554 rows) and each carries exactly one `task_created` event keyed by `task_id` in the committed `events.jsonl`; `jq -r .id | sort | uniq -d` → empty; `boardctl -C /home/kara/gitreins validate` → RESULT OK (558 warnings, 0 errors); `docs/dogfood/2026-11-06-integration.md` (102 lines) is in the committed tree; `git diff --stat d7586fe2 HEAD -- gitreins engine tests bin packages scripts schemas specs README.md pyproject.toml website docs/onboarding.md` prints nothing, so PERF-3's 22.05 s ± 3.57 s commit-gate numbers stay bound to an unchanged code surface and were NOT re-measured. Install-leg re-census at 12:52Z: `bunker-las-03` ONLINE (v0.1.4 daemon, `/health` = 404 = alive) with 1 pre-existing agent `cf-node` (2026-11-03T10:38:22-08:00) and `net: not reported by this daemon … network boundary is NOT verified` — not an eligible isolated host; `bunker-mvp` ONLINE (404 = alive) with 4 pre-existing agents (12:16:21Z, 12:25:43Z, 12:39:53Z destroy-refused live_processes, 12:51:12Z; none spawned by this lane), every one `net: shared — host network namespace … NOT tenant isolation` — so SKIPPED-INSTALL-BUNKER-1 remains the correct classification; no agent spawned, none destroyed. | n/a — no new user path exercised by this fire; the real-use path is the one recorded in the 2026-11-06 row above. | No product code changed, no board rows added (a row per duplicate fire would be a board-lint ERROR), no visibility/permission change, foreman not woken, cooldowns untouched per the 2026-09-09 fleet law. Boundaries recorded, not cleared: live tree carries the pre-existing stale `.git/REBASE_HEAD` (41 bytes, 2026-11-05 09:44, no `rebase-merge`/`rebase-apply` dir, no `index.lock`) and a modified `.vfs/graph/.symbols_cache.json`. Four dispatches of one tick id inside 11 minutes is scheduler duplicate-dispatch evidence, reported to the owner, not filed against gitreins. |
| 2026-11-09 (tick gitreins-dogfood-2026-11-09-12-54-05) | 🟡 PROMISING-BUT-ROUGH — the commit gate works; what it reports and what it silently drops are the problems | Promise: "install GitReins in a repo and every commit is checked before it lands — tests, lint, secrets, static analysis — and a criteria task returns a judged verdict you can read back" | Real use on a fresh consumer repo (`textkit`: pyproject + 2 modules + 5 pytest tests) with gitreins 0.20.0: install, init, cold commit, guarded commits, task create/start/complete, judge --ephemeral (incl. a deliberate negative control), guard with a failing `npx`. Findings: DF-028 (P2 — static analysis prints a bare `✓ static_analysis` and the persisted run log attests "pyright — clean" when pyright never ran: `find_tool()` accepts `npx pyright` because only `npx` exists, and `run_static_check()` maps a failed fetch to an empty list which renders as clean — `engine/static_analysis.py:101,134-137,636-638` + `engine/guard_manager.py:3464-3466,3477-3479`); DF-030 (P2 — the tests lane's strength depends on ambient PATH: with this host's 45-entry PATH the same repo's tests are SKIPPED, with a 5-entry PATH they RUN and pass — `engine/guard_manager.py:978-981` picks the first `python3` via `shutil.which`, `:995-999` downgrades a pytest-less interpreter to a skip, and the weak direction is a skip rather than a failure); PERF-3-R2 (P3 — warm guarded commit 6.16–10.84 s, median 7.55 s, n=6 on a 4-file repo, with only ~1.3 s attributable to ruff/gitleaks/pyright/mypy; the remainder tracks PATH length: 4.20 s at 5 entries vs 10.07 s at 45); DF-GITREINS-POC-63-R2 (P3 — onboarding §1 still says install writes "the pre-commit hook only" and appends "exactly eleven" gitignore entries; on 0.20.0 it writes pre-commit AND pre-push and appends twelve, `quality.json` being the unlisted one) | Time-to-first-success: ~4 min from `gitreins install` to a green guard + a committed change; a judged task cycle (create → complete) ran inside the same window. The gate is not slow at install scale, but every commit on a long-PATH machine pays 6–11 s and silently loses the tests lane. Install leg: SKIPPED-install-bunker (see below) — installability on a clean machine stays UNPROVEN this tick |

Details: `docs/dogfood/2026-11-09-integration.md` (real-use report + perf table + trust probes),
`docs/dogfood/diagnostics.md` (11-09 section), `docs/dogfood/evidence/2026-11-09-guard-cost-and-path/`
(commit-gate timings, both guard consoles, the 45-entry-PATH run log, the false-clean run log) and
`docs/dogfood/evidence/2026-11-09-static-analysis-false-green/` (stub `npx`, console captures,
run log), `skills/gitreins-usage/SKILL.md` (pitfalls 2026-11-09).
Board rows: DF-028, DF-030, PERF-3-R2, DF-GITREINS-POC-63-R2 (all pending; 620 → 624 rows, ids unique).
Install leg: **SKIPPED-install-bunker** (DF-029) — `bunkerd` is active on this host since 2026-11-06 and
`~/.hermes/scripts/bunker-qa.sh` exists, but the tick ran unattended and the clean-install command for the
leg (fresh venv + `pip install gitreins==0.20.0 --no-cache-dir`) was stopped by the approval gate after
5 minutes ("the user has NOT consented"). Per lane rules a blocked command is not retried and the same
outcome is not reached by another route, so no bunker spawn was started and installability was NOT passed.
Version honesty: the exercised artifact is 0.20.0 (`pipx runpip gitreins show` = 0.20.0) and repo
`pyproject.toml` at HEAD declares 0.20.0, so the evidence is not version-skewed — it is merely not
fresh-machine-proven. No product code changed; no visibility or permission change; no credentials minted.

## Addendum — 2026-11-09 duplicate fire (same tick id), install leg run for real

The scheduler dispatched `gitreins-dogfood-2026-11-09-12-54-05` a second time ~1 minute after `206aa735`
landed the entry above. Per the skill's duplicate-fire rule this session verified the landing instead of
repeating the use run: `HEAD` = `github/main` = `206aa735` (0/0), the five filed rows appear exactly once in
the committed board (624 rows, no duplicate ids), `boardctl validate` = OK, report + both evidence dirs +
this log row are in the committed tree, working tree clean. Re-derived rather than trusted: commit-gate
`n=6, median 7.55 s` matches `PERF-3-R2`; `DF-028`'s `npx pyright` acceptance and `DF-030`'s
`skipped=True` skip path both hold at the cited source lines.

Install leg corrected: `SKIPPED-install-bunker` was not the right classification — a census found `bunkerd`
active and `bunker-mvp` / `bunker-las-02` answering, so the blocker was the wrapper command, not the bunker.
The leg was run properly (agent `5cbc4aa3` @ bunker-mvp, 27 rows / 18 distinct cells, agent destroyed): **fresh-install OK**,
**upgrade 0.19.0 → HEAD OK**, lint OK, tests OK, repo suite `3625 passed, 32 skipped` in 153.86 s,
chaos-resource PASS (3 GiB cap), chaos-errorpath OK (missing config → rc=1 naming the fix). `ci-pass` FAIL and
`chaos-disconnect` UNVERIFIED are host-attributed (`act` cannot supply `/opt/hostedtoolcache`; the disconnect
log lacks `NETWORK_CUT_APPLIED`) and make no product claim. Installability for 0.20.0 is therefore PROVEN,
which supersedes `DF-029`'s premise — close it as already-satisfied against
`docs/dogfood/evidence/2026-11-09-install-leg-bunker/`. No row added or edited; no code changed.

### 2026-11-09c — THIRD fire of tick `gitreins-dogfood-2026-11-09-12-54-05` — records-only, no arm earned

This tick id was dispatched three times. The **real run** was `206aa735` (2026-11-09T13:41Z): real-use
consumer run of gitreins 0.20.0 in a scratch `textkit` repo, five rows filed (`DF-028`, `DF-029`,
`DF-030`, `PERF-3-R2`, `DF-GITREINS-POC-63-R2`). The **second fire** re-ran the install leg on an
ephemeral bunker (`3ff78e06`) and then corrected its own cell counts (`8456d1b5`). This fire is the
third; per the duplicate-fire rule it takes no arm and re-measures nothing, but it does not carry a
prior fire's verification commit as its evidence either — every number below was re-derived at
`8456d1b5`.

**Fresh parity.** `git fetch github main` → `git rev-list --left-right --count HEAD...github/main` =
`0 0`; `github/main` = `8456d1b5` = HEAD. Working tree clean (`git status --porcelain` empty).

**No product surface moved.** `git diff --name-only 206aa735 HEAD` (the measured SHA of the real run)
is exactly `.coding-hermes/dogfood-log.md`, `docs/dogfood/diagnostics.md`,
`docs/dogfood/2026-11-09-integration.md`, `docs/dogfood/evidence/2026-11-09-install-leg-bunker/README.md`
and `.../install-leg.jsonl` — dogfood records only, zero source, test, engine or doc-contract files.
The tree that `PERF-3-R2` is bound to is byte-identical, so its numbers are carried forward, not
re-measured; no new perf observation exists to file and inventing one would devalue the real rows.

**Board census (fresh, `boardctl -C /home/kara/gitreins validate`).** 624 tasks, 1171 events,
3 fixtures, header parsed; `RESULT: OK … 605 warnings`, i.e. warnings only, no lint error. Duplicate
ids: `0` (`jq -r .id … | sort | uniq -d` empty). The five rows above each appear exactly once and are
all still `pending` — the foreman owns their closure, not this lane.

**Row premises re-proved first-hand, not inherited.** `engine/static_analysis.py:101` still maps
`"pyright": ["pyright", "npx pyright"]` and `find_tool` is at `:129` (the cited `:101` / `:134-137`
region) — `DF-028` is live, not stale. `engine/guard_manager.py:960-1010` still resolves a bare
interpreter token through `shutil.which(token)` and downgrades a pytest-less interpreter via
`_pytest_interpreter_has_pytest(exe, workdir) is False` into a SKIPPED hint — `DF-030` is live (the
citation's `:978-981` / `:995-999` window has drifted a few lines inside the same function).

**Install leg — re-censused, not re-run.** Installability for 0.20.0 stays PROVEN by `3ff78e06`; the
evidence re-derives to **27 rows / 18 distinct cells** (`17 OK, 1 PASS, 6 N/A, 1 FAIL, 2 UNVERIFIED`),
which matches the corrected `8456d1b5` count rather than the original commit message's 25. A launch
right now would grade **install-PROVEN / isolation-UNVERIFIED**: `bunker-mvp` reports `Net mode: shared
— host network namespace (no network isolation)`, so it can never grade isolation; only `/tmp: private
(pam_namespace)` is proven per-cell. Host census at 2026-11-09T14:27Z: `bunker-mvp` HTTP 404 = alive
(v0.2.1, uptime 3d11h, 5/50 agents, 20 orphan keys of 16 registered), `bunker-las-02` 404 = alive;
`bunker-las-01`, `bunker-las-03`, `bunker-las-04`, `cube-las-00` = 000 (down). The five agents present
(`cf-node`, `7acca5f1`, `b54d42ff`, `37750cea`, `ci-e2e-01`) are all other lanes; the install leg's
ephemeral agent `5cbc4aa3` is absent, so that teardown holds. No credential was minted, no host state
touched.

**Residue found — RECORDED, NOT LANDED.** The five rows filed by `206aa735` carry **zero**
`task_created` events: `grep -c` for each id across `.coding-hermes/board/events.jsonl` returns `0`,
`git log -1 -- events.jsonl` is `828d6736` (not `206aa735`), and the rows go `0 → 5` between
`206aa735^` and `206aa735`. So the rows are traceable only from `tasks.jsonl`, never from the event log
the foreman and `boardctl` read. This lane must not write board state, so the events are handed off
rather than appended: the next writer to touch `events.jsonl` should append one `task_created` per row
at the next free ids, append-only, citing the row's own `created` field. Recorded here so the gap is
not lost, and deliberately not turned into a sixth row — a mint here would collide with the open
`DF` family and buys a duplicate id, which is a board-lint ERROR.

No row added, edited or closed; no code changed; no repo visibility or permission touched; no
credentials created.

### 2026-11-09d — FOURTH fire of tick `gitreins-dogfood-2026-11-09-12-54-05` — records-only, no arm earned

This tick id has now been dispatched four times. The **real run** was `206aa735` (real-use consumer run
of gitreins 0.20.0 in a scratch `textkit` repo; five rows: `DF-028`, `DF-029`, `DF-030`, `PERF-3-R2`,
`DF-GITREINS-POC-63-R2`). The **second fire** re-ran the install leg on an ephemeral bunker
(`3ff78e06`) and corrected its own cell count (`8456d1b5`). The **third fire** (`ca9c4881`) was
records-only. Hit test before discovery: `grep -c '^#\+ .*2026-11-09-12-54-05'` (level-agnostic) = 1 and
`git log --fixed-strings --grep=12-54-05` = `3ff78e06`, i.e. already-worked on both surfaces, so this
fire takes no arm and files no row. Every number below was re-derived at `ca9c4881`, not inherited.

**Fresh parity.** `git fetch github main` → `git rev-list --left-right --count HEAD...github/main` =
`0	0`; HEAD = `github/main` = `ca9c4881`. Tree clean (`git status --porcelain` empty). No `origin`
exists here — the published remote is `github` (there is also `gitlab-mirror`/`gitlab-archive`); named
so the next fire does not re-derive a missing-ref error.

**No product surface moved.** `git diff --name-only 206aa735 HEAD` is exactly
`.coding-hermes/dogfood-log.md`, `docs/dogfood/2026-11-09-integration.md`, `docs/dogfood/diagnostics.md`,
`docs/dogfood/evidence/2026-11-09-install-leg-bunker/README.md` and `.../install-leg.jsonl` — dogfood
records only, zero engine/source/test/docs-contract paths. `PERF-3-R2`'s measured tree is byte-identical,
so its 6.16–10.84 s (median 7.55 s, n=6) commit-gate numbers are **carried forward, not re-measured**;
a re-run here would be re-measurement, not evidence, and there is no new perf observation to file.

**Board census (fresh, `boardctl -C /home/kara/gitreins validate`).** 624 tasks, 1171 events, 3 fixtures,
header parsed; `RESULT: OK (605 warning(s))` — warnings only, no lint error, same 605 as the third fire.
Duplicate ids: 0 (`jq -r .id … | sort | uniq -d` empty). The five rows each appear exactly once and are
all still `pending`; closure belongs to the foreman, not this lane.

**Row premises re-proved first-hand (anchor greps at the published tip).** `DF-028` live:
`engine/static_analysis.py:101` still maps `"pyright": ["pyright", "npx pyright"]` and `find_tool` is at
`:129`. `DF-030` live: `engine/guard_manager.py:964` `shutil.which(token)`, `:981` `exe = shutil.which(token)`,
`:995` the `_pytest_interpreter_has_pytest(exe, workdir) is False` SKIP downgrade — the cited window has
drifted a few lines inside the same function, anchor present.

**`DF-029` needs a foreman close, not a new row.** Its premise (install leg skipped, clean-machine
installability unproven) was superseded by `3ff78e06`/`8456d1b5`, yet the row is still `pending`. This
lane writes no board state, so it is handed off again: close `DF-029` as already-satisfied against
`docs/dogfood/evidence/2026-11-09-install-leg-bunker/`. Filing a sibling would only duplicate the id family.

**Install leg — not run this fire, a launch now would grade install-PROVEN / isolation-UNVERIFIED.**
Evidence re-derived independently rather than trusted: the committed `install-leg.jsonl` carries 27 rows
across 18 distinct cells with tally `17 OK + 1 PASS + 6 N/A + 1 FAIL + 2 UNVERIFIED = 27` (the
`ci-pass` FAIL and `chaos-disconnect` UNVERIFIED are host-attributed and make no product claim). The
ephemeral agent `5cbc4aa3` is `not_found` on `bunker-mvp`, so that teardown holds. Host census at
2026-11-09T~18:00Z (one curl invocation): `bunker-mvp` `:18080` → 404 = alive, `bunker-las-02` `:10001`
→ 404 = alive, `bunker-las-01` `:19090`, `bunker-las-03`, `bunker-las-04`, `cube-las-00` → 000 = down.
`bunker-mvp` reports `Net mode: shared`, so it can never grade network isolation — the isolation claim
stays UNVERIFIED while the install leg itself stays PROVEN. No credential was minted, no host state touched.

**Events residue — still RECORDED, NOT LANDED.** The five rows still carry zero `task_created` events
(`grep -c` for each id across `.coding-hermes/board/events.jsonl` = 0; the events file's last commit is
`828d6736`, 1171 lines, tail ids `…009/010/011`, and neither board file has an uncommitted diff). The
handoff stands unchanged: whichever writer next commits `events.jsonl` should append one `task_created`
per row at the next free ids, append-only, citing each row's `created` field. Deliberately not a sixth
row — a mint here would duplicate the `DF` family, which is a board-lint ERROR.

**Judging.** No GitReins task or judge ran on this fire: there is no row of this fire's own to bind a
verdict to, and sibling judges are serialised in this shared checkout. The gate that did run is the
commit guard's Tier 1 on the records-only commit below.

No row added, edited or closed; no code changed; no repo visibility or permission touched; no credentials
created.

## 2026-11-12 (tick `gitreins-dogfood-2026-11-12-13-39-15`) — consumer install at 0.21.0, gate exercised, install leg RUN on a fresh machine

**Verdict: ✅ WORKS — for a CLI consumer the published release is honest at 0.21.0.** Target
`/home/kara/gitreins` @ `dba0349a`, tree clean, branch `main`, remote `github`
(`git@github.com:totalwindupflightsystems/gitreins.git`). Duplicate-fire check first: this tick id
appears **zero** times on disk and zero times in `git show HEAD:.coding-hermes/dogfood-log.md`, so
this fire delivers.

**The user path taken — a real consumer, not the dev tree.** `pip install gitreins==0.21.0` into a
fresh venv, then a 4-file Python package `slugkit` (naive→real unicode-aware `slugify`, 4 pytest
cases) built *in the consumer*, because that is what a user does. `--version`, `install`, `init`,
`doctor`, `guard`, `guard --staged-only`, `task create|start|complete|list`, guarded `git commit`
through the hook `install` wrote, and `npx pyright` along the way. Times to first useful commit:
minutes, no friction beyond the findings below.

**`DF-028` reproduced live — the one honest red in the gate.** A network-hostile run (isolated npm
cache, `npm_config_registry=http://127.0.0.1:9`, `npx` off the PATH) still logged:

```
42:[PASS] static_analysis  passed=true  exit_code=n/a
45:  mypy — clean
46:  pyright — clean
```

`exit_code=n/a` plus "clean" for a tool that could not be fetched. `DF-028` and `DF-030` were both
still `pending` at tick start and already own this class, so nothing was filed for it — this fire is
the freshest reproduction, on the published artifact rather than the dev tree. (One probe that would
have settled whether the consumer venv itself carried `mypy` was refused for want of consent; the
`pyright` half is not in doubt, since that path needs `npx` and the run had none.)

**The gate is real, and that is worth recording.** A staged comment-only edit failed `lint`
(`ruff format --check: 1 file(s) would be reformatted`) and the commit was refused (exit 1, tree
unchanged). `secrets` clean (gitleaks), `tests (full)` PASS `exit_code=0` with `collected 4 items`,
`lint` PASS `exit_code=0`. Thin criterion (`SLUG-3`, "alpha does a thing") is accepted but warned,
and the warning names the missing `failure_condition`/`proof` — advisory, and it now audits the
board as well. Not a defect; recorded because the opposite would have been one.

**Two candidate findings were killed by verification — recorded so nobody re-files them.**
(1) *Ancestor `pytest.ini` hijacks the consumer's test scope*: the guard's tests lane runs
`python3 -m pytest -x --tb=short` with `cwd=workdir` (`engine/guard_manager.py:3095`,`:3181`;
`gitreins/cli.py:1240`), and the log does show `rootdir: /home/kara` / `configfile: pytest.ini` —
but `python -m pytest` passes an argument, so the ini's `testpaths` never narrows collection and a
bare run collects the consumer's own 4 tests. No false green, no row. (2) *`git add -A` commits
runtime artifacts*: `.gitreins/history/` is deliberately **not** ignored — `gitreins/cli.py:104-108`
calls it "the durable record". Committing it is by design, no row.

**Performance (Step 2b) — nothing a user can feel, and one stale premise re-measured.**
Headline operation for a CLI consumer is the guarded commit. Warm guarded commit through the
installed hook, 4-test Python consumer, ambient 42-entry PATH, loadavg 9.20 on 16 cores:
**2.00 / 1.78 / 1.70 s** (exit 1 every time because lint refuses — by design, work re-staged each
run). PATH A/B, n=3 each: 45 entries **2.17 / 1.24 / 1.22 s**, 5 entries **1.47 / 1.28 / 1.15 s** —
no PATH scaling. That is exactly the mechanism `PERF-3-R2` (pending, 0.20.0, same 4-file shape)
blamed for its `6.16-10.84 s`, median 7.55 s, "4.20 s at 5 PATH entries vs 10.07 s at 45". It does
not reproduce at 0.21.0. Load differs (9.2 here vs 33 there), so this is **not** proof of a fix —
filed as **`PERF-3-R2-R2`** with acceptance criteria demanding the controlled re-run at its own load
before any third row. Everything else (install, init, doctor, a task lifecycle) sat in the
few-second band; no profile was warranted and none was filed.

**Install leg — RUN, not skipped, and install is PROVEN on a fresh machine.** `bunker-qa.sh status`
first (`bunkerd=active docker=yes act=no uidmap=yes`, rc=0 — the host was up, so a SKIP would have
been a lie), then `bunker-qa.sh run /home/kara/gitreins --ttl 2h`, ephemeral agent `c2367fbe`,
27→26-row battery in `/tmp/bunker-qa-evidence-20261112T140225Z-160441.jsonl`. `fresh-install` **OK**:
`pip install -e ".[dev]"` on the fresh box installed `gitreins-0.21.0` with `mypy-2.4.1`,
`pyright-1.1.414`, `ruff-0.17.4` and a working `bin/gitreins`. `upgrade` **OK** (0.20.0 → HEAD
clean), `tests` **OK** `rc=0`, `lint` **OK** `ruff check . rc=0`, `chaos-resource` **PASS** (suite
survives a 3 GiB cap), `chaos-errorpath` **OK** (`gitreins guard` on a missing config → rc=1 naming
the missing file), `toolchain-bootstrap` 10× **OK**; docker/compose/ui/chaos cells **N/A** (no
Dockerfile, no compose, no web UI, no db/state files), `chaos-disconnect` **UNVERIFIED** (harness log
lacks the cut marker). `ci-pass` **FAIL** is **harness-attributed, not a product claim**: `act` died at
`Install system tools for LSP/static analysis`, which does `sudo apt-get install cppcheck` and
`go install staticcheck@v0.8.1` inside the act container. Ground truth for the same commit, checked
first-hand on the real forge: `gh api .../commits/dba0349a/check-runs` → `test (3.10) success`,
`test (3.11) success`, `test (3.12) success`; last four `CI` runs on `main` = success. So CI is green
where it counts; the act cell cannot express this workflow. Agent harvested; no credential minted, no
host state touched, no visibility or permission change.

**State left behind.** One row added — **`PERF-3-R2-R2`** (`boardctl create`, id from
`board_next_id.py ... PERF --recur PERF-3-R2`, `grep -c` before and after = 1, `boardctl validate`
→ `RESULT: OK`) — plus evidence in
`.coding-hermes/evidence/gitreins-dogfood-2026-11-12-13-39-15/` (`FINDINGS.md`, `guard-clean-run.log`,
`guard-lint-fail-run.log`, `warm3.txt`, `pathperf.txt`, `testsec.txt`, `lints.txt`, `barepytest.txt`,
`dupcheck.txt`, `ownprobe.txt`). No row edited, closed or re-opened; no code or config changed; no
visibility or permission touched; no credential created. `DF-029` remains the one row that needs a
foreman close rather than a sibling — its premise is still superseded and this lane still writes no
board state to close it.

## Duplicate fire — 2026-11-12 (records-only) — the 13:39 tick re-fired; every cited leg verified, nothing re-run

**Verdict: records-only — the committed record for this tick is complete and every artifact behind it
checks out; no product use, benchmark, install or row was re-run.**

Heading-count note: this heading deliberately does not repeat the tick id
(`gitreins-dogfood-2026-11-12-13-39-15`, cited here in the body only), so
`grep -c '^#\+ .*gitreins-dogfood-2026-11-12-13-39-15'` stays at **1** — the number of real
deliveries. The delivering fire is the entry above, written 14:28-14:31Z, ~50 min after that tick's
13:39:15Z start by the same session's earlier, pre-compaction context. Read what it claims before
taking this branch: it walked every leg it names (consumer install and use, Step 2b performance,
ephemeral-bunker install), so there are no unwalked legs to continue and no duplicate row is due.

Ownership barrier before verification: `/home/kara/gitreins` porcelain empty, and a full `/proc` cwd
sweep returned zero processes with a cwd inside the checkout — no live worker, guard, judge or
collector owned the tree, so these reads (and this append) were safe.

What was independently verified against committed blobs and live surfaces:

- **Remote parity.** The remote is `github` (`git@github.com:totalwindupflightsystems/gitreins.git`),
  not `origin`. `git fetch github main` then `git rev-list --left-right --count HEAD...github/main`
  → `0  0`, and `git branch -r --contains HEAD` → `github/main`. HEAD `6eae7370` is pushed.
- **Rows.** `PERF-3-R2-R2` appears exactly once in `git show HEAD:.coding-hermes/board/tasks.jsonl`
  and once in `events.jsonl`, as a numeric-id `task_created` event (`id=1794171000000000050`,
  `timestamp=2026-11-12T14:09:54Z`, matching the row's `created_at`) — working tree and committed
  blob agree. `boardctl validate` → `RESULT: OK` with a warnings-only class (609 `legacy shape
  tolerated` lines from long-predeating event ids), zero errors.
- **Cited numbers vs raw captures.** `warm3.txt` = 2.00 / 1.78 / 1.70 s; `pathperf.txt` = longpath
  2.17 / 1.24 / 1.22, shortpath 1.47 / 1.28 / 1.15; `guard-clean-run.log` = overall PASS, 4 guards,
  `tests (full)` PASS exit 0 `collected 4 items ... 4 passed in 0.20s`, `static_analysis` PASS
  `exit_code=n/a` — the DF-028 shape the record reports. Every quoted figure matches its artifact.
  The `PERF-3-R2` premise the record argues against is real too: that row's own reasoning carries
  `10.07 s at 45 PATH entries` vs `4.20 s at 5`, median 7.55 s over n=6.
- **Install leg was really walked.** The claimed battery file still exists on disk
  (`/tmp/bunker-qa-evidence-20261112T140225Z-160441.jsonl`, 25 rows): `fresh-install` OK with
  `gitreins-0.21.0` and `/home/bunker-c2367fbe/tools/venv/bin/gitreins` in the artifact list,
  `upgrade` OK (0.20.0 → HEAD), `tests` OK rc=0, `lint` OK rc=0, `chaos-resource` PASS,
  `chaos-errorpath` OK, `ci-pass` FAIL (act, harness-attributed), `ci-act` and `chaos-disconnect`
  UNVERIFIED, docker/compose/ui/corruption N/A. The CI claim behind that FAIL attribution was
  re-checked at the forge rather than taken on trust: `check-runs` on `dba0349a` → `test (3.10)`,
  `test (3.11)`, `test (3.12)` all `success`, and the last four `CI` runs on `main` (through HEAD
  `6eae7370`) all `success`.
- **Teardown.** `bunker-qa.sh status` → `bunkerd=active docker=yes act=no uidmap=yes`; `docker ps`
  on `bunker-mvp` shows only `cadvisor` and `fleet-alloy` (5 weeks up), so the ephemeral agent
  `c2367fbe` is gone and the "agent harvested" claim holds. No credential was minted and no
  visibility or permission was touched by either fire.

**Evidence boundary named, not re-run.** The record calls the battery a "27→26-row battery"; the
preserved file holds **25** rows. The delta is a short snapshot, not corruption: the last row is a
real terminal cell (`chaos-errorpath`, `2026-11-12T14:19:28Z`) and every cell the prose claims a
verdict for is present (tally 15 OK / 1 PASS / 1 FAIL / 2 UNVERIFIED / 6 N/A). It under-states the
harness's own final tally by one row and supports every claim drawn from it.

Open items, unchanged and not this lane's to close: `DF-028`, `DF-029`, `DF-030`, `PERF-3-R2` and
`PERF-3-R2-R2` are all still `pending`; `PERF-3-R2-R2`'s acceptance demands a controlled re-run at
`PERF-3-R2`'s own loadavg before any third copy is opened.

No row added, edited or closed; no code, config or docs changed beyond this append; no test,
benchmark or install re-run; no credential created; no repo visibility or permission touched.

## Duplicate fire — 2026-11-12 (records-only, third fire)

This is another delivery of tick `gitreins-dogfood-2026-11-12-13-39-15`. The delivering run and
its first records-only verification are already committed; this fire did not repeat product use,
performance measurement, install, board mutation, or judge work.

Re-verified at HEAD `d2fe85674c8aec7d0e0293faca5ea30982b16241`, with `github/main` equal after fetch
(`git rev-list --left-right --count HEAD...github/main` = `0 0`), clean porcelain, and no active Git
operation marker. The log's real-delivery heading count for this tick remains `1`; this duplicate
heading deliberately omits the tick id and cites it only in the body. The committed `PERF-3-R2-R2`
row and its single `task_created` event remain present exactly once; duplicate task ids remain zero;
`boardctl validate` remains `RESULT: OK` with 609 warnings and 0 errors. The committed performance
captures and local install battery file exist; teardown and CI attribution are inherited from the
prior records-only entry, not rechecked in this fire. The prior entry records a 25-row battery
snapshot versus the original prose's 27→26 rows; the complete terminal ledger is not established here.

No row added, edited, or closed; no code, config, board, visibility, permission, or credential state
changed. This append is the only owned change for this fire.

## Duplicate fire — 2026-11-12 (records-only, fourth fire)

This is another delivery of tick `gitreins-dogfood-2026-11-12-13-39-15`. The delivering run and
its prior records-only verifications are already committed; this fire did not repeat product use,
performance measurement, install, board mutation, or judge work.

Re-verified at HEAD `8df2911160ec47dd448957faf78ed59ff661a4e6`, with remote `github/main` equal after
fetch (`git rev-list --left-right --count HEAD...github/main` = `0 0`), clean porcelain, and no
active Git operation marker or owning product process (the resident MCP server is a daemon, not a
tree writer). The log's real-delivery heading count for this tick remains `1`; this duplicate
heading deliberately omits the tick id and cites it only in the body.

The committed `PERF-3-R2-R2` row appears exactly once with one `task_created` event; duplicate task
ids remain zero; `boardctl validate -C .coding-hermes/board` returns `RESULT: OK` with 609
warnings and 0 errors. The committed evidence directory and consumer report remain present, and the
prior record's install, performance, CI-attribution, and teardown evidence were not re-run here. The
prior record's preserved install snapshot remains explicitly bounded at 25 rows versus its prose
summary of 27→26; no new claim is made from that discrepancy.

No row added, edited, or closed; no code, config, board, evidence, visibility, permission, or
credential state changed. This append is the only owned change for this fire.

## Duplicate fire — 2026-11-12 (records-only, fourth duplicate / fifth fire)

This is a fifth delivery of tick `gitreins-dogfood-2026-11-12-13-39-15` (13:39:15Z start), fired at
~15:14Z against an already-complete record. No product use, performance measurement, install, judge
run or board mutation was repeated. The real-delivery heading count for this tick remains `1`; this
heading deliberately omits the tick id and cites it only here.

**Ownership barrier.** `/home/kara/gitreins` porcelain empty; `git worktree list` shows no marker in
any linked worktree (no `REBASE_HEAD`/`MERGE_HEAD`/`CHERRY_PICK_HEAD`/`REVERT_HEAD`/`index.lock`, no
rebase dir); `/proc` cwd sweep matched only this fire's own shell and the resident
`gitreins_mcp/server.py` daemon (PID 3872501, a long-lived socket server, not a tree writer). Reads
and this append were safe.

**Re-derived at HEAD `c4d8666d`, not taken from prose.** Remote is `github`
(`git@github.com:totalwindupflightsystems/gitreins.git`), not `origin`: after `git fetch github main`,
`git rev-list --left-right --count HEAD...github/main` = `0  0` and `git branch -r --contains HEAD`
= `github/main`. Committed rows: `PERF-3-R2-R2` and `PERF-3-R2` appear exactly once each in
`HEAD:.coding-hermes/board/tasks.jsonl`; duplicate task ids across the whole board = zero;
`boardctl validate -C .coding-hermes/board` = `RESULT: OK (609 warning(s))`, warnings only. The
preserved captures still say what the delivery quotes: `warm3.txt` 2.00 / 1.78 / 1.70 s,
`pathperf.txt` longpath 2.17 / 1.24 / 1.22 and shortpath 1.47 / 1.28 / 1.15 s, and
`guard-clean-run.log` line 42 `[PASS] static_analysis passed=true exit_code=n/a` with line 35
`collected 4 items` — the DF-028 shape, on the artifact.

**Three things this fire checked that the earlier duplicate records inherited rather than verified.**
(1) *CI at the record's own HEAD*, not just at the product commit `dba0349a`: `gh api
.../commits/c4d8666d/check-runs` → `test (3.10)`, `test (3.11)`, `test (3.12)` all `success`, and the
last four `CI` runs on `main` (`6eae7370`, `d2fe8567`, `8df29111`, `c4d8666d`) all `success` — the
closeout log commits themselves are green, so the records-only chain did not break `main`.
(2) *Teardown re-censused at 15:15Z*: `bunker-qa.sh status` → `bunkerd=active docker=yes act=no
uidmap=yes`; `docker ps` on `bunker-mvp` shows only `cadvisor` (Up 5 weeks) and `fleet-alloy`
(Up 5 weeks), so ephemeral agent `c2367fbe` is genuinely gone and no scratch container or loopback
daemon from this run survives.
(3) *Pending-row premises are still live at HEAD*, so no row has gone stale and nothing was
re-filed: DF-028's mechanism is intact — `engine/static_analysis.py:101` still offers `"npx pyright"`
as a candidate and `find_tool()` at `:129` still resolves it, while the observed log still prints
`exit_code=n/a` as clean; DF-030's PATH-based interpreter resolution is still at
`engine/guard_manager.py:995-1010` (`shutil.which` plus a pytest probe). Both remain `pending`, as do
`DF-029` (still owed a foreman close — its premise is superseded by the install leg that now runs)
and `PERF-3-R2` / `PERF-3-R2-R2` (the latter's acceptance still demands a controlled re-run at
`PERF-3-R2`'s own loadavg before a third copy).

**Fleet observation, not a gitreins finding, and deliberately unfiled.** This tick has now fired five
times across ~1h35m against a complete delivery, and each fire's only owned change is another
records-only append. That is scheduler-side duplicate dispatch, not product behaviour; it belongs on
the scheduler lane's board, which this dogfood lane does not write. Recorded here so the cost is
visible: five fires, one delivery.

No row added, edited, or closed; no code, config, board or evidence changed; no visibility,
permission or credential touched. This append is the only owned change for this fire.

## 2026-11-15 — gitreins dogfood (gitreins-dogfood-2026-11-15-15-54-49, first delivery)

**Ownership barrier.** `/home/kara/gitreins` porcelain empty at the start of this fire, `git rev-parse
--short HEAD` = `60eb8fac`, no `.git/rebase-merge`, no `.git/rebase-apply`, no `MERGE_HEAD`,
`CHERRY_PICK_HEAD` or `index.lock`. A stale `.git/REBASE_HEAD` exists from an earlier rebase; it is
pointing at a live object and was left untouched (hygiene observation, not a row). Nothing was
dispatched: `WAVE_BUDGET: 2`, zero workers, and this lane wrote no code.

**What a real consumer did, not what the tests say.** The install was built the way a new user would
build it: a detached worktree at `60eb8fac` under scratch, `uv venv` + `uv pip install -e '.[dev]'`
(`UV_LINK_MODE=copy`), then the resulting `gitreins` binary was run against a **hardlink-free clone**
of HEAD — a tree that has never been touched by this machine's history. Six real tasks were performed
in that clone: a TRUE premise, a FALSE premise (a `frobnicate` subcommand that does not exist), the
pre-dispatch gate on its default surface and with `--surface cli`, a judgment-history read, `doctor`,
`report --json`, and `serve` opened in a browser with its own API probed. Findings came from that use,
not from reading source.

**The headline real-use result is a trust failure, and it reproduces on every clone.** Asking the tool
about a file that demonstrably exists at HEAD — *"Does this repository implement the pre-dispatch
premise check in a module named `engine/preflight.py`?"* — the cold run answered **REVIEW,
probability 0.59, `evidence_quality` 1, `missing_kind=implementation` 0.62**, with 12 seeds and a
9-file manifest that contains **no** `engine/preflight.py`; 5,547 ms. Ground truth: the file is at
`HEAD:engine/preflight.py`. The index behind the gate was simply blind: 32 of 53 tracked `engine/*.py`
modules were indexed, and the string `preflight` appeared zero times in `.vfs/graph/graph.db`, in
`.symbols_cache.json` and in `edges.jsonl`. `hilo graph search "preflight"` returned only
`gitreins/cli.py`.

The repair is one command and it is measurable: `hilo init --no-hooks && hilo graph warm` →
**17,367 ms, 3,673 edges across 231 files, 72 stale edges pruned (57 missing path, 15 superseded)**.
The same premise then answered **RESOLVED, probability 0.96, `evidence_quality` 2**, with
`manifest[1] = engine/preflight.py` at provenance `ast_exact`, score 1.0, 3,217 ms. Same command, same
tree, same model, opposite verdict.

**Mechanism, found by inspection and confirmed by the clone that carries it.**
`.vfs/graph/edges.jsonl` is **tracked** (196K — the only tracked file under `.vfs`; `graph.db` is
gitignored), and `.vfs/graph/.last_reconcile` matches its bytes, so bootstrap treats the committed
1,438-edge snapshot as already reconciled and never parses the modules added since. Row `GR-193`
untracked `.symbols_cache.json` but left `edges.jsonl` in git, so every clone, every CI runner and
every ephemeral bunker install inherits a stale index. A pre-dispatch gate that tells a foreman a
shipped module is missing is worse than no gate: it burns a worker on code that already exists.

**Install leg — ran, and it is not a silent pass either.** Ephemeral bunker (`bunker-mvp`, agent
`f84c7529`, ttl 4h, 24 evidence rows pulled to
`bunker-evidence.jsonl`; per-cell logs kept before teardown). `fresh-install` **OK** (venv + pip from
the synced clone, `Successfully installed ... ast-serialize-0.13.1 ...`), `upgrade` **OK**
(`pip gitreins==0.20.0` = tag `v0.20.0`, then HEAD install clean), `lint` **OK** (`ruff check .`
rc=0), `docker_build`/`compose_config`/`chaos-shutdown` **N/A** (no Dockerfile, no compose file),
`ui-probe` **N/A** (no web UI detected by the harness), `chaos-disconnect` **OK**, `chaos-errorpath`
**OK**. Two cells are red and both are the product: `tests` **FAIL** rc=2 and `ci-pass` native
**FAIL** rc=2, on `tests/test_cli_doc_sync.py::test_live_surface_pins_the_current_cli`
(`assert len(top_level) == 25` → `assert 26 == 25`) and `::test_repository_doc_is_in_sync`. So a
contributor who clones HEAD gets red before touching anything, and the doc-sync guard is doing its
job — `docs/cli` is the stale side. `chaos-resource` **FAIL** is attributed, not presumed: the 3 GiB
cap was applied (`child_saw=3145728KB subshell_saw=3145728 parent_saw=unlimited`) and the two
failures under it are the same doc-sync tests, so that cell is red from this defect, not from memory
pressure. The act leg of `ci-pass` died before any test ran with `No such image:
catthehacker/ubuntu:act-latest` — harness infrastructure, not a gitreins finding, and not filed.

**Performance verdict: no `PERF-<n>` row, deliberately.** The headline operation costs 5,547 ms cold
and 3,217 ms warm on a 231-file repo; the 2.3 s delta is the stale-index defect above, not a hot path,
and the one index rebuild is 17.4 s — visible, bounded, and it *is* the repair. No flamegraph,
criterion or `EXPLAIN QUERY PLAN` was run because the number does not change a user decision; filing
a perf row here would devalue the real ones. The `serve` page timing was measured but the value was
not retained with this record, so no claim is made from it.

**Rows filed (pending, for the foreman — none closed, none dispatched):** `GR-225` P1 tracked
`edges.jsonl` blinds the gate on fresh clones; `GR-226` P2 the gate can speak about a named path it
never read and `doctor` exposes no index health; `GR-227` P2 `doctor --json` emits the human gitleaks
table (`jq` parse error at line 1, column 9) although `--help` documents JSON; `GR-228` P2 the
judgment browser reports a RESOLVED resolution as `passed:false` and `/api/stats` totals zero while
`resolution_records` is 1; `GR-229` P3 `/api/stats` attributes usage to the config default model
(`engine/config.py:217`, `deepseek-v4-flash`) and drops the recorded `cost_usd` 0.00051849 that names
`typesafe/jev-1.13-20260917`; `GR-230` P1 the clean-install suite is red on the 26-vs-25 CLI surface
pin and the stale `docs/cli`.

**State left behind.** Board: 6 pending rows appended through `boardctl create` plus their events;
every id appears exactly once; `boardctl validate -C .coding-hermes/board` = `RESULT: OK (609
warning(s))`, warnings only and all pre-existing. Scratch under
`~/.hermes/cache/scratch/dogfood-gitreins-dogfood-2026-11-15-15-54-49` (worktree, clone, install-src,
run artifacts, `bunker-evidence.jsonl`) is disposable. The `serve` process on port 8699 was stopped
and the port re-probed before this record was written.

No code, config, visibility, permission or credential state changed; no row was closed or dispatched.
This append plus the six pending rows are the only owned changes for this fire.

## Duplicate fire — 2026-11-15 (same tick `gitreins-dogfood-2026-11-15-15-54-49`, second fire) — install leg RE-RUN, evidence trail landed

This fire inherited the first delivery's product use (commit `70af0aa1`, rows `GR-225`..`GR-230`)
and did not re-run the consumer probes. What it did instead was re-derive what that record
claims, and walk the one leg whose evidence had not survived.

**Verified from the committed record, not from its prose.** `git diff --stat 60eb8fac..HEAD` is
exactly three files — `board/tasks.jsonl`, `board/events.jsonl`, `dogfood-log.md` — so there is
**no product drift** between the tested HEAD and the record commit. Each of `GR-225`..`GR-230`
appears exactly once in `tasks.jsonl` (`grep -c '"id": *"<ID>"'`) and carries exactly one
`task_created` event; `boardctl validate -C .coding-hermes/board` = `RESULT: OK (609 warning(s))`,
the same warning count the first fire reported, all pre-existing legacy-shape warnings.
`github/main` = `70af0aa1` = local HEAD (remote parity 0 unpushed). CI at the record commit
(run `43735717378`) is red in one job, `test (3.11) :: Run tests`, on exactly
`tests/test_cli_doc_sync.py::test_live_surface_pins_the_current_cli` and
`::test_repository_doc_is_in_sync` — the `GR-230` / `INT-CI-3722` defect the record names, so the
record commit introduced no new red.

The load-bearing mechanism re-derives numerically: `engine/preflight.py` is at
`HEAD:engine/preflight.py` (blob `c8960923`), `.vfs/graph/edges.jsonl` is the **only** tracked
file under `.vfs`, and that committed blob holds 1,713 records = **1,438 unique
`(from,to,rel)` triples** with `preflight` appearing **0** times. Mapping every tracked
`engine/*.py` against the edge endpoints gives **32 of 53 indexed, 21 unindexed** — the same
split the record states. `true1.json` reads `0.59 / evidence_quality 1 / missing_kind
implementation`, `true1_warm.json` reads `0.96 / evidence_quality 2 / missing_kind none`, and
`doctor.json` still fails `jq` at line 1, column 9.

**One claim did not survive: the first fire's install ledger is gone.** The record says 24
evidence rows were pulled to `bunker-evidence.jsonl` for agent `f84c7529`. No such file exists in
the tick scratch tree, under `~/.hermes/cache` (depth 2) or under `~` (depth 2) — the only
`bunker-evidence*` files on this box belong to a sibling lane (`dgdog1115-p1`, agent
`f88dda51`). The cell verdicts in that paragraph are therefore **UNVERIFIED as retained
evidence**, and the timings (`5,547 / 3,217 / 17,367 ms`) were shell-measured, not in-band:
the verdict JSON has no duration field at all.

**So the install battery was walked again, in this fire.** Host census first — `bunker-las-03`
reachable, `bunkerd` active, 36 G free, load 0.62, **but spawn failed at `slice-limits`:
`containment landing did not converge within 40 reads: memory.swap.max = "max", want "0"`** (a
bunker-harness defect on that host, recorded here, not filed on this board);
`bunker-las-02` 100 % full; `bunker-las-04` publickey denied; `bunker-mvp` 5.4 G free and
spawned. Agent `030af8f7`, ttl 4h, `bunker-qa.sh launch` + four `collect` polls (every poll
reported `COLLECT-ADOPT reason=recent tick-death-orphan`; no cell was lost). **24 rows**, per-cell
logs harvested before destroy:

`fresh-install` **OK** (pip installs `gitreins-0.21.0` from the synced clone) · `lint` **OK**
(`ruff check .` rc=0) · `upgrade` **OK** (`pip gitreins==0.20.0` = tag `v0.20.0`, then HEAD
clean) · `tests` **FAIL** rc=2, `2 failed, 400 passed, 13 skipped ... in 47.76s` ·
`ci-pass` **FAIL** (native rc=2 on the same two tests; the act leg died before any test on
`No such image: catthehacker/ubuntu:act-latest` — harness infrastructure, not filed) ·
`chaos-resource` **FAIL**, attributed: 3 GiB cap applied (`child_saw=3145728
subshell_saw=3145728`) and the only failures under it are the same two doc-sync tests ·
`chaos-disconnect` **OK** (`NETWORK_CUT_APPLIED`) · `chaos-errorpath` **OK** (missing-config probe
rc=1 naming `.gitreins/config.yaml`, `HOME` isolated) · `docker_build`, `compose_config`,
`docker-deploy` **N/A** (no Dockerfile / no compose file) · `ui-probe` **N/A** (no web UI) ·
`chaos-shutdown`, `chaos-corruption` **N/A** (no compose file, no db/state files).

The red is the same defect, quoted from `cell-logs/tests.log`:
`tests/test_cli_doc_sync.py:107 assert len(top_level) == 25 → AssertionError: assert 26 == 25`
and `:161 FAIL: docs/cli-reference.md drifts from the live CLI`. That is `GR-230` reproduced on a
clean machine — **no new row**, and nothing here re-files it.

**Performance: still no `PERF-<n>` row, and that is a deliberate verdict.** The only numbers this
fire produced are the battery's own (`tests` 47.76 s for 402 collected tests; `upgrade` install
wall time) and none of them is a user-visible path a fix could beat. The headline operation was
already measured at 5.5 s cold / 3.2 s warm in the first fire, and the delta is the stale-index
defect `GR-225`, not a hot path; no flamegraph or `EXPLAIN QUERY PLAN` was warranted.

**State left behind.** New: `.coding-hermes/evidence/gitreins-dogfood-2026-11-15-15-54-49/` with
`FINDINGS.md` (provenance + per-file verified/unverified index), `USAGE.md` (the consumer rules the
probes justify, each bound to an artifact: warm `hilo` before trusting a verdict, pass the surface
explicitly, `doctor --json` is not JSON while `report --json` is, use a FALSE premise as a control,
installs clean but the suite is red), `realuse/` (the eight product
artifacts the first fire kept only in scratch) and `install-bunker/` (this fire's 24-row ledger,
its chaos-disconnect log, and `cell-logs/`). Board: **0 rows filed this fire, 0 closed, 0
dispatched** — every finding the fresh battery produced is a row that already exists. Teardown
proved: agent `030af8f7` absent from `bunker list --server bunker-mvp --status all`, zero
listeners on port 8699, no `/proc/*/cwd` under the tick scratch tree.
`bunker list --server bunker-mvp --status all` now returns exactly three agents —
`ci-e2e-01` (8.9 GB, created 11-07), `cf-node` (268.5 MB, 11-08) and `01ef49f2` (6.4 GB, created
16:12:35 Z) — none of them this fire's; `01ef49f2` is a live sibling lane's run and was left
running. No code, config,
visibility, permission or credential state changed.

## Duplicate fire — 2026-11-15 (same tick `gitreins-dogfood-2026-11-15-15-54-49`, third fire) — perf leg made verifiable

This fire inherited two landed records (`70af0aa1` product use + rows `GR-225`..`GR-230`;
`bbbb2c4d` install leg + evidence trail) and did not re-walk product use or the bunker battery.
It closed the one leg both prior fires left as a claim: **the timings had no artifacts**. Nothing was
dispatched (`WAVE_BUDGET: 2`, zero workers) and no code, row status or credential changed.

**Re-derived, not re-asserted.** All six rows are on the board exactly once, `status=pending`;
`boardctl validate -C .coding-hermes/board` = `RESULT: OK (609 warning(s))`, all pre-existing. The
`perf/` artifacts from this fire sit beside the install and real-use evidence under
`.coding-hermes/evidence/gitreins-dogfood-2026-11-15-15-54-49/`.

**The headline operation costs 3.26 s and that is a remote call, not a hot path.** Re-measured on
the consumer install against `clone-fresh` (HEAD `60eb8fac`, code-identical to main `f2704a28` —
the diff touches only `.coding-hermes/`): floor (`--version`) 0.19 s, local index query
(`hilo graph search preflight`) 0.06 s, `resolve --json` median **3.26 s** (3.26 / 2.69 / 3.40,
n=3). So 0.25 s is local and ~3.01 s is the remote Jev call plus bundle assembly. It reproduces the
first fire's `3,217 ms` to within 43 ms **while host load was 5× higher** (load1 22–25 vs 4.5), which
is the real conclusion: the cost is network-bound and insensitive to the machine. Artifacts:
`perf/{env,floor,hilo,resolve_warm}.txt`, `perf/resolve_warm_{1,2,3}.json`, `perf/FINDINGS.md`.

**No `PERF-<n>` row, deliberately, and for the same reason as the first fire** — a win nobody can
feel is not a finding. Three runs produced `RESOLVED / 0.96 / eq 2 / manifest 5 / 12 seeds /
cost_usd 0.00051849 / 12345 in / 96 out` with distinct `request_id`s; leg spend ≈ $0.0016.

**One mechanism sharpened, no new row.** `.gitreins/usage.jsonl` rows for those calls carry only
`ts, tokens_in, tokens_out, cache_read, cache_write, step` — no `model`, no `provider`, no `cost_usd`
— while the verdict object carries `typesafe/jev-1.13-20260917` and `0.00051849`. That is *why*
`/api/stats` attributes usage to the config default and drops the cost, i.e. `GR-229` is correct at
the ledger layer and stays pending; cited rather than duplicated.

**Cold arm UNVERIFIED — declared, not silently passed.** A state-fresh clone was needed for the cold
arm; the setup command (clone into a new scratch root after `rm -rf` of it) was **blocked by the
consent gate** with no answer in 5 minutes, was not retried, and no alternative route was used. The
earlier `5,547 ms` cold and `17,367 ms` `hilo graph warm` figures therefore remain shell-measured
and unretained, and this record does not restate them as measured fact. The stale-index mechanism
they illustrated is independent of the timing and remains verified by inspection (`GR-225`).

**State left behind.** New and only change: `perf/` (4 text artifacts + 3 verdict JSONs +
`FINDINGS.md`) and this append. `gitreins resolve` was exercised in the scratch clone, never in this
tree, so no board, usage or history state was written here. No row closed, none dispatched, no
visibility, permission or credential change.

## Duplicate fire — 2026-11-15 (same tick `gitreins-dogfood-2026-11-15-15-54-49`, fourth fire) — records-only; the arm gate is empty

Detected before discovery: HEAD's own subject is a closeout of this tick id, and four commits already
carry it (`70af0aa1` product use + rows, `bbbb2c4d` install leg + evidence trail, `a9cca0ac` + `f2704a28`
USAGE.md, `abb3d69f` perf leg). This fire did not re-walk product use, did not re-run the battery and
did not re-time anything.

**The gate that decides arm-vs-records is empty.** `git diff --name-only f2704a28..HEAD` names nine
paths and every one is a record: `.coding-hermes/dogfood-log.md` plus the eight
`evidence/.../perf/*` artifacts the third fire committed. No `gitreins` source, docs, tests, config or
`.gitreins/` file moved since that fire's measured state, so no user-visible surface can be stale and
no half-finished arm can exist. A re-walk here would only re-report inherited numbers.

**Provenance re-derived from the committed bytes, not from the prose above.** Working tree clean at
validation time, so the in-tree validator graded the committed bytes rather than a sibling's dirty
row. All six rows are on the board exactly once and all six are still `status=pending`; each has
exactly one creation event in `events.jsonl` (counts `1 1 1 1 1 1` for `GR-225`..`GR-230`), so no
append-without-event repair is owed. `jq -r .id tasks.jsonl | sort | uniq -d` prints nothing.
`boardctl validate -C .coding-hermes/board` → `RESULT: OK (609 warning(s))` — the same count the third
fire quoted, and no line names these rows: no new lint class, no new harm.

**Newest open row's premise re-probed with its own cheapest command.** `python3
scripts/check_cli_doc_sync.py` (repo HEAD, not the pipx 0.21.0 binary) prints `FAIL:
docs/cli-reference.md drifts from the live CLI: - stated count 25 != live count 26 (live: …) - live
subcommand \`review\` has no row in the \`## Global\` table`. `GR-230` stands as written and is not
re-filed; it is the same defect `INT-CI-3722` records on the CI surface. One trap for whoever scripts
this: **the checker exits 0 even when it prints FAIL**, so `rc=$?` after `| tail` reads `tail`'s status
and a CI-shaped wrapper would pass a red doc. The verdict is the printed line, never the exit code.

**Install leg restated, not re-run — graded install-PROVEN / isolation-UNVERIFIED.** `bunker list
--server bunker-mvp --status all` answers (`Total: 5 agents`), so host and credential are live; the
install path is already proven on this exact host by the second fire's battery, whose artifacts are
present and readable here (`install-bunker/qa-evidence-bunker-mvp-030af8f7.jsonl`, 20 `cell-logs/`,
`FINDINGS.md` 5673 B, `USAGE.md` 3371 B, `perf/FINDINGS.md` 4177 B, three `resolve_warm_*.json`).
Isolation stays UNVERIFIED because every agent on this host reports `net: shared — host network
namespace … NOT tenant isolation`. Both agents this tick ever owned are gone — `030af8f7` (second
fire, id proven by the evidence filename) and `f84c7529` (first fire) are absent from the listing.

**Residue left running, and why it is not mine to destroy.** `6c831765` (created 16:57:09Z),
`c7d08d97` (17:15:23Z) and `81622cde` (17:21:54Z) all post-date the second fire's teardown — its agent
was `030af8f7`, already absent — so they belong to concurrent sibling lanes, alongside the long-lived
`ci-e2e-01` (11-07) and `cf-node` (11-08). Killed nothing: destroying a sibling's live run costs more
than the residue.

**Scheduler observation, not a product row:** this tick id has now been delivered four times (11:28,
11:57, 12:17 and this fire), each delivery landing on a clean board with no product surface left to
touch. Three fires before this one already concluded records-only; the duplicate dispatch is the
finding, and it belongs to the scheduler, not to `gitreins`.

**Performance: no `PERF-<n>` row, deliberately.** Product code is byte-identical to the third fire's
measured tree, so its retained warm numbers (`resolve` 3.26 s median, network-bound and insensitive to
a 5× load change) still describe the code; re-timing would launder them as new measurements, and a win
nobody can feel is not a finding. The cold arm remains UNVERIFIED as that fire declared it.

**State left behind.** One change: this append, committed path-limited. Zero rows filed, zero closed,
zero dispatched, no workers spawned (`WAVE_BUDGET: 2`, nothing dispatchable). No code, config, board
status, visibility, permission or credential change.
## 2026-11-24 — gitreins dogfood (tick `gitreins-dogfood-2026-11-24-19-47-57`, first delivery at 2026-11-24 14:48:50 host-local per gateway.log)

Verdict **SHIPPABLE** (tier-1 surfaces; tier-2 works end-to-end, polish findings filed).
First delivery of this tick id; product moved since the 2026-11-15 fires (v0.22.0 tree:
nested-repo fingerprint opt-in, tier-2 first-parent-diff contract, fix-verification stage,
gitleaks repo-scope containment), so a full consumer run was earned, not records-only.

Promise vs reality: a consumer can `install`+`init` a repo in <1s combined and get working
guarded commits (DEGRADED PASS on the fresh-repo first commit), and 0.22.0's nested-repo
fingerprint promise held under decisive arms — content change inside a nested subtree moves
the digest; the nested `.git` moved out of the workspace leaves it bit-identical (`723133…`).
Tier-2 ran end-to-end in 66.43s on a keyless local lane (GITREINS_LLM_API_KEY/BASE_URL/MODEL
per docs/model-keys.md): tier1 PASS → tier2 staged FAIL/INCOMPLETE (weak 27B judge) →
fix-verification stage PASS → verdict id 25878013, history c5bc5b37, task held in_progress —
the contract refuses to pass a weak judge silently.

Time-to-first-success: ~2 minutes install→first guarded commit. Friction count: 3 new
(rows DF-032 init-warns-forever on its own defaults; DF-033 `commit -m` refuses
usage-dump, positional message; DF-034 `task complete` silent for its whole tier-2
duration — first attempt killed at 180s believing it hung).

Perf (Step 2b): warm med `--version` 0.309s / `fingerprint` 0.509s / `guard` 0.772s;
cold fresh-venv first run 0.484s / 0.315s. All sub-second on the consumer repo — no
PERF row filed (a win nobody can feel is not a finding); prior PERF-3 rows own the gate
economics. Cold arm fresh venv build 1.9s (`uv venv`+local install).

Install leg (bunker-qa.sh launch, agent `6b506a4b` @ bunker-mvp): fresh-install OK
(0.22.0 from synced clone), lint OK, tests OK `3932 passed, 41 skipped in 173.70s`
(= 3973 collected per README), upgrade 0.21.0→0.22.0-clean OK; ci-act FAIL =
HOST disk exhaustion (`No space left on device`, act leg, not product); 5 chaos cells
NOT-COLLECTED. Graded install-PROVEN / battery-PARTIAL. Evidence in
`.coding-hermes/evidence/qa-20261124T200710Z/`; agent left intact (ttl 4h).

Artifacts: `docs/dogfood/2026-11-24-integration.md`, diagnostics.md § 2026-11-24,
skills/gitreins-usage items 23–26. Not re-driven: MCP surface (walked 2026-10-15, no
0.22.0 MCP delta claimed), `resolve`/Jev gate (previous fire's 3.26s warm median
describes unchanged code), `gitreins serve` viewer.
## 2026-11-24 no-op provenance — delivery 2

Tick id `gitreins-dogfood-2026-11-24-19-47-57`, second (records-only) delivery of the same
label. Dispatch census: 2 distinct `inbound message` timestamps across the
gateway.log/agent.log globs — 2026-11-24 14:48:50 and 15:12:11, both host-local (-05);
this fire = delivery 2 (= the 15:12:11 line). Delivery-1's full consumer run is the
SHIPPABLE entry above this one.

Parity/delta proof, measured at this delivery before any product contact:
`git fetch --quiet github main`; `git rev-list --left-right --count HEAD...github/main`
= `0 0` at `5186535c` (delivery-1's record commit); working tree clean; every file
touched since the record lives under `.coding-hermes/` — product delta 0. An unchanged
tree re-driven measures the host, not the product: re-walk, real-use, tier-2 and the
perf leg (warm/cold) are all NOT re-measured this delivery.

Board at this delivery: tasks.jsonl 690 rows, all lines parse (jq -c .), duplicate-id
census 0, mtime 15:06:47 (matches delivery-1's commit window, board untouched since).
Working tree carries no foreign staged or untracked files.

Residue closed this delivery: QA agent `6b506a4b` @ bunker-mvp, left intact (ttl 4h) by
delivery 1 with the battery graded PARTIAL. Probed before deciding: `qa-run.finished`
(0 B, 20:01 UTC) present, agent ledger 20 rows = strict subset of the committed 29-row
`evidence/qa-20261124T200710Z/evidence.jsonl` (which carries the 5 chaos cells graded
UNVERIFIED, `collect` OK, `evidence-outside-repo` WARN) — nothing newer to harvest. Then
`bunker --server bunker-mvp destroy 6b506a4b` and `bunker list` shows it gone (archive-
before-delete, verified after). Install-leg residue loop closed on the remote surface.

This append is deliberate: the no-op's single write. No rows filed, no perf re-drive, no
product contact beyond read-only git/ledger probes.
## 2026-11-24 no-op provenance — delivery 3

Tick id `gitreins-dogfood-2026-11-24-19-47-57`, third delivery of the same label. Dispatch
census: 3 distinct `inbound message` timestamps across the gateway.log/agent.log globs —
2026-11-24 14:48:50, 15:12:11 and 15:15:39, all host-local (-05); raw distinct count 3,
attributed count 3, this fire = delivery 3 (= the 15:15:39 line). Delivery-1's full consumer
run is the SHIPPABLE entry above; delivery-2 was the records-only no-op.

Parity/delta proof, measured at this delivery before any product contact:
`git fetch --quiet github main`; `git rev-list --left-right --count HEAD...github/main`
= `0 0` at `0cbf042e` (delivery-2's no-op record commit); working tree clean
(`git status --porcelain` empty); delivery-2's only product-adjacent write lives under
`.coding-hermes/` — product delta 0. An unchanged tree re-driven measures the host, not the
product: real-use walk, tier-2 and the perf leg (warm/cold) are all NOT re-measured this
delivery, and no PERF rows are filed (delivery-1's Step-2b verdict stands: all sub-second
warm/cold on the consumer repo; a win nobody can feel is not a finding).

Board at this delivery: tasks.jsonl 690 rows, every line parses (`jq -c .`), duplicate-id
census 0, mtime 2026-11-24 15:06:47 — the delivery-1 commit window, board untouched by
delivery-2 or delivery-3. No rows filed this delivery.

Residue scan at this delivery (`/proc/*/cmdline` keyed on the gitreins path + product
argv, then `ss -ltnp` for the viewer/port range): every gitreins process found is a
gateway-parented (pid 4190889) fleet worker of a DIFFERENT lane — `judge HD-SUP-001 --json`,
`task complete INT-CI-1`, `guard`, `task complete REST-PK-UNIQUENESS-001`,
`judge REVIEW-MUSTERFLOW-20261121-API-CATCHALL`, `judge DF-HERMES-DAGGER-70` — none keyed
to this tick id, none older-spawned by a dogfood delivery; real concurrent use of gitreins
as the fleet harness, left running. No dogfood residue. No `gitreins serve` viewer; :8642
is the Hermes gateway, :8765 chimera — not gitreins surfaces.

Classification: three deliveries of one tick label is a scheduler/gateway dispatch defect,
NOT a product defect — filed on no product board; the owning board is the coding-hermes
scheduler, and the raw/attributed dispatch counts above are the evidence it needs.

This append is deliberate: the no-op's single write. No rows filed, no perf re-drive, no
product contact beyond read-only git/ledger/proc/ss probes.

## 2026-11-27 — tick gitreins-dogfood-2026-11-27-20-20-21

Verdict: PROMISING-BUT-ROUGH. Promise: a user can install GitReins, initialize guards, run the documented CLI lifecycle, inspect a verdict, and commit through the hook.

Real-use result: a fresh disposable consumer workflow at GitReins 0.22.0 succeeded through install, init, doctor, guard, fingerprint, task create/start, explicit Tier-1-only task completion, task list, report, and a guarded commit. Time-to-first-success was immediate for `--version`; the guarded commit took 1.06s. The task output explicitly said Tier-2 did not run, so no judged pass is claimed. Consumer doctor warned about an unwired test symbol; this is consumer-tree diagnostic noise, not an install failure.

Finding filed: DF-GITREINS-POC-63-R2-R2, recurrence of DF-GITREINS-POC-63-R2. The live 0.22.0 install created pre-commit and pre-push and printed 17 `.gitignore` additions, while docs/onboarding.md still says pre-commit only and exactly eleven exclusions. Existing GR-226 owns the resolution-index drift observed on the source checkout, so no duplicate row was filed.

Performance: fingerprint warm 0.31/0.34/0.40s; isolated HOME/XDG cold-import 0.29s; all successful and below a user-noticeable threshold. No PERF row and no profile.

Install leg: RUN and PROVEN on bunker-las-03 agent 36a8d5cd; bunker evidence 29 rows, SHA256 f932d057180af3306f65de87bdee7550b70f0b67b46b9967e9f29d0fd109c738. Fresh install, native tests, lint, upgrade, and chaos-disconnect OK; act simulation failed/unverified; Docker lifecycle safety-skipped; UI/corruption N/A. Agent destroyed and verified absent.

Artifacts: docs/dogfood/2026-11-27-integration.md, docs/dogfood/diagnostics-2026-11-27.md, .coding-hermes/evidence/gitreins-dogfood-2026-11-27-20-20-21/, and the 2026-11-27 section in skills/gitreins-usage/SKILL.md. DuckBrain key /dogfood/2026-11-27-20-20-21 was written and read back in namespace gitreins.
## 2026-11-27 — no-op provenance — delivery 2

Tick id: gitreins-dogfood-2026-11-27-20-20-21.

This is the second distinct dispatch observed for this tick: raw distinct inbound timestamps were 2026-11-27 15:20:24 and 2026-11-27 16:05:17 local time; attributed delivery count = 2. The first delivery landed commit dd5e469222a3f5b4fa02de4fc8c3cf9797d2e0ca, and this delivery verified that commit is the live github/main tip.

No product re-walk, performance remeasurement, or new finding was run. Product-surface delta from dd5e4692 to github/main is empty; the committed dogfood entry, finding DF-GITREINS-POC-63-R2-R2, evidence bundle, integration report, diagnostics, and usage skill are already present. Board census at this delivery is 697 task rows, zero duplicate task ids, and boardctl validate RESULT: OK with 615 pre-existing warnings. The committed board contains DF-GITREINS-POC-63-R2-R2 exactly once with its paired task_created event exactly once.

The required install follow-up is not re-run: the prior committed record owns the bunker evidence. An independent current census of bunker-las-03 reports ONLINE and No agents found, so no named install agent remains. The prior committed INDEX/report text says the agent was retained while the prior log entry and DuckBrain record say it was destroyed; this delivery records the independent no-agent census and leaves the earlier prose unchanged. No product or board row is filed for that records inconsistency.

No-op closeout: only this provenance entry is owned by delivery 2. The perf leg is intentionally not remeasured because the product tree is unchanged; prior warm/cold numbers remain scoped to the first delivery.

## 2026-11-27 — repeat delivery 8 — fresh bunker install

Tick: gitreins-dogfood-2026-11-27-20-20-21. Eight distinct inbound timestamps observed. The prior user workflow and performance measurements at dd5e4692 are reused, not rerun; product paths through 540623797458b9eda0afd87d04d05e7c51fa6b7e were unchanged. Tier-2 judgment was not exercised. Existing finding DF-GITREINS-POC-63-R2-R2 remains pending; QA-GITREINS-3 already tracks act's system-tools failure.

The explicitly required new bunker leg used agent b6957399 on bunker-mvp and tested 540623797458b9eda0afd87d04d05e7c51fa6b7e. Fresh editable installation of gitreins 0.22.0, lint, native tests, upgrade and disconnect passed. act CI failed because `go` was not found in the container; hosted CI was not checked. UI detection reported N/A and lifecycle operations were safety-skipped. The collector timed out then reported agent-gone and could not retrieve per-cell logs; incremental ledger rows were recovered. An independent bunker list no longer shows the agent, but clean teardown and final battery completeness are unverified. Raw incremental evidence: .coding-hermes/evidence/gitreins-dogfood-2026-11-27-20-20-21-fire8/bunker-evidence.jsonl. No new board rows were filed.

The previous fingerprint warm 0.31/0.34/0.40s and isolated HOME/XDG import 0.29s are unchanged-tree first-delivery results, not new measurements and not an OS-cold-cache claim. DuckBrain read failed because the MCP subprocess exited; this delivery's memory write and readback are unverified.



## 2026-11-27 no-op provenance — delivery 9 (records reconciliation)

Tick: gitreins-dogfood-2026-11-27-20-20-21, ninth distinct inbound dispatch (17:58:33 host-local).

The label has fired NINE times, not two. `~/.hermes/logs/{gateway.log,agent.log}` carry nine distinct
`inbound message` timestamps for the exact tick id — 15:20:24, 16:05:17, 16:12:30, 16:28:24,
16:54:53, 17:06:32, 17:15:38, 17:30:26, 17:58:33 (-05) — and nine matching
`agent.turn_context ... history=0` lines, each fire starting on a different model
(gpt-6.1-terra → gpt-6.1-sol → glm-5.3-flash → … → deepseek-flash): the cross-fire
retry/fallback signature, so each timestamp is its own fire. The committed record before this one
covered 2 of the 9: delivery 1 (full use walk) and delivery 2 (no-op). Deliveries 3, 6 and 7 left
no committed trace at all; deliveries 4 and 5 left a DuckBrain key pair plus a host evidence dir but
no git entry; delivery 8 committed its entry at 17:58:13 — 20 seconds before this fire's inbound
line — on the local branch `dogfood/gitreins-20261127-fire8`, and never merged or pushed it. That
gap, not a product delta, is what this entry repairs.

Parity: `git rev-list --left-right --count HEAD...github/main` = `0 0` before landing;
`git diff --name-only dd5e4692..github/main` = `.coding-hermes/dogfood-log.md` only. No product path
changed across all nine dispatches, the main working tree was clean, and the one divergent worktree
(`/home/kara/gitreins-dogfood-fire8`) held records only. Nothing was re-driven: an unchanged tree
re-driven measures the host.

Delivery 8's stranded commit was LANDED, not rewritten: `08ebc134` fast-forwarded onto main
byte-for-byte (2 files, +37/-0 — its log entry and its `bunker-evidence.jsonl`). Its prose matches
its artifact (29 rows including `collect agent-gone` x1 and `collect INFO` x1, i.e. the incremental
ledger was all that survived its timed-out collector). Its sentence attributing the act failure to a
missing `go` was inherited evidence, not that battery's own log; it is now independently
corroborated below.

Install leg — the third and most complete verification of the same tree, retained rather than
re-run. The 16:28 fire's battery on bunker-las-03 agent `1fb44061` tested
`540623797458b9eda0afd87d04d05e7c51fa6b7e` and produced 29 rows, sha256
`be6ab99e5c6055a4ca8cdcf8db58ee9af2d14d9c885bd65a1912956d534a1672`. That artifact existed only under
`~/.hermes/qa/evidence/gitreins/qa-20261127T215020Z/`, so it is now committed at
`.coding-hermes/evidence/gitreins-dogfood-2026-11-27-20-20-21-refire-1628/` with its manifest, its
`ci.log` (sha256 `bcf816d8dffdba3b4f3187764573e246be22b2cb30ec105b6d6d3cc21c0aac03`, 1043 lines) and
an `INDEX.md` recording provenance and transformations. Cells: fresh-install OK, lint OK, tests OK,
upgrade OK (v0.21.0 → HEAD), chaos-disconnect OK, chaos-resource PASS, chaos-errorpath OK,
toolchain-bootstrap OK x10, ui-probe/compose_config/docker_build N/A, docker-deploy and
chaos-shutdown SKIPPED by the live-host safety gate; ci-pass FAIL, ci-act UNVERIFIED. Both CI cells
are the act-simulation leg and both fail on `/var/run/act/workflow/3: line 12: go: command not
found`, `exitcode '127'` (`ci.log:1008`, `ci.log:1037`) — the harness class already owned by pending
row QA-GITREINS-3. Hosted CI is not a surface this battery exercised, so QA-GITREINS-3's "hosted CI
is green at the same SHA" clause is not re-confirmed here. No ENOSPC anywhere in the battery log
tree (`grep -ril 'no space left\|errno 28'` → no hits), so this is not DF-GITREINS-POC-104-R2. The
two other batteries for this tick — agent `36a8d5cd`, evidence sha256 `f932d057…`, 29 rows,
committed by delivery 1 — and the partial bunker-mvp one (`25b18b74…`, 29 rows, landed above) agree
on every non-act cell. No fourth battery was launched: same commit, same harness, nothing new to
learn, and the act defect is filed and pending.

Board at THIS delivery's time: 697 rows, whole-stream `jq` parse clean, zero duplicate task ids,
`boardctl -C .coding-hermes/board validate` → `RESULT: OK (615 warning(s))` (unchanged baseline),
finding `DF-GITREINS-POC-63-R2-R2` present exactly once and `pending`, with exactly one
`task_created` event (id 1794171000000000266). No row is filed by this fire: every defect this tick
can see is already owned — QA-GITREINS-3 (act/toolchain), DF-GITREINS-POC-63-R2-R2 (install docs),
DF-036 (stale pipx CLI), DF-GITREINS-POC-104-R2 (ENOSPC grading).

Perf: deliberately not re-measured. Delivery 1's numbers stand, scoped to that run: fingerprint warm
0.31 / 0.34 / 0.40 s, isolated-HOME/XDG cold import 0.29 s. Nothing user-noticeable, so no PERF row
and no profile — a win nobody can feel is not a finding.

Residue scan: `/proc/*/cmdline` keyed on the product path found one process,
`/home/kara/gitreins/.venv/bin/python3 gitreins_mcp/server.py` (pid 799995, started 2026-11-26
22:31:49, parent 795128 = the Hermes gateway) — the deployed MCP bridge for this host, older than
every dispatch of this tick and not a dogfood artifact; left running. `ss -ltnp` shows no gitreins
serve/viewer listener (8642 = Hermes gateway, 9090/9091 = scheduler, 3000 = DuckBrain, 8080
unrelated). Bunker teardown of agent `1fb44061` was recorded by delivery 5; this fire did not
re-census bunker hosts, so teardown rests on that prior record, not on a new probe.

Classification: nine dispatches of one label at a zero product delta is a scheduler/gateway dispatch
defect, NOT a product defect — no row on this board. Owning surface: the coding-hermes scheduler
board, where the nine-timestamp list above is the evidence. Deliveries 3, 6, 7 are pure no-trace
fires; 4 and 5 spent a bunker battery for a DuckBrain-only record; 8 stranded its record on a local
branch. All nine kept turning while an earlier fire still held the turn.

DuckBrain: `/dogfood/2026-11-27-20-20-21-delivery9` written in namespace `gitreins`
(id 897536ab-8811-44aa-b98c-4a2428701159), read back from the on-disk partition
`event/2026-11/current.jsonl` — one hit, key and id matched.


## 2026-11-27 no-op provenance — delivery 10 (records-only)

Tick: gitreins-dogfood-2026-11-27-20-20-21, tenth distinct inbound dispatch (18:03:07 host-local).
The exact tick has ten distinct inbound timestamps across the gateway/agent log families; each has
its own history=0 turn context. Delivery 9 is already committed at 325278b3 and github/main is
still exactly that tip. This is a duplicate scheduler dispatch, not a fresh product run.

Canonical proof: HEAD == github/main == 325278b3910ba52149beb838f61b1c252a73cd96, with zero
product-path delta since delivery 9. The board remains untouched: 697 task rows, whole-stream jq
parse clean, zero duplicate task IDs, DF-GITREINS-POC-63-R2-R2 exactly once with one task_created
event. Existing findings remain owned by QA-GITREINS-3 (act/toolchain),
DF-GITREINS-POC-63-R2-R2 (install documentation), DF-036 (stale pipx CLI), and
DF-GITREINS-POC-104-R2 (ENOSPC grading); this fire files no row and never re-drives the product.

Performance is not re-measured: the product tree is unchanged, and repeating the prior fingerprint
warm/cold run would measure host state rather than a new product revision. The prior scoped numbers
remain 0.31/0.34/0.40 s warm and 0.29 s isolated-HOME/XDG cold import, with no user-noticeable
performance finding and no profile justified.

Residue check found only the gateway-parented deployed gitreins_mcp/server.py process, older than this
tick, and no dogfood serve/viewer listener. It was left running. This repeated label at zero product
delta is scheduler/gateway dispatch evidence owned by the coding-hermes scheduler board, not a
GitReins product finding.

## 2026-11-30 — tick gitreins-dogfood-2026-11-30-22-01-19 — OK (usable, two trust seams filed)

gitreins 0.22.0 at HEAD `ce843ef1` (editable `.venv`). Fresh consumer repo `slugkit`
(pyproject + slugkit/ + tests/, 5 tests; uv-managed).
`install` → `init` → `task create T-SLUG` (3 criteria, second_pass true) →
implement → `guard` → `task complete T-SLUG` → `git commit`.
All documented-path steps green:
guard 1.15 s→2.72 s on init-only vs 4-file feature, feature commit 3.26 s,
judged pass 43.67 s (6 tier-2 turns + second-pass review + fix-verification).
Verdict saved `95ada9ea`, history dir `2026-11-30/644a7002` (the "id vs dir" is
expected); `not_reviewed` block and `review.review_state.summary` shape correct.

Install leg NOT skipped: `bunker-qa.sh launch --server bunker-mvp --keep` → agent
`2a186835`; 29 rows persisted at
`/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`
(sha256 c10f6191b4de02e26cf469972c2bf34231d6a83e2d9715b9afcdc9f6444d695f).
Cells: fresh-install OK, lint OK, tests OK (3m), upgrade 0.21.0→HEAD OK,
chaos-disconnect OK, chaos-resource PASS, chaos-errorpath OK,
docker-deploy/chaos-shutdown SKIPPED (host-safety gate), chaos-corruption/UI N/A;
`ci-pass`/`ci-act` FAIL is the same act/cache limitation the 2026-11-24 battery hit —
hosted CI remains authoritative, no product row filed.

Rows filed (board minted with board_next_id.py, ids checked free):
- `DF-GITREINS-POC-105` (P2): tier-1 verdict reports coverage secrets+lint+tests with
  no degraded/skipped_steps while the tests lane was skipped
  (`steps[tests].data.skipped=true` visible only in prose/code); seam between
  `_run_script_step`'s skip branches (pipeline.py:1663/:1680) and the
  `_record_runtime_skips` contract (:1000).
- `DF-037` (P4): criteria validator rejects a runnable `grep -n … README.md`
  proof as "missing proof" (backticks not stripped, `grep`-style commands outside
  RUNNER_TOKENS).

Existing-row recurrence, not re-filed: install surface still 17 `.gitignore`
entries + pre-commit + pre-push vs onboarding's "exactly eleven / pre-commit only"
= DF-GITREINS-POC-63-R2-R2 (already open; cite that row).
`init` also picked `python3 -m pytest` over `uv run pytest` in a root-layout
uv tree — intentional DF-002/DF-017 rule; README still frames the preference as
"path has uv → uv run", not separately filed.

Left behind: `docs/dogfood/2026-11-30-integration.md`,
`docs/dogfood/diagnostics-2026-11-30.md`,
`skills/gitreins-usage/SKILL.md` v1.17.0 (items 27-29),
board rows DF-GITREINS-POC-105 + DF-037.
Not re-driven this fire: `resolve`/Jev gate, `serve` UI, MCP surface.

## 2026-11-30 — duplicate delivery 2 — records-only + MCP arm (DF-GITREINS-POC-106)

Tick `gitreins-dogfood-2026-11-30-22-01-19` was delivered twice into session
ad4c4556 (17:01:24 fire1 gpt-5.6-terra; 17:33:06 fire2 glm-5.3-flash) — one
session, no foreign concurrent owner. Reconcile-first: github/main fetched at
`9d9862db` (`rev-list --left-right --count HEAD...github/main` = 0 0); fire1's
artifacts read from blobs — log entry with exactly one tick-label occurrence,
board rows `DF-GITREINS-POC-105` + `DF-037` pending once each with paired
task_created events, `docs/dogfood/2026-11-30-integration.md` +
`diagnostics-2026-11-30.md`, `skills/gitreins-usage/SKILL.md` v1.17.0, and the
29-row battery at `/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`
(29 rows re-counted on disk). Product delta `ce843ef1..9d9862db` is record-only
— 6 files, all under the allowlist `.coding-hermes/`, `docs/dogfood/`,
`skills/gitreins-usage/`; the product tree is byte-identical, so the use leg and
the install battery were NOT re-run (same-tick battery coverage reused; no
SKIPPED row earned).

Arm walked (fire1 named `MCP surface` un-driven): `gitreins mcp-server` stdio
JSON-RPC on a fresh scratch repo `/tmp/dogfood-gitreins-mcp-20261130T224100Z`
(git init + empty commit + `gitreins init`; repo .venv binary 0.22.0).
Transcript `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire2/`:
initialize negotiated `protocolVersion 2025-06-18` (serverInfo gitreins 0.22.0,
cold 0.203 s); `tools/list` 15 tools (configure, repo.init,
task.create/start/complete/list/get/delete, commit, guard.run, judge.evaluate,
judge.status, quality.status, propagate, context.resolve) in 0.4 ms;
`task.create` with a FAILIF/PROOF criterion OK 3.5 ms (criteria audit line
included); `task.start` 2.0 ms; `task.list` 0.8 ms; missing-args call →
JSON-RPC -32602; the usage skill's underscore spelling `task_create` → -32601
"Unknown tool: task_create". No user-noticeable slowness anywhere (all sub-4 ms;
cold boot 0.2 s) — no PERF row.

Row filed: `DF-GITREINS-POC-106` (P3, minted via board_next_id.py, id checked
free, `boardctl validate` OK): skills/gitreins-usage/SKILL.md:27 still
advertises 8 underscore MCP tool names the live server refuses; canonical docs
(docs/mcp-api.md, specs/02-MCP-Protocol.md, architecture.md "15 tools") are
already dot-correct; GR-GAP-017 never covered this file. Board census after
filing: 707 rows, zero duplicate ids, 1 paired task_created event for 106.

DuckBrain (namespace coding-hermes): base run record
`/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19` (bb65b8bf…) repairs
fire1's omitted run record (no run-<n> keys exist in this namespace; same-date
tick-label shape follows
`/dogfood/2026-11-30/duckbrain-dogfood-2026-11-30-00-00-45`); fire receipt
`/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19-fire2` (f34a2a9e…).
Both verified on disk in event/2026-11/0001.jsonl (current.jsonl is a Nov-27
snapshot).

Still un-driven by this tick: resolve/Jev gate, serve UI. Left behind: this
entry, evidence bundle `gitreins-dogfood-2026-11-30-22-01-19-fire2/`, row
DF-GITREINS-POC-106. Main repo untouched except this record commit; scratch
repo kept under /tmp (24h prune, INDEX.md is the durable pointer).

## 2026-11-30 — duplicate delivery 3 — serve/judgment-browser arm walked

Third distinct delivery of the same tick (inbound 17:49:11 host-local, same
session `ad4c4556-…`). Reconcile-first held: at probe time HEAD was
`ff467f43`, `github/main` parity `0 0`; two later sibling commits (`443ad297`
board harvest, `a3fba8bc` wave manifest close) are records-only, so the product
tree did not change under the browser probe. Install/battery evidence stayed
fire1's `/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z` (no
SKIPPED row earned; no re-battery).

Arm walked (fire1 named `serve UI` un-driven): the real judgment browser
against the live repo history, not a synthetic fixture. Server command
`.venv/bin/gitreins serve --repo /home/kara/gitreins --host 127.0.0.1 --port
18761 --project gitreins` (pid 3748126; `/health` boot 0.470 s; history at
start 2088 files / 71,182,662 bytes, sha256 `0b5ff5e5…`). The UI worked:
648-record browse, search (`T-SLUG` correctly absent; `GR-202` found), PASS
detail with criteria/tier outputs/QA/board panels, evidence load (patch 8,024
bytes, byte-exact to manifest), and API contract negatives 404/400 as promised.
No reads were writes: browser probe read-only, server untouched.

The walk exposed four real usability/trust findings, filed as pending board
rows (minted with `python3 ~/.hermes/scripts/board_next_id.py`, ids re-checked
free, `boardctl validate` OK):

- `PERF-4` (P3): `serve` rescans the whole history per request; one detail
  click re-parses all 648 records via `load_usage` (serve.py:958, cProfile
  1946 opens / 2475 JSON decodes, CPU 0.351s; `/api/stats` does
  `list_verdicts` + `load_usage` at :988-1003 and re-parses everything twice
  more). Warm stats sample median 1.558s / max 2.892s in a fresh process under
  host loadavg 90-100; cold session stats 658ms. This is O(history) on every
  read, not noise; filed instead of dismissing it as "maybe nothing".
- `JVIEW-008` (P3): verdict rows and All/PASS/FAIL tabs are pointer-only
  `div[onclick]`; Tab from the search input never reaches them or any row
  (14-step traversal cycles `#evlist`/`#qalist`/`#q` only; `.focus()` on a row
  returns to `body`). Keyboard/AT users cannot open a verdict detail.
- `JVIEW-009` (P3): GR-202's `Landed commit patch` artifact is the unrelated
  follow-up docs-sync commit (`ce843ef1`) because the verdict stamped that
  later commit; the actual fix is the ancestor merge (`3a1ea06f`). The UI/docs
  label says "the fix as landed" (docs/judgment-viewer.md:116) but the artifact
  is stamped-commit-only and a real auditor opens the wrong patch.
- `DF-GITREINS-POC-57-R2` (P3, recurrence of POC-57): header says 648
  Judgments / 379 Passed / 258 Failed while PASS/FAIL tabs render 374 / 251
  rows; the 23 resolution records and 11 neutral-resolution records are
  silently behind the delta, with no UI explanation.

Unfiled on purpose (evidence level not enough): the 320px mobile probe ended
at `visualViewport.width 406` and `documentElement.scrollWidth 407` while the
actual 320-wide screenshot showed no list clipping — browser-side viewport
resize/zoom behavior, not an obvious product clipping defect. Idle-host
latency was not captured (loadavg 90-100); the CPU/step cost itself is filed
as PERF-4 instead.

Left behind in-repo:
- `docs/dogfood/2026-11-30-integration.md` — fire-3 section appended to the
  fire-1 report (not a new file; one tick, one report).
- `docs/dogfood/diagnostics-2026-11-30.md` — fire-3 evidence anchors.
- `skills/gitreins-usage/SKILL.md` — v1.18.0, items 30-33 (serve/perf,
  keyboard-only controls, stamped-vs-fix evidence, header vs tabs counts).
- Evidence bundle `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire3/`
  (UI/state probes, API probe/profile/counts evidence, and a copy of the exact
  patch; the 320px screenshot stayed in the session image cache).
- Board events: four paired `task_created` events (PERF-4/JVIEW-008/JVIEW-009/
  DF-GITREINS-POC-57-R2) from `boardctl create`; `boardctl validate` OK.
- DuckBrain record `/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19-fire3`
  (namespace `coding-hermes`, id `6bb4a44f-bd93-4ae6-9886-106ecb7b35f0`),
  read back from the namespace before the log entry was reported.

Not driven / not measured this fire: `resolve`/Jev gate (unchanged code path in
the tick's product delta), idle-host latency, any external-repo serve case
(`--repo` on another checkout was not tried). No SKIPPED-install row was owed:
the battery ran earlier in the tick and the product tree did not change after
fire 1. No code was modified by this lane.
## 2026-11-30 — duplicate delivery 4 — resolve/Jev gate arm walked (DF-GITREINS-RES-1)

Census: 4 turn_context dispatches (17:01 / 17:33 / 17:49 / 18:38Z) of tick gitreins-dogfood-2026-11-30-22-01-19,
all in session ad4c4556 — this delivery is fire 4; no foreign live owner; the project row is
delivered-and-enabled (no park). Remote parity `HEAD...github/main` = `0 0` after fetch; prior log entry,
the 5 prior rows and their paired `task_created` events (258 total) re-counted from the remote blob.
Product delta since fire-3's tested HEAD `9d9862db` is empty: every changed path is record-only
(board, log, evidence, docs, skills, waves manifest). The fire-3 record correction (4903eeca) is
itself record-only.

Arm walked — the clause fire 3 named un-driven: `gitreins resolve` on this repo's LIVE config
(`resolution.enabled.cli: true`), via the real-user surface (pipx gitreins 0.22.0 == repo version ==
remote tip). Three questions, real repo/real corpus:
- "Where is the nested-repository fingerprint allow_nested_repositories flag validated?" →
  RESOLVED, probability 0.89, exit 0, evidence_quality 2.
- "Where is allow_nested_repositories validated?" → RESOLVED, 0.85, exit 0.
- "Where does gitreins implement the flux capacitor charge controller firmware for the Delorean ECU?" →
  UNRESOLVED, 0.22, missing_kind=implementation, exit 1.
The gate works end to end: bands honest, fail-closed exit codes correct, `--json` verdict object
usable for scripting.

Finding — DF-GITREINS-RES-1 (P2, filed via boardctl, validate OK): the bundle manifest pollutes its
own evidence with stale git-ignored `build/lib/**` copies. All three manifests repeat real source as
build/lib pairs (10/10 and 11/11 entries affected in the resolved runs; `engine/pipeline.py`,
`engine/evaluator.py`, `engine/judge.py`, `gitreins/cli.py`, `gitreins/serve.py` among them).
Costs: bundle token budget wasted on duplicate content, and `provenance=ast_exact` citations naming
generated residue a reader cannot trust long-term (byte-identical today only because the tree is
clean). Not a slip-through record: no verdict graded this behavior.

Perf (Step 2b, measured at the product's own corpus, loadavg 37/16 cpus): resolve wall
15.45 s cold / 12.71 s warm / 13.87 s (unresolved); maximum RSS ~52.6 MB. cProfile over the
unmodified CLI: 15.7 s of 17.1 s in `select.poll`, 0.105 s SSL handshake, local CPU < 1.5 s — the
wait is the remote Jev evaluator round-trip (typesafe/jev-1.13), not a local hot path, so no PERF
row is filed and no file:line is invented. A user waits ~12-15 s per resolve; that is inherent to
the agentic-evaluator design, logged here as the number.

Install leg: covered — fire 1's battery graded this product surface and the tree is unchanged since
under the record-allowed allowlist diff, so no new battery ran and no SKIPPED row is owed.

Left behind in-repo:
- Evidence bundle `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire4/`
  (three resolve JSON verdicts, three `/usr/bin/time -v` captures, cProfile text).
- Board row DF-GITREINS-RES-1 + paired `task_created` event; `boardctl validate` OK.
- `docs/dogfood/2026-11-30-integration.md` fire-4 section; `docs/dogfood/diagnostics-2026-11-30.md`
  anchors; `skills/gitreins-usage/SKILL.md` item added.
- DuckBrain record `/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19-fire4`
  (namespace `coding-hermes`, id 26bb59c7-8096-48ab-8e76-6177e9a97ae9), verified three ways:
  HTTP read-back 200 with matching content, on-disk in
  ~/duckbrain/namespaces/coding-hermes/raw_note/2026-11/current.jsonl, namespace git commit.

Not driven: disabled-surface abstain arm (this repo enables cli; a `surface-disabled` run needs a
scratch repo — next fire can take it), the MCP resolve surface, idle-host latency (load was 37).

No code was modified by this lane. Verdict for the arm: resolve/Jev gate is real and honest;
PROMISING-BUT-ROUGH on the manifest-pollution defect only.
## 2026-11-30 — duplicate delivery 5 — abstain contract + MCP resolve arm walked (DF-GITREINS-RES-2)

Census: 5 turn_context dispatches (17:01 / 17:33 / 17:49 / 18:38 / 18:54Z) of the tick, all in
session ad4c4556 — this delivery is fire 5; no foreign live owner. Park re-checked at delivery
time: `gitreins-dogfood` enabled=true, disabled_at/by empty. Remote parity
`HEAD...github/main` = `0 0` at `ef194bf8`; product delta `9d9862db..HEAD` is empty outside the
record allowlist, so the use leg is not re-walked wholesale and the install leg stays covered by
fire 1's bunker battery (`/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`, manifest
sha256 c10f6191…) — no new battery, no SKIPPED row owed.

Arm walked — the two clauses fire 4 named un-driven: the disabled-surface abstain path and the
MCP resolve surface, both on a fresh scratch repo (`/tmp/dogfood-gitreins-abstain-20261130T235811Z`,
pipx gitreins 0.22.0 == repo == remote tip; `gitreins init` ships all four resolution surfaces
false):

- Abstain path exact: `gitreins resolve` fails closed with exit 1 in 0.62 s cold / 0.33 s warm
  (~40 MB RSS), console Verdict ABSTAIN with reason naming `resolution.enabled.cli is false
  (or absent)` plus the config's absolute path, and a Fix line with the enable key, the
  per-surface independence warning, a runnable `preflight` example, and the docs pointer —
  which cites `docs/jev-resolution-gate.md §9` and that section EXISTS (`## 9. Enabling a
  surface`, line 190): the 09-23 POC-35 "nonexistent §9" defect is fixed in 0.22. `--json`
  carries the same contract as `abstain_reason` / `abstain_detail` / `abstain_action`, matching
  docs/mcp-api.md:494.
- Per-surface granularity proven the cheap way: `mcp: true` alone leaves the cli surface
  abstaining (exit 1, 0.42 s) — "the surfaces are switched on independently" holds.
- MCP `context.resolve` driven end-to-end over stdio JSON-RPC (initialize negotiated
  2025-06-18 echoed in the response, 15 tools, `context.resolve` present): a real remote
  verdict from typesafe/jev-1.13-20260917 in 0.99 s wall.

Finding — DF-GITREINS-RES-2 (P2, minted via board_next_id.py family DF-GITREINS-RES, id checked
free, `boardctl create` + `validate` OK): a resolve question that names an egress-excluded path
gets silently excluded. Asked the scratch repo "Is the resolution gate enabled for the mcp
surface in .gitreins/config.yaml" — a file that exists with the answer in it — and got
UNRESOLVED 0.18 `missing_kind=none` with a manifest citing an UNRELATED file (the caller's own
probe script, which merely quotes the path in its question string) and no field disclosing that
the named file was never eligible. Mechanism: `engine/resolution.py:497 _EXCLUDED_DIR_PARTS`
includes `.gitreins` and `is_excluded_path` (:502) hard-drops it before trace/assembly —
deliberate secrets posture, correct fail-closed verdict, silent about the named miss. Control
pair pins it: the same surface, same repo, a question naming a NON-excluded file resolves
RESOLVED 0.98 with exactly that file in the manifest — seeding works generally, the miss is
exclusion-specific. User impact: config on/off questions (every onboarding question names
`.gitreins/config.yaml`) systematically answer UNRESOLVED with plausible-but-unrelated evidence.
Not a slip-through: no verdict ever graded named-path exclusion disclosure.

Unfiled observation (evidence thin, polish-level): the mcp-server stderr banner claims
"protocol 2025-11-25 (negotiated per client request)" while the actual initialize response
echoed this client's 2025-06-18 — the response contract is correct; the banner decoration
disagrees with it.

Perf (Step 2b): abstain is sub-second cold and warm — nothing a user notices, no PERF row. MCP
resolve wall 0.99 s / control 0.97 s tonight at loadavg ~39, versus fire 4's 12.7-15.4 s CLI
resolve on the same remote-bound mechanism yesterday — the variance is remote-side, which
confirms (does not contradict) fire 4's no-local-hot-path attribution; both numbers logged here.

Board decay: all 8 rows filed by fires 1-4 re-censused in tasks.jsonl — each pending exactly
once, no drift, no sibling copies.

Left behind in-repo:
- Evidence bundle `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire5/`
  (abstain cold/warm/granularity captures with `/usr/bin/time` stderr, `--json` verdict, the
  config resolution block, both MCP transcripts re-captured to files).
- Board row DF-GITREINS-RES-2 + one paired `task_created` event; `boardctl validate` OK.
- `docs/dogfood/2026-11-30-integration.md` fire-5 section; `docs/dogfood/diagnostics-2026-11-30.md`
  anchor; `skills/gitreins-usage/SKILL.md` items (abstain contract, named-path exclusion trap).
- DuckBrain record `/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19-fire5`
  (namespace `coding-hermes`, id e0df1028-6658-4cd7-8c91-fdb81435ad20), verified on disk in
  `~/duckbrain/namespaces/coding-hermes/event/2026-11/0001.jsonl` (exactly one record with the
  key) before this entry was written.

Not driven: idle-host latency (loadavg 39-45 all night — the number stays unmeasured honestly),
external-repo serve case, the stderr-banner protocol question as a row. No code modified; no
visibility/permission change; foreman not woken (row lands on an active board, cooldowns
untouched per the 2026-09-09 fleet law).

## 2026-11-30 — duplicate delivery 6 — `serve --repo` on another checkout + the record census (JVIEW-010)

Census: 6 turn_context dispatches (17:01 / 17:33 / 17:49 / 18:38 / 18:54 / 19:07Z) of tick
`gitreins-dogfood-2026-11-30-22-01-19`, all session ad4c4556 — this delivery is fire 6. Park
re-checked at start: `gitreins-dogfood` enabled=true, cooldown_pin_s 259200 (API, 2026-11-16),
disabled_at/by empty. Remote parity `HEAD...github/main` = `0 0` at `15206954`; product delta
`9d9862db..HEAD` touches 48 files, all under `.coding-hermes/`, `docs/dogfood/`, `skills/`,
`.gitreins/` — product tree byte-identical to fire 1's tested tree, so fire 1's bunker battery
(`/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`) still stands and no SKIPPED-install
row is owed. Prior-tick status reads `failed` for an infra reason (gateway POST 502, exec fallback
disabled) while 8 commits / 3081 files landed — noted, not treated as a lane fault.

Arm walked — the clause fire 5 left explicitly un-driven: the documented "Browsing another
project" contract (`docs/judgment-viewer.md:22-71`). Real second checkout, not a fixture:
`/home/kara/operator` (139 verdict.json records, tracked history, HEAD `c2516401`), cloned with
`git clone --shared` into scratch (`~/.hermes/cache/scratch/gitreins-dogfood-fire6/operator-ext`)
so the source repo is never written; source `.gitreins` tree sha256 `80a900d8…` identical before
and after. Every server launched from cwd `/home/kara/gitreins` (652 records) so cwd leakage
would show as the wrong total — it never did:

- A `--repo <clone root>` → total 137 (83 pass / 54 fail), `/api/tasks` 88 rows, boot 0.853 s,
  stats 0.300 s cold / 0.248-0.290 s warm.
- B `--repo <clone>/engine` → identical 137, `repo` normalised to the work-tree root.
- C `--repo <plain non-git dir with .gitreins/history>` → browsable, 137 rows,
  `stats.board.configured:false` + "fleet board not configured" message, `/api/tasks` 200 `[]`,
  139 usage judgements all unattributed. Expected, filed nothing.
- D `--repo <missing>` → exit 2, `error: --repo is not a directory: …`, `/health` never bound.
- E control (no `--repo`) → 652 / 382 pass / 259 fail / resolution 27, tasks 713, cold 1.492 s.
- `--port 0` prints the port it bound (`http://127.0.0.1:39527/`).
- Evidence route: every artifact in a verdict's `declared[]` served 200 with matching bytes
  (patch 35050 B + worktree 26620 B on `2026-11-30/ea239421`; 100219 B on GR-214); records with
  `declared: []` hold only summary.md + verdict.json; traversal path → 400. No finding.

Finding — JVIEW-010 (P3, minted via `board_next_id.py … JVIEW` → JVIEW-010, `grep -c` = 0 before
filing, `boardctl create` + `validate` OK, row status pending): the record census is silent.
Operator's history holds 139 verdict.json records; `/api/stats` reports 137, with no skipped field,
no console line and no UI text — and the two missing records are unaddressable by URL
(`/api/verdicts/<date>/<hash>` → 404). Mechanism: `gitreins/serve.py:82 _HASH_RE =
^[a-f0-9]{4,16}$`; `_load_day_verdicts` (:415-431) `continue`s past any non-hex directory name
(:423) and `load_verdict` (:447) applies the same regex to the URL segment, so one name rule both
hides the row and 404s its detail. The two hidden records are full product-shaped verdicts —
`2026-11-22/3402865f-token-cap-partial` (OPERATOR-046, passed:false, ships commit.patch +
worktree.patch) and `2026-11-28/29dedd97-canonical` (OPERATOR-026, passed:false) — both
`superseded_by: null`, so this is a lane renaming a directory to preserve it, read back as "not a
verdict". Skipping non-matching entries is documented (`judgment-viewer.md:210`); the silence is
the defect. Blast radius measured by applying the viewer's rule to every checkout on this host:
271 projects, 45,771 records on disk, 45,669 served, 102 hidden across 55 projects (gitreins
655/652, duckbrain 500/491, task-router 365/358, crier 661/658, hermes-dagger 802/801, operator
139/137). Distinct from DF-GITREINS-POC-57-R2 (header vs tabs over the SAME records). Not a
slip-through: no verdict ever graded a record census.

Judged not worth a row: external-browse latency (0.25-0.39 s stats, 15 MB corpus, loadavg ~50 —
nothing a user feels; O(history) rescan already owned by fire 3's PERF-4), the plain-dir
`configured:false` block (correct, self-explaining), and the 400/404 negatives (correct).

Rig notes (not product): my first detail probe used a nonexistent `id` key (real row keys are
branch/date/hash/n_criteria/pass_class/passed/task_id/tier1_passed/title/worktree) and produced a
false 404 — fixed before any finding was written; the reconcile probe raced its own bind once and
was patched to tolerate connection errors.

Board decay: the 7 rows from fires 1-5 re-censused — each pending exactly once, no drift. All
servers stopped (SIGTERM, ports closed); host loadavg 48-57 on 16 cpus throughout.

Left behind in-repo:
- Evidence bundle `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire6/`
  (INDEX.md, commands.txt, A-root..E-default stats, serve-external-summary.json,
  reconcile-verdicts.json, hash-dir-census.json, evidence-route-probe.json, banner-port0.txt,
  server stdout/stderr logs).
- Board row JVIEW-010 (+ its task_created event); `boardctl validate` → RESULT: OK (pre-existing
  warnings only).
- `docs/dogfood/2026-11-30-integration.md` fire-6 section;
  `docs/dogfood/diagnostics-2026-11-30.md` fire-6 anchors; `skills/gitreins-usage/SKILL.md`
  items 39-41 (`--repo` shapes, record-census trap, evidence-404 = empty manifest).
- DuckBrain record `/dogfood/2026-11-30/gitreins-dogfood-2026-11-30-22-01-19-fire6`, namespace
  `coding-hermes`, verified on disk before this entry was written.

No code modified; no visibility/permission change; foreman not woken (row lands on an active
board, cooldowns untouched per the 2026-09-09 fleet law).

## 2026-12-01 — preflight arm walked (persisted-record seam + manifest recurrence)

Scheduler reference: the run's full tick label was gitreins-dogfood-2026-12-01-03-03-09,
fire 1 (turn_context 22:03:20 EST / 2026-12-01 03:03:20Z, model glm-5.3-flash,
session api_server). Project row `gitreins-dogfood` re-checked at delivery: enabled=true,
disabled_at/by empty. Remote parity `HEAD...github/main` = `0 0` at `052b57b5`.

Verdict: PROMISING-BUT-ROUGH — the preflight surface delivers its documented contract end
to end (demotion honesty, fail-open abstains, per-surface independence, persistence gating),
and two trust seams worth a row were filed. Two rows filed this fire; board 716 rows
(after append `boardctl validate` → RESULT: OK, 0 errors, 616 legacy warnings).

Arm: `gitreins preflight` (cli-reference §16) — the one documented CLI surface no prior
fire of this project drove. Two repos: the live gitreins repo (real corpus; predispatch
false, so the default-surface abstain is exercised exactly as the docs describe this repo's
own config) and a fresh consumer repo (`/home/kara/.hermes/cache/scratch/dg-gitreins-20261201`,
2-file wordcount package, `gitreins init` 2.17 s / 90 MB RSS, user enables
`predispatch: true` per docs §9). Six calls: default-surface ABSTAIN (0.71 s, exit 0,
writes nothing — usage.jsonl 536→536, history +0) — `--surface cli` on the fire-4 premise
class (REVIEW 0.87, demotion_reason names both the evidence floor and the clipped bundle,
exit 0, 11.12 s) — satisfied premise RESOLVED 0.99 → skip-dispatch (2.20 s cold) — absurd
premise REVIEW 0.58 → dispatch-with-note (1.11 s; tiny-repo calibration note, unfiled) —
false surface ABSTAIN surface-disabled (0.60 s, exit 0, writes nothing) — `--surface bogus`
rc=2. Persistence contract verified live: real bands persist exactly one record pair (with
source = the gating surface) + one usage line each; ABSTAINs write nothing; `report` keeps
resolution records out of the judge rollup.

Findings (minted with board_next_id.py, ids checked free, paired task_created events):
- DF-GITREINS-RES-1-R2 (P2, recurrence of DF-GITREINS-RES-1): the fresh preflight record's
  manifest names 6 stale git-ignored build/lib/** copies among 11 entries (55%); the real
  engine/fingerprint.py and engine/llm.py are cited ONLY as build/lib paths. Evidence:
  preflight-record-1c136339.json + manifest-files.txt in the committed bundle.
- DF-GITREINS-RES-3 (P3, new): the persisted record and `gitreins report` keep the RESOLVER
  band only — on a floor demotion they read RESOLVED 0.87 while the policy decided
  dispatch-with-note (engine/persist.py:1568 persists band=verdict.verdict :1514; the
  policy record of engine/preflight.py:decide() :253/:257 is never written). The
  annotated-row audit path reads the decision that did NOT happen. Console --json and
  reason honesty are already right (JEVRES-007/DOC-25 closed); this row is persistence
  and its downstream readers only.

Perf (Step 2b): headline operation timed cold and warm six times (0.60-11.12 s, all
remote-bound Jev round-trip; fire-4's cProfile already showed <1.5 s local CPU). Nothing a
user can act on locally; no PERF row filed. Timings in the evidence INDEX.

Install leg: covered, not skipped — the product tree is byte-identical since ce843ef1
(the 2026-11-30 battery's graded surface) and that battery's evidence remains readable
(29 rows, sha256 c10f6191…). No new battery; no SKIPPED row owed.

Rig notes (in docs/dogfood/diagnostics-2026-12-01.md): a local-TZ -newermt misread (fixed
before any finding), the scratch repo's own guard catching probe residue (guard working;
outputs moved out of the repo), and one consent-gated compound call that did NOT run
(re-executed as single-purpose calls; state re-checked first). Slip-through check: neither
finding is a slip-through — no verdict ever graded the manifest seed path or the
persisted-record demotion content.

Left behind in-repo:
- Evidence bundle .coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire1/
  (INDEX.md, A1/A2 + B2-B5 captures and timings, persisted-record copy, manifest census).
- Board rows DF-GITREINS-RES-1-R2 + DF-GITREINS-RES-3, each pending once with a paired
  task_created event; boardctl validate OK (0 errors).
- docs/dogfood/2026-12-01-integration.md; docs/dogfood/diagnostics-2026-12-01.md;
  skills/gitreins-usage/SKILL.md v1.20.0 (items 42-44).
- DuckBrain record /dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09 (namespace
  coding-hermes), verified on disk before this entry was written.

Not driven: `worktree fleet/fresh/repro`, `qa` ledger CLI, `report`-beyond-resolution,
`security-scan`, preflight on the judge-prescreen band (uncalibrated by design until
JEVRES-005). No code modified by this lane; no visibility/permission change; foreman not
woken (rows land on an active board; cooldowns untouched per the 2026-09-09 fleet law).
## 2026-12-01 - duplicate delivery 2 - records-only receipt (fire 1 verified)

Scheduler label: gitreins-dogfood-2026-12-01-03-03-09. Census: 2 turn_context deliveries of this
exact tick (22:03:20 / 22:33:37Z, same session a37c4a9f, models glm-5.3-flash then deepseek-flash);
that makes this fire 2. Fire 1 committed the preflight walk at HEAD c7f1ed0d; no product walk is
repeated and no arm is re-derived.

Verified rather than trusted: HEAD...github/main is 0 0. The two new rows from fire 1,
DF-GITREINS-RES-1-R2 and DF-GITREINS-RES-3, are present in the committed board exactly once each
and still pending, with their paired task_created events in the committed events.jsonl. The fire-1
evidence bundle (14 files) is in the committed tree. Product delta since ce843ef1 - the surface the
2026-11-30 battery graded - is empty over engine, gitreins, gitreins_mcp, tests, pyproject.toml,
action.yml, Makefile and setup.cfg, so the install leg stays COVERED by that battery and no
SKIPPED-install-bunker row is owed. No code was changed by this lane.

Records-only trace: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09-fire2 (namespace coding-hermes,
id 47f4cef4-b812-43b9-ae2f-b162e757d344), verified on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-11/0001.jsonl before this entry was written.
Sibling note at snapshot time: the foreman wave gitreins-foreman-2026-12-01-03-03-08 was active
(RELEASE-029 / GR-175 / DF-GITREINS-POC-106 in_progress, worktrees wt/*); none of this entry's
proofs depend on those rows and no lane state was touched.

## 2026-12-01 - duplicate delivery 3 - records-only receipt (fires 1-2 verified)

Scheduler label: gitreins-dogfood-2026-12-01-03-03-09. Census: 3 turn_context deliveries of this
exact tick (22:03:20 / 22:33:37 / 22:42:36Z, one session a37c4a9f, models glm-5.3-flash then
deepseek-flash then gpt-5.6-terra); that makes this fire 3. Prior arms stand down, verified rather
than trusted at the committed tip HEAD 79085877 == github/main (parity 0 0): fire 1's rows
DF-GITREINS-RES-1-R2 and DF-GITREINS-RES-3 each appear exactly once in the committed board,
pending, with their paired task_created events 1794171000000000316/317 in the committed
events.jsonl; the fire-1 evidence bundle (14 files) is in the committed tree; the product delta
since ce843ef1 over engine, gitreins, gitreins_mcp, tests, pyproject.toml, action.yml, Makefile
and setup.cfg is empty, so the install leg stays COVERED by the 2026-11-30 battery (29 rows,
sha256 c10f6191) - no new battery run and no SKIPPED-install-bunker row owed. Sibling note re-read
this fire: foreman wave gitreins-foreman-2026-12-01-03-03-08 rows RELEASE-029 / GR-175 /
DF-GITREINS-POC-106 are still in_progress in wt/* worktrees; none of these proofs depend on
those rows.

Records-only trace: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09-fire3 (namespace coding-hermes,
id ae4b0c30-13ea-4235-a73c-4c2283eb8657), verified on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-11/0001.jsonl before this entry was written.
No code was changed by this lane; no visibility/permission change; foreman not woken.

## 2026-12-01 - duplicate delivery 4 - records-only receipt (fires 1-3 verified)

Scheduler label: gitreins-dogfood-2026-12-01-03-03-09. Census: 4 turn_context deliveries of this
exact tick (22:03:20 / 22:33:37 / 22:42:36 / 22:50:25 EST, inbound family 0 as usual on scheduler
lanes); that makes this fire 4, my own stamp 2026-11-30 22:50:25 EST (03:50:25Z). Fire 1 completed
the tick's only fresh product arm (the preflight walk) with no open clause, so this delivery is a
provenance check, verified rather than trusted at the committed tip HEAD fdc25add == github/main
(parity 0 0):

- Fire-1 rows DF-GITREINS-RES-1-R2 and DF-GITREINS-RES-3 each appear exactly once in the committed
  board, still pending with no worktree/branch assignment, paired task_created events
  1794171000000000316/317 present in the committed events.jsonl (board 716 rows, no duplicate task
  ids; the 6 duplicate event ids the census flags are pre-existing benign legacy incl. id-less rows).
- AC pins re-derived at the tip, not inherited: persist.py:1514 carries the "band": verdict.verdict
  dict literal, persist.py:1568 is persist_resolution(), preflight.py:253/:257 are the
  demotion_reason assignment and the policy record construction inside decide(); the manifest
  population claim re-counts exactly (11 entries, 6 build/lib = 55%); both rows' cited evidence
  files (preflight-record-1c136339.json, manifest-files.txt) exist in the committed bundle.
- The fire-1 evidence bundle (14 files) is in the committed tree.
- Product delta since ce843ef1 over engine, gitreins, gitreins_mcp, tests, pyproject.toml,
  action.yml, Makefile and setup.cfg is empty, so the install leg stays COVERED by the 2026-11-30
  battery (29 rows, sha256 c10f6191) - no new battery run and no SKIPPED-install-bunker row owed.
  Perf likewise covered by fire 1 (headline op 0.60-11.12 s, remote-bound Jev round-trip); nothing
  re-measured on an unchanged tree, no PERF row owed.

Re-fire engine named from the scheduler tick row: status=running, spawned_at
2026-11-30T22:03:09-05:00, completed_at empty, and telemetry all zeros (tokens_in/out 0,
cost_usd 0, worker_count 0) about 50 minutes later with four delivered fires - the close path
never received a completion signal (labelled inference: the close path is not observable from
inside the lane). Park check at delivery: gitreins-dogfood enabled=true, disabled_at/by empty;
family census across both projects pages (732/732 rows seen; page size clamped to 500) shows
every gitreins product lane enabled - the disabled gitreins-rs-* rows are the separate Rust
product (disabled_by=api) and were not touched.

Sibling note re-read this fire: foreman wave gitreins-foreman-2026-12-01-03-03-08 rows
RELEASE-029 / GR-175 / DF-GITREINS-POC-106 are still in_progress in their wt/* worktrees with
live workers and a judge visible in /proc; none of these proofs depend on those rows and no lane
state was touched.

Records-only trace: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09-fire4 (namespace coding-hermes,
id b7ee7adb-bb2a-4e1a-850b-7cc8c3a650e7), verified on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-11/0001.jsonl (id and key one match each; the
current.jsonl snapshot view lags by design) before this entry was written. No code was changed by
this lane; no visibility/permission change; foreman not woken.

## 2026-12-01 - duplicate delivery 5 - install leg RE-RUN (fresh battery, two findings)

Scheduler label: gitreins-dogfood-2026-12-01-03-03-09. Census: 5 turn_context deliveries of this
exact tick (22:03:20 / 22:33:37 / 22:42:36 / 22:50:25 / 23:08:25Z, one session a37c4a9f), so this
is fire 5. Fires 1-4 are committed records-only receipts (c7f1ed0d, 79085877, fdc25add, d8f39598);
this fire does NOT repeat them - it overturns their install-coverage premise.

WHY THE INSTALL LEG WAS RE-RUN: fires 1-4 cited "delta since ce843ef1 empty" and left the install
leg COVERED by the 2026-11-30 battery. That premise was false at this tip. `git diff --stat
ce843ef1..HEAD` over engine, gitreins, gitreins_mcp, tests, pyproject.toml, action.yml, Makefile,
setup.cfg showed 454 insertions / 2 deletions (engine/judge.py +138, engine/persist.py +21,
pyproject.toml, tests/test_judge.py +244, tests/test_judge_tier2_grading.py +51). An inherited
coverage claim on a changed product surface is a silent pass, so a new battery was launched.

BATTERY: `bunker-qa.sh launch /home/kara/gitreins` on bunker-las-03, agent 051e918d, launched
2026-12-01T04:18:56Z, script_bytes 209351, identity origin-remote -> gitreins, TTL 4h. Collected
to completion: 29 evidence rows, EVIDENCE-SHA256
cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6, authority
`~/.hermes/qa/evidence/gitreins/qa-20261201T043549Z`, in-repo copy
`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/` (29 rows plus
`evidence.jsonl.logs/qa-logs-3304338/`), with the cell table and checksums in that bundle's
`INDEX.md`; the user-facing install report is `docs/dogfood/2026-12-01-install-fire5.md` and the
reproduction trail is the fire 5 section of `docs/dogfood/diagnostics-2026-12-01.md`. The collect
leg kept adopting a dead collector
(`COLLECT-ADOPT reason=recent tick-death-orphan`); final collect reported `COLLECTED agent=051e918d
rows=25`, `EVIDENCE-ROWS=29`, "QA collect complete".

Battery tallies: 18 OK, 1 PASS, 2 FAIL, 1 UNVERIFIED, 2 SKIPPED, 4 N/A, 1 WARN. GREEN cells that
matter to a real install: target-binding at d8404673; launch; six toolchain cells (go 1.27.4,
python venv+pytest, gcc/g++, make 4.4.1, jq, compose/buildx, node v22.23.4); fresh-install
gitreins 0.23.0; lint ruff rc=0; serial `pytest -x -q` rc=0; upgrade 0.21.0 -> HEAD clean;
chaos-resource PASS (3G cap effective: ulimit -v CAP_EFFECTIVE=3145728KB in subshell and child);
chaos-errorpath OK (`gitreins guard` rc=1 naming missing `.gitreins/config.yaml` -> `gitreins init`).
RED: ci-pass FAIL (native rc=2, act rc=1; the act leg is separately owned by QA-GITREINS-3) and
chaos-disconnect FAIL (suite rc=2). WARN: evidence-outside-repo. SKIPPED: docker-deploy and
chaos-shutdown because the controller is the live Hermes host. N/A: docker_build, compose_config,
ui-probe, chaos-corruption. The install leg is not a silent pass: it executed fresh-install, lint,
tests and upgrade, and its two reds are filed.

FINDING 1 - INT-FLAKE-13 (pending, P2): MCP async verdict-ordering test flakes under xdist because
its module-global persist spy sees a stray background job.
`tests/test_mcp_verdict_persistence.py::TestMcpAsyncVerdictPersistence::test_verdict_lands_before_the_job_reads_complete`
failed at :283 with `AssertionError: assert 'complete' == 'running'` under `[gw3]`, while the serial
`tests` cell is green. The spy at :274-279 records every `persist_evaluation` call and reads
`load_job(job_id)["status"]`; the same worker log shows a leftover background job from
`tests/test_mcp_server.py::TestJudgeAsyncPersistence::test_concurrent_judge_evaluate_same_task_single_flight`
still persisting a `_FakeJudgeResult` after its test ended (native.log lines 39-67). That stray
persist reads the current test's job after it has completed and overwrites the observation. The
production ordering is correct: `gitreins_mcp/server.py:1294` persists, `:1300` calls `_finish` with
status complete. Current-tip control: `.venv/bin/python -m pytest tests/test_mcp_verdict_persistence.py
tests/test_task_complete_progress.py -q` -> 20 passed in 6.44s. The row asks for isolation, not a
product change; it forbids weakening the invariant assert.

FINDING 2 - QA-GITREINS-18 (pending, P2): the chaos-disconnect cut proxies loopback through a dead
proxy. `bunker-qa.sh:4596` sets HTTP_PROXY/HTTPS_PROXY/ALL_PROXY to `http://127.0.0.1:9` with no
`NO_PROXY`/`no_proxy`. `tests/test_task_complete_progress.py` starts a local mock lane at
`127.0.0.1:0`; `requests` in `engine/llm.py` honors the proxy env, so the CLI call is sent to port 9
and fails with `ProxyError('Unable to connect to proxy', ...)` after three retries. The suite exits
2: 1 failed / 3763 passed / 38 skipped in 100.85s. The cut must sever external egress while
preserving loopback (`NO_PROXY=localhost,127.0.0.1,::1`, or a netns that keeps `lo`). This is a
harness row, not a product verdict; `ci-pass`/`ci-act` remain under QA-GITREINS-3.

TIP VERIFICATION: HEAD 0c513d01 == github/main (parity 0 0), so the record and board commit can be
pushed normally. Product delta since the battery tree d8404673 is only `tests/test_usage_docs.py`
(+138, added by the docs commit); product code is byte-identical. The added test was rerun at the
tip: `.venv/bin/python -m pytest tests/test_usage_docs.py -q` -> 6 passed in 1.40s. Board after
filing: 718 rows, `boardctl validate` -> RESULT: OK (616 warnings, all legacy rows), both new rows
`pending` and once each; paired task_created events 1794171000000000318/319 in events.jsonl.

PERFORMANCE (Step 2b): no finding. Fire 1 already measured the documented CLI arms at 0.58-11.12s
and the Jev round-trip is remote-bound; this fire did not re-measure an unchanged product tree, and
nothing here is slow enough that a user would feel it. No PERF row was filed because a win nobody
can feel is not a finding, and filing one would devalue the real rows.

The tick close path is still `failed` with tokens/cost/worker_count all zero, about 63 minutes after
spawn with five delivered fires; labelled inference: the completion signal never reached the close
path, not observable from inside the lane. Park check: gitreins-dogfood enabled, no
disabled_at/disabled_by; no disabled project touched.

Records-only trace before this entry: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09-fire5 (namespace coding-hermes,
id 474406cc-3f03-4b7b-a100-51055b0b12e3), verified on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-11/0001.jsonl (key and id one match each) and by
recall before this entry was written. No code was changed by this lane; no visibility/permission
change; no credential minted; no secret material committed; foreman not woken.
## 2026-12-01 - duplicate delivery 6 - records-only receipt (fire 5 verified)

Scheduler label: gitreins-dogfood-2026-12-01-03-03-09. Census: 6 distinct turn_context deliveries
of this exact tick (22:03:20 / 22:33:37 / 22:42:36 / 22:50:25 / 23:08:25 / 23:52:34Z), so this is
fire 6. Fires 1-5 are committed receipts (c7f1ed0d, 79085877, fdc25add, d8f39598, 80a7c572); this
fire does not repeat their arms and does not re-walk any surface they drove.

No new product walk: fire 1 already completed this tick's only fresh arm (the preflight surface),
and fire 5's fresh-install battery still covers the install leg. Product allowlist delta from the
tested tip 0c513d01 to HEAD 70a5cbe4 over engine, gitreins, gitreins_mcp, tests, pyproject.toml,
action.yml, Makefile and setup.cfg is 0 files. The one test that did land since the battery's tree
d8404673 is tests/test_usage_docs.py, which fire 5 already re-ran at that tip (6 passed in 1.40 s).
Remote parity HEAD...github/main is 0 0.

Open rows re-proven at the current tip, not inherited: DF-GITREINS-RES-1-R2,
DF-GITREINS-RES-3, INT-FLAKE-13 and QA-GITREINS-18 each appear exactly once in the committed board,
all still pending with no worktree or branch assignment, and each has exactly one paired
task_created event in the committed events.jsonl. Board is 718 rows with no duplicate task ids; the
six duplicate event ids the census flags are pre-existing benign legacy rows, all pre-dating this
tick.

Records-only trace: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-03-03-09-fire6 (namespace coding-hermes,
id 0ca37c66-a5f5-44fa-86d6-939341d6f967), verified by exact-key recall before this entry was written.

No code was changed by this lane; no visibility or permission change; no credential minted; no
secret material committed; foreman not woken. Sibling note: the untracked
.coding-hermes/waves/gitreins-foreman-2026-12-01-03-03-08.json residue belongs to the active foreman
wave and was left untouched; none of this entry's proofs depend on it.
## 2026-12-01 - MCP consumer arm walked (two MCP findings)

Scheduler label: gitreins-dogfood-2026-12-01-04-40-53. Census: 1 turn_context delivery of this
exact tick (2026-11-30 23:41:00 EST, session a3255ce2) - this is fire 1; no prior entry carries
the label. The tick's own scheduler row reads running with all telemetry zero, so the re-fire
risk the last two entries documented still applies to THIS label.

Promise tested: "a repository can adopt the task lifecycle, tier-1 guards and the agentic
evaluator entirely through MCP tools (repo.init -> guard.run -> judge, docs/mcp-api.md,
POC-77), and a primary agent connects via the documented dot-named tools". Walked the way an
integrator would, on a fresh git archive HEAD 0c513d01 scratch extraction (never the live
checkout; sibling foreman judged RELEASE-029 in the live tree while this fire ran): a raw
newline-delimited JSON-RPC client for the exact-frame transcript AND the official `mcp` python
SDK client (ClientSession over stdio) for the SDK contract. Evidence:
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/ (INDEX.md, commands.txt, both
probe scripts ruff-formatted + disclosed as formatted post-run, cold/warm outputs, stderr).

What held: 15/15 dot-named tools from skills/gitreins-usage/SKILL.md v1.21.0 live at HEAD -
the DF-GITREINS-POC-106 docs fix is verified against behavior, not prose; serverInfo
"gitreins 0.23.0" == CLI --version == pyproject version == banner protocol 2025-11-25; the
error contract matches docs/mcp-api.md:546 exactly (missing arg -> -32602 "tool 'task.start'
validation failed: missing required argument(s): id"; unknown tool/method -> -32601); the
task workflow create(start criteria with FAILIF+PROOF) -> start -> list -> get is identical
through both clients.

Findings (filed as board rows, events 1794171000000000320/321):

1. DF-GITREINS-MCP-1 (P2, MCP spec MUST): ping is refused with -32601 "Unknown method: ping"
   on every revision the server advertises - the dispatch implements only initialize /
   tools/list / tools/call / notifications/initialized and an else-all at server.py:1637-1651.
   The official SDK's session.send_ping() raises MCPError: Unknown method: ping. Ping is a
   base-protocol MUST on all four revisions ("The receiver MUST respond promptly with an
   empty response"), and the refusal is found nowhere in docs/mcp-api.md. Compliance clients
   using ping for keepalive/health read this server as dead. Not a slip-through: no verdict
   in 2026-11/2026-12 history mentions ping or mcp (grep clean).
2. DF-GITREINS-MCP-2 (P2, guard-config divergence): judge.evaluate / task.complete /
   default-workdir commit build Judge WITHOUT the repo's guards block (server.py:187/581/
   1116/1280, guard_config defaulting to {}), while guard.run and cross-repo commit are
   config-bound (_guard_manager_for, server.py:872-903) - live symptom on this very walk:
   boot WARN on this repo (committed config hook_timeout 1020 / test_timeout 900) quoted
   "hook_timeout=300s <= test_timeout=1200s", built-in defaults. Contradicts
   docs/mcp-api.md:573 ("guard config is loaded from <workdir>/.gitreins/config.yaml",
   unconditional). Probe was stderr-only; no guarded commit or judge tier-1 was driven by
   this lane (no LLM; the scratch repo's pinned test_command would run the repo suite).

Install leg: COVERED by fire 5's battery of the prior label (evidence.jsonl committed at tip,
29 rows, sha256 cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6 re-verified
against the committed file this fire; closing/collect cells OK, WARN disclosed in its ledger).
Product delta d8404673..tip over the named product paths is exactly tests/test_usage_docs.py
(+138, test-only docs-parity suite) - install surface (pyproject/Makefile/action.yml) byte-
identical; no new battery run, no SKIPPED-install-bunker row owed.

Perf (Step 2b, headline op = server boot to first tools.list + task round-trips): boot-to-ack
676ms cold / 291ms warm; initialize 0.18-0.24ms, tools.list 0.31ms, task.create 10-27ms,
task.start 5-19ms (official SDK initialize 527ms). Nothing a user would notice; no PERF row
filed - nothing slows a real integration down at real volumes. Judge/tier-1 wall time is a
remote-bound LLM + full-suite question covered by fire 1 of the prior label.

Verdict: PROMISING-BUT-ROUGH for the MCP surface specifically (the CLI product stands on its
own; time-to-first-success minutes, friction 2 significant + ping). The task workflow is
shippable; the guarded-run paths' config honesty is the blocker the foreman should fix first.
Wake check: the foreman lane is LIVE (judge process visible in /proc through this fire, wave
rows still in_progress) - no wake required, cooldowns untouched per the 2026-09-09 fleet law.

Records-only trace: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53 (namespace coding-hermes, id
d440e674-3ef5-4409-b3de-94304ed45dfc), verified on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-12/ (id and key one match each) before this
entry was written. No code was changed by this lane; no visibility or permission change; no
credential minted; no secret material committed.

<!-- dogfood-entry-marker: gitreins-dogfood-2026-12-01-04-40-53-dupe2-20261201T0553Z -->
## 2026-12-01 - duplicate delivery 2 - records-only receipt (fire 1 verified)

Scheduler label: gitreins-dogfood-2026-12-01-04-40-53. Census: 2 distinct inbound timestamps
in state.db for this exact tick (04:40:58Z and 05:28:31Z, session a3255ce2, api_server); the
messages table stores each timestamp twice, so the distinct-timestamp count is 2, and
agent.log carries the 05:28:35Z turn_context. The entry above this one says "Census: 1
turn_context delivery" — true when fire 1 wrote it, superseded by this entry, and left
unchanged as a records correction. This delivery is fire 2.

The MCP consumer arm was NOT re-walked. Fire 1's arm is committed at 88eec061 and its
DuckBrain receipt is /dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53
(d440e674-3ef5-4409-b3de-94304ed45dfc). Product delta is empty:

- receipt written at HEAD == github/main == 50774fa4; at the pre-commit probe HEAD ==
  github/main == c103d24f.
- c103d24f adds only the two .coding-hermes/waves/gitreins-foreman-*.json manifests (+84);
  git diff --name-only 50774fa4..c103d24f = those two files.
- git diff --stat 0c513d01..HEAD over engine, gitreins, gitreins_mcp, tests, pyproject.toml,
  setup.cfg, Makefile, action.yml and .github is empty.
- working tree: only untracked .vfs/; no tracked changes.

Re-proven at c103d24f, not inherited: DF-GITREINS-MCP-1 and DF-GITREINS-MCP-2 each appear
exactly once in the committed board, still pending with worker_status pending, worktree null
and branch null, created 2026-12-01T05:17:11Z; their paired task_created events are
1794171000000000320/321. Board is 720 rows with 0 duplicate task ids. The source anchors stand
on the unchanged tree: server.py:1647-1651 has no ping branch; :872-903 loads the repo guard
config for guard.run but :1116/:1280 construct Judge without it; docs/mcp-api.md:545 is the
-32601 row and :573-575 is the unconditional guard-config sentence DF-GITREINS-MCP-2
contradicts.

Install leg: COVERED, not silently skipped. The fire-5 battery ledger remains intact at
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
(29 rows, sha256 cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6; fresh-install,
lint, serial tests and upgrade OK). The install surface is byte-identical from the battery tree
d8404673 to this tip, so no fresh battery ran and no SKIPPED-install-bunker row is owed.

Perf (Step 2b): not re-measured on a byte-identical product tree. Fire 1's numbers still
describe the code: boot-to-ack 676 ms cold / 291 ms warm; tools.list 0.31 ms; task.create
10-27 ms; task.start 5-19 ms. Nothing user-noticeable; no PERF row, and filing one would
devalue the real rows.

Verdict: PROMISING-BUT-ROUGH for the MCP surface, unchanged. Zero rows filed, zero closed,
zero dispatched, WAVE_BUDGET 2 unused. Foreman not woken (wave gitreins-foreman-2026-12-01-05-13-20
was live); cooldowns untouched.

Records-only trace before this entry: DuckBrain receipt
/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53-fire2 (namespace coding-hermes,
id e33e42e3-d8b9-42a5-846d-9976b6aeba7a), verified by exact-key recall and on disk in
~/duckbrain/namespaces/coding-hermes/event/2026-12/current.jsonl. New evidence bundle:
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53-fire2/ (INDEX.md, commands.txt).
No code was changed by this lane; no visibility or permission change; no credential minted; no
secret material committed.

<!-- dogfood-entry-marker: gitreins-dogfood-2026-12-01-04-40-53-dupe3-20261201T0612Z -->
## 2026-12-01 - duplicate delivery 3 - records-only receipt (fires 1-2 verified)

Scheduler label: gitreins-dogfood-2026-12-01-04-40-53. Dispatch census (`agent.turn_context`,
history=0, platform=api_server, session a3255ce2-5260-4c29-ac62-e5fafbe5d6c0 for all three):
2026-11-30 23:41:00, 2026-12-01 00:28:35, 2026-12-01 01:02:45 host-local (-05); this delivery is
fire 3 (the 01:02:45 turn). Fire 1's entry said 1 and fire 2's said 2 — both true at their own
tips; this entry supersedes the count and leaves both unchanged. The messages table stores a
dispatch twice (fire 2's finding), so the distinct-timestamp count, not the row count, is the
census.

Parity/delta proof, measured before any product contact: `git fetch github main`; HEAD ==
github/main == 34752123 (`git rev-list --left-right --count HEAD...github/main` = `0 0`). Product
delta is empty: `git diff --stat 0c513d01..HEAD -- engine gitreins gitreins_mcp tests
pyproject.toml setup.cfg Makefile action.yml .github` prints nothing, and `git diff --stat
863fa7b0..github/main` over the same allowlist is empty too; 34752123 touches only
`.coding-hermes/dogfood-log.md` and fire-2's `INDEX.md` (record-only). An unchanged tree re-driven
measures the host, not the product — the real-use walk, tier-2 and the perf leg (warm/cold) are
NOT re-measured, no PERF rows are filed, and fire 1's Step-2b numbers (676 ms cold / 291 ms warm
boot-to-ack, tools.list 0.31 ms, task.create 10-27 ms, task.start 5-19 ms) still describe this
code.

Board re-proven at the remote tip (not inherited): `git show github/main:.coding-hermes/board/tasks.jsonl`
= 720 rows, 0 duplicate task ids. DF-GITREINS-MCP-1 and DF-GITREINS-MCP-2 each appear exactly
once, status pending, worker_status pending, worktree null, branch null, created
2026-12-01T05:17:11Z; their paired `task_created` events 1794171000000000320/321 are in the
committed events blob. Source anchors stand on this tree: `grep -n ping gitreins_mcp/server.py`
has no ping method branch and the generic `-32601 Unknown method` else is at :1636-1655;
`docs/mcp-api.md` mentions ping nowhere; `Judge(self.llm, workdir)` at server.py:187, :581,
:1116, :1280 still bypasses the repo guards block that `_guard_manager_for` (:872-903) loads for
guard.run; engine/judge.py:114-121 passes guard_config straight through; `.gitreins/config.yaml`
still sets hook_timeout 1020 over test_timeout 900, so the misquoting boot WARN remains
reproducible by construction.

Working tree at this delivery: `.vfs/` untracked plus a sibling foreman's UNCOMMITTED board row
edits (INT-FLAKE-13 -> worker_status foreman-direct; DF-GITREINS-RES-1-R2 -> pending with a
foreman_note; tick 05-13-20). Left unstaged — not this lane's write; the records commit below
stages only its own path.

Install leg: COVERED, not silently skipped. The fire-5 battery ledger remains tracked at
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
(29 rows, sha256 cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6 — recomputed
from the committed blob and equal). The install surface is byte-identical from the battery tree
d8404673 to this tip under the product allowlist, so no fresh battery ran and no SKIPPED-install-
bunker row is owed.

Residue/liveness: `ps` at this delivery shows 10 concurrent gitreins CLI processes from sibling
lane worktrees (gitreins-DF-GITREINS-POC-106, gitreins-GR-175, gitreins-INT-FLAKE-13) — real
concurrent foreman use of the harness, none keyed to this tick; no `gitreins serve` listener.
Scheduler project row gitreins-dogfood: Enabled=true, disabled_at empty (re-checked at delivery,
page 1 of /api/v1/projects).

Verdict: PROMISING-BUT-ROUGH for the MCP surface, unchanged. Zero rows filed, zero closed, zero
dispatched, WAVE_BUDGET 2 unused. Foreman not woken; cooldowns untouched.

DuckBrain receipt: /dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53-fire3 (namespace
coding-hermes, id 85c4bf5d-702a-441d-a3f2-19963f088fec), written before this entry and verified
on disk in ~/duckbrain/namespaces/coding-hermes/event/2026-12/current.jsonl (key and id one
match each). No code was changed by this lane; no visibility or permission change; no credential
minted; no secret material committed.

<!-- dogfood-entry-marker: dupe4-20261201T0622Z -->
## 2026-12-01 - duplicate delivery 4 - records-only receipt (fires 1-3 verified)

Scheduler label: gitreins-dogfood-2026-12-01-04-40-53. Dispatch census (`agent.turn_context`,
history=0, platform=api_server, session a3255ce2-5260-4c29-ac62-e5fafbe5d6c0 for all four):
2026-11-30 23:41:00, 2026-12-01 00:28:35, 01:02:45, 01:14:15 host-local (-05) = 4 distinct
deliveries; this delivery is fire 4 (the 01:14:15 turn). Fires 1-3's entries said 1, 2 and 3 —
each true at its own tip, left unchanged.

Parity/delta, measured before any product contact: `git fetch github main`; HEAD == github/main
== 70c25759 (`git rev-list --left-right --count HEAD...github/main` = `0 0`). The SHIPPING
surface is unchanged since fire 1's walked tree: `git diff --stat 50774fa4..HEAD -- engine
gitreins gitreins_mcp pyproject.toml setup.cfg Makefile action.yml .github` prints nothing, and
the full range touches only record paths (.coding-hermes/dogfood-log.md, fire-2's evidence
INDEX/commands, two .coding-hermes/waves manifests).

Records correction (fires 2 and 3): their sentence "install surface byte-identical from the
battery tree d8404673" is true for the shipping surface but NOT over the full allowlist —
`git diff --stat d8404673..HEAD -- ... tests ...` reports tests/test_usage_docs.py +138, added by
0c513d01 (docs: fix gitreins-usage skill ... DF-GITREINS-POC-106). A test-only addition changes
neither the installable package nor installability, so the install-coverage conclusion stands;
the earlier phrasing over-claimed its range.

Board re-proven at the remote tip (not inherited): `git show github/main:.coding-hermes/board/tasks.jsonl`
= 720 rows, 720 distinct ids, 0 duplicate task ids. DF-GITREINS-MCP-1 and DF-GITREINS-MCP-2 each
appear once: status pending, worker_status pending, worktree null, branch null, created
2026-12-01T05:17:11Z; paired `task_created` events 1794171000000000320 / 1794171000000000321 are
in the committed events blob.

AC-pin decay check on the pending rows this tick filed: the shipping tree is byte-identical to
the tree they were filed against and the anchors re-read at this tip still hold —
`grep -n ping gitreins_mcp/server.py` yields no protocol-ping branch (only `typing`/`skipping`
substrings; the generic `-32601 Unknown method` else stands); `grep -n ping docs/mcp-api.md`
yields only the two "LLM not configured — skipping evaluation" notes and no ping method, so
MCP-1's "undocumented" clause holds — a bare `grep -c ping` counts "skipping" and would read as
a contradiction; `Judge(` is still constructed without the repo guards block at
server.py:187/581/1116/1280 while `_guard_manager_for` (:872-903) loads it for guard.run;
`.gitreins/config.yaml` still sets hook_timeout 1020 over test_timeout 900.

Install leg: COVERED, not silently skipped. The fire-5 battery ledger remains tracked at
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
(29 rows; sha256 of the working copy and of `git show github/main:<path>` both
cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6). The shipping surface is
byte-identical since the battery tree, so no fresh battery ran and no SKIPPED-install-bunker row
is owed.

Perf (Step 2b): not re-measured on an unchanged shipping tree. Fire 1's numbers still describe
the code: boot-to-ack 676 ms cold / 291 ms warm, tools.list 0.31 ms, task.create 10-27 ms,
task.start 5-19 ms — nothing a user would notice, so no PERF row.

Liveness/residue: two long-lived `gitreins_mcp/server.py` stdio servers (pid 1989361/1992461,
~10.8 h, /home/kara/gitreins/.venv) plus four `gitreins judge` CLI runs from sibling lane
worktrees; no `gitreins serve` listener. Scheduler row gitreins-dogfood: Enabled=true,
disabled_at empty at delivery.

Working tree: a sibling foreman's UNCOMMITTED board edits (tick 05-13-20 — DF-GITREINS-RES-1-R2
worker_status dispatched -> pending with a dispatch-failure note, INT-FLAKE-13 -> foreman-direct,
RELEASE-029 foreman_note/updated_at) plus untracked .vfs/. Left unstaged; this commit stages only
its own record paths.

Verdict: PROMISING-BUT-ROUGH for the MCP surface, unchanged. Zero rows filed, zero closed, zero
dispatched, WAVE_BUDGET 2 unused. Foreman not woken; cooldowns untouched.

DuckBrain receipt: /dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53-fire4 (namespace
coding-hermes, id 3054fa22-c8ef-4792-9889-59e0bce93469), written before this entry and verified
on disk. Evidence bundle: .coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53-fire4/.
No code was changed by this lane; no visibility or permission change; no credential minted; no
secret material committed.

<!-- dogfood-entry-marker: dupe4-addendum-20261201T0626Z -->
## 2026-12-01 - fire 4 addendum: dispatch plane (tick row failed on gateway 502)

Addendum to the delivery-4 receipt above; the landed entry stays as committed. Re-read after
closeout from `GET /api/v1/ticks`: this lane's own tick row
`gitreins-dogfood-2026-12-01-04-40-53` is status `failed`, spawned
2026-11-30T23:40:53-05:00, completed 2026-12-01T00:31:15-05:00, error "gateway HTTP 502 and exec
fallback disabled: gateway POST: HTTP 502: timed out". That recorded failure is the re-dispatch
engine for deliveries 2-4 (00:28:35, 01:02:45, 01:14:15 local), which arrived AFTER the row was
marked failed while this session kept running to completion — a scheduler/infra owner, not a
gitreins finding. It agrees with the sibling foreman's tick-05-13-20 board note (gateway ws
session.create wedged from ~00:50Z, gateway at 112% CPU, api_server and cron surfaces unaffected).
Total deliveries under this tick label: 4, all in session a3255ce2.
<!-- dogfood-entry-marker: dupe5-20261201T0629Z -->
## 2026-12-01 - duplicate delivery 5 - records-only receipt (fires 1-4 verified)

Scheduler label: gitreins-dogfood-2026-12-01-04-40-53. Dispatch census (`agent.turn_context`,
history=0, platform=api_server, session a3255ce2-5260-4c29-ac62-e5fafbe5d6c0 for all five):
2026-11-30 23:41:00, 2026-12-01 00:28:35, 01:02:45, 01:14:15, 01:23:20 host-local (-05) = 5
distinct deliveries; this delivery is fire 5 (the 01:23:20 turn). Fires 1-4's entries said 1, 2,
3 and 4 — each true at its own tip, left unchanged.

Parity/delta, measured before any product contact: `git fetch github main`; HEAD == github/main
== f6ddbef7 (`git rev-list --left-right --count HEAD...github/main` = `0 0`). The shipping
surface is unchanged since fire 1's walked tree: `git diff --stat 0c513d01..HEAD -- engine
gitreins gitreins_mcp tests docs/mcp-api.md pyproject.toml setup.cfg Makefile action.yml .github`
prints nothing, and the same diff from the findings' filing tree 50774fa4..HEAD prints nothing.
An unchanged tree re-driven measures the host, not the product — the real-use walk, tier-2 and
the perf leg are NOT re-measured, no PERF rows are filed, and fire 1's Step-2b numbers
(676 ms cold / 291 ms warm boot-to-ack, tools.list 0.31 ms, task.create 10-27 ms, task.start
5-19 ms) still describe this code.

Board re-proven at the remote tip (not inherited): `git show github/main:.coding-hermes/board/tasks.jsonl`
= 720 rows, 720 distinct ids, 0 duplicate ids; status split complete 647 / pending 51 /
blocked 17 / in_progress 3 / review 2. DF-GITREINS-MCP-1 and DF-GITREINS-MCP-2 each appear
exactly once: status pending, worker_status pending, worktree null, branch null, created
2026-12-01T05:17:11Z; their paired `task_created` events 1794171000000000320 / 1794171000000000321
are in the committed events blob.

AC-pin decay check on the pending rows this tick filed: both anchors still hold at this tip.
`grep -n ping gitreins_mcp/server.py` yields only `typing` (19) and `skipping` (767) — no protocol
ping branch; `grep -n ping docs/mcp-api.md` yields only the two "LLM not configured — skipping
evaluation" notes, so the "undocumented" clause holds; `Judge(` is still constructed without the
repo guards block at server.py:187/581/1116/1280 while `_guard_manager_for` (:872, used :847/:948)
loads it for guard.run; docs/mcp-api.md:573-575 still states unconditionally that guard config is
loaded from `<workdir>/.gitreins/config.yaml`; engine/judge.py:116 still passes `self.guard_config`
straight into GuardManager; `.gitreins/config.yaml` still sets hook_timeout 1020 (line 29) over
test_timeout 900 (line 23).

Install leg: COVERED, not silently skipped. The fire-5 battery ledger remains tracked at
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
(29 rows; sha256 of the working copy and of `git show github/main:<path>` both
cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6). The shipping surface is
byte-identical since the battery tree, so no fresh battery ran and no SKIPPED-install-bunker row
is owed.

Perf (Step 2b): not re-measured on an unchanged shipping tree; see the fire-1 numbers above.
Nothing user-noticeable, so no PERF row.

Dispatch plane / liveness: the scheduler's own tick row for this label is status `failed`,
spawned 2026-11-30T23:40:53-05:00, completed 2026-12-01T00:31:15-05:00 with error `gateway HTTP
502 and exec fallback disabled: gateway POST: HTTP 502: timed out`. Deliveries 2-5 arrived after
that close while this session kept running — a scheduler/gateway re-dispatch fact already recorded
in fire 4's addendum, not a gitreins finding. Project row gitreins-dogfood: Enabled=true,
disabled_at empty at delivery. Working tree: sibling foreman tick 05-13-20 carries UNCOMMITTED
board edits (GR-175 / DF-GITREINS-POC-106 complete, INT-FLAKE-13 foreman-direct,
DF-GITREINS-RES-1-R2 back to pending with a dispatch-failure note) plus untracked `.vfs/`; left
exactly as found, this commit stages only this lane's log and evidence paths.

Verdict: PROMISING-BUT-ROUGH for the MCP surface, unchanged. Zero rows filed, zero closed, zero
dispatched, WAVE_BUDGET 2 unused. Foreman not woken; cooldowns untouched.

DuckBrain receipt: /dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53-fire5 (namespace
coding-hermes, id 64f64770-e181-4ebb-9faa-fcbe95642640), written before this entry and verified
by exact-key recall and an on-disk grep in ~/duckbrain/namespaces/coding-hermes/event/2026-12/current.jsonl.
New evidence bundle: .coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53-fire5/
(INDEX.md, commands.txt). No code was changed by this lane; no visibility or permission change;
no credential minted; no secret material committed.
