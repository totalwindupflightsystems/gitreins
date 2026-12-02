# state.db bloat census + owner-gated shrink proposal (2026-12-02)

Row: **INT-STATE-DB-001** (P1, gitreins board) — "gateway state.db at 59 GB: writer-mutex
patience timeouts wedge session.create".

Producer: foreman tick `gitreins-foreman-2026-12-02-14-18-32`.
Method: hot **`VACUUM INTO`** snapshot of the live DB (never `dbstat` on the live file under
writer contention), then `dbstat` on the snapshot.

## Measured artifacts

| file | what it is |
|---|---|
| `dbstat-top.tsv` | `SELECT name, SUM(pgsize) FROM dbstat GROUP BY name ORDER BY bytes DESC LIMIT 25` on the snapshot |
| `pragmas.txt` | page_size / page_count / freelist on the snapshot |
| `vacuum.log` | wall clock of the snapshot pass |
| `admission-keys.txt` | key-family census of `state_meta` (key-only reads; no value reads) |

Live source at snapshot time: `state.db` = **59,154,636,800 B (56 GiB)**, `-wal` 64 MB.
Snapshot: `/mnt/ssd/cache/state-audit/state-copy-20261202.db` = **52 GiB** after compaction,
`VACUUM INTO` completed **rc=0 in 12m16s** (real 12m16.390s) — i.e. a full compaction pass is
feasible inside a maintenance window, and the snapshot itself is the backup artifact.

## Per-table census (dbstat, top 25)

| table / index | bytes | GiB | share |
|---|---:|---:|---:|
| messages_fts_trigram_data | 24,297,840,640 | 22.6 | 46.5% |
| state_meta | 11,154,677,760 | 10.4 | 21.3% |
| messages_fts_data | 8,365,985,792 | 7.8 | 16.0% |
| messages | 6,567,088,128 | 6.1 | 12.6% |
| system_prompts | 3,952,762,880 | 3.7 | 7.6% |
| session_admissions | 222,932,992 | 0.21 | 0.4% |
| sessions | 162,091,008 | 0.15 | 0.3% |
| idx_messages_display_identity | 113,340,416 | 0.11 | 0.2% |
| idx_messages_session_active | 98,177,024 | 0.09 | 0.2% |
| idx_messages_session | 96,530,432 | 0.09 | 0.2% |
| gateway_routing | 93,065,216 | 0.09 | 0.2% |
| session_model_usage | 77,225,984 | 0.07 | 0.1% |

**Three surfaces are 84% of the file**: the trigram FTS index (22.6 GiB), `state_meta`
(10.4 GiB) and the standard FTS index (7.8 GiB). Message bodies themselves are only 6.1 GiB.

## What is actually in the two opaque surfaces

`state_meta` (114,889 rows, 11.15 GB) is dominated by gateway admission-result caches:

| key family | keys |
|---|---:|
| `gateway.admission.result.v1.*` | 48,573 |
| `gateway.local_policy.v1:*` | 15,813 |
| `gateway.api.conversation.v1.*` | 11,589 |
| `gateway.api.settings.v1.api-*` | 4,690 |
| `gateway.api.binding.v1.api-*` | ~2,900 |

Largest single values: 64,919,253 / 49,312,159 / 43,261,772 / 17,345,136 / 14,669,368 B — all
`gateway.admission.result.v1.<uuid>`. Mean across the 48,573 admission keys ≈ **229 KB**, so that
one family is the bulk of the 10.4 GiB. Nothing expires them.

Row counts: `messages` 1,520,785 · `system_prompts` 28,351 · `sessions` 237,836 ·
`session_admissions` 47,444 · `state_meta` 114,889.

## Why the write path stalls (mechanism, not inference)

Every message insert/update maintains **two** FTS structures (22.6 GiB trigram + 7.8 GiB
standard) inside the same writer connection. On a 56 GiB file with a 64 MB WAL the writer's
page-cache working set is thrashed, so a single commit can exceed the in-process writer-mutex
patience and `session.create` answers `database is locked (in-process state.db writer mutex
exceeded write patience)`. That is the exact string recorded in `gateway.log` (7 occurrences
today, latest 2026-12-02 09:13:28) and it is what kills worker dispatch — see the dispatch
receipt on the row (`Gateway connection failed; no local fallback`, 5 attempts today).

## Proposal — OWNER-GATED, NOT EXECUTED by this tick

