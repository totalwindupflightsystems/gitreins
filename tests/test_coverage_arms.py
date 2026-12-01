"""DF-CRIER-529: ungraded coverage arms are machine-readable and do not force FAIL.

Ground truth: judge verdict run 69d31424 (crier commit 228803c7) had every
``items[]`` entry PASS and the tier2 stage COMPLETE, yet Overall read FAIL with
``pass_class=degraded`` because ``stages.tier2.ungraded_criteria`` carried the
main criterion and a synthesized "Coverage FAILED - ungraded" arm was emitted —
the judge's LLM provider threw 429/503 mid-run so the arm could not be graded.

Three acceptance classes live here:

a. an ungraded arm caused by the provider infra fault leaves the overall
   verdict non-FAIL while the arm stays visible, named, and machine-readable
   (``coverage_arms`` in the step data, the stage dict, and the persisted
   verdict top level; ``pass_class=degraded`` keeps it routed to review);
b. a genuinely graded-and-failed arm, or a coverage gap WITHOUT the infra
   fault marker, still forces FAIL;
c. a fully graded verdict serializes byte-identically to the pre-change
   shape — no ``coverage_arms`` key at any surface.
"""

import json
from unittest.mock import patch

import pytest

from engine.evaluator import LLM_FAILURE_SUMMARY_PREFIX, Verdict, VerdictItem  # noqa: F401  (re-export contract)
from engine.gate import (
    ARM_CAUSE_NOT_GRADED,
    ARM_CAUSE_PROVIDER_FAULT,
    ARM_STATUS_FAILED,
    ARM_STATUS_GRADED,
    ARM_STATUS_NOT_VERIFIABLE,
    ARM_STATUS_UNGRADED,
    LLM_FAILURE_SUMMARY_PREFIX as GATE_LLM_FAILURE_SUMMARY_PREFIX,
    MERGE_RECOMMENDATION_REVIEW,
    PASS_CLASS_DEGRADED,
    PASS_CLASS_JUDGED,
    check_coverage,
    coverage_arms,
    merge_recommendation,
    pass_class,
    tier2_provider_fault,
    ungraded_arms_infra_only,
    verdict_is_passing,
)

CRITERIA = ["c1 shipped", "c2 documented"]

PROVIDER_FAULT_SUMMARY = (
    f"{LLM_FAILURE_SUMMARY_PREFIX} HTTP Server Error 503 for url https://judge-lane/v1"
)


# ── fixtures / harness (mirrors TestAiEvalCoverageGate in test_pipeline.py) ─


@pytest.fixture
def pipeline(tmp_workdir: str, llm_client):
    from engine.pipeline import Pipeline

    config = {
        "pipeline": {
            "stages": [
                {
                    "id": "tier2",
                    "type": "ai_eval",
                    "on": ["pre-eval"],
                    "condition": "true",
                    "max_iterations": 2,
                }
            ]
        }
    }
    return Pipeline(config, tmp_workdir, llm=llm_client)


def _run_ai_eval(pipeline, criteria: list[str], verdict: object) -> dict:
    with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
        mock_eval.return_value.evaluate.return_value = verdict
        return pipeline.run({"id": "t1", "title": "x", "criteria": criteria}, trigger="pre-eval")


def _judge_result_like(workdir: str, criteria: list[str], result: dict):
    """A build_verdict_data-compatible stand-in around a live pipeline dict."""
    from engine.persist import build_verdict_data

    holder = type(
        "R",
        (),
        {
            "passed": result["passed"],
            "verdict": None,
            "tier1": None,
            "pipeline_result": result,
            "provenance": {},
            "summary": "Judge Result: t1",
        },
    )()
    task = type("T", (), {"id": "t1", "title": "x", "criteria": criteria})()
    return build_verdict_data(workdir, task, holder)


# ── gate primitives ──────────────────────────────────────────────────────────


class TestSummaryPrefixContract:
    """DF-CRIER-529: one canonical marker, shared by the gate and the CLI."""

    def test_gate_and_evaluator_export_the_same_marker(self) -> None:
        assert GATE_LLM_FAILURE_SUMMARY_PREFIX == LLM_FAILURE_SUMMARY_PREFIX

    def test_provider_fault_matches_the_marker(self) -> None:
        verdict = Verdict(verdict="INCOMPLETE", summary=PROVIDER_FAULT_SUMMARY)
        assert tier2_provider_fault(verdict) is True

    def test_clean_verdict_is_not_a_provider_fault(self) -> None:
        verdict = Verdict(verdict="COMPLETE", items=[], summary="done")
        assert tier2_provider_fault(verdict) is False


