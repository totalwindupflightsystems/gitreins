# Correction: GitReins release readiness pass-33

This correction supersedes conflicting statements in `gitreins-releng-2026-12-09-12-04-01.md`, RELEASE-030's pass-33 note and their carrier commit messages. The NO CUT decision is unchanged.

The pass was measured approximately 12:04–12:13 UTC, not through 12:20; that end time was written before it occurred.

The local 2026-12-09 verdict-directory mtime listing showed no newer directory than 37493b5f; it does not prove no verdict was minted elsewhere or that no non-degraded PASS exists anywhere. A subsequent `git grep` of `refs/gitreins/history` verdict JSON for full candidate SHA 81348b96e08605d93b34854b5445edc53f44f7df returned exit 1, no matching text in that ref. The historical 37493b5f and f391c622 details in the original report are carried from pass-32, not freshly read this pass. Whole-release judgment remains unverified.

The newest-first QA directory listing was limited to 20 entries and included the 04:22 attempt. It did not establish that no newer GitReins battery exists anywhere. The refusal and zero executed cells are carried from pass-32, not freshly read from the launch log in this pass. Candidate-bound QA remains unverified.

The two commits directly inspected by `git show --stat` were dea45b5b and 81348b96; five bookkeeping commits separate c5a314eb and the certified tip. The excluded-path diff was empty, but the exclusions include release-readiness documents: this observation is scoped to the named exclusion set and does not by itself prove all shipped inputs were compared. The publisher's curated-note inclusion is unverified; auto-generation without an explicit body path does not prove the published body could never contain those notes.

The process listing identified two repository-cwd processes, but no complete process or wave-worktree attribution was performed. No conclusion that competing builds or judges were absent should be drawn. The original says no build ran: no build was launched by this pass. A full 20-run CI history and new package build were not performed.

The artifact and board updates were made in the shared checkout, not an isolated worktree. The added metadata key `pass33_verdict_run` was new, contrary to the board-carrier commit message saying no new key was introduced; boardctl warned that task metadata keys were undeclared. The candidate and artifact hashes remain as verified in RELEASE-030. These writes were pushed to github/main; their individual hosted CI runs must be reported separately from candidate CI.
