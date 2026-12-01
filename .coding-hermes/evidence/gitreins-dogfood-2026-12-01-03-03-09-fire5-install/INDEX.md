# Evidence bundle — gitreins dogfood tick 2026-12-01-03-03-09, fire 5 (install leg re-run)

This bundle is the **fresh ephemeral-bunker install leg** for the gitreins dogfood lane. Fires 1-4
had claimed the install leg COVERED by the 2026-11-30 battery; that claim was false at this tip
because product code changed after `ce843ef1` (454 insertions / 2 deletions over engine, gitreins,
gitreins_mcp, tests, pyproject.toml, action.yml, Makefile, setup.cfg). The leg was therefore
re-executed with `bunker-qa.sh`; no SKIPPED-install-bunker row is owed.

## Target

- Repo: `/home/kara/gitreins`
- Tested tree: `d8404673187dbc89b379a02da4592a4aa55f47d4` (the battery's target-binding cell)
- HEAD at collection: `0c513d012e4010feae12b49d22b671d5b5d7ff08` (`github/main`, parity 0 0)
- Product delta `d8404673..HEAD`: only `tests/test_usage_docs.py` (+138, added by the docs commit).
  Product code is byte-identical; the added test was rerun at the tip:
  `.venv/bin/python -m pytest tests/test_usage_docs.py -q` -> 6 passed in 1.40s.

## Battery

- Driver: `/home/kara/.hermes/scripts/bunker-qa.sh` (launch + collect)
- Server: `bunker-las-03` (probed ONLINE, 0/8 agents, `/tmp` 10%; `bunker-las-02` was at 95.2% disk)
- Agent: `051e918d`; launched `2026-12-01T04:18:56Z`; TTL 4h; script_bytes `209351`
- Identity: `origin-remote` -> `gitreins`
- Evidence: 29 rows
- SHA256 (`evidence.jsonl`): `cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6`
- Authority: `/home/kara/.hermes/qa/evidence/gitreins/qa-20261201T043549Z`
- Raw logs: `evidence.jsonl.logs/qa-logs-3304338/` (`native.log` sha256
  `03c8c98083e1c923ea8ea4d918dd8ec821d9f93d3752a5ce8337e0cbec7d0d0a`; `disc.log` sha256
  `27e4e2acf9567d0040139da5232d7067c24b859238d0bb9cd5bc4b5f07bd7729`)

The install leg actually executed: `fresh-install` produced gitreins 0.23.0, `lint` ran ruff rc=0,
`tests` ran `pytest -x -q` rc=0, and `upgrade` went 0.21.0 -> HEAD clean. It is not a silent pass.

## Cell tally

18 OK, 1 PASS, 2 FAIL, 1 UNVERIFIED, 2 SKIPPED, 4 N/A, 1 WARN.

| Cell | Status | Evidence |
|---|---|---|
| target-binding | OK | head `d8404673` |
| launch | OK | TTL 4h |
| toolchain (6 cells) | OK | go 1.27.4, python venv+pytest, gcc/g++, make 4.4.1, jq, compose/buildx, node v22.23.4 |
| fresh-install | OK | gitreins 0.23.0 |
| lint | OK | ruff rc=0 |
| tests | OK | `pytest -x -q` rc=0 (serial) |
| upgrade | OK | 0.21.0 -> HEAD clean |
| chaos-resource | PASS | 3G cap: `ulimit -v CAP_EFFECTIVE=3145728KB`, effective in subshell and child |
| chaos-errorpath | OK | `gitreins guard` rc=1 naming missing `.gitreins/config.yaml` -> `gitreins init` |
| ci-pass | FAIL | native rc=2; act rc=1 (act leg owned by QA-GITREINS-3) |
| ci-act | UNVERIFIED | `act failed rc=1` |
| chaos-disconnect | FAIL | suite rc=2; 1 failed / 3763 passed / 38 skipped |
| docker-build | N/A | no Dockerfile |
| compose-config | N/A | no compose file |
| ui-probe | N/A | no UI |
| chaos-corruption | N/A | no corruption probe |
| docker-deploy | SKIPPED | controller is the live Hermes host |
| chaos-shutdown | SKIPPED | controller is the live Hermes host |
| evidence-outside-repo | WARN | evidence path resolves outside the checkout (`/home/kara/.hermes/scripts`) |
| collect | OK | 25 agent lines, duration_ms 85590 |

## Findings (board rows, pending)

- **INT-FLAKE-13** — `ci-pass` native red: `tests/test_mcp_verdict_persistence.py::TestMcpAsyncVerdictPersistence::test_verdict_lands_before_the_job_reads_complete`
  failed at `:283` with `assert 'complete' == 'running'` under xdist `[gw3]`; the serial `tests` cell
  is green. The test's module-global persist spy (`:274-279`) records any persist call. A leftover
  background job from `tests/test_mcp_server.py::TestJudgeAsyncPersistence::test_concurrent_judge_evaluate_same_task_single_flight`
  persisted after its own test ended and read the current test's job after completion, overwriting
  the observation. Production ordering is correct: `gitreins_mcp/server.py:1294` persists, `:1300`
  calls `_finish` complete. Current-tip control: 20 passed in 6.44s for the two affected files.
- **QA-GITREINS-18** — `chaos-disconnect` red: `bunker-qa.sh:4596` sets
  `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY=http://127.0.0.1:9` with no `NO_PROXY`. `tests/test_task_complete_progress.py`
  starts a loopback mock lane at `127.0.0.1:0`; `requests` honors the proxy env, so the request is
  sent to the dead proxy and fails with `ProxyError`, turning the cut cell FAIL. The cut must sever
  external egress while preserving loopback.

## Perf (Step 2b) — no finding

Fire 1 measured the documented CLI arms at 0.58-11.12s; the Jev round-trip is remote-bound. This
fire did not re-measure an unchanged product tree and nothing here is slow enough that a user would
feel it. No PERF row was filed.

## Rig notes

- Every `collect` call adopted a dead collector with `COLLECT-ADOPT reason=recent tick-death-orphan`
  (final `new_tick_pid=1840439`); the final collect nevertheless reported `COLLECTED agent=051e918d
  rows=25`, `EVIDENCE-ROWS=29`, "QA collect complete".
- `bunker status --all` exits 2 because `hermes-fleet-01` has a 62-hex `cert_pin` (wants 64); the
  printed census was still usable, and the chosen server was probed directly over SSH.
- Credential scan across `native.log`, `disc.log`, `ci.log`, and the bundle found no secret material.
  The launch spawn receipt was kept outside the repo (it carries tailnet connection details and a
  redacted API-key line; not needed to verify the ledger); no credential value is committed.
- No repo visibility, permission, collaborator, or credential change was made. The two reds were
  filed as rows; no code was changed by this lane.
