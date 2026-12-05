# GitReins release readiness — 2026-12-05 pass 05 (v0.23.0 proposed)

**Decision: NO CUT.** The proposed release is **v0.23.0** (minor). The candidate
tree is green on hosted CI and a fresh package build succeeds, but two release
gates remain unsatisfied on the exact candidate: the only exact-candidate
verdict is degraded (all tier-2 coverage ungraded by a provider 429), and no
dogfood/QA battery has been run against this candidate.

- Measured: `2026-12-05T06:03:17Z`
- Repository: `git@github.com:totalwindupflightsystems/gitreins.git` (`github`)
- Baseline release: `v0.22.0`, annotated object `39ba26010efbf3b7cbfb788c3e52cf753122c474`,
  peeled commit `b20cde7884b4d0e0eaed70ad0de1dcb16a83324b`, published 2026-11-23T14:27:38Z
- Product candidate: `3f589b19424f1b9afe5caad86e84356fb24e99e0`
  (`feat(mcp): answer the base-protocol ping request on every advertised revision`)
- Current `github/main`: `87ff56b3ee2a9865b2f12e3ed94bc3c22e474b42`
  (`board: close DF-GITREINS-MCP-1, record wave dispatch outage`; board/events/wave only)
- Branch parity at measurement: `main` and `github/main` both at `87ff56b3`, 0 ahead / 0 behind

## Candidate identity

`3f589b19` is the last product-code commit. The later `87ff56b3` changes only
`.coding-hermes/board/events.jsonl`, `.coding-hermes/board/tasks.jsonl`, and a
wave manifest. The verdict and CI receipt below are therefore bound to the
product candidate `3f589b19`, not to the later bookkeeping tip.

Product-surface digest (`git ls-tree -r <sha> -- gitreins engine gitreins_mcp pyproject.toml uv.lock | sha256sum`):

- `3f589b19`: `764b611d17cb49028aae3d69fbcc49b433c5698830650abc3eb32d9cc92199f0`
- prior candidate `cbd965ab`: `7d70e10687683557a797b13ddcab877dce2f1499db1b45254f9367e230f5d2b7`

The tree moved after the prior NO-CUT pass. The ping fix is a real product delta:
five files (`gitreins_mcp/server.py`, `tests/test_mcp_server.py`,
`docs/mcp-api.md`, `README.md`, `CONTRIBUTING.md`), +67 / -5.

## Version and bump derivation

`git describe --tags` base is `v0.22.0`. Census over `b20cde78..3f589b19`
(non-merge commits):

- Total: 210
- Recognized types: `feat` 5, `fix` 19, `docs` 17, `chore` 19, `style` 3, `test` 3
- Other conventional types: 137; non-conventional prefixes: 7
- Breaking subjects: 0; breaking footers: 0
- Derived bump: **minor** (`v0.23.0`)

Version surfaces already read `0.23.0`: `pyproject.toml`, `uv.lock`, `README.md`,
and `CHANGELOG.md` (`## [0.23.0] - 2026-12-01`). No major/breaking confirmation
is required. A minor cut remains inside standing release authority; an
owner override of an unsatisfied gate would require an explicit statement naming
the version and candidate SHA.

## CI truth (per SHA)

