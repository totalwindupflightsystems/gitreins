# QA-GITREINS-18 — chaos-disconnect cut evidence (2026-12-07)

Tick: gitreins-foreman-2026-12-07-09-13-05 — AC3 + consolidated receipt.
Worktree: /home/kara/worktrees/gitreins-QA-GITREINS-18 (branch wt/QA-GITREINS-18).
Evidence-only row: no test, source, harness, or README changes; no board row touched.

## (a) Harness cut source (read-only, quoted)

`/home/kara/.hermes/scripts/bunker-qa.sh` line 4940 (verbatim, `grep -n -A4 'NO_PROXY' | head -40`):

```
4940:  HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9 NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 GOFLAGS=-mod=mod GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local timeout \$disc_window bash -c "\${native_cmd:-$native_cmd}"
```

Exact env reproduced for the manual probes (GOFLAGS/GOPROXY/GOSUMDB/GOTOOLCHAIN are Go-only
and irrelevant to the two curl probes; HTTP/HTTPS/ALL/NO/no_proxy set verbatim):

```
HTTP_PROXY=http://127.0.0.1:9
HTTPS_PROXY=http://127.0.0.1:9
ALL_PROXY=http://127.0.0.1:9
NO_PROXY=127.0.0.1,localhost,::1
no_proxy=127.0.0.1,localhost,::1
```

## external — probe 1: external egress severed under the cut

Command:

```
env HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9 \
    NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 \
    curl -sS -m 10 https://example.com; echo "external_rc=$?"
```

Observed output:

```
curl: (7) Failed to connect to example.com port 443 via 127.0.0.1 after 0 ms: Could not connect to server
external_rc=7
```

external = connection refused on the dead proxy port — egress severed, not a timeout
(routed to 127.0.0.1:9 as designed, exit code 7).

## loopback — probe 2: loopback traffic survives the cut

Server: `.venv/bin/python -m http.server 23457 --bind 127.0.0.1 --directory .coding-hermes`
(listen check first: `LISTEN 0 5 127.0.0.1:23457 ... users:(("python",pid=1972485,fd=4))`).
Note: ports 8765 and 8767 were already occupied by unrelated daemons (chimera, crier);
23457 verified owned by this worktree's server before probing.

Command:

```
env HTTP_PROXY=http://127.0.0.1:9 HTTPS_PROXY=http://127.0.0.1:9 ALL_PROXY=http://127.0.0.1:9 \
    NO_PROXY=127.0.0.1,localhost,::1 no_proxy=127.0.0.1,localhost,::1 \
    curl -sS -m 5 -o /dev/null -w '%{http_code}\n' http://127.0.0.1:23457/dogfood-log.md
```

Observed output:

```
200
```

loopback under the SAME cut env returned HTTP 200 (proxied-through? no — NO_PROXY covers
127.0.0.1 so curl went direct to the local server).

Server killed after the probe (`ss` shows no listener remaining).

## Baseline suite (uncut)

Command: `.venv/bin/python -m pytest tests/ -q --override-ini=addopts=`

- SUITE_EXIT=0
- PASSED=4435, FAILED=0, SKIPPED=17, ERRORS=0 (pytest summary verbatim: `4435 passed, 17 skipped, 2 warnings in 985.06s (0:16:25)`)

## Under-cut suite (cut env exported)

Command: with HTTP_PROXY=HTTPS_PROXY=ALL_PROXY=http://127.0.0.1:9 and
NO_PROXY=no_proxy=127.0.0.1,localhost,::1 exported,
`.venv/bin/python -m pytest tests/ -q --override-ini=addopts=`

- SUITE_EXIT=0
- PASSED=4435, FAILED=0, SKIPPED=17, ERRORS=0 (pytest summary verbatim: `4435 passed, 17 skipped, 2 warnings in 839.37s (0:13:59)`)
- identical counts to baseline (4435 passed / 17 skipped both runs; only wall time differs).

Named test under the cut (full-suite coverage, then re-run solo for a focused receipt):

```
.venv/bin/python -m pytest tests/test_task_complete_progress.py::TestTaskCompleteProgress::test_complete_prints_job_id_and_phase_lines_before_verdict -q --override-ini=addopts=
---- output: `. [100%] / 1 passed in 15.87s / NAMED_TEST_EXIT=0 ----
```

Result line (verbatim node id):

```
tests/test_task_complete_progress.py::TestTaskCompleteProgress::test_complete_prints_job_id_and_phase_lines_before_verdict PASSED
```

## Acceptance

grep -E 'SUITE_EXIT=0|external|loopback|test_complete_prints_job_id' — all four classes present in this file:
SUITE_EXIT=0 (baseline and under-cut), external probe output above, loopback 200 output
above, and the named-test PASSED line above.
