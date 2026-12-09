# OPS-GITREINS-002 verdict-history secrets review — 2026-12-09

Scope: the ENTIRE reachable history of `refs/gitreins/history` at pin
`96834d599396d29d807b43251c6ca2318b851e6b`: 901 commits, ~102.9 MB of diffs, scanned by gitleaks
(`gitleaks git --log-opts="refs/gitreins/history"`, default ruleset + repo
`.gitleaks.toml` extension rules). No sampling. Raw findings: 234, across
137 (commit, file, rule) pairs and 79 distinct commits; 31 distinct matched
values. No credential values are recorded below (all masked).

## Verdict: NO GENUINE LEAK — every finding dispositioned CLEAN

Every matched value is either (a) byte-identical to a synthetic literal in
the repo's own secrets-guard test fixtures, (b) an obvious placeholder, or
(c) a prose false positive ("token check", "api_key_source", board-row text
describing scanning policy). This supercedes the 2026-12-06 tip-tree scan
(`ops-gitreins-002-secrets-scan-2026-12-06.md`), which held because earlier
reachable history was unreviewed; the hold on the REVIEW leg is lifted.

## Disposition of the findings named in the 2026-12-06 evidence

| commit | blob | verdict | justification |
|---|---|---|---|
| 3003a8ac | .gitreins/history/2026-09-23/31a50b34/commit.patch | CLEAN | AWS-shaped value is the synthetic `AKIA12…CDEF` test literal (matches tests/test_guard_manager.py:565); "GITHUB_TOKEN=" line is the same fixture context |
| c39d3847 | .gitreins/history/2026-09-23/6523821d/commit.patch | CLEAN | `sk-abcdef…1234XYZ` and api_key writer lines are test code writing placeholders for the secrets guard |
| d6834de7 | .gitreins/history/2026-10-23/3f2d59e3/summary.md | CLEAN | matches are the variable name `api_key_source` and harness prose; no credential value |
| d9fd656d | .gitreins/history/2026-11-25/032d8a02/worktree.patch | CLEAN | matches are board-row titles about gitleaks scope policy; no credential value |

## Distinct matched values (all masked)

| value (masked) | rule | hits | verdict | justification |
|---|---|---|---|---|
| `estimated=<number>` | generic-api-key | 82 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| `AKIAJG…R5TU` | aws-access-token | 50 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| `sk-premise…cation` | sk-api-key | 24 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| `ghp_123456…123456` | github-pat | 22 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| `sk-complet…rework` | sk-api-key | 16 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| `sk-abcdefg…234XYZ` | sk-api-key | 11 | CLEAN | placeholder "sk-abcdef...1234XYZ" written by test code inside the patch (fixture writer for the secrets guard) |
| `sk-4-versi…idence` | sk-api-key | 11 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| `sk-test-12…567890` | sk-api-key | 9 | CLEAN | placeholder "sk-test-...567890" in worktree.patch test-code diff |
| `AKIA12…CDEF` | generic-api-key | 3 | CLEAN | synthetic literal from tests/test_guard_manager.py:565 (verified byte-identical against the in-repo test fixture) |
| `sk-complet…t-read` | sk-api-key | 3 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| `sk_live_01…234567` | stripe-access-token | 2 | CLEAN | sequential hex placeholder quoted in a judge reproduction narrative of the guard FAIL path (scratch-repo test, not a live Stripe key) |
| `sk-proj-ab…uvwxyz` | sk-api-key | 1 | CLEAN | alphabet-sequence placeholder "sk-proj-...uvwxyz" in a test-code diff line (OPENAI_API_KEY fixture writer) |


## Per-finding dispositions (all 234 findings, grouped by commit/file/rule)

