# OPS-GITREINS-002 — verdict-history backup arm (measured 2026-12-02)

- tick: `gitreins-ops-2026-12-02-16-30-47`
- lane: `gitreins-ops` (ops charter: backups / runbooks)
- stand-in workdir: `/home/kara/.hermes/stand-in/pm-lane/gitreins` → `board` symlink resolves to `/home/kara/gitreins/.coding-hermes/board`
- canonical root: `/home/kara/gitreins`
- measured_head: `1205fca5bad43f6835c21b55ffed77d784f3060b` (github/main, fetch rc=0)
- re-entry gate: `git show github/main:.coding-hermes/board/events.jsonl | grep -c 'gitreins-ops-2026-12-02-16-30-47'` → `0` (fresh fire, no predecessor event)

## Finding

The canonical verdict store is `refs/gitreins/history` (non-branch ref, POC-52).
It is current and healthy on this host, but it has **no copy off this host**,
and the operations runbook still names the frozen legacy branch as the backup
target — a command that publishes a two-month-old branch and never carries the
canonical ref.

## Measurements (command → output)

```
$ git rev-parse --verify refs/gitreins/history
b2d945dbc5ecd00c2a8288abb68609d4cbef2dff

$ git log -1 --format='%h %ci %s' refs/gitreins/history
b2d945db 2026-12-01 15:53:33 -0500 verdict: GR-243 — FAIL

$ git ls-tree -r --name-only refs/gitreins/history .gitreins/history/ | wc -l
2334

$ git ls-tree --name-only refs/gitreins/history .gitreins/history/ | tail -3
.gitreins/history/2026-11-28
.gitreins/history/2026-11-30
.gitreins/history/2026-12-01

$ git rev-parse --verify refs/heads/gitreins && git log -1 --format='%h %ci %s' refs/heads/gitreins
6d47cc54a63a2cf8f7253ad56831bc6749b8aad8
6d47cc54 2026-10-02 01:33:49 -0500 verdict: DF-GITREINS-POC-69 — FAIL
(ls-tree of that ref: 711 files, newest date dir .gitreins/history/2026-10-02)

$ git ls-remote github 'refs/gitreins/*'
(no output; rc=0)

$ git ls-remote github | grep -c 'refs/gitreins/'
0
```

So: 2334 canonical history entries through 2026-12-01, of which the only
off-`.git` copy before this tick was zero; the legacy branch on no remote is
711 entries ending 2026-10-02.

## Runbook defect (pre-fix, quoted from disk at measured_head)

```
docs/operations.md:135:
| `.gitreins/history/<date>/<run>/verdict.json` | ... | auto-committed to the orphan `gitreins` branch (`history.storage: git`) |

docs/operations.md:143-146:
git push github main                # board, code, docs
git push github gitreins            # verdict history branch (if not auto-pushed)
```

`engine/persist.py:179` defines `HISTORY_REF = "refs/gitreins/history"` and
`:189` keeps `LEGACY_HISTORY_REF = "refs/heads/gitreins"` read-only for old
repos. `grep -rn '"push"' engine/*.py gitreins/*.py` returns only the metrics
transport (`engine/cli_metrics.py`), i.e. **nothing in the product pushes the
history ref** — the backup is an operator act, and the operator instruction was
stale.

## Changed this tick (bounded, reversible)

1. `docs/operations.md` — backup section now names `refs/gitreins/history`,
   gives a runnable bundle + private-remote command pair, retires the legacy
   push line commented-out with the reason, and records this measurement.
   Table row corrected to the non-branch ref.
2. Host backup taken and verified (new file, nothing overwritten):

```
$ git bundle create /home/kara/backups/gitreins/verdict-history-20261202.bundle refs/gitreins/history
$ ls -lh /home/kara/backups/gitreins/verdict-history-20261202.bundle
-rw-rw-r-- 1 kara kara 6.8M Dec  2 11:54 verdict-history-20261202.bundle
$ git bundle verify /home/kara/backups/gitreins/verdict-history-20261202.bundle
... is okay
The bundle contains this ref:
b2d945dbc5ecd00c2a8288abb68609d4cbef2dff refs/gitreins/history
The bundle records a complete history.
$ sha256sum /home/kara/backups/gitreins/verdict-history-20261202.bundle
561fd0871cf36d15bbc36c9a30920b8ec10528639d137b651df13a0dab1b49dd
```

Residual (why this row stays open): the bundle sits on the **same host**. A
host loss still destroys the only copy. Arm 3 of the acceptance (off-host or
private-remote copy, or an armed recurring backup) is NOT met by this tick.

## Deliberately not done

- No push of `refs/gitreins/history` to `github` (public repo): 2334 verdict
  payloads include diffs and absolute host paths; that surface is Bane's call,
  and the runbook now points at a private remote instead.
- No `pipx` reinstall/upgrade: two live gitreins processes were in flight and
  share the venv — pid 1966890 `gitreins judge QUERY-HTTP-001` (started
  11:40:59, cwd `/home/kara/worktrees/duckbrain-QUERY-HTTP-001`) and pid
  1939430 `gitreins guard --quality-async` (cwd
  `/home/kara/code-factory-wt-cf295b`).
- No worktree reaping (~1.2 GB across 11 `gitreins-wt-*`/`worktrees/*` paths,
  e.g. `gitreins-wt-DFW180` 302M): several belong to other projects
  (chimera-v2 CH-MAINT-015/016, df-warpfs) and the worktree-hygiene cron owns
  that pool.
- No scheduler writes, no lane disable, no destructive cleanup.

## Installed-artifact check (same fire, passed)

```
$ gitreins --version
gitreins 0.23.0
$ pipx list | grep -A1 'package gitreins'
   package gitreins 0.23.0, installed using Python 3.14.4
site-packages/gitreins*.dist-info/direct_url.json → {"url": "file:///home/kara/gitreins"}
```

Byte comparison installed vs checkout: `gitreins` 4/4 py files, `gitreins_mcp`
2/2, `engine` 56/56 — **0 differing**, so the deployed judge engine matches the
published tip (no stale-deploy semantics).

## Acceptance state

| arm | state |
|---|---|
| 1. runbook names the canonical ref and a runnable backup command | MET (docs/operations.md, drift check rc=0) |
| 2. one verified copy of the canonical history ref with a recorded digest | MET (bundle, sha256 `561fd087…`) |
| 3. copy off-host / private remote, or an armed recurring backup | OPEN |