| SHA | Run | Status | Jobs |
|---|---|---|---|
| `3f589b19` (product candidate) | [47485683446](https://github.com/totalwindupflightsystems/gitreins/actions/runs/47485683446) | **success** | 3/3: Python 3.10, 3.11, 3.12; 16 executed steps each |
| `87ff56b3` (board-only tip) | [47486309697](https://github.com/totalwindupflightsystems/gitreins/actions/runs/47486309697) | in progress at measurement | 3 jobs; setup/install green, tests in progress |

The candidate run started 2026-12-05T05:48:22Z and is a push-triggered `CI`
run. All three jobs succeeded at `3f589b19`. The board-only tip run is
unfinished; it does not carry product changes.

## Gate 1 — exact-candidate verdict: FAIL (degraded)

- Verdict directory: `.gitreins/history/2026-12-05/1ad2a751/`
- File: `.gitreins/history/2026-12-05/1ad2a751/verdict.json`
- `commit`: `3f589b19424f1b9afe5caad86e84356fb24e99e0`
- `passed`: `true`
- `pass_class`: **`degraded`**
- `tier2_skipped`: `false`
- `working_tree_dirty_path_count`: `0`
- Tier 1: PASS — lint, secrets (gitleaks + builtin cross-check), tests executed
- Tier 2: **INCOMPLETE** — all 4 criteria are `ungraded` with
  `cause: provider_fault`; error:
  `LLM request failed after 3 attempts (provider=openai model=glm-5.3-flash) — 429 Too Many Requests`
- Review: diff-only, self-review, `findings: []`; fix verification: 0 findings

`passed=true` is not sufficient. The release gate requires a non-degraded
exact-candidate verdict with tier-2 criteria actually graded. Today the verdict
proves only tier-1; it does not grade the ping criteria it was created to judge.

## Gate 2 — candidate-bound dogfood/QA: FAIL (stale)

- Newest discovered battery: `.coding-hermes/evidence/gitreins-dogfood-2026-12-01-04-40-53/`
- Battery target tree: `d8404673187dbc89b379a02da4592a4aa55f47d4`
- Collection HEAD: `0c513d01`
- Product-path delta `0c513d01..3f589b19` (excluding `.coding-hermes`): **22 paths**,
  including `engine/criteria.py`, `engine/evaluator.py`, `engine/gate.py`,
  `engine/judge.py`, `engine/persist.py`, `engine/pipeline.py`,
  `gitreins_mcp/server.py`, four tests, and docs/skill files.

That battery found the ping refusal (`DF-GITREINS-MCP-1`) and the MCP
guard-config bypass (`DF-GITREINS-MCP-2`). The ping fix landed afterwards, so the
battery's product claims no longer describe the candidate. No newer battery was
found. A candidate-bound battery is required before the cut.

## Fresh build receipt (candidate `3f589b19`)

Built from `git archive 3f589b19` in an isolated scratch directory with `uv build`:

- Wheel: `gitreins-0.23.0-py3-none-any.whl`
  sha256 `db97eb296814810f38f69d55d6e484503fd6a4d22222587c650820e7afb5d6ed`
- Sdist: `gitreins-0.23.0.tar.gz`
  sha256 `d2b62adcea049ac2c83f5e25bddc53d3d35f415a4cf7bdca043d47ddd786f3c3`
- Wheel's `gitreins_mcp/server.py` sha256
  `7cfb7790ba5c265ab5b8aa8d5e3b8f60bbe005b82139102d1448ea63e94d4263`
  is byte-identical to the source file at `3f589b19` and contains the `ping`
  branch. Build emitted only setuptools deprecation warnings for the license
  table/classifier; no build error.

This is a build-readiness receipt, not a publication. No artifact was uploaded.

## Release surfaces (pre-cut)

- Remote `v0.23.0*` tags: **none** (`git ls-remote --tags github` empty)
- Local `v0.23.0*` tags: **none**
- GitHub Release `v0.23.0`: **404 Not Found**
- PyPI `gitreins` `0.23.0`: **HTTP 404**
- Latest GitHub Release: `v0.22.0`, assets `[]`
- Publisher: `.github/workflows/release.yml`, triggered by `v*` tags; verifies
  tag == `pyproject.toml` version, builds sdist/wheel, asserts the wheel CLI
  version, uploads to PyPI with `PYPI_API_TOKEN`, and creates the GitHub Release
  via `softprops/action-gh-release@v2`. `gh release create` is not this repo's
  publisher.

## Deployed-binary staleness (owned by RELEASE-031)

pipx venv `gitreins` (Python 3.14) was installed 2026-12-01 16:31:14 -0500.
Installed `engine/criteria.py` and `gitreins_mcp/server.py` both differ from
`github/main`; the installed MCP server also predates the ping fix. The lane is
not cutting, so no reinstall was performed here. `RELEASE-031` remains the owner
of the deployed-binary acceptance:

> venv engine/criteria.py byte-matches github/main at current tip; gitreins
> --version equals tip pyproject version; closing note quotes reinstall
> timestamp + diff receipt

## Open blockers / next actions

1. **RELEASE-030** — obtain a non-degraded exact-candidate verdict for
   `3f589b19` (or a product-identical descendant), then run a dogfood/QA battery
   at that exact tree. The verdict provider fault is an infrastructure retry, not
   a code failure.
2. **RELEASE-031** — refresh the deployed pipx engine and MCP server, then
   record the reinstall timestamp and diff receipt.
3. **Release notes** — before the cut, author notes with a mandatory Known issues
   section sourced from measured open findings (`DF-GITREINS-MCP-1`,
   `DF-GITREINS-MCP-2`, `QA-GITREINS-18`, `GR-195-FU`, `DF-GITREINS-RES-2`,
   `DF-GITREINS-RES-3`) and record the notes commit on RELEASE-030.
4. **Final pre-cut recheck** — exact-HEAD CI green, `v0.23.0` absent remotely,
   `v0.22.0` unchanged, then tag and let the repository workflow publish.

Tagging now would ship a tree whose only exact verdict graded no tier-2
criteria and whose QA evidence predates 22 product-path changes. That is a
release-integrity regression, not a speedup. `WAVE_BUDGET=2` was left unused:
no attributable code red exists; the blockers are evidence runs and deployment
refresh owned by the foreman.
