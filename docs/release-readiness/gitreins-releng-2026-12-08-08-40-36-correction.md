# Correction: GitReins release-readiness tick 2026-12-08-08-40-36

This correction supersedes overstatements in `gitreins-releng-2026-12-08-08-40-36.md`, the pass-12 RELEASE-030 note, and the pass-12/pass-13 DuckBrain entries. The NO CUT decision remains unchanged.

The installed package's direct URL and source timestamps do not prove byte parity or freshness across every shipped package. Deployed-byte parity is unverified. Packaging configuration alone does not prove actual wheel or sdist contents; no artifact was built and inspected in this pass, so packaging identity is unverified.

The cited descendant verdicts are task-scoped, not whole-release judgments. Whether they satisfy RELEASE-030 AC1 needs evaluation against its actual criteria; an exact-SHA verdict is not the only option permitted by those criteria. The notes exist, but their overall verdict failed; AC3 should not be declared fully passed. The publication workflow does not explicitly consume the draft; whether generated release notes include its content has not been verified.

The 4/46 mirror divergence was measured, but all mirror-only commits and the present cause were not examined. Do not attribute the entire divergence to GR-GAP-064 or classify its present cause as established. No fresh package build or clean-machine battery ran this pass. The measurement window printed in the original report was not measured with a start/end clock and should not be treated as a precise receipt.

The earlier messages were corrected in the configured Telegram thread, message 273180. Candidate CI run 48016246462 and QA-GITREINS-19 pending were observed during this pass. Evidence and board carrier CI runs 48024126249 and 48024431739 subsequently completed successfully. The release decision remains NO CUT pending candidate-bound QA and resolution of the other applicable gates.
