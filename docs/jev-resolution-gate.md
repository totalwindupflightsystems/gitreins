# JEV Resolution Gate — spec

**Status:** proposed (design authority for JEVRES-001..006) · **Author:** ops session, 2026-09-20
**One line:** take a question, assemble the code that could answer it with Hilo inside a measured
token budget, and ask Jev for a *calibrated probability that the evidence resolves the question*.

---

## 1. The question this answers

Not "does this code work" — that is what the tier-2 judge already does, expensively and
open-endedly. This answers a narrower, cheaper question:

> Given a question (a task's acceptance criteria, a judge criterion, or a free-form agent
> question), **is the code we can point at sufficient to resolve it — and if not, what kind of
> piece is missing?**

Today gitreins answers that by *hoping*: a worker reads files until it feels done, and a judge
reads a diff and decides. Both burn a general-purpose LLM over an unbounded context. This
component replaces the open-ended part with a **typed, calibrated, ~$0.0003 decision over a
bounded context**.

## 2. Measured facts (live, 2026-09-20 — not documentation claims)

All numbers below were measured on this host on 2026-09-20; commands are reproducible.

| Fact | Measured value | Why it matters |
|---|---|---|
| Jev transport | `POST https://openrouter.ai/api/alpha/decisions`, model `typesafe/jev-1.13` | Jev is a **decisions** model: it returns typed answers, never text. `/chat/completions` returns 400. |
| Answer shape | `answers.<q>.noul` (0–1) / `.choice` (label + probs) / `.score` (0..N + legend) | Three primitives: probability, classification, rubric position. |
| Cost, measured | 315 in-tokens → `$0.0000132`; 30,008 in-tokens → `$0.001260336` | **$0.042/M input, $0 output.** The 28k-token bundle below costs ≈ $0.0012. |
| Batch property | several questions answered in **one** request, one flat cost | Ask resolution + missing-kind + evidence-quality together; pay once. |
| **Input ceiling** | **32,778 in-tokens accepted** (65,000 chars); 30,008 accepted (105,160 chars); rejected above ≈33k | This is the "32k context" in practice. **Usable budget ≈ 30k; spec caps the bundle at 28k.** |
| Chars per token | **content-dependent: measured 1.98 and 3.5 on the same filler family** | A fixed divisor is unsafe — see the budget law in §3.3. |
| Discriminating power | real snippet ("does this handle negatives") → `noul 0.87`; 30k tokens of filler → `0.09` | It scores **resolution**, not bulk. More code is not more answer. |
| Key availability | `GITREINS_OPENROUTER_KEY` **live**; `OPENROUTER_API_KEY` **401 expired** | Failover across all `sk-or-v1-*` candidates is mandatory, not defensive polish. |
| Hilo bundle | `hilo graph understand "<task>" --budget N` → `## MAP` / `## SIGNATURES` / `## DETAIL` with *whitespace-minified real source* + per-file `provenance` + `score` | This is the assembly primitive. |
| Hilo budget behaviour | `--budget` 2000/4000/8000 all return the **same** 8,889 chars; 16000–30000 return 41,242 chars | `--budget` is a **coarse resolution tier, not a hard clip.** The wrapper must measure and enforce its own ceiling. |
| Hilo bundle ceiling (this repo) | ~41k chars ≈ **11.8k Jev tokens** | One bundle alone cannot fill a 28k window — multi-bundle assembly is required for broad questions. |

## 3. Architecture

```
question ──► TRACE (hilo)  ──► ASSEMBLE (hilo) ──► BUDGET (measure+clip) ──► JEV (1 call) ──► BANDS (code)
             graph search        graph understand      ≤28k tokens,            noul + choice      ≥.85 RESOLVED
             graph related       per seed, tiered      line-aligned,           + score            ≥.50 REVIEW
             (path, not reads)   falls back to reads   truncation disclosed                       <.50 UNRESOLVED
                                                                                               error → ABSTAIN
```

### 3.1 Trace — the path, not the haystack

1. `hilo graph search "<question>" --limit 12` → seed files with scores and `symbols`
   (deterministic TF-IDF + BM25 — no embeddings, no API, microseconds).
2. `hilo graph related <seed> --direction reverse` → **who depends on / imports the seed**; the
   reverse edge set is the "path" through which the question's answer is wired.
3. `hilo graph impact <seed>` only when the question is *about* blast radius.
4. Hilo is **JIT** — `related`/`impact` auto-parse on first access, so no warm step is required.
   `graph stats` is **not** JIT (empty on a cold cache); never gate on it.

### 3.2 Assemble — inside the measured ceiling

