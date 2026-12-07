# PERF-3-R2-R2 — per-phase split of one guarded commit (evidence artifact for closeout)

Row: PERF-3-R2-R2 (P3, converted 2026-11-28 to the per-phase-split deliverable per branch B).
Producing measurement: sibling tick gitreins-foreman-2026-12-07-03-08-39 (foreman-direct,
fixture /home/kara/.hermes/cache/scratch/perf-fix-rp4scL, gitreins 0.23.0 from the
canonical venv). This artifact is committed so the diff-only tier-2 judge can read the
split in scope; the scratch fixture and traces are 24h-prunable — the tables below are
the durable record (they also live in the row's foreman_note).

## AC1 — the split (one guarded commit, timed + straced in a single invocation, 2026-12-07 03:08-39 tick)

Measured with `strace -f -tt -e trace=execve,wait4 -o split.trace` around
`PATH=/home/kara/gitreins/.venv/bin:/usr/local/bin:/usr/bin:/bin /usr/bin/time -f %e .venv/bin/gitreins guard`
(WALL=6.36 s under strace; loadavg at first-run start 4.96 on 16 cores — recorded, never a pass condition).
Unstressed companion run on the same fixture: 2.43 s, GUARD_RC=0. Method: each time
instant attributed to the deepest active pid; parser at
/home/kara/.hermes/cache/scratch/perf-phase-split.py (scratch).

| Phase | Seconds | Share of 6.36 s wall |
|---|---|---|
| (a) resolution and which-discovery (sh -c/which wrappers probing PATH candidates) | 2.782 | 43.7% |
| runner + pytest interpreter time | 1.444 | 22.7% |
| static analysis (mypy/pyright) | 1.219 | 19.2% |
| scanners (nice) | 0.621 | 9.8% |
| git + hooks overhead | 0.286 | 4.5% |

Raw grep counts on split2.trace (per the recorded CORRECTION in the row note):
`grep -c execve` = 141, `grep -c ENOENT` = 97 (the 138/100 figures in the first pass
were parser-classified successful-execve vs failed-probe, not raw counts).

## AC2 — dominant phase (named with seconds and share)

(a) resolution and which-discovery: 2.782 s, 43.7% of the 6.36 s wall — chosen among the
AC's candidate arms as (a); the mechanism is PATH-probe churn in sh -c/which resolution
wrappers (97 failed ENOENT probes), consistent with PERF-3-R2's original attribution
direction while showing the absolute cost is load-dependent, not a constant defect.

## AC3 — runnable relation

Slice sum 6.352 s vs measured wall 6.36 s = 0.13% deviation (re-verified by program at
2026-12-07T21:38Z: sum=6.352, deviation 0.13%, pass threshold <15%). PASS.

## Closeout-tick re-verification (tick gitreins-foreman-2026-12-07-21-09-28)

The AC's verification command re-run live at 21:35Z against the surviving fixture as-is
(staged textkit edit preserved from the measuring tick):

`cd /home/kara/.hermes/cache/scratch/perf-fix-rp4scL && PATH=/home/kara/gitreins/.venv/bin:/usr/local/bin:/usr/bin:/bin /usr/bin/time -f '%e' /home/kara/gitreins/.venv/bin/gitreins guard`

Result: exit 0, wall 2.95 s, loadavg at run start 10.77 (16 cores), all four Tier-1
lanes substantive (secrets clean, lint ok, tests full PASS, static_analysis clean; the
known interpreter-selection warning appears — informational only). This reproduces both
the 03-08-39 companion run (2.43 s, rc 0) and the PERF family baseline (0.21.0-era
1.30-1.47 s calm-load / 3.84 s median at loadavg ~30), confirming the family's
conclusion: no PATH-scaling mechanism, cost is load-dependent.

## No code change shipped

This row is a measurement/verification deliverable (verify-at-HEAD per the PERF family's
own PM notes); no product change was made or is owed here.
