# GitReins dogfood — 2026-11-30 (tick `gitreins-dogfood-2026-11-30-22-01-19`)

Verdict: **OK — usable end to end, but two trust seams found.** A consumer repo can
install, init, create a task, run the second-pass judge, and commit through the
hook with the documented commands alone. Two new defects filed: `DF-GITREINS-POC-105`
(the judge's tier-1 coverage marker can still lie about a skipped tests lane) and
`DF-037` (a valid grep-style proof is rejected by the criteria validator).

## Promise

"GitReins lives inside your git repository as a quality harness … agentic evaluator
… hooks that ensure nothing bypasses the quality gates" (README @ `ce843ef1`).
Null hypothesis: a fresh consumer repo can run the whole happy path —
`install` → `init` → `task create` → implement → `guard` → `task complete` → `git
commit` — with no workaround beyond the documented `uv sync`.

## Consumer run (scratch repo `slugkit`, `gitreins 0.22.0` from `.venv` at `ce843ef1`)

Steps, all timed warm on an idle lane:

| step | result | time |
|---|---|---|
| `gitreins install` | 17 `.gitignore` entries, pre-commit + pre-push, manifest | 0.24 s |
| `gitreins init` | `python3 -m pytest` + static analysis, explicit timeout pair | 1.02 s |
| `gitreins config-validate` after `review.second_pass: true` | OK | <0.3 s |
| `git add -A && git commit` (setup) | DEGRADED PASS (lint/tests skips: config-only diff) | 0.99 s |
| `gitreins task start T-SLUG` | in_progress | <0.2 s |
| `gitreins guard` on the staged 4-file feature | tests/lint/secrets/static all green | 2.72 s |
| `gitreins task complete T-SLUG` (tier-1 + tier-2 judged) | Overall PASS, verdict saved `95ada9ea` / history dir `644a7002` | 43.67 s |
| `git commit` through the hook | Tier-1 PASS, feature commit `e4120e2` | 3.26 s |
| `gitreins task list` / `gitreins report` | task complete, 1 verdict, 100 % pass | <0.5 s |

Second-pass review (GR-247-era) was genuinely live: the verdict carries
`review.summary`, `review.review_state.emitted/carried/summary` (this diff had
zero findings, so the receipt is empty rather than omitted) and the fresh
`not_reviewed` block ("full coverage — all four changed files read in full…").
The graded shape is exactly the contract GR-214/GR-247 intended.

## What still fails the promise (filed)

1. **`DF-GITREINS-POC-105` — the tier-1 coverage marker can lie about a skipped tests
   lane.** In the same passing verdict, `stages.tier1` was recorded as
   `passed=true, coverage=secrets+lint+tests`, `degraded` and `skipped_steps` absent
   — while `steps[tests].data.skip_reason` says pytest was not installed in the
   resolved interpreter. The human console shows `~ tests: skipped`; a JSON reader
   (the only consumer of the POC-16/TRUST-001 contract) sees a full tier-1 pass.
   Root cause: `_run_script_step` writes `data["skipped"]=True` on the
   runner-missing / no-tests-collected paths, but `_record_runtime_skips` only
   folds `degraded`, skip sentinels, budget timeouts and the contention
   `skipped_tests` marker. The tests-skip marker never reaches the stage record.
2. **`DF-037` — a valid `grep -n … README.md` proof warns as "missing proof".**
   `task create` warned `criterion 3 is missing proof` on a criterion whose PROOF
   is a shell command with no `/` and no `::`. The validator's command-shape test
   is too narrow (backticks not stripped, `grep`/`awk`/`node` not whitelisted),
   so a perfectly runnable proof is mislabelled as prose. Warning-level UX; the
   task still completes. (Same call accepted the two pytest proofs that carry
   `tests/::`, so the detector's shape is the only difference.)

Not a new finding (recurrence of `DF-GITREINS-POC-63-R2-R2`, already filed): `install`
still writes both hooks and 17 `.gitignore` entries while the onboarding text says
"exactly eleven" / pre-commit only. Not re-filed; cite that row.
`init` also did not pick `uv run pytest` even though `uv` is on PATH in this tree —
that is the intentional root-layout rule (DF-002/DF-017) and the console note names it;
README §Configuration still reads as "uv whenever PATH has it". Not filed separately;
if a docs reader wants precision, it belongs in the same README touch as the
install-manifest row.

## Performance (Step 2b)

Same repo, warm, idle lane:

| op | time |
|---|---|
| `gitreins guard` (init-only tree) | 1.15 s |
| `gitreins guard` (staged 4-file feature) | 2.72 s |
| `git commit` through the hook (feature) | 3.26 s |
| `task list` / `report` | <0.5 s |
| `task complete` (tier-1 + tier-2 judged, 3 criteria + second pass) | 43.67 s |

Nothing outside the judge is slow enough for a user to feel on this shape; the
sub-3.3 s guard/commit is not a finding. the 43.67 s judged pass is slower by an
order of magnitude but is the evaluator's actual work (6 LLM turns + second-pass
review + fix-verification), not a fixable cold/warm delta on a tiny repo; no
flamegraph was justified and no PERF row is filed. The 2026-11-24 sub-second
measurements still describe the guard path.

## Install leg (ephemeral bunker — NOT skipped) — install-PROVEN, `ci-act` FAIL

`bunker-qa.sh launch /home/kara/gitreins --server bunker-mvp --keep` → agent
`2a186835` @ `bunker-mvp` at `HEAD ce843ef1`. 29 evidence rows, persisted under
`/home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z` (outside the repo),
sha256 `c10f6191b4de02e26cf469972c2bf34231d6a83e2d9715b9afcdc9f6444d695f`.

| cell | verdict |
|---|---|
| `fresh-install` | OK — gitreins 0.22.0 pip-installs cleanly from the synced clone |
| `lint` | OK — `ruff check .` rc=0 |
| `tests` | OK — `pytest -x -q` rc=0 |
| `upgrade` | OK — pip `gitreins==0.21.0` → HEAD clean |
| `chaos-disconnect` | OK — suite fails fast (rc=2) under the cut |
| `chaos-resource` | PASS — suite survives the 3 GiB memory cap |
| `chaos-errorpath` | OK — `gitreins guard` refuses missing config with the named fix, rc=1 |
| `docker-deploy` / `chaos-shutdown` | SKIPPED — controller-side safety gate (live Hermes host) |
| `chaos-corruption` | N/A — repo has no db/state files in scope |
| `ui-probe` | N/A — no web UI detected |
| `ci-pass` / `ci-act` | FAIL — `act` rc=1 while attempting Python setup; **act/CI-sim limitation, not a product claim** (hosted CI is the authority) |

Same `act` failure class the 2026-11-24 battery hit (`No space left on device` there;
`Version 3.10 was not found in the local cache` here). No new row filed for it this
fire; it is not a product surface.

## What a new user needs that the docs don't front-load

- `guards.test_command` is interpreter-sensitive: the smart default is
  `python3 -m pytest`, which means the *first* `python3` on PATH decides whether the
  tests lane runs at all. On a uv-managed repo set
  `guards.test_command: "uv run pytest -x --tb=short"` (or add `pythonpath` and
  accept the `python3` path) yourself unless you want the interpreter walk.
- `task complete` runs tier-1 *first* and prints the `evaluator: tier-2 evaluating…`
  heartbeat — good; but the tier-1 `coverage` marker in the verdict can still claim
  `secrets+lint+tests` when the tests lane skipped. Read `steps[].data.skip_reason`,
  not the `coverage:` field, until `DF-GITREINS-POC-105` lands.
- The criteria validator rewards `tests/x.py::test_y` and `foo/bar.py` paths; a
  bare `grep … README.md` proof currently warns (DF-037). Prefer pytest paths in
  criteria until that lands.

## Left behind in the repo

- `docs/dogfood/2026-11-30-integration.md` (this report) and
  `docs/dogfood/diagnostics-2026-11-30.md` (evidence pointers + the two filed rows).
- `skills/gitreins-usage/SKILL.md` addendum items 27/28 + version bump.
- Board rows `DF-GITREINS-POC-105` and `DF-037` on `.coding-hermes/board/tasks.jsonl`
  (minted with `board_next_id.py`; verified free before write).
- Dogfood-log entry for tick `gitreins-dogfood-2026-11-30-22-01-19`
  (in `.coding-hermes/dogfood-log.md`; fire 3 appends below).

## Fire 3 — serve surface (same tick; drove the one untested arm)

After fire 1/2, product HEAD stayed `ff467f43` (the two later tick commits
`443ad297` / `a3fba8bc` are board/manifest records only). Fire 3 ran the actual
judgment browser against this repo's real history (2088 history files,
71,182,662 bytes at start) via
`.venv/bin/gitreins serve --repo /home/kara/gitreins --host 127.0.0.1 --port 18761 --project gitreins`
(pid 3748126; `/health` boot 0.470 s).