class TestCoverageArmsShape:
    def test_every_arm_has_a_machine_readable_status(self) -> None:
        criteria = ["c-pass", "c-fail", "c-ungraded", "c-not-verifiable"]
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[
                VerdictItem("c-pass", "PASS", "ok"),
                VerdictItem("c-fail", "FAIL", "miss"),
                VerdictItem("c-not-verifiable", "NOT_VERIFIABLE", "needs human"),
            ],
        )
        coverage = check_coverage(verdict, criteria)
        arms = coverage_arms(coverage, provider_fault=True)
        by_status = {}
        for arm in arms:
            assert set(arm) >= {"criterion", "status"}
            by_status[arm["criterion"]] = arm
        assert by_status["c-pass"]["status"] == ARM_STATUS_GRADED
        assert by_status["c-fail"]["status"] == ARM_STATUS_FAILED
        assert by_status["c-not-verifiable"]["status"] == ARM_STATUS_NOT_VERIFIABLE
        assert by_status["c-ungraded"]["status"] == ARM_STATUS_UNGRADED
        assert by_status["c-ungraded"]["cause"] == ARM_CAUSE_PROVIDER_FAULT

    def test_ungraded_arm_cause_without_a_fault_names_the_omission(self) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1 shipped", "PASS", "ok")],
            summary="done",
        )
        coverage = check_coverage(verdict, CRITERIA)
        arms = coverage_arms(coverage, provider_fault=False)
        matched = [arm for arm in arms if arm["criterion"] == "c1 shipped"]
        gap = [arm for arm in arms if arm["criterion"] == "c2 documented"]
        assert matched == [{"criterion": "c1 shipped", "status": ARM_STATUS_GRADED}]
        assert gap == [
            {
                "criterion": "c2 documented",
                "status": ARM_STATUS_UNGRADED,
                "cause": ARM_CAUSE_NOT_GRADED,
            }
        ]

    def test_infra_exception_requires_ungraded_and_no_miss(self) -> None:
        # fault + ungraded arm + every graded item PASS → relief applies
        fault_verdict = Verdict(verdict="INCOMPLETE", items=[], summary=PROVIDER_FAULT_SUMMARY)
        coverage = check_coverage(fault_verdict, CRITERIA)
        assert ungraded_arms_infra_only(fault_verdict, coverage, True) is True
        # same shape WITHOUT the fault marker → genuine gap, no relief
        assert ungraded_arms_infra_only(fault_verdict, coverage, False) is False
        # a graded miss (FAIL item) forces FAIL even with the marker
        missed = Verdict(
            verdict="INCOMPLETE",
            items=[VerdictItem("c1 shipped", "FAIL", "miss")],
            summary=PROVIDER_FAULT_SUMMARY,
        )
        missed_coverage = check_coverage(missed, CRITERIA)
        assert ungraded_arms_infra_only(missed, missed_coverage, True) is False
        # an ungraded arm with NO fault marker is not infra
        lazy = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1 shipped", "PASS", "ok")],
            summary="done",
        )
        lazy_coverage = check_coverage(lazy, CRITERIA)
        assert ungraded_arms_infra_only(lazy, lazy_coverage, False) is False

    def test_fully_graded_is_never_the_infra_exception(self) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                VerdictItem("c1 shipped", "PASS", "ok"),
                VerdictItem("c2 documented", "PASS", "ok"),
            ],
            summary=PROVIDER_FAULT_SUMMARY,
        )
        coverage = check_coverage(verdict, CRITERIA)
        assert coverage.complete is True
        assert ungraded_arms_infra_only(verdict, coverage, True) is False


# ── AC (a): infra-caused ungraded arm → overall non-FAIL, arm named ─────────


