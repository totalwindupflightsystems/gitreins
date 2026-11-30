# Dogfood diagnostics — 2026-11-30 (`gitreins-dogfood-2026-11-30-22-01-19`)

Evidence anchors for the tick's verdict and the two filed rows. Every claim is
re-runnable from a fresh clone at `HEAD ce843ef1` (dogfood lane's scratch tree).

## Consumer repo

- Scratch tree: `/home/kara/.hermes/cache/scratch/gitreins-dogfood-20261130-2201/repo/`
  (destroy-on-idle, do not cite for product evidence; used only to exercise the
  documented path).
- CLI: `/home/kara/gitreins/.venv/bin/gitreins` = gitreins 0.22.0 built from the
  checked-out `dd5e4692..ce843ef1` product delta (editable install).
- `gitreins install` output, verbatim counts: pre-commit AND pre-push hooks, 17
  `.gitignore` additions (incl. `quality.json`, `review-state.json`,
  `review-state.corrupt-*`, `recovery-required`, `__pycache__/`).
- `gitreins init` wrote `python3 -m pytest -x --tb=short` + static analysis
  (mypy, pyright) + explicit `test_timeout/hook_timeout` pair 1200/1320.
- Config: `review.second_pass: true` appended manually, `config-validate` OK.

## Verdict shape — `DF-GITREINS-POC-105`

`gitreins task complete T-SLUG` on a 4-file Python change
(`slugkit/{__init__,text}.py`, `tests/test_text.py`, `README.md`; 5 tests):

- console:
  ```
  Stage tier1: PASS
      ✓ lint
    ~ tests: skipped (pytest is not installed in 'python3' — run `python3 -m pip install pytest` (or `uv sync`), or set guards.test_command)
    ✓ secrets
  Stage tier2: PASS
  Overall: PASS
  ```
- verdict: `.gitreins/history/2026-11-30/644a7002/verdict.json` (saved id
  `95ada9ea`); relevant shape (host-local scratch, not a repo artifact):

  ```json
  stages.tier1.coverage = "secrets+lint+tests"
  stages.tier1.degraded = (absent)
  stages.tier1.skipped_steps = (absent)
  stages.tier1.steps[tests].data.skip_reason = "pytest is not installed in 'python3'…"
  ```
- second-pass / coverage-honesty shape was correct:
  `not_reviewed = {reason: "full coverage — all four changed files read in
  full…", areas: []}`, `review_state.summary = {new:0, carried:0, resolved:0}`.
- commit `21f1973` (consumer) → verdict graded the staged diff; final feature commit
  `e4120e2` landed via the guard hook.

Code anchors (HEAD): `_run_script_step` skip branches at
`engine/pipeline.py:1663` (runner missing) and `:1680` (pytest no-tests-collected)
set `data["skipped"]=True` + `data["skip_reason"]`; `_record_runtime_skips` at
`engine/pipeline.py:1000` only folds `step.degraded`/`data.degraded`,
`data.skipped_tests`, skip *sentinels* and budget timeouts — never `data.skipped`.

## Criteria validator — `DF-037`

- `gitreins task create T-SLUG …` printed `criteria warning: criterion 3 is missing
  proof` although criterion 3's proof is `grep -n "slugify(...)" README.md` (present,
  run, and used as evidence by the judge).
- Detector: `engine/criteria.py:80-104` only accepts a proof payload containing
  `/` or `::` (or a `:digit` locator), or a backtick-free payload starting with one of
  `RUNNER_TOKENS` (`pytest,python,.venv/,make,npm,pnpm/go/cargo,bash,sh,gitreins,curl`).
  `grep`, `awk`, `node` etc. are missing from the whitelist, and markdown backticks
  are not stripped before the shape test.
- The two pytest criteria in the same call were accepted because their proofs carry
  `tests/test_text.py::test_…` — the shape, not the command quality, is what graded.

## Performance

| op | time |
|---|---|
| `gitreins guard` (init-only staged config tree) | 1.15 s |
| `gitreins guard` (staged 4-file feature) | 2.72 s |
| `git commit` through the hook (feature) | 3.26 s |
| `gitreins task complete T-SLUG` (tier-1 + tier-2 judged) | 43.67 s / 6 tier-2 turns |

No PERF row: the guard/commit wall is under 3.5 s; the 43.67 s judged pass is
the real evaluator work, not a fixable delta on a small repo.

## Install leg (bunker)

- Agent `2a186835` @ `bunker-mvp`, launched 22:11:45Z, HEAD `ce843ef1`.
- Fresh-install / lint / tests / upgrade OK (3m09s to tests-green on a clean box).
- `chaos-disconnect` OK, `chaos-resource` PASS, `chaos-errorpath` OK.
- `ci-pass`/`ci-act` FAIL on `act` (Python setup cache miss) — act/CI-sim
  limitation; hosted CI remains the product verdict.
- Evidence: `/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`
  (sha256 `c10f6191b4de02e26cf469972c2bf34231d6a83e2d9715b9afcdc9f6444d695f`,
  29 rows). Persisted outside the checkout by the harness.

## Board rows

- `DF-GITREINS-POC-105` (P2) — tier-1 skip-marker seam.
- `DF-037` (P4) — criteria proof validator false warning.
- No SKIPPED-install-bunker row: the battery ran and proved installability.