The surface works end to end: browse the 648-record store, search, filter, open
a verdict detail, read criteria/tier output/board/QA/telemetry panels, and load
the manifest-declared worker evidence. API contract negatives held (unknown
verdict 404, undeclared evidence 404, traversal 404, malformed route 400).

Findings this fire (all file evidence in
`.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire3/`):

| row | finding | priority |
|-----|---------|----------|
| `PERF-4` | serve re-reads the entire verdict history per request — one detail click re-parses all 648 records (`load_usage`, CPU 0.351 s / 1946 opens; detail HTTP 3.079 s, warm stats median 1.558 s under loadavg 90-100) | P3 |
| `JVIEW-008` | verdict rows and All/PASS/FAIL tabs are pointer-only divs; Tab never reaches them (`accessibility.json`) | P3 |
| `JVIEW-009` | GR-202 `Landed commit patch` serves the unrelated `ce843ef1` docs-commit, not the actual fix (`3a1ea06f`) | P3 |
| `DF-GITREINS-POC-57-R2` | header 379/258 vs. PASS/FAIL tabs 374/251 and 11 neutral resolution records are unexplained | P3 |

Not filed: 320px mobile reads as no visible clipping (the 87px scroll probe
resolved to viewport resize behavior and visual viewport 406 px after the
browser resize; control page held 320 px exactly). Idle-host latency numbers
were not captured; the CPU cost itself is filed instead.

