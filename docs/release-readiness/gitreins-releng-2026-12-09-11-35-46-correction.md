# Correction to GitReins release readiness pass-32

This correction supersedes conflicting statements in `gitreins-releng-2026-12-09-11-35-46.md` and board carrier 95d55d75, not the NO CUT decision.

- The actual `877d6791..c5a314eb` range contains four commits, not one: 857cfae0, 708995bc, c496b88c and c5a314eb. They change board or readiness evidence paths; the structural product-path diff is empty.
- The sum-checked conventional census was re-run at `v0.22.0..c5a314eb`: 428 non-merge commits, 27 feat, 51 fix, no marked breaking subjects or footers; 428 bucket sum. The earlier 424 figure belongs to the earlier 877d6791 endpoint, not c5a314eb. The proposed minor version remains v0.23.0. Censuses at later evidence-carrier tips will include further bookkeeping commits.
- `f391c622` is a historical GR-250 run evaluated at 10:48Z, not a new run from this pass. It ended on output-token budget with zero of four criteria graded. Its failure does not establish that increasing the cap is the right remedy or that the product is defective; investigate the grading workload, model, limits and costs before selecting a remedy. RELEASE-035 is an investigation, not proof a cap change is needed.
- The artifact's claim that pass-31's key does not exist is overbroad. The local releases namespace month-shard and index searches had no match; this does not independently prove the live API has no matching key. Treat that prior write's status as unverified.
- Prior QA and release notes findings are as scoped in the original artifact and prior evidence; no complete, fresh inventory of all dogfood sources was performed this pass. The exact-SHA current carrier CI must be checked separately from the green run 48293482230 at c5a314eb.
- Five of six installed modules differed by hash. This does not establish whether they are older, nor establish the presence or absence of a specific fix. The RELEASE-033 owner should assess the differences.

Sources: `git log 877d6791..c5a314eb`, `conventional-commit-census.py /home/kara/gitreins v0.22.0 c5a314eb`, `.gitreins/history/2026-12-09/f391c622/verdict.json`, and exact-path sha256 comparisons cited in pass-32. No tag or release was created.
