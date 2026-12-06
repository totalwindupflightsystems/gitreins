# .gitreins/review.yaml — superset design (survey of 14 reviewer products, 2026-11-11)

Research: deleg_b1bd3bf3 (CodeRabbit, Greptile, Copilot, Bugbot, PR-Agent/Qodo,
Ellipsis, Devin, Sourcery, Kodus, Cubic, Graphite, Devlo, Baz, Codex, Claude
Review + GitLab Duo / Reviewpad / CodeAnt / Bito / Snyk patterns). Every claim
below is backed by official docs or source; the full comparison lives in the
session ledger. Companion row: GR-204 (this file is GR-204's design body).

## What is already common (do NOT present as novel)

Repo-wide instructions; nested/path-specific instructions; ignore/include
globs; org/repo config layers; PR-label/branch/author/title/draft filters;
incremental review; named reviewers; severity thresholds; auto-approval and
request-changes; summary/diagrams/confidence/profiles.

## The defensible superset (what nobody composes in ONE portable contract)

1. One portable hierarchy with EXPLICIT merge semantics per field
   (defaults < org < repo < path overlays < PR policy; scalar=override,
   maps=deep_merge, instructions=append, passes=append, ignores=union,
   include_paths=intersect, conflict=deny_and_report).
2. Path overlays SEPARATE from path selection: one path match can append
   instructions, change profile/tools, set a gate, and trigger passes
   independently (products usually blur these).
3. Typed path-TRIGGERED passes: portable pass contract (model, tools,
   context, budget, timeout, output, blocking, dedup, evidence) — Ellipsis
   proves path->reviewer execution; nobody makes the pass contract portable.
4. CONTENT-aware triggers: trigger passes on detected diff facts
   (authentication_call, deserialization, unbounded_query, secret_access,
   public_signature_change) not just events/metadata/globs.
5. COMPOSABLE gates: block on a tuple (severity, confidence,
   introduced-by-diff, changed-line status, path, pass, category,
   disposition) — not severity alone.
6. Base-branch policy safety: the resolved policy comes from the PROTECTED
   base branch, so a PR cannot weaken its own gates (Greptile does this for
   auto-approve only; apply it to the whole policy).
7. Effective-configuration preview + trace: `gitreins review explain`,
   every finding carries pass id, matched layers/globs, appended
   instructions, effective model/tools, config hash, gate evaluation. Not
   found as a first-class surface in ANY reviewed product.
8. Evidence-bound pass identity on every finding.

## The narrow "nobody has this" claim (do not overstate)

In the reviewed official documentation, no product exposes a single portable
repo-as-code contract combining: hierarchical org/repo/path overlays +
independently configured path/content-triggered passes + composable
confidence/new-code/path gates + typed label lifecycle + protected policy
sourcing + effective-configuration/evidence trace. Each individual piece
exists somewhere; the composition does not.

## What NOT to import (weaknesses kept as guards)

- PR-Agent's same-model reflection scorer (ours goes independent, GR-199).
- num_max_findings=3 style truncation-by-default (rank, do not truncate).
- Advisory comment-dump semantics (we keep gate semantics).
- Cubic's "custom_rules: [] clears inherited agents" footgun (use unions +
  explicit deny, conflict=deny_and_report).
- Ellipsis's repo-local config REPLACING org config (we deep-merge with
  explicit locked: list for org-mandatory policy).

## YAML sketch (superset; trim at implementation)

