# GitReins dogfood — fire 3 (2026-11-30-22-01-19) — serve UI on the real history

## Run frame

- Tick: `gitreins-dogfood-2026-11-30-22-01-19`, delivery 3 of 3.
- Host: this controller; GitReins `.venv/bin/gitreins --version` -> `gitreins 0.22.0`.
- HEAD at launch/product probe: `ff467f4355e63f896516964a35ebd87efdf4da7d`; later
  sibling commits in the same tick (`443ad297`, `a3fba8bc`) are board/manifest
  records only. `git rev-list --left-right --count HEAD...github/main` = `0 0`.
- Server used: `.venv/bin/gitreins serve --repo /home/kara/gitreins --host 127.0.0.1 --port 18761 --project gitreins`
  (pid `3748126`, boot to `/health` = `0.470s`).
- History shape while browsing: `2088` files under `history/`, `71,182,662`
  bytes including usage/qa artifacts,
  sha256 `0b5ff5e554e05c8d0f5298c6934189dc876e854b670f4b7ae75bdf8fb4d3c63f`.

## What a real user could do without friction (works)

- The browser loaded the live `/` view with `648` listed records, `379/258`
  counters and the spend card.
- Search: `T-SLUG` correctly shows "no judgments match" (that task belongs to
  the scratch consumer repo), while `GR-202` surfaces all three of its runs
  (`16a474f2` FAIL, `3bd09208` PASS, `85fc0f6e` FAIL).
- Clicking a row opens details: task id, title, date/hash, criteria with
  descriptions/proof details, tier-1/2 stage output, board-timeline panel,
  QA ledger panel and per-judgment telemetry.
- The evidence panel loads the artifact only when clicked. In the GR-202
  detail: `Landed commit patch` -> 8,024 B `commit.patch` rendered; no hidden
  extra artifacts, and the API returned the declared byte size.
- API safety contract held: unknown verdict -> 404, undeclared evidence body ->
  404, traversal candidate -> 404, malformed detail route -> 400. Negative
  probes did not expose anything outside `verdict.json`'s own manifest.
- All API calls returned 200; no POST used; browser read-only.

## Performance (measured during the walk)

Exact commands are quoted in `docs/dogfood/diagnostics-2026-11-30.md`; all wall
numbers were captured while host loadavg was ~90-100, so they are the contended-host
upper side, not an idle benchmark. (The probe/profile scripts themselves live in
the session scratch dir and are not committed, to keep the repo's `.py` lint
gate clean; their outputs are here.)

- Session browser path, same load request as the page: `/api/stats` from the
  cold initial load = `827.7ms`.
- Process-level `/api/stats` over the same history: first call `1,469.8ms`,
  warm median `1,558.2ms`, min `1,155.3ms`, max `2,891.6ms` (5 samples,
  fresh process on port `18762`, each call 200 / 542 B).
- `/api/stats` in the original browsing session: cold `658.2ms`, warm median
  `1,384.1ms`, max `5,629.3ms` (5 samples).
- `/api/verdicts` (167,185 B): warm `2,036.6ms / 966.1ms / 471.5ms`.
- `/api/verdicts/2026-11-30/3bd09208` (one detail): `3,078.9ms`.
- Why: `load_usage` reads and parses `verdict.json` for every verdict to attach
  one verdict's telemetry. `direct-profile.json` shows `load_usage` = `0.351s`
  CPU / `0.486s` wall for `648` records, `1946` opens and `2475` JSON decodes
  per call; `list_verdicts` adds another `0.102s` CPU / `0.433s` wall. A single
  detail request costs that whole store scan to find one entry
  (`serve.py:958`), and `/api/stats` pays it again (`serve.py:988-1003`).

## Findings filed this fire

- `PERF-4` — serve re-scans the full history per request; detail page and
  repeated stats/list traffic grow linearly and the detail click re-reads every
  verdict record just to join telemetry.
- `JVIEW-008` — verdict list rows and All/PASS/FAIL controls are not
  keyboard-reachable; `onclick` on non-focusable `div`s means Tab never reaches
  a row or the filter controls.
- `JVIEW-009` — the GR-202 "Landed commit patch" evidence artifact is the
  unrelated later docs-sync commit (`ce843ef1`), while the actual row's fix is
  an ancestor merge (`3a1ea06f`); the UI/docs label does not disclose
  HEAD-vs-fix, so a user auditing the fix opens the wrong patch.
- `DF-GITREINS-POC-57-R2` — header counts vs. PASS/FAIL tabs visibly disagree:
  `379 passed / 258 failed` vs. `374 PASS / 251 FAIL` rows because tabs exclude
  resolution records, and 11 resolution records with no pass/fail outcome leave
  the top cards' sums short of `648` with no UI explanation.

## What was intentionally not filed

- 320px responsive: at the end of the browser session the visual viewport
  widened to `406px` and `documentElement.scrollWidth` read `407`; the 320-wide
  screenshot visibly keeps list content inside the phone width, so the earlier
  ~87px scroll measurement is a browser resize/zoom behavior, not an obvious
  UI clipping defect. Not a finding at this evidence level.
- Idle-host latency numbers: the wall-time samples above carry a large load
  caveat; the CPU cost and file counts in `PERF-4` are the reliable part.

## Artifacts here

| file | what it shows |
|------|---------------|
| `api-probe.json` | the HTTP read-only probe result JSON |
| `stats.json` | the live `/api/stats` payload sampled during the walk |
| `detail-3bd09208.json` | GR-202 detail payload (`evidence.items[0] = patch`, `source: git show ce843ef11404`; patch bytes `8024`) |
| `artifact-3bd09208.patch` | the served 8,024 B `commit.patch` body; sha256 `ea2d2171ad7ed8d144fe7e5bae8b7e79af94b61c4b8066d7d52d9797eaf2dcb9` |
| `counts.txt` | judge vs. resolution pass/fail split that explains the header-vs-tab delta |
| `accessibility.json` | row/tab markup plus actual Tab traversal sequence |
| `direct-profile.json`, `profile-*.txt` | cProfile evidence for the repeated full-history scans |
| `server.pid`, `server.{stdout,stderr}.log`, `server2.*` | server launch/teardown evidence for both serve processes |
| `history-before.sha256`, `history-after.sha256` | store snapshot before/after; the after hash shifts only because the history store gained `aabb62ed` from a sibling judge run during the walk (the UI path is read-only) |

## Notes

- `gitreins serve` ran with `--project gitreins`; the board/tick panels filled
  from this repo's scheduler/board surfaces.
- No code, board rows, records, or git state in `/home/kara/gitreins` were
  modified by this walk. The only repo edits this fire intends are this
  evidence bundle, the dogfood log, and the four board rows it filed for the
  foreman.
