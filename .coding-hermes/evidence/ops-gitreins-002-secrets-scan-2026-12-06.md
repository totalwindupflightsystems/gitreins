# OPS-GITREINS-002 verdict history secrets gate — 2026-12-06

PUSH=HELD. The scan found credential-shaped matches that have not all been
classified, and it did not cover earlier reachable commit trees. No real
credential is confirmed; neither should the ref be called clean. No credential
values are recorded here.

## Scope and method

Pinned ref tip: `c9468e077581128f08e795d2e56ae9c329499bf6`.
Enumerated the complete tip tree with `git ls-tree -rz --name-only` and read
all 2,659 files individually with `git show <pinned-tip>:<path>`. This includes
verdicts, patches, summaries, and all large files; no sampling was used. A
byte-regex scan searched for private-key headers, `sk-` tokens, AWS access-key
shapes, API-key and password assignments, bearer authorization, and
`x-api-key`; assignments also recognize JSON backslash-escaped quotes.
Matches were counted without displaying values. A heuristic filtered obvious
placeholder strings for triage, but is not a credential validator.

Raw matches: 54 AWS-shaped, 4 `sk-`-shaped, 178 API-key assignments, 20 password
assignments; zero private-key headers, bearer authorization matches, or
`x-api-key` matches. Some are repeated references to the same value, code, or
fixtures. The heuristic flagged 77 file/pattern pairs for review, not 77
confirmed credentials. Examples, values redacted:

- `.gitreins/history/2026-09-23/31a50b34/commit.patch` — AWS access-key shape;
  context says it was planted for a security test, but the value has not been
  established as fake.
- `.gitreins/history/2026-09-23/6523821d/commit.patch` — `sk-` token and API-key
  assignment; test code, with the exact values not independently validated.
- `.gitreins/history/2026-10-23/3f2d59e3/summary.md` — API-key assignment;
  context describes a stub judge, but not all matches were adjudicated.
- `.gitreins/history/2026-11-25/032d8a02/worktree.patch` — API-key assignment;
  variable-like match in embedded narrative.

The 820 commits reachable from the ref were not individually scanned. A push
would transfer reachable historical objects, not only the tip tree. Before
lifting the hold, classify every candidate and scan all reachable historical
blobs, including deleted/changed material, then re-pin the ref and repeat if it
moves. Regex scanning cannot prove absence of all sensitive information.

## Remote, bundle, and scheduling

`git ls-remote gitlab-mirror refs/gitreins/history` exited 0 with no output:
the ref was absent at the check. No ref push was attempted. The conditional
bundle step was not run because the secrets gate is held; no bundle hash is
claimed.

`systemctl --user list-timers --all --no-pager` succeeded with no timer named
for GitReins. `crontab -l` succeeded with no line matching `gitreins` or
`bundle`. This checks names only, not the contents of unrelated backup jobs;
no scheduled GitReins-specific cadence was found and none was created.
