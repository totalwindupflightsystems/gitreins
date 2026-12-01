# GitReins dogfood integration report — 2026-12-01 MCP consumer walk (tick gitreins-dogfood-2026-12-01-04-40-53)

Promise hypothesis: *a primary agent can adopt a repo's task lifecycle, tier-1 guards and the
agentic evaluator entirely through the MCP server (`gitreins mcp-server`), connecting with any
compliant client and calling the documented dot-named tools.*

## How the walk was run

- **Target**: fresh `git archive HEAD` (0c513d01 at walk start) into
  `/tmp/dogfood-gitreins-044053/root`, `git init` + initial commit — an integrator's own
  checkout, never the live tree. PYTHONPATH binds every import to the scratch copy so the
  live repo's editable install cannot leak in.
- **Client 1 — official SDK**: `mcp` python package, `stdio_client` + `ClientSession` (the
  class a real integrator reaches for).
- **Client 2 — raw transcript**: a newline-delimited JSON-RPC client recording exact frames
  and per-call latencies (`probe_raw.py`).
- Both clients: `initialize` → `notifications/initialized` → `tools/list` → a real workflow
  (`task.create` with FAILIF/PROOF criteria → `task.start` → `task.list` → `task.get`) →
  documented negative calls → `ping` → unknown method. `task.complete`/`judge.evaluate` were
  NOT driven (no LLM configured; they fail closed with the documented
  "LLM not configured" messages, which is itself documented behavior).

## What works (verified, both clients)

| Claim (usage skill v1.21.0 / docs/mcp-api.md) | Observed |
|---|---|
| dot-named tools incl. task.*, guard.run, judge.* | 15/15 live; nothing unclaimed |
| server identity | serverInfo gitreins 0.23.0 == CLI == pyproject; banner "…, 15 tools, workdir=…" |
| protocol negotiation | 2025-11-25 negotiated; downgrade note path exists for foreign versions |
| `-32602` missing-argument shape (POC-92) | exact: "tool 'task.start' validation failed: missing required argument(s): id" |
| unknown tool/method | `-32601` (both tool-level and method-level) |
| protocol purity (POC-5) | stdout carries only JSON-RPC lines; banner + WARN on stderr |
| task store lifecycle | create (FAILIF/PROOF validated) → start → list → get, identical state via both clients |

**DF-GITREINS-POC-106 (usage-skill tool names) verified against behavior, not prose.** The
tool census check is automated in `probe_raw.py` (`ADVERTISED` vs live names).

## What does not work — the two findings

1. **`ping` refuses with `-32601`** (DF-GITREINS-MCP-1). The official SDK's
   `session.send_ping()` raises `MCPError: Unknown method: ping`. Ping is a base-protocol
   MUST on every protocol revision this server advertises. Undisclosed in docs/mcp-api.md.
   Right way today: do NOT health-check the server with ping; treat `tools/list` as the
   liveness probe until the fix lands.
2. **Tier-1 via judge/commit ignores the repo's guards config** (DF-GITREINS-MCP-2).
   `judge.evaluate`, `task.complete` and default-workdir `commit` build their Judge with
   built-in guard defaults; only `guard.run` (and cross-repo `commit`) are config-bound. The
   boot WARN quotes the defaults (300/1200) even on a repo configured 1020/900. Right way
   today: for a config-faithful guarded run on a repo with a custom guards block, use
   `guard.run` (config-bound) and run the judge via CLI (`gitreins task complete <id>`) —
   the usage skill's pitfall 7 already recommends the CLI judge for slow suites; this adds
   the config-honesty reason.

## Latency numbers (headline op: boot to first tools.list, plus a task round-trip)

| Operation | Cold | Warm |
|---|---|---|
| boot → stderr ack (banner) | 676 ms | 291 ms |
| initialize | 0.18 ms | 0.24 ms |
| tools/list | 0.33 ms | 0.31 ms |
| task.create (1 criterion, FAILIF/PROOF) | 10.35 ms | 13.14 ms |
| task.start / task.list / task.get | 5.97 / 1.16 / 2.33 ms | 4.86 / 1.91 / 1.90 ms |
| official SDK initialize | 527 ms | — |

Nothing here is slow enough that a user would notice; no PERF row filed (judge/tier-2 wall
time is a remote-bound LLM + full-suite question, measured by prior fires).

## Verdict

PROMISING-BUT-ROUGH for the MCP surface (the CLI product stands independently): the task
lifecycle is fully usable from MCP in minutes with near-zero friction, but the two P2s — a
spec MUST violation on `ping` and the config-ignoring tier-1 paths — are exactly the kind of
thing a compliance client hits first. Evidence:
`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/` (INDEX.md, commands.txt,
probe scripts, cold/warm outputs, stderr).
