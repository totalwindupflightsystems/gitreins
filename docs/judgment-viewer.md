# Judgment Viewer (`gitreins serve`)

`gitreins serve` starts a read-only local web server that renders the judgment
history of a checkout: every verdict in `.gitreins/history/`, the criteria and
Tier 1/Tier 2 evidence inside each verdict, the worker evidence embedded next to
the verdict (brief, driver-log tail, stamped-commit patch), what each judgment cost in
tokens (`usage.jsonl`), the board event timeline, the QA run ledger, and (when
asked for) the scheduler tick ledger for a project.

It exists because `.gitreins/history/<date>/<hash>/verdict.json` is a durable
audit record that nobody wants to read as JSON. The browser answers the three
questions a review actually asks — what was judged, what did the gates say, and
what did the judge say — without leaving the terminal far behind.

```
gitreins serve
```

Then open <http://127.0.0.1:8616/>. Ctrl-C stops it. Nothing is written: the
server never mutates the repository it browses.

## Usage

```
gitreins serve [--repo <path>] [--port <port>] [--host <host>] [--project <name>] [--open]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--repo` | the repository you run from | Browse another checkout's judgment history by path — no `cd` needed |
| `--port` | `8616` | Port to bind; `0` binds an ephemeral port and the banner prints the real one |
| `--host` | `127.0.0.1` | Bind address. Anything other than loopback serves judgment data over the network — see [Security model](#security-model) |
| `--project` | none | Scheduler project name whose tick ledger is shown (e.g. `gitreins`) |
| `--open` | off | Open the browser automatically after binding |

### Browsing another project

One install can review every project on the machine:

```
gitreins serve --repo ~/other-project --port 8660
gitreins serve --repo /srv/work/checkout --project my-project
```

`--repo` accepts:

- the root of any GitReins checkout (the checkout containing `.gitreins/`);
- **any path inside it** — the path is normalized to that Git work tree's root,
  because `.gitreins/history/` and `.coding-hermes/board/` live there;
- a plain directory that is not a Git repository at all, as long as it holds
  `.gitreins/history/` — useful for archived or copied history.

A path that does not exist, or that is a file rather than a directory, is
refused before the server binds: `error: --repo is not a directory: <path>`
with exit code `2`.

A browsed checkout that has judgments but no `.coding-hermes/board/` is fully
browsable: `/api/tasks` and `/api/events` answer with empty lists instead of an
error, and `/api/stats` carries a `board` block (`configured: false` plus the
path and a one-line message) so a client can tell "no board in this checkout"
from "the board is empty". The board is a Hermes fleet scheduler artifact —
plain `pip install gitreins` + `install`/`init` never create one, and
`worktree fresh|repro|dogfood` run without it (DF-GITREINS-POC-27). The routes
deliberately stay `200`: the viewer fetches every `/api/*` route in one
`Promise.all`, so a `404` here would blank the whole page.

## API contract

Every response is JSON except `/`, which is the HTML viewer. The API is
**unversioned but stable**: changes are additive, existing fields keep their
meaning, and a breaking change will arrive as a new endpoint rather than a
changed one. Data is re-read from disk on every request, so the contract is
"current state of the checkout", never a snapshot taken at startup.

| Method | Path | Success | Payload | Errors |
|--------|------|---------|---------|--------|
| GET | `/` | 200 HTML | the single-page viewer (no server-side data; it fetches `/api/*`) | — |
| GET | `/health` | 200 | `status` (`ok`), `version`, `repo`, `path` — a liveness probe that reads no verdict store and aggregates nothing (REVIEW-GITREINS-022) | — |
| GET | `/api/stats` | 200 | `total`, `passed`, `failed`, `pass_rate`, `resolution_records`, `skipped_records`, `usage` (aggregate judge tokens/cost), `review_quality` (GR-210: per-lane diff coverage, leniency outliers and slip-through, computed from the same scanned records — no LLM), `board` (`configured`/`path`/`message` for the fleet board), `repo`, `path`, `generated`. `total` counts every `/api/verdicts` row; `passed`/`failed` count rows whose `passed` is `true`/`false`. Resolution `REVIEW` and `ABSTAIN` rows count toward total but neither outcome counter. `resolution_records` remains an informational subset count. `skipped_records` is `{count, names[]}`: every on-disk `verdict.json` record the viewer does not serve (a non-hash-suffix directory, a non-date directory, or an unreadable record), named as `<date>/<dir>`, so `total + skipped_records.count` reconciles to the on-disk verdict record count (JVIEW-010) | — |
| GET | `/api/verdicts` | 200 | `{"verdicts": [row, …]}` — metadata only, newest last | — |
| GET | `/api/verdicts/<date>/<hash>` | 200 | the full `verdict.json` (criteria, `stages.tier1`, `stages.tier2`, `evidence` manifest when one was collected) plus a joined `usage` block when judge telemetry is traceable to it | `400` malformed path (not `<date>/<hash>`), `404` unknown date/hash |
| GET | `/api/verdicts/<date>/<hash>/evidence/<name>` | 200 `text/plain` | one worker-evidence artifact declared by that verdict's `evidence` manifest (`brief`, `log`, `patch`) | `400` missing `<name>`, `404` unknown verdict or a name the manifest does not declare (including an artifact deleted since) |
| GET | `/api/tasks` | 200 | `{"tasks": [row, …]}` from the board's `tasks.jsonl` | `200 []` when the board is absent |
| GET | `/api/events` | 200 | `{"events": [row, …]}` from the board's `events.jsonl` | `200 []` when the board is absent |
| GET | `/api/ticks` | 200 | `{"project": <name or null>, "ticks": [row, …]}` | `200 []` when `--project` is unset or the ledger is unavailable |
| GET | `/api/qa` | 200 | `{"ledger": <path>, "runs": [row, …]}` from the QA run ledger, oldest first | `200 []` when the ledger is absent or unreadable |
| any | other path | — | `{"error": "not found"}` | `404` |

Verdict list rows carry `date`, `hash`, `task_id`, `title`, `passed`,
`n_criteria`, `tier1_passed`, plus `worktree`/`branch` when the verdict recorded
them. Resolution rows additionally carry `kind: "resolution"` and `band`; their
`passed` mapping is `RESOLVED` → `true`, `UNRESOLVED` → `false`, and `REVIEW` or
`ABSTAIN` → `null`. The band remains present so clients can display an
indeterminate resolution by name. Rows are omitted from the list (not zero-filled)
when a field predates the schema — the viewer never invents values for legacy
records.

The SPA is a hash-free, single-page app: it loads `/api/stats`, `/api/verdicts`,
`/api/events`, `/api/ticks` and `/api/qa` once, then opens a verdict via
`/api/verdicts/<date>/<hash>` when a row is clicked. Refresh for new judgments;
there is no push channel. The stats header carries a fifth card with the
aggregate judge spend (or `unpriced`, with the reason), and the detail pane shows
the per-judgment cost badge and the token line for the verdict being read.

## Worker evidence in a verdict directory

`task complete` copies the run's own artifacts next to `verdict.json`, because a
verdict that names a commit but not the brief, the driver log and the patch it
graded is only half an audit record — and those sources usually live in `/tmp`
and die with the tick.

| Artifact | Source | Bound |
|----------|--------|-------|
| `worker-brief.md` | `GITREINS_WORKER_BRIEF` (path), else `<checkout>/.gitreins/worker-brief.md` | first 32 KiB, head kept |
| `driver-log.tail.txt` | `GITREINS_DRIVER_LOG` (path) | last 16 KiB, tail kept |
| `commit.patch` | the diff of the commit the verdict stamped ONLY — NOT necessarily the full task fix (`git show <stamped commit>`, else `git show HEAD`; if the fix landed before the stamped tip, inspect `git log <stamped commit>` or the row's product commit) | first 256 KiB, head kept |
| `worktree.patch` | `git diff HEAD` — whatever was uncommitted when the verdict was written, i.e. what the judge read | first 256 KiB, head kept |

Each artifact is listed in `verdict.json → evidence.items` with its `name`,
`label`, `file`, `bytes`, `truncated` flag and the `source` it was copied from,
and the viewer's detail pane renders that list as the **Evidence** section
(load-on-click, so a large patch is fetched only when asked for). A clipped
artifact says so: `truncated: true` and a `<N> of <M> bytes dropped` line at the
clip point, naming the arithmetic instead of silently losing text.

Three rules make the section trustworthy:

- **The stamped commit's patch is not automatically the task's fix.** `commit.patch`
  is the diff of the commit the verdict stamped (HEAD at judge time) — that
  stamped commit only, NOT necessarily the full task fix. If the verdict was
  recorded on a later tip (for example a docs/count sync after the fix merged),
  the artifact shows only that follow-up commit; the task's actual fix may be an
  ancestor of the stamped tip, so inspect it there (`git log <stamped commit>`,
  or the row's product commit). `worktree.patch` is the uncommitted diff
  (`git diff HEAD`), recorded only when there is one. A checkout that is never
  clean — generated files, graph caches — would otherwise store that noise under
  the name "the fix".
- **Absent means absent.** A source that is missing, unreadable or empty is left
  out of the manifest entirely — the pane says the artifact was not recorded
  rather than showing an empty file that reads as "the worker wrote nothing".
- **Evidence never fails a verdict.** Collection is best-effort: a collector
  error, an unwritable history directory or an unreadable source leaves the
  verdict untouched. A verdict recorded before this feature exists simply has no
  `evidence` block.

Only names declared in the verdict's own manifest are servable, and a declared
name must be a plain file name (no separators), so the artifact route cannot be
used to read anything outside the verdict directory.

## Judge telemetry: tokens and cost per judgment

`.gitreins/usage.jsonl` is the only record of what the judge spent (GitReins uses
its own LLM client), and it carries no task id — the viewer joins it to verdicts
by time, so the economics of quality are visible next to each verdict instead of
in a separate file.

- **Attribution is 1:1 by timestamp.** A usage line belongs to the verdict whose
  `evaluated_at` is the earliest one at or after the line's `ts`. A line is
  therefore charged to at most one verdict (no double counting across two rows),
  and a line that precedes no verdict — a pre-commit pass, an evaluation whose
  verdict was never persisted — is never blamed on an unrelated judgment. The
  stats header reports `unattributed` as the verdicts that carry no usage
  telemetry lines at all (verdicts minus attributed verdicts) — not as lines
  lacking a verdict.
- **Absent means absent.** A verdict with no traceable lines has no `usage` block
  in the detail payload; the aggregate counts it in `unattributed`. Neither is
  zero-filled.
- **Costs come from the checkout's own rates**, never from a table baked into the
  tool — a token count is a measurement, a price is a setting:

```
usage:
  model: deepseek-v4-flash        # optional; defaults to defaults.model
  price_per_1m_input: 0.28        # USD per 1M input tokens
  price_per_1m_output: 0.42       # USD per 1M output tokens
```

With no rates configured, the API still reports `tokens_in`/`tokens_out` (and
`cache_read`/`cache_write` alongside) with `priced: false` and `cost_usd: null`,
the detail pane shows a `cost unpriced` badge, and the stats header says so —
a fabricated rate would be worse than a visible gap. The aggregate `usage`
block in `/api/stats` follows the same rule: with nothing priced
(`priced: 0`) its `cost_usd` is `null`, and once at least one judgment is
priced it is the rounded subtotal. `tokens_in` already
includes cache reads, so a cost is charged on input + output only. The rates
belong to the model named by `usage.model` (else `defaults.model`), and usage
lines do not carry a model of their own.

### The verdict record's own usage truth (GR-229)

A verdict record can carry what its own evaluation reported — `model`,
`input_tokens`/`output_tokens` and `cost_usd` (the resolution gate's records
do). Those are the verdict's own measurements, so the aggregation reads them
first and treats the telemetry attribution as the estimate:

- The record's model wins; the configured default model is used ONLY when the
  record carries no model, and the payload names that fallback via
  `model_source: "config-default"` (a record's own model is named
  `model_source: "record"`). The aggregate echoes the record model when every
  attributed record agrees, refuses to pick one (`model: ""`,
  `model_source: "mixed"`) when they disagree with each other or with the
  default, and falls back to the configured default only when no record
  carried a model.
- A record's `cost_usd` counts as priced even with no rates configured — it is
  the cost the provider actually reported, not a rate times a token count —
  and contributes to the aggregate `cost_usd`; `unpriced` counts only records
  with no cost. A record that carries usage truth but owns no telemetry lines
  still gains a `usage` entry (zero rows, the record's own tokens), so its
  cost is never dropped from the aggregate.

## Data sources

| Surface | Source | Absent source | Notes |
|---------|--------|---------------|-------|
| Verdict list + detail | `<checkout>/.gitreins/history/<YYYY-MM-DD>/<hash>/verdict.json` | `total: 0`, empty list | Filesystem only. Unparseable or non-matching entries are skipped, never guessed — and never dropped silently: `skipped_records` on `/api/stats`, the startup banner and a line under the viewer header name each skipped record, so `total + skipped_records.count` equals the on-disk verdict record count (JVIEW-010) |
| Worker evidence | the same verdict directory: `worker-brief.md`, `driver-log.tail.txt`, `commit.patch` | the pane says the artifact was not recorded | Written by `task complete` (see [Worker evidence](#worker-evidence-in-a-verdict-directory)); served only for names the verdict's own `evidence` manifest declares |
| Judge telemetry | `<repo>/.gitreins/usage.jsonl` (written by every Tier 2 evaluation), plus each verdict record's own `model`/`input_tokens`/`output_tokens`/`cost_usd` when it carries them (GR-229) | no `usage` block, counted as `unattributed` | Joined to verdicts by timestamp, 1:1; costs need `usage.price_per_1m_input/_output` in `.gitreins/config.yaml` OR the record's own `cost_usd` (see [Judge telemetry](#judge-telemetry-tokens-and-cost-per-judgment)); the model block names record vs config-default via `model_source` |
| Board timeline | `<canonical>/.coding-hermes/board/events.jsonl` | `[]` | Resolved through Git's common dir, so a linked worktree shows the shared board |
| Board tasks | `<canonical>/.coding-hermes/board/tasks.jsonl` | `[]` | Last 2000 lines are read |
| Ticks | `~/.hermes/coding-hermes/scheduler.db`, table `ticks`, filtered by `project_name` | `[]` | Host-coupled, read-only SQLite, opt-in per `--project`; without `--project` the panel reads `no scheduler project selected (start with --project <name>)`, and a selected project with no ledger rows reads `no scheduler ticks recorded for <project>` |
| QA runs | `<repo>/.gitreins/qa-ledger.jsonl`, overridable by `GITREINS_QA_LEDGER` or the `qa_ledger.path` config key | `[]` | Written by `worktree fresh\|repro\|dogfood` and `gitreins qa record`; rows are oldest-first and malformed lines are skipped, never guessed; the panel names the ledger path and shows verdict, cells summary, exit code and commit per run. The static variant (`scripts/judgment_viewer.py`) renders the same rows in its QA Runs panel (JVIEW-007) |

`gitreins serve` reads the filesystem; it does **not** fall back to the
`refs/heads/gitreins` verdict branch the way `gitreins report` does. That
branch is a host-local orphan: it has no upstream and exists on no remote,
so the `gitreins report` branch fallback returns empty on fresh clones.
The host-local `.gitreins/history/` directory is the authoritative surface
for past verdicts on a given host; on a fresh clone with no local history
the viewer is legitimately empty.

## Security model

- **Read-only.** No endpoint writes to the browsed checkout, and the server
  holds no credentials. `--repo` grants nothing beyond what the process could
  already read.
- **Loopback by default.** The bind address is `127.0.0.1`, so the viewer is
  reachable only from the machine it runs on.
- **Strict path validation.** Date and hash path segments must match
  `^\d{4}-\d{2}-\d{2}$` and `^[a-f0-9]{4,16}$` before any file is opened, so
  `..`, absolute paths and encoded traversal (`%2e%2e`) can never escape the
  history directory. This is enforced by construction: the segments are
  validated first, then joined.
- **Evidence artifacts are manifest-bound.** The evidence route serves only a
  name the verdict's own `evidence` block declares, and a declared file name must
  be a plain name — a crafted `<name>` (or a hand-edited manifest trying to name
  `../something`) is a `404`/`None`, never an open of an unlisted path.
- **Board access is name-bound.** Board files are resolved through
  `board_file_path`, which accepts only a direct child filename of the canonical
  board directory.
- **No auth.** There is no token, no cookie, no CORS relaxation.

### Decision: loopback-only is retained; no token auth (2026-09-16)

**Decision.** The default bind address stays `127.0.0.1` and the viewer ships
without authentication. `--host` remains an escape hatch for a trusted network,
and it now warns on stderr that the data leaves the loopback interface with no
authentication.

**Why.** The payload is local quality evidence: verdicts, criteria and gate
output for one checkout. A token without TLS is a false sense of safety
(credentials and content travel in cleartext, and a browser would hold the token
in a URL or localStorage), while TLS for a local tool needs certificate
management that the tool does not have. Loopback-only with an explicit, warned
opt-out is the honest trade: the safe path is the default path.

**Revisit when.** (a) the viewer gains a write action, (b) it must be reachable
from another machine as a supported workflow rather than an experiment, or (c)
verdicts start carrying data that is sensitive beyond the checkout. Any of those
turns "add token auth" into its own board row rather than a flag on this one.

### Decision: the API stays unversioned (2026-09-16)

**Decision.** No `/v1` prefix. The contract is documented here, changes are
additive, and breaking changes get a new endpoint.

**Why.** The only consumers are this SPA and local scripts; the versioned
alternative (dual-serving `/api` and `/api/v1`) buys nothing today and costs
permanent duplication. The doc table above is the contract of record — if that
stops being true, if the API grows external consumers, versioning becomes a
row of its own.

## Static variant

`scripts/judgment_viewer.py` renders the same history to a standalone HTML file
for publishing without a server: verdicts, the board event timeline, the
scheduler ticks and the QA run ledger (its own panel, with the ledger path named
under the list). Serve is for a live, always-current view; the static script is
for attaching evidence to something.

## See also

- `gitreins report` — the terminal view of the same verdict history, including
  the `refs/heads/gitreins` branch fallback.
- [CLI reference](cli-reference.md) — the full command surface.
- [Disposable verification](disposable-verification.md) — where most verdicts
  under a scratch clone come from.
