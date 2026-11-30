# Evidence — gitreins-dogfood-2026-11-30-22-01-19 fire 2 (records-only + MCP arm)

Fire 2 of the tick's duplicate delivery. Fire 1 (17:01 local, gpt-5.6-terra) ran the full
real-use walk at HEAD ce843ef1; this fire reconciled against the canonical remote and walked
the one named-unverified arm (`MCP surface`) on a scratch repo.

## Provenance facts (re-derived this fire)

- Dispatches of the tick label: 2, both in session ad4c4556-9030-49bb-a763-91b3912cee5c
  (17:01:24 + 17:33:06); no foreign concurrent owner.
- Remote parity: HEAD == github/main == 9d9862db, `git rev-list --left-right --count
  HEAD...github/main` = 0 0.
- Product delta ce843ef1..9d9862db: record-only. Files: .coding-hermes/board/events.jsonl,
  .coding-hermes/board/tasks.jsonl, .coding-hermes/dogfood-log.md,
  docs/dogfood/2026-11-30-integration.md, docs/dogfood/diagnostics-2026-11-30.md,
  skills/gitreins-usage/SKILL.md. Product paths diff = empty under the allowlist
  `.coding-hermes/`, `docs/dogfood/`, `skills/gitreins-usage/`.
- Fire 1's battery: /home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z — 29 rows
  in evidence.jsonl (re-counted on disk). Reused: no new battery, no SKIPPED row.

## Arm: MCP stdio surface (scratch repo only)

Scratch: /tmp/dogfood-gitreins-mcp-20261130T224100Z (git init, empty commit, `gitreins
init` with the repo's .venv binary 0.22.0). No mutation of the main repo.

Files:
- mcp-transcript.jsonl — full request/response transcript (initialize, notifications/
  initialized, tools/list, tools/call task.create, task.start, task.list, negative call).
- mcp-summary.json — parsed identity, tool count, timings.
- mcp-drift-probe.log — old skill spelling `task_create` refused -32601 vs dot name.
- mcp-stderr.log — server stderr.

Results: protocolVersion 2025-06-18 negotiated; serverInfo gitreins 0.22.0; 15 tools; all
calls sub-4 ms (cold init 0.203 s). Nothing a user would notice — no PERF row filed.

## Row filed

DF-GITREINS-POC-106 (P3): skills/gitreins-usage/SKILL.md:27 advertises 8 underscore MCP
tool names the live server refuses (-32601); tools/list returns 15 dot-named tools.
Canonical docs already dot-correct. `boardctl validate` OK after filing; zero duplicate ids.
