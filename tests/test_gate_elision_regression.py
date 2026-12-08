"""RELEASE-032 regression: the coverage matcher resolves multi-gap elisions.

Regression for verdict 5ef76532 of task RELEASE-030-NOTES (board row
RELEASE-032).  All three criteria of that task were graded PASS by the
tier-2 judge, yet two of them fell into ``ungraded`` — failing the overall
verdict — because the judge's echo collapsed elided text in shapes the
matcher refused:

* criterion 2: ONE literal ``...`` stood for TWO gaps at once (the grep
  regex interior AND the notes file path), so the tail after the marker was
  no longer contiguous in the authored criterion and the old ordered
  contiguous part scan rejected it;
* criterion 3: the 47-character notes path was dropped with NO marker at
  all, between the grep pattern and its ``(must print 6 or more)`` tail.

The fix accepts both shapes under bounded, structural constraints.  This
file pins them, the negative arms (a long unmarked gap, a short prefix)
and the pre-existing single-gap ellipsis behaviour (AUG-164).  Fixture
paths are RELATIVE on purpose: the publish-paths guard rejects staged
deltas that add host-home path literals.
"""

from engine.evaluator import Verdict, VerdictItem
from engine.gate import (
    _IMPLICIT_GAP_MAX_CHARS,
    _PREFIX_MIN_CHARS,
    check_coverage,
    ungraded_note,
)

# ── verdict 5ef76532 ground truth ────────────────────────────────────────────
# Authored criteria exactly as in RELEASE-030-NOTES; echoes exactly as the
# judge graded them (both PASS in the verdict).

CRITERION_2 = (
    "FAILIF: any of the six finding ids DF-GITREINS-MCP-1 DF-GITREINS-MCP-2 "
    "QA-GITREINS-18 GR-195-FU DF-GITREINS-RES-2 DF-GITREINS-RES-3 is absent from "
    "the notes file; PROOF: grep -oE "
    "'DF-GITREINS-MCP-1|DF-GITREINS-MCP-2|QA-GITREINS-18|GR-195-FU|"
    "DF-GITREINS-RES-2|DF-GITREINS-RES-3' "
    "docs/release-readiness/release-notes-v0.23.0.md | sort -u | wc -l "
    "(must print 6)"
)

#: ONE "..." stands for BOTH the regex interior and the notes file path.
ECHO_2 = (
    "FAILIF: any of the six finding ids DF-GITREINS-MCP-1 DF-GITREINS-MCP-2 "
    "QA-GITREINS-18 GR-195-FU DF-GITREINS-RES-2 DF-GITREINS-RES-3 is absent from "
    "the notes file; PROOF: grep -oE '...' | sort -u | wc -l (must print 6)"
)

CRITERION_3 = (
    "FAILIF: a Known issues entry carries no measured source anchor (tick id, run "
    "id, commit sha, or evidence path); PROOF: grep -cE "
    "'gitreins-(dogfood|qa|foreman|releng)-2026|[0-9a-f]{8}|[.]coding-hermes/evidence' "
    "docs/release-readiness/release-notes-v0.23.0.md (must print 6 or more)"
)

#: The notes path was dropped with NO marker at all.
ECHO_3 = (
    "FAILIF: a Known issues entry carries no measured source anchor (tick id, run "
    "id, commit sha, or evidence path); PROOF: grep -cE "
    "'gitreins-(dogfood|qa|foreman|releng)-2026|[0-9a-f]{8}|[.]coding-hermes/evidence' "
    "(must print 6 or more)"
)

# ── long-unmarked-gap negative arm ───────────────────────────────────────────

_SWAPPED_REGION = (
    "wheels/mirror/2026/12/07/manifest-sha256-9f2c.json "
    "wheels/mirror/2026/12/08/manifest-sha256-9f2c.json"
)

CRITERION_LONG_GAP = (
    "FAILIF: the mirror manifest omits a mirrored wheel; PROOF: diff "
    f"{_SWAPPED_REGION} "
    "--unified | grep -cE '^\\+name==' (must print 0)"
)

#: Paraphrase-style echo: the >64-char region is replaced by different words,
#: with no ellipsis marker anywhere.
ECHO_LONG_GAP = (
    "FAILIF: the mirror manifest omits a mirrored wheel; PROOF: diff "
    "the two latest mirror manifests "
    "--unified | grep -cE '^\\+name==' (must print 0)"
)

# ── single-gap ellipsis positive arm (pre-existing AUG-164 behaviour) ────────

SINGLE_GAP_CRITERION = (
    "AC1 - run the proof with PYTHONPATH=.venv/lib/python3.11/site-packages:"
    "vendor/lib:engine:tests and assert the result"
)

SINGLE_GAP_ECHO = "AC1 - run the proof with PYTHONPATH=... and assert the result"


def _passing_verdict(echo: str) -> Verdict:
    return Verdict(verdict="COMPLETE", items=[VerdictItem(echo, "PASS", "proof")])


class TestGateElisionRegression:
    def test_multi_gap_ellipsis_verdict_5ef76532_criterion2(self) -> None:
        """One "..." covering two gaps (regex + path) must still grade."""
        coverage = check_coverage(_passing_verdict(ECHO_2), [CRITERION_2])
        assert coverage.graded == (CRITERION_2,)
        assert coverage.ungraded == ()
        assert coverage.failing == ()
        assert coverage.complete is True
        assert ungraded_note(coverage) == ""

    def test_multi_gap_ellipsis_verdict_5ef76532_criterion3(self) -> None:
        """A 47-char path dropped with NO marker must still grade."""
        coverage = check_coverage(_passing_verdict(ECHO_3), [CRITERION_3])
        assert coverage.graded == (CRITERION_3,)
        assert coverage.ungraded == ()
        assert coverage.failing == ()
        assert coverage.complete is True
        assert ungraded_note(coverage) == ""

    def test_long_unmarked_gap_still_ungraded(self) -> None:
        """A paraphrase swapping a >bound interior region stays ungraded."""
        assert len(_SWAPPED_REGION) > _IMPLICIT_GAP_MAX_CHARS
        coverage = check_coverage(_passing_verdict(ECHO_LONG_GAP), [CRITERION_LONG_GAP])
        assert coverage.graded == ()
        assert coverage.ungraded == (CRITERION_LONG_GAP,)
        assert coverage.complete is False
        assert "Coverage FAILED" in ungraded_note(coverage)

    def test_short_prefix_still_ungraded(self) -> None:
        """An echo shorter than _PREFIX_MIN_CHARS of context never grades."""
        echo = CRITERION_2[: _PREFIX_MIN_CHARS - 1]
        assert len(echo) < _PREFIX_MIN_CHARS
        coverage = check_coverage(_passing_verdict(echo), [CRITERION_2])
        assert coverage.graded == ()
        assert coverage.ungraded == (CRITERION_2,)
        assert coverage.complete is False

    def test_existing_single_gap_ellipsis_still_graded(self) -> None:
        """A single contiguous elision behind "..." still grades (AUG-164)."""
        coverage = check_coverage(_passing_verdict(SINGLE_GAP_ECHO), [SINGLE_GAP_CRITERION])
        assert coverage.graded == (SINGLE_GAP_CRITERION,)
        assert coverage.ungraded == ()
        assert coverage.complete is True
        assert ungraded_note(coverage) == ""
