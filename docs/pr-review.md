# PR review — `gitreins review pr`

`gitreins review pr` turns GitReins into a PR reviewer on GitHub: the PR diff
feeds the same diff-based second-pass reviewer the judge uses, and the
findings are posted as ONE GitHub review with inline comments anchored to
`file:line`.

## Prerequisites

- The `gh` CLI installed and logged in:

  ```bash
  gh auth status   # must show a logged-in github.com account
  ```

- A `github` or `origin` remote on the checkout that points at github.com
  (the owner/repo pair is parsed from the remote URL).
- `GITREINS_LLM_API_KEY` (or a supported provider key) for the review pass,
  exactly as for a judge Tier 2.

## Usage

```bash
gitreins review pr <number-or-URL> [--dry-run] [--force]
```

- `number-or-URL` — the pull-request number (`42`) or its full
  `https://github.com/owner/repo/pull/42` URL.
- `--dry-run` — prints the exact review payload (summary body, inline
  comments, and the `gh api` argv that would be posted) as JSON to stdout and
  posts **nothing**. The review state is still persisted (after printing), so
  a dry run followed by a real run against the same head is idempotent. The
  payload carries `"posted": false`.
- `--force` — review even when the head is unchanged (see
  `review_new_pushes` below). Already-posted findings are still suppressed.

Exit codes: `0` reviewed or skipped; `1` review/state failure; `2`
configuration or infrastructure refusal (no GitHub remote, broken
`review.yaml`, missing PR fields).

## Incremental re-reviews (`review_new_pushes`)

Per-PR state is persisted in `.gitreins/pr-review-state.jsonl` (a runtime
artifact; the repo's `.gitignore` keeps it out of git):

```json
{"pr": 7, "head_sha": "abc123…", "reviewed_at": "2026-12-07T00:00:00+00:00", "posted_fingerprints": ["…"]}
```

When the previously-dead `trigger.review_new_pushes` key is enabled (the
**default when absent**: `true`), a second `gitreins review pr` whose PR head
is unchanged exits `0` with one line:

```
PR 7: no new push since last review (1111111111111111111111111111111111111111); skipping (review_new_pushes=true)
```

A new push (different `headRefOid`) re-reviews the new diff and posts only
**new** finding fingerprints — fingerprints posted on an earlier review, or
dismissed via `gitreins review dismiss <fingerprint> --reviewer <name>`, are
never re-posted.

Turn the incremental skip off (e.g. to force a re-review every invocation
without `--force`) with the key in `.gitreins/review.yaml`:

```yaml
version: 1
policy_source:
  ref: base
  require_protected_ref: true
  allow_pr_override: false
inheritance:
  layers: [defaults, organization, repository, path_overlays]
  merge:
    scalar: override
    maps: deep_merge
    lists:
      instructions: append
      passes: append
      ignores: union
      include_paths: intersect
      exclude_paths: union
  conflict: deny_and_report
organization: {}
repository: {}
paths: {}
passes:
  - id: pr-review
    enabled: true
    execution:
      model: deepseek-v4-flash       # the model the review pass runs on
      budget: 2048                   # caps every call's max_tokens
      timeout_seconds: 120           # the client's request timeout
    output:
      blocking_severities: [critical, high]
      labels:
        review: gitreins
triggers:
  automatic:
    review_new_pushes: false
```

The key is read from the first place it appears: nested anywhere under the
top-level `triggers:` block (as above), then each enabled pass's `trigger:`
block. A non-boolean value is refused (exit 2) — never a truthiness guess.

## Per-repo config wiring

From the repo's own committed `.gitreins/review.yaml` (the v1 review
contract, see `docs/review-contract-design.md`):

- `passes[].execution` — `model` selects the chat client's model;
  `budget` caps every call's max_tokens; `timeout_seconds` pins the client's
  request timeout. The resolved effort is recorded in the payload.
- `passes[].output.blocking_severities` and `.labels` — rendered in the
  review's summary body (`Blocking severities: …` / `Labels: …`).
- No `review.yaml` at all → built-in defaults (blocking = `critical, high`,
  no labels, default model/timeout).

For full contract schema (policy source, layers, gates, overlays) see
`docs/review-contract-design.md`.

## Dry-run example

```bash
$ gitreins review pr 7 --dry-run
{
  "pr": 7,
  "title": "Add a widget",
  "head_sha": "1111111111111111111111111111111111111111",
  "event": "COMMENT",
  "summary_body": "**GitReins review** — Add a widget (#7) @ `111111111111`\n…",
  "comments": [
    {
      "path": "engine/widget.py",
      "body": "**high** · `bugs` — unreachable return after `return 2`\n\n…\n\n<!-- gitreins finding 9f2b… -->",
      "line": 3,
      "side": "RIGHT"
    }
  ],
  "skipped": [],
  "posted": false,
  "gh_argv": ["api", "repos/acme/widgets/pulls/7/reviews", "-f", "event=COMMENT", …]
}
```

## Posting

One `gh api repos/<owner>/<repo>/pulls/<n>/reviews` call posts `event=COMMENT`
with the summary body plus one inline comment per new finding:

- `comments[][path]`, `comments[][line]`, `comments[][side]=RIGHT` for
  line-anchored findings;
- `comments[][subject_type]=FILE` (no `line`) for file-level findings
  (`line: 0` in the finding).

Each inline body carries severity/category, the detection and detail the
pipeline produced, and the finding fingerprint as an HTML comment — that is
the same identity the persistent store uses, so dedupe stays auditable.