## Fire 3 record — what is left behind in the repo

- `docs/dogfood/2026-11-30-integration.md` (same tick, fire 1 + fire 3 sections)
  and `docs/dogfood/diagnostics-2026-11-30.md`.
- `skills/gitreins-usage/SKILL.md` addendum items 30-33 (serve usage).
- Board rows `PERF-4`, `JVIEW-008`, `JVIEW-009`, `DF-GITREINS-POC-57-R2`
  (fire 1/2 already left `DF-GITREINS-POC-105`, `DF-037` and
  `DF-GITREINS-POC-106`); minted with `board_next_id.py`, verified free before
  write, `boardctl validate` OK.
- Evidence dir `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire3/`.
- Unverified this fire: the resolved/Jev gate (still unchanged code path; fire 1
  judged PASS through judge, but the separate `resolve` command was not driven),
  idle-host latency, mobile clipping (not a finding at this evidence level).

## Fire 4 — the resolve/Jev gate arm (2026-11-30)

Fire 4 answered the clause the fire-3 section left unverified by actually
driving `gitreins resolve` — the surface a real user gets when the docs send
them to `docs/jev-resolution-gate.md` and their repo has
`resolution.enabled.cli: true` (as this repo's does). The real-user surface is
the pipx CLI, `gitreins 0.22.0`, which equals the repo version and the remote
tip.

**What worked exactly as documented.** Three questions against the real repo:

```
gitreins resolve "Where is the nested-repository fingerprint
  allow_nested_repositories flag validated?"    # -> RESOLVED, p=0.89, exit 0
gitreins resolve "Where is allow_nested_repositories validated?"
                                                # -> RESOLVED, p=0.85, exit 0
gitreins resolve "Where does gitreins implement the flux capacitor
  charge controller firmware for the Delorean ECU?"
                                                # -> UNRESOLVED, p=0.22,
                                                #    missing_kind=implementation, exit 1
```

`--json` gives a verdict object a script can branch on (verdict, probability,
missing_kind, evidence_quality 0-3 legend, manifest with per-file provenance
and bytes). The fail-closed contract holds: the nonsense question returns an
honest UNRESOLVED and exit 1 instead of a hallucinated file.

**What a real user hits first: latency.** Wall time 15.45 s cold / 12.71 s
warm / 13.87 s for the unresolved run (max RSS ~52.6 MB) at loadavg 37 on 16
cpus. cProfile over the unmodified CLI puts 15.7 s of the 17.1 s run inside
`select.poll`, 0.105 s in the TLS handshake, and everything else well under
1.5 s: the wait is the remote Jev evaluator round-trip (typesafe/
jev-1.13-20260917), not local compute. Budget ~15 s per resolve and do not
expect the local part to show up in a flamegraph.

**What broke the trust of the output (DF-GITREINS-RES-1, P2).** In all three
manifests, real source files are cited under their stale `build/lib/**` copies
(10/10 and 11/11 entries affected in the resolved runs: `build/lib/engine/
fingerprint.py` sits in the manifest next to the identical ignored source copy
pair `engine/pipeline.py`/`engine/evaluator.py`/`engine/judge.py`/`gitreins/
cli.py`/`gitreins/serve.py`). `build/` is git-ignored and untracked; the
citations claim `provenance=ast_exact` for generated residue, double-count the
bundle's token budget, and are byte-identical today only because the tree
happens to be clean. A user quoting the verdict's evidence in a review can be
pointed at a stale file with no warning. Fix direction: exclude ignored/
derived directories from bundle selection, or dedupe by content hash preferring
the real tracked source.

Evidence: `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire4/`
(three resolve JSON verdicts, three `/usr/bin/time -v` captures, cProfile
text).

## Fire 5 — disabled-surface abstain + MCP resolve (same tick, 2026-11-30)

Arms fire 4 left un-driven, walked on a fresh scratch repo (pipx 0.22.0 ==
repo == remote tip; `gitreins init` ships all four resolution surfaces
false):

1. **Abstain path is exact and fast.** `gitreins resolve` on a surface-shipped
   config fails closed with exit 1 in 0.62 s cold / 0.33 s warm: Verdict
   ABSTAIN, reason names the exact key and the config's absolute path, and the
   Fix line carries the enable key, the per-surface independence warning, a
   runnable `gitreins preflight` example, and the docs pointer — which cites
   `docs/jev-resolution-gate.md §9`, and that section exists (line 190). The
   09-23 POC-35 "nonexistent §9" defect is fixed in 0.22. `--json` mirrors the
   contract as `abstain_reason` / `abstain_detail` / `abstain_action`.
2. **Per-surface granularity holds.** With only `mcp: true`, the cli surface
   still abstains (exit 1, 0.42 s) — surfaces switch independently.
3. **MCP `context.resolve` works end-to-end.** stdio JSON-RPC: initialize
   echoed 2025-06-18, 15 tools, real remote verdict from
   typesafe/jev-1.13-20260917 in 0.99 s.

**Finding DF-GITREINS-RES-2 (P2): question-named egress exclusions are
silent.** Asked the scratch repo "Is the resolution gate enabled for the mcp
surface in .gitreins/config.yaml" — a file that exists with the answer in it —
and got UNRESOLVED 0.18 `missing_kind=none` with a manifest citing an
unrelated file (the caller's probe script, which merely quotes the path) and
no disclosure that the named file was never eligible. Mechanism:
`engine/resolution.py:497 _EXCLUDED_DIR_PARTS` includes `.gitreins`;
`is_excluded_path` (:502) hard-drops it before trace/assembly. Correct secrets
posture, honest fail-closed verdict — but silent about the named miss.
Control pair pins it: a question naming a NON-excluded file resolves RESOLVED
0.98 with exactly that file in the manifest. Config on/off questions — every
onboarding question names this file — systematically answer UNRESOLVED with
plausible-but-unrelated evidence. Fix direction: when the question text names
a path `is_excluded_path` (or `egress_exclude`) excludes, surface it
(`named_excluded_paths` on the verdict object / `missing_kind=egress-excluded`
/ a clip_disclosure-class console line), on both CLI and MCP.

Unfiled observation: the mcp-server stderr banner claims "protocol
2025-11-25 (negotiated per client request)" while the initialize response
echoed this client's 2025-06-18 — response contract correct, banner
decoration disagrees.

Perf: abstain sub-second (nothing to file); MCP resolve 0.99 s tonight at
loadavg ~39 vs fire 4's 12.7-15.4 s CLI resolve yesterday — same remote-bound
mechanism, variance is remote-side, confirming no local hot path.

Evidence: `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire5/`
(abstain cold/warm/granularity captures, `--json` verdict, config block, both
MCP transcripts).

## Fire 6 — `serve --repo` on another checkout, and the record census (same tick, 2026-11-30)

The one documented serve surface fire 3 left un-driven: "Browsing another
project" (`docs/judgment-viewer.md:22-71`). Driven against a real second
checkout rather than a fixture — `/home/kara/operator` (139 verdict records,
tracked `.gitreins/history`, HEAD `c2516401`), cloned with `--shared` into
scratch so the source repo is never written. Every server below was launched
from cwd `/home/kara/gitreins`, whose own history holds 652 records: any cwd
leakage would have shown as the wrong total.

**The contract holds, all four shapes.**

| case | invocation | result |
|---|---|---|
| A root | `--repo <operator-ext>` | total **137** (83 pass / 54 fail), `/api/tasks` 88 rows, boot 0.853 s, stats 0.300 s cold / 0.248-0.290 s warm |
| B path inside | `--repo <operator-ext>/engine` | identical 137, `repo` normalised to the work-tree root |
| C plain non-git dir | `.gitreins/history` in a bare directory | browsable, 137 rows, `stats.board.configured:false` + `fleet board not configured` message, `/api/tasks` 200 `[]`, 139 usage judgements all unattributed |
| D missing path | `--repo <does-not-exist>` | exit **2**, `error: --repo is not a directory: …`, `/health` never answered |
| E control | no `--repo` (cwd gitreins) | total **652** / 382 pass / 259 fail / resolution 27, tasks 713, cold 1.492 s |

`--port 0` also prints the real port it bound (`http://127.0.0.1:39527/`).
The evidence route served every *declared* artifact 200 with plausible sizes
(`patch` 35050 B, `worktree` 26620 B on `2026-11-30/ea239421`; 100219 B on the
GR-214 record), `declared: []` records correctly expose only
`summary.md`/`verdict.json`, and a traversal-shaped path returns 400. Negatives
behave: `<date>/badhash` → 404 `{"error": "not found"}`, malformed route → 400.

**What a real user cannot see (JVIEW-010, P3).** The corpus holds **139**
verdict records; `/api/stats` reports **137** — and nothing anywhere says two
were dropped. No `skipped` field on the stats object, no console line at boot,
no UI text; the two records are also unaddressable by URL
(`/api/verdicts/<date>/<hash>` → 404) because the name rule that filters the
list also validates the detail route. Mechanism:
`gitreins/serve.py:82 _HASH_RE = ^[a-f0-9]{4,16}$` gates the day scan
(`_load_day_verdicts`, :415-431, `continue`s past non-hex names) and gates
`load_verdict` (:447). The two hidden records are ordinary product-shaped
verdicts — `2026-11-22/3402865f-token-cap-partial` (task `OPERATOR-046`,
`passed:false`, ships `commit.patch` + `worktree.patch`) and
`2026-11-28/29dedd97-canonical` (task `OPERATOR-026`, `passed:false`) — both
`superseded_by: null`, so this is not supersession being hidden; it is a lane
renaming a directory to preserve it, and the viewer reading the rename as
"not a verdict".

**Blast radius, measured.** Applying the viewer's own rule to every checkout on
this host: 271 projects, **45,771** records on disk, **45,669** served, **102
hidden across 55 projects** (gitreins 655/652, duckbrain 500/491, task-router
365/358, musterflow 163/157, crier 661/658, hermes-dagger 802/801, warpfs
458/454, terminal-jail 430/426, chimera-v2 449/448, operator 139/137). Skipping
non-matching entries is *documented* (`judgment-viewer.md:210`, "never
guessed"), and that is the right call; the defect is that the skip is silent
and the count is presented as complete. Fix direction: an additive
`skipped_records {count, names[]}` on `/api/stats` plus one visible line, or
accept `<hash>-<slug>` as an addressable name — either way `total + skipped`
must reconcile with disk.

Judged **not** worth a row: external-browse latency (0.25-0.39 s stats on a
15 MB corpus at loadavg ~50 — nothing a user feels; the O(history) rescan cost
is already owned by fire 3's `PERF-4`), the plain-dir `configured:false` block
(correct and self-explaining), and the 400/404 negatives (correct).

Evidence: `.coding-hermes/evidence/gitreins-dogfood-2026-11-30-22-01-19-fire6/`
(`INDEX.md`, `serve-external-summary.json`, `A-root`..`E-default` stats,
`reconcile-verdicts.json`, `hash-dir-census.json`, `evidence-route-probe.json`,
`banner-port0.txt`, `commands.txt`).

Install leg: not owed this fire — the product tree is byte-identical to fire 1's
tested tree (`git diff --stat 9d9862db..HEAD` touches only `.coding-hermes/`,
`docs/dogfood/`, `skills/`, `.gitreins/`), so fire 1's bunker battery
(`~/.hermes/qa/evidence/gitreins/qa-20261130T223027Z`) still stands, and no
SKIPPED-install row is filed.


