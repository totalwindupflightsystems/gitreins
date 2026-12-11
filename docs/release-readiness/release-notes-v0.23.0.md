# GitReins v0.23.0 — Release Notes (draft)

v0.23.0 is the pending minor release since v0.22.0. **NO CUT:** there is no `v0.23.0` tag. This is a census of the candidate, not a release authorization.

**Census generated 2026-12-11.** Range (baseline excluded, candidate included): `b20cde7884b4d0e0eaed70ad0de1dcb16a83324b..ecb5821bc732afd5bb3b127ec9c8544a411bf23d` (`v0.22.0` peeled to its commit, through the observed `github/main` tip). RELEASE-030 last assessed `d3015c4a` and carried product candidate `4684f2194beb0564cec0fbae83dfe19e2306c551`. Neither is a designated cut: the engine, Compose setup and CI have since changed. The previous draft counted `245b26ee` (357 non-merge, 27 feat, 46 fix, 0 breaking).

**Sum check:** feat 27 + fix 54 + chore 66 + docs 114 + ci 1 + test 4 + refactor 0 + perf 1 + style 3 + build 1 + board 229 + dogfood 25 + qa 15 + ops 6 + evidence 3 + audit 3 + judge 1 + release 1 + tests 1 + wave 1 + waves 1 + non-conventional 7 = **564 non-merge commits**; 564 + 50 merges = **614 commits** (`git rev-list --count v0.22.0..ecb5821b`). Each non-merge subject has one literal, lowercase type (optional scope) or is non-conventional; a merge is counted only as a merge. Scope breakdown is in the appendix. **0 breaking markers:** neither `type(scope)!:` / `type!:` subjects nor `BREAKING CHANGE:` / `BREAKING-CHANGE:` footers. This is not a compatibility guarantee. Recount at the actual cut SHA.

## Known issues

### Release evidence: no completed clean-machine QA battery at the cut SHA (QA-GITREINS-19)

- The release QA gate (RELEASE-030 AC2) is unmet. The original blocker was host availability: tick `gitreins-qa-2026-12-08-00-57-16` was refused pre-launch, all 15 product cells UNVERIFIED; evidence at `.coding-hermes/evidence/gitreins-qa-2026-12-08-00-57-16/blocked.json`; intended target `5d277390`.
- A clean host subsequently **did** run the battery. At `e16128c8`, fresh install, lint, native tests and upgrade passed. Host cgroup authentication blocked container startup (`docker_build` and `ci-pass` failed before evaluating the product; `ci-act` unverified, QA-GITREINS-20). The 3 GiB `chaos-resource` limit prevented a Node test helper from starting; the same test passed uncapped (QA-GITREINS-22). See `gitreins-qa-2026-12-10-05-13-46`, board receipt `26e295c3`.
- The later clean-agent run `gitreins-qa-2026-12-10-18-20-17` tested `d3015c4a`, not this candidate (evidence SHA-256 `92c891cc46daf6aa8c3d5f3b08cd594846ddff994360973d9cd33ef0149adac0`, receipt `cd120867`). One background-child reap assertion failed in the unrestricted suite (4,438 passed, 48 skipped, 1 failed); a different reap assertion failed under the resource cap. Neither establishes a live process leak. Controller reruns did not reproduce the failures; QA-GITREINS-23 remains open pending PID-state evidence. The same battery could not verify network isolation. The Compose configuration fix below has landed, but QA-GITREINS-21 still lacks an overall passing verdict (`e5a4c624`; board `ecb5821b`). No clean-battery result is carried across these product changes.

### Verdict history has no verified off-host copy (OPS-GITREINS-002)

- **Symptom:** `refs/gitreins/history` exists only on this host; the gitlab-mirror push is refused by the mirror's own secret-detection rule (three blobs classified TEST-FIXTURE); owner decision (rule exemption, history rewrite, or alternate target) is pending.
- **Measured:** Full-scan evidence at `.coding-hermes/evidence/ops-gitreins-002-secrets-scan-2026-12-06.md`, scan pin `0dd85a89`. The December 10 delta scan found only fixture hits through history ref `e751cf26`; it did not produce a backup. The mirror ref was absent and the export timer disabled (`.coding-hermes/evidence/gitreins-ops-2026-12-10-114901.md`).