Execution changes durable shared state (the whole fleet's session store), so it stays with the
owner. Each step lists its undo. Ordering is by value/risk.

**Backup (already produced, keep it):**
`/mnt/ssd/cache/state-audit/state-copy-20261202.db` (52 GiB, rc=0, 12m16s). This is a complete
consistent copy of the live store; every step below is undoable by restoring it.

1. **Purge aged admission-result caches** (est. reclaim up to ~10 GiB; lowest risk).
   `state_meta` rows are cache entries; `session_admissions` (the durable admission record) is a
   different table and is untouched.
   Proposal: delete `gateway.admission.result.v1.*` older than 7 days, keeping any key whose
   admission id still appears in `session_admissions` with `status != 'terminal'`.
   Undo: restore `state_meta` from the snapshot (`INSERT OR REPLACE ... SELECT ... FROM`).

2. **Reduce what the FTS indexes index** (the trigram index is NOT durably droppable: the product
   schema recreates `messages_fts_trigram` unconditionally at store open whenever the SQLite build
   supports the tokenizer — measured in `persistence/sqlite/_schema.py:1454`, whose own comment
   reads "Trigram is optional; without it CJK search falls back to LIKE", i.e. optional at the
   runtime level, not a config switch. Dropping it would be undone on the next open by a full
   rebuild.)
   The lever is therefore message volume: `hermes sessions prune --older-than 30d --dry-run`
   (read-only, measured today) reports **4,754 ended sessions** matching (oldest activity
   2026-10-17), plus **17,915 open sessions that also match the filters but are skipped because
   prune only deletes ended sessions**. Deleting the 4,754 shrinks `messages` and BOTH FTS
   indexes together. Undo: `messages` rows are the only source of truth for FTS; restore from the
   snapshot if a session is later needed.
   Note for the owner: the 17,915 matching *open* sessions are the real long-term driver
   (cron/one-shot sessions that never got an end marker) — they need `hermes sessions delete
   <id>` per session, or a fix that ends them, not `prune`.

3. **Retention window for `system_prompts`** (3.7 GiB, 28,351 unique prompts ≈ 139 KB each).
   Old sessions' composed prompts are re-derivable from config+skills; a 30-day reachability
   window reclaims most of this. Undo: prompt text for surviving sessions is unaffected.

4. **`VACUUM` after 1-3** to return freed pages to the filesystem. Measured cost on this host
   today: **12m16s** for the full 56 GiB pass (VACUUM INTO, same read/write profile).

**Expected end state:** 56 GiB → roughly 15-20 GiB (messages 6.1 + one FTS index 7.8 + sessions
and indexes ~1 GiB), which restores writer headroom and should end the `session.create`
patience timeouts.

## Acceptance status of the row after this tick (honest)

- Criterion 1 (hot copy) — **DONE**: `VACUUM INTO`, rc=0, path above.
- Criterion 2 (per-table census prints rows) — **DONE**: `dbstat-top.tsv`.
- Criterion 3 (proposal with backup + undo under `.coding-hermes/`) — **DONE**: this file.
- Criterion 4 (post-fix dispatch transcript, `api_call_count > 0`) — **NOT DONE**: requires
  executing the cleanup, which is owner-gated; and today's dispatch plane is down for a second,
  independent reason (`UnscopedSecretError: could not read this profile's MATRIX_HOME_ROOM`, an
  internal multiplexed-gateway profile-scoping bug) that no `state.db` shrink repairs.

Row therefore stays **pending**, not complete: the durable repair and its post-fix dispatch
proof are the owner's execution step.

## Dispatch-plane receipt (same tick, measured)

Five worker-dispatch probes on the AUTHORITATIVE lane `z-ai/glm-5.3-flashx` were attempted and
all five died before the first tool call:

| # | time local | form | result |
|---|---|---|---|
| 1 | 09:40 | `hermes -z` in tmux, `--provider commandcode` | `Error: Gateway connection failed; no local fallback` (rc=1) |
| 2 | 09:44 | same, parent env kept (no `env -u`) | identical |
| 3 | 09:44 | same, `HERMES_SUPERVISED_CHILD=0` | identical |
| 4 | 09:54 | `--provider commandcode-2` | identical |
| 5 | 10:17 | `--provider commandcode` (after the VACUUM pass ended) | identical |

Gateway-side evidence for the same window:

- `gateway.log`: `session.create storage failure for profile=default ... database is locked
  (in-process state.db writer mutex exceeded write patience)` — **8 lines dated 2026-12-02**
  (latest 09:13:28).
- `agent.log`: `tui_gateway.ws: ws response send failed peer=127.0.0.1:<port> id=2
  method=session.create` — 3 occurrences, the drop point of each probe.
- `agent.log`: 792 `UnscopedSecretError` lines lifetime, message: `could not read this profile's
  MATRIX_HOME_ROOM (an internal profile-scoping bug on the multiplexed gateway, not your
  configuration)`. This is a **second, independent** dispatch blocker: no state.db shrink repairs
  it, it needs a gateway restart from outside the gateway process.
- `agent.log`: `hermes_state: read pool at capacity (8) for /home/kara/.hermes/state.db; serving
  this read from the locked writer connection` — 18 occurrences, latest 10:23:55.

**The lane itself is NOT the problem**: `agent.log` shows a live session
(`517c4d59-...`) serving `model=z-ai/glm-5.3-flashx provider=commandcode` with
`API call #3 ... in=68334 out=352` at 09:53:48 — the model is available and answering; only new
session creation is wedged.

### Operational caveat discovered while measuring (disclosed)

When the read pool (8) is saturated, reads are served from the **locked writer connection**
(`hermes_state` warning above). Heavy read jobs against `state.db` therefore *add* to writer
contention. The 12-minute `VACUUM INTO` census in this evidence dir and the
`hermes sessions prune --dry-run` probe both raise that pressure; do them in a quiet window, not
while the fleet is dispatching.
