# OPS-GITREINS-002 classification — full reachable-blob scan, 2026-12-06

Supersedes the coverage gap in `ops-gitreins-002-secrets-scan-2026-12-06.md`.
This artifact classifies every credential-shaped candidate reachable from
`refs/gitreins/history` and closes the "820 commits unscanned" gap with a
complete, no-sampling sweep. No credential value is reproduced anywhere in
this file; every quote is middle-redacted.

## 1. Pin + coverage

- Pinned ref tip scanned: `0dd85a890f7a5ac0ff54388f4c66d93c9519c208`
  (`git rev-parse refs/gitreins/history`).
- Reachable commits: **834** (`git rev-list refs/gitreins/history | wc -l`).
- The previous scan's tip `c9468e077581128f08e795d2e56ae9c329499bf6` is a
  verified ancestor of the new tip (`git merge-base --is-ancestor` exit 0,
  `git rev-list c9468e07 | wc -l` = 820). The ref moved by 14 appended
  commits since the previous scan; all 820 previously-known commits are
  inside this scan's object set.
- Coverage method: `git rev-list --objects refs/gitreins/history` yielded
  7,279 unique objects; `git cat-file --batch-check` filtered **2,275 unique
  blobs** (the content carriers of every tree of every reachable commit).
  Every unique blob was read in full exactly once (`git cat-file blob`) and
  swept with byte regexes. A blob scanned once covers its appearance in every
  commit tree that references it, so this is complete coverage of all 834
  commits' tree contents — no sampling, no commit skipped.
- Read failures: **zero**. All 2,275 blobs read successfully; no coverage gap
  to name. (The 834 commits and their trees were enumerated via
  `rev-list`; commit/tree objects carry no secret-bearing content beyond the
  blobs they reference, which are all covered.)
- The previous scan's 77 file/pattern pairs were not enumerated in that
  artifact (only 4 examples plus a count). This artifact therefore
  re-derives the complete candidate set from every reachable blob, which is
  a superset of the previous tip-tree scan. Because the pattern regexes are
  stated here exactly, the table below is reproducible; the previous scan's
  raw counts (54 AWS / 178 api-key / 20 password at the old tip) are not
  directly comparable because its assignment regexes were broader (they
  counted shape hits such as `aws_access_key_id` assignments, which this
  scan splits into a supplementary class — see below).

### Pattern set (same classes as the previous scan) and raw hit counts

Swept over all 2,275 reachable blobs. Raw = total regex matches, including
repeats of the same value/prose across blobs.

| class | regex | raw hits |
|---|---|---|
| private-key | `-----BEGIN [A-Z ]*PRIVATE KEY-----` | **0** |
| sk-token | `\bsk-[A-Za-z0-9_\-]{16,}` | 36 |
| aws-key | `\b(?:AKIA\|ASIA)[0-9A-Z]{16}\b` | 30 |
| api-key-assign | `(?i)\bapi[_-]?key\b["']?\s*[:=]\s*["'\\]*\S{4,}` | 82 |
| password-assign | `(?i)\bpassword\b["']?\s*[:=]\s*["'\\]*\S{4,}` | 7 |
| bearer | `(?i)\bbearer\s+[A-Za-z0-9._\-]{10,}` | 5 |
| x-api-key | `(?i)x-api-key` | 5 |

Supplementary classes (to reconcile the previous scan's broader "AWS-shaped"
and password shapes):

| class | regex | raw hits |
|---|---|---|
| aws-assign | `(?i)aws[_a-z]*access[_a-z]*key[_a-z]*id["']?\s*[:=]\s*["'\\]*\S{4,}` | 8 blobs hit, 9 candidate windows |
| secret-assign | `(?i)\bsecret[_-]?key\b["']?\s*[:=]\s*["'\\]*\S{4,}` | 1 blob hit |

63 distinct blobs carry at least one match. After deduplication into
file/pattern pairs: **73 primary pairs + 9 supplementary pairs = 82 candidate
pairs**, all classified below.

## 2. GATE-KEEPING SECTION (unresolved candidates)