class TestInfraUngradedArmDoesNotForceFail:
    def test_all_pass_items_with_infra_ungraded_arm_pass_with_arms_named(
        self, pipeline, tmp_workdir: str
    ) -> None:
        # The reference verdict shape: every items[] entry PASS, one criterion
        # ungraded because the LLM provider could not be graded against.
        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1 shipped", "PASS", "ok")],
            summary=PROVIDER_FAULT_SUMMARY,
        )
        result = _run_ai_eval(pipeline, CRITERIA, verdict)

        assert result["passed"] is True
        stage = result["stages"]["tier2"]
        assert stage["passed"] is True
        data = stage["steps"][0]["data"]
        # the arm remains visible and named, machine-readably
        assert stage["ungraded_criteria"] == ["c2 documented"]
        assert "c2 documented" in stage["summary"] or "c2 documented" in stage["steps"][0]["output"]
        arms = data["coverage_arms"]
        by_criterion = {arm["criterion"]: arm for arm in arms}
        assert by_criterion["c1 shipped"]["status"] == ARM_STATUS_GRADED
        assert by_criterion["c2 documented"]["status"] == ARM_STATUS_UNGRADED
        assert by_criterion["c2 documented"]["cause"] == ARM_CAUSE_PROVIDER_FAULT

        # persisted verdict: arms ride the stage dict and the document top
        verdict_data = _judge_result_like(tmp_workdir, CRITERIA, result)
        assert verdict_data["passed"] is True
        assert verdict_data["coverage_arms"] == data["coverage_arms"]
        assert verdict_data["stages"]["tier2"]["coverage_arms"] == data["coverage_arms"]
        assert verdict_data["ungraded_criteria"] == ["c2 documented"]
        # classification changes, visibility does not: a partial judged pass
        assert verdict_data["pass_class"] == PASS_CLASS_DEGRADED
        # and the merge recommendation routes it to a human, never a quiet merge
        assert verdict_data["merge_recommendation"] == MERGE_RECOMMENDATION_REVIEW

    def test_dead_provider_empty_items_verdict_does_not_fail(
        self, pipeline, tmp_workdir: str
    ) -> None:
        # The pure infra run: the evaluator returned its LLM-failure INCOMPLETE
        # verdict — nothing was graded at all, and that is infrastructure.
        verdict = Verdict(verdict="INCOMPLETE", items=[], summary=PROVIDER_FAULT_SUMMARY)
        result = _run_ai_eval(pipeline, CRITERIA, verdict)

        assert result["passed"] is True
        data = result["stages"]["tier2"]["steps"][0]["data"]
        assert data["ungraded_criteria"] == CRITERIA
        assert all(arm["cause"] == ARM_CAUSE_PROVIDER_FAULT for arm in data["coverage_arms"])
        verdict_data = _judge_result_like(tmp_workdir, CRITERIA, result)
        assert verdict_data["pass_class"] == PASS_CLASS_DEGRADED


# ── AC (b): genuine grades still force FAIL ──────────────────────────────────


class TestGenuineCoverageFailureStillFails:
    def test_graded_failed_arm_forces_fail_even_with_a_provider_fault(
        self, pipeline, tmp_workdir: str
    ) -> None:
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[
                VerdictItem("c1 shipped", "PASS", "ok"),
                VerdictItem("c2 documented", "FAIL", "docs missing"),
            ],
            summary=PROVIDER_FAULT_SUMMARY,
        )
        result = _run_ai_eval(pipeline, CRITERIA, verdict)
        assert result["passed"] is False
        assert result["stages"]["tier2"]["passed"] is False
        verdict_data = _judge_result_like(tmp_workdir, CRITERIA, result)
        assert verdict_data["passed"] is False
        # the miss is named where grades live — the items table
        items = {item["criterion"]: item["status"] for item in verdict_data["items"]}
        assert items["c2 documented"] == "FAIL"
        # the grade exists, so the coverage gap machinery stays out of shape
        assert "ungraded_criteria" not in verdict_data
        assert "ungraded_criteria" not in verdict_data["stages"]["tier2"]

    def test_ungraded_gap_without_a_provider_fault_still_fails(
        self, pipeline, tmp_workdir: str
    ) -> None:
        # The judge simply never graded the criterion — no infra marker.
        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1 shipped", "PASS", "ok")],
            summary="done",
        )
        result = _run_ai_eval(pipeline, CRITERIA, verdict)

        assert result["passed"] is False
        assert (
            verdict_is_passing(
                Verdict(
                    verdict="COMPLETE",
                    items=[VerdictItem("c1 shipped", "PASS", "ok")],
                    summary="done",
                ),
                CRITERIA,
            )
            is False
        )
        data = result["stages"]["tier2"]["steps"][0]["data"]
        assert data["ungraded_criteria"] == ["c2 documented"]
        assert data["coverage_arms"] == [
            {"criterion": "c1 shipped", "status": ARM_STATUS_GRADED},
            {
                "criterion": "c2 documented",
                "status": ARM_STATUS_UNGRADED,
                "cause": ARM_CAUSE_NOT_GRADED,
            },
        ]


# ── AC (c): fully graded verdicts keep the historical serialized shape ──────


