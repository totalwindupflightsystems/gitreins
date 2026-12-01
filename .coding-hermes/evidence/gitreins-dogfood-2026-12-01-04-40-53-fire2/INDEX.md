# gitreins dogfood — duplicate delivery 2 (records-only)

Tick: `gitreins-dogfood-2026-12-01-04-40-53`
Project: `gitreins-dogfood` (`/home/kara/gitreins`)
Captured: 2026-12-01T05:53:14Z
Disposition: duplicate-fire provenance receipt. No product arm was re-walked, no worker was
dispatched, no board row was filed or closed.

## Why this is delivery 2

`state.db` carries two distinct `user` messages for this exact tick label in session
`a3255ce2-5260-4c29-ac62-e5fafbe5d6c0` (api_server, started 2026-12-01T04:40:58Z):

- 2026-12-01 04:40:58Z
- 2026-12-01 05:28:31Z

The `messages` table stores each of those timestamps twice (rowid pairs); the distinct timestamp
count is **2**, not 4. `agent.log` carries the second delivery's turn context at
`2026-12-01 00:28:35,616` local (-05:00), i.e. 05:28:35Z.

The fire-1 entry lower in `.coding-hermes/dogfood-log.md` says "Census: 1 turn_context delivery".
That was true when fire 1 wrote it and is superseded by this entry, not edited (records-only
correction). Fire 1's product work is committed at `88eec061`; its DuckBrain receipt is
`/dogfood/2026-12-01/gitreins-dogfood-2026-12-01-04-40-53` (`d440e674-3ef5-4409-b3de-94304ed45dfc`).

## Tip and product delta

- At receipt-write time: `HEAD == github/main == 50774fa46d3234b91fd91fcafd15d200264e30c3`.
- At the pre-commit probe: `HEAD == github/main == c103d24f9c7c09f3af9d53f89b728de2ee0fb4d1`.
- `c103d24f` adds only `.coding-hermes/waves/gitreins-foreman-2026-12-01-03-03-08.json` and
  `.coding-hermes/waves/gitreins-foreman-2026-12-01-05-13-20.json` (+84 lines, board records).
- `git diff --stat 0c513d01..HEAD -- engine gitreins gitreins_mcp tests pyproject.toml setup.cfg
  Makefile action.yml .github` is **empty**. The product tree is byte-identical to fire 1's
  tested tree.
- Working tree at close: only untracked `.vfs/` (pre-existing tool residue); no tracked changes.

## Findings re-proven at the current tip (not inherited)

- `DF-GITREINS-MCP-1` and `DF-GITREINS-MCP-2` each appear exactly once in the committed board,
  both `status=pending`, `worker_status=pending`, `worktree=null`, `branch=null`, created
  `2026-12-01T05:17:11Z`.
- Their paired `task_created` events are `1794171000000000320` and
  `1794171000000000321` in the committed `events.jsonl`.
- Board: 720 rows, 0 duplicate task ids.
- Source anchors still stand on the unchanged product tree:
  - `gitreins_mcp/server.py:1647-1651` — unknown-method else-all returns `-32601`; there is no
    `ping` branch.
  - `gitreins_mcp/server.py:872-903` — `_guard_manager_for` loads `<workdir>/.gitreins/config.yaml`.
  - `gitreins_mcp/server.py:1116` and `:1280` — judge paths construct `Judge(...)` without that
    repo guard config.
  - `docs/mcp-api.md:545` and `:573-575` — the documented `-32601` row and the unconditional
    per-workdir guard-config sentence that DF-GITREINS-MCP-2 contradicts.

## Install leg

Covered, not silently skipped: the fire-5 battery's committed ledger is intact at
`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire5-install/evidence.jsonl` —
29 rows, sha256 `cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6`, including
fresh-install OK, lint OK, serial tests OK, upgrade OK. The install surface
(`pyproject.toml`, `setup.cfg`, `Makefile`, `action.yml`, `.github`) is byte-identical from the
battery tree `d8404673` to this tip; no fresh battery was run and no `SKIPPED-install-bunker`
row is owed.

## Performance

Not re-measured on a byte-identical product tree. Fire 1 measured boot-to-ack at 676 ms cold /
291 ms warm, `tools.list` 0.31 ms, `task.create` 10-27 ms and `task.start` 5-19 ms — nothing a
real integration would notice. No `PERF` row.

## Verdict

`PROMISING-BUT-ROUGH` for the MCP surface, unchanged. No new product finding, no row filed, no
worker dispatched, no foreman wake (a foreman wave was live; cooldowns untouched).

No code, board status, visibility, permission or credential state changed by this lane.
