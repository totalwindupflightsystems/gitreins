# GitReins v0.23.0 — Release Notes (draft)

v0.23.0 is the pending minor release since v0.22.0. The release census is bound to candidate `245b26ee`: **357 non-merge commits, 27 feat, 46 fix, 0 breaking**. v0.23.0 has **NOT** yet been cut — no `v0.23.0` tag exists, and this draft precedes the cut.

## Known issues

### Release evidence: no completed clean-machine QA battery at the cut SHA (QA-GITREINS-19)

- **Symptom:** The release QA gate (AC2 of the readiness row) is unmet — no verified safe clean host exists for the battery, so per-cell behavior at the exact cut is unverified.
- **Measured:** Tick `gitreins-qa-2026-12-08-00-57-16` was refused pre-launch by the lifecycle guard before any cell ran, all 15 product cells UNVERIFIED; evidence at `.coding-hermes/evidence/gitreins-qa-2026-12-08-00-57-16/blocked.json`; intended target `5d277390`.

### Verdict history has no verified off-host copy (OPS-GITREINS-002)

- **Symptom:** `refs/gitreins/history` exists only on this host; the gitlab-mirror push is refused by the mirror's own secret-detection rule (three blobs classified TEST-FIXTURE); owner decision (rule exemption, history rewrite, or alternate target) is pending.
- **Measured:** Full-scan evidence at `.coding-hermes/evidence/ops-gitreins-002-secrets-scan-2026-12-06.md`, scan pin `0dd85a89`.

### Exact-candidate verdict binding is ancestor-scoped

- **Symptom:** The tier-2 verdicts gating the cut grade zero-delta descendant `2e880a8a` rather than the cut SHA itself (product-identical, disclosed).
- **Measured:** Runs `1ce1a8f6` (GR-AUGER-220) and `8ac0299d` (INT-FLAKE-14) in `refs/gitreins/history`, both passed=true at `2e880a8a`.

### Ops-plane pending rows are host infrastructure, not product code

- **Symptom:** Two fleet-gateway caveats affect this project's operating environment, not shipped gitreins behavior.
- **Measured:** INT-STATE-DB-001 (state.db writer-mutex wedge; per-table census committed at `.coding-hermes/evidence/state-db-20261202/`) and INT-GATEWAY-SECRET-SCOPE-1 (gateway restart required from a shell outside the gateway process).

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
- **Resolved late-breaking findings:**
  - DF-GITREINS-MCP-1 — MCP base-protocol ping handling was resolved in this release (fix `3f589b19`).
  - DF-GITREINS-MCP-2 — Repository guard budgets are now honored by MCP paths (fix `4092b919`).
  - QA-GITREINS-18 — The chaos-disconnect loopback-traffic finding was closed in this release (closure `e6aad10a`).
  - DF-GITREINS-RES-2 — Excluded question-named paths no longer silently resolve as UNRESOLVED (fix `bad680d5`).
  - DF-GITREINS-RES-3 — Persisted resolution records now retain preflight demotion information (fix `ed38a52e`).
  - GR-195-FU — Judge transcripts are now retained on failure and cap paths (fix `2e7070ab`).
