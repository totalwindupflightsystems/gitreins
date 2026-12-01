# GitReins dogfood integration report — 2026-12-01 (tick gitreins-dogfood-2026-12-01-03-03-09, fire 1)

Promise hypothesis: *a foreman can hand `gitreins preflight` a board row's premise and get a
dispatch decision — skip-dispatch when the repo already resolves the row, dispatch-with-note when
the evidence is partial, plain dispatch when nothing is resolved, and a fail-open ABSTAIN when the
gate could not run.*

## What the arm walked

`gitreins preflight` — the cli-reference §16 surface, never driven by any prior dogfood fire
(the 2026-11-30 tick walked install/init/task/guard/judge, MCP, serve, resolve CLI + abstain +
MCP resolve). Two repos, six calls, all contract points exercised:

| # | Repo | Call | Expected (docs) | Observed | Verdict |
|---|------|------|-----------------|----------|---------|
| A1 | live (predispatch=false) | default surface | ABSTAIN, decision dispatch, exit 0, writes nothing | same; abstain_detail names gate + enabled surfaces (cli, mcp) | ✓ 0.71 s |
| A2 | live | `--surface cli` on a premise resolve grades 0.89/eq2 | demote to REVIEW/dispatch-with-note, `demotion_reason` names cause | REVIEW 0.87, demotion_reason names floor AND clipped bundle | ✓ policy 11.12 s |
| B2 | scratch, predispatch enabled | satisfied premise | RESOLVED ≥0.85 + evidence floor met → skip-dispatch | RESOLVED 0.99 → skip-dispatch | ✓ 2.20 s cold |
| B3 | scratch | absurd premise | anything <0.85 → REVIEW/UNRESOLVED | REVIEW 0.58 → dispatch-with-note | ✓ (calibration note, item 44) |
| B4 | scratch | `--surface judge_prescreen` (false) | ABSTAIN surface-disabled, exit 0, writes nothing | same, exit 0, 0.60 s, writes nothing | ✓ |
| B5 | scratch | `--surface bogus` | usage error, exit 2 | argparse rc=2 | ✓ |

A real user's setup path (the one the docs prescribe): `gitreins init` ships all four surfaces
false; enabling `predispatch` is one literal `true` in `.gitreins/config.yaml` (docs/jev-resolution-gate.md
§9 names the file, the key, the independence warning, and the `--surface` fallback). Time-to-first-success
from empty directory to a live preflight verdict: ~4 min (init 2.2 s + config edit + first verdict 2.2 s).

## Persistence — verified, and one seam

- Real bands persist exactly one `verdict.json`/`summary.md` pair + one `step:"resolution"` usage
  line each; the two ABSTAINs (A1, B4) wrote nothing (censuses committed in the evidence bundle). ✓
- `gitreins report` shows resolution records in their own section and leaves the judge pass/fail
  rollup at zero in the scratch repo. ✓
- Seam (filed DF-GITREINS-RES-3): on a floor demotion the persisted record keeps the RESOLVER band —
  `gitreins report`/record read RESOLVED 0.87 while the policy decision was dispatch-with-note with
  a demotion_reason. The annotated-row audit path reads the wrong decision from the store.

## Findings filed (see also evidence INDEX.md)

- DF-GITREINS-RES-1-R2 (P2, recurrence of DF-GITREINS-RES-1): the 2026-12-01 preflight record's
  bundle manifest names 6 stale git-ignored `build/lib/**` paths among 11 entries
  (55% of the bundle is generated residue; two real source files — engine/fingerprint.py,
  engine/llm.py — appear ONLY as build/lib copies).
- DF-GITREINS-RES-3 (P3): persisted record + report drop the preflight dispatch demotion
  (engine/persist.py:1568 persists band=verdict.verdict; the policy record of
  engine/preflight.py:decide() is never written).

## Judged not worth a row

- Absurd-premise calibration on a tiny repo (B3 REVIEW 0.58): one sample, safe band, POC-84's
  resolved defect did not reproduce — recorded in the usage skill (item 44), not filed.
- Preflight latency (0.6-11.1 s across six calls): remote-bound Jev round-trip; the local CPU share
  is negligible (established by fire 4's cProfile). Nothing a user can act on; no PERF row.

## What worked outright

Every documented contract point of §16 held: the 9-field `--json` record (verdict as object, no
verdict_json escape), the band→decision table, the evidence-floor demotion with `demotion_reason`,
ABSTAIN fail-open with exit 0, per-surface independence, `--surface` never enabling a gate, the
exit-code table, and the record shape promised by §8 (source = the surface that gated the run).
