# Evidence — fire 6, tick gitreins-dogfood-2026-11-30-22-01-19

Arm: the documented **"Browsing another project"** contract of `gitreins serve`
(`docs/judgment-viewer.md` §Usage, §Browsing another project, §API contract),
driven against an EXTERNAL checkout with a real 139-verdict corpus (`operator`),
launched from cwd `/home/kara/gitreins` (a 652-record repo) so any cwd leakage
would show up as the wrong record count.

Binary: `/home/kara/gitreins/.venv/bin/gitreins` 0.22.0 == repo == `github/main`
`15206954`. Host loadavg 48-57 on 16 cpus throughout.

| file | what it is |
|---|---|
| `commands.txt` | the exact commands, the case summary, and the port-0 banner command |
| `serve-external-summary.json` | machine copy of every case (argv, boot s, stats, verdicts, tasks, exit) |
| `A-root.*` | `--repo <external root>` stats JSON + stdout/stderr |
| `B-inside.*` | `--repo <path inside it>` (normalisation promise) |
| `C-plain.*` | `--repo <plain non-git dir holding .gitreins/history>` |
| `D-missing.*` | `--repo <missing path>` refusal: exit 2, never binds |
| `E-default.*` | control: no `--repo`, cwd = the gitreins checkout |
| `reconcile-verdicts.json` | the 137 rows the viewer serves (row keys: branch/date/hash/n_criteria/pass_class/passed/task_id/tier1_passed/title/worktree) |
| `reconcile.stdout.log`, `reconcile.stderr.log` | reconciliation run output |
| `hash-dir-census.json` | fleet-wide census: 45,771 verdict records on disk, 45,669 served, **102 hidden** across 55 of 271 checkouts |
| `evidence-route-probe.json` | per-record manifest vs servable artifacts on two corpora |
| `banner-port0.txt` | the `--port 0` banner (real port printed) |

## What held (each is a documented promise, verified live)

- `--repo <root of another checkout>`: served `operator-ext`'s 137 rows, not the
  652 rows of the cwd repo. Boot 0.853 s; `/api/stats` 200 in 0.300 s cold,
  0.248/0.265/0.290 s warm; `/api/tasks` returned the external board's 88 rows.
- `--repo <any path inside it>`: `<ext>/cmd` normalised to the work-tree root
  (`repo: operator-ext`, `path: <ext>`).
- `--repo <plain directory, not a git repo, holding .gitreins/history>`: browsable;
  `/api/tasks` answers `200 []` and `stats.board` carries `configured:false` plus
  `fleet board not configured; run in a fleet-managed checkout or create
  .coding-hermes/board/` — exactly the documented shape.
- `--repo <missing path>`: refused before binding, `exit 2`, stderr
  `error: --repo is not a directory: <path>`; the port never opened.
- `--port 0`: banner prints the real bound port (`http://127.0.0.1:39527/`).
- Evidence route: every artifact a verdict DECLARES served `200` with real bytes
  (e.g. `2026-11-30/ea239421` patch 35,050 B + worktree 26,620 B; GR-214 patch
  100,219 B); an undeclared name never appears; a traversal-shaped path answers
  `400 {"error": "use /api/verdicts/<date>/<hash>"}`.
- Negatives: unknown date/hash `404 {"error": "not found"}`, malformed path `400`.

## What did not hold

The corpus holds **139** `verdict.json` records; the viewer reports
`total: 137` (`passed 83 + failed 54`), with no field, no console line and no UI
text saying two records were skipped, and both are unaddressable by URL
(`load_verdict` rejects any dir name that is not `^[a-f0-9]{4,16}$`). The two
records are `2026-11-22/3402865f-token-cap-partial` (OPERATOR-046, passed=false)
and `2026-11-28/29dedd97-canonical` (OPERATOR-026) — product-shaped verdicts
(`stages`, `items`, `job_id`, `pass_class`, `superseded_by: null`), i.e. real
graded runs whose directory was renamed by a lane to preserve them. Population on
this host: 102 such records across 55 of 271 checkouts (gitreins 655 on disk /
652 served, duckbrain 500/491, task-router 365/358, musterflow 163/157).
`docs/judgment-viewer.md:210` documents "non-matching entries are skipped, never
guessed" — the skip is by design, the SILENCE is not.

No slip-through record is logged for this: no verdict ever graded the record
census, so it is a normal Step-4 finding (row `JVIEW-010`), not a leak.

## Hygiene

- `find /home/kara/operator/.gitreins … sha256sum` identical before and after
  (`80a900d8…`): the live project was never touched; every server ran against the
  scratch clone / scratch plain dir.
- Every server was torn down by process group; each case records
  `port_open_after_stop: false`.
- Empty `*.stdout.log` files are honest: the banner is block-buffered when stdout
  is a pipe and SIGTERM arrives before a flush. It was re-captured separately
  (`banner-port0.txt`) rather than inferred.
- No code was modified by this lane; no board status other than the new row; no
  repo visibility or permission change.
