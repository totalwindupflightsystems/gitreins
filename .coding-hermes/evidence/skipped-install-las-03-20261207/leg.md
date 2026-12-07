# SKIPPED-install-bunker-2026-10-09-las-03 — leg receipt (2026-12-07)

Tick: gitreins-foreman-2026-12-07-09-13-05
Outcome: **SKIPPED — isolation eligibility NOT met** (row clause 2). No agent was
spawned, nothing was destroyed, no install/cell steps ran. Criterion-1 host probe
PASSES; the leg is refused at the isolation gate with the verbatim reason below.
The pip install / `gitreins init` / `gitreins guard` sections are therefore
**absent by design** — the leg never ran, and inventing them would be fabrication.

Harness: /home/kara/.hermes/scripts/bunker-qa.sh, sha256
`d8feb8eac3d7f87457142ad805f4d9b4f9c80dae7ac3b9e0f0fbff8160b455d5`
(measured 2026-12-07 09:39 UTC. The row brief carried a stale `a338bdbc` pin;
the deployed copy is newer. The harness carries **no approval gate** (consistent
with the row's own finding) AND **no isolation eligibility gate** — see §e.)

Probe identity: `ssh` used the host ALIAS `bunker-las-03` (per `~/.ssh/config`,
`Host bunker3 bunker-las-03` binds `IdentityFile ~/.ssh/id_ed25519_bunker`; an
address-addressed form failed auth on 2026-11-07 and is why the alias is required).

## a. Criterion-1 host probe — PASS

Measured 2026-12-07T09:40:02Z:

```
$ ssh -o BatchMode=yes -o ConnectTimeout=8 bunker-las-03 'systemctl is-active bunkerd; systemctl show bunkerd -p NRestarts --value'
active
0
ssh_rc=0
$ curl -sk -o /dev/null -w '%{http_code}' https://100.69.3.13:10001/healthz
200
$ curl -sk https://100.69.3.13:10001/healthz
{"status":"ok"}
```

`systemctl is-active bunkerd` prints `active` (NRestarts=0), and the daemon
answers HTTPS on :10001 with healthz 200 / `{"status":"ok"}` — the row's
criterion-1 clause is satisfied on its face.

## b–d. Leg execution — NOT RUN: isolation eligibility check fails

Per row clause 2 ("If the host still fails the isolation eligibility check, that
is a SKIP whose harness reason must be quoted verbatim in this row and handed to
SKIPPED-INSTALL-BUNKER-1; do not re-block this row for it") and the worker brief
step 4, the leg was not attempted after the host reported the disqualifying
isolation state. `bunker list --server bunker-las-03 --status all` reported
`No agents found.` both before and after this decision (§c/d), so the SKIP is
consistent with a zero-residue host.

### Isolation eligibility — verbatim failure reason (host-side, authoritative)

`bunker status --server bunker-las-03`, measured 2026-12-07T09:41:22Z (daemon
v0.4.0, ONLINE, 0/8 agents, 8h20m uptime). Disqualifying arms, verbatim:

```
  /tmp:     HOST-SHARED — agent sessions see the host /tmp

  ╔══════════════════════════════════════════════════════════╗
  ║  ⚠  WARNING: Private /tmp is NOT active on this host.           ║
  ║  Agent exec sessions share the host /tmp; the README's        ║
  ║  'Private /tmp per agent' promise does not hold here.         ║
  ╚══════════════════════════════════════════════════════════╝
  Reason:   the pam_namespace drop-in configuration is missing
  Net mode: shared — host network namespace (no network isolation: shared loopback, global port space) — NOT tenant isolation
```

Both disqualifying arms named in SKIPPED-INSTALL-BUNKER-1's acceptance clause 2
("a shared host network or private /tmp off") are present on this host, TODAY.
The row's own governing precedent (SKIPPED-INSTALL-BUNKER-1, worker summary of
the 2026-11-06 leg) rules: "a reachable host with shared or unreported network
isolation is not a valid safety-proof host: the ONLINE result is preserved
above, but the install leg is classified SKIPPED-install-bunker ('no eligible
isolated host') rather than PASS, and NO agent was spawned and NO destroy was
issued." las-03's report matches that refusing arm exactly, so this leg takes
the same SKIP classification and leaves the policy question with
SKIPPED-INSTALL-BUNKER-1 (already complete there; owner decision is the gate).

### e. Harness refusal — none exists; the refusal is host-reported

The deployed harness itself carries no isolation gate, so there is no in-file
harness refusal to quote for this exit. Census of the deployed harness (same
sha256 as above):

```
grep -ci isolat ~/.hermes/scripts/bunker-qa.sh -> 0
grep -ci tenant ~/.hermes/scripts/bunker-qa.sh -> 0
grep -ci 'HOST-SHARED' ~/.hermes/scripts/bunker-qa.sh -> 0
grep -ci pam_namespace ~/.hermes/scripts/bunker-qa.sh -> 0
```

(The only `eligib` hits in the file are `qa_orphan_lock_eligible` and an
install-artifact PATH-eligibility comment — neither is an isolation gate.) The
verbatim refusal quoted in §b-d is therefore from the bunker daemon's own
`bunker status` isolation reporting surface, not from bunker-qa.sh.

## c/d. Pre/post teardown census

Before any work (2026-12-07 ~09:40 UTC):

```
=== bunker list BEFORE (bunker-las-03) ===
bunker: reading server "bunker-las-03"
No agents found.
rc=0
```

After the SKIP decision — nothing spawned, nothing destroyed (2026-12-07T09:41:23Z):

```
=== bunker list --server bunker-las-03 --status all AFTER 2026-12-07T09:41:23Z ===
bunker: reading server "bunker-las-03"
No agents found.
rc=0
```

Census is unchanged: only pre-existing agents were present (none), no orphan
locks or residue were created. `bunker status` independently confirms
`Residue: 0 orphan users, 0 orphan homes, 0 orphan keys, 0 stale linger entries
(0 registered agents)`.

## Per-cell / per-step statuses

None ran. The single outcome is:

| Step | Status | Evidence |
| --- | --- | --- |
| Criterion-1 host probe (bunkerd active + healthz 200) | PASS | §a |
| Isolation eligibility (host /tmp + net namespace) | FAIL (policy) | §b-d verbatim |
| fresh-install leg (pip install -e .) | NOT RUN (skipped by isolation gate) | — |
| `gitreins init` | NOT RUN (skipped by isolation gate) | — |
| `gitreins guard` | NOT RUN (skipped by isolation gate) | — |
| Agent spawn /destroy | NOT ATTEMPTED (policy: zero-touch on non-isolated host) | §c/d census |

## Path back to a runnable leg (for SKIPPED-INSTALL-BUNKER-1 / owner)

The leg is unblocked the moment the owner either (i) repairs isolation on
bunker-las-03 so `bunker status` reports Private /tmp active and a non-shared
net mode (the harness itself needs no edit — its gate is absent by design), or
(ii) rules a shared-net host eligible for this leg. In either case the leg runs
unchanged, e.g.:

```
BUNKER_QA_SERVER=bunker-las-03 \
BUNKER_QA_PROJECT_IDENTITY=gitreins \
BUNKER_QA_TTL=6h \
BUNKER_QA_EVIDENCE=/tmp/bunker-qa-evidence-skip-install-las-03-<ts>.jsonl \
bash /home/kara/.hermes/scripts/bunker-qa.sh launch <clean git clone of gitreins>   # launcher rejects linked worktrees (.git is a file)
```

with a `BUNKER_QA_INSTALL_CMD` override that carries the lifecycle steps the row
expects in the leg log (`pip install -e .[dev] 2>/dev/null || pip install -e .
; gitreins install; gitreins init; gitreins guard`). Not executed here —
recorded as the measured next action for the owning lane only.

## Acceptance grep honesty

`grep -E 'bunkerd|pip install|gitreins (init|guard)|census'` matches `bunkerd`
and `census` in this file; the `pip install` / `gitreins init|guard` classes
have NO matches because the leg did not run — the row's clause-2 SKIP exit is
the governing outcome, and the receipt quotes the machine reason verbatim
rather than fabricating a leg log.
