# GitReins v0.23.0 — Release Notes (draft)

v0.23.0 is the pending minor release since v0.22.0. The release census is bound to candidate `245b26ee`: **357 non-merge commits, 27 feat, 46 fix, 0 breaking**. v0.23.0 has **NOT** yet been cut — no `v0.23.0` tag exists, and this draft precedes the cut.

## Known issues

### DF-GITREINS-MCP-1 (P2) — MCP base-protocol ping is refused

- **Symptom:** The MCP server refuses the base-protocol `ping` with `-32601` on every supported protocol revision, and the refusal is undocumented.
- **Measured evidence:** Dogfood tick `gitreins-dogfood-2026-12-01-04-40-53` on fresh `git archive` HEAD `0c513d01`: a raw JSON-RPC client `ping` returned error `-32601`, `"Unknown method: ping"`; the official SDK client's `send_ping()` fails with `mcp.shared.exceptions.MCPError: Unknown method: ping`. Evidence is at `.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/`.
- **Impact:** Clients cannot use the standard MCP ping successfully against the server, including the official SDK client, and the documented behavior does not disclose that limitation.

### DF-GITREINS-MCP-2 (P2) — MCP paths ignore repository guard budgets

- **Symptom:** MCP `judge.evaluate`, `task.complete`, and default-workdir paths commit-grade tier-1 with built-in guard defaults, ignoring the repository's `.gitreins/config.yaml` guards block; the boot WARN also misquotes the operator's values.
- **Measured evidence:** Dogfood tick `gitreins-dogfood-2026-12-01-04-40-53` measured a boot WARN reporting `300/1200` on a repository configured with `1020/900`. The warning is user-visible at every MCP server boot; no tool call is needed to observe it.
- **Impact:** MCP-initiated grading can run with budgets other than those configured for the repository, while the boot warning misreports the effective values to the operator.

### QA-GITREINS-18 (P2) — chaos-disconnect breaks loopback traffic

- **Symptom:** The chaos-disconnect cut proxies loopback through a dead proxy at `127.0.0.1:9`, breaking local mock-lane tests during a cut that should remove only external network access.
- **Measured evidence:** Dogfood tick `gitreins-dogfood-2026-12-01-03-03-09` fire 5, battery agent `051e918d` on `bunker-las-03`, tree `d8404673`: the chaos-disconnect cell failed with suite `rc=2`, `1 failed / 3763 passed / 38 skipped in 100.85s`. The failing test is `tests/test_task_complete_progress.py::TestTaskCompleteProgress::test_complete_prints_job_id_and_phase_lines_before_verdict`.
- **Impact:** The disconnect scenario is broader than its stated external-network scope and can produce suite failures in local mock-lane tests that do not depend on external access.

### GR-195-FU — judge transcripts are lost on failure and cap paths

- **Symptom:** Judge transcripts do not reliably survive failure and cap paths: a judge run that raises inside `evaluator.evaluate()` or hits the eval cap leaves `_last_tool_transcript` as `None`, so the persisted verdict carries no `tool_calls` even though commands ran.
- **Measured evidence:** The failure-path reproduction also shows that a `run_command` result carrying an `error` but no `exit_code` yields a transcript entry without `exit_code`; transcript persistence currently depends on a clean `evaluate()` path rather than preserving the commands that ran.
- **Impact:** Persisted verdicts can omit the tool-call evidence needed to reconstruct a failed or capped judge run, and error results can lack their exit status even in the entries that are retained.

### DF-GITREINS-RES-2 — excluded question-named paths silently resolve as UNRESOLVED

- **Symptom:** A question naming an **existing** repository file inside `.gitreins/` returns `UNRESOLVED` with a manifest citing an unrelated lexically matching file, while the verdict object carries no field disclosing the exclusion.
- **Measured evidence:** Dogfood tick `gitreins-dogfood-2026-11-30-22-01-19` fire 5 measured the behavior. The mechanism is `engine/resolution.py:497`, where `_EXCLUDED_DIR_PARTS` includes `.gitreins`, and `is_excluded_path` at `engine/resolution.py:502`, which hard-drops the path before Hilo trace and assembly.
- **Impact:** An explicitly named, existing file can disappear from resolution without an exclusion disclosure, leaving the caller with an `UNRESOLVED` verdict as the visible outcome and an unrelated file in the manifest instead of a clear explanation.

### DF-GITREINS-RES-3 (P3) — persisted resolution records omit preflight demotion

- **Symptom:** The persisted resolution record and `gitreins report` drop the preflight dispatch demotion: on a floor demotion, the audit record retains only the resolver band, and the policy decision (`dispatch-with-note`) appears nowhere in the store.
- **Measured evidence:** Dogfood tick `gitreins-dogfood-2026-12-01-03-03-09` fire 5 measured the record and report reading `RESOLVED 0.87`. In that run, `gitreins preflight --surface cli` returned band `REVIEW`, decision `dispatch-with-note`, and demotion reason `evidence_quality below MIN_RESOLVED_EVIDENCE_QUALITY`.
- **Impact:** The persisted audit trail shows the resolver's band but omits the policy decision that actually governed dispatch, so the stored record and report cannot explain why the demoted run proceeded with a note.

## What's in v0.23.0

### Added

- **Coverage-honest, attributable verdicts:** Verdicts now declare which criteria, files, and search lanes were not reviewed and which budget went ungraded (GR-214), record the GitReins version that produced them (GR-201), and include the tier-1 guard lanes that ran with their wall-clock durations.
- **Usage attribution from verdict records (GR-229):** `serve /api/stats` reads model, token, and cost usage from each verdict's own nested fields, retaining the configured default only as a named fallback.

### Changed

- **More honest multi-round review:** Empty reviewer replies are retried with reduced input, and still-open findings that were not observed are carried into later review rounds instead of disappearing (GR-246, GR-247).
- **Explicit degradation and clearer progress:** Degraded verdicts carry an explicit `DEGRADED` token and consumers no longer interpret them as passes (GR-232); smart init writes explicit hook and test timeout budgets (DF-032), and `task complete` prints its job id and per-phase progress (DF-034).

### Fixed

- **More reliable guard and verdict behavior:** Whole-tree gitleaks scans now run from the resolved repository root so path allowlists match correctly (GR-245), and superseding a verdict creates a successor without modifying historical verdict bytes (GR-202).
- **Less misleading analysis and shell probing:** Static analysis no longer claims a clean result for a tool that did not run, skips zero-match diffs, and identifies missing sibling tools (DF-028, GR-MYPY-001); judge wait probes no longer match their own command lines (DF-031).
- **Smaller correctness and flake repairs:** This release validates explicit `command_timeout` consistently (GR-243), accepts `-m`/`--message` as a commit-message alias (DF-033), makes guard-timeout output identify `hook_timeout` (SCHED-GAP-17082), clarifies guard help and index-scoped mode (README-013), and hardens heartbeat and semgrep retry behavior against flakes (INT-FLAKE-10, INT-FLAKE-11).
