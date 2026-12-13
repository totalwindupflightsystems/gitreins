# Changelog

All notable changes to GitReins will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Opt-in Langfuse judge tracing (LANGFUSE-001)** — with both
  `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` set AND an explicit
  `GITREINS_LANGFUSE=true`, every judge run exports one OpenTelemetry trace
  to the Langfuse OTLP endpoint
  (`<LANGFUSE_HOST>/api/public/otel/v1/traces`, JSON encoding, Basic auth):
  a `gitreins.judge` root span (task id, trigger, duration, stage counters,
  pass/fail) plus one child span per usage row the run appended while its
  trace was current — the judge's own ai_eval/tier2 steps, parallel-stage
  steps included (step, token counts, outcome, credential-free provenance;
  the counters ride as `gitreins.*` span metadata, not Langfuse's usage
  panel). Rows written outside a judge run — e.g. the Jev resolution gate's
  `resolution` rows — stay in the local ledger and never export. Explicit
  opt-in only: ambient
  `LANGFUSE_*` keys alone never enable export (unset/blank/false/garbage
  switch keeps it off). Transport is pinned: `LANGFUSE_HOST` must be HTTPS
  except loopback (`localhost`/`127.0.0.1`/`[::1]`, for tests/self-host),
  and the trace POST never follows redirects, so the Basic credentials
  cannot be forwarded to another origin. Timeout
  `GITREINS_LANGFUSE_TIMEOUT` (default 3s).
  Privacy: metadata only — prompts, diffs, source, and key material have no
  code path into the exporter; error exports carry a constant marker, never
  exception text. Fail-open: daemon queue exporter, drop-on-full; an
  unreachable host or 5xx cannot fail, delay, or change a verdict. No new
  dependencies. See [docs/integrations/langfuse.md](docs/integrations/langfuse.md).
- **Optional Langfuse Python SDK v4 backend (LANGFUSE-SDK-1)** — with the new
  opt-in `langfuse` extra (`pip install "gitreins[langfuse]"`,
  `langfuse>=4,<5`) and `GITREINS_LANGFUSE_BACKEND=sdk`, judge runs export
  through the real Langfuse Python SDK v4 (the OpenTelemetry rewrite) instead
  of the built-in OTLP/JSON writer: real OTel spans (protobuf wire, Basic
  auth, the `x-langfuse-ingestion-version: 4` header re-attached via
  `additional_headers`), v4 observations-first propagation (task id as the
  Langfuse session id plus run metadata on the root and every child
  observation), eager per-span export so one-shot CLI runs ship their trace,
  and a strict Langfuse-SDK span export filter (`should_export_span=`
  `langfuse.is_langfuse_span`) so only Langfuse-SDK-created spans export —
  deliberately stricter than the SDK default, which would also export
  third-party spans carrying `gen_ai.*` attributes and known-LLM-instrumentor
  spans (prompt text included).
  Backend choice changes the transport only: the explicit `GITREINS_LANGFUSE`
  opt-in, the HTTPS/loopback policy, the privacy allowlist, and fail-open
  behavior are shared; an unrecognized backend value fails SAFE to the
  direct writer, and an SDK path that cannot start (extra missing, non-v4
  package, any SDK exception) falls back to the direct writer with a
  one-time warning so an opted-in run still exports. The SDK pins its
  exporter endpoint process-wide at first construction (verified live
  against 4.18.0), so the backend caches exactly one client (first
  configuration wins). Token counters ride observation metadata — the SDK
  silently drops `usage_details` on span-type observations (verified) —
  mirroring the direct writer's payload; they do not populate Langfuse's
  native usage/cost panels under either backend. The SDK v4 line requires
  Python >= 3.10, exactly this project's floor (integration suite verified
  live on 3.10.20). New integration suite `tests/test_langfuse_sdk.py`
  runs the real SDK against a local OTLP receiver and decodes the protobuf
  with `opentelemetry-proto` — no mocks, no external credentials.

### Fixed
- **Foreign gen_ai spans no longer exported by the Langfuse SDK backend
  (LANGFUSE-SDK-1 privacy)** — the SDK backend relied on the v4 SDK's default
  span filter, believing it exported only Langfuse-created spans. The real
  default (`langfuse.is_default_export_span`) also exports any span carrying
  `gen_ai.*` attributes and any span from a known LLM instrumentation scope —
  and those spans embed the conversation itself
  (`gen_ai.prompt`/`gen_ai.completion`), so a host with e.g.
  `opentelemetry.instrumentation.openai` installed would have its LLM prompts
  exported into the Langfuse project the opt-in targets. The client is now
  constructed with `should_export_span=langfuse.is_langfuse_span`: ONLY
  Langfuse-SDK-created spans can leave the process, while every GitReins
  observation still exports (proven on the wire — a real OTel span with the
  OpenAI instrumentation's scope name and planted gen_ai prompt/completion
  payloads never reaches the receiver, GitReins spans do).
- **Failed Langfuse SDK start no longer leaks the run's root context** —
  `SdkJudgeRunTrace` enters the root observation manually and then enters the
  propagate-attributes context; when the second enter raised, the
  already-entered root was never exited, leaving it current on the calling
  thread and (on SDK implementations without a generator-unwind accident)
  silently parenting every later run to the aborted trace. The root is now
  ended cleanly — no exception text forwarded to the observation — before the
  failure propagates, so the caller's direct-writer fallback stays the only
  export path for that run. Regression-tested at unit level (any
  environment) and against the real SDK's context manager.
