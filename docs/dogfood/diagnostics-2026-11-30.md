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

---

## Fire 3 (same tick, serve surface) — evidence anchors

Live server: `.venv/bin/gitreins serve --repo /home/kara/gitreins --host 127.0.0.1 --port 18761 --project gitreins`
(pid 3748126, `/health` boot 0.470 s; history at start 2088 files /
71,182,662 bytes, sha256 `0b5ff5e5…`).

API probes (read-only):

- `GET /api/stats`: cold in-session 658 ms; warm session samples
  1384.1/741.2/828.6/3105.0/5629.3 ms. Fresh-process sample:
  1469.8/2891.6/1806.9/1309.6/1155.3 ms (warm median 1558.2 ms). All 200 /
  542 bytes. Host loadavg ~90-100 over the window.
- `GET /api/verdicts`: 200 / 167,185 bytes, warm 2036.6/966.1/471.5 ms.
- `GET /api/verdicts/2026-11-30/3bd09208`: 200, 3,078.9 ms; evidence artifact
  `patch` = HTTP 200 / 8,024 bytes, byte-exact to the manifest's declared size,
  sha256 `ea2d2171…`.
- Negative contract: unknown verdict 404, undeclared evidence name 404,
  traversal candidate 404, malformed route 400.
- cProfile: `list_verdicts` = 0.433 s wall / 0.102 s CPU for 648 records
  (648 JSON loads); `load_usage` = 0.486 s wall / 0.351 s CPU with 1946 opens
  and 2475 JSON decodes; `load_verdict` for the single selected record =
  0.001 s. Hot path: `gitreins/serve.py:958` (detail -> `load_usage`),
  `:988-1003` (`/api/stats` -> `list_verdicts` + `load_usage`), and
  `:686-703` (`load_usage` -> `verdict_stamps` + `verdict_usage_records` +
  `list_verdicts`).

Count split on this load (explains header vs tab mismatch):

| slice | pass | fail | null |
|---|---|---|---|
| judge | 374 | 251 | 0 |
| resolution | 5 | 7 | 11 |

Header rendered 648 / 379 / 258; PASS tab rendered 374; FAIL tab rendered 251;
All tab rendered 648.

Keyboard: Tab from the search box cycled only `#evlist`, `#qalist`, `BODY`,
`#q` for 14 consecutive steps; `.focus()` on a `.row` left `activeElement` at
`BODY`, the row/controls being non-focusable divs.

All artifacts live in
`.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire3/`
(`api-probe.json`, `counts.txt`, `accessibility.json`, `direct-profile.json`,
`profile-*.txt`, `detail-3bd09208.json`, `artifact-3bd09208.patch`,
`history-before.sha256`, `history-after.sha256`, `launch.json`).

Board rows this fire: `PERF-4`, `JVIEW-008`, `JVIEW-009`,
`DF-GITREINS-POC-57-R2` (minter output and free-id checks in the ticket trail).

Not filed: 320px mobile reading. The final visual-viewport read under the
320px override was 406px and the screenshot showed no list clipping, matching
the control page's browser-side viewport behavior; it is not a product defect
at this evidence level. Idle-host latency samples were not captured.

## Fire 4 — resolve arm anchors

- Resolve wall time / Jev round-trip attribution: evidence bundle
  `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire4/`
  (time-cold.txt / time-warm.txt / time-unresolved.txt = `/usr/bin/time -v`
  raw captures; profile-resolve.txt = cProfile, ordered by cumulative time;
  the 15.7 s `select.poll` line is the mechanism, quoted, not invented from
  an aggregate).
- Bundle-manifest pollution (row DF-GITREINS-RES-1):
  `resolve-cold.json` manifest lines 5-30 carry `build/lib/` paths for
  engine/fingerprint.py, engine/pipeline.py, engine/judge.py,
  engine/evaluator.py; `resolve-unresolved.json` repeats it with
  `build/lib/gitreins/cli.py` and `build/lib/gitreins/serve.py`. Control
  fact: `git ls-files build/` is empty and
  `git check-ignore build/lib/engine/fingerprint.py` confirms IGNORED.