1. Primary bundle: `hilo graph understand "<question>" --budget 16000` (the tier that yields
   `DETAIL` on this repo).
2. If tokens remain and the question named extra seeds, a second targeted `understand` per seed.
3. Only if still short: bounded, line-aligned reads (`sed -n`) of the top-scoring files, cap per file.
4. **Everything carries provenance.** The bundle manifest (file → provenance, score, bytes,
   truncated?) is part of the output — a verdict with no traceable bundle is not a verdict.

### 3.3 Budget law (the part that must not be improv'd)

- `--budget` **does not** guarantee the ceiling; the wrapper **measures** the assembled text and
  enforces `MAX_BUNDLE_TOKENS = 28_000` (2k margin under the measured ~30k wall).
- Token estimate must be **conservative or real**: this filler family measured **1.98** chars/token
  when repetitive and **3.5** when varied, so `chars // 3.5` can undercount by ~75% and blow the ceiling.
  Use a real tokenizer when one is available; otherwise the conservative floor `chars // 2`.
  Recompute after every bundle, and keep the measurement in the verdict so a low score can be told apart
  from a clipped bundle.
- Truncation is **line-aligned** and **disclosed** (how many bytes/lines were dropped, from where).
  **Reuse `engine/evidence_bounds.py`** — it already implements head/tail budgets with an omission
  marker and hoisted summary lines. Do not write a second truncator.
- Budget arithmetic is logged with the verdict, so a low resolution score can be told apart from
  "we ran out of room" — those are different failures with different fixes.

### 3.4 The Jev call — one request, three typed questions

```jsonc
{
  "model": "typesafe/jev-1.13",           // pin the build when thresholds matter; log the echo
  "state": "<question>\n\n<assembled bundle>",
  "questions": {
    "resolves_question": { "type": "noul",   "instructions": "Probability that the supplied code is sufficient to answer the question." },
    "missing_kind":      { "type": "choice", "instructions": "If the code does not resolve it, what is absent?",
                           "criteria": { "none": "...", "implementation": "...", "test": "...", "wiring": "...", "config": "...", "docs": "..." } },
    "evidence_quality":  { "type": "score",  "instructions": "How directly does the bundle address the question?",
                           "criteria": ["mentions only", "adjacent code", "the exact code path", "the exact path plus its test"] }
  }
}
```

### 3.5 Bands live in CODE, never in the model

| `resolves_question` | Verdict | Action |
|---|---|---|
| ≥ 0.85 **and the evidence floor is met** | `RESOLVED` | skip the expensive path (pre-dispatch) / confirmatory judge |
| 0.50 – 0.85, or ≥ 0.85 with weak/incomplete evidence | `REVIEW` | dispatch with a note; a human or the full judge looks |
| < 0.50 | `UNRESOLVED` | dispatch/continue; `missing_kind` names what to build |
| transport error, 401/402/429 on **every** key, malformed answer | **`ABSTAIN`** | **fail closed** — never silently "resolved" |

Thresholds are config, tunable without touching Jev. Fail-closed is doctrine, not preference: a
silent PASS here would let unresolved work through the cheapest gate in the system.