- **Langfuse SDK shutdown-latency docs corrected** — the docs claimed the
  atexit drain makes exit delay "at most ~3s, never indefinitely". The bound
  covers GitReins' own drain only: the Langfuse SDK registers its own atexit
  shutdown (queue drain plus consumer joins through the OTel batch
  processor's retry policy) that GitReins cannot bound, so under the SDK
  backend a stalled endpoint can delay interpreter exit by more than 3s.
  `docs/integrations/langfuse.md` and the module docstrings now state the
  bound and the caveat instead of a guarantee.
- **Parallel-stage Langfuse context propagation (LANGFUSE-002)** — a
  parallel stage's steps run on `ThreadPoolExecutor` threads, and
  `executor.submit` does not carry contextvars across, so the run's
  current-trace context was invisible there: every usage row appended
  inside a parallel stage exported with no parent, and the run's root span
  showed no children. `_run_parallel_stage` now submits each step through
  its own independent `contextvars.copy_context()`, so child usage spans
  attach to the run's root span again, sibling steps cannot contaminate
  each other's context, and back-to-back runs cannot mix traces. Covered
  by a production-path regression (`Pipeline.run` over a parallel stage of
  two judge steps, twice).

## [0.23.0] - 2026-12-01

### Added
- **Coverage-honesty block in every verdict (GR-214)** — a verdict now declares,
  in its own record, what the run did NOT review: criteria that never got an
  item, files and search lanes the judge never reached, and budget that was
  spent without grading. A `COMPLETE` result can no longer silently stand in
  for a complete review.
- **Verdict provenance and measured guard cost** — every verdict records the
  gitreins version that graded it (GR-201; older records read as `unknown`),
  and verdict data carries the tier-1 guard lanes that ran with their
  wall-clock seconds, so a pass states which guards were behind it and how long
  they took.
- **Usage attribution from the verdict's own record (GR-229)** —
  `serve /api/stats` reads `model`, `tokens` and `cost_usd` from each verdict
  record's own (nested) fields, with the config default kept only as a named
  fallback, so usage numbers reflect the model that actually produced the
  verdict.

### Changed
- **Second-pass review is honest across rounds (GR-246, GR-247)** — an empty
  reviewer reply is retried with reduced input instead of surfacing nothing,
  and a re-review round carries still-open findings that were never observed
  forward into the new round rather than dropping them.
- **Degraded verdicts are explicit (GR-232)** — a degraded verdict carries an
  explicit DEGRADED token and verdict consumers refuse to read it as a pass.
- **Smart init pins the guard budgets (DF-032)** — smart init writes an
  explicit `hook_timeout`/`test_timeout` pair, closing the derived-budget
  inversion on freshly initialized repos.
- `task complete` prints the job id and per-phase progress lines (DF-034).

### Fixed
- **Tier-1 gitleaks scans run from the repo root (GR-245)** — the whole-tree
  gitleaks step now `cd`s into the resolved repo root and scans `--source .`,
  so repo path allowlist anchors match the scan again.
- **Verdict supersede stays historical (GR-202)** — superseding a verdict
  writes a successor run; historical verdict files stay byte-identical.
- **Static-analysis lane no longer guesses (DF-028, GR-MYPY-001)** — the
  static_analysis lane never reports "clean" for a tool that did not run; zero
  matching diffs skip the lane; the console cell names the sibling tool that
  did not run.
- **Judge shell-probe self-match neutralized (DF-031)** — pgrep/pkill `-f`
  wait-probes inside judge shell snippets can no longer match their own
  command line, including escaped-lead and dollar-anchored patterns.
- Smaller seams: explicit `command_timeout` is validated like the config-path
  value (GR-243); `-m/--message` is accepted as a commit-message alias (DF-033);
  a guard timeout names the `hook_timeout` cause instead of an empty
  "(skips: )" (SCHED-GAP-17082); `guard --help` and the index-scoped guard
  header no longer overclaim `--full`/whole-tree mode (README-013).
- **Flake repairs (INT-FLAKE-10, INT-FLAKE-11)** — the job heartbeat beats
  durably before the first liveness read and the affected test is driven by a
  test-owned clock; a partial semgrep rules-stage result is retried once and
  distinguished from real coverage regressions.

## [0.22.0] - 2026-11-23

### Added
- **`fingerprint.allow_nested_repositories` — an opt-in for checkouts whose
  outer index tracks a nested repository.** The working-tree fingerprint refused
  with `state=nested-repository` whenever any tracked or untracked path lived in
  (or under) a directory carrying its own `.git`, which made verdict persistence
  impossible for a repo that deliberately tracks such a subtree (an app's own
  git-backed project store, a vendored tool). The default is unchanged and
  byte-for-byte identical: `false` keeps the refusal. A repo that sets it in its
  own `.gitreins/config.yaml` gets an authoritative digest over exactly the paths
  its index and untracked set define — files under the nested subtree are hashed
  as ordinary content and the nested `.git` directory contributes nothing. Only a
  literal YAML `true` opts in; a missing, unreadable or malformed config, or a
  non-boolean value, keeps the refusal.

### Changed
- **Tier 2 coverage now documents, and enforces, its echo-matching contract.**
  0.21.0 shipped the narrowed matcher in `engine/gate.py::_matches` but its
  docs and one pipeline test still described the older prefix-tolerant rule,
  so the intended behaviour and the stated behaviour disagreed. The contract,
  as of this release: an evaluator item grades the authored criterion when
  (a) the two texts are identical after whitespace collapsing and case
  folding, or (b) the echo replaces interior text with an explicit `...`
  marker and every surviving fragment appears in order inside the authored
  criterion, with the first and last fragments each at least 10 characters
  and at least 20 characters retained in total. Anything else leaves the
  criterion in `ungraded_criteria`, so the stage does not pass — including a
  shortened echo with **no** `...` marker (a bare trimmed prefix), a short
  echo under 10 characters, a paraphrase, and an elision whose fragments
  cannot be located in order. Previously a long-enough prefix graded the
  criterion in either direction; that tolerance is gone, and
  `tests/test_pipeline.py::TestAiEvalCoverageGate` now asserts the narrowed
  rule instead of contradicting it.

## [0.21.0] - 2026-11-09

### Added
- **The author-independent second-pass reviewer (GR-171)** — a tier2 verdict now
  has a reviewer beside it that never sees the author's acceptance criteria.
  `engine.review_profiles.SecondPassReviewer` builds its prompt from the diff
  alone (no criteria parameter exists to hand it one), reviews the change for
  correctness, missing wiring, missing failure-path tests and convention
  drift, under an explicit "do not speculate beyond evidence" rule with a
  findings cap (`MAX_SECOND_PASS_FINDINGS = 10`). Each finding is a structured
  item — `severity`, `file:line` and a `detection` rule — validated against
  the canonical severity set and dropped (never coerced) when malformed;
  critical|high are the blocking severities a gate acts on
  (`blocking_second_pass_findings`). Every run records the judging
  environment's git identity next to the HEAD commit author's and flags
  `self_review` when the two are the same person (unknown identities record
  `null`, never a false "independent"). Opt-in via `.gitreins/config.yaml`:

  ```yaml
  review:
    second_pass: true        # default off — no existing run changes shape
    max_findings: 10         # optional
  ```

  When enabled, the judge attaches the review to the verdict record as a
  `review` block (and the machine-readable judge status as the same key); the
  block is absent — never null — when the pass does not run, so pre-GR-171
  verdict shapes are byte-identical. A review failure is recorded on the
  block as `error`; the second pass can never fail the judge run it
  accompanies. `scripts/review_dry_run.py` runs the pass over the last N
  landed commits and emits a precision-sample report whose TP/FP labels are
  filled in by a human reader (AC4 of the board row).

## [0.20.0] - 2026-11-08

### Changed
- **The second-pass review is ON by default (GR-190)** — every judged run
  with a tier2 LLM client now also gets the author-independent, diff-only
  second reviewer without any configuration; `review.second_pass: false`
  is the opt-out. The default flip is the "real code review BY DEFAULT"
  commitment: the fleet's verdicts carry the independent review whether
  or not a repo remembers to ask for it.

### Fixed
- **Persisted verdicts always carry their graded evidence (GR-184, released)**
  — `build_verdict_data` falls back to the pipeline verdict, so the
  top-level `items` of a persisted `verdict.json` hold the judge's
  per-criterion proof instead of `[]`.

## [0.19.0] - 2026-11-07

### Added
- **The judge derives criteria for the change it is reviewing (GR-176)** — the
  base prompt now asks for the owner's layer-3 behaviour: explore first
  (changed files → call sites → entrypoint → tests), then propose up to five
  additional criteria this specific change needs (reachability from an
  entrypoint, failure path returns an error instead of silently succeeding,
  idempotency on re-run, back-compat, the write/read seam), marked
  `"derived": true` in the verdict item and graded exactly like given ones.
  A derived FAIL fails the verdict — enforced in `_parse_verdict`, which
  downgrades a `COMPLETE` carrying any non-PASS item — and a capped run still
  lists every derived criterion it proposed (`UNVERIFIED` when ungraded) rather
  than dropping it. The prompt also states the precision rule (a missing TODO,
  a style nit or a requirement the task never implied is not a failure; prefer
  one evidenced complaint over five speculative ones) and requires a
  `file:line`/command-output evidence per item, with the pre-existing hard rule
  for test/build criteria kept intact. Persisted items carry `"derived": true`
  only when set, so a verdict with no derived criteria serializes
  byte-identically.
- **`task create` checks every criterion for a failure condition and a proof
  (GR-172)** — each acceptance criterion must carry a failure condition
  (`FAILIF:` / `FAILS WHEN:` / `FAILURE CONDITION:`) and a proof (`PROOF:` /
  `PROOF COMMAND:` naming a runnable command or a `path:line` locator),
  validated in `engine/criteria.py`. The policy is `warn` by default — the
  create succeeds and names the gap, so existing fleet automation keeps
  working — with `refuse` opted in per repo through `criteria.enforce` in
  `.gitreins/config.yaml`, and `--allow-thin` overriding it for one call.
- **A verdict records how it was earned, and a Tier-1-only pass cannot merge
  (GR-166)** — 49 of 297 stored passing verdicts had run with Tier 2 skipped
  and were indistinguishable from a judged pass. Every verdict now persists
  `pass_class` (`judged` or `tier1-only`) and `tier2_skipped`; a pre-GR-166
  verdict still reads correctly because the class is inferred from its stages
  when the field is absent. A worktree merge refuses a Tier-1-only pass unless
  the verdict records the SHA-256 digest of an owner waiver token read from
  `GITREINS_TIER2_WAIVER` or `gate.tier2_waiver` — never from the commit
  message or a trailer, both of which the author controls.

### Changed
- **Repo-wide review is the judge's default (GR-170)** — `evaluator.file_scope`
  now defaults to `full`, so the judge may read any file inside the worktree and
  search the whole repository instead of being confined to the diff. Repo-wide
  reads are guarded, not unbounded: reads stay inside the worktree root (a
  sibling that merely shares the worktree's string prefix is refused too),
  credential stores are refused by the commit guard's own
  `SENSITIVE_PATH_PATTERNS` classifier (test fixtures keep the guard's
  exemption), and a whole-file read above the new `evaluator.max_read_bytes`
  cap (default 512 KB) is refused with an instruction to range-read rather than
  silently truncated. `file_scope: changed` remains the explicit opt-out. The
  judge prompt drops the "code is pre-loaded, you do not need to `read_file`"
  discouragement and adds a required four-step EXPLORE FIRST order: changed
  files in full → call sites → the entrypoint that must reach the change →
  tests. Exploration spends the configured budget; a cap hit mid-exploration
  still ends INCOMPLETE with a reason, never COMPLETE.

### Fixed
- **A `COMPLETE` verdict must cover every criterion (GR-167)** — 76 of 297
  passing verdicts carried zero per-criterion items. `verdict_is_passing(
  verdict, criteria)` is now the only passing test: false when the item list is
  empty, when any task criterion has no graded item, when a graded criterion is
  not PASS, and when the task carries no criteria at all. Both the legacy judge
  and the ai_eval pipeline use it, and the gap is reported where a reader looks
  — a `Coverage FAILED — ungraded: …` line plus `ungraded_criteria` in the step
  data, absent when coverage is complete so a fully graded verdict keeps its
  historical shape.
- **Unparseable evaluator output can only yield `INCOMPLETE` (GR-168)** — the
  keyword fallback that minted `COMPLETE` from a raw response containing
  "complete" (or "all criteria" plus "pass") with an empty item list is gone.
  One outcome remains: `INCOMPLETE`, carrying the parse reason and a note that
  nothing was graded, so a reply that graded nothing can no longer satisfy the
  Tier-2 gate.
- **A guard timeout is `DEGRADED`, and a configless hook refuses (GR-169)** — a
  `hook_timeout` budget that expired before the tests arm reported PASS, because
  `passed` was the AND of whichever arms happened to run. The result now carries
  `extra["timeout"]` with the guard, budget and reason, has `passed=False`, is
  DEGRADED, and exits 2 on both the human and `--json` paths; `allow_skips` does
  not apply, since a timeout is a run that never finished. The generated
  pre-commit hook exits 2 naming the fix when `.gitreins/config.yaml` is
  missing, instead of committing completely ungraded.

## [0.18.1] - 2026-11-06

### Added
- **Staged security review pipeline (GR-156)** — an opt-in top-level
  `security_review:` block drives `rules → localize → judge` over the change set
  the guard already grades. `mode: staged` runs bundled, offline semgrep and
  ast-grep rule tables over the staged files only, so every `rules` finding
  carries its `rule_id`, CWE and `file:line`; stage 2 runs the Antares scanner
  over the same file set and drops anything below `min_confidence` while
  counting the drops, so a low-confidence hit is never silently promoted.
  `mode: off` is the default and leaves guard output behaviour-identical.
- **Operator runbook for `gitreins serve`** — deployment, the `/metrics`
  endpoint and root dev-DB cleanup in one place (OPS-GITREINS-1).

### Fixed
- **Judge-job liveness belongs to the worker, not the dispatcher
  (JUDGE-JOB-001)** — job records carry the evaluation worker's pid, kind and
  a heartbeat; a dead worker pid or a heartbeat older than the 180 s stale cap is
  reaped to a terminal `error` (`error_kind=orphaned_worker`, no verdict) on the
  next dispatch or `judge --status` poll. A job that died used to keep answering
  "Evaluation already in progress" for as long as the process that dispatched it
  stayed alive (the MCP server's pid), and the poll never reported the death.
- **A non-UTF-8 tool line cannot kill a grading (JUDGE-TIER2-001)** — bounded
  subprocess output decodes with `errors="replace"`, so one 0x93 byte on a
  tool's stdout no longer raises inside `communicate()` and abandons a live
  evaluation. A cap-hit verdict always carries one item per criterion
  (PASS/FAIL with that criterion's own token and iteration spend, or
  UNVERIFIED "not examined") instead of `items=[]`, logs coverage and spend
  each iteration before the cap fires, and writes its `usage.jsonl` cost row
  (outcome `graded`/`error`) even when the run raises.
- **A partially-covered rules stage is not a missing-tool stage (GR-GAP-067)** —
  with one optional rules tool absent the stage is `ok`, the absent tool is
  named in the stage detail and the guard lane warning, and the findings the
  present tool collected are delivered. `missing_tool` is reserved for a host
  with no rules tool at all, so a semgrep-only host no longer blocks every
  commit (policy `fail`) or grades the stage skipped while semgrep did run
  (policy `skip`).
- **`push-check` applies the repo's own path allowlist (GR-GAP-066)** — the
  pre-push gate reads `.gitleaks.toml` `[allowlist].paths` (degrading to the
  built-in board pattern on any read/parse failure) plus a fixture-shaped value
  guard, so deliberate test fixtures stop blocking publication while a real
  split-credential concatenation is still refused.
- **`hook_timeout` is derived above `test_timeout`** — a hook budget at or below
  the tests arm expired first, took the GR-140 timeout early-return and reported
  `passed=True` while the console also said `go_tests FAIL` (measured on a
  900/300 config; 575 of 695 audited fleet configs carried the same inversion).
  The budget is now derived rather than defaulted, closing the fail-open window.
- **The `go_tests` lane bounds its build budget (INT-FLAKE-8)** — `GOMAXPROCS`
  and `-p=2` are set only when the caller's environment does not already carry
  them, so an unbounded Go compile can no longer inflate a pytest worker's
  envelope until an earlyoom policy kills the worker; explicit ambient values
  are preserved verbatim and the lane records its measured peak RSS.

### Changed
- **Test-robustness tranche** — Go-compiling guard tests run serialized under
  xdist (INT-FLAKE-8), the serve request-counter assertion polls with a bound
  (INT-FLAKE-9), and the spec-alignment post-timeout reaping poll is widened for
  loaded hosts (INT-FLAKE-7-R2).

## [0.18.0] - 2026-11-04

### Added
- **Opt-in Auger spec-alignment guard (GR-154)** — a new `spec_alignment`
  guard lane sends the staged diff and repo/spec root to Auger's documented
  checker and reports `pass`/`warn`/`fail` (`block` accepted as an alias).
  The lane ships **disabled by default**; in `warn` mode a confirmed failure
  never blocks the commit, and a missing, timed-out, crashed or unreachable
  checker follows an explicit `missing_checker` policy rather than guessing.
  Scoped to staged content only, with findings redacted before they reach the
  report.
- **Working-tree content fingerprint (GR-153)** — `gitreins fingerprint
  [--json]` hashes the final Git-visible workspace bytes without mutating the
  repository or index, so a harness can pin exactly what a run observed.

### Fixed
- **QA and dogfood evidence integrity** — a native ENOSPC verdict is preserved
  instead of being absorbed into a softer cell (DF-GITREINS-POC-104), the
  fresh-install artifact identity is derived rather than borrowed from another
  product (DF-GITREINS-POC-103), and the disconnect vacuity check now fails
  closed (DF-GITREINS-POC-100).
- **Secrets lane grades the whole tree under `--full` (DF-027)** and
  `push-check` detects split-credential concatenation.
- **Guard summary carries a DEGRADED marker** whenever a lane skips, so a
  green summary can no longer hide a lane that never ran
  (DF-GITREINS-POC-83).
- **CI isolation** — the INT-CI-22 xdist CWD leak is repaired, and
  `test_tier1_lock.py` / the gitleaks-absent branch tolerate a shared
  subprocess cwd and a host without gitleaks (INT-CI-3720, INT-CI-3721).
- **`mypy --strict` tranches 9–17** for `engine/` — serve, preflight, prescreen,
  pipeline, container boundaries and the YAML boundary are now annotated under
  strict mode (REVIEW-GITREINS-010).
- **Docs count drift is reported in full** and the counts synced
  (REVIEW-GITREINS-032); **`serve list` falls back to `evidence.items`** when a
  tier-2 model omits the structured array (REVIEW-GITREINS-033).
- **`resolve` names the Hilo bootstrap commands** in its empty-bundle ABSTAIN
  hint (DF-025), and the embedded `namespaces/coding-hermes` store is ignored
  instead of tracked as a gitlink.

## [0.17.1] - 2026-10-23

### Fixed
- **Ambient provider-key fallback is opt-in (REVIEW-GITREINS-031)** — the
  LLM client no longer falls back to ambient provider keys by default;
  enabling that behavior now requires `GITREINS_ALLOW_AMBIENT_KEYS`, and the
  coherent default LLM pair is `deepseek-v4-flash` + `api.deepseek.com/v1`
  (918b3a8).
- **`install` hooks-path gate hardened (RELEASE-012)** — the install gate
  survives a PATH without git, accepts a hooksPath resolving to the repo's
  own hooks dir, and detects an inactive hooks path during install
  (d7fe982, 9a77f3c, 9d48223).
- **`mypy --strict` tranches for engine/ (REVIEW-GITREINS-010)** — config,
  pipeline, prescreen, review_profiles, worktree manager/fixtures and the
  YAML boundary are now type-annotated under `mypy --strict`
  (87ff146, 12f68df, 2b5a390, 8b0011d, 8b204a9).
- **Quality-metric gate correctness (DF-GITREINS-POC-94/95/96)** — the
  console shows the metric line instead of diff-scope, the declared ladder
  target is authoritative over the artifact's own target, the producer runs
  off the commit-blocking path, and `install` ignores the repo-produced
  quality artifact (4da5f87, d49d46a, 1f17781, e39420d).
- **MCP argument-error classification (DF-GITREINS-POC-92)** — tool argument
  mismatches now classify as JSON-RPC `-32602` invalid-params instead of
  leaking raw `-32000` signature errors (2de46c0).
- **JSON-RPC `-32602` documented** in both MCP error taxonomies (DOC-24,
  08c796a).

## [0.17.0] - 2026-10-16

### Added
- **Selectable review profiles, effort levels, and multi-pass fix guidance
  (GR-148)** — `gitreins review` accepts review profiles and effort levels, and
  emits multi-pass fix guidance instead of a single undifferentiated finding
  list (merged in 0f521b1).
- **Deterministic commit audit floor (DF-GITREINS-POC-85)** — commit audits now
  have a deterministic floor so an unavailable or empty audit result can no
  longer pass silently as a successful check (a4567a5).

### Fixed
- **`gitreins worktree clean` reaps and reports every disposable registry entry
  (DF-GITREINS-POC-80)** — a `--keep-failures` tree that `worktree clean` could
  not reap *silently* disappeared from every view: the reap pass returned only
  the ids it removed, so a live run (or a tree whose removal failed) was
  skipped without a word while `clean` printed `Nothing to reap.`. Disposable
  entries now carry a `status` (`running`, `kept`, `kept-failure`) plus the
  exit code of a retained run, a `running` entry whose process is gone is
  reaped as an *interrupted* run (a repro killed mid-flight no longer pins its
  tree and registry entry forever), an entry whose tree directory is gone is
  pruned and forgotten instead of failing the pass, and `clean` reports each
  entry — reaped, forgotten, or kept with its status and reason
  (`gitreins worktree clean` now uses a reporting reap pass; the library
  `reap()` keeps its loud fail-on-stuck-tree contract). Only a session-leader
  pid counts as the entry's own process, so a recycled pid cannot make a
  killed run's tree permanently unreapable. Liveness identity, the 300 s
  registration window, and all three terminal paths are covered by 8 new tests
  in `tests/test_worktree_disposable.py`.
- **Refuse credential exfiltration and scan pushes (REVIEW-GITREINS-028)** —
  the guard layer now refuses commands that exfiltrate credentials (env/token
  smuggling to remote sinks) and secret-scans push content, not only commits
  (6ccf339).
- **`gitreins serve` exit message on a taken port** — EADDRINUSE on the MCP
  serve port now prints a human-friendly diagnosis naming the port and
  suggesting `--port`, instead of a raw traceback (RVR-GITREINS-103, 0e1cd16).
- **MCP `workdir` argument validation (DF-GITREINS-POC-93)** — the MCP server
  validates the `workdir` tool argument instead of crashing or mis-scoping the
  session on a bogus path (5f561be).
- **Pin `pydantic-core>=2.47.0` (GR-099)** — stops fabricated version drift
  between pydantic and pydantic-core in fresh installs (a92eec1).
- **Secrets guard skips sibling venv/site-packages trees (GR-GAP-039)** — the
  workdir scan no longer trips on vendored third-party fixture keys inside
  `.venv*/lib/python*/site-packages`, which FP-blocked every judge tier-1 on
  repos with a sibling virtualenv.
- **`gitreins preflight --surface <name>`** — runs the preflight check on a
  specific enabled surface instead of resolving only the default surface
  (DF-GITREINS-POC-81, 8ada8a0).

## [0.16.0] - 2026-10-06

### Added
- **`gitreins doctor` — validate and migrate `.gitleaks.toml` allowlist globs
  (DF-GITREINS-POC-54)** — gitleaks compiles every `[allowlist] paths` entry as
  a **Go regexp**, so a bare glob (`'*.log'`, `'*.egg-info/'`) aborts it with
  `panic: regexp: Compile(...): error parsing regexp: missing argument to
  repetition operator` and exit code 2 — before scanning anything. DF-001 fixed
  the **generator**, but `gitreins init` never overwrites an existing
  `.gitleaks.toml`, so repos initialised before that fix kept the invalid globs
  with no migration path (19 of 128 host configs in the field report).
  `gitreins doctor [--fix] [--config <path>]` locates the config, walks the
  `[allowlist] paths` array (a commented-out `# paths = [...]` is prose, not an
  entry; a rule's own `regex` is out of scope), and reports per entry — line
  number, the entry as written, and for an invalid one the corrected regexp.
  `--fix` rewrites **only** the invalid entries in place through the package's
  own `_glob_to_regex` (reused, never duplicated), preserving each entry's
  quoting style and every other byte of the file, via the same
  `.bak`-creating safe-overwrite helper `init` uses. Without `--fix` it is a
  dry-run report; exit 1 while an invalid entry remains, so the subcommand is
  CI-usable. Regression: `tests/test_cli.py::TestGitleaksConfigDoctor` (6 tests,
  including a real-gitleaks leg proving the legacy config aborts with exit 2 and
  the migrated one scans clean).
- **`gitreins judge --ephemeral` — evaluate inline criteria and persist
  nothing (EVID-003)** — the last row of the evidence-contract arc carried from
  external PR #1 (rorca-hermes). `gitreins judge [<id>] --ephemeral --title <t>
  --criterion <c> [--criterion <c> ...]` builds the task IN MEMORY from
  `--title` and the repeated `--criterion` values and evaluates it without
  touching any store: no `TaskManager` (so `.gitreins/tasks.yaml` is never
  opened or created), no `VerdictPersister`, no `.gitreins/history` entry, no
  commit on the `gitreins` branch, no branch create/switch, no stash — and,
  because both writes land INSIDE the repository being graded, no tier-1 guard
  run log (DF-018) and no `.gitreins/usage.jsonl` telemetry line either
  (`GuardManager(persist_log=…)` / `Judge(persist_telemetry=…)`, both keyword-
  only and defaulting to today's behaviour). The use case is a per-story
  execution gate — Rorca's — that must not mutate the repository it is judging.
  Exit codes and the `--json` document follow the v1 contract (EVID-001): `0`
  pass, `1` non-pass, `2` usage error; `judge_evidence(..., ephemeral=True)`
  gives `subject.ephemeral: true` and `metadata.historyPersisted: false`, and
  the document is the only thing on stdout. `--scope working-tree` works in an
  ephemeral run exactly as in a sync one, so uncommitted work is graded without
  being committed or staged first. A missing `id` is allowed ONLY with
  `--ephemeral` (every other mode keeps argparse's exit 2), `--ephemeral`
  requires a non-empty `--title` and at least one non-empty `--criterion`
  (a gate with no criteria would pass vacuously), and it cannot be combined
  with `--async`/`--status`/`--run-job`. An explicit `id` is used verbatim as
  `subject.taskId`; without one it is `ephemeral:<slug-of-title>`. Regression:
  `tests/test_cli.py::TestJudgeEphemeralCLI` (6 tests) drives the real CLI
  against a real scratch repository and asserts zero mutation of the five
  surfaces criterion 1 names — `git status`, the index, `.gitreins/tasks.yaml`,
  `.gitreins/history`, the current branch — plus refs, stash and an
  ignore-proof census of `.gitreins`. Docs: `docs/cli-reference.md` §5
  (ephemeral option table, a new usage fence the CLI-examples checker replays,
  and the exit-code/`--async` refusals) and `docs/evidence-contract-v1.md`
  (the v1 automation surface is now fenced, since all three commands parse).

### Fixed
- **A gitleaks config/load failure is no longer reported as a secret finding
  (DF-GITREINS-POC-54)** — `engine/guard_manager.py` classified any non-zero
  gitleaks exit by looking for a finding tally, found none for an uncompilable
  `.gitleaks.toml`, and printed `✗ secrets — FAIL (gitleaks: reported findings
  (count unavailable))`. An operator then hunted a secret that did not exist (or
  bypassed the gate) while **no scan had happened**. The leg now classifies Go's
  regexp compile failure as a CONFIG/LOAD error and names the offending pattern:
  `✗ secrets — CONFIG ERROR (gitleaks config failed to compile: *.log)`. It
  stays FAIL — fail-closed, never a pass — and the built-in cross-check's own
  findings still ride along in the scanner attribution
  (`engine/types.py:scanner_config_error_status` + `render_secrets_scanners`).
  Regression: `tests/test_guard_manager.py::TestGitleaksConfigErrorClassification`
  (6 tests, both Go quote shapes, plus an over-classification control that a
  genuine leak still reads as a finding) and
  `tests/test_types.py::TestSecretsScannerAttribution` (the CONFIG ERROR render,
  in `engine/types.py`).

## [0.15.0] - 2026-09-22

### Added
- **The Jev resolution gate is reachable from both surfaces (JEVRES-002)** —
  JEVRES-001 built the pipeline (`engine/resolution.py`) but left it with no
  caller. `gitreins resolve "<question>" [--budget N] [--json]` runs it from a
  shell: human output names the verdict band, the probability, `missing_kind`
  and the bundle manifest (file → provenance, score, bytes); `--json` emits
  the full verdict object for scripting. The MCP server registers
  `context.resolve` (question + optional budget) returning the same verdict
  object, so an agent can ask the repo instead of reading it. Both surfaces
  borrow the engine's exit discipline unchanged — RESOLVED/REVIEW exit 0,
  UNRESOLVED and ABSTAIN exit 1, an ABSTAIN carrying a named
  `abstain_reason` (a low score, a dead key and an exhausted budget are
  different failures with different fixes). No second resolver: both surfaces
  call `engine.resolution.resolve()`. Docs: `docs/cli-reference.md` §15,
  `docs/mcp-api.md` (tool 13 of the now 13-tool surface), and the tool-count
  claims across `docs/architecture.md`, `docs/onboarding.md`, README and
  CONTRIBUTING. Regression: `tests/test_cli_resolve.py` (5 tests) and
  `tests/test_mcp_server.py::TestContextResolve` (5 tests), hermetic through
  the engine's endpoint/assembler seams.
- **`ruff format` is gated in CI and in the guard's lint lane (GR-GAP-063)**
  — formatting cleanliness lived only as prose in task briefs: the CI workflow
  grepped zero hits for `ruff` (it ran no ruff at all), and
  `.gitreins/config.yaml`'s lint lane graded `ruff check` alone, which accepts
  a file the formatter would rewrite. Nine tracked files had drifted from
  `ruff format` and no gate could see it until an idle sweep paid it down
  (repaired in `4a55784`) — and the tree drifted again after that. Both halves
  now run `ruff format --check`: a `Verify formatting with ruff format --check`
  step in `.github/workflows/ci.yml` (before `Run guards`, using the ruff the
  existing `pip install -e ".[dev]"` step already installs) and a format
  sub-check inside `GuardManager._check_lint` over the SAME graded scope the
  check step used (`--force-exclude`, so a config-excluded file is not graded
  merely because it was named; an all-excluded list stays the named skip it
  was). The lane's verdict shape is unchanged — one `lint` `GuardResult`,
  formatting failures failing it — and the failure output names every drifted
  file plus the `ruff format <files>` command that fixes them. `--check` and
  not `--diff`/bare `ruff format`: those exit 0 on differences (and the bare
  form silently rewrites the tree), the false-green shape GR-GAP-061 hit.
  Regression: `tests/test_guard_format_check.py` (RED with the sub-check
  disabled — 7 failures) alongside `tests/test_ci_workflow_pins.py`'s
  `TestRuffFormatGate`.

### Fixed
- **`gitreins install` ignores the QA run ledger in consumer repos
  (DF-GITREINS-POC-31)** — the installer's `.gitignore` template
  (`GITREINS_GITIGNORE_ENTRIES`) listed `tasks.yaml`, `config.yaml.bak`,
  `usage.jsonl` and `logs/`, but not `qa-ledger.jsonl`. The ignore for the
  ledger existed only in GitReins' own checkout — added by `67eca8f`, the same
  commit that introduced the ledger — so the one place it was NOT needed was
  the only place it was applied. On a fresh agent (wheel 0.14.0)
  `git check-ignore .gitreins/qa-ledger.jsonl` exited 1 and the next
  `git add -A && git commit` landed `create mode 100644
  .gitreins/qa-ledger.jsonl` in the consumer's history, rows carrying the agent
  id, the server, evidence paths under a fleet host, findings and the landed
  commit. The tuple now carries the entry, so both `install` and `init` (which
  share `_gitignore_entries_for_project`) protect it. The vendor `.gitignore`
  comment is unchanged — it already states the intent ("runtime artifact. Point
  GITREINS_QA_LEDGER at a tracked path to version it": opting IN to versioning
  is the documented path, not the default). Regression:
  `tests/test_cli.py::TestInstallGitignoreTemplate` — `git check-ignore` exit 0
  for the ledger plus a parametrized sweep over `GITREINS_GITIGNORE_ENTRIES`
  (each entry's artifact is ignored AND absent from `git status`), so the next
  runtime artifact added to the tuple cannot be forgotten.
- **`gitreins commit-audit` names its skip and honors the documented `mode`
  placement (DF-GITREINS-POC-30)** — the command promised "Validate a commit
  message against staged diff" and, on the state `gitreins install` + `init`
  leave behind (no `commit_audit` stage in `pipeline.stages[]`), exited 0 with
  stdout AND stderr empty: it audited nothing and said nothing, so a
  commit-msg hook was indistinguishable from a passing audit. It now prints a
  named skip line and still exits 0:
  `commit audit: no pipeline stage with type commit_audit for trigger commit-msg — audit NOT run`
  (the wording distinguishes the three states — no stage, stage not armed for
  this trigger, stage armed but its `condition` excluded it — and the
  not-armed case names the `on: [commit-msg]` fix). `mode` also resolves with
  an EXPLICIT precedence now: the pipeline stage's own `mode` >
  `defaults.commit_audit.mode` > top-level `commit_audit.mode` > `warn`.
  `_load_commit_audit_config` returned `cfg.get("commit_audit", {})` — top
  level only — so the stage-scoped placement the CLI reference described was
  dead config (a stage-level `mode: block` stayed "(Warning only — commit will
  proceed)" with exit 0) and `defaults.commit_audit.mode` was dead entirely;
  only the undocumented top-level placement blocked. The top-level key is
  still honored, so nothing that worked before changed behavior — verified
  against all four measured placements plus the CLI as a subprocess in a
  scratch repo. Regression: `tests/test_commit_audit.py`
  (`TestResolveCommitAuditMode`, `TestCommitAuditModePrecedence`,
  `TestCommitAuditSkipLine` — 16 of 18 RED against the unfixed engine, the two
  that stay green being the backward-compat guards).
- **`judge.status` payloads carry an additive `running` boolean and the docs
  ship a poll loop keyed on the terminal status set (DF-GITREINS-POC-24)** —
  the payload's `{"status": "running"}` is a poll-phase value; the terminal
  value is `{"status": "complete" | "error"}`, and a client following the
  natural "poll until running == false" pattern had no field to poll and
  looped forever. Every `judge.status` payload (and every disk job record,
  MCP and CLI alike) now also carries `"running": true` while the job is
  dispatched/running and `"running": false` once terminal; the three `status`
  strings and every existing field are unchanged, and a record written by an
  older build (no `running` key) is reported as `running: false`. An
  old-build record that gets auto-resumed reports `running: true` again (the
  resume claim write is a current-build write). docs/mcp-api.md §11 gained a
  worked poll loop keyed on `status in {"complete", "error"}` with an
  explicit warning against polling a bare `running` field on older builds.
  Regression: `tests/test_mcp_server.py::TestJudgeAsyncPersistence` —
  `test_judge_status_running_boolean_fresh_and_terminal` (exact key-set pins
  for the fresh/running and terminal payloads), `test_old_build_record_
  without_running_key_reports_not_running`, `test_old_build_record_resumes_
  and_reports_running` (all three RED on the pre-fix code: `KeyError:
  'running'`), plus a record-shape assertion in `tests/test_job_store.py`.
- **The tier-2 compaction valve meters the cumulative budget it protects
  (GR-GAP-062)** — the proactive compaction check compared
  `cumulative_prompt_tok`, which the loop maintains as the LARGEST SINGLE
  CALL's prompt size (`engine/evaluator.py:1218`, `max(...)`), against
  `compaction_threshold × max_input_tokens`, a share of the CUMULATIVE input
  budget that `EvalCap` enforces (`engine/eval_cap.py:122,177`). On any rung
  where the budget dwarfs a single prompt (the fleet runs 2M–24M against
  ~50k prompts) the threshold was unreachable: compaction never fired,
  `reset_context_tracking()` never ran, and the counter walked into the hard
  cap, which returns INCOMPLETE and loses the verdict mid-write. The valve now
  reads `self.eval_cap.cumulative_input_tokens` — the same quantity the cap
  meters — and the warning line shows both figures so operators can tell them
  apart. Regression:
  `tests/test_evaluator.py::TestTransportFailureClassification::test_compaction_fires_on_cumulative_consumption_not_prompt_size`
  (RED under the old comparison: 1000-token prompts against a 5%×100k
  threshold never fired; GREEN: fires once cumulative consumption crosses
  5000).
- **An MCP-dispatched evaluation now persists its verdict into
  `.gitreins/history` (DF-GITREINS-POC-23)** — the MCP paths wrote only the
  job record, so `gitreins serve` / `gitreins report` / the static judgment
  page never showed an MCP-driven run (live: a completed
  `~/.local/share/gitreins/jobs/job-326f9cbf….json` beside a workdir with
  history enabled whose `.gitreins/history` did not exist). The verdict
  construction and the persister call moved out of the CLI into the shared
  `engine.persist.build_verdict_data` / `persist_evaluation`, which the CLI,
  the MCP async job and the MCP `wait=true` sync path all call; the record
  carries `job_id` and a `source` marker (`mcp` / `mcp-sync`). Persistence is
  non-fatal and silent on stdout (the MCP channel is JSON-RPC), and the async
  job persists BEFORE it lands its terminal state, so a job that reads
  `complete` always has its verdict on disk.

## [0.14.0] — 2026-09-18

### Added
- **An executable `python -m gitreins` — the interpreter form installed
  pre-commit hooks pin (DF-024, 509acff)** — the generated hook pins the
  gitreins that ran `install` (the absolute console-script path when one
  launched the command, otherwise `<sys.executable> -m gitreins`), and the
  package had no `__main__.py`, so that second form could never run:
  `/.../python: No module named gitreins.__main__; 'gitreins' is a package and
  cannot be directly executed` (exit 1). Because the hook ends with `exit $?`,
  every repo whose hook carried the pinned interpreter form had a pre-commit
  gate that BLOCKED all commits with an opaque Python message instead of
  running secrets/lint/tests — while the CHANGELOG, the hook template's own
  comment and `docs/dogfood/diagnostics.md` all advertise that form.
  `gitreins/__main__.py` delegates to `cli.main` (`sys.exit(main())`) with no
  other side effects, so `python -m gitreins <command>` behaves exactly like
  the console script — including the exit code, which is what the hook depends
  on. `tests/test_cli.py::TestPreCommitHookPathPinning::test_pinned_python_m_invocation_is_actually_runnable`
  runs the pinned form from a foreign cwd (the consumer-install shape) and
  asserts exit 0 plus a version banner.
- **A board id gate so one id means one finding (QA-GITREINS-POC-8, 4495a60)** —
  the QA filing path numbered its per-cycle findings from 1, so each cycle
  re-used `QA-GITREINS-POC-1` (later -2, -3) for a different finding: 12 rows
  ended up sharing 3 ids, title/id dedupe could never match, and the board
  reported the duplicates as pre-existing errors on every run.
  `scripts/check_board_ids.py` fails on a NEW duplicate id, a row missing
  id/title/status, and a baseline entry whose count no longer matches the board
  (the baseline may only shrink); `.coding-hermes/board/id-baseline.json`
  grandfathers the 12 legacy rows by count, `.coding-hermes/board/README.md`
  writes the rule down, and CI runs the gate as **"Verify board id hygiene"**.
- **QA runs in the static judgment page too (JVIEW-007)** — the QA run ledger
  became a first-class data source, `gitreins serve` exposes it at `GET /api/qa`
  and renders it, but `scripts/judgment_viewer.py` (the standalone page published
  without a server) still showed task verdicts only, so the harness' own QA
  history stayed invisible exactly where the record is browsed off-line. The
  generator now reads the same `engine.qa_ledger` rows and renders a **QA Runs**
  panel with a PASS/FAIL badge, kind, cells summary, exit code, commit and the
  ledger path under the list — and degrades to "no QA runs recorded (ledger: …)"
  on an absent, unreadable or half-garbage ledger instead of dying. Tests:
  `tests/test_judgment_viewer_script.py` (4 — absent ledger, rows present,
  unreadable ledger, and a generated page carrying the section).
- **Per-judgment tokens and cost in the judgment viewer (JVIEW-006)** — the
  judge's token spend lives in `.gitreins/usage.jsonl` and carries no task id, so
  the economics of quality were invisible next to the verdicts that produced it.
  `engine/usage.py` attributes each usage line to the verdict whose
  `evaluated_at` is the earliest one at or after the line's `ts` (1:1, so a line
  is never double-counted; a line that precedes no verdict stays unattributed),
  and `gitreins serve` now exposes the join: `GET /api/verdicts/<d>/<h>` carries
  a `usage` block (`tokens_in/out`, `cache_read/write`, `rows`, `steps`,
  `cost_usd`, `priced`, `model`) when telemetry is traceable, `GET /api/stats` an
  aggregate `usage` summary (`judgements`, `verdicts`, `unattributed`, tokens,
  `cost_usd`, `priced`/`unpriced`, `prices_configured`). Costs come from the
  checkout's own rates (`usage.price_per_1m_input/_output`, model defaulting to
  `defaults.model`) — with none configured the reader reports tokens with
  `priced: false` and `cost_usd: null` instead of inventing a rate. The SPA shows
  a cost badge in the detail pane and an aggregate Judge spend card in the stats
  header (`unpriced` + the reason when rates are missing).
- **Worker evidence embedded in the verdict directory (JVIEW-005)** — a verdict
  recorded *what* was decided but not the run that produced it: the worker brief
  and driver log usually live in `/tmp` and die with the tick, and the record
  named a commit without the patch the judge actually graded. `task complete`
  now copies the run's artifacts next to `verdict.json` — `worker-brief.md`
  (`GITREINS_WORKER_BRIEF`, else `<checkout>/.gitreins/worker-brief.md`, first
  32 KiB), `driver-log.tail.txt` (`GITREINS_DRIVER_LOG`, last 16 KiB),
  `commit.patch` (the patch of the stamped commit — the fix as landed) and
  `worktree.patch` (`git diff HEAD`, the uncommitted diff the judge read, kept
  separate so a permanently dirty checkout cannot pass its noise off as the fix;
  patches bounded at 256 KiB) — lists them in `verdict.json → evidence.items`
  with `bytes`/`truncated`/`source`, and `gitreins serve` renders them as an
  **Evidence** section in the detail pane behind an additive, manifest-bound
  route (`/api/verdicts/<date>/<hash>/evidence/<name>`). Collection is
  best-effort: an absent or unreadable source is omitted (never faked as an
  empty file) and can never fail a verdict; a clipped artifact names the bytes
  it dropped.
- **MCP onboarding: the server names itself, and a client can be written from
  the docs (DF-GITREINS-POC-5)** — the stdio server used to start silently: a
  client that piped a request in and read nothing back could not tell "still
  starting" from "died before reading stdin", and `docs/mcp-api.md` had no
  usable client example. `run_stdio()` now writes exactly one acknowledgement
  line to **stderr** (name, version, protocol, tool count, resolved workdir)
  and one named exit line on stdin EOF — stderr because stdout is
  protocol-pure and an unsolicited line there would corrupt the stream — and
  `python -m gitreins_mcp.server --version` answers the version without
  opening a transport. `docs/mcp-api.md` gained a copy-pasteable raw JSON-RPC
  quick start (shell one-liner + a 20-line Python client) naming the three
  traps that cost a debugging session: one response per line,
  `notifications/*` never answers, and unknown method/tool is `-32601`.
  `docs/cli-reference.md` documents the acknowledgement and exit line.
- **QA run ledger (QA-GITREINS-POC-7)** — QA verdicts were recorded nowhere
  durable: `worktree fresh|repro|dogfood` outcomes lived in stdout and in the
  gitignored, ceiling-pruned disposable registry, so the harness record covered
  `task complete` verdicts (dev / foreman work) and no QA verdicts at all.
  Every QA run now appends one row to a QA ledger, and `gitreins qa record`
  accepts a run produced outside the harness (a fleet QA lane, a bunker
  battery). `gitreins qa list` reads it back and `gitreins report` prints a QA
  block. Rows carry the fleet QA-ledger keys (`ts`, `project`, `status`,
  `cells`, `findings`, `evidence`, `note`) plus harness extras (`kind`,
  `verdict`, `run_id`, `exit_code`, `commit`, `harness_version`, `detail`), so
  a consumer that already reads that schema can read a harness-written ledger;
  `GITREINS_QA_LEDGER` points the ledger at a fleet file. Recording never fails
  the run it records — a write failure or `qa_ledger.enabled: false` is
  reported on stderr and the run's exit code is unchanged.

### Fixed
- **A truncated task store loaded as a silent partial list (DF-GITREINS-POC-22)** —
  `yaml.dump` always terminates the store with a newline, so a store whose final
  byte is not one was cut short mid-write; the loader accepted whatever parsed,
  returned rc 0, printed no warning and left no `.corrupt-<hash>` sidecar — so
  the next write destroyed the dropped tasks. The loader now reports the
  truncation loudly on **stderr** (stdout stays JSON-RPC-pure for the MCP stdio
  server, POC-5 law), preserves the raw bytes aside through the same
  content-addressed mechanism as an unreadable store, and still serves what
  parsed; the MCP fixture seeds `tasks.yaml` in canonical form.
- **A zero-work `gitreins guard` printed a clean PASS (TRUST-001)** — on a clean
  tree the guard printed "Tier 1 Guards: PASS" with exit 0 while its own
  persisted log said `lint="No Python files staged"` and
  `tests="No files staged — skipped"`, and the LSP gate reported "clean"
  whenever its server was not installed: a gate that never ran was
  indistinguishable from one that passed, which CI and merge-back both consume
  as truth. Skips are now labelled (`~` plus the reason instead of a checkmark,
  zero-work skips in lint/tests/lsp/static-analysis), `cmd_guard_run` prints
  `Tier 1: DEGRADED PASS (skips: ...)` and exits **2** unless
  `guards.allow_skips` is true (`init` writes `allow_skips: true` for fresh
  repos), `verdict.json` carries
  `stages.tier1.{degraded,skipped_steps,degradation_reason}`,
  `gitreins worktree merge` refuses a PASS whose Tier 1 record carries skips,
  and the guard run log records a DEGRADED overall line plus `[SKIP]` entries
  with the reason. A guard disabled by config, or replaced by the language's own
  gate (Go vet/test/build), is not a degradation.
- **Corrupted state was destroyed instead of preserved (QA-GITREINS-POC-6)** — an
  unreadable `.gitreins/tasks.yaml` was warned about and then REPLACED
  (200-byte payload → 145-byte fresh file, no copy anywhere, exit 0); a
  binary-corrupted QA ledger and `verdict.json` killed `qa list`/`report` with
  `UnicodeDecodeError` tracebacks and lost the rows already salvaged; an
  undecodable `.gitreins/config.yaml` raised out of `load_defaults()` instead of
  falling back. The task store is now preserved as
  `<tasks.yaml>.corrupt-<sha256[:12]>` before any write (content-addressed, so
  repeated loads do not churn sidecars) and the write is REFUSED when even that
  copy cannot be made (`TaskStateCorruptError` → one `error:` line + exit 1), the
  ledger decodes with `errors="replace"` so a garbage line costs that line only,
  an undecodable verdict is skipped like a malformed one, and an unreadable
  config degrades to the built-in defaults with a named warning while a wrong
  VALUE still raises. 20 tests in `tests/test_corrupted_state_restart.py`,
  observed through the real CLI boundary.
- **MCP `protocolVersion` was pinned to one revision (DF-GITREINS-POC-20)** —
  `initialize` answered the hardcoded `2024-11-05` for every client.
  `SUPPORTED_PROTOCOL_VERSIONS` now advertises the four revisions that share the
  session `initialize` handshake and the tools-only capability surface this
  stdio server implements (2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05):
  `initialize` echoes a supported request, otherwise answers `2025-11-25` plus
  one stderr line naming the mismatch and the revisions a client may retry
  with, and an unknown **notification** (no id) is no longer answered with
  `-32601` — a JSON-RPC notification must not get a response. 2026-07-28 is
  deliberately NOT advertised (it removed the initialize handshake).
- **A quiescent LSP spawn read as a clean tree, and the gopls integration test
  failed on it (INT-FLAKE-4)** — `run_lsp_check` returns `[]` both for "the
  server is healthy and found nothing" and for "the server never checked the
  file", so a load-dependent stall was indistinguishable from a clean tree (and
  the guard's LSP lane reported one as the other). Reproduced under CPU load:
  a gopls v0.22 spawn answers `workspace/symbol` and resolves definitions and
  document symbols while publishing no `publishDiagnostics` for 42 s — and
  re-sending the same content as a `textDocument/didChange` publishes the check
  in **0.01 s**. Root cause: the `didOpen` lands before gopls holds a snapshot
  for the file, after which the check simply never runs. `engine/lsp.py` now
  opens each file once and, when the server has not published for it within
  `recheck_after` (default 5 s — a healthy server publishes in 0.06-1.5 s even
  under load), re-sends the same content as a change to force the check;
  `run_lsp_check_status` reports `published` (did the server report on every
  file — an empty list counts), `rechecks`, `server_ready` (a real
  `workspace/symbol` round trip, opt-in via `probe=True`) and `stalled` with a
  named reason. `run_lsp_check` keeps its diagnostics-only contract for the
  guard. The gopls integration test now retries fresh servers on the readiness
  signal inside a wall-clock stall budget (the attempt count is only a ceiling),
  asserts strictly when the server *did* report, and reports a never-reported
  spawn as a distinct non-failing diagnostic.
- **A detached judge job was polled under a fixed 30 s deadline
  (INT-FLAKE-3)** — the async-dispatch test polls `judge --status` for a
  *detached worker process*, so its runtime scales with machine load while the
  deadline was a constant: one of the Tier-2 judge's twelve parallel full-suite
  runs went red with `subprocess.TimeoutExpired` although the job was healthy
  (11/12 and 8/8 local runs green). The budget is now derived from the measured
  workload — the 1-minute load average per CPU, refined with the wall time of
  the first `judge --status` child actually observed — clamped to 30-240 s, and
  exhausting it is only a failure for a job that is genuinely stuck: a worker
  pid that is gone (or an errored job) still fails, while a worker that is
  still running is reported as a distinct, non-failing slow-run diagnostic.
  Tests cover the budget derivation (idle/loaded/slow-child/capped/non-POSIX),
  the stuck-job failure path and the live-worker diagnostic.
- **The disposable reap treated a benign race as an infrastructure failure
  (INT-CI-11)** — a CI-only red on a board-only commit:
  `could not reap disposable worktree .../.disposable/run-…: fatal: Invalid
  path '<repo>/.git/worktrees/run-…': No such file or directory`, which turned
  `worktree repro -k 3` into a failure (`assert 2 == 0`) and went green on a
  rerun. A parallel repro farm reaps its `k` trees at once, so one run's
  repo-wide `git worktree prune` can delete another run's admin metadata
  (`<git-common-dir>/worktrees/<run-id>`, or the whole `worktrees/` directory
  via `delete_worktrees_dir_if_empty`) between that command's worktree-list
  snapshot and its own path resolution — git then exits non-zero even though the
  tree is already gone. The reap is now **idempotent**: on a non-zero `git
  worktree remove` the decision is made from the registry state, not the exit
  code — a tree git no longer tracks is already reaped (any leftover directory
  is deleted, metadata pruned) and only a tree that is still registered, or a
  directory that cannot be deleted, still raises. All git metadata mutations are
  serialized under the manager's cross-process registry lock, so the farm's own
  reaps can no longer race each other. Before/after proof in the tick record:
  the same stale state raised `WorktreeError` and left the tree on disk before
  the fix, and is reaped cleanly after it.
- **The MCP handshake reported a version that disagreed with the CLI and
  README (DF-GITREINS-POC-5)** — `initialize` answered with a hardcoded
  `"version": "0.1.0"` while the shipped release was 0.13.0, so a client
  reasoning about the tool surface from `serverInfo.version` reasoned about
  the PoC (12 tools shipped since; `docs/mcp-api.md` even called the field "a
  display constant"). `serverInfo.version` now reports `engine.version` — the
  same source `gitreins --version` reads, falling back to `pyproject.toml` on
  a bare checkout — and `PROTOCOL_VERSION`/`SERVER_NAME` are single constants.
  A regression test pins CLI == package == handshake and fails if a doc pins a
  stale server version literal; `docs/architecture.md` no longer opens with a
  frozen "IMPLEMENTED (v0.1.0)" banner, and the PoC-era transcripts in
  `specs/02-MCP-Protocol.md` carry a note saying where the live value comes
  from.
- **Tier 1 evidence was cut mid-line and the 4 KB cap was not a cap
  (DF-GITREINS-POC-5)** — the head+tail bound sliced at raw character offsets,
  so a verdict's `output` ended in a broken fragment
  (`…tests/test_case_50 PASSED [`) and resumed with the other half of that same
  line, and the omission marker was added on top of the budget (4027 chars for
  a 4000 cap). Both cuts now land on line boundaries and the marker is charged
  against the cap, naming how many chars and lines went and flagging the one
  documented exception (a single line longer than its side's budget — minified
  JSON, one huge traceback line — is cut mid-line and says so). Hoisted
  FAILED/ERROR ids are themselves budgeted, and the marker spends only the room
  the cap actually leaves: a 200-char budget on a 200-failure payload reports
  how many ids it could not carry instead of returning 1123 chars for it (the
  Tier-2 judge caught that on the first submission of this row). Live: a 28 KB
  pytest payload serializes to 3891 chars, head ending at a newline, tail
  starting at a test line.
- **A whole-tree lint graded files the repo's own ruff config excludes
  (DF-GITREINS-POC-18)** — `exclude`/`extend-exclude` apply only while ruff
  recurses into directories, so passing an explicit file list (what `gitreins
  guard` does) linted a tracked scratch tree the repo deliberately excludes:
  `guard --full` reported F401/E402 in `sandbox/` on every run and could never
  go green, which trains readers to ignore the strongest gate. The lint lane
  now lints with `ruff check --force-exclude` and resolves the real scope with
  `--show-files`, reporting it (`ruff: clean (96 tracked files, 19 excluded by
  config)`); a list the config excludes ENTIRELY is a named skip, not a clean
  pass. Diff/staged mode follows the same rule.
- **`-x` + xdist made a real test failure exit 2, and the judge read it as an
  interruption (INT-FLAKE-2)** — xdist's `DSession` raises
  `Interrupted(KeyboardInterrupt)` when maxfail trips, which pytest maps onto
  `ExitCode.INTERRUPTED`, so a failing suite reported the same code as a
  signalled run. The tier1 tests step now records `data.pytest_outcome`
  (`kind`/`detail`/`first_failing_test`/`failures`/`interrupted`, via
  `engine.types.pytest_outcome`) instead of leaving a bare exit code, and says
  `maxfail` (real failure) vs `interrupted` (signalled) vs
  `interrupted-unclassified` (evidence too short) explicitly.
- **Step capture kept only the first 2000 chars** — the head-only slice landed
  where pytest's short test summary begins, so the DF-GITREINS-POC-8
  head+tail evidence bound had no tail to preserve and the failing test id
  never reached `verdict.json`. The whole output is now kept and bounded once,
  at serialization.
- **A CLI test could silently acquire a live provider call (INT-FLAKE-1)** —
  `test_full_task_lifecycle_subprocess` completed a task without
  `--skip-tier2`, so whenever the caller's shell exported one of the
  credentials `engine/llm.py` falls back to (a foreman session does) the
  child ran a real Tier 2 evaluation inside the test's 30 s subprocess
  timeout: green in CI, intermittently red under the parallel guard. Every
  CLI subprocess test now starts from a hermetic environment (ambient
  provider credentials stripped, LLM endpoint pinned to a loopback dead
  port), each lifecycle step asserts its exit status and reports both
  streams on failure, and two regression tests pin the failure mode — a
  sentinel socket proving a Tier 1-only lifecycle never dials the endpoint,
  and four concurrent lifecycles proving no shared task store.
- **CI installed its analyzer from a floating `@latest` (INT-CI-8)** — the
  workflow's `go install honnef.co/go/tools/cmd/staticcheck@latest` resolved on
  the runner, so run 34628610209 failed test (3.12) after v0.8.1 pulled a newer
  Go toolchain and `proxy.golang.org` answered `stream error: stream ID 37;
  INTERNAL_ERROR` for the `golang.org/x/tools` zip — while the identical commit
  passed the next run, i.e. a transient network failure arriving as a code
  failure. The step now pins the version in `STATICCHECK_VERSION`, retries the
  install three times with growing backoff, falls back to `GOPROXY=direct` on
  the last attempt, verifies the installed binary, and fails the job loudly
  when every attempt failed (a bare `for` loop ends on its last `sleep`, so the
  status is checked explicitly instead of read off the loop).
  `tests/test_ci_workflow_pins.py` guards the pin, the retry and the loud
  failure so neither can fall out again.

## [0.13.0] — 2026-09-16

### Added
- **Worktree fleet** — per-task worktrees (`gitreins task worktree <id>`, registry,
  list/clean), canonical shared board across trees, worktree-correct guard/judge semantics
  (merge-base diff, staged-scoped secrets, verdict tree stamps), judge-gated merge-back
  (AUTO/REBASE/HOLD/MANUAL), and a bounded parallel worker fleet
- **`gitreins serve`** — live judgment browser: local web server + JSON API over
  `.gitreins/history`, board events, and the scheduler tick ledger
- **Judge verdict evidence bounding** — step evidence capped/split (head+tail) with
  FAILED/ERROR lines hoisted; guard failures name the failing test
- **Docs-drift CI guard** — README banner version vs pyproject + count claims enforced
  (`scripts/check_docs_drift.py`)

### Fixed
- config-less `guard`/`commit` false-green (refuse without config; MCP `guard.run` too)
- single-flight judge race across instances; orphaned async-job resume leases
- deepseek max_output_tokens clamp; pytest exit-5 treated as pass-with-warning
- hermetic static-tool discovery (cppcheck PATH independence); test interpreter pinning


### Added
- **PR #2 (carterlasalle, merged 4779fd2)** — quality-gate correctness + evaluator hardening:
  - **Four "PASS-but-failing" bugs fixed** (all reproduced live on main, fixed on branch, 8 regression tests in `tests/test_quality_gate_regressions.py`):
    1. Pipeline exceptions returned `passed=True` even without `pass_on_error` (dead code made every pipeline crash pass)
    2. Failing script steps with `on_fail: continue` were marked passed
    3. Default tier-1 lint/test commands carried `2>/dev/null || true`, zeroing exit codes (all languages)
    4. Cap-hit partial verdicts reported COMPLETE when only ANY criterion was verified
  - Mandatory test-verification hard rule in the evaluator prompt (no PASS on test/build claims without command output)
  - `scan_security` ast-grep tool (CodeRabbit essential rules, SARIF findings) for deterministic security scanning
  - `prompt_template` pipeline config is now actually wired through as the evaluator system prompt (was a no-op `pass`)
  - Judge token usage persisted to `.gitreins/usage.jsonl` (best-effort cost telemetry, now gitignored)
  - Default-pipeline built-in secrets scanner runs under `sys.executable` + `PYTHONPATH` (fixes ModuleNotFoundError outside the venv)

## [0.12.1] — 2026-08-28

### Fixed
- **Wheel version drift (DF-015)** — the 0.12.0 wheel shipped a static `engine/version.py` reporting 0.11.0 while METADATA said 0.12.0. The built wheel now reports the installed metadata version (`engine/version.py` stays importlib.metadata-dynamic, no static literal); `gitreins --version` in the 0.12.1 wheel prints `gitreins 0.12.1`.

## [0.12.0] — 2026-08-14

### Added
- **Disk-backed async judge jobs (DF-006)** — background evaluation jobs are persisted to a shared job store (`~/.local/share/gitreins/jobs/`, override with `GITREINS_JOB_DIR`) instead of living only in MCP server memory. Jobs survive MCP server restarts; an orphaned `running` job whose process died is resumed automatically on the next `judge.status` poll. New CLI flow: `gitreins judge <task> --async` dispatches a detached worker process (survives the CLI exiting), `gitreins judge <job_id> --status` polls it (exit codes: 0 complete / 1 error / 2 running). MCP `judge.status` sees CLI-started jobs and vice versa; running responses include `pid`/`started_at`. `StepResult.to_dict()` now serializes structured `data` (verdict/items/summary) so pipeline-path results are included in judge result dicts.
- CVE-style scored severity system for commit review (`review_score_threshold`, `review_score_offset`)
- Anthropic Messages API endpoint support (auto-detected provider routing)
- DeepSeek prompt caching telemetry (`cache_read_tokens` / `cache_write_tokens` in evaluator output)
- Large-repo hardening: fast-track mode, aggressive timeout respect, `--skip-tier2` flag, token budget overflow protection
- Expanded language coverage: C++, Go, Java, Kotlin, C#, Swift, Dart, Elixir, Scala LSP + static analysis + pipeline
- MCP `propagate` tool for multi-repo quality config distribution
- Type-safe `GuardResult` / `Tier1Result` frozen dataclass (engine/types.py)
- Dedicated test files for types, guards, propagate, persist, config (+109 tests)

### Changed
- MCP: judge.evaluate/task.complete now run evaluations asynchronously (judge.status to poll) — fixes 300s client-side tool-call timeouts
- `max_input_tokens: -1` treated as unlimited (use with care — can hang on large repos)
- Default `code_context_budget: 0.70`, `compaction_threshold: 0.90`

### Fixed
- Duplicate `_parse_staticcheck` function (shadowing bug from commit 4d5f01a)
- CVE-2026-59950: bumped mcp 1.28.0→1.28.1 (Cross-Site WebSocket Hijacking, CVSS 7.6)
- LSP integration tests in CI: pyflakes+pycodestyle added to dev deps (both Python 3.10 and 3.12 affected)
- 80 ruff lint errors reduced to 0
- Flaky LSP integration test: `_lsp_read_response` retry on select timeout
- Pre-commit hook now pins the gitreins binary that ran `install` (absolute path or `python -m gitreins`) — PATH shadowing can no longer silently run a different version that skips guards (DF-011)
- Secrets guard cross-checks gitleaks-clean results against the built-in scanner in the judge pipeline tier1 (workdir mode), and the generated `.gitleaks.toml` now includes ghp_/glpat-/AIza rules (DF-012)
- Generated `.gitleaks.toml` allowlists now emit escaped regexes (`.*\.log`) instead of bare globs — bare globs made gitleaks panic and the secrets guard fail forever on fresh installs (DF-001, fixed 9a54e79, first shipped in this release)
- `gitreins init` now detects Python for plain-Python repos without a pyproject.toml (previously reported `Language: unknown` and disabled static analysis without warning — GR-GAP-026, first shipped in this release)

## [0.10.2] — 2026-07-14

### Added
- `GITREINS_MAX_ITERATIONS`, `GITREINS_MAX_TIME`, `GITREINS_MAX_INPUT_TOKENS`, `GITREINS_MAX_OUTPUT_TOKENS` environment variable overrides. Highest priority — always win over config file values.

## [0.10.1] — 2026-07-14

### Fixed
- Evaluator HTTP 400 on DeepSeek: per-request `max_tokens` now uses `max_tokens_per_call` (default 16384) instead of sending the full session budget
- Added `max_tokens_per_call` config key under `evaluator`

## [0.10.0] — 2026-07-14

### Added
- **CodeRabbit-style commit review engine** — `commit_audit` section with three review modes:
  - `message`: validate commit message vs diff (original Tier 2)
  - `review`: single-pass code review for bugs, security, anti-patterns
  - `agent`: multi-turn LLM with read_file/search_pattern for deep analysis
- Configurable review checks: bugs, security, anti_patterns, style, performance
- `review_severity` control (critical-only / standard / all)
- `review_suggest_fix` toggle for inline fix suggestions
- `sandbox/test_review_sample.py` live demo

## [0.9.1] — 2026-07-14

### Changed
- Raised tight timeouts: LSP 10s→60s, lint 30s→120s, git commands 10s→60s, PyPI check 5s→15s
- Config fix instructions now included in timeout error messages

## [0.9.0] — 2026-07-14

### Added
- **LLM commit message auditor** — Tier 2 validates commit messages against staged diffs
- Configurable strictness: lenient / standard / strict
- Configurable mode: warn / block / suggest
- `show_diff` config key — displays git diff alongside audit results

## [0.8.2] — 2026-07-14

### Fixed
- `max_output_tokens` default 128K with per-provider clamping
- Language-aware default pipeline (prevents pytest on Go projects)
- `pass_on_error` config key
- Expanded API key fallback chain (KIMI, GROQ, OPENROUTER)

## [0.8.1] — 2026-07-13

### Fixed
- `tier1_passed: null` regression from default pipeline injection in `load_pipeline_config()`

## [0.8.0] — 2026-07-13

### Added
- **Evaluator `file_scope`** — restrict analysis to changed files only, no full-codebase chasing
- Graded release with config trailing zeros cleanup

## [0.7.9] — 2026-07-13

### Changed
- Defaults tuned for large-context models: `code_context_budget: 0.70`, `compaction_threshold: 0.90`
- LSP fixed (pyflakes deps), 746/746 tests pass

## [0.7.8] — 2026-07-13

### Added
- Configurable `compaction_threshold` (default 0.70) and `code_context_budget` (default 0.30)
- 5 regression tests for compaction behavior

## [0.7.7] — 2026-07-13

### Added
- **Token budget awareness** — LLM evaluator knows its limits
- `max_input_tokens` cap read from evaluator config
- Code context capped at 30% of input budget, compaction triggered at 60%

## [0.7.6] — 2026-07-13

### Added
- LSP guard (Tier 1, off by default) — catches undefined vars, type errors per-staged-file
- Static analysis guard (Tier 1, off by default) — runs type checker
- Both feed optional diagnostics to Tier 2 LLM evaluator

## [0.7.5] — 2026-07-13

### Added
- **Evaluator compaction** — context checkpointing + resume loop for large projects
- **Code context pre-loading** — evaluator gets changed code in initial prompt
- `check_for_updates: true` with update notifications

### Changed
- `max_tokens` default 2048→131072

## [0.7.4] — 2026-07-12

### Added
- Code context pre-loading — evaluator gets changed code in initial prompt

## [0.7.3] — 2026-07-12

### Added
- `mcp_gitreins_configure` — hot-reload LLM keys/model at runtime

## [0.7.2] — 2026-07-12

### Added
- `.gitleaks.toml` auto-generation — 500x faster secrets scan (256MB→509KB, 30s→52ms)

## [0.7.1] — 2026-07-12

### Added
- Dogfooded GitReins on itself — pre-commit hook blocks secrets

## [0.7.0] — 2026-07-12

### Added
- **Verdict persistence** — `.gitreins/history/` with verdict.json per judge run
- **Smart init** (`gitreins init`) — auto-detects language, test command, size-appropriate caps
- **diff/full test modes** — `test_mode: diff` only runs tests on changed packages
- Cleaner guard output

## [0.6.0] — 2026-07-11

### Added
- **Diff-mode test selection** for pre-commit guards — only tests packages with staged changes
- Safety trigger: full suite runs when config/pyproject.toml/Makefile is staged

## [0.5.1] — 2026-07-11

### Fixed
- CI fix + GitHub/PyPI metadata

## [0.5.0] — 2026-07-11

### Added
- **Unified defaults** (`engine/config.py`) — single source of truth for all config values
- **Update checker** — notifies when new versions are available on PyPI

## [0.4.1] — 2026-07-10

### Fixed
- Default model changed from `deepseek-chat` (legacy) to `deepseek-v4-flash`

## [0.4.0] — 2026-07-10

### Added
- **DeepSeek defaults** — canonical model names, API base URLs
- **Cache token tracking** — `cache_read_tokens` / `cache_write_tokens` in evaluator output
- Per-provider `max_output_tokens` clamping

## [0.3.2] — 2026-07-09

### Added
- Pipeline cap regression tests

## [0.3.1] — 2026-07-09

### Changed
- Pipeline `max_iterations` defaults to -1 (unlimited) so evaluator config takes over

## [0.3.0] — 2026-07-09

### Added
- **Individual cap keys** — `max_time`, `max_input_tokens`, `max_output_tokens` alongside `max_iterations`
- **Tool-call discount** — tool calls cost 0.1 iterations (10 tool calls = 1 reasoning turn)
- `eval_cap` string format for combined caps
- Real LLM integration tests for eval cap stopping behavior

## [0.2.2] — 2026-07-08

### Added
- Decimal token notation support (0.1M, 1.5k)

## [0.2.1] — 2026-07-08

### Added
- Cross-repo `workdir` parameter on MCP tools

## [0.2.0] — 2026-07-08

### Added
- **Flexible evaluator caps** — iterations, time, and token budgets
- Cross-repo task workdir
- OpenRouter secrets detection

## [0.1.4] — 2026-07-07

### Changed
- Evaluator default max_iterations: 15→100

## [0.1.3] — 2026-07-07

### Added
- `max_iterations` exhaustion tests + default=100 verification

## [0.1.2] — 2026-07-06

### Added
- Linux man page installation support

## [0.1.1] — 2026-07-06

### Added
- `gitreins install` subcommand

## [0.1.0] — 2026-07-05

### Added
- **Initial release** — pip-installable Python package
- Pre-commit hook: secrets detection (regex-based)
- Tier 1 guards: secrets, lint, build, tests
- Dead code detector (Python AST-based)
- Skylos multi-language dead code detection (opt-in)
- `eval-runner.py` pattern for standalone evaluation
- 221 tests (unit + integration)
- GitHub Actions CI (lint + test + guard)
- MIT LICENSE, CONTRIBUTING.md, SECURITY.md

[Unreleased]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.23.0...HEAD
[0.23.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.21.0...v0.22.0
[0.21.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.20.0...v0.21.0
[0.10.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.8.2...v0.9.0
[0.8.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.9...v0.8.0
[0.7.9]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.8...v0.7.9
[0.7.8]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.7...v0.7.8
[0.7.7]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.6...v0.7.7
[0.7.6]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.5...v0.7.6
[0.7.5]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.4...v0.7.5
[0.7.4]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.3...v0.7.4
[0.7.3]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.2...v0.7.3
[0.7.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.1.4...v0.2.0
[0.1.4]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/totalwindupflightsystems/gitreins/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/totalwindupflightsystems/gitreins/releases/tag/v0.1.0
