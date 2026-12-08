# OPS-GITREINS-002 re-measurement — tick gitreins-ops-2026-12-08-11-01-35

Frozen-row verification fire (contract carried from lane note of
gitreins-ops-2026-12-06-05-10-32-fire2: verify the row, event, digest and
acceptance; do not duplicate the published event; do not push history without
privacy authorization). Re-entry gate answered fresh: tick event count 0 in
published events at base `github/main` 880ecdd6310a926ea34144e955c96a5a5e2f46bf.
Paths below use `~` for host home paths (substitution stated here; raw probe
captures stayed in `~/.hermes/cache/scratch/` and are NOT part of this
artifact — the digests below are computed from the scratch files directly).

## Arms re-measured 2026-12-08 (UTC-5 morning)

- PROOF 1 (runbook arm) — MET at the published tip.
  `~/.hermes/skills/coding-hermes-ops` reentry gate: local_head == published_tip
  880ecdd6310a, ahead 0 / behind 0, porcelain 0 lines.
  `docs/operations.md` at `github/main` names `refs/gitreins/history` as the
  canonical store, carries the concrete
  `git push gitlab-mirror refs/gitreins/history:refs/gitreins/history` and the
  bundle create+verify block, and marks the legacy `gitreins` branch RETIRED
  (commented out, dated). `.venv/bin/python scripts/check_docs_drift.py` from
  the canonical checkout `~/gitreins`:
  rc=0, "docs drift check OK: version 0.23.0 ... 4461 tests / 159 test files
  ... onboarding gitignore enumeration matches GITREINS_GITIGNORE_ENTRIES".
- PROOF 2 (off-host copy) — UNMET, unchanged.
  `git -C /home/kara/gitreins rev-parse refs/gitreins/history`
  -> b24e6450ec8a2dd332f76b44b7866626c0529e93 (moved again since the 12-07
  wiring pin 655eb227b95eda6297efda9b0f7f75e64336dcda).
  `git -C /home/kara/gitreins ls-remote gitlab-mirror refs/gitreins/history`
  -> rc=0, EMPTY (ref absent on the mirror). Same refusal class as recorded:
  the mirror's own server-side secret-detection push rule refuses the ref
  until the owner picks (a) push-rule exemption, (b) rotate + strip the three
  classified TEST-FIXTURE blobs, or (c) an alternate off-host target. That
  decision remains owner-gated; not attempted from the lane.
- PROOF 3 (survives host loss) — PARTIAL, hold still deliberate.
  Bundle arm re-run at the NEW tip:
  `git bundle create <scratch>/gitreins-history-b24e6450.bundle refs/gitreins/history`
  -> rc=0. `git bundle verify <same>` -> rc=0, "The bundle contains this ref:
  b24e6450ec8a2dd... refs/gitreins/history", "records a complete history".
  Scheduled cadence: `systemctl --user list-timers --all` shows 45 timers, none
  named gitreins-history-offhost; `systemctl --user is-enabled
  gitreins-history-offhost.timer` -> "disabled" (rc=1). Gate marker
  `~/.hermes/etc/gitreins-history-export.allow` absent. Producer log (last
  event): `~/.hermes/logs/state-backup.log` "2026-12-07 06:50:19
  gitreins-history: HELD: export gate closed ... bundle .../gitreins-
  verdict-history-20261207-065016.bundle (9760268 bytes, tip 655eb227...)
  kept local only" — the gate demonstrably fires. Latest staged bundle is
  exactly that 12-07 artifact (mtime Dec 7 06:50).

## Delta re-pin scan (standing duty re-run: ref moved since last scan pin)

Window recorded-scan-pin 024e82a6..live tip b24e6450:
`git rev-list --count` -> 56 commits; `git diff-tree -r --no-commit-id` ->
all-add deltas under `.gitreins/history/<date>/<run>/`; 175 unique added
blobs extracted read-only (`git cat-file blob`) to scratch and scanned:
`gitleaks dir --no-banner --redact` over 5.61 MB in 2.03s -> "no leaks
found", rc=0. DELTA SCAN CLEAN. This extends the bound classification run
21d2a9db (full sweep 834 commits/2275 blobs, all 82 pairs TEST-FIXTURE or
PLACEHOLDER, zero REAL); the three blobs the mirror still refuses
(.gitreins/history/2026-10-08/75864f34/worktree.patch,
2026-09-23/62f66d4d/commit.patch, 2026-09-23/6523821d/commit.patch) predate
the scan window and are unchanged — the owner decision, not any new finding,
is the only thing blocking PROOF 2/3.

## Disposition

Row stays pending (owner-gated export leg). Board event appended for THIS
tick slug; no duplicate of published event 1794171000000000385. Next fire:
repeat gate -> re-measure PROOF 2 (`ls-remote` vs `rev-parse`), PROOF 3
(timer/gate marker/last bundle), and the re-pin delta scan if the tip moved
again; if the owner lifted the hold, run the runbook push + bundle + restore
verification before closing.
