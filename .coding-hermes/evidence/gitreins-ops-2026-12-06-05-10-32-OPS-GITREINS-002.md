# OPS-GITREINS-002 operational recheck

Tick: gitreins-ops-2026-12-06-05-10-32
Measured published code/board base: 7e73ee739e069f9e6552728edc5ae1e24f6b4a66

Read-only probes on the canonical checkout:

- `git ls-remote gitlab-mirror refs/gitreins/history`: exit 0, no output. The named mirror did not advertise the history ref.
- `git rev-parse refs/gitreins/history`: `d565c301416853fc295bf98bd1669b7a1412af8e` (exit 0). This is a live mutable ref, not the code commit above.
- `git show github/main:docs/operations.md | grep -n -E 'refs/gitreins/history|gitlab-mirror|RETIRED|b2d945db'`: exit 0; line 151 still says `git push <private-remote> refs/gitreins/history:refs/gitreins/history`, line 159 marks the legacy push retired, and line 162 quotes historical tip `b2d945db`. The concrete-remote runbook criterion remains unmet.
- `systemctl --user list-timers --all --no-pager | grep -i gitreins`: exit 1, no matches. `crontab -l | grep -iE 'gitreins|bundle'`: exit 1, no matches. These name-filtered probes do not rule out differently named jobs or prove the absence of a scheduled-run log.

Row remains pending. The required push and bundle creation were not run: the history contains verdict and agent evidence, and the mirror's privacy/authorization for that content has not been established. No conclusion is made about other off-host copies. The scheduled fresh-bundle log and docs-drift command were not verified this tick. Prior PM row note already identifies the absent remote ref; this audit records the new live tip and current runbook state. No service was restarted or cleanup performed.

DuckBrain recall for this row in namespace gitreins timed out after 300 seconds; memory state is unverified.
