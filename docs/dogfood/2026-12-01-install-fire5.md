# GitReins install-leg integration report — 2026-12-01 fire 5

Tick: `gitreins-dogfood-2026-12-01-03-03-09` (delivery 5). This is the install leg that fires 1-4
had inherited from the 2026-11-30 battery; it was re-run because the product surface changed after
that battery's tree.

## Promise being tested

*A user can install GitReins on a fresh Linux machine, run its test suite, upgrade an older install,
and have the documented CLI surface work — with the install leg telling the truth about failures.*

## What was actually done

`bunker-qa.sh` launched an ephemeral agent (`051e918d`) on `bunker-las-03` against
`/home/kara/gitreins` at `d8404673`. The battery ran the fresh install (gitreins 0.23.0), ruff
(`rc=0`), serial `pytest -x -q` (`rc=0`), the 0.21.0 -> HEAD upgrade, and the chaos/resource and
error-path probes. The full 29-row ledger and raw logs are committed at
`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/` (INDEX.md carries the
cell table and checksums).

## Verdict

The install path itself works: fresh install, lint, serial tests, upgrade, 3G-memory chaos run, and
the missing-config error path all behaved. Two reds are real and filed; neither is a failed install:

- **INT-FLAKE-13 (P2, pending)** — the `ci-pass` native suite is red because
  `tests/test_mcp_verdict_persistence.py::TestMcpAsyncVerdictPersistence::test_verdict_lands_before_the_job_reads_complete`
  is not isolated under xdist: its module-global persist spy observed a stray background job from
  `test_concurrent_judge_evaluate_same_task_single_flight` and read the current job after it had
  completed. Production ordering at `gitreins_mcp/server.py:1294` -> `:1300` is correct. The serial
  suite cell and a current-tip 20-test control are green.
- **QA-GITREINS-18 (P2, pending)** — the `chaos-disconnect` cut sets an HTTP proxy at
  `127.0.0.1:9` with no `NO_PROXY`, so the loopback mock lane in
  `tests/test_task_complete_progress.py` is routed to a dead proxy and the suite exits 2. The cut
  should remove external egress, not loopback.

`ci-act` is separately owned by QA-GITREINS-3. The `docker-deploy` and `chaos-shutdown` cells are
SKIPPED because the controller is the live Hermes host; `docker-build`, `compose-config`, `ui-probe`
and `chaos-corruption` are N/A for this repo. `evidence-outside-repo` is a WARN (the bundle path
resolves outside `/home/kara/.hermes/scripts`), not a pass.

## Trust boundary

The battery tree `d8404673` differs from HEAD `0c513d01` only by `tests/test_usage_docs.py` (+138);
that test was rerun locally (6 passed in 1.40s). Product code is byte-identical, so the install
verdict covers the committed tip. No code, repo visibility, permissions, or credentials were
changed by this lane. The two findings are board rows for the foreman; this report does not fix
them.

## Artifacts

- Evidence bundle: `.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/`
- Ledger SHA256: `cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6` (29 rows)
- Diagnostics: `docs/dogfood/diagnostics-2026-12-01.md` (fire 5 section)
- Board rows: `INT-FLAKE-13`, `QA-GITREINS-18` (both pending; events `1794171000000000318/319`)