**The evidence floor's values** (`engine/resolution.py`): the rubric floor is
`MIN_RESOLVED_EVIDENCE_QUALITY = 3` — the strongest evidence_quality position ("the exact
path plus its test"; 0 = mentions only, 1 = adjacent code, 2 = the exact code path). The
strong provenance condition is an entry whose `provenance` is one of the recognized strong
sources (`ast_exact` or `bounded-read`) with a **source score ≥ 0.80**. Clipped or
budget-exhausted evidence is never sufficient, and a `None` rubric score never passes.

A production `RESOLVED` also requires the strongest evidence-rubric position, a non-empty
manifest with at least one entry carrying recognized provenance and a strong source score, and no clipping or
budget exhaustion. This is an evidence floor, not a replacement for the probability thresholds:
lexical overlap can produce a high probability while the bundle only mentions a premise. Such a
verdict is demoted to `REVIEW`, which preserves the dispatch-with-note path. The calibration corpus
includes independent false-premise fixtures for the exact Go and Rust guard-engine questions.

## 4. Where it plugs into gitreins

| # | Integration | What changes | Value |
|---|---|---|---|
| 1 | **Pre-dispatch premise check** | before a worker is dispatched for a board row, resolve the row's criteria; `RESOLVED` ⇒ do not dispatch, annotate the row with the bundle + probability — **shipped in this repo as `gitreins preflight` (JEVRES-003, `engine/preflight.py`); the foreman-side wiring is external** | kills the duplicate/wasted-worker class directly |
| 2 | **Judge pre-screen (tier 1.5)** | run resolve over `diff + criteria`; feed `missing_kind` and per-criterion probabilities to the judge | cheap triage; the judge stops re-deriving what is absent |
| 3 | **MCP tool + CLI** | `gitreins resolve "<question>"` and MCP `context.resolve` | agents ask the repo instead of reading it — the context-saving primitive |
| 4 | **Per-criterion attribution** | resolution probability per acceptance criterion in the verdict artifact | turns "3/3 criteria PASS" into "3/3 PASS, 0.91/0.88/0.93" with the code path cited |

## 5. Drift surfaces that this work MUST sync (learned the hard way in this repo)

- **MCP tool count is claimed in ≥5 docs** (`architecture.md:37`, `cli-reference.md:334`,
  `evaluator-loop.md:86` and `:119`, `mcp-api.md:4`). Adding `context.resolve` makes all of them
  stale — the existing MCP tool-count drift class (GR-GAP-017) recurs here.
- **README + CONTRIBUTING test counts** must move in the same commit as new tests or CI's drift
  gate goes red (GR-GAP-061 class).
- Docs links must resolve (`docs/` link checks run in the PM sweep).

## 6. Honest limits (decide these explicitly, do not discover them at runtime)

1. **One bundle ≈ 11.8k tokens on this repo.** Broad questions need 2–3 bundles or bounded reads;
   the assembler must be allowed to say "budget exhausted" rather than pretend coverage.
2. **Precision beats volume** (filler scored 0.09). Do not pad to fill the window.
3. **Egress:** the bundle leaves the host for OpenRouter → TypeSafe. Anything assembled is
   third-party-bound; respect the existing secret-scanning posture (never bundle `.env`, keys, or
   anything the secrets guard would block). Add an explicit exclusion filter.
   The filter also refuses paths the repository does not own as source: a path git ignores
   (`git check-ignore` semantics) and a path under a build-output directory (`build/**`,
   `dist/**`) are never seeds, `related` paths, `understand` blocks or bounded reads. Measured
   cause (DF-GITREINS-RES-1-R2): a local build left `build/lib/**` copies beside the real
   modules, the graph index ranked them, and one preflight record claimed 6 of its 11 manifest
   slots from copies HEAD does not contain. Findings must cite the real source, never its
   build copy — so the exclusion is structural, not a scoring preference.
   CLI resolve and MCP `context.resolve` disclose question-named excluded paths in
   `named_excluded_paths` (omitted when none are detected); the CLI also prints an
   `Excluded:` line. Path-shaped tokens and existing local filenames are checked
   against the same egress policy without reading their contents. This disclosure
   does not change the verdict band: an unrelated manifest cannot establish what
   an excluded file contains.
4. **Calibration drifts between Jev builds** — log the returned model id with every verdict.
5. **This is a signal, not a gate** — `RESOLVED` may skip *dispatch*, but it must never be the sole
   authority for a merge/commit. Same doctrine as the injection guard's "routing signal" rule.

## 7. Task decomposition (filed as board rows)

| Row | Scope | Depends on |
|---|---|---|
| `JEVRES-001` | `engine/resolution.py` core: trace → assemble → budget (reusing `evidence_bounds`) → Jev call with key failover → fail-closed bands. Hermetic tests (mock endpoint) + live battery | — |
| `JEVRES-002` | Surface: `gitreins resolve` CLI + MCP `context.resolve` + **the 5 doc count/location syncs** | 001 |
| `JEVRES-003` | Pre-dispatch premise check wiring in the foreman/board path (`RESOLVED` ⇒ annotate, don't dispatch) | 001 |
| `JEVRES-004` | Judge pre-screen (tier 1.5) + per-criterion resolution probabilities in the verdict artifact | 001 |
| `JEVRES-005` | Calibration harness: labeled resolved/not-resolved corpus, threshold sweep, regression battery | 001 |
| `JEVRES-006` | Config + docs: knobs (model, bands, token ceiling, per-surface enable), `docs/jev-resolution-gate.md` cross-links | 002 |

## 8. Acceptance criteria (apply to every row)

- Behaviour proven by **live** output, not a self-report; the live numbers in §2 are the reference.
- Fail-closed is tested: with every key invalid, the verdict is `ABSTAIN`, exit non-zero, and **no**
  surface reads it as success.
- Budget ceiling proven: a synthetic 40k-token bundle is clipped to ≤28k, line-aligned, with the
  omission disclosed in the manifest.
- Full repo suite + ruff clean; README/CONTRIBUTING counts synced in the same commit.
- Every verdict artifact carries: probability, verdict band, `missing_kind`, bundle manifest,
  model build id, token counts, cost — and is **persisted where `gitreins serve` can show it**
  (the DF-GITREINS-POC-23 lesson: an invisible verdict is not an audit trail).
- That persistence is closed for the gate's own surfaces (DF-GITREINS-POC-36): a real band from
  `gitreins resolve`, `gitreins preflight` or MCP `context.resolve` lands in `.gitreins/history`
  through ONE shared writer (`engine.persist.persist_resolution`) as a record marked
  `kind: "resolution"` carrying its `source` and band. `gitreins report` lists those records in
  their own section (they are never counted in the judge pass/fail rollup), `GET /api/verdicts`
  hands back the marker, and `GET /api/stats` keeps counting judgments only. Each Jev call also
  appends one `step: "resolution"` row to `.gitreins/usage.jsonl` with the tokens the API
  reported. An `ABSTAIN` — surface-disabled, no credentials, transport error, malformed answer —
  writes NOTHING: a non-event is not a verdict, and `history.enabled: false` means no record and
  no usage line either.

## 9. Enabling a surface

Every surface of this gate ships **disabled**, and that is deliberate: resolving a question
is a real egress (the assembled bundle leaves the host for OpenRouter → TypeSafe), and the
two judge-adjacent surfaces have no calibration numbers until JEVRES-005 lands. Only an
explicit literal `true` opens a surface — an absent key, an absent `resolution:` block and a
wrong-typed value all read as OFF (`engine/resolution.py` `surface_enabled`). That is why a
surface nobody enabled answers `ABSTAIN` with `abstain_reason: surface-disabled` and exit 1
instead of guessing.

The four switches are **independent**, so "the gate is disabled here" is never a fact about
a repo — only about one surface. A checkout that enables just `cli` (enough for
`gitreins resolve`) still abstains on `predispatch`, the default surface for
`gitreins preflight`; there is no implicit fall-through from one surface to another (an
unenabled surface must not egress, and a dispatch decision must not depend on which surface
happened to be on). `enabled_surfaces` answers the whole set, and the disabled record's
`abstain_detail` names it, so the two ways out are always visible: enable this surface, or
run the check on one that is already on — `gitreins preflight --surface cli "<row>"`
(DF-GITREINS-POC-81; `docs/cli-reference.md` §16).

One block in `.gitreins/config.yaml` drives all four surfaces (`engine/config.py`,
JEVRES-006). This is the complete block — the comments are the contract, not decoration:

```yaml
resolution:
  enabled:                 # a surface is ON only when its value is literally `true`
    cli: true              # `gitreins resolve`
    mcp: false             # the MCP `context.resolve` tool
    predispatch: false     # `gitreins preflight` (JEVRES-003); stays false until JEVRES-005
    judge_prescreen: false # judge tier-1.5 pre-screen (JEVRES-004); stays false until JEVRES-005
  model: typesafe/jev-1.13 # the Jev build the bands were calibrated against; every verdict logs the id it returned
  tokens_max: 28000        # bundle ceiling — an over-budget bundle is clipped and the omission disclosed, never silently truncated
  bands:
    resolved_at: 0.85      # probability >= this ⇒ RESOLVED *when the evidence floor is met* (its values are defined in §3.5); a preflight may skip a dispatch
    review_at: 0.50        # >= this and < resolved_at ⇒ REVIEW (a human or the full judge looks)
  egress_exclude:          # extra globs that are never assembled into a bundle, on top of the built-in secret floor
    - internal/keys.py
    - vendor/*
```

`gitreins init` already materializes exactly this block — with **all four surfaces
`false`** — and preserves a hand-authored block verbatim on a rerun. `model`, `tokens_max`
and `bands` may be omitted: an omitted key is the built-in default measured in §2, not a
different posture. Enabling a surface is therefore an explicit user act, never an init side
effect. The first time `cli` or `mcp` is `true`, the bundle you ask about leaves the host for
a third party; `predispatch` and `judge_prescreen` additionally spend an unmeasured
probability band (JEVRES-005). Type the `true` yourself — do not expect a default to do it.

Enabled, the CLI surface runs for real:

```bash
gitreins resolve "Does engine/evidence_bounds.py truncate text?"
```

Disabled, the same command fails closed and names this section:

```bash
gitreins resolve "Does the Jev gate run when nothing enabled it?"
# ABSTAIN (exit 1) — abstain_reason: surface-disabled
#   fix: set resolution.enabled.cli: true in .gitreins/config.yaml to
#   enable it (see docs/jev-resolution-gate.md §9)
```
