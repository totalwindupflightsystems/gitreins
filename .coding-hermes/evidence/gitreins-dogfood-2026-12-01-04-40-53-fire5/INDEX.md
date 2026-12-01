# gitreins dogfood — tick gitreins-dogfood-2026-12-01-04-40-53, fire 5 (records-only)

Receipt for the FIFTH delivery of an already-walked tick. No product arm was re-run:
the shipping surface is byte-identical to fire 1's walked tree, so re-driving it would
measure the host, not gitreins.

## Identity

- Scheduler label: `gitreins-dogfood-2026-12-01-04-40-53`
- Deliveries censused (`agent.turn_context`, history=0, session
  `a3255ce2-5260-4c29-ac62-e5fafbe5d6c0`, platform api_server), host-local -05:
  1. 2026-11-30 23:41:00 (fire 1 — MCP consumer arm, commit 88eec061)
  2. 2026-12-01 00:28:35 (fire 2 — records-only, 863fa7b0)
  3. 2026-12-01 01:02:45 (fire 3 — records-only, 70c25759)
  4. 2026-12-01 01:14:15 (fire 4 — records-only + addendum, 57470156 / f6ddbef7)
  5. 2026-12-01 01:23:20 (fire 5 — this receipt)
- Tested tip: `f6ddbef725cb448cb9deb4b46eeff2113bd09140` == `github/main`, parity `0 0`
- Scheduler row: `gitreins-dogfood` Enabled=true, `disabled_at` empty at delivery
- Latest tick row: status `failed`, spawned 2026-11-30T23:40:53-05:00, completed
  2026-12-01T00:31:15-05:00, error `gateway HTTP 502 and exec fallback disabled: gateway POST:
  HTTP 502: timed out`. Deliveries 2-5 arrived after that failed close, so the scheduler
  kept re-dispatching this lane; that is an infra fact, not a gitreins finding (addendum
  committed at f6ddbef7).

## Product delta

```
git diff --stat 0c513d01..HEAD -- engine gitreins gitreins_mcp tests docs/mcp-api.md pyproject.toml setup.cfg Makefile action.yml .github
   (no output)
git diff --stat 50774fa4..HEAD -- engine gitreins gitreins_mcp tests docs/mcp-api.md pyproject.toml setup.cfg Makefile action.yml .github
   (no output)
```

`0c513d01` is fire 1's walked tree; `50774fa4` is the tree fire 1's findings were filed
against. Both shipping deltas are empty, so the earlier real-use walk, tier-2 observation
and perf numbers remain valid for this tip.

## Board (re-proven at the remote tip, not inherited)

```
git show github/main:.coding-hermes/board/tasks.jsonl  -> 720 rows
distinct ids 720, duplicate ids 0
status counts: complete 647, pending 51, blocked 17, in_progress 3, review 2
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
docs/mcp-api.md:573-575                   -> unconditional "guard config is loaded from <workdir>/.gitreins/config.yaml"
engine/judge.py:116                       -> self.guard_config passed into GuardManager
.gitreins/config.yaml                     -> test_timeout 900 (23), hook_timeout 1020 (29)
SUPPORTED_PROTOCOL_VERSIONS               -> server.py:86-93 (2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05)
```

`grep -c ping docs/mcp-api.md` answers 2, both from the word "skipping" — a bare count reads
as a contradiction with "ping is undocumented"; the token is absent.

## Install leg

Covered by the fire-5 battery, not silently skipped:

```
.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl
  29 rows
  working copy sha256  cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6
  committed blob sha256 cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6
```

The shipping allowlist is byte-identical from the battery tree to this tip, so no fresh
battery ran and no SKIPPED-install-bunker row is owed.

## Perf (Step 2b)

Not re-measured on an unchanged shipping tree. Fire 1's numbers still describe the code:
boot-to-ack 676 ms cold / 291 ms warm, `tools.list` 0.31 ms, `task.create` 10-27 ms,
`task.start` 5-19 ms. Nothing a user would notice; no PERF row filed.

## Working-tree residue (not this lane's, left unstaged)

Sibling foreman tick 05-13-20 has uncommitted `tasks.jsonl` / `events.jsonl` edits at this
delivery: GR-175 and DF-GITREINS-POC-106 complete rows, INT-FLAKE-13 set `foreman-direct`,
DF-GITREINS-RES-1-R2 returned to pending with a dispatch-failure note, plus untracked `.vfs/`.
Those bytes are left exactly as found; the records commit below stages only this lane's log
and evidence paths.

## Existing knowledge artifacts (unchanged)

- `docs/dogfood/2026-12-01-integration.md`, `docs/dogfood/2026-12-01-mcp-consumer.md`,
  `docs/dogfood/2026-12-01-install-fire5.md`, `docs/dogfood/diagnostics.md`
- `skills/gitreins-usage/SKILL.md`
- `.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/` (fire 1 probe bundle)