class TestFullyGradedVerdictsAreByteIdentical:
    def test_no_new_keys_on_a_fully_graded_pass(self, pipeline, tmp_workdir: str) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                VerdictItem("c1 shipped", "PASS", "ok"),
                VerdictItem("c2 documented", "PASS", "ok"),
            ],
            summary="done",
        )
        result = _run_ai_eval(pipeline, CRITERIA, verdict)

        assert result["passed"] is True
        stage = result["stages"]["tier2"]
        assert stage["passed"] is True
        # the pre-change stage surface never carried the new keys
        assert "coverage_arms" not in stage
        assert "coverage_arms" not in stage["steps"][0]["data"]
        verdict_data = _judge_result_like(tmp_workdir, CRITERIA, result)
        assert "coverage_arms" not in verdict_data
        assert "coverage_arms" not in verdict_data["stages"]["tier2"]
        assert "coverage_arms" not in verdict_data["stages"]["tier2"]["steps"][0]["data"]
        # and the pre-GR-196 commitment holds too
        assert "ungraded_criteria" not in verdict_data
        assert "ungraded_criteria" not in verdict_data["stages"]["tier2"]
        assert verdict_data["pass_class"] in (PASS_CLASS_JUDGED, PASS_CLASS_DEGRADED)

    def test_serialized_verdict_json_fully_graded_round_trips_cleanly(
        self, pipeline, tmp_workdir: str
    ) -> None:
        verdict = Verdict(
            verdict="COMPLETE",
            items=[
                VerdictItem("c1 shipped", "PASS", "ok"),
                VerdictItem("c2 documented", "PASS", "ok"),
            ],
            summary="done",
        )
        result = _run_ai_eval(pipeline, CRITERIA, verdict)
        verdict_data = _judge_result_like(tmp_workdir, CRITERIA, result)
        # serializable, and the round trip carries no new key at any level
        blob = json.dumps(verdict_data, sort_keys=True)
        restored = json.loads(blob)

        def _assert_absent(node: dict) -> None:
            assert "coverage_arms" not in node
            for value in node.values():
                if isinstance(value, dict):
                    _assert_absent(value)
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            _assert_absent(item)

        _assert_absent(restored)


# ── pass-class / merge gates over the new shape ──────────────────────────────


class TestPassClassScansUngradedArms:
    def test_record_with_ungraded_stage_arms_is_not_a_judged_pass(self) -> None:
        record = {
            "pass_class": PASS_CLASS_JUDGED,
            "items": [{"criterion": "c1 shipped", "status": "PASS"}],
            "stages": {
                "tier2": {
                    "passed": True,
                    "ungraded_criteria": ["c2 documented"],
                    "coverage_arms": [
                        {"criterion": "c1 shipped", "status": ARM_STATUS_GRADED},
                        {
                            "criterion": "c2 documented",
                            "status": ARM_STATUS_UNGRADED,
                            "cause": ARM_CAUSE_PROVIDER_FAULT,
                        },
                    ],
                }
            },
        }
        assert pass_class(record) == PASS_CLASS_DEGRADED

    def test_top_level_ungraded_criteria_degrade_the_class(self) -> None:
        record = {
            "items": [{"criterion": "c1 shipped", "status": "PASS"}],
            "ungraded_criteria": ["c2 documented"],
            "stages": {"tier2": {"passed": True}},
        }
        assert pass_class(record) == PASS_CLASS_DEGRADED

    def test_fully_graded_record_reads_judged_when_the_review_reported(self) -> None:
        record = {
            "items": [
                {"criterion": "c1 shipped", "status": "PASS"},
                {"criterion": "c2 documented", "status": "PASS"},
            ],
            "stages": {
                "tier2": {
                    "passed": True,
                    "steps": [
                        {
                            "id": "tier2",
                            "type": "ai_eval",
                            "data": {"verdict": "COMPLETE"},
                        }
                    ],
                }
            },
            "review": {"findings": [{"what": "minor"}]},
        }
        assert pass_class(record) == PASS_CLASS_JUDGED


class TestMergeRecommendationRoutesUngradedArms:
    def test_infra_ungraded_pass_recommends_review(self, pipeline) -> None:
        verdict = Verdict(verdict="INCOMPLETE", items=[], summary=PROVIDER_FAULT_SUMMARY)
        record = {
            "passed": True,
            "pass_class": PASS_CLASS_DEGRADED,
            "items": [],
            "ungraded_criteria": CRITERIA,
            "stages": {},
        }
        assert merge_recommendation(record, CRITERIA) == MERGE_RECOMMENDATION_REVIEW
        assert verdict is not None  # the fault marker is what set the class above
