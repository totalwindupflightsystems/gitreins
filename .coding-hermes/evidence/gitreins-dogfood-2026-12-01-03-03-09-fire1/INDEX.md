# Evidence bundle — gitreins-dogfood tick 2026-12-01-03-03-09, fire 1

Arm walked: `gitreins preflight` (the pre-dispatch dispatch-decision policy, cli-reference §16) —
never driven by any prior dogfood fire of this project. Two repos:

- LIVE /home/kara/gitreins (record store 648+ records; resolution.enabled: cli+mcp true, predispatch false)
- SCRATCH /home/kara/.hermes/cache/scratch/dg-gitreins-20261201 (tiny wordcount consumer; user enables
  `predispatch: true` per docs §9, commit 0a145ef+)

## Install leg

Covered, not skipped: product tree byte-identical since ce843ef1 (the surface the 2026-11-30
battery graded); battery evidence readable at /home/kara/.hermes/qa/evidence/gitreins/qa-20261130T223027Z
(29 rows, evidence sha256 c10f6191…, manifest in place). No new bunker battery run; no SKIPPED row owed.

## Files

- A1.json / A1.time — live repo, default surface (predispatch=false): ABSTAIN, decision=dispatch,
  abstain_reason=surface-disabled, verdict.abstain_detail names the gate + enabled surfaces. exit 0, 0.71 s.
  ABSTAIN persistence: verified writes NOTHING (usage.jsonl line count 536 -> 536; 0 new history files).
- A2.json / A2.time — live repo `--surface cli`, same premise class resolve graded 0.89/evidence_quality 2
  in fire 4: policy band REVIEW, decision=dispatch-with-note, demotion_reason="evidence_quality 2 is
  below MIN_RESOLVED_EVIDENCE_QUALITY (3); the bundle was clipped — clipped evidence is never sufficient".
  exit 0, 11.12 s. `verdict` is an object (9-field record shape), no verdict_json escape.
- preflight-record-1c136339.json — copy of the persisted record .gitreins/history/2026-12-01/1c136339/verdict.json:
  band RESOLVED 0.87, source cli, NO decision/demotion field; `gitreins report` prints RESOLVED (0.87).
  Manifest census (manifest-files.txt): 11 entries, 6 are stale git-ignored build/lib/** copies
  (recurrence of DF-GITREINS-RES-1).
- B2/B3/B4/B5 (+ .time, B5.stderr) — scratch repo with predispatch: true:
  - B2 satisfied premise: RESOLVED 0.99, decision=skip-dispatch, exit 0, cold 2.20 s.
  - B3 absurd premise: REVIEW 0.58 (not < 0.50 in a tiny repo — calibration observation, one sample,
    NOT filed; POC-84's older failure (0.87-0.89 on false premises) did not reproduce).
  - B4 --surface judge_prescreen (false): ABSTAIN surface-disabled, exit 0, 0.60 s, writes nothing
    (gitreins history census: exactly 2 records after B2+B3, usage.jsonl exactly 2 lines, both real bands).
  - B5 --surface bogus: exit 2 (argparse usage error). Nothing written.
- B6 census: history 4 files (2 verdict.json + 2 summary.md), usage 2 lines — ABSTAINs wrote nothing. ✓

## Timings (Step 2b) — no PERF row

preflight is remote-bound (Jev round-trip). Observed: abstain 0.60-0.71 s; real band 1.11-11.12 s
(remote-side variance, matches PERF-2/fire-4's established attribution). Nothing a user can act on locally;
no profile, no PERF row. Headline promise operation ("is this row already done?") warm+cold measured:
cold 2.20 B2 / 11.12 A2; warm abstain 0.60-0.71 s.

## Commands (exact)

- gitreins preflight "Is JEVRES-003 already implemented?"
- gitreins preflight --surface cli "Where is allow_nested_repositories validated?" --json
- gitreins preflight "Does wc/counter.py count_words() collapse runs of whitespace to single separators?" --json
- gitreins preflight "Does this repo implement the Delorean flux capacitor charge controller?"
- gitreins preflight --surface judge_prescreen "anything at all" --json
- gitreins preflight --surface bogus "x"
- gitreins report  (live repo: Resolution gate (4) section; scratch: separate section, judge rollup untouched)

## Rig notes

- First leg A census used `find -newermt '2026-12-01'` which parsed in LOCAL tz (-05), so the A2 record
  (03:14Z = 22:14 local Nov 30) misread as unwritten; re-censused by timestamp before any finding was written.
- legB B1's python helper had an AttributeError (returncode) after the config edit applied; the commit in
  the scratch repo initially blocked by the repo's own guard: gitleaks flagged probe residue
  (legA-outputs/A2.json) staged alongside config — guard working as designed; outputs moved out of the
  repo, config committed clean (0a145ef+).
- Harness BLOCKED-note: one compound move-reset-add-commit chain was refused by the unattended consent
  gate; re-executed as single-purpose calls (nothing executed in the blocked call).
