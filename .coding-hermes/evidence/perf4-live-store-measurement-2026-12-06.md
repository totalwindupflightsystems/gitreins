# PERF-4 live-store measurement receipt (tick gitreins-foreman-2026-12-06-12-50-19)

Measured 2026-12-06T13:40Z on the live store `/home/kara/gitreins` (752 verdict records)
against the graded PERF-4 tree (`3d1a4a28`, served from the reconstruction worktree
`wt-perf4-rejudge`, venv editable-installed from that tree, `gitreins serve --repo
/home/kara/gitreins --port 8677 --project gitreins`, v0.23.0).

Method: server process run under `strace -f -tt -e trace=openat`; warm-up list request,
then 3 sequential GETs of one detail record (`/api/verdicts/2026-12-06/9b8de507`) and one
`GET /api/stats`; verdict.json openat calls counted from the trace by wall-clock window.

| Probe | verdict.json openat calls |
|---|---|
| Startup + first list (one-time cache build) | 752 (= full store, once) |
| Warm detail GET x3 (window) | **3 total — exactly 1 per request, the requested record only** |
| `GET /api/stats` (window) | **0** |

Route timings (curl time_total): list 0.067s, detail 0.114s / 0.081s / 0.083s, stats 0.103s.

Contrast (pre-fix behavior, per the PERF-4 row diagnosis): a warm detail GET re-opened
every verdict.json — all 752 — on every request (read cost linear in store size).
Post-fix: O(1) per detail request; stats fully snapshot-served.

Trace artifact: `~/.hermes/cache/scratch/perf4-serve.trace` (scratch, pruned after 24h
idle — numbers quoted here are the durable record).
