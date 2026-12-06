# GitLab integration

The reusable [CI job template](../../.gitlab/gitreins-review.yml) runs GitReins
in a consumer checkout. It is not a GitLab CI component and does not post a
merge request comment. The GitHub counterparts are documented in
[GitHub Action](github-action.md) and [integrations architecture](architecture.md).

## Merge request webhook listener

GitReins does not currently ship a GitLab merge_request webhook listener or a
server-side merge request review adapter. The existing server-side listener is
GitHub-specific. A GitLab listener would need to authenticate GitLab's
`X-Gitlab-Token` against a securely configured webhook secret before trusting
or processing the payload, filter merge_request events, fetch the MR diff,
invoke the review engine, and post the verdict using a suitably scoped GitLab
API token. No endpoint, HTTP response contract, deduplication, or verdict posting
for that proposed listener is provided by this template. An HTTP success from
an independent webhook receiver would not by itself prove a review ran.

## Client-side CI job

Copy `.gitlab/gitreins-review.yml` into your project and include it from
`.gitlab-ci.yml`, or use GitLab's project include with a trusted immutable
revision. The job runs only for `merge_request_event` pipelines. Configure
`GITREINS_REVIEW_TITLE` and `GITREINS_REVIEW_CRITERION` as nonempty variables,
and set `GITREINS_LLM_API_KEY` as a masked GitLab CI/CD variable; optionally
configure `GITREINS_LLM_MODEL` and `GITREINS_LLM_BASE_URL`. Protect secrets and
only run with trusted pipeline code and trusted MR changes: MR jobs can execute
repository code, and masked variables alone do not prevent exfiltration. Protected
variables are only available to eligible protected pipelines; a missing key
fails this job. Do not put credentials in YAML or artifacts.

The job installs a pinned GitReins release, runs the full tree guard, and then
runs an ephemeral judge. A nonzero guard or judge exit or a JSON verdict other
than a strict pass fails the job. `gitreins-verdict.json` is uploaded as a job
artifact even on failure when the file exists; it may contain review evidence,
so restrict artifact access and retention. An earlier failure can leave no
verdict artifact. Configure the repository's GitReins guard tools separately.

The judge's `working-tree` scope is relative to the checkout's index, not the
MR target branch. A clean CI checkout can therefore have an empty review diff.
Prepare the intended diff safely before judging, or use an independent trusted
review service; this template does not fetch or stage the MR diff automatically.
The job status and artifact do not create a GitLab MR comment or a server-side
review.

## GitHub / GitLab parity matrix

| Capability | GitHub | GitLab |
| --- | --- | --- |
| Webhook trigger | GitHub App supports pull request opened and synchronize. | merge_request listener is not shipped. |
| CI job | GitHub Action runs guard and judge. | Included GitLab job runs guard and judge on MR pipelines. |
| CI component/template | GitHub composite Action. | Reusable job template; not a published CI component. |
| Auth variables | GitHub secrets supply the LLM key; App uses separate credentials. | Masked CI/CD LLM key; proposed listener would need separate webhook and API tokens. |
| Verdict posting | GitHub App posts a comment and check; Action gates the step. | Job status and JSON artifact only; no MR comment. |
| Limitations | GitHub Action does not prepare a PR diff. | Job does not prepare an MR diff; no server-side listener or posting. |
