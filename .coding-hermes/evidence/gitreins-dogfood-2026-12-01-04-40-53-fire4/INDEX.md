# gitreins dogfood — tick gitreins-dogfood-2026-12-01-04-40-53, fire 4 (records-only)

Receipt for a DUPLICATE delivery of an already-walked tick. No product arm was re-run:
the shipping surface is byte-identical to fire 1's walked tree, so re-driving it would
measure the host, not gitreins.

## Identity

- Scheduler label: `gitreins-dogfood-2026-12-01-04-40-53`
- Deliveries censused (`agent.turn_context`, history=0, session
  `a3255ce2-5260-4c29-ac62-e5fafbe5d6c0`, platform api_server), host-local -05:
  1. 2026-11-30 23:41:00 (fire 1 — MCP consumer arm, commit 88eec061)
  2. 2026-12-01 00:28:35 (fire 2 — records-only, 863fa7b0)
  3. 2026-12-01 01:02:45 (fire 3 — records-only, 70c25759)
  4. 2026-12-01 01:14:15 (fire 4 — this receipt)
- Tested tip: `70c25759f49907335f388b0371041bd7bc424180` == `github/main`, parity `0 0`
- Scheduler row: `gitreins-dogfood` Enabled=true, `disabled_at` empty at delivery

## Product delta

```
git diff --stat 50774fa4..HEAD -- engine gitreins gitreins_mcp pyproject.toml setup.cfg Makefile action.yml .github
   (no output)
git diff --name-status 50774fa4..HEAD
   M .coding-hermes/dogfood-log.md
   A .coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53-fire2/INDEX.md
   A .coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53-fire2/commands.txt
   A .coding-hermes/waves/gitreins-foreman-2026-12-01-03-03-08.json
   A .coding-hermes/waves/gitreins-foreman-2026-12-01-05-13-20.json
```

## Records correction carried forward

Fires 2 and 3 wrote "install surface byte-identical from the battery tree d8404673".
True for the SHIPPING surface; not over the full allowlist, which includes `tests/`:

```
git diff --stat d8404673..HEAD -- engine gitreins gitreins_mcp tests pyproject.toml setup.cfg Makefile action.yml .github
   tests/test_usage_docs.py | 138 +++++++++++++++++++++++++++++++++++++++++++++
git log --oneline -1 --diff-filter=A -- tests/test_usage_docs.py
   0c513d01 docs: fix gitreins-usage skill to advertise live dot-named MCP tools (DF-GITREINS-POC-106)
```

A test-only addition changes neither the package nor installability, so the install-coverage
conclusion stands; the earlier phrasing over-claimed its range.

## Board (re-proven at the remote tip, not inherited)

```
git show github/main:.coding-hermes/board/tasks.jsonl  -> 720 rows
distinct ids 720, duplicate id classes 0
DF-GITREINS-MCP-1  pending / worker_status pending / worktree null / branch null / 2026-12-01T05:17:11Z
DF-GITREINS-MCP-2  pending / worker_status pending / worktree null / branch null / 2026-12-01T05:17:11Z
paired task_created events: 1794171000000000320, 1794171000000000321
```

## Anchors re-read at this tip

```
grep -n ping gitreins_mcp/server.py      -> only "typing" (19) and "skipping" (767); no protocol-ping branch
grep -n ping docs/mcp-api.md             -> 254, 560: "LLM not configured — skipping evaluation" only
Judge( occurrences                        -> server.py:187, 581, 1116, 1280 (no repo guards arg)
_guard_manager_for                        -> defined server.py:872, used 847 and 948 (guard.run path)
.gitreins/config.yaml                     -> test_timeout 900 (23), hook_timeout 1020 (29)
```

`grep -c ping docs/mcp-api.md` answers 2, both from the word "skipping" — a bare count reads
as a contradiction with "ping is undocumented"; the token is absent.

## Install leg

Covered by the fire-5 battery, not skipped:

```
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
  29 rows
  working copy sha256  cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6
  committed blob sha256 cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6
```

## Working-tree residue (not this lane's, left unstaged)

Sibling foreman tick 05-13-20 had uncommitted `tasks.jsonl` edits at delivery:
DF-GITREINS-RES-1-R2 (worker_status dispatched -> pending, dispatch-failure note),
INT-FLAKE-13 (-> foreman-direct), RELEASE-029 (foreman_note/updated_at); plus untracked `.vfs/`.
