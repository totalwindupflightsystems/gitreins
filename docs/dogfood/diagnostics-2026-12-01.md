# Diagnostics — gitreins dogfood 2026-12-01 (fires 1 and 5, tick gitreins-dogfood-2026-12-01-03-03-09)

How this arm was built and what can go wrong when the next person repeats it.

## Why preflight was the arm

The 2026-11-30 tick drove install/init/task/guard/judge, the MCP surface, serve (+--repo),
resolve CLI, the abstain contract, MCP resolve and the record census. `preflight` is the one
documented CLI surface none of those fires walked, and it is the fleet's own decision primitive
(the skip-the-dispatch loop foremen run every tick). It composes everything the resolution gate
built (resolve + bands + persistence) into a decision — which makes it the cheapest place to catch
a regression the component fires could each miss.

## Evidence anchors (committed bundle)

`.coding-hermes/evidence/gitreins-dogfood-2026-12-01-03-03-09-fire1/` — INDEX.md documents the
six calls, timings, persistence censuses, and the rig notes below. Key artifacts: `A2.json`
(the honest demoted policy record), `preflight-record-1c136339.json` (the persisted record that
does NOT carry the demotion — the DF-GITREINS-RES-3 repro), `manifest-files.txt` (the RES-1
census), `B2-B5` + `.time` files.

## The right way to census .gitreins records

`find -newermt '2026-12-01'` parses the date in the LOCAL timezone — on this -05 host the
03:14Z record (22:14 local Nov 30) misread as missing and nearly became a false persistence
finding. Census by content (`grep -rl <question fragment>`) or convert timestamps before any
"nothing was written" claim.

## What the harness caught

The scratch repo's own guard refused a commit that staged the probe's raw JSON captures
(gitleaks 1 finding on legA-outputs/A2.json) — the Tier-1 secrets gate classifying probe
residue as a finding. Probe outputs belong OUTSIDE the repo (moved to a scratch sibling
directory before the config commit). This is the guard working; it also means dogfood evidence
that contains raw gate output must not share a git repo with its subject.

## Consent-gate trap on api_server

One move+reset+add+commit compound was returned BLOCKED and none of it executed
(silence is not consent). Re-executed as single-purpose calls after re-reading
`git status --porcelain`; state was exactly as checked before the block.

## Unfiled observations, recorded here so the next fire does not re-litigate them

- B3 absurd premise REVIEW 0.58 on a 2-file repo (see usage skill item 44; one sample).
- mcp-server stderr banner protocol-decoration mismatch (2026-11-30 fire 5, unchanged, still
  unfiled by design: response contract correct, decoration only).
- The A2 remote verdict cost a full 11k-token bundle to answer a one-file question that
  `gitreins fingerprints`-level context would have settled; that is the documented 11.8k bundle
  cost, not a defect of this run.

## Fire 5 — install-leg re-run (duplicate delivery 5)

Coverage is a proof about a TREE, not a memory about a repo. Fires 1-4 wrote "delta since ce843ef1
empty" and left the install leg COVERED by the 2026-11-30 battery. At fire 5 that was false:
`git diff --stat ce843ef1..HEAD` over the product paths showed 454 insertions / 2 deletions
(`engine/judge.py`, `engine/persist.py`, `pyproject.toml`, `tests/test_judge*.py`). Re-derive the
coverage predicate at the tip before citing an old battery; an inherited claim on a changed product
surface is exactly the silent pass the lane forbids.

The re-run used `bunker-qa.sh launch /home/kara/gitreins` on `bunker-las-03` (probed ONLINE, 0/8
agents, `/tmp` 10%), agent `051e918d`, identity `origin-remote` -> `gitreins`, 29 rows, sha256
`cea4327bb410256adb15c5e59ebd75fd6c2120a0a06315c846534372214053f6`. Fresh install, lint, serial
tests, upgrade, resource cap and error path were green; the two reds are `INT-FLAKE-13` (xdist
cross-test interference in the MCP verdict-persistence spy) and `QA-GITREINS-18` (the disconnect cut
proxies loopback to a dead `127.0.0.1:9`). Read the raw logs, not just the ledger status: the exact
assertion and proxy error are in `native.log` and `disc.log`.

Battery-tree vs tip: the battery graded `d8404673`; HEAD at collection was `0c513d01`, with only
`tests/test_usage_docs.py` (+138) added. Product code was byte-identical, and the added test passed
locally (6 passed in 1.40s). Record that delta when claiming the battery covers the tip.

Rig note: every collect adopted a dead collector (`COLLECT-ADOPT reason=recent tick-death-orphan`;
final `new_tick_pid=1840439`) but still merged to 29 rows. Re-run collect until `EVIDENCE-ROWS=29`
and "QA collect complete"; do not treat the adoption line as a failure by itself. `bunker status
--all` exits 2 because `hermes-fleet-01` has a 62-hex `cert_pin`; probe the chosen server directly.