```yaml
version: 1

policy_source:
  ref: base                      # resolve policy from the PROTECTED base branch
  require_protected_ref: true
  allow_pr_override: false

inheritance:
  layers: [defaults, organization, repository, path_overlays, pr_policy]
  merge:
    scalar: override
    maps: deep_merge
    lists:
      instructions: append
      passes: append
      ignores: union
      include_paths: intersect
      exclude_paths: union
  conflict: deny_and_report

organization:
  extends: org://engineering/review-baseline
  locked: [policy_source, gates.security, passes.security]   # org cannot be downgraded by repo
  defaults:
    finding:
      minimum_confidence: 0.85

repository:
  profiles:
    balanced: {model: review-default, tools: [diff, repository_search, tests]}
    strict:   {model: review-high-reasoning, tools: [diff, repository_search, tests, static_analysis]}
  ignores:
    paths: ["**/vendor/**", "**/generated/**", "**/*.lock"]
    findings:
      - rule_id: "STYLE-*"
        disposition: suppress
        reason: "enforced by formatter"

paths:
  include: ["src/**", "services/**", "migrations/**"]
  exclude: ["**/fixtures/**", "**/snapshots/**"]
  overlays:
    - id: api-boundary
      match: {any: ["api/**", "routes/**", "**/*controller*"]}
      instructions:
        append: |
          Treat this as an API boundary. Check authentication, authorization,
          input validation, output filtering, backward compatibility, and
          error disclosure. Require concrete evidence for every blocking finding.
      review: {profile: strict, tools_add: [api_contracts]}
      gates: {minimum_severity: high, minimum_confidence: 0.90}
      labels: {add: [gitreins:scope/api]}
    - id: tests
      match: {any: ["**/*_test.go", "**/*.spec.ts", "**/*.test.ts"]}
      instructions:
        append: |
          Check edge cases, negative paths, determinism, isolation, and whether
          the test exercises production wiring rather than a mock-only path.
      gates:
        require: [test_coverage_delta, changed_behavior_has_test]
    - id: generated
      match: {any: ["**/generated/**", "**/*.gen.*"]}
      action: exclude_from_review
      reason: "generated source"

passes:
  - id: correctness
    enabled: true
    scope: {include: ["**"]}
    instructions: {append: "Find correctness defects, unhandled errors, broken invariants, and regressions introduced by the diff."}
    execution: {model: review-default, budget: 120, timeout_seconds: 600, tools: [diff, repository_search, tests]}
    output: {finding_types: [bug, regression], blocking_severities: [critical, high]}
  - id: security
    enabled: true
    trigger:
      any:
        paths: ["auth/**", "security/**", "**/*middleware*", "**/*permission*"]
        diff_signals: [authentication_call, authorization_check, secret_access, deserialization, shell_execution]
    instructions:
      append: |
        Perform a focused security review. Trace attacker-controlled input to
        sensitive effects. Check authentication, authorization, injection,
        secret exposure, SSRF, unsafe deserialization, and auditability.
    execution: {model: security-review, budget: 180, timeout_seconds: 900, tools: [diff, repository_search, dependency_graph, security_scanner]}
    gates:
      minimum_severity: high
      minimum_confidence: 0.90
      require: [evidence_on_changed_line_or_direct_dataflow]
      on_fail: request_changes
    output: {labels: {add: [gitreins:pass/security]}}
  - id: performance
    enabled: true
    trigger:
      any:
        paths: ["**/*query*", "**/*repository*", "db/**", "storage/**"]
        diff_signals: [new_loop_over_remote_data, unbounded_query, n_plus_one_candidate, lock_scope_change]
    execution: {model: performance-review, budget: 150, tools: [diff, repository_search, query_analyzer, benchmark_lookup]}
    gates: {minimum_severity: high, minimum_confidence: 0.85, require: [evidence_or_reproducible_reasoning]}
  - id: public-api
    enabled: true
    trigger:
      any:
        paths: ["api/**", "openapi/**", "sdk/**"]
        diff_signals: [public_signature_change, schema_change]
    gates:
      require: [backward_compatibility_assessed]
      on_fail: request_changes

triggers:
  automatic: {events: [opened, synchronize, reopened, ready_for_review], review_new_pushes: true}
  skip:
    drafts: false
    labels: ["gitreins:skip"]
    title_patterns: ["^WIP:", "\\[skip-review\\]"]
  dynamic:
    - id: large-diff
      when: {any: [{files_changed_gt: 50}, {changed_lines_gt: 1000}]}
      then: {add_pass: architecture-impact, set_profile: strict}
    - id: high-risk-metadata
      when: {any: [{labels: ["security-sensitive", "breaking-change"]}, {target_branch: ["main", "release/**"]}]}
      then: {require_passes: [security, public-api], require_human_approval: true}

gates:
  security:
    locked: true
    when: {any_pass_has: {severity_at_least: high, confidence_at_least: 0.90}}
    action: request_changes
  path_rules:
    - match: ["migrations/**"]
      require: [rollback_plan, data_loss_analysis]
      action: fail
  finding_policy:
    block_when:
      all: [severity_at_least: high, confidence_at_least: 0.85, introduced_by_diff: true, disposition: unresolved]
    do_not_block_when:
      any:
        - baseline_existing: true
        - outside_changed_lines: true
          unless: direct_dataflow_from_changed_code

labels:
  inputs:
    - {name: gitreins:skip, effect: skip_automatic_review}
    - {name: security-sensitive, effect: require_pass, pass: security}
  outputs:
    - {name: gitreins:pass/security, when: pass.security.completed}
    - {name: gitreins:blocked, when: gate.failed}
  lifecycle: {owner: gitreins, remove_stale_outputs: true}

explainability:
  effective_config: {enabled: true, commands: ["gitreins review explain --base origin/main --head HEAD"]}
  trace_each_finding:
    include: [pass_id, matched_layers, matched_globs, appended_instructions,
              effective_model, effective_tools, config_hash, diff_range, gate_evaluation]
  dry_run: {enabled: true, show_suppressed_rules: true, show_unavailable_passes: true}
```

