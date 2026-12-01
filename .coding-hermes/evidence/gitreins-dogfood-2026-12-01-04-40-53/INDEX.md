# INDEX — gitreins-dogfood tick gitreins-dogfood-2026-12-01-04-40-53

Dogfood arm: MCP consumer walk of the gitreins MCP stdio server, driven the way
an integrator would (official SDK client + raw JSON-RPC transcript), against a
fresh `git archive HEAD` scratch copy (HEAD 0c513d01 at walk start; records-only
receipts landed at 316e1f34 while this tick was running — paths this walk cites
are byte-identical at that tip: `git diff --stat 0c513d01..316e1f34 -- engine
gitreins gitreins_mcp tests` lists nothing; the tip's three later commits are
board/docs records only).

## Files

- `probe_raw.py` — raw newline-delimited JSON-RPC client; sends initialize /
  notifications/initialized / tools/list / a real task.create→start→list→get
  workflow with FAILIF+PROOF criteria / two documented-negative calls / ping /
  unknown method; captures exact frames + per-call latencies. (Formatted with
  the repo's ruff AFTER the runs — semantic no-op, disclosed here.)
- `probe_sdk.py` — the same walk through the official `mcp` python SDK
  (ClientSession over stdio_client), incl. `session.send_ping()`.
- `mcp-raw-probe-cold.json` — full frame transcript, cold run.
- `probe-raw-warm.stdout.json` — warm-run latency summary.
- `mcp-sdk-probe.json` — SDK-client results (tool census, ping outcome, task
  workflow, SDK behavior on the missing-arg negative).
- `probe-sdk.stderr` — the server's stderr as the SDK client saw it: boot
  hook-budget WARN + identity banner + EOF (protocol-pure: no JSON ever on
  stdout, banner on stderr).
- `probe-raw-cold.time` — first /usr/bin/time attempt artifact; the probe
  crashed on a `/usr/bin/time` argument-passing rig error BEFORE spawning the
  server (no product evidence, kept for the rig trail).
- `commands.txt` — exact commands.

## Results (verified live)

- 15/15 dot-named MCP tools the usage skill (v1.21.0, DF-GITREINS-POC-106)
  advertises are live; nothing live is unclaimed. → DF-GITREINS-POC-106 fix
  VERIFIED against HEAD by re-walking the documented user path.
- serverInfo `gitreins 0.23.0` == CLI `gitreins --version` == pyproject 0.23.0;
  protocol negotiated 2025-11-25; banner carries the same values.
- Happy path: task.create with FAILIF/PROOF criteria → task.start → list →
  get, exact same task state visible through both clients (task.get reports
  in_progress). Error contract: missing required arg → JSON-RPC `-32602`
  "tool 'task.start' validation failed: missing required argument(s): id"
  (matches docs/mcp-api.md:546, POC-92); unknown tool/method → `-32601`.
- FINDING (row DF-GITREINS-MCP-1): `ping` is refused with `-32601 Unknown
  method: ping` — a base-protocol MUST on every revision this server supports
  (spec: "The receiver MUST respond promptly with an empty response");
  `session.send_ping()` through the official SDK fails with
  `MCPError: Unknown method: ping`. Undisclosed anywhere in docs/mcp-api.md.
- FINDING (row DF-GITREINS-MCP-2): tier-1 guard paths reached via
  judge.evaluate / task.complete / default-workdir `commit` build `Judge`
  WITHOUT the repo's `.gitreins/config.yaml` guards block (server.py:187/581/
  1116/1280 construct Judge with guard_config defaulting to {}), while
  guard.run and cross-repo commit are config-bound (_guard_manager_for,
  server.py:872-903). Live symptom on this very walk: boot-time WARN on a repo
  whose committed config sets hook_timeout 1020 / test_timeout 900 quoted
  "hook_timeout=300s <= test_timeout=1200s" (probe-sdk.stderr) — built-in
  defaults, not the operator's values. docs/mcp-api.md:573 states guard config
  is loaded from the workdir's config.yaml unconditionally.
- Perf (Step 2b, honest numbers, headline op = MCP server boot to first
  tools.list + a task round-trip): boot-to-ack 676ms cold / 291ms warm;
  initialize 0.18-0.24ms, tools.list 0.31ms, task.create 10-27ms,
  task.start 5-19ms, SDK initialize 527ms. Nothing a user would notice; no
  PERF row filed — nothing slows a user down at real volumes.

## Slip-through check

Searched the gitreins verdict history for verdicts grading the ping behavior or
the MCP judge/commit guard-config wiring: the ping refusal has no verdict on
record (never judged), and the MCP judge tier-1 path's config wiring was graded
by GR-GAP-054 work that graded guard.run's refusal, not judge/commit defaults.
Neither finding is a verdict-proven slip of DONE behavior → no
/dogfood/slip-through/ records filed.
