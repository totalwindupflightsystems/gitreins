"""RELEASE-032 regression: separately-passing criteria never fold into one
ungraded composite coverage item.

Composite-level regression for verdict 5ef76532 of task RELEASE-030-NOTES
(board row RELEASE-032).  That task carried THREE separate criteria list
items in ``.gitreins/tasks.yaml``; the tier-2 judge graded every one of them
PASS on its own explicit band line, yet the overall verdict read FAIL,
carried solely by ONE derived line reading "Coverage FAILED — ungraded"
that bundled criteria 2 and 3 — the judge had shortened its echoes of those
two criteria (one multi-gap ``...``, one unmarked notes-path drop) and the
then-current matcher refused both shapes.

The matcher fix itself landed in 01d438a9 / c8c75e38 (per-echo shapes are
pinned in tests/test_gate_elision_regression.py).  THIS file pins the
composite surface the brief owns: with three separate criteria each graded
to an explicit pass band there must be NO "Coverage FAILED — ungraded"
composite, the overall verdict must pass, pass_class must be ``judged``,
and every criterion resolves to an explicit band.  The negative arms pin
the preserved semantics: a criterion with NO graded arm still yields the
ungraded surface (note, arm table, overall fail, degraded pass class), and
the DF-CRIER-529 provider-fault path stays intact.

Fixture paths are RELATIVE on purpose: the publish-paths guard rejects
staged deltas that add host-home path literals.
"""

import json
import textwrap

import yaml

from engine.evaluator import Verdict, VerdictItem
from engine.gate import (
    ARM_CAUSE_NOT_GRADED,
    ARM_STATUS_GRADED,
    ARM_STATUS_UNGRADED,
    LLM_FAILURE_SUMMARY_PREFIX,
    check_coverage,
    coverage_arms,
    pass_class,
    tier2_provider_fault,
    ungraded_arms_infra_only,
    ungraded_note,
    verdict_is_passing,
)

# ── verdict 5ef76532 ground truth ────────────────────────────────────────────
# Authored criteria exactly as the three separate list items in
# .gitreins/tasks.yaml; echoes exactly as the judge graded them (all PASS,
# rubric band "pass" on each).

CRITERION_1 = (
    "FAILIF: docs/release-readiness/release-notes-v0.23.0.md does not exist or has "
    "no '## Known issues' section within its first three '## ' sections; PROOF: "
    "grep -n -im1 '^## Known issues' docs/release-readiness/release-notes-v0.23.0.md"
)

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

#: The two judge-derived extra items the real verdict carried beyond the task
#: criteria — both PASS, neither bound to a task criterion.
EXTRA_ITEMS = (
    (
        "Draft facts are reproducible against the repository, not fabricated "
        "(census, not-yet-cut status, cited evidence paths)"
    ),
    "Docs gates pass fresh on this tree for the docs-only change",
)

#: Three SEPARATE list items — the exact shape the evaluator mapping folded
#: into one composite in verdict 5ef76532.  Each criterion is emitted as a
#: double-quoted scalar (a JSON string is a valid YAML scalar) because the
#: criteria themselves contain ": " sequences.
TASKS_YAML = textwrap.dedent(
    """\
    tasks:
      RELEASE-030-NOTES:
        title: "Release notes v0.23.0"
        criteria:
          - {c1}
          - {c2}
          - {c3}
    """
).format(
    c1=json.dumps(CRITERION_1),
    c2=json.dumps(CRITERION_2),
    c3=json.dumps(CRITERION_3),
)


def _load_criteria(tmp_path) -> list[str]:
    """Load the three criteria from a REAL tasks.yaml fixture.

    The three criteria are three SEPARATE list items — the exact shape the
    evaluator mapping folded into one composite in verdict 5ef76532.
    """
    path = tmp_path / "tasks.yaml"
    path.write_text(TASKS_YAML, encoding="utf-8")
    with open(path, encoding="utf-8") as stream:
        doc = yaml.safe_load(stream)
    criteria = doc["tasks"]["RELEASE-030-NOTES"]["criteria"]
    assert len(criteria) == 3
    assert len(set(criteria)) == 3  # three distinct list items
    return criteria


def _graded_verdict(criteria: list[str]) -> Verdict:
    """The tier-2 result: every criterion graded to an explicit pass band."""
    return Verdict(
        verdict="COMPLETE",
        items=[
            VerdictItem(criteria[0], "PASS", "grep hit at line 5", rubric_band="pass"),
            VerdictItem(ECHO_2, "PASS", "6 unique finding ids", rubric_band="pass"),
            VerdictItem(ECHO_3, "PASS", "12 anchors vs bar of 6", rubric_band="pass"),
            VerdictItem(EXTRA_ITEMS[0], "PASS", "census re-derived", rubric_band="pass"),
            VerdictItem(EXTRA_ITEMS[1], "PASS", "guards green", rubric_band="pass"),
        ],
    )


def _persisted_record(criteria: list[str], verdict: Verdict) -> dict:
    """A fresh pipeline-shaped verdict record for *verdict*.

    Mirrors the persisted shape ``pass_class`` reads: a ``judged`` claim
    backed by Tier 2 evidence and NO ungraded folds anywhere (a fresh
    evaluation under the corrected mapping writes none when coverage is
    complete).
    """
    items = [{"criterion": i.criterion, "status": i.status} for i in verdict.items]
    return {
        "pass_class": "judged",
        "verdict": verdict.verdict,
        "items": items,
        "stages": {
            "tier2": {
                "steps": [{"data": {"verdict": verdict.verdict, "items": items}}],
            }
        },
    }


