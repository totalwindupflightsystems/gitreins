# DF-CRIER-529 — Proof 2: judge run against a deliberately unavailable provider

## What was run

Scratch task `DF-CRIER-529-PROOF2` ("ungraded arm must not force FAIL", one
criterion carrying FAILIF + PROOF), started and judged from inside this
worktree with the FIX present (engine/gate.py, engine/pipeline.py,
engine/judge.py, engine/persist.py uncommitted at run time — the run graded
the working tree).

The judge env script (kept outside the repo, scratch cache:
`~/.hermes/cache/scratch/df529-proof2-judge.sh`) FIRST unsets every ambient
`GITREINS_LLM_*` variable, then exports:

```
GITREINS_LLM_BASE_URL=http://127.0.0.1:9/v1
GITREINS_LLM_MODEL=offline-proof
GITREINS_LLM_API_KEY=offline-proof
GITREINS_LLM_PROVIDER=openai
GITREINS_LLM_SKIP_MODEL_CHECK=1
```

`GITREINS_LLM_SKIP_MODEL_CHECK=1` was required once: the judge's lane-coherence
probe (`/v1/models`) refused the dead endpoint BEFORE any judging ran
("judge lane incoherent: ... refusing to judge model offline-proof", exit 1 —
first attempt, evidence rot-none). Port 9 is a deliberately unreachable
provider: every LLM call retried 3× and failed with
`Connection refused` — the same 429/503/transport infra-fault class as the
ground-truth run 69d31424.

## Commands + exit codes

| command | exit |
|---|---|
| `.venv/bin/gitreins task create DF-CRIER-529-PROOF2 'ungraded arm must not force FAIL' '<criteria>'` | 0 |
| `.venv/bin/gitreins task start DF-CRIER-529-PROOF2` | 0 |
| proof env script → `.venv/bin/gitreins judge DF-CRIER-529-PROOF2` (first attempt, probe refuses dead endpoint) | 1 |
| proof env script → `.venv/bin/gitreins judge DF-CRIER-529-PROOF2` (with skip-model-check) | **0** |
| `ls -t .gitreins/history/*/*/verdict.json \| head -1` | newest verdict (below) |
| `.venv/bin/python -m pytest tests/test_coverage_arms.py -q` | 0 (17 passed) |
| `.venv/bin/gitreins task delete DF-CRIER-529-PROOF2` | 0 (cleanup) |
| `git checkout -- .gitreins/tasks.yaml` where modified (cleanup) | done |

## Proof verdict

- Verdict path: `.gitreins/history/2026-12-01/097c9cfd/verdict.json`
  (worktree: /home/kara/worktrees/gitreins-DF-CRIER-529, branch wt/DF-CRIER-529, HEAD 1701b44e at grade time)
- `overall`: **"Overall: PASS ✓"** — `passed: true` (judge exit code 0)
- `pass_class`: `degraded`  (a partial judged pass — merges gate on this, so
  an infra-fault pass can never merge silently; closeout adoption also refuses
  `ungraded_criteria` records)
- arm status field: top-level `coverage_arms`:
  `[{"criterion": "<task criterion>", "status": "ungraded", "cause": "provider_fault"}]`
  — also present at `stages.tier2.coverage_arms` and
  `stages.tier2.steps[0].data.coverage_arms`
- `ungraded_criteria`: the criterion is still NAMED (top level, stage, and the
  rendered summary line "✗ Coverage FAILED — ungraded: <criterion>") — the arm
  stays visible; only the classification changed
- `evaluator summary (tier2 data)`: "Evaluator error: LLM call failed: LLM
  request failed after 3 attempts (provider=openai model=offline-proof
  url=http://127.0.0.1:9/v1/chat/completions) — Connection refused" — the
  infra fault is named in the persisted verdict itself
- `merge_recommendation`: `needs_review`

Before the fix this exact scenario serialized `passed: false` with the
ungraded arm as the only non-pass signal (ground truth: crier run 69d31424,
graded 228803c7, all 3 items PASS / tier2 COMPLETE / Overall FAIL,
pass_class=degraded).

## First-attempt caveat (disclosed)

The very first proof judge run (exit 1) never judged: the lane-coherence probe
refused the unreachable provider. Its only artifact was the refusal message —
no verdict was produced (checked: no new history dir beyond 43f6c550 from
attempt 1 which ran AFTER adding skip-model-check; that run additionally hit
the tier-1 test-count guard, see below). The PASS verdict above is attempt 2.

Between attempts 1 and 2 the tier-1 `tests` guard failed on test-count drift —
the new regression test file (17 tests, 143rd file) invalidated the
collection-count pins in README.md/CONTRIBUTING.md. The counts were resynced
to 4113/143 (5 doc lines), which is why attempt 2 passes tier 1 clean.

## Cleanup

- `gitreins task delete DF-CRIER-529-PROOF2` — done before commit.
- `.gitreins/tasks.yaml` restored to the pre-task content; `.gitreins/history`
  is NOT committed (evidence reads from the on-disk verdict, which survives in
  the workspace).