### Exact-candidate verdict binding is ancestor-scoped

- **Earlier evidence:** For the old candidate `245b26ee`, runs `1ce1a8f6` (GR-AUGER-220) and `8ac0299d` (INT-FLAKE-14) in `refs/gitreins/history` both recorded `passed=true` at the product-identical descendant `2e880a8a`, not at the candidate itself.
- **Current limit:** At history ref `dee8125a`, no stored verdict names candidate `ecb5821b`. Run `c2022e89` at `316852b1` concerns RELEASE-036, not the release gate; its `passed=true` is paired with `pass_class=degraded`. Earlier RELEASE-032 run `86e0087d` at `4684f219` was also degraded. A separate GR-250 run (`f391c622`) exhausted its output budget without grading the four criteria; RELEASE-035 is investigating, not prescribing a higher cap. None of these is the non-degraded release verdict required by RELEASE-030.

### The deployed judge is not verified against this tree (RELEASE-033)

The [pass-78 byte comparison](gitreins-releng-2026-12-10-13-26-28.md#gate-8--deployed-engine-behind) found that the installed pipx package reported 0.23.0 but five of 64 engine modules differed at `764b42dc`: `citation_verifier.py`, `evaluator.py`, `judge.py`, `persist.py` and `pipeline.py`. RELEASE-030 carried that measurement to `d3015c4a`. It is not a fresh count for `ecb5821b`; don't use the version string as proof of parity.

### Ops-plane pending rows are host infrastructure, not product code

- **Symptom:** The fleet gateway's `state.db` writer-mutex wedge remains an operating-environment issue (INT-STATE-DB-001; per-table census at `.coding-hermes/evidence/state-db-20261202/`).
- **Resolved caveat:** INT-GATEWAY-SECRET-SCOPE-1 required a gateway restart from outside the gateway process. The December 8 post-restart dispatch probe succeeded (`05bbe3d4`); it did not resolve the independent database contention.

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

### Changes since the December 7 draft

- **Criterion matching (RELEASE-032):** A judge can abbreviate a criterion with one ellipsis covering several gaps, or omit a short interior span without an ellipsis. The retained text must still match literally and in order (`01d438a9`). Long echoes no longer crash the matcher with `RecursionError`; if the search exceeds its work limit, it returns no match (`c8c75e38`). A regression test checks the user-visible verdict: three separately passing criteria no longer produce a spurious “Coverage FAILED — ungraded”; a genuinely ungraded criterion still fails (`97c5d034`, test coverage, not a second implementation).
- **Citation checks (GR-208, GR-250, GR-251):** A judge may cite a valid line range in an unchanged file: the verifier reads the post-change tree, not just the diff (`6572e635`). A narrative reference to a fixture absent from both the tree and the diff is reported but no longer downgrades an otherwise passing item. A deleted changed file or an invalid line range still can. When a downgrade does occur, the serialized judge item records the specific reason and offending citation (`f1f7fb69`; integrated with the tree-read fix in `0c0aecda`).
- **Fix verification (GR-235, GR-251):** A derived coverage probe marked `NOT_VERIFIABLE` is not itself an open defect and no longer caps the verdict at `needs_review`. A derived probe that actually fails still counts as a finding (`f1f7fb69`; integrated with the coverage changes in `4684f219`).
- **Clean-clone Compose setup (QA-GITREINS-21):** `docker/.env.example` lists all four required inputs; the operations guide explains how to use it. `scripts/verify_compose_env.sh` validates the template with `docker compose config` in a clean directory (`f2203a2c`) and names a missing Docker CLI or Compose plugin (`844da847`). CI now runs the verifier on the Python 3.10 leg (`316852b1`). This checks configuration, not container startup or live credentials.
- **Sensitive-path advisories:** The advisory list now honors the same `guards.sensitive_paths.allow` patterns as the guard. An explicitly allowed path, such as the placeholder Compose template, is no longer reported as sensitive solely because of its name (`844da847`).
- **Hosted CI (RELEASE-036):** CI refreshes apt indexes on each of up to three cppcheck install attempts. If installation still fails, the job stops rather than silently running without the analyzer (`a09deac9`).

## Maintainer appendix: census and coverage

### Census by scope

The header counts subjects, not unique features. Scopes below are literal; a bare name has count one. `unscoped` means the subject had a type but no parenthesized scope.

| Type | Scopes (count when greater than one) |
| --- | --- |
| feat | unscoped 6, judge 6, gitreins, mcp, persist, quality, verdict, GR-157, GR-190, GR-205, GR-206, GR-212, GR-216, GR-220, GR-221, GR-223, GR-236 |
| fix | unscoped 11, evaluator 4, resolution 4, gate 3, tests 3, engine 2, mcp 2, review 2, test 2, ci, citations, cli, docker, evidence, jobs, judge, verdicts, DF-GITREINS-POC-57-R2, DF-GITREINS-POC-63-R3, DF-GITREINS-RES-1, DF-GITREINS-RES-1-R2, DF-GITREINS-RES-2, DF-GITREINS-RES-3, DF-GITREINS-RES-4, GR-181, GR-203, GR-210-R2, GR-222, GR-249, JVIEW-008 |
| chore | board 58, waves 5, evidence, qa, trace |
| docs | releng 85, unscoped 17, board 2, readme 2, release-notes 2, dogfood, ops, security, DF-GITREINS-POC-63-R2-R2, GR-192, OPS-GITREINS-002 |
| ci / test / perf / build | ci: compose; test: unscoped, DF-GITREINS-POC-57-R2, judge, tasks; perf: PERF-4; build: packaging |
| board | unscoped 133, releng 68, pm 17, foreman 7, qa 2, gitreins, ops |
| qa / evidence | qa: unscoped 13, gitreins 2; evidence: QA-GITREINS-18, SKIPPED-install-las-03, partials |
| Remaining types | audit, dogfood, judge, ops, release, style, tests, wave and waves are entirely unscoped. The seven non-conventional subjects have no parsed type. |

### Reviewed, deliberately excluded as bookkeeping

Review range: `34c48165..ecb5821b` (last edit of this file through the census tip). Of **192 commits reviewed**, the six change notes above cite all **9 non-merge changes and 2 integration merges** that touched anything outside `.coding-hermes/` and `docs/release-readiness/`. The other **181 commits** are listed below by reason. Some supply evidence for known issues; none changes shipped behavior. The older census tip `245b26ee` to the last edit `34c48165` also had no changes outside those two directories.

Coverage check: compare the short SHAs in “Changes since the December 7 draft” with `git log --format=%h 34c48165..ecb5821b -- . ':(exclude).coding-hermes' ':(exclude)docs/release-readiness'`. The two sets matched. As a negative control, omitting the hosted-CI bullet from the comparison made `a09deac9` appear as missing. Exclusion IDs below are not counted as coverage for a material change.

<details>
<summary>Excluded commit IDs and reasons (each reason applies to every SHA on its line)</summary>

- Readiness reports only — repeated gate measurements, not changes to the gate: `5951976b 07fbe2a8 a37c968f 0fd02734 a9065be3 a6f3a3b9 36f8e874 0ca4aa9f 929b2753 77a298d9 8a370a64 15bcf469 e9b38eee 857cfae0 d024105d`.
- Readiness reports only — same reason: `38ee96e9 e4614bd2 5a041f6a ef5a21e1 11edbf1a b2728a5f 4a4d27bf dc42abf5 25a7aa57 5643d9ee 2cdbd74e f322b9c6 7d8b575b d6e74ead 24385c99`.
- Readiness reports only — same reason: `e21ed01c d952202f 1e52ef4f 1b1e6380 81158f6c 0e8a680c 6581b091 272afa51 a9fdb96f 406b3153 c821d35d 8f73e2e6 1b7ef9da f92af6c5 d14c23ba`.
- Readiness reports only — same reason: `a398a15c c81d5d69 2e93fb27 471c318d 9f1656ab c4a9bf27 a8cda6c0 cf664a01 276d877d 2d773e2d bd132c52 60ecf453 afe52c38`.
- Corrections to readiness reports or CI receipts, not runtime changes: `d9156f08 ebec5826 ec2b5faf 02463a7b df563966 4b8a3856 97e46a4c ab4edebd 04182e3b 9db5ff6d e506d6f1 febec912 bf418979 3a32f97d 08f0fdde 1fdb7a88 e3fe17e3 80429b7c 8696c6b4 19d30061`.
- Release board updates — record pass results, evidence pointers, findings or corrections: `97c07952 8d11ef8e ffda4732 2decd5f4 d82e8239 880ecdd6 f90a96f0 8ffb4910 0fe56123 904e4ba0 01d8d59c d810ee62 090e7a97 0f9af30c 816ef0bc 73793216 95d55d75 b8bea92d`.
- Release board updates — same reason: `9a4faf65 2233492c b2157a04 5362e201 2e10c387 ac3e05c4 1183163e c0dd5ddf 79516a2a f6451494 254af35a 2dfc4baa b3ab3b12 7637f9ac 1f12ff7d aaf2c42f 9ca207e3 3b0c2788`.
- Release board updates — same reason: `2fff0b1a 50245ec6 944237d9 2d5c0951 bb60dafb 22b04f0e 85e8db3e 11e757d2 6c5529a2 4993aefa 1952d883 734d3c72 ad423d69 2261ed94 f6dd52cb e34d7a18 59d31c66 64105fd9`.
- Release board updates — same reason: `6cd9506e 76ab8ce9 3725702b e16128c8 4c6431a9 8e5ab017 5f418321 706a7d27 21e2dd0e 91e6408f 88bf8263 b6c2cfe5 220c832b faac5e9f 764b42dc 1760d262 0c8a07ed bbde8686`.
- Release board updates — review results, cap investigation and CI status, not fixes: `ab612e16 3f8019bd 877d6791 708995bc c496b88c dea45b5b 81348b96 dd6c01ba 2364abf7 0a9f36cc ecb5821b`.
- Host backup scans and export status, not an off-host copy or product patch: `7d76c16d c5a314eb 4d1b7835`.
- Host QA preflights and battery findings, not fixes: `33dee472 94adcb90 3412977e 26e295c3 cd120867`.
- Host verification and dispatch/dependency updates only: `05bbe3d4 8e5b406a 120125b7 3a9050d0 d16a2141 2644bbf1`.
- Worker-wave manifests, run tracking or recovery of board rows: `ecfd0fe9 7dde0fc3 12778fd2 65e26474 d3015c4a f2b79705`.

</details>

### Verify the published body after the cut

[The release workflow](../../.github/workflows/release.yml) requests generated notes; it does **not** pass this draft as `body_path`. A green workflow is not proof the curated text was published. After an authorized cut, run the following from a clone with the release tag. It requires the GitHub Release body to contain the tagged draft's Known issues and What's in v0.23.0 sections, not this internal census appendix. A missing release or missing text is a failure; record the release URL and tag peel only after the check passes.

```bash
set -o pipefail
gh release view v0.23.0 --repo totalwindupflightsystems/gitreins --json body |
  python3 -c 'import json, subprocess, sys
notes = subprocess.check_output(["git", "show", "v0.23.0:docs/release-readiness/release-notes-v0.23.0.md"], text=True)
public = notes[notes.index("## Known issues"):notes.index("## Maintainer appendix:")].strip()
sys.exit(0 if public in json.load(sys.stdin)["body"] else "Published body is missing curated notes")'
```
