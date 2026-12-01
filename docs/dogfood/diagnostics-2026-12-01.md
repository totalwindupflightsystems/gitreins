# Diagnostics — gitreins dogfood 2026-12-01 (fire 1, tick gitreins-dogfood-2026-12-01-03-03-09)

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