## Implemented path instruction overlays (GR-220)

Declare `paths.overlays` in the protected-base `.gitreins/review.yaml` using
`id`, `match.any` or `match.all` globs, and `instructions.append`, as in the
sketch above. Matching uses the normalized changed paths, independently of
`paths.include` and `paths.exclude`; matching multiple paths appends an overlay
once, in declaration order. Instructions are appended to the evaluator system
prompt, including when a pipeline supplies a custom prompt. An unmatched rule
leaves the prompt unchanged. Profile, tool and gate values are resolved in the
review policy independently of instruction text; their execution/enforcement is
not implemented by this instruction-append change.
## Triggered pass queue (GR-221)

The pipeline exposes `launch_triggered_passes(policy, changed_paths, diff_signals)`
for a resolved, protected-base review policy. `diff_signals` maps each changed
path to already-detected signal names; the selector does not detect signals or
call a model. It queues one `TriggeredPass` per enabled matching pass, with
unique matching paths even when multiple globs or signals match. The serialized
record carries the complete parsed pass contract, deduplication rule, and
`queued` status. A denied policy, disabled pass, missing trigger, or no match
queues nothing. Calling it again replaces the previous queue.

This is an explicit pipeline extension point, not automatic judge integration:
no specialist evaluator executes and no blocking gate is enforced by the queue.

## Verdict contract: criteria, reviewers, on_pass/on_fail (GR-204)

The same versioned file — `.gitreins/review.yaml`, loaded from the **protected
base** copy by `engine.review_contract` — carries the repository's declared
verdict contract under a top-level `verdict:` block. There is no second file
and no second loader: a repo that does not write the block behaves exactly as
it did before the block existed.

Accepted keys (anything else is refused, not ignored):

| key | type | meaning |
|---|---|---|
| `verdict.on_pass` | `pass` \| `warn` \| `fail` | default effect when a criterion passes |
| `verdict.on_fail` | `pass` \| `warn` \| `fail` | default effect when a criterion fails |
| `verdict.on_unmapped` | `pass` \| `warn` \| `fail` | effect when a criterion was never graded (`unmapped`); defaults to `warn` |
| `verdict.criteria[]` | list | named criteria: `id`, optional `description`, `blocking: true/false` (default `false`), `labels: [...]`, per-criterion `on_pass`/`on_fail` overrides |
| `verdict.reviewers[]` | list | declared reviewers: `id`, `criteria: [...]` (must name declared criterion ids), `labels: [...]` |

```yaml
version: 1
policy_source: {ref: base}

verdict:
  on_pass: pass
  on_fail: fail
  on_unmapped: warn
  criteria:
    - id: the full test suite passes
      description: every test in the repository passes
      blocking: true
      labels: [ci, blocking]
    - id: public API documented
      blocking: false
      labels: [docs]
      on_fail: warn          # recorded, never fails the merge gate on its own
  reviewers:
    - id: security
      criteria: [the full test suite passes]
      labels: [security]
```

Semantics (enforced by `engine.review_contract.enforce_verdict_contract` and
applied by the judge to the tier-2 verdict):

- A criterion outcome is `pass`, `fail` or `unmapped` (never graded,
  `skipped`, `NOT_VERIFIABLE`, or absent). Each maps to the declared effect
  (`on_pass`, `on_fail`, `on_unmapped`).
- The overall verdict is FAIL **only** when a criterion declared
  `blocking: true` failed. Non-blocking failures are recorded with their
  declared effect and do not fail the gate on their own.
- Declared criteria are matched to the run's graded items by their `id` and
  `description` text, so a criterion's `id` should read the way the judge
  grades it (e.g. the task criterion text).
- The decision (verdict, per-criterion outcomes/effects, blocking failures and
  unmapped arms) is attached to the judge result as `verdict_contract`.

Validate a contract before committing it: `gitreins config-validate` also
validates `.gitreins/review.yaml` when the file exists, reporting an ERROR that
names the **file** and the **offending key** (for example
`verdict.criteria[0].blocking`). An absent file is never an issue.
