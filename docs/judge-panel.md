# Judge Panel Sub-agent Tool Allowlists (GR-207)

ch:trace row=GR-207 spec=none:board-title-only evidence=tests/test_judge_fanout.py witness=engine/judge.py::run_judge_panel verdict=none:pre-judge commit=none:commit-body-sha-forbidden memory=none

The judge panel fans a tier-2 evaluation out to isolated concern sub-judges
(`criteria`, `security`, `trace`) with one `AgenticEvaluator` per member.
GR-207 adds an optional per-sub-judge **tool allowlist** and keeps the fan-out
strictly **depth-1**.

## Config surface

`.gitreins/config.yaml`, additive and top-level. The panel itself is declared
exactly as before; each role may now also carry a `judge_subagents` entry:

```yaml
judge_panel: [criteria, security, trace]

judge_subagents:
  security:
    tools: [read_file, sandbox_write]
```

- A role with no entry keeps the exact historical behavior: full evaluator,
  full tool set.
- The first member (`criteria`) keeps the prebuilt evaluator only when it has
  no allowlist; a role with an allowlist is built through the evaluator
  factory like every other member, so the config reaches its constructor.
- The `judge_subagents` key is read in addition to `judge_panel`. It never
  replaces panel roles, and allowlists attach only to roles actually listed
  in `judge_panel`.

## Enforcing at two boundaries (GR-207)

An allowlisted member's `AgenticEvaluator` enforces the allowlist twice:

1. **Advertised schemas** — the tool schemas sent to the model in `evaluate()`
   are filtered to the allowlist, so the model should only ever see the tools
   it may call.
2. **Dispatch boundary** — `_execute_tool_with_dedup` (and, defense in depth,
   `_execute_tool`) returns a typed `TOOL_NOT_ALLOWED` error for a call whose
   tool is not on the allowlist BEFORE the handler runs. The rejected call is
   not silently dropped: it rides the normal loop path into the run record
   (`_tool_record`), so the persisted transcript shows both the attempt and
   the rejection.

The allowlist is **read-only posture**: it restricts which existing evaluator
tools a sub-agent may invoke. It does not widen tools, does not grant write
paths to roles that historically had them, and does not change
`EVALUATOR_TOOLS` itself — unconfigured evaluators advertise the historical
full set unchanged.

## Depth-1 rule

The fan-out is flat: every panel member is a single
`AgenticEvaluator.evaluate()` run against a scoped task. Members never see the
`judge_subagents` config — it is stripped from each member's scoped task — and
a member cannot recursively spawn another panel. `judge_subagents` keys are
validated against `judge_panel` roles and tool names against the evaluator's
own tool set; a malformed or unknown entry produces a `NOT_VERIFIABLE` verdict
item naming the exact reason and never falls back.