| commit | blob | rule | lines | verdict | justification |
|---|---|---|---|---|---|
| 01c90511 | .gitreins/history/2026-10-09/de3dc890/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 01c90511 | .gitreins/history/2026-10-09/de3dc890/verdict.json | generic-api-key | 166 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 024e82a6 | .gitreins/history/2026-12-06/21d2a9db/summary.md | aws-access-token | 16, 31, 49 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 024e82a6 | .gitreins/history/2026-12-06/21d2a9db/summary.md | sk-api-key | 16, 31, 49 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 024e82a6 | .gitreins/history/2026-12-06/21d2a9db/verdict.json | aws-access-token | 36, 106, 136, 439, 463, 542 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 024e82a6 | .gitreins/history/2026-12-06/21d2a9db/verdict.json | sk-api-key | 36, 106, 136, 463, 542 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 078538f0 | .gitreins/history/2026-11-05/985caa5a/commit.patch | github-pat | 211 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 078538f0 | .gitreins/history/2026-11-05/985caa5a/commit.patch | sk-api-key | 242, 250 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 0a5f1346 | .gitreins/history/2026-10-23/1606269c/summary.md | generic-api-key | 21 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 0a5f1346 | .gitreins/history/2026-10-23/1606269c/verdict.json | generic-api-key | 183 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 136eb923 | .gitreins/history/2026-10-23/28b77b0d/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 136eb923 | .gitreins/history/2026-10-23/28b77b0d/verdict.json | generic-api-key | 172 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 1afcedc0 | .gitreins/history/2026-10-26/f0c9dcd1/commit.patch | sk-api-key | 44, 45 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 1c3e1cb6 | .gitreins/history/2026-11-03/1fac2a90/commit.patch | github-pat | 145 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 1c3e1cb6 | .gitreins/history/2026-11-03/1fac2a90/commit.patch | sk-api-key | 176, 184 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 1dd2fae4 | .gitreins/history/2026-11-15/255e16e8/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 1dd2fae4 | .gitreins/history/2026-11-15/255e16e8/verdict.json | generic-api-key | 248 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 1f85bbdc | .gitreins/history/2026-12-03/cf646ac2/commit.patch | sk-api-key | 37 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 24d97c03 | .gitreins/history/2026-10-07/990983ea/commit.patch | github-pat | 209, 250 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 25614bbd | .gitreins/history/2026-10-07/2f92d729/commit.patch | github-pat | 209, 250 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 25ec1fbb | .gitreins/history/2026-09-23/b269ff56/summary.md | generic-api-key | 25 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 25ec1fbb | .gitreins/history/2026-09-23/b269ff56/verdict.json | generic-api-key | 174 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 29d1977d | .gitreins/history/2026-10-07/6de1ec72/commit.patch | sk-api-key | 25, 26 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 2b6eb50a | .gitreins/history/2026-10-07/4d590acb/commit.patch | sk-api-key | 25, 26 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 2c04bce3 | .gitreins/history/2026-10-26/55881364/summary.md | generic-api-key | 21 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 2c04bce3 | .gitreins/history/2026-10-26/55881364/verdict.json | generic-api-key | 182 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 2c4d24a4 | .gitreins/history/2026-11-30/62a91be1/summary.md | generic-api-key | 30 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 2c4d24a4 | .gitreins/history/2026-11-30/62a91be1/verdict.json | generic-api-key | 243 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 2c5fc2da | .gitreins/history/2026-10-12/21b93a1c/commit.patch | github-pat | 154 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 2c5fc2da | .gitreins/history/2026-10-12/21b93a1c/commit.patch | sk-api-key | 185, 193 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 2dc60f58 | .gitreins/history/2026-09-23/2c10a199/summary.md | generic-api-key | 25 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 2dc60f58 | .gitreins/history/2026-09-23/2c10a199/verdict.json | generic-api-key | 212 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 3003a8ac | .gitreins/history/2026-09-23/31a50b34/commit.patch | github-pat | 240, 281 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 30398ad3 | .gitreins/history/2026-12-06/17db4319/summary.md | aws-access-token | 10, 14, 16, 26, 28, 29, 43, 45, 46 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 30398ad3 | .gitreins/history/2026-12-06/17db4319/summary.md | generic-api-key | 16, 29, 46 | CLEAN | synthetic literal from tests/test_guard_manager.py:565 (verified byte-identical against the in-repo test fixture) |
| 30398ad3 | .gitreins/history/2026-12-06/17db4319/summary.md | sk-api-key | 14, 28, 45 | CLEAN | placeholder "sk-abcdef...1234XYZ" written by test code inside the patch (fixture writer for the secrets guard) |
| 30398ad3 | .gitreins/history/2026-12-06/17db4319/verdict.json | aws-access-token | 20, 30, 36, 103, 117, 127, 133, 409, 415, 439, 506 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 30398ad3 | .gitreins/history/2026-12-06/17db4319/verdict.json | sk-api-key | 30, 103, 127, 506 | CLEAN | placeholder "sk-abcdef...1234XYZ" written by test code inside the patch (fixture writer for the secrets guard) |
| 36413db1 | .gitreins/history/2026-10-09/d8ef1cad/summary.md | generic-api-key | 22 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 36413db1 | .gitreins/history/2026-10-09/d8ef1cad/verdict.json | generic-api-key | 185 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 3a6f55a2 | .gitreins/history/2026-10-25/ad98d903/worktree.patch | sk-api-key | 9, 19, 20 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 3c7faa1b | .gitreins/history/2026-10-09/51cfb27e/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 3c7faa1b | .gitreins/history/2026-10-09/51cfb27e/verdict.json | generic-api-key | 170 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 3d91eb95 | .gitreins/history/2026-11-15/189e8b43/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 3d91eb95 | .gitreins/history/2026-11-15/189e8b43/verdict.json | generic-api-key | 248 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 4168eca2 | .gitreins/history/2026-10-25/d94410c8/commit.patch | sk-api-key | 34, 44 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 43bc436d | .gitreins/history/2026-11-19/fe228aa1/summary.md | generic-api-key | 31 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 43bc436d | .gitreins/history/2026-11-19/fe228aa1/verdict.json | generic-api-key | 277 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 4b2d4df0 | .gitreins/history/2026-10-20/f9dbedb0/commit.patch | github-pat | 207, 248 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 4b9df74e | .gitreins/history/2026-12-01/1c136339/summary.md | generic-api-key | 31 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 4b9df74e | .gitreins/history/2026-12-01/1c136339/verdict.json | generic-api-key | 244 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 504c93c9 | .gitreins/history/2026-11-30/c48fff3b/summary.md | generic-api-key | 30 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 504c93c9 | .gitreins/history/2026-11-30/c48fff3b/verdict.json | generic-api-key | 232 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 54d00757 | .gitreins/history/2026-10-29/2d495969/worktree.patch | sk-api-key | 21 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 54f9db9f | .gitreins/history/2026-12-06/2c93ccec/summary.md | aws-access-token | 12, 16, 29, 31, 51, 53 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 54f9db9f | .gitreins/history/2026-12-06/2c93ccec/verdict.json | aws-access-token | 25, 36, 109, 128, 139, 583, 601, 717 | CLEAN | synthetic literal from tests/fixtures/secrets/positive_aws.py:1 (verified byte-identical against the in-repo positive test fixture) |
| 54f9db9f | .gitreins/history/2026-12-06/2c93ccec/verdict.json | sk-api-key | 577 | CLEAN | placeholder "sk-abcdef...1234XYZ" written by test code inside the patch (fixture writer for the secrets guard) |
| 5946d672 | .gitreins/history/2026-10-09/79abbf1a/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 5946d672 | .gitreins/history/2026-10-09/79abbf1a/verdict.json | generic-api-key | 172 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 5ca2edb5 | .gitreins/history/2026-10-07/12b6acbe/commit.patch | github-pat | 209, 250 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 615dba6b | .gitreins/history/2026-10-26/626a4a56/summary.md | generic-api-key | 21 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 615dba6b | .gitreins/history/2026-10-26/626a4a56/verdict.json | generic-api-key | 182 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 628deefe | .gitreins/history/2026-10-07/380925a1/commit.patch | sk-api-key | 37 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 64afbff2 | .gitreins/history/2026-10-09/9140e016/summary.md | generic-api-key | 22 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 64afbff2 | .gitreins/history/2026-10-09/9140e016/verdict.json | generic-api-key | 160 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 69f4ae56 | .gitreins/history/2026-09-23/aaefd2e8/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 69f4ae56 | .gitreins/history/2026-09-23/aaefd2e8/verdict.json | generic-api-key | 220 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6b53d4be | .gitreins/history/2026-11-30/aa8768b0/summary.md | generic-api-key | 27 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6b53d4be | .gitreins/history/2026-11-30/aa8768b0/verdict.json | generic-api-key | 256 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6c53cc55 | .gitreins/history/2026-12-06/c49d3f5f/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6c53cc55 | .gitreins/history/2026-12-06/c49d3f5f/verdict.json | generic-api-key | 217 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6da59de1 | .gitreins/history/2026-11-05/76419833/summary.md | generic-api-key | 21 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 6da59de1 | .gitreins/history/2026-11-05/76419833/verdict.json | generic-api-key | 191 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 712f2c6e | .gitreins/history/2026-10-12/024cc68b/commit.patch | github-pat | 154 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 712f2c6e | .gitreins/history/2026-10-12/024cc68b/commit.patch | sk-api-key | 185, 193 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 72dde0da | .gitreins/history/2026-10-12/b343de22/commit.patch | github-pat | 154 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 72dde0da | .gitreins/history/2026-10-12/b343de22/commit.patch | sk-api-key | 185, 193 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 73a680ad | .gitreins/history/2026-12-06/94b23855/summary.md | generic-api-key | 26 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 73a680ad | .gitreins/history/2026-12-06/94b23855/verdict.json | generic-api-key | 199 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 79db1493 | .gitreins/history/2026-11-19/e56927b3/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 79db1493 | .gitreins/history/2026-11-19/e56927b3/verdict.json | generic-api-key | 248 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 804b54f2 | .gitreins/history/2026-11-05/c0a45ca1/commit.patch | github-pat | 211 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| 804b54f2 | .gitreins/history/2026-11-05/c0a45ca1/commit.patch | sk-api-key | 242, 250 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 8679c5f0 | .gitreins/history/2026-12-06/9f6e776a/summary.md | generic-api-key | 25 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8679c5f0 | .gitreins/history/2026-12-06/9f6e776a/verdict.json | generic-api-key | 198 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 87376ce1 | .gitreins/history/2026-10-23/6a74c5bf/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 87376ce1 | .gitreins/history/2026-10-23/6a74c5bf/verdict.json | generic-api-key | 143 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8a4ff485 | .gitreins/history/2026-10-27/f27441c4/commit.patch | sk-api-key | 24 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| 8d77dee5 | .gitreins/history/2026-12-06/0b4f0c12/summary.md | generic-api-key | 26 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8d77dee5 | .gitreins/history/2026-12-06/0b4f0c12/verdict.json | generic-api-key | 199 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8d8089de | .gitreins/history/2026-10-09/e3e56903/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8d8089de | .gitreins/history/2026-10-09/e3e56903/verdict.json | generic-api-key | 167 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8f88c04d | .gitreins/history/2026-10-23/f9b59b5b/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 8f88c04d | .gitreins/history/2026-10-23/f9b59b5b/verdict.json | generic-api-key | 174 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| 9448481d | .gitreins/history/2026-10-27/b172928b/summary.md | stripe-access-token | 15, 32 | CLEAN | sequential hex placeholder quoted in a judge reproduction narrative of the guard FAIL path (scratch-repo test, not a live Stripe key) |
| 9529837a | .gitreins/history/2026-10-08/75864f34/worktree.patch | sk-api-key | 47 | CLEAN | placeholder "sk-test-..." in worktree.patch test-code diff; literal ends in ...1234567890 |
| 9b505bf4 | .gitreins/history/2026-12-03/36ba25e3/commit.patch | sk-api-key | 37 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| a0a1696a | .gitreins/history/2026-11-15/a96c1a94/summary.md | generic-api-key | 27 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| a0a1696a | .gitreins/history/2026-11-15/a96c1a94/verdict.json | generic-api-key | 223 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| a0cfa7c5 | .gitreins/history/2026-10-15/edb1a3bb/commit.patch | github-pat | 143 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| a0cfa7c5 | .gitreins/history/2026-10-15/edb1a3bb/commit.patch | sk-api-key | 174, 182 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| a0db292f | .gitreins/history/2026-10-07/45d9883d/commit.patch | sk-api-key | 25, 26 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| a2182798 | .gitreins/history/2026-09-23/c75615a8/summary.md | generic-api-key | 23 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| a2182798 | .gitreins/history/2026-09-23/c75615a8/verdict.json | generic-api-key | 172 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| a6947f37 | .gitreins/history/2026-10-26/b0dc1713/worktree.patch | sk-api-key | 20, 21 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| ae94d7e8 | .gitreins/history/2026-10-12/025a22c6/commit.patch | github-pat | 154 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| ae94d7e8 | .gitreins/history/2026-10-12/025a22c6/commit.patch | sk-api-key | 185, 193 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| af2eb681 | .gitreins/history/2026-10-07/1d1a9f6c/commit.patch | github-pat | 209, 250 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| b238afde | .gitreins/history/2026-10-07/2909fa82/commit.patch | sk-api-key | 25, 26 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| b8fdd98b | .gitreins/history/2026-10-26/d6ac939c/summary.md | generic-api-key | 23 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| b8fdd98b | .gitreins/history/2026-10-26/d6ac939c/verdict.json | generic-api-key | 165 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| b9b547de | .gitreins/history/2026-10-07/40970288/commit.patch | github-pat | 209, 250 | CLEAN | obvious sequential placeholder ghp_1234...123456 quoted in board-row text describing the GR-GAP-007 .env allowlist gap; not a real GitHub PAT |
| c39d3847 | .gitreins/history/2026-09-23/6523821d/commit.patch | sk-api-key | 1818, 2002, 2027 | CLEAN | placeholder "sk-abcdef...1234XYZ" written by test code inside the patch (fixture writer for the secrets guard) |
| c7123dcb | .gitreins/history/2026-11-19/74a9c1c2/summary.md | generic-api-key | 30 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| c7123dcb | .gitreins/history/2026-11-19/74a9c1c2/verdict.json | generic-api-key | 276 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| c9bef6e5 | .gitreins/history/2026-09-23/62f66d4d/commit.patch | sk-api-key | 811 | CLEAN | alphabet-sequence placeholder "sk-proj-...uvwxyz" in a test-code diff line (OPENAI_API_KEY fixture writer) |
| cbb8bdc1 | .gitreins/history/2026-11-19/1a6da475/summary.md | generic-api-key | 28 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| cbb8bdc1 | .gitreins/history/2026-11-19/1a6da475/verdict.json | generic-api-key | 248 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| cd7ea27b | .gitreins/history/2026-12-06/c31baa36/summary.md | generic-api-key | 25 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| cd7ea27b | .gitreins/history/2026-12-06/c31baa36/verdict.json | generic-api-key | 198 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ce9de6ad | .gitreins/history/2026-12-06/ebd103f8/summary.md | generic-api-key | 25 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ce9de6ad | .gitreins/history/2026-12-06/ebd103f8/verdict.json | generic-api-key | 198 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| d2a539fc | .gitreins/history/2026-10-27/d51f9d7c/commit.patch | sk-api-key | 24 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| d60e5267 | .gitreins/history/2026-10-09/60db2957/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| d60e5267 | .gitreins/history/2026-10-09/60db2957/verdict.json | generic-api-key | 170 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| e031a273 | .gitreins/history/2026-10-26/3437606e/worktree.patch | sk-api-key | 10, 11 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| e5c02407 | .gitreins/history/2026-11-30/e248fa27/summary.md | generic-api-key | 30 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| e5c02407 | .gitreins/history/2026-11-30/e248fa27/verdict.json | generic-api-key | 243 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ecc20455 | .gitreins/history/2026-10-09/daf3ca59/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ecc20455 | .gitreins/history/2026-10-09/daf3ca59/verdict.json | generic-api-key | 170 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| edd66842 | .gitreins/history/2026-10-09/046def09/summary.md | generic-api-key | 23 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| edd66842 | .gitreins/history/2026-10-09/046def09/verdict.json | generic-api-key | 143 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ee792ecf | .gitreins/history/2026-10-23/ba4c2cfa/summary.md | generic-api-key | 20 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| ee792ecf | .gitreins/history/2026-10-23/ba4c2cfa/verdict.json | generic-api-key | 158 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| f1322054 | .gitreins/history/2026-10-26/e8f8fedc/worktree.patch | sk-api-key | 20, 21 | CLEAN | English-phrase pseudo-token ("sk-premium..."/"sk-complete..."/"sk-verify...") matched by the sk- rule inside board-row JSON prose; not a credential shape |
| f81f786b | .gitreins/history/2026-10-12/82a6e4c2/summary.md | generic-api-key | 22 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |
| f81f786b | .gitreins/history/2026-10-12/82a6e4c2/verdict.json | generic-api-key | 165 | CLEAN | prose false positive: "token check: estimated=NNNNN" LLM token-count audit line; "token" is the matched keyword, no credential value present |

## Push-gate outcome

`git push gitlab-mirror refs/gitreins/history:refs/gitreins/history` was
REFUSED by the repo's own pre-push hook (`gitreins push-check`,
engine/push_secrets.py), which flags 16 commits for the same synthetic
values dispositioned above. The push gate has no value-level suppression
(only path allowlists from `.gitleaks.toml`), and its output instructs a
human to review before retrying. Unblocking would require either an owner-
approved `.gitleaks.toml` path allowlist for `.gitreins/history/.*` (a
secrets-policy change, out of this row's scope) or a `--no-verify` push
(against guard doctrine). The ref therefore stays UNPUSHED pending an owner
ruling; the review leg is complete and clean.