class TestNoCompositeWhenEveryCriterionHasABand:
    def test_three_criteria_all_band_pass_no_composite(self, tmp_path) -> None:
        """Three separate criteria, each graded to an explicit pass band:
        NO "Coverage FAILED — ungraded" composite, overall passed."""
        criteria = _load_criteria(tmp_path)
        verdict = _graded_verdict(criteria)
        coverage = check_coverage(verdict, criteria)

        assert coverage.complete is True
        assert coverage.ungraded == ()
        assert coverage.failing == ()
        note = ungraded_note(coverage)
        assert "Coverage FAILED — ungraded" not in note
        assert note == ""
        # The evidence gate is the only passing test (GR-167): overall passed.
        assert verdict_is_passing(verdict, criteria) is True

    def test_every_criterion_resolves_to_an_explicit_band(self, tmp_path) -> None:
        """Each of the three criteria is graded by an item carrying an
        explicit rubric band."""
        criteria = _load_criteria(tmp_path)
        verdict = _graded_verdict(criteria)
        bands = {
            item.criterion: item.rubric_band
            for item in verdict.items
            if item.rubric_band is not None
        }
        assert bands[criteria[0]] == "pass"
        assert bands[ECHO_2] == "pass"
        assert bands[ECHO_3] == "pass"

    def test_arm_table_all_graded(self, tmp_path) -> None:
        """The machine-readable arm table grades every criterion — no
        ungraded arm, hence nothing for a composite to bundle."""
        criteria = _load_criteria(tmp_path)
        coverage = check_coverage(_graded_verdict(criteria), criteria)
        arms = coverage_arms(coverage)
        assert [arm["status"] for arm in arms] == [ARM_STATUS_GRADED] * 3
        assert [arm["criterion"] for arm in arms] == criteria

    def test_fresh_record_pass_class_judged(self, tmp_path) -> None:
        """A fresh evaluation record with full coverage classifies judged —
        the DF-CRIER-529 degraded path never engages without ungraded arms."""
        criteria = _load_criteria(tmp_path)
        verdict = _graded_verdict(criteria)
        assert pass_class(_persisted_record(criteria, verdict)) == "judged"


class TestUngradedSurfacePreserved:
    def test_criterion_without_graded_arm_yields_ungraded_surface(self, tmp_path) -> None:
        """Negative case: criterion 3 has NO graded arm — the composite
        ungraded surface MUST still fire (judge omission is a real gap)."""
        criteria = _load_criteria(tmp_path)
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                VerdictItem(criteria[0], "PASS", "grep hit at line 5", rubric_band="pass"),
                VerdictItem(ECHO_2, "PASS", "6 unique finding ids", rubric_band="pass"),
            ],
        )
        coverage = check_coverage(verdict, criteria)
        assert coverage.graded == (criteria[0], criteria[1])
        assert coverage.ungraded == (criteria[2],)
        assert coverage.complete is False
        note = ungraded_note(coverage)
        assert note.startswith("Coverage FAILED — ungraded:")
        assert criteria[2] in note
        assert verdict_is_passing(verdict, criteria) is False

        arms = coverage_arms(coverage)
        assert arms[2] == {
            "criterion": criteria[2],
            "status": ARM_STATUS_UNGRADED,
            "cause": ARM_CAUSE_NOT_GRADED,
        }

    def test_record_with_ungraded_arm_degrades_pass_class(self, tmp_path) -> None:
        """A record whose tier-2 coverage left a criterion ungraded (the
        stage-level folds the pipeline writes) classifies degraded, never a
        clean judged pass (DF-CRIER-529 semantics preserved)."""
        criteria = _load_criteria(tmp_path)
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                VerdictItem(criteria[0], "PASS", "ok", rubric_band="pass"),
                VerdictItem(ECHO_2, "PASS", "ok", rubric_band="pass"),
            ],
        )
        coverage = check_coverage(verdict, criteria)
        record = _persisted_record(criteria, verdict)
        record["stages"]["tier2"]["ungraded_criteria"] = list(coverage.ungraded)
        record["stages"]["tier2"]["coverage_arms"] = coverage_arms(coverage)
        assert pass_class(record) == "degraded"

    def test_provider_fault_infra_path_preserved(self, tmp_path) -> None:
        """DF-CRIER-529: ungraded arms caused by a provider fault (429/503
        marker on the run), with nothing graded a miss, still flip the
        overall verdict — the infra-fault path is NOT deleted by the
        composite fix."""
        criteria = _load_criteria(tmp_path)
        verdict = Verdict(
            verdict="COMPLETE",
            summary=LLM_FAILURE_SUMMARY_PREFIX + " 429 after retries",
            items=[
                VerdictItem(criteria[0], "PASS", "ok", rubric_band="pass"),
                VerdictItem(ECHO_2, "PASS", "ok", rubric_band="pass"),
            ],
        )
        coverage = check_coverage(verdict, criteria)
        assert tier2_provider_fault(verdict) is True
        assert ungraded_arms_infra_only(verdict, coverage, provider_fault=True) is True
        # Without the fault marker the same coverage gap stays a fail.
        assert ungraded_arms_infra_only(verdict, coverage, provider_fault=False) is False
