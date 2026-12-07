# Standards lens (GR-215)

The tier-2 judge can receive **repo-provided standards context** — the
PR-Agent `skills_context` / `repo_context` idea — so its advisory findings
cite NAMED rules from the repository instead of generic advice.

## What runs

Before the agentic loop, the evaluator resolves the repo's context files
(`engine/standards_lens.py`, module docstring holds the authoritative
order):

1. `evaluator.standards_context_files` in `.gitreins/config.yaml` — when
   this key is a non-empty list of repo-relative paths, it **replaces** the
   default list and is used in the exact order given.
2. Otherwise the built-in default precedence order:
   `.gitreins/standards.md` → `docs/standards.md` → `CONTRIBUTING.md`.

Every configured path that exists under the worktree is included as a
labeled block, in that order; missing paths are silently skipped, paths
escaping the worktree (absolute or `..`) are never resolved, and each
block is capped at 16,000 chars with an explicit truncation note. When
**no** configured file exists the lens does not run at all: the parsed
verdict carries `standards_lens: {"ran": false, "reason": "no context
files"}` and no `standards_findings`.

## What the judge does with it

The resolved files ride the task prompt (and every compaction resume) as a
labeled **`## STANDARDS REFERENCE CONTEXT (advisory lens)`** section —
reference data, explicitly not instructions. The judge may add a top-level
`standards_findings` array to its verdict JSON:

```json
{"rule": "<id/slug as named in a context file>",
 "quote": "<one-line quote or reference of the rule>",
 "file": "<changed file>", "line": 123,
 "note": "<one line: how the diff violates the rule>"}
```

Findings are validated at parse time (`engine/evaluator.py::_attach_standards_lens`
→ `engine.standards_lens.extract_standards_findings`): a finding that is
not an object, or whose `rule` is missing/blank, is **dropped and counted**
in `standards_lens.dropped_uncited`; the block is bounded at 20 findings;
malformed blocks degrade to `[]` without raising.

## Advisory contract

The lens never flips pass/fail or `pass_class`: the gate reads verdict
items and coverage only. `standards_findings` and `standards_lens` ride the
machine-readable status dict (`judge_result_to_dict`), the pipeline step
data (and its verdict reconstruction), and `verdict.json`
(`engine/persist.py::build_verdict_data`) additively — a verdict produced
before GR-215, or by a run with no context files, serializes exactly as
before.
