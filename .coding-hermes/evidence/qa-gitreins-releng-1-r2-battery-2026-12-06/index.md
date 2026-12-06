# QA-GITREINS-RELENG-1-R2: partial, invalid clean-host run

Overall verdict: BLOCKED / INCOMPLETE. This is not a clean-host battery or release verdict. The worker launched before checking the chosen host's own agent list; two pre-existing agents were later found. The worker stopped the QA script, harvested its available logs, and attempted to destroy only its agent. Destruction timed out; the agent was still listed at the last check. No foreign agent was touched. Clean qualification of other candidates remains unverified.

Tested revision: `dfd394ad12ca32d4cac9419444e7ea72c7e2ce36`. Target: bunker-las-02; agent `5591e67c`. Launch record: 2026-12-06T14:17:33Z. Launcher rejected the assigned linked worktree because it requires `.git` to be a directory; a separate scratch clone of that revision was used instead, contrary to the brief's worktree-only instruction. The command was `BUNKER_QA_SERVER=bunker-las-02 BUNKER_QA_PROJECT_IDENTITY=gitreins BUNKER_QA_TTL=6h BUNKER_QA_EVIDENCE=/tmp/bunker-qa-evidence-qa-gitreins-releng-1-r2-2026-12-06.jsonl ~/.hermes/scripts/bunker-qa.sh launch /home/kara/.hermes/cache/scratch/gitreins-QA-GITREINS-RELENG-1-R2-qa-0wFXQd`. The harness target binding identified gitreins and recorded the tested SHA.

The agent ledger is `cells/qa-evidence.jsonl`; logs are preserved under `cells/qa-logs-1156841/`. The harvest contains 15 `.log` files, of which 11 are nonempty and four are empty (buildx, compose, toolchain and zig). Empty files are retained as evidence, not treated as verified cells. Durations are unknown unless explicitly recorded. These are partial observations, not a complete cell census.

| Cell | Result | Duration | Log |
| --- | --- | --- | --- |
| toolchain-bootstrap | OK, with node unavailable (INFO) | unknown | cells/qa-logs-1156841/venv.log, node.log, toolchain-before.log |
| fresh-install | OK | unknown | cells/qa-logs-1156841/inst.log |
| lint | OK | unknown | cells/qa-logs-1156841/lint.log |
| tests | OK, pytest baseline | 118s | cells/qa-logs-1156841/tests.log |
| docker_build | N/A, no Dockerfile | unknown | none |
| compose_config | N/A, no compose file | unknown | none |
| ci-pass | FAIL, act returned 1 during setup-python | unknown | cells/qa-logs-1156841/ci.log |
| ci-act | UNVERIFIED | unknown | cells/qa-logs-1156841/ci.log |
| upgrade | OK, 0.21.0 to HEAD | unknown | cells/qa-logs-1156841/up1.log, up2.log |
| docker-deploy | SKIPPED, safety gate | unknown | none |
| ui-probe | N/A, no web UI | unknown | none |
| chaos-disconnect | interrupted, no verdict | unknown | cells/qa-logs-1156841/disc.log |
| remaining cells | not established; run interrupted | unknown | none |

Finding requiring triage: act CI failed in setup-python; its log is retained. The native test pass does not make act CI green, and this failure has not been established as a product bug. Hosted CI was not checked.

Non-interference: bunker-mvp's two preflight agents remained; two unrelated agents appeared there afterward. On bunker-las-02, two agents with creation timestamps before launch remained when last listed, but a pre-launch list was not taken. No statement of zero host interference is possible. See `preflight.txt`. This run's agent destruction timed out after 120 seconds and its post-destroy state was still running; operator follow-up is required.