- Verdict-band control: `resolve-unresolved.json` (UNRESOLVED, 0.22,
  missing_kind=implementation, exit 1) is the negative arm against the two
  RESOLVED verdicts (0.89 / 0.85, exit 0).

## Fire 5 anchors (2026-11-30, same tick)

- Why `.gitreins/config.yaml` can never appear in a bundle:
  `engine/resolution.py:497 _EXCLUDED_DIR_PARTS` = {`.git`, `.venv`, `venv`,
  `node_modules`, `__pycache__`, `.gitreins`, `sandbox`}; `is_excluded_path`
  (:502) is a hard floor "not a preference" per its docstring — the bundle
  leaves the host for OpenRouter → TypeSafe. The design is right; the gap is
  that a question naming such a path gets UNRESOLVED with no mention of the
  exclusion (DF-GITREINS-RES-2).
- The honest control pair (evidence bundle fire5/):
  `mcp-resolve-transcript.json` = UNRESOLVED 0.18, manifest cites the caller's
  own probe script (lexical match on the quoted path);
  `mcp-control-transcript.json` = RESOLVED 0.98 with exactly the named file —
  seeding works, the miss is exclusion-specific, not a general seeding fault.
- Abstain contract live proof: `abstain_cold.out` / `abstain.json` — console
  reason/fix and the three `abstain_*` JSON fields agree with
  `docs/onboarding.md:170` and `docs/mcp-api.md:494`; the cited
  `jev-resolution-gate.md §9` exists (line 190, POC-35 fixed).

## Fire 6 anchors (2026-11-30, same tick)

- Why two of operator's 139 records never render: `gitreins/serve.py:82`
  `_HASH_RE = ^[a-f0-9]{4,16}$`; `serve.py:415-431 _load_day_verdicts`
  `continue`s past any day subdirectory whose name fails it (`:423`), and
  `serve.py:447 load_verdict` applies the same regex to the URL segment, so the
  same rule both hides the row and 404s its detail. Contrast
  `docs/judgment-viewer.md:210` "Unparseable or non-matching entries are
  skipped, never guessed" — the skip is documented, the silence is not.
- Census arithmetic (evidence `reconcile-verdicts.json`): disk
  `find <repo>/.gitreins/history -name verdict.json` = 139; served
  `curl /api/stats | .total` = 137 = `passed 83 + failed 54`; the two missing
  are `2026-11-22/3402865f-token-cap-partial` and
  `2026-11-28/29dedd97-canonical`, both `"superseded_by": null`,
  `passed: false`, full verdict shape. Served-but-not-on-disk = `[]`.
- Fleet census (`hash-dir-census.json`): 271 checkouts scanned, 45,771
  `verdict.json` on disk vs 45,669 served by the regex rule, 102 hidden in 55
  projects. Per-project samples: gitreins 655/652/3, duckbrain 500/491/9,
  task-router 365/358/7, musterflow 163/157/6, operator 139/137/2.
- `--repo` contract raw captures: `A-root.stats.json` (137),
  `B-inside.stats.json` (137, path normalised), `C-plain.stats.json` (137,
  `board.configured:false`), `D-missing.{stdout,stderr}` (exit 2, no bind),
  `E-default.stats.json` (652 — proves no cwd leakage into A/B/C),
  `banner-port0.txt` (`--port 0` → `http://127.0.0.1:39527/`).
- Evidence-route control (`evidence-route-probe.json`): every artifact listed
  in a verdict's `declared[]` served 200 with matching byte counts; records
  with `declared: []` hold only `summary.md` + `verdict.json`; traversal path
  → 400 `{"error": "use /api/verdicts/<date>/<hash>/<artifact>"}`. No finding.
- Perf sanity, not filed: `/api/stats` 0.300 s cold / 0.248-0.290 s warm on the
  139-record clone, boot 0.853 s, at loadavg 48-57 on 16 cpus. Fire 3's PERF-4
  already owns the full-history rescan cost.
- Source-repo immutability: `/home/kara/operator/.gitreins` tree sha256
  `80a900d8…` before and after; the corpus came from
  `git clone --shared /home/kara/operator` in
  `~/.hermes/cache/scratch/gitreins-dogfood-fire6/operator-ext`
  (139 records, 15 MB, 5/5 sampled verdicts byte-identical).