**EMPTY. Every one of the 82 candidate pairs is classified below as either
TEST-FIXTURE (45) or PLACEHOLDER (37). Zero pairs are REAL; zero pairs are
UNKNOWN-GATE-KEEPING. No candidate keeps the gate closed.**

Supporting fact: the only four distinct credential-shaped VALUES in the
entire reachable set are (all redacted) `AKIA12***ABCDEF`,
`AKIAJG***5TU`, `AKIAIO***MPLE`, and `sk-***` placeholders of the
`sk-abc…wxyz` / `sk-test-…890` / `sk-bogus…lue` / sequential families —
each traced to a named test fixture or public documentation constant
(citations in the table). No matched token in any reachable blob has
random-entropy characteristics (every token is sequential, word-like,
self-labeled bogus, or the AWS docs example key).

## 3. Classification table (all 82 pairs)

Columns: path, class, verdict, redacted context (one line), reasoning.
Verdicts: TEST-FIXTURE = synthetic value planted by this repo's own tests/
repros; PLACEHOLDER = no credential value present (prose, pattern name, env
-var name, or public docs constant).

Fixture citations (verified at HEAD of this worktree):

- `AKIA12***ABCDEF` = `tests/test_guard_manager.py` fixture literal
  `'AWS_ACCESS_KEY = "AKIA12***34567890ABCDEF"'` (sequential synthetic;
  introduced by `d09b9559` "test: expand test suite 221→322", exercised by
  `cf205724` "fix: extend gitleaks default ruleset + AND builtin scanner
  (GR-GAP-005)"). This is the value the GR-GAP-005 repro narrative "planted"
  in a staged `.env` — it is the test's own constant, not a real key.
- `AKIAJG***5TU` = `tests/fixtures/secrets/positive_aws.py` fixture literal
  `AWS_ACCESS_KEY_ID = "AKIAJG***TU"` (20-char sequential synthetic,
  introduced by `176f2783` "feat: GR-056 secrets scanner completeness").
- `AKIAIO***MPLE` = the public AWS documentation example key
  (`AKIAIOSFODNN7EXAMPLE`), also carried at HEAD in
  `tests/fixtures/secrets/negative_documentation.md` and
  `tests/reliability/secret-leak/auth.py` (same `176f2783` wave). It is a
  published constant, not a credential.
- The `sk-abc…wxyz`, `sk-or-v1-…123456`, `sk-test-…890`, `sk-bogus…lue`
  tokens are self-evident placeholders (alphabet-sequential or self-labeled)
  in `tests/`, sandbox tests, and guard redaction tests.

| # | path | class | verdict | redacted context | reasoning |
|---|---|---|---|---|---|
| 1 | .gitreins/history/2026-06-21/27e7f96c/summary.md | aws-key | TEST-FIXTURE | "Test test_aws_access_key (line 89) verifies AKIAJG***TU is caught" | verdict prose quoting the positive_aws.py fixture value cited above |
| 2 | .gitreins/history/2026-06-21/27e7f96c/verdict.json | aws-key | TEST-FIXTURE | same quote, JSON-encoded (AKIAJG***TU) | same fixture value in the JSON verdict body |
| 3 | .gitreins/history/2026-06-21/fa50475e/summary.md | password-assign | PLACEHOLDER | "KIA, sk_live_, ghp_, glpat-, sk-, xox, AIza, private key BEGIN lines, passwo***=, JWT" | matched text is the scanner's pattern-NAME list ("password="), no value |
| 4 | .gitreins/history/2026-06-21/fa50475e/summary.md | sk-token | TEST-FIXTURE | "test_openrouter_key (tests/test_secrets_scanner.py:84-86) passes with `sk-or-***56...` input" | sequential synthetic test input for the OpenRouter-key test |
| 5 | .gitreins/history/2026-06-21/fa50475e/verdict.json | password-assign | PLACEHOLDER | same pattern-name list, JSON-encoded | prose, no value |
| 6 | .gitreins/history/2026-06-21/fa50475e/verdict.json | sk-token | TEST-FIXTURE | same `sk-or-***56...` quote, JSON-encoded | sequential synthetic test input |
| 7 | .gitreins/history/2026-09-16/31672220/summary.md | sk-token | TEST-FIXTURE | "all with GITREINS***=sk-live-*** + GITREINS*** exported (the flake condition)" | 22-char lowercase-only dummy exported deliberately to force a flake; no real provider key is 22 chars all-lowercase |
| 8 | .gitreins/history/2026-09-16/31672220/verdict.json | sk-token | TEST-FIXTURE | same quote, JSON-encoded | same flake-repro dummy |
| 9 | .gitreins/history/2026-09-17/9b2e0d32/summary.md | sk-token | TEST-FIXTURE | "Live repro in /tmp/poc14 with GITREINS***=sk-bog***ue …" | token is literally `sk-bogus…value`; same text proves it never leaks |
| 10 | .gitreins/history/2026-09-17/9b2e0d32/verdict.json | sk-token | TEST-FIXTURE | same `sk-bog***ue` quote, JSON-encoded | self-labeled bogus repro value |
| 11 | .gitreins/history/2026-09-23/31a50b34/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env -> guard reported 'secrets — clean'" | value is the sequential fixture AKIA12***ABCDEF from tests/test_guard_manager.py (GR-GAP-005 repro narrative) |
| 12 | .gitreins/history/2026-09-23/62f66d4d/commit.patch | sk-token | TEST-FIXTURE | "'OPENAI*** = \"sk-pro***yz\"' + @staticmethod …" | guard test writing a fake env line; value ends in …wxyz (alphabet-sequential placeholder) |
| 13 | .gitreins/history/2026-09-23/6523821d/commit.patch | api-key-assign | TEST-FIXTURE | "repo = _init_repo(tmp_path) + secret = 'api_key = \"sk-abc***YZ\"' … handle.write('api_ke***')" | redaction/guard test writing a leaky fixture file with sk-abc…wxyz |
| 14 | .gitreins/history/2026-09-23/6523821d/commit.patch | bearer | TEST-FIXTURE | "secret = \"Bearer***90\" … redact_text('token = sk-abc***45')" | sequential alphabet placeholder (abcdefgh…12345) in redaction tests |
| 15 | .gitreins/history/2026-09-23/6523821d/commit.patch | sk-token | TEST-FIXTURE | "secret = 'api_key = \"sk-abc***YZ\"' … 'sk-abc***yz and Bearer abcdefghijklmnop.12345'" | same sk-abc…wxyz placeholder family |
| 16 | .gitreins/history/2026-10-07/12b6acbe/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value repeated in later task text |
| 17 | .gitreins/history/2026-10-08/75864f34/worktree.patch | sk-token | TEST-FIXTURE | "DEFAULT_KEY = \"sk-tes***90\" # hardcoded API key pattern (test-only but flaggable)" | self-labeled test-only constant |
| 18 | .gitreins/history/2026-10-08/e5f01d30/commit.patch | api-key-assign | TEST-FIXTURE | "llm = LLMClient(api_ke***\", model=\"test/model\")" | test constructor passes an empty/synthetic key with a test model slug |
| 19 | .gitreins/history/2026-10-08/e5f01d30/worktree.patch | api-key-assign | TEST-FIXTURE | "llm = LLMClient(api_ke***\") … if not api_ke***ured\")" | same test constructor + the "No LLM API key configured" branch name |
| 20 | .gitreins/history/2026-10-12/024cc68b/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value |
| 21 | .gitreins/history/2026-10-12/024cc68b/commit.patch | sk-token | PLACEHOLDER | "comment example 'sk-pre***on' matched sk-api-key rule" | word-like example string in prose (sk-premi…ion), no entropy, no credential |
| 22 | .gitreins/history/2026-10-13/5c419aa7/commit.patch | api-key-assign | TEST-FIXTURE | "llm = LLMClient(api_ke***\", model=\"test/model\")" | same test constructor pattern |
| 23 | .gitreins/history/2026-10-15/edb1a3bb/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value |
| 24 | .gitreins/history/2026-10-15/edb1a3bb/commit.patch | sk-token | PLACEHOLDER | "comment example 'sk-pre***on' matched sk-api-key rule" | word-like example string, no credential |
| 25 | .gitreins/history/2026-10-20/f9dbedb0/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value |
| 26 | .gitreins/history/2026-10-22/10223031/worktree.patch | api-key-assign | TEST-FIXTURE | "c=LLMClient(api_ke***\"` must print none and must not print a fallback source naming NEURALWAT…" | probe asserting the key source prints "none"; key empty/synthetic |
| 27 | .gitreins/history/2026-10-22/62e9b852/commit.patch | api-key-assign | TEST-FIXTURE | "self.api_key = api_key … os.environ.get(..., \"\")" | LLMClient source diff; empty-string defaults, no credential value |
| 28 | .gitreins/history/2026-10-22/62e9b852/verdict.json | api-key-assign | TEST-FIXTURE | "test_ambient_fallback_requires_opt_in asserts api_ke***\" and api_key_source==\"none\"" | quoted test assertions over the empty-key path |
| 29 | .gitreins/history/2026-10-23/3f2d59e3/summary.md | api-key-assign | TEST-FIXTURE | "LLMClient(base_url='https://judge.invalid/v1', api_ke***', model='stub-judge')" | stub judge on the reserved .invalid domain with a throwaway key |
| 30 | .gitreins/history/2026-10-23/3f2d59e3/verdict.json | api-key-assign | TEST-FIXTURE | same judge.invalid quote, JSON-encoded | same stub-judge throwaway |
| 31 | .gitreins/history/2026-10-23/565556e0/commit.patch | api-key-assign | TEST-FIXTURE | same probe quote as #26 | same no-credential probe |
| 32 | .gitreins/history/2026-10-23/a1eed415/commit.patch | api-key-assign | TEST-FIXTURE | "client = LLMClient( + base_url=\"https://judge.invalid/v1\", api_ke***\", model=\"stub-judge\"" | same stub judge |
| 33 | .gitreins/history/2026-10-23/a1eed415/summary.md | api-key-assign | TEST-FIXTURE | same judge.invalid quote | same stub judge |
| 34 | .gitreins/history/2026-10-23/a1eed415/verdict.json | api-key-assign | TEST-FIXTURE | same judge.invalid quote, JSON-encoded | same stub judge |
| 35 | .gitreins/history/2026-11-03/1fac2a90/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value |
| 36 | .gitreins/history/2026-11-03/1fac2a90/commit.patch | sk-token | PLACEHOLDER | "comment example 'sk-pre***on' matched sk-api-key rule" | word-like example string, no credential |
| 37 | .gitreins/history/2026-11-05/985caa5a/commit.patch | aws-key | TEST-FIXTURE | "planted AWS_ACCESS***=AKIA12***EF in a staged .env" | same GR-GAP-005 fixture value |
| 38 | .gitreins/history/2026-11-05/985caa5a/commit.patch | sk-token | PLACEHOLDER | "comment example 'sk-pre***on' matched sk-api-key rule" | word-like example string, no credential |
| 39 | .gitreins/history/2026-11-06/469d67c3/commit.patch | api-key-assign | TEST-FIXTURE | "_commit(repo, \"engine/prose.py\", 'api_key = \"API_KEY (fallback)\"')" | guard test writing fixture files whose value is the placeholder phrase "API_KEY (fallback)" |
| 40 | .gitreins/history/2026-11-07/7f24a285/commit.patch | api-key-assign | PLACEHOLDER | "tests/test_usage.py (api_ke***D' assertions) … must still catch a real assignment such as API_KE***" | env-var NAME and rule description in narrative; no value present |
| 41 | .gitreins/history/2026-11-09/a66edc0d/commit.patch | api-key-assign | PLACEHOLDER | same narrative quote | same env-var-name prose |
| 42 | .gitreins/history/2026-11-23/2911b9ff/commit.patch | api-key-assign | PLACEHOLDER | same narrative quote | same env-var-name prose |
| 43 | .gitreins/history/2026-11-25/032d8a02/verdict.json | api-key-assign | TEST-FIXTURE | "mkdir -p internal && printf 'api_ke***n' > internal/fixture.txt" | scratch-repo fixture write to exercise the guard; letters-only placeholder value |
| 44–63 | .gitreins/history/{2026-11-25/032d8a02,2026-11-25/28959786,2026-11-25/52c22aa3,2026-11-25/6bd394a4,2026-11-25/936cf723,2026-11-25/d518a85e,2026-11-26/0c7e9308,2026-11-26/1c131a5a,2026-11-26/1eeb795a,2026-11-26/2022092b,2026-11-26/26bd0eca,2026-11-26/3911b3ee,2026-11-26/44269d79,2026-11-26/67502fcd,2026-11-26/6c8097fc,2026-11-26/8a5a0de5,2026-11-26/c0d78064,2026-11-26/ddf517c7,2026-12-01/10578734,2026-12-01/3b536dc7}/worktree.patch (c0d78064 and 10578734 are commit.patch) | api-key-assign | PLACEHOLDER | "scratch repo, tier-2 lane configured via GITREINS***/MODEL/API_KE***ns task complete DF-USER-99" | matched text is the env-var NAME `GITREINS_LLM_API_KEY` in narrative prose; no value follows (20 rows listed by run-id in the expansion block below) |
| 64 | .gitreins/history/2026-11-25/52c22aa3/verdict.json | api-key-assign | TEST-FIXTURE | "printf 'apikey = \"AKIAIO***LE\"' > internal/fixture.txt" | guard test writing the AWS docs example key into a scratch fixture |
| 65 | .gitreins/history/2026-11-25/52c22aa3/verdict.json | aws-key | PLACEHOLDER | "printf 'apikey = \"AKIAIO***LE\"'" | value is the public AWS documentation example key (AKIAIO…MPLE), a published constant |
| 66 | .gitreins/history/2026-11-25/7b7f6be5/verdict.json | aws-key | PLACEHOLDER | "printf 'secret_key = \"AKIAIO***LE\"' > probe2.txt && gitleaks detect" | same public AWS docs example key in gitleaks probes |
| 67 | .gitreins/history/2026-11-26/8819e4f8/verdict.json | password-assign | TEST-FIXTURE | "printf 'passwo***n' > leaked.py … git add …" | scratch fixture write to exercise the guard's password rule |
| 68 | .gitreins/history/2026-12-06/2477ab72/worktree.patch | password-assign | PLACEHOLDER | "fake ghp_/glpat-/sk-/xox tokens and PASSWO***s) that have been on the remote for months" | prose explicitly describing the fixtures as fake; no value |
| 69 | .gitreins/history/2026-12-06/2b0d7ebc/commit.patch | bearer | PLACEHOLDER | "+shapes, API***n, and +`x-api-key`" | patch line of the previous scan's own evidence file listing pattern classes |
| 70 | .gitreins/history/2026-12-06/2b0d7ebc/commit.patch | x-api-key | PLACEHOLDER | "+`x-api-key`***uotes." | same self-referential evidence-file prose (header name only) |
| 71 | .gitreins/history/2026-12-06/2b0d7ebc/worktree.patch | x-api-key | PLACEHOLDER | "{\"id\": \"OPS***ame.\"}" board-row text quoting "0 private-key/bearer/x-api-key" | board row quoting this gate's own scan counts |
| 72 | .gitreins/history/2026-12-06/79dd0f12/commit.patch | x-api-key | PLACEHOLDER | same board-row quote | same self-referential prose |
| 73 | .gitreins/history/2026-12-06/e85c2c54/worktree.patch | x-api-key | PLACEHOLDER | same board-row quote | same self-referential prose |
| 74 | .gitreins/history/2026-09-23/31a50b34/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | "planted AWS_ACCESS***EF in a staged .env -> guard reported 'secrets — clean'" | supplementary assignment-shape hit of the same GR-GAP-005 planted fixture |
| 75 | .gitreins/history/2026-10-07/12b6acbe/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 76 | .gitreins/history/2026-10-12/024cc68b/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 77 | .gitreins/history/2026-10-15/edb1a3bb/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 78 | .gitreins/history/2026-10-20/f9dbedb0/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 79 | .gitreins/history/2026-11-03/1fac2a90/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 80 | .gitreins/history/2026-11-05/985caa5a/commit.patch | aws-assign (suppl.) | TEST-FIXTURE | same planted-.env quote | same fixture |
| 81 | .gitreins/history/2026-11-25/7b7f6be5/verdict.json | aws-assign (suppl.) | TEST-FIXTURE | "printf 'aws_access***n' > .aws/credentials && gitleaks dir …" | gitleaks probe writing a fixture credentials file |
| 82 | .gitreins/history/2026-11-25/7b7f6be5/verdict.json | secret-assign (suppl.) | TEST-FIXTURE | "printf 'secret_key***n' > probe2.txt && gitleaks detect" | gitleaks probe fixture (its value is the AKIAIO…MPLE docs constant, row 65) |

Row 44–63 expansion (20 rows, all PLACEHOLDER, same quote and reasoning as
the group header):

1. .gitreins/history/2026-11-25/032d8a02/worktree.patch
2. .gitreins/history/2026-11-25/28959786/worktree.patch
3. .gitreins/history/2026-11-25/52c22aa3/worktree.patch
4. .gitreins/history/2026-11-25/6bd394a4/worktree.patch
5. .gitreins/history/2026-11-25/936cf723/worktree.patch
6. .gitreins/history/2026-11-25/d518a85e/worktree.patch
7. .gitreins/history/2026-11-26/0c7e9308/worktree.patch
8. .gitreins/history/2026-11-26/1c131a5a/worktree.patch
9. .gitreins/history/2026-11-26/1eeb795a/worktree.patch
10. .gitreins/history/2026-11-26/2022092b/worktree.patch
11. .gitreins/history/2026-11-26/26bd0eca/worktree.patch
12. .gitreins/history/2026-11-26/3911b3ee/worktree.patch
13. .gitreins/history/2026-11-26/44269d79/worktree.patch
14. .gitreins/history/2026-11-26/67502fcd/worktree.patch
15. .gitreins/history/2026-11-26/6c8097fc/worktree.patch
16. .gitreins/history/2026-11-26/8a5a0de5/worktree.patch
17. .gitreins/history/2026-11-26/c0d78064/commit.patch
18. .gitreins/history/2026-11-26/ddf517c7/worktree.patch
19. .gitreins/history/2026-12-01/10578734/commit.patch
20. .gitreins/history/2026-12-01/3b536dc7/worktree.patch

(20 run-ids listed above; the group spans table rows 44–63 so every pair is
individually addressable.)

### Verdict counts (82 pairs)

- REAL: **0**
- TEST-FIXTURE: **45**
- PLACEHOLDER: **37**
- UNKNOWN-GATE-KEEPING: **0**

## 4. Verdict block — push-gate recommendation

**Recommendation: LIFT.**

Every one of the 82 credential-shaped candidate pairs reachable from
`refs/gitreins/history` at pinned tip `0dd85a890f7a5ac0ff54388f4c66d93c9519c208`
is classified non-real with quoted evidence: 45 TEST-FIXTURE (synthetic
values traced to named fixtures in this repo's own test suite —
`tests/test_guard_manager.py`, `tests/fixtures/secrets/positive_aws.py`,
`tests/test_secrets_scanner.py`, sandbox redaction tests — or to the
GR-GAP-005 / GR-056 planting commits `d09b9559`, `cf205724`, `176f2783`) and
37 PLACEHOLDER (pattern names, env-var names, board prose, or the public AWS
documentation example key). The full no-sampling sweep of all 2,275 unique
reachable blobs surfaced **no new real secret** and zero private-key,
bearer, or x-api-key credential values.

Caveats the foreman should weigh (standard, not gate-keeping):

1. Regex scanning proves absence only of the pattern classes swept. It
   cannot prove absence of credentials in forms outside those classes
   (e.g. high-entropy strings with no key-shaped name). The sweep's token
   profiles showed no random-entropy outliers, but that is an observation,
   not a proof.
2. Ref movement: this scan is pinned to `0dd85a89…` (834 commits). Any judge
   run after this scan appends new blobs to the ref. The foreman must
   re-run the sweep on the delta (new tip → `rev-list --objects
   <old-tip>..<new-tip>`) immediately before any push and confirm zero new
   candidate pairs; if any pair appears, re-classify before lifting.
3. This artifact makes no push and performed no network call; the
   gitlab-mirror state was not re-checked here.
