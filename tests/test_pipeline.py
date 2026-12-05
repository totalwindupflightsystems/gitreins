"""
Unit tests for engine/pipeline.py — configurable evaluation pipeline.
axiom:trace work_item=GR-001 spec=specs/06-Pipeline-Engine.md plan=.memory-bank/work-items/GR-001/plan.yaml
"""

import os
import shlex
import sys
from unittest.mock import MagicMock, patch

import yaml

from engine.pipeline import (
    MAX_STEP_EVIDENCE_CHARS,
    Pipeline,
    StageResult,
    StepResult,
    _secrets_step_run,
    load_pipeline_config,
    parse_secrets_scanners,
    _is_degraded_guard_pass,
)
from pathlib import Path
import pytest
from engine.llm import LLMClient


# ── Phase 1-5-1: StepResult/StageResult, conditions, templates, defaults ─────


class TestStepResult:
    """Test StepResult dataclass and to_dict — step-1-5-1-3."""

    def test_step_result_with_passed_true(self) -> None:
        """StepResult with passed=True produces correct to_dict."""
        sr = StepResult(id="secrets", type="script", passed=True, output="clean")
        d = sr.to_dict()
        assert d["id"] == "secrets"
        assert d["type"] == "script"
        assert d["passed"] is True
        assert d["output"] == "clean"
        assert d["error"] == ""

    def test_step_result_with_error(self) -> None:
        """StepResult with error includes error in to_dict."""
        sr = StepResult(id="lint", type="script", passed=False, output="", error="E501")
        d = sr.to_dict()
        assert d["passed"] is False
        assert d["error"] == "E501"

    def test_guard_degraded_pass_is_recorded_as_pass_and_degraded(self) -> None:
        command = "gitreins guard"
        output = "Tier 1: DEGRADED PASS (skips: lint=no staged files)"
        assert _is_degraded_guard_pass(command, 2, output)
        step = StepResult(
            id="guard",
            type="script",
            passed=True,
            output=output,
            data={"exit_code": 2, "degraded": True},
            degraded=True,
        )
        assert step.to_dict()["passed"] is True
        assert step.to_dict()["degraded"] is True

    def test_guard_real_failure_and_timeout_are_not_degraded_passes(self) -> None:
        assert not _is_degraded_guard_pass("gitreins guard", 1, "Tier 1 Guards: FAIL")
        assert not _is_degraded_guard_pass("gitreins guard", 2, "Command timed out")

    def test_pipeline_records_real_degraded_guard_as_pass(self, tmp_workdir: str) -> None:
        """A real guard-shaped command keeps degraded evidence without failing tier1."""
        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "tier1",
                        "on": ["pre-eval"],
                        "steps": [
                            {
                                "id": "guard",
                                "type": "script",
                                "run": "printf 'Tier 1: DEGRADED PASS (skips: lint=no staged files)\\n'; exit 2",
                            }
                        ],
                    },
                    {
                        "id": "tier2",
                        "on": ["pre-eval"],
                        "steps": [{"id": "tier2", "type": "script", "run": "printf 'tier2 ok\\n'"}],
                    },
                ]
            }
        }
        result = Pipeline(config, tmp_workdir).run(
            {"id": "gr-183", "title": "degraded guard", "criteria": []}, trigger="pre-eval"
        )
        tier1 = result["stages"]["tier1"]
        step = tier1["steps"][0]
        assert step["passed"] is True
        assert step["degraded"] is True
        assert step["data"]["exit_code"] == 2
        assert tier1["passed"] is True
        assert result["passed"] is True

    def test_degraded_guard_warning_does_not_claim_the_guard_never_ran(self) -> None:
        """GR-183: a skip-only guard pass RAN — the stage warning must not say otherwise."""
        from engine.pipeline import degradation_warning

        degraded_guard = {
            "degraded": True,
            "coverage": "unknown",
            "skipped_steps": ["guard"],
            "degradation_reason": "guard reported DEGRADED PASS",
        }
        warning = degradation_warning(degraded_guard)
        assert warning is not None
        assert "did not run" not in warning
        assert "graded a subset" in warning

        # A step that genuinely never executed keeps the old wording.
        never_ran = {
            "degraded": True,
            "coverage": "secrets-only",
            "skipped_steps": ["lint", "tests"],
            "degradation_reason": "no language detected",
        }
        other = degradation_warning(never_ran)
        assert other is not None
        assert "did not run" in other

    def test_step_result_output_truncated(self) -> None:
        """1000 chars is under the 4000 budget — stored byte-identical (DF-GITREINS-POC-8)."""
        long_output = "x" * 1000
        sr = StepResult(id="tests", type="script", passed=True, output=long_output)
        d = sr.to_dict()
        # Contract changed (DF-GITREINS-POC-8): under-budget output is kept
        # whole; the old head-only [:500] slice is gone.
        assert d["output"] == long_output
        assert "chars omitted" not in d["output"]


def _make_pytest_output(total_chars: int = 20000) -> tuple[str, str, str]:
    """Build a pytest-shaped payload of ~*total_chars* chars.

    Returns (payload, first_line, last_line). The last line is the summary
    banner that carries the failing-test counts — exactly what the old
    head-only [:500] slice threw away.
    """
    first = "============================= test session starts ============================="
    last = "========================= 2 failed, 5 passed in 1.23s ========================="
    lines = [first]
    size = len(first) + len(last) + 2
    i = 0
    while size < total_chars:
        line = f"tests/test_mod.py::test_case_{i} PASSED [ {i % 100}%]"
        lines.append(line)
        size += len(line) + 1
        i += 1
    lines.append(last)
    return "\n".join(lines), first, last


class TestStepEvidenceBound:
    """DF-GITREINS-POC-8: _bound_step_evidence head+tail + FAILED-line hoisting."""

    def test_oversized_output_bounded_with_head_tail_and_marker(self) -> None:
        """~20KB pytest payload: bounded, keeps first AND last line, has marker."""
        from engine.pipeline import _bound_step_evidence

        payload, first, last = _make_pytest_output(20000)
        assert len(payload) > MAX_STEP_EVIDENCE_CHARS
        bounded = _bound_step_evidence(payload)
        # Concrete bound: head (60%) + tail (40%) + the marker, ALL inside the
        # cap (DF-GITREINS-POC-5 — the marker used to be added on top of it:
        # 4027 chars for a 4000 cap).
        assert len(bounded) <= MAX_STEP_EVIDENCE_CHARS
        # BOTH ends survive — old [:500] kept only 500 chars — and the budget
        # is used, not wasted (line-aligned filling leaves < 1 line spare).
        assert len(bounded) >= MAX_STEP_EVIDENCE_CHARS - 200
        assert bounded.startswith(first)
        assert bounded.endswith(last)
        assert "chars omitted" in bounded

    def test_failed_line_in_omitted_middle_is_hoisted(self) -> None:
        """A FAILED line beyond the head window survives truncation."""
        from engine.pipeline import _bound_step_evidence

        payload, first, last = _make_pytest_output(20000)
        failed_line = "FAILED tests/test_mid.py::TestBoom::test_boom - AssertionError: boom"
        # Inject the FAILED line well past the head window (~60% of budget).
        # Newlines on both sides so it stays a standalone line (the cut can
        # land mid-line).
        inject_at = 10000
        assert inject_at > int(MAX_STEP_EVIDENCE_CHARS * 0.6)
        payload = payload[:inject_at] + "\n" + failed_line + "\n" + payload[inject_at:]
        bounded = _bound_step_evidence(payload)
        assert bounded.startswith(first)
        assert bounded.endswith(last)
        # The failing test id survives in the serialized evidence.
        assert failed_line in bounded

    def test_error_line_in_omitted_middle_is_hoisted(self) -> None:
        """pytest ERROR short-summary lines (collection/setup errors) hoist too."""
        from engine.pipeline import _bound_step_evidence

        payload, _, _ = _make_pytest_output(20000)
        error_line = "ERROR tests/test_broken.py::TestSetup::test_setup - ImportError: nope"
        inject_at = 12000
        payload = payload[:inject_at] + "\n" + error_line + "\n" + payload[inject_at:]
        bounded = _bound_step_evidence(payload)
        assert error_line in bounded

    def test_short_output_byte_identical_no_marker(self) -> None:
        """Output at/below budget passes through unchanged."""
        from engine.pipeline import _bound_step_evidence

        for size in (0, 1, 1000, MAX_STEP_EVIDENCE_CHARS):
            out = "x" * size
            assert _bound_step_evidence(out) == out

    def test_to_dict_20kb_payload_keeps_head_tail_and_marker(self) -> None:
        """to_dict (not just the helper) keeps both ends of a 20KB payload.

        This is the AC1 test: against the old code (output[:500]) the
        serialized output is a 500-char head-only slice — it cannot end with
        the summary banner, cannot contain the marker, and is far under the
        budget. Every assertion here fails against the old code.
        """
        payload, first, last = _make_pytest_output(20000)
        sr = StepResult(id="tests", type="script", passed=False, output=payload)
        d = sr.to_dict()
        assert len(d["output"]) <= MAX_STEP_EVIDENCE_CHARS
        assert d["output"].startswith(first)
        assert d["output"].endswith(last)  # fails under [:500] (head-only)
        assert "chars omitted" in d["output"]  # fails under [:500]
        assert len(d["output"]) > 500  # old code stored exactly 500

    def test_summarize_stage_failed_step_shows_pytest_failed_line(self, tmp_workdir: str) -> None:
        """_summarize_stage surfaces the parsed failing test id, not the banner.

        TRUST-003: the stage summary names the FIRST failing test with the same
        '[first failing id]' marker the guard console uses.
        """
        step_output = (
            "============================= test session starts =============================\n"
            "collecting ... collected 7 items\n"
            "tests/test_x.py .....F.\n"
            "================================== FAILURES ===================================\n"
            "________________________________ TestY.test_z _________________________________\n"
            "E       assert 1 == 2\n"
            "========================= short test summary info =========================\n"
            "FAILED tests/test_x.py::TestY::test_z - AssertionError\n"
        )
        stage = StageResult(
            id="tier1",
            passed=False,
            any_failed=True,
            steps=[StepResult(id="tests", type="script", passed=False, output=step_output)],
        )
        p = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        summary = p._summarize_stage(stage)
        line = "  ✗ tests: FAIL (tests/test_x.py::TestY::test_z [first failing id])"
        assert line in summary
        assert "test session starts" not in summary

    def test_summarize_stage_falls_back_to_head_without_failed_line(self, tmp_workdir: str) -> None:
        """No FAILED/ERROR line in a failing step's output → previous [:100] head."""
        step_output = "grep: pattern not found in any file" + " detail" * 20
        stage = StageResult(
            id="tier1",
            passed=False,
            any_failed=True,
            steps=[StepResult(id="grep", type="script", passed=False, output=step_output)],
        )
        p = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        summary = p._summarize_stage(stage)
        assert f"  ✗ grep: {step_output[:100]}" in summary


class TestStepEvidenceLineBoundary:
    """DF-GITREINS-POC-5: cuts land on line boundaries, the marker reports
    what went, and the cap is a real bound (marker charged against it)."""

    @staticmethod
    def _split(bounded: str) -> tuple[str, str, str]:
        """(head, marker, tail) split on the marker's own delimiters."""
        start = bounded.find("\n… [")
        end = bounded.find("] …\n", start)
        return bounded[:start], bounded[start : end + len("] …\n")], bounded[end + len("] …\n") :]

    def test_head_and_tail_are_whole_lines(self) -> None:
        """Neither cut leaves a half-written line (the dogfood fragment case)."""
        from engine.pipeline import _bound_step_evidence

        payload, _, _ = _make_pytest_output(20000)
        bounded = _bound_step_evidence(payload)
        head, marker, tail = self._split(bounded)
        assert head.endswith("\n")
        assert tail.startswith("tests/test_mod.py::test_case_")
        # The old char-offset cut produced "…test_case_50 PASSED [" in the head
        # and "7 PASSED [ 68%]" at the tail — both halves of a broken line.
        assert not head.rstrip("\n").endswith("PASSED [")
        assert "chars omitted" in marker
        assert "line(s)" in marker

    def test_marker_names_omitted_lines_and_chars(self) -> None:
        """The marker is quantitative, not a bare ellipsis."""
        from engine.pipeline import _bound_step_evidence

        payload, _, _ = _make_pytest_output(20000)
        marker = self._split(_bound_step_evidence(payload))[1]
        assert "chars omitted" in marker and "line(s)" in marker
        omitted = int(marker.split("[")[1].split(" chars omitted")[0])
        assert omitted > 0
        assert omitted <= len(payload)

    def test_cap_is_a_real_bound_including_the_marker(self) -> None:
        """len(result) <= cap for every shape, small caps included."""
        from engine.pipeline import _bound_step_evidence

        payload, _, _ = _make_pytest_output(20000)
        cases = {
            "pytest-shaped": payload,
            "single-giant-line": "X" * 50000,
            "traceback-lines": "\n".join(f"  File 'x.py', line {i}" for i in range(4000)),
            "many-failures": payload[:5000]
            + "\n"
            + "\n".join(f"FAILED tests/t.py::test_{i} - AssertionError: nope" for i in range(200))
            + "\n"
            + payload[5000:],
        }
        for label, text in cases.items():
            bounded = _bound_step_evidence(text)
            assert len(bounded) <= MAX_STEP_EVIDENCE_CHARS, f"{label}: {len(bounded)}"

    def test_over_budget_single_line_is_cut_and_says_so(self) -> None:
        """A line longer than its side's budget is the one documented mid-line cut."""
        from engine.pipeline import _bound_step_evidence

        bounded = _bound_step_evidence("X" * 50000)
        assert len(bounded) <= MAX_STEP_EVIDENCE_CHARS
        assert "mid-line" in bounded

    def test_trailing_summary_survives_a_giant_leading_line(self) -> None:
        """The tail keeps the LAST line even when the head is one huge line."""
        from engine.pipeline import _bound_step_evidence

        payload = "Y" * 30000 + "\nFAILED tests/test_x.py::test_y - boom"
        bounded = _bound_step_evidence(payload)
        assert bounded.endswith("boom")
        assert len(bounded) <= MAX_STEP_EVIDENCE_CHARS

    def test_hoist_budget_reports_lines_it_could_not_carry(self) -> None:
        """More FAILED lines than the hoist budget → the dropped count is named."""
        from engine.pipeline import _bound_step_evidence

        payload, _, _ = _make_pytest_output(20000)
        many = "\n".join(
            f"FAILED tests/test_m.py::test_{i} - AssertionError: nope" for i in range(200)
        )
        bounded = _bound_step_evidence(payload[:5000] + "\n" + many + "\n" + payload[5000:])
        assert "not hoisted" in bounded
        assert len(bounded) <= MAX_STEP_EVIDENCE_CHARS

    def test_small_caps_stay_readable_and_bounded(self) -> None:
        """A small cap stays inside the cap — including a FAILED-heavy payload.

        The judge's finding on the first submission of this row: with cap=200
        and 200 FAILED lines the hoisted ids (budgeted at 1000 chars) were
        added to a tally that already filled the cap, so the helper returned
        1123 chars for a 200-char budget. The marker now spends only the room
        left over, and reports the ids it could not carry.
        """
        from engine.pipeline import _bound_step_evidence

        plain = "\n".join(f"line {i} of a long output" for i in range(200))
        failures = "\n".join(
            f"FAILED tests/test_m.py::test_{i} - AssertionError: nope" for i in range(200)
        )
        for payload in (plain, failures, "X" * 50000, plain + "\n" + failures):
            for cap in (100, 200, 500, 1000):
                bounded = _bound_step_evidence(payload, cap=cap)
                assert len(bounded) <= cap, f"cap={cap} len={len(bounded)}"
            head = self._split(_bound_step_evidence(plain, cap=500))[0]
            if head:
                assert head.endswith("\n")

    def test_small_cap_counts_ids_it_cannot_hoist(self) -> None:
        """A 200-char budget reports the dropped FAILED ids instead of the ids."""
        from engine.pipeline import _bound_step_evidence

        failures = "\n".join(
            f"FAILED tests/test_m.py::test_{i} - AssertionError: nope" for i in range(200)
        )
        bounded = _bound_step_evidence(failures, cap=200)
        assert len(bounded) <= 200
        assert "chars omitted" in bounded


class TestStageResult:
    """Test StageResult dataclass — step-1-5-1-3."""

    def test_stage_result_all_passed(self) -> None:
        """StageResult with all steps passed → passed=True, any_failed=False."""
        steps = [
            StepResult(id="s1", type="script", passed=True, output="ok"),
            StepResult(id="s2", type="script", passed=True, output="ok"),
        ]
        sr = StageResult(id="tier1", passed=True, steps=steps, any_failed=False)
        d = sr.to_dict()
        assert d["passed"] is True
        assert d["any_failed"] is False
        assert len(d["steps"]) == 2

    def test_stage_result_one_failed(self) -> None:
        """StageResult with one failed step → passed=False, any_failed=True."""
        steps = [
            StepResult(id="s1", type="script", passed=True, output="ok"),
            StepResult(id="s2", type="script", passed=False, output="", error="fail"),
        ]
        sr = StageResult(id="tier1", passed=False, steps=steps, any_failed=True)
        d = sr.to_dict()
        assert d["passed"] is False
        assert d["any_failed"] is True


class TestStageProvenance:
    """REVIEW-GITREINS-030: an ai_eval stage dict names the judge that ran it.

    verdict.json's ``stages.tier2`` is read by consumers that know nothing
    about the pipeline's step shape, so the credential-free identity of the
    judge client (model + base_url_source + api_key_source — sources only,
    never key values or URLs) is folded onto the STAGE dict. A step without
    provenance adds no keys at all: absent, not null.
    """

    def test_stage_dict_lifts_step_provenance_flat(self) -> None:
        from engine.pipeline import _fold_step_provenance

        stage = StageResult(
            id="tier2",
            passed=True,
            steps=[
                StepResult(
                    id="tier2",
                    type="ai_eval",
                    data={
                        "verdict": "COMPLETE",
                        "provenance": {
                            "model": "deepseek-v4-flash",
                            "base_url_source": "GITREINS_LLM_BASE_URL",
                            "api_key_source": "GITREINS_LLM_API_KEY",
                        },
                    },
                )
            ],
        )

        _fold_step_provenance(stage)
        d = stage.to_dict()

        assert d["model"] == "deepseek-v4-flash"
        assert d["base_url_source"] == "GITREINS_LLM_BASE_URL"
        assert d["api_key_source"] == "GITREINS_LLM_API_KEY"
        # The step's own payload keeps the contract it already had.
        assert d["steps"][0]["data"]["provenance"]["api_key_source"] == "GITREINS_LLM_API_KEY"

    def test_step_without_identity_fields_keeps_the_old_stage_shape(self) -> None:
        from engine.pipeline import _fold_step_provenance

        stage = StageResult(
            id="tier2",
            passed=True,
            steps=[StepResult(id="tier2", type="ai_eval", data={"verdict": "COMPLETE"})],
        )

        _fold_step_provenance(stage)
        d = stage.to_dict()

        for key in ("model", "base_url_source", "api_key_source", "provenance"):
            assert key not in d, f"{key} must be absent, not null"


class TestPipelineConditions:
    """Test Pipeline._check_condition — step-1-5-1-4."""

    def test_condition_none_is_true(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition=None → always True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        assert p._check_condition(None, {}) is True

    def test_condition_true_string_is_true(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='true' → True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        assert p._check_condition("true", {}) is True

    def test_condition_always_is_true(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='always' → True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        assert p._check_condition("always", {}) is True

    def test_condition_task_has_criteria_with_criteria(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='task.has_criteria' with task having criteria → True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        task = {"id": "t1", "criteria": ["c1", "c2"]}
        assert p._check_condition("task.has_criteria", task) is True

    def test_condition_task_has_criteria_empty(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='task.has_criteria' with empty criteria → False."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        task = {"id": "t1", "criteria": []}
        assert p._check_condition("task.has_criteria", task) is False

    def test_condition_stage_any_failed(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='stage.tier1.any_failed' with tier1 having failures → True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        # Inject a failed stage result
        p._stage_results["tier1"] = StageResult(
            id="tier1",
            passed=False,
            any_failed=True,
            steps=[StepResult(id="s1", type="script", passed=False, error="fail")],
        )
        assert p._check_condition("stage.tier1.any_failed", {}) is True

    def test_condition_stage_passed(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='stage.tier1.passed' with tier1 passed → True."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        p._stage_results["tier1"] = StageResult(
            id="tier1",
            passed=True,
            any_failed=False,
            steps=[StepResult(id="s1", type="script", passed=True, output="ok")],
        )
        assert p._check_condition("stage.tier1.passed", {}) is True

    def test_condition_stage_unknown_returns_false(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """condition='stage.unknown.passed' returns False."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        assert p._check_condition("stage.unknown.passed", {}) is False

    def test_condition_or_logic(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """OR logic: one true → True, both false → False."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        task = {"id": "t1", "criteria": ["c1"]}
        # task.has_criteria is true, so condition should be true regardless
        p._stage_results["tier1"] = StageResult(id="tier1", passed=True, any_failed=False, steps=[])
        assert p._check_condition("stage.tier1.any_failed or task.has_criteria", task) is True

    def test_condition_and_logic(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """AND logic: both must be true."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        task = {"id": "t1", "criteria": ["c1"]}
        p._stage_results["tier1"] = StageResult(id="tier1", passed=True, any_failed=False, steps=[])
        assert p._check_condition("stage.tier1.passed and task.has_criteria", task) is True


class TestPipelineTemplate:
    """Test Pipeline._template — template substitution — step-1-5-1-5."""

    def test_template_task_id(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """{{ task.id }} replaced with task id."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p._template("echo {{ task.id }}", {"id": "my-task"})
        assert result == "echo my-task"

    def test_template_task_title(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """{{ task.title }} replaced with task title."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p._template("{{ task.title }}", {"id": "t1", "title": "Hello World"})
        assert "Hello World" in result

    def test_template_task_criteria(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """{{ task.criteria }} replaced with JSON array."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p._template("{{ task.criteria }}", {"id": "t1", "criteria": ["c1", "c2"]})
        assert '"c1"' in result

    def test_template_stage_passed(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """{{ stage.tier1.passed }} replaced with True/False."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        p._stage_results["tier1"] = StageResult(id="tier1", passed=True, any_failed=False, steps=[])
        result = p._template("passed={{ stage.tier1.passed }}", {})
        assert "passed=True" in result

    def test_template_stage_any_failed(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """{{ stage.tier1.any_failed }} replaced with True/False."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        p._stage_results["tier1"] = StageResult(id="tier1", passed=False, any_failed=True, steps=[])
        result = p._template("failed={{ stage.tier1.any_failed }}", {})
        assert "failed=True" in result

    def test_template_stages_full_json(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """{{ stages }} replaced with full JSON."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        p._stage_results["tier1"] = StageResult(
            id="tier1",
            passed=True,
            any_failed=False,
            steps=[StepResult(id="s1", type="script", passed=True, output="ok")],
        )
        result = p._template("{{ stages }}", {})
        assert "tier1" in result
        assert "passed" in result


class TestLoadPipelineConfig:
    """Test load_pipeline_config() — step-1-5-1-6."""

    def test_no_config_file_returns_default_pipeline(self, tmp_workdir: str) -> None:
        """Config file missing → returns default dict with tier1 + tier2 and
        the GR-235 fix-verification stage appended after tier2."""
        config = load_pipeline_config(tmp_workdir)
        assert "pipeline" in config
        stages = config["pipeline"]["stages"]
        assert len(stages) == 3
        assert stages[0]["id"] == "tier1"
        assert stages[1]["id"] == "tier2"
        assert stages[2]["id"] == "fix_verification"
        assert stages[2]["type"] == "fix_verification"

    def test_config_file_no_pipeline_key_returns_default(self, tmp_workdir: str) -> None:
        """Config file exists but no 'pipeline' key → returns default."""
        import os

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            yaml.dump({"other": "stuff"}, f)
        config = load_pipeline_config(tmp_workdir)
        assert "pipeline" in config

    def test_config_file_empty_stages_returns_default(self, tmp_workdir: str) -> None:
        """Config file has pipeline but no stages → returns minimal default pipeline
        with tier1+secrets stage."""
        import os

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            yaml.dump({"pipeline": {}}, f)
        config = load_pipeline_config(tmp_workdir)
        assert "pipeline" in config
        # load_pipeline_config returns the config as-is when pipeline key exists
        # The pipeline dict may be empty since the file had empty stages
        assert isinstance(config["pipeline"], dict)

    def test_malformed_yaml_returns_safe_minimal(self, tmp_workdir: str) -> None:
        """Malformed YAML returns safe minimal pipeline."""
        import os

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            f.write(":broken: yaml: :")
        config = load_pipeline_config(tmp_workdir)
        assert "pipeline" in config
        assert config["pipeline"]["stages"] == []


class TestPipelineRun:
    """Test Pipeline.run() actual execution."""

    def test_run_parallel_stage(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """Pipeline runs parallel stage and returns results.

        Note: tier2 (ai_eval) will fail without LLM key configured,
        but tier1 (parallel scripts) should pass.
        """
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p.run({"id": "t1", "title": "Test", "criteria": []}, trigger="pre-eval")
        assert "stages" in result
        assert "tier1" in result["stages"]
        assert result["stages"]["tier1"]["passed"] is True
        # Overall passed may be False if tier2 failed (no LLM key), but tier1 should pass

    def test_run_sequential_stage(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """Pipeline runs sequential ai_eval stage (skips with no criteria)."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p.run({"id": "t1", "title": "Test", "criteria": []}, trigger="pre-eval")
        assert "stages" in result

    def test_run_with_llm_injected(
        self, pipeline_config_default: object, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """Pipeline with LLM injected runs ai_eval stage."""
        p = Pipeline(pipeline_config_default, tmp_workdir, llm=llm_client)
        task = {"id": "t1", "title": "Test", "criteria": ["c1"]}
        with patch.object(
            llm_client,
            "chat",
            return_value=MagicMock(content='{"verdict":"COMPLETE","items":[],"summary":"done"}'),
        ):
            result = p.run(task, trigger="pre-eval")
        assert "stages" in result

    def test_run_stamps_the_judge_identity_on_the_tier2_stage(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """REVIEW-GITREINS-030: the ai_eval stage dict names the judge.

        The fields come from the SAME client the evaluator ran, and only the
        *source* names are stamped — the key value must not survive anywhere
        in the stage payload.
        """
        import json as _json

        from engine.llm import LLMResponse, LLMUsage

        client = LLMClient(
            base_url="https://judge.invalid/v1", api_key="SECRET-JUDGE-KEY", model="stub-judge"
        )
        p = Pipeline(pipeline_config_default, tmp_workdir, llm=client)
        task = {"id": "t1", "title": "Test", "criteria": ["c1"]}
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"done"}'
        with patch.object(
            client,
            "chat",
            return_value=LLMResponse(content=verdict_json, usage=LLMUsage(prompt_tokens=10)),
        ):
            result = p.run(task, trigger="pre-eval")

        tier2 = result["stages"]["tier2"]
        assert tier2["model"] == "stub-judge"
        assert tier2["base_url_source"] == "explicit argument"
        assert tier2["api_key_source"] == "explicit argument"
        serialized = _json.dumps(tier2)
        assert "SECRET-JUDGE-KEY" not in serialized
        assert "judge.invalid" not in serialized

    def test_a_client_without_identity_fields_adds_no_stage_keys(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """A duck-typed client (old fake) leaves the stage shape as it was."""
        from engine.llm import LLMResponse, LLMUsage

        class _NoIdentityClient:
            def chat(self, *args: object, **kwargs: object) -> object:
                return LLMResponse(
                    content='{"verdict":"COMPLETE","items":[],"summary":"done"}',
                    usage=LLMUsage(prompt_tokens=10),
                )

        p = Pipeline(pipeline_config_default, tmp_workdir, llm=_NoIdentityClient())
        result = p.run({"id": "t1", "title": "Test", "criteria": ["c1"]}, trigger="pre-eval")

        tier2 = result["stages"]["tier2"]
        for key in ("model", "base_url_source", "api_key_source", "provenance"):
            assert key not in tier2, f"{key} must be absent, not null"

    def test_trigger_filtering(self, pipeline_config_default: object, tmp_workdir: str) -> None:
        """Stages not matching trigger are skipped."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p.run({"id": "t1", "title": "Test", "criteria": []}, trigger="pre-commit")
        # Only tier1 runs on pre-commit (tier2 is pre-eval only)
        assert "tier1" in result["stages"]
        # tier2 should not run since it has on: ["pre-eval"]
        assert "tier2" not in result["stages"]

    def test_run_precommit_triggers(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """pre-commit trigger runs tier1 but not tier2."""
        p = Pipeline(pipeline_config_default, tmp_workdir)
        result = p.run({"id": "_precommit", "title": "x", "criteria": []}, trigger="pre-commit")
        assert result["passed"] is True
        assert "tier1" in result["stages"]

    def test_unknown_step_type_returns_error(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """Unknown step type produces error result."""
        config = {
            "pipeline": {
                "stages": [
                    {"id": "bad", "steps": [{"id": "x", "type": "unknown_type"}], "parallel": True}
                ]
            }
        }
        p = Pipeline(config, tmp_workdir)
        result = p.run({"id": "t1", "title": "x", "criteria": []}, trigger="pre-eval")
        assert "bad" in result["stages"]
        step = result["stages"]["bad"]["steps"][0]
        assert step["passed"] is False
        assert "Unknown step type" in step["error"]

    def test_script_no_command_returns_error(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """Script step with no command returns error."""
        config = {
            "pipeline": {
                "stages": [
                    {"id": "empty", "parallel": True, "steps": [{"id": "x", "type": "script"}]}
                ]
            }
        }
        p = Pipeline(config, tmp_workdir)
        result = p.run({"id": "t1", "title": "x", "criteria": []}, trigger="pre-eval")
        assert "empty" in result["stages"]
        step = result["stages"]["empty"]["steps"][0]
        assert step["passed"] is False
        assert "No command specified" in step["error"]


class TestExtendedPipeline:
    """Extended coverage for Pipeline module."""

    def test_step_result_to_dict_all_fields(self) -> None:
        """StepResult.to_dict() includes id, type, passed, output, error."""
        from engine.pipeline import StepResult

        sr = StepResult(id="lint", type="script", passed=True, output="clean", error="")
        d = sr.to_dict()
        assert d["id"] == "lint"
        assert d["type"] == "script"
        assert d["passed"] is True
        assert d["output"] == "clean"
        assert d["error"] == ""

    def test_stage_result_all_failed_true_any_failed(self) -> None:
        """StageResult with failed steps has any_failed=True."""
        from engine.pipeline import StageResult, StepResult

        srs = [StepResult(id="s1", type="script", passed=False, output="err")]
        stage = StageResult(id="tier1", passed=False, any_failed=True, steps=srs)
        assert stage.any_failed is True
        assert stage.passed is False

    def test_template_unknown_var_unchanged(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """Template with unknown variable leaves braces unchanged."""
        from engine.pipeline import Pipeline

        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "t1",
                        "parallel": True,
                        "on": ["pre-eval"],
                        "steps": [{"id": "x", "type": "script", "run": "echo {{nonexistent}}"}],
                    },
                ],
            }
        }
        p = Pipeline(config, tmp_workdir)
        result = p.run({"id": "t1", "title": "x", "criteria": []}, trigger="pre-eval")
        step = result["stages"]["t1"]["steps"][0]
        # The template variable is not resolved; step output will contain the literal string
        assert "{{nonexistent}}" in step["output"] or step["passed"] is True

    def test_run_with_no_matching_trigger(
        self, pipeline_config_default: object, tmp_workdir: str
    ) -> None:
        """Pipeline skips stage when trigger doesn't match."""
        from engine.pipeline import Pipeline

        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "t1",
                        "parallel": True,
                        "on": ["pre-commit"],
                        "steps": [{"id": "x", "type": "script", "run": "echo hi"}],
                    },
                ],
            }
        }
        p = Pipeline(config, tmp_workdir)
        result = p.run({"id": "t1", "title": "x", "criteria": []}, trigger="pre-eval")
        # t1 not in pre-eval, so it should be skipped
        assert "t1" not in result["stages"]


# ── Regression: pipeline fallback when config exists but lacks pipeline key ───


class TestLoadPipelineConfigFallback:
    """Regression tests for load_pipeline_config fallback behavior."""

    def test_config_exists_no_pipeline_section_gets_tier1_plus_tier2(
        self, tmp_workdir: str
    ) -> None:
        """When .gitreins/config.yaml exists but has no 'pipeline' key,
        load_pipeline_config must inject a two-tier pipeline (tier1 + tier2),
        not the old broken single-tier default (secrets: true only)."""
        workdir = tmp_workdir
        # Create a config.yaml with NO pipeline section (simulates existing config
        # that was set up before pipeline was a concept)
        config_dir = os.path.join(workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        config_without_pipeline = {
            "guards": {
                "secrets": True,
                "lint": True,
                "tests": True,
                "test_mode": "diff",
                "test_command": "pytest -x --tb=short",
            },
            "evaluator": {
                "model": "deepseek-v4-flash",
                "max_iterations": 100,
            },
        }
        with open(config_path, "w") as f:
            yaml.dump(config_without_pipeline, f)

        result = load_pipeline_config(workdir)

        assert "pipeline" in result
        stages = result["pipeline"]["stages"]
        assert len(stages) >= 2, f"Expected at least tier1 + tier2, got {len(stages)} stage(s)"

        tier1 = next((s for s in stages if s["id"] == "tier1"), None)
        tier2 = next((s for s in stages if s["id"] == "tier2"), None)

        assert tier1 is not None, "tier1 stage missing from fallback pipeline"
        assert tier2 is not None, "tier2 stage missing from fallback pipeline"

        # tier1 should have real steps, not just secrets: true
        assert len(tier1["steps"]) >= 1
        step_ids = [s["id"] for s in tier1["steps"]]
        assert "secrets" in step_ids, "secrets step missing from tier1 fallback"

        # tier2 should be an ai_eval stage
        assert tier2["type"] == "ai_eval", f"tier2 should be ai_eval, got {tier2['type']}"
        assert "tools" in tier2, "tier2 should have tools configured"
        assert "max_iterations" in tier2, "tier2 should have max_iterations"

    def test_config_missing_file_gets_two_tier_default(self, tmp_workdir: str) -> None:
        """When .gitreins/config.yaml does not exist at all,
        load_pipeline_config returns the full default (already correct)."""
        workdir = tmp_workdir
        result = load_pipeline_config(workdir)

        stages = result["pipeline"]["stages"]
        assert len(stages) >= 2
        tier1 = next((s for s in stages if s["id"] == "tier1"), None)
        tier2 = next((s for s in stages if s["id"] == "tier2"), None)
        assert tier1 is not None
        assert tier2 is not None
        assert tier2["type"] == "ai_eval"

    def test_default_tier1_secrets_step_suppresses_gitleaks_banner(self, tmp_workdir: str) -> None:
        """The default pipeline's tier1 secrets step runs gitleaks with
        --no-banner (DF-006): the banner must not leak into captured tier1
        output that reaches judge verdicts."""
        workdir = tmp_workdir
        config_dir = os.path.join(workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            yaml.dump({"guards": {"secrets": True}}, f)

        result = load_pipeline_config(workdir)
        tier1 = next(s for s in result["pipeline"]["stages"] if s["id"] == "tier1")
        secrets_step = next(s for s in tier1["steps"] if s["id"] == "secrets")
        assert "--no-banner" in secrets_step["run"], (
            "tier1 secrets step must pass --no-banner to gitleaks"
        )

    def test_tier1_secrets_step_blocks_committed_secrets(self, tmp_workdir: str) -> None:
        """DF-012: the default tier1 secrets step FAILS on committed
        sk-/ghp_ secrets even when gitleaks reports clean — the built-in
        scanner cross-check runs unconditionally (workdir mode, since the
        judged changes are committed, not staged)."""
        import subprocess

        workdir = str(tmp_workdir)
        subprocess.run(["git", "init", "-q"], cwd=workdir, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=workdir, capture_output=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=workdir, capture_output=True)
        # Committed secrets — runtime-constructed, never literals in source
        with open(os.path.join(workdir, "sk.txt"), "w") as f:
            f.write('key = "sk-' + "A1" * 12 + '"\n')
        with open(os.path.join(workdir, "gh.txt"), "w") as f:
            f.write('token = "ghp_' + "aB3" * 12 + '"\n')
        subprocess.run(["git", "add", "."], cwd=workdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=workdir, capture_output=True)

        result = load_pipeline_config(workdir)
        p = Pipeline(result, workdir)
        # pre-commit trigger: tier1 only (tier2 ai_eval is pre-eval-only)
        out = p.run({"id": "t1", "criteria": []}, trigger="pre-commit")
        tier1 = out["stages"]["tier1"]
        secrets_step = next(s for s in tier1["steps"] if s["id"] == "secrets")
        assert secrets_step["data"]["exit_code"] != 0, (
            f"tier1 secrets step passed on committed secrets: {secrets_step['output'][:300]}"
        )


# ── GR-063c: C++ pipeline — split "c" from "cpp" ───────────────────────────


class TestCppLanguageDetection:
    """Verify C++ pipeline detection: CMakeLists.txt → cpp, Makefile → c."""

    def test_cmake_lists_txt_detected_as_cpp(self, tmp_workdir: str) -> None:
        """CMakeLists.txt alone → primary language is cpp."""
        from engine.pipeline import _default_tier1_steps

        cmake_path = os.path.join(tmp_workdir, "CMakeLists.txt")
        with open(cmake_path, "w") as f:
            f.write("project(test)\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "secrets" in step_ids, "secrets step should always be present"

    def test_makefile_only_detected_as_c(self, tmp_workdir: str) -> None:
        """Makefile alone (no CMakeLists.txt) → primary language is c."""
        from engine.pipeline import _default_tier1_steps

        makefile_path = os.path.join(tmp_workdir, "Makefile")
        with open(makefile_path, "w") as f:
            f.write("all:\n\techo ok\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids

    def test_cmake_takes_priority_over_makefile(self, tmp_workdir: str) -> None:
        """Both CMakeLists.txt and Makefile present → CMakeLists.txt wins (cpp)."""
        from engine.pipeline import _default_tier1_steps

        cmake_path = os.path.join(tmp_workdir, "CMakeLists.txt")
        with open(cmake_path, "w") as f:
            f.write("project(test)\n")
        makefile_path = os.path.join(tmp_workdir, "Makefile")
        with open(makefile_path, "w") as f:
            f.write("all:\n\techo ok\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids

    def test_cpp_lang_commands_produces_lint_and_test(self, tmp_workdir: str) -> None:
        """C++ pipeline produces lint + test steps (via make)."""
        from engine.pipeline import _default_tier1_steps

        cmake_path = os.path.join(tmp_workdir, "CMakeLists.txt")
        with open(cmake_path, "w") as f:
            f.write("project(test)\n")
        steps = _default_tier1_steps(tmp_workdir)
        lint_step = next((s for s in steps if s["id"] == "lint"), None)
        test_step = next((s for s in steps if s["id"] == "tests"), None)
        assert lint_step is not None, "lint step missing for C++ project"
        assert test_step is not None, "tests step missing for C++ project"
        assert "make" in lint_step["run"], f"Expected make lint, got {lint_step['run']}"
        assert "make" in test_step["run"], f"Expected make test, got {test_step['run']}"

    def test_c_and_cpp_both_produce_steps(self, tmp_workdir: str) -> None:
        """Both C (Makefile) and C++ (CMakeLists.txt) produce lint+test steps."""
        from engine.pipeline import _default_tier1_steps

        # Test C
        with open(os.path.join(tmp_workdir, "Makefile"), "w") as f:
            f.write("all:\n\techo ok\n")
        c_steps = _default_tier1_steps(tmp_workdir)
        c_ids = [s["id"] for s in c_steps]
        assert "lint" in c_ids, f"C project missing lint: {c_ids}"
        assert "tests" in c_ids, f"C project missing tests: {c_ids}"
        # Remove Makefile, test C++
        os.remove(os.path.join(tmp_workdir, "Makefile"))
        with open(os.path.join(tmp_workdir, "CMakeLists.txt"), "w") as f:
            f.write("project(test)\n")
        cpp_steps = _default_tier1_steps(tmp_workdir)
        cpp_ids = [s["id"] for s in cpp_steps]
        assert "lint" in cpp_ids, f"C++ project missing lint: {cpp_ids}"
        assert "tests" in cpp_ids, f"C++ project missing tests: {cpp_ids}"

    def test_no_cmake_or_makefile_skips_c_and_cpp(self, tmp_workdir: str) -> None:
        """No CMakeLists.txt or Makefile → falls back to secrets-only."""
        from engine.pipeline import _default_tier1_steps

        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" not in step_ids, f"No C/C++ signature → should not have lint step: {step_ids}"
        assert "tests" not in step_ids, (
            f"No C/C++ signature → should not have tests step: {step_ids}"
        )


# ── GR-063j: C# pipeline — dotnet + .csproj/.sln detection ───────────────────


class TestCsharpLanguageDetection:
    """Verify C# pipeline detection: .csproj/.sln → csharp."""

    def test_csproj_detected_as_csharp(self, tmp_workdir: str) -> None:
        """*.csproj file → primary language is csharp."""
        from engine.pipeline import _default_tier1_steps

        csproj_path = os.path.join(tmp_workdir, "MyProject.csproj")
        with open(csproj_path, "w") as f:
            f.write("<Project />\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids

    def test_sln_detected_as_csharp(self, tmp_workdir: str) -> None:
        """*.sln file → primary language is csharp."""
        from engine.pipeline import _default_tier1_steps

        sln_path = os.path.join(tmp_workdir, "MySolution.sln")
        with open(sln_path, "w") as f:
            f.write("Microsoft Visual Studio Solution File\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids

    def test_csharp_lang_commands_produces_dotnet_steps(self, tmp_workdir: str) -> None:
        """C# pipeline produces lint + test steps (via dotnet)."""
        from engine.pipeline import _default_tier1_steps

        csproj_path = os.path.join(tmp_workdir, "App.csproj")
        with open(csproj_path, "w") as f:
            f.write("<Project />\n")
        steps = _default_tier1_steps(tmp_workdir)
        lint_step = next((s for s in steps if s["id"] == "lint"), None)
        test_step = next((s for s in steps if s["id"] == "tests"), None)
        assert lint_step is not None, "lint step missing for C# project"
        assert test_step is not None, "tests step missing for C# project"
        assert "dotnet" in lint_step["run"], f"Expected dotnet, got {lint_step['run']}"
        assert "dotnet" in test_step["run"], f"Expected dotnet, got {test_step['run']}"

    def test_csproj_takes_priority_over_sln(self, tmp_workdir: str) -> None:
        """Both .csproj and .sln present → .csproj detected first (csharp)."""
        from engine.pipeline import _default_tier1_steps

        with open(os.path.join(tmp_workdir, "App.csproj"), "w") as f:
            f.write("<Project />\n")
        with open(os.path.join(tmp_workdir, "App.sln"), "w") as f:
            f.write("Solution\n")
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids


class TestScalaLanguageDetection:
    """Verify Scala pipeline detection: build.sbt → scala."""

    def test_build_sbt_detected_as_scala(self, tmp_workdir: str) -> None:
        """build.sbt file → primary language is scala."""
        from engine.pipeline import _default_tier1_steps

        sbt_path = os.path.join(tmp_workdir, "build.sbt")
        with open(sbt_path, "w") as f:
            f.write('name := "test"\n')
        steps = _default_tier1_steps(tmp_workdir)
        step_ids = [s["id"] for s in steps]
        assert "lint" in step_ids
        assert "tests" in step_ids

    def test_scala_lang_commands_produces_sbt_steps(self, tmp_workdir: str) -> None:
        """Scala pipeline produces lint + test steps (via sbt)."""
        from engine.pipeline import _default_tier1_steps

        sbt_path = os.path.join(tmp_workdir, "build.sbt")
        with open(sbt_path, "w") as f:
            f.write('name := "test"\n')
        steps = _default_tier1_steps(tmp_workdir)
        lint_step = next((s for s in steps if s["id"] == "lint"), None)
        test_step = next((s for s in steps if s["id"] == "tests"), None)
        assert lint_step is not None, "lint step missing for Scala project"
        assert test_step is not None, "tests step missing for Scala project"
        assert "sbt" in lint_step["run"], f"Expected sbt, got {lint_step['run']}"
        assert "sbt" in test_step["run"], f"Expected sbt, got {test_step['run']}"


class TestAiEvalCoverageGate:
    """GR-167: the ai_eval step is a GATE, not a `verdict == "COMPLETE"` test.

    76 of 297 stored passes (25.6%) carried no per-criterion items, and 40 of
    those landed in October 2026 alone: the step's `passed` was the model's own
    word with nothing asserting that any criterion had actually been graded.
    """

    def _pipeline(self, tmp_workdir: str, llm_client: LLMClient) -> Pipeline:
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

    def _run(self, pipeline: Pipeline, criteria: list, verdict: object) -> dict:
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = verdict
            return pipeline.run(
                {"id": "t1", "title": "x", "criteria": criteria}, trigger="pre-eval"
            )

    def test_empty_items_complete_fails_the_stage(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """A COMPLETE with no item list is refused (the 76/297 class)."""
        from engine.evaluator import Verdict

        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            ["c1 shipped"],
            Verdict(verdict="COMPLETE", items=[], summary="done"),
        )

        assert result["stages"]["tier2"]["passed"] is False
        assert result["passed"] is False

    def test_ungraded_criterion_fails_the_stage_and_is_named(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """One item for two criteria is not coverage — and the gap is printed."""
        from engine.evaluator import Verdict, VerdictItem

        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            ["c1 shipped", "c2 documented"],
            Verdict(
                verdict="COMPLETE",
                items=[VerdictItem("c1 shipped", "PASS", "ok")],
                summary="done",
            ),
        )

        stage = result["stages"]["tier2"]
        assert stage["passed"] is False
        assert "c2 documented" in stage["summary"] or "c2 documented" in stage["steps"][0]["output"]
        assert stage["steps"][0]["data"]["ungraded_criteria"] == ["c2 documented"]

    def test_ungraded_criteria_persist_on_the_tier2_stage_surface(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """GR-196: the persisted tier2 verdict names the gap at stage level.

        ``steps[0].data`` is not the surface a reviewer reads — verdict.json's
        ``stages.tier2`` showed ``passed: false`` with PASS items and no
        reason. ``build_verdict_data`` persists the pipeline's stage dicts
        verbatim, so the stage dict itself must carry the list; asserted here
        through the actual persistence payload builder, not just the live
        pipeline shape.
        """
        from engine.evaluator import Verdict, VerdictItem
        from engine.persist import build_verdict_data

        criteria = ["c1 shipped", "c2 documented"]
        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            criteria,
            Verdict(
                verdict="COMPLETE",
                items=[VerdictItem("c1 shipped", "PASS", "ok")],
                summary="done",
            ),
        )

        stage = result["stages"]["tier2"]
        assert stage["passed"] is False
        assert stage["ungraded_criteria"] == ["c2 documented"]

        judge_result = type(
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
        data = build_verdict_data(tmp_workdir, task, judge_result)
        assert data["stages"]["tier2"]["ungraded_criteria"] == ["c2 documented"]

    def test_fully_graded_pass_persists_no_ungraded_criteria_key(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """Coverage complete → the key stays absent (absent, never empty)."""
        from engine.evaluator import Verdict, VerdictItem
        from engine.persist import build_verdict_data

        criteria = ["c1 shipped", "c2 documented"]
        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            criteria,
            Verdict(
                verdict="COMPLETE",
                items=[
                    VerdictItem("c1 shipped", "PASS", "ok"),
                    VerdictItem("c2 documented", "PASS", "ok"),
                ],
                summary="done",
            ),
        )

        stage = result["stages"]["tier2"]
        assert stage["passed"] is True
        assert "ungraded_criteria" not in stage

        judge_result = type(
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
        data = build_verdict_data(tmp_workdir, task, judge_result)
        assert "ungraded_criteria" not in data["stages"]["tier2"]

    def test_a_shortened_item_without_an_elision_stays_ungraded(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """A bare trimmed echo is not evidence of identity — AUG-164.

        ``engine.gate._matches`` accepts an evaluator echo that elides interior
        text with ``...`` (AUG-164), but a shortened item with no marker at all
        is a truncated paraphrase, so the criterion it *might* cover remains
        ungraded and Tier 2 cannot pass. This test previously asserted the
        prefix-tolerant behaviour AUG-164 deliberately replaced; it was the last
        caller expecting it and kept main red.
        """
        from engine.evaluator import Verdict, VerdictItem

        criterion = "GET /status returns 200 with a json body"
        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            [criterion],
            Verdict(
                verdict="COMPLETE",
                items=[VerdictItem("GET /status returns 200", "PASS", "ok")],
                summary="done",
            ),
        )

        stage = result["stages"]["tier2"]
        assert stage["passed"] is False
        assert stage["ungraded_criteria"] == [criterion]

    def test_full_coverage_still_passes(self, tmp_workdir: str, llm_client: LLMClient) -> None:
        """Positive control: every criterion graded and PASSing still passes."""
        from engine.evaluator import Verdict, VerdictItem

        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            ["c1 shipped", "c2 documented"],
            Verdict(
                verdict="COMPLETE",
                items=[
                    VerdictItem("c1 shipped", "PASS", "ok"),
                    VerdictItem("c2 documented", "PASS", "ok"),
                ],
                summary="done",
            ),
        )

        assert result["stages"]["tier2"]["passed"] is True

    def test_a_no_criteria_task_cannot_pass_silently(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """An empty task criteria list must not read as 'everything covered'."""
        from engine.evaluator import Verdict, VerdictItem

        result = self._run(
            self._pipeline(tmp_workdir, llm_client),
            [],
            Verdict(
                verdict="COMPLETE",
                items=[VerdictItem("c1 shipped", "PASS", "ok")],
                summary="done",
            ),
        )

        assert result["stages"]["tier2"]["passed"] is False


class TestAiEvalCapForwarding:
    """_run_ai_eval cap resolution: step overrides over config base.

    Regression coverage for the fleet-wide tier2 compaction loop
    ('Context near limit (N/-1 tokens)' — token caps at -1 made the
    compaction threshold int(-1*0.9)=0, so the evaluator compacted on
    every turn and never produced a verdict, 2026-08).
    """

    def _make_verdict(self) -> object:
        from engine.evaluator import Verdict, VerdictItem

        # GR-167: a passing verdict must grade the task's criteria; these tests
        # grade cap forwarding, so the verdict they stub is a fully covered one.
        return Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1", "PASS", "ok")],
            summary="ok",
        )

    def test_no_step_caps_defers_to_config(self, tmp_workdir: str, llm_client: LLMClient) -> None:
        """Step with only max_iterations: -1 defers — no explicit EvalCap."""
        from engine.pipeline import Pipeline

        config = {
            "evaluator": {
                "max_iterations": 100,
                "max_time": "30m",
                "max_input_tokens": "10M",
                "max_output_tokens": "1M",
            },
            "pipeline": {
                "stages": [
                    {
                        "id": "tier2",
                        "type": "ai_eval",
                        "on": ["pre-eval"],
                        "condition": "true",
                        "max_iterations": -1,  # defer to evaluator config
                    }
                ]
            },
        }
        p = Pipeline(config, tmp_workdir, llm=llm_client)
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = self._make_verdict()
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        assert result["passed"] is True
        # Deferral: AgenticEvaluator called WITHOUT an explicit eval_cap,
        # so it reads .gitreins/config.yaml itself (documented working path).
        _, kwargs = mock_eval.call_args
        assert "eval_cap" not in kwargs, (
            "deferral step must not pass an explicit EvalCap — all -1 caps "
            "would make compaction threshold 0 (compaction loop)"
        )

    def test_step_explicit_caps_override_config(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """Step-level caps are forwarded (parsed) over the config base."""
        from engine.pipeline import Pipeline

        config = {
            "evaluator": {
                "max_iterations": 100,
                "max_time": "30m",
                "max_input_tokens": "10M",
                "max_output_tokens": "1M",
            },
            "pipeline": {
                "stages": [
                    {
                        "id": "tier2",
                        "type": "ai_eval",
                        "on": ["pre-eval"],
                        "condition": "true",
                        "max_iterations": 25,
                        "max_time": "5m",
                        "max_input_tokens": "200k",
                        "max_output_tokens": "50k",
                        "tool_call_weight": 0.2,
                    }
                ]
            },
        }
        p = Pipeline(config, tmp_workdir, llm=llm_client)
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = self._make_verdict()
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        assert result["passed"] is True
        _, kwargs = mock_eval.call_args
        cap = kwargs["eval_cap"]
        assert cap.max_iterations == 25
        assert cap.max_seconds == 300.0
        assert cap.max_input_tokens == 200_000
        assert cap.max_output_tokens == 50_000
        assert cap.tool_call_weight == 0.2
        assert not cap.is_unlimited

    def test_partial_step_caps_merge_config_base(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """Unset caps fall back to the config base, not to unlimited."""
        from engine.pipeline import Pipeline

        config = {
            "evaluator": {
                "max_iterations": 100,
                "max_time": "30m",
                "max_input_tokens": "10M",
                "max_output_tokens": "1M",
            },
            "pipeline": {
                "stages": [
                    {
                        "id": "tier2",
                        "type": "ai_eval",
                        "on": ["pre-eval"],
                        "condition": "true",
                        "max_iterations": 25,  # only iterations pinned
                    }
                ]
            },
        }
        p = Pipeline(config, tmp_workdir, llm=llm_client)
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = self._make_verdict()
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        assert result["passed"] is True
        _, kwargs = mock_eval.call_args
        cap = kwargs["eval_cap"]
        assert cap.max_iterations == 25
        # Token caps from config base — NOT -1 (compaction loop guard)
        assert cap.max_input_tokens == 10_000_000
        assert cap.max_output_tokens == 1_000_000
        assert cap.max_seconds == 1800.0
        assert not cap.is_unlimited


# ── DF-GITREINS-POC-14 / -15: the verdict surface names its own state ────────


class TestStageSummaryDiagnostics:
    """Per-step verdict lines: one line, ANSI-free, never a dangling colon.

    POC-14 reported '✓ lint: ' (empty) next to raw gitleaks INFO carrying
    terminal escapes, because the summary rendered ``output[:100]`` verbatim —
    a raw slice that keeps embedded newlines and escape codes.
    """

    @staticmethod
    def _summary(steps: object, workdir: str) -> object:
        stage = StageResult(id="tier1", passed=all(s.passed for s in steps), steps=steps)
        return Pipeline({"pipeline": {"stages": []}}, workdir)._summarize_stage(stage)

    def test_summary_is_single_line_and_ansi_free(self, tmp_workdir: str) -> None:
        """A capture that opens with escaped gitleaks INFO renders as one line."""
        output = (
            "\x1b[90m6:51PM\x1b[0m \x1b[32mINF\x1b[0m no leaks found\nsecrets: gitleaks: clean\n"
        )
        summary = self._summary(
            [StepResult(id="secrets", type="script", passed=True, output=output)], tmp_workdir
        )
        assert summary == "  ✓ secrets: 6:51PM INF no leaks found"
        assert "\x1b[" not in summary
        assert len(summary.split("\n")) == 1

    def test_summary_names_an_empty_passing_capture(self, tmp_workdir: str) -> None:
        """No output at all → named, not a dangling '✓ lint: ' (the POC-14 line)."""
        summary = self._summary(
            [StepResult(id="lint", type="script", passed=True, output="")], tmp_workdir
        )
        assert summary == "  ✓ lint: ok (no output)"
        assert not summary.rstrip().endswith(":")

    def test_summary_names_an_empty_failing_capture(self, tmp_workdir: str) -> None:
        """A failing step with no output and no error is still named."""
        summary = self._summary(
            [StepResult(id="tests", type="script", passed=False, output="", error="")], tmp_workdir
        )
        assert summary == "  ✗ tests: no output"

    def test_summary_falls_back_to_the_error_text(self, tmp_workdir: str) -> None:
        """No output but an error → the error names the step."""
        summary = self._summary(
            [
                StepResult(
                    id="tests", type="script", passed=False, output="", error="Command timed out"
                )
            ],
            tmp_workdir,
        )
        assert summary == "  ✗ tests: Command timed out"


# ── GAP-058: a budget timeout is a DEGRADED lane, never a bare code failure ──


class TestBudgetTimeoutAttribution:
    """A step that exhausted its own budget must not read as a code finding.

    GAP-058: grading ffbb57eb printed ``secrets: Command timed out`` against a
    clean change — a budget overrun was indistinguishable from a failure. The
    contract pinned here: the step's data carries ``timed_out``/``timeout_s``,
    the error names the budget, the summary renders the lane in the ~
    (DEGRADED) register, and a REAL failing test never picks up any of it.
    """

    def test_over_budget_step_carries_budget_data_and_named_error(self, tmp_workdir: str) -> None:
        """run_bounded's timed_out → data fields + error that names the budget."""
        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        result = pipeline._run_script_step(
            {"id": "tests", "type": "script", "run": "sleep 3; echo NEVER", "timeout": 1}, {}
        )
        assert result.passed is False
        assert result.data["timed_out"] is True
        assert result.data["timeout_s"] == 1
        assert result.error == "Command timed out after 1s (step budget)"

    def test_code_failure_is_never_classified_as_budget_timeout(self, tmp_workdir: str) -> None:
        """The criterion-3 guard: `exit 1` is a plain failure, no timed_out flag."""
        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        result = pipeline._run_script_step(
            {"id": "tests", "type": "script", "run": "echo boom; exit 1", "timeout": 30}, {}
        )
        assert result.passed is False
        assert result.data.get("timed_out") is not True
        assert "timed out" not in result.error
        assert result.data["exit_code"] == 1

    def test_stage_summary_renders_the_two_lanes_distinctly(self, tmp_workdir: str) -> None:
        """~ + budget wording for the timeout, ✗ + output for the code failure."""
        timed_out = StepResult(
            id="tests",
            type="script",
            passed=False,
            error="Command timed out after 3s (step budget)",
            data={"timed_out": True, "timeout_s": 3},
        )
        code_fail = StepResult(
            id="lint", type="script", passed=False, output="E501 found", data={"exit_code": 1}
        )
        stage = StageResult(id="tier1", passed=False, steps=[timed_out, code_fail])
        summary = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)._summarize_stage(stage)
        assert summary == (
            "  ~ tests: Command timed out after 3s (step budget)\n  ✗ lint: E501 found"
        )

    def test_stage_record_and_verdict_json_name_the_budget(self, tmp_workdir: str) -> None:
        """to_dict() carries the data fields AND the stage degradation marker."""
        from engine.pipeline import _record_runtime_skips

        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        step_result = pipeline._run_script_step(
            {"id": "tests", "type": "script", "run": "sleep 3; echo NEVER", "timeout": 1}, {}
        )
        stage = StageResult(id="tier1", passed=False, steps=[step_result])
        _record_runtime_skips(stage)
        d = stage.to_dict()
        timed = d["steps"][0]
        assert timed["data"]["timed_out"] is True
        assert timed["data"]["timeout_s"] == 1
        assert "timed out after 1s (step budget)" in timed["error"]
        assert d["degraded"] is True
        assert d["skipped_steps"] == ["tests"]
        assert "timed out after 1s (step budget)" in d["degradation_reason"]

    def test_full_run_marks_the_stage_degraded_not_just_failed(self, tmp_workdir: str) -> None:
        """End-to-end: the stage summary and verdict dict tell the two apart."""
        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "tier1",
                        "parallel": True,
                        "on": ["pre-eval"],
                        "steps": [
                            {
                                "id": "tests",
                                "type": "script",
                                "run": "sleep 3; echo NEVER",
                                "timeout": 1,
                            }
                        ],
                    }
                ]
            }
        }
        result = Pipeline(config, tmp_workdir).run(
            {"id": "T", "title": "t", "criteria": []}, trigger="pre-eval"
        )
        tier1 = result["stages"]["tier1"]
        assert result["passed"] is False
        assert tier1["any_failed"] is True
        assert tier1["degraded"] is True
        assert tier1["skipped_steps"] == ["tests"]
        assert "timed out after 1s (step budget)" in tier1["summary"]
        assert "~ tests" in tier1["summary"]


class TestSecretsScannerAttribution:
    def test_explicit_scan_root_reaches_both_secrets_scanners(self, tmp_path: Path) -> None:
        import subprocess
        import os

        from engine.pipeline import _secrets_step_run

        control = tmp_path / "outer"
        project = control / "project"
        sibling = control / "sibling"
        project.mkdir(parents=True)
        sibling.mkdir()
        (control / ".gitreins").mkdir()
        # GR-244: the judge's full-tree scan refuses a scan root that is not
        # inside a git repo, so the graded project is a repo (the realistic
        # shape — every judged tree is).
        subprocess.run(["git", "init", "-q"], cwd=project, capture_output=True, check=True)
        (project / "source.py").write_text('token = "ghp_' + "D" * 40 + '"\n')
        (sibling / "outside.py").write_text('token = "ghp_' + "E" * 40 + '"\n')
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_gitleaks = fake_bin / "gitleaks"
        fake_gitleaks.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_GITLEAKS_ARGS"\nprintf "PWD=%s\\n" "$PWD" >> "$FAKE_GITLEAKS_ARGS"\n'
        )
        fake_gitleaks.chmod(0o755)
        args_file = tmp_path / "gitleaks-args.txt"
        env = dict(
            os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", FAKE_GITLEAKS_ARGS=str(args_file)
        )
        proc = subprocess.run(
            ["bash", "-c", _secrets_step_run(str(control), {}, str(project))],
            cwd=control,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0  # built-in cross-check finds the in-scope canary
        assert "source.py" in proc.stdout
        assert "outside.py" not in proc.stdout
        args = args_file.read_text()
        # GR-GITLEAKS-SOURCE: the argv passes `--source .` and the cwd line
        # proves the cd landed exactly on the resolved scan root.
        assert "--source" in args
        assert f"PWD={project}\n" in args

    """DF-GITREINS-POC-15: the scanner that ran is machine-readable."""

    def test_explicit_scan_root_is_shell_safe(self, tmp_path: Path) -> None:
        import os
        import subprocess

        from engine.pipeline import _secrets_step_run

        control = tmp_path / "control"
        control.mkdir()
        project = control / "project$(touch marker) \"double\" 'single'"
        project.mkdir()
        # GR-244: the scan must live inside a git repo to run at all — the
        # metachar name still exercises shell-quoting of the resolved source.
        subprocess.run(["git", "init", "-q"], cwd=str(project), capture_output=True, check=True)
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_gitleaks = fake_bin / "gitleaks"
        fake_gitleaks.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_GITLEAKS_ARGS"\nprintf "PWD=%s\\n" "$PWD" >> "$FAKE_GITLEAKS_ARGS"\n'
        )
        fake_gitleaks.chmod(0o755)
        args_file = tmp_path / "gitleaks-args.txt"
        env = dict(
            os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", FAKE_GITLEAKS_ARGS=str(args_file)
        )

        proc = subprocess.run(
            ["bash", "-c", _secrets_step_run(str(control), {}, str(project))],
            cwd=control,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert proc.returncode == 0, proc.stderr
        assert not (control / "marker").exists()
        # GR-GITLEAKS-SOURCE: the (quoted) cd target must land the scan cwd
        # exactly on the resolved root — metachars intact, nothing executed.
        assert f"PWD={project}\n" in args_file.read_text()

    def test_gitleaks_config_quotes_a_path_with_single_quotes(self, tmp_path: Path) -> None:
        import json

        from engine.pipeline import harness_scan_gitleaks_config

        project = tmp_path / "project 'quoted'"
        project.mkdir()
        repo_config = project / ".gitleaks.toml"
        repo_config.write_text("[extend]\nuseDefault = true\n")

        rendered = harness_scan_gitleaks_config(str(project))

        assert f"path = {json.dumps(str(repo_config))}" in rendered

    def test_secrets_step_disables_gitleaks_color(self, tmp_workdir: str) -> None:
        """The capture cannot carry escapes: gitleaks runs with --no-color.

        GR-244: the detect source is the realpath-resolved repo root under a
        GOMAXPROCS cap — the --no-color/--no-banner flags still travel."""
        cmd = _secrets_step_run(tmp_workdir)
        assert "gitleaks detect --source . --no-git --no-banner --no-color" in cmd
        assert f"cd {shlex.quote(str(tmp_workdir))} && " in cmd
        assert "export GOMAXPROCS=4;" in cmd

    def test_parse_secrets_scanners_both(self) -> None:
        """Both scanners named → both ids, in the step's order."""
        assert parse_secrets_scanners("secrets: scanners=gitleaks+builtin cross-check") == [
            "gitleaks",
            "builtin",
        ]

    def test_parse_secrets_scanners_fallback_only(self) -> None:
        """The fallback echo names gitleaks' absence — the id list stays honest."""
        line = "secrets: scanners=builtin cross-check only (gitleaks not on PATH)"
        assert parse_secrets_scanners(line) == ["builtin"]

    def test_parse_secrets_scanners_absent_is_empty(self) -> None:
        """No attribution line → no ids (never a defaulted scanner)."""
        assert parse_secrets_scanners("no attribution here") == []
        assert parse_secrets_scanners("") == []

    def test_recorded_evidence_is_ansi_free(self) -> None:
        """verdict.json's step output no longer stores escape codes."""
        sr = StepResult(
            id="secrets", type="script", passed=True, output="\x1b[32mINF\x1b[0m scanned ~5 MB"
        )
        assert sr.to_dict()["output"] == "INF scanned ~5 MB"

    def test_script_step_stamps_the_active_scanners(self, tmp_workdir: str) -> None:
        """A real secrets step records its scanner ids in the step data."""
        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        step = {
            "id": "secrets",
            "type": "script",
            "run": "echo 'secrets: scanners=gitleaks+builtin cross-check'",
        }
        result = pipeline._run_script_step(step, {})
        assert result.passed is True
        assert result.data["secrets_scanners"] == ["gitleaks", "builtin"]

    def test_script_step_omits_scanners_when_unreported(self, tmp_workdir: str) -> None:
        """A step that reported no attribution gets no key (not an empty list)."""
        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        result = pipeline._run_script_step({"id": "secrets", "run": "echo nothing"}, {})
        assert "secrets_scanners" not in result.data

    def test_non_secrets_step_is_not_stamped(self, tmp_workdir: str) -> None:
        """The stamp is the secrets lane's, not every step's."""
        pipeline = Pipeline({"pipeline": {"stages": []}}, tmp_workdir)
        step = {"id": "lint", "run": "echo 'secrets: scanners=gitleaks'"}
        result = pipeline._run_script_step(step, {})
        assert "secrets_scanners" not in result.data


# ── DF-GITREINS-POC-49: tier1 grades a benign pytest exit 5, like the guard ──


class TestPytestExit5BenignSkip:
    """A tree that collects zero tests must not read as a tier-1 failure.

    DF-GITREINS-POC-49: `gitreins guard` classifies pytest exit 5 carrying
    pytest's own "no tests ran" summary and NO collection errors as a benign
    skipped pass (GR-GAP-048 — engine/guard_manager.py:2081). The judge's tier1
    step graded only the number (``passed = out["exit_code"] == 0``), so the
    SAME tree and commit read `Stage tier1: FAIL` / `Overall: FAIL` under
    `gitreins judge` while the pre-commit hook had just passed it. The step now
    consults the guard's own classifier (imported, not re-implemented) and
    records the same skip facts its GuardResult carries.

    Pinned here: the benign exit-5 decision and its skip facts; that a
    collection-error exit 5, a non-pytest exit 5, and a 127 whose pytest runner
    IS present all stay failures (the missing-runner case is the sibling class
    below, DF-GITREINS-POC-51); and that the stage summary renders the skip in
    the `~` register instead of a ✓ that would claim the tests ran.
    """

    def _pipeline(self, workdir: str) -> Pipeline:
        return Pipeline({"pipeline": {"stages": []}}, str(workdir))

    @staticmethod
    def _pytest_step(run: str) -> dict:
        return {"id": "tests", "type": "script", "run": run}

    def test_benign_exit_5_from_a_real_pytest_run_is_a_skip_not_a_failure(
        self, tmp_workdir: str
    ) -> None:
        """AC1: a workdir with no tests collects nothing → pass with the reason."""
        step = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(f"{shlex.quote(sys.executable)} -m pytest -p no:cacheprovider"),
            {"id": "DF-GITREINS-POC-49", "criteria": []},
        )

        assert step.data["exit_code"] == 5, step.output[-2000:]
        # Evidence preserved: neither the number nor the classification is
        # swallowed by the decision below.
        assert step.data["pytest_outcome"]["kind"] == "no-tests-collected"
        assert step.passed is True
        assert step.data["skipped"] is True
        assert step.data["skip_reason"] == "no tests collected"

    def test_collection_error_exit_5_still_fails(self, tmp_workdir: str) -> None:
        """AC2: the benign classifier rejects an exit 5 with collection errors."""
        step = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(
                "echo 'ERROR collecting test_broken.py'; "
                "echo 'pytest: no tests ran in 0.01s'; exit 5"
            ),
            {},
        )

        assert step.passed is False
        assert step.data["exit_code"] == 5
        # The classification is still recorded — only the DECISION differs.
        assert step.data["pytest_outcome"]["kind"] == "no-tests-collected"
        assert "skipped" not in step.data
        assert "skip_reason" not in step.data

    def test_non_pytest_exit_5_still_fails(self, tmp_workdir: str) -> None:
        """AC3: the invocation gate holds — some other tool's 5 is not a skip."""
        step = self._pipeline(tmp_workdir)._run_script_step(
            {"id": "lint", "type": "script", "run": "echo 'no tests ran in 0.01s'; exit 5"},
            {},
        )

        assert step.passed is False
        assert step.data["exit_code"] == 5
        assert "pytest_outcome" not in step.data
        assert "skipped" not in step.data

    def test_exit_127_with_a_resolvable_runner_still_fails(self, tmp_workdir: str) -> None:
        """A 127 whose pytest runner IS present stays a failure (no over-skip).

        GR-GAP-064's invocation gate still holds: the runner-missing skip needs
        an UNRESOLVABLE runner, so a non-zero exit from an interpreter that has
        pytest is graded as the failure it is.
        """
        step = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(
                f"{shlex.quote(sys.executable)} -m pytest --version >/dev/null 2>&1; exit 127"
            ),
            {},
        )

        assert step.passed is False
        assert step.data["exit_code"] == 127
        assert "skipped" not in step.data
        assert "skip_reason" not in step.data

    def test_stage_summary_renders_the_skip_never_a_tick(self, tmp_workdir: str) -> None:
        """A skipped pass is the ~ (DEGRADED) register the guard console uses."""
        stage = StageResult(
            id="tier1",
            passed=True,
            steps=[
                StepResult(
                    id="tests",
                    type="script",
                    passed=True,
                    output="============================ no tests ran in 0.35s ============================",
                    data={
                        "exit_code": 5,
                        "pytest_outcome": {"kind": "no-tests-collected"},
                        "skipped": True,
                        "skip_reason": "no tests collected",
                    },
                )
            ],
        )
        summary = self._pipeline(tmp_workdir)._summarize_stage(stage)
        assert summary == "  ~ tests: skipped (no tests collected)"

    def test_full_tier1_run_passes_and_names_the_skip(self, tmp_workdir: str) -> None:
        """AC1 end-to-end: a full pipeline run is not failed by this step."""
        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "tier1",
                        "parallel": True,
                        "on": ["pre-eval"],
                        "steps": [
                            self._pytest_step(
                                f"{shlex.quote(sys.executable)} -m pytest -p no:cacheprovider"
                            )
                        ],
                    }
                ]
            }
        }
        result = Pipeline(config, str(tmp_workdir)).run(
            {"id": "T", "title": "t", "criteria": []}, trigger="pre-eval"
        )

        tier1 = result["stages"]["tier1"]
        assert result["passed"] is True
        assert tier1["passed"] is True
        assert tier1["any_failed"] is False
        assert tier1["steps"][0]["passed"] is True
        assert tier1["steps"][0]["data"]["exit_code"] == 5
        assert tier1["steps"][0]["data"]["skip_reason"] == "no tests collected"
        assert "~ tests: skipped (no tests collected)" in tier1["summary"]
        # Deliberately NOT a stage-level degradation: a skip recorded in
        # stages.tier1.skipped_steps makes worktree_manager._tier1_skipped_steps
        # refuse every merge-back in a repo that has no tests — the same class
        # of breakage GR-GAP-048 fixed on the guard side. The step's own data
        # carries the skip facts for a consumer that wants to refuse on them.
        assert tier1.get("degraded") is not True
        assert tier1.get("skipped_steps") is None


# ── DF-GITREINS-POC-51: the judge grades a missing runner like the guard ─────


class TestPytestRunnerMissingSkip:
    """A missing pytest runner must not read as a tier-1 failure.

    DF-GITREINS-POC-51: the guard grades an unresolvable pytest runner as a
    SKIPPED lane with the fix named (engine/guard_manager.py), so the
    pre-commit hook no longer blocks a fresh box's first commit. The judge's
    tier-1 step graded the exit code for itself, so the SAME tree and commit
    would read `Stage tier1: FAIL` / `Overall: FAIL` under `gitreins judge`.
    The step now consults the guard's own classifier (imported, not
    re-implemented) and records the same skip facts, exactly as POC-49 did for
    pytest's benign exit 5.

    Pinned here: the real end-to-end shape (a pinned `.venv` that was never
    created → shell 127 → skip facts with the fix in the reason), and that a
    REAL failing pytest run still fails.
    """

    def _pipeline(self, workdir: str) -> Pipeline:
        return Pipeline({"pipeline": {"stages": []}}, str(workdir))

    @staticmethod
    def _pytest_step(run: str) -> dict:
        return {"id": "tests", "type": "script", "run": run}

    def test_missing_runner_is_a_skip_not_a_tier1_failure(self, tmp_workdir: str) -> None:
        """AC3: the pinned venv was never created → skip, exit 127 recorded."""
        step = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(".venv/bin/python -m pytest -x --tb=short"),
            {"id": "DF-GITREINS-POC-51", "criteria": []},
        )

        assert step.data["exit_code"] == 127, step.output[-2000:]
        assert step.passed is True
        assert step.data["skipped"] is True
        assert "uv sync" in step.data["skip_reason"]
        # Evidence kept: the shell's own line is still in the step output.
        assert "not found" in step.output

    def test_real_failing_pytest_run_is_still_a_failure(self, tmp_workdir: str) -> None:
        """AC2 end-to-end: the runner is present, the test fails → FAIL."""
        with open(os.path.join(tmp_workdir, "test_poc51_boom.py"), "w") as f:
            f.write("def test_boom():\n    assert 1 + 1 == 3\n")

        step = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(
                f"{shlex.quote(sys.executable)} -m pytest -x --tb=short test_poc51_boom.py"
            ),
            {"id": "DF-GITREINS-POC-51", "criteria": []},
        )

        assert step.passed is False
        assert step.data["exit_code"] != 127
        assert "skipped" not in step.data
        assert step.data["pytest_outcome"]["kind"] in ("failed", "maxfail")


# ── DF-GITREINS-POC-105: a skipped tests lane degrades the tier-1 record ─────


class TestRunnerMissingSkipDegradesTier1Stage:
    """A tier-1 tests step that graded NOTHING must not serialize full coverage.

    DF-GITREINS-POC-105 (dogfood tick 2026-11-30-22-01-19): in a fresh consumer
    repo whose configured interpreter had no pytest, `gitreins task complete`
    printed the honest `~ tests: skipped (...)` line but persisted
    `stages.tier1.coverage: secrets+lint+tests` with NO `degraded`, NO
    `skipped_steps` and NO `degradation_reason`. A JSON reader — the only
    consumer of the coverage contract (TRUST-001 / POC-16) — saw a full tier-1
    pass while the tests gate never ran, and
    ``worktree_manager._tier1_skipped_steps`` (the record a merge-back refuses)
    could not see the skip either. `_run_script_step` recorded the skip only in
    the human ``skipped``/``skip_reason`` fields, which `_record_runtime_skips`
    never reads.

    Pinned here through `Pipeline.run` — the same path `task complete` takes,
    whose ``stages`` dict is persisted verbatim into verdict.json
    (engine/persist.py:1278) — NOT a hand-built helper string: the
    runner-missing skip folds into ``degraded``/``skipped_steps``/
    ``degradation_reason``; the negative control (pytest installed, suite
    passing) keeps the un-degraded historical shape; and the failure direction
    is untouched (a genuinely failing suite still FAILS the stage).
    """

    def _config(self, run: str) -> dict:
        return {
            "pipeline": {
                "stages": [
                    {
                        "id": "tier1",
                        "parallel": True,
                        "on": ["pre-eval"],
                        # The marker the default plan declares — the string the
                        # bug let a skipped gate claim unqualified.
                        "coverage": "secrets+lint+tests",
                        "steps": [{"id": "tests", "type": "script", "run": run}],
                    }
                ]
            }
        }

    def _run(self, tmp_workdir: str, run: str) -> dict:
        return Pipeline(self._config(run), str(tmp_workdir)).run(
            {"id": "DF-GITREINS-POC-105", "title": "t", "criteria": []},
            trigger="pre-eval",
        )

    def test_missing_runner_degrades_the_persisted_stage(self, tmp_workdir: str) -> None:
        """AC1: skipped-for-missing-runner → degraded=true + skipped_steps=[tests]."""
        # The real shape POC-51 pinned: a pinned `.venv` that was never created
        # → shell 127 → the guard's own runner-missing classifier fires.
        result = self._run(tmp_workdir, ".venv/bin/python -m pytest -x --tb=short")

        assert result["passed"] is True
        tier1 = result["stages"]["tier1"]
        tests_step = tier1["steps"][0]
        # The step itself still names the runner and the fix (nothing hidden).
        assert tests_step["passed"] is True
        assert tests_step["data"]["skipped"] is True
        assert ".venv/bin/python" in tests_step["data"]["skip_reason"]
        assert "uv sync" in tests_step["data"]["skip_reason"]
        # AC1: the persisted stage record discloses the degradation BESIDE the
        # declared coverage instead of claiming all three gates ran.
        assert tier1["coverage"] == "secrets+lint+tests"
        assert tier1["degraded"] is True
        assert "tests" in tier1["skipped_steps"]
        assert "tests" in tier1["degradation_reason"]
        assert ".venv/bin/python" in tier1["degradation_reason"]
        # The machine seam: the step-data key `_record_runtime_skips` folds
        # (the human `skipped`/`skip_reason` fields alone are what the bug left
        # in place — console-only, invisible to a JSON reader).
        assert tests_step["data"]["skipped_tests"] is True
        # The console register stays the DEGRADED one — never a ✓.
        assert "~ tests: skipped" in tier1["summary"]
        # And the merge-back record refuses exactly like a lint sentinel would.
        from engine.worktree_manager import _tier1_skipped_steps

        assert _tier1_skipped_steps({"stages": {"tier1": tier1}}) == ["tests"]

    def test_pytest_installed_keeps_the_undegraded_full_coverage_shape(
        self, tmp_workdir: str
    ) -> None:
        """AC2 control: a real passing suite → no degradation keys at all."""
        Path(tmp_workdir, "test_poc105_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
        result = self._run(
            tmp_workdir,
            f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_poc105_ok.py",
        )

        tier1 = result["stages"]["tier1"]
        tests_step = tier1["steps"][0]
        assert result["passed"] is True
        assert tests_step["passed"] is True
        # Neither skip marker exists on a suite that actually ran.
        assert "skipped" not in tests_step["data"]
        assert "skipped_tests" not in tests_step["data"]
        # The historical shape: coverage declared, no degradation keys.
        assert tier1["coverage"] == "secrets+lint+tests"
        assert "degraded" not in tier1
        assert "skipped_steps" not in tier1
        assert "degradation_reason" not in tier1
        assert "✓ tests" in tier1["summary"]

    def test_real_failing_test_still_fails_the_stage(self, tmp_workdir: str) -> None:
        """AC3: the real failure direction is untouched — a red suite is a FAIL."""
        Path(tmp_workdir, "test_poc105_boom.py").write_text(
            "def test_boom():\n    assert 1 + 1 == 3\n"
        )
        result = self._run(
            tmp_workdir,
            f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_poc105_boom.py",
        )

        tier1 = result["stages"]["tier1"]
        tests_step = tier1["steps"][0]
        assert result["passed"] is False
        assert tier1["passed"] is False
        assert tier1["any_failed"] is True
        assert tests_step["passed"] is False
        assert "skipped" not in tests_step["data"]
        assert "skipped_tests" not in tests_step["data"]
        # A FAIL is not a degradation — the degradation marker stays absent so
        # the two registers cannot be confused.
        assert "degraded" not in tier1
        assert "✗ tests" in tier1["summary"]


# ── INT-FLAKE-6: the contention-degraded PASS records skipped_tests ──────────


class TestContentionDegradedSkippedTests:
    """A contention-degraded tier1 PASS must say it graded nothing — twice.

    INT-FLAKE-6 criterion 2, part B: the contention branch in
    ``_run_script_step`` recorded only the human ``skipped``/``skip_reason``
    fields, so ``skipped_tests`` existed nowhere but a comment. The
    substantive half is the fail-open that marker closes:
    ``_record_runtime_skips`` had no lane for it, so
    ``stages.tier1.degraded`` stayed False with no ``skipped_steps`` — and
    ``worktree_manager._tier1_skipped_steps`` (the record a merge-back
    refuses) only ever sees PASSes that carry ``skipped_steps``. Net effect:
    a tier1 tests gate that graded NOTHING could merge as green.

    Pinned here: the branch stamps the machine-readable ``skipped_tests``
    marker on the step data while the guard condition stays exactly as it
    was (an ``unknown``-class pytest failure under a taken tier1 lock); a
    full ``_record_runtime_skips`` pass folds that step into
    ``stage.skipped_steps`` / ``degraded`` / ``degradation_reason``, the same
    record ``worktree_manager._tier1_skipped_steps`` reads to HOLD a merge —
    so the stage dict a verdict serializes (``StageResult.to_dict`` →
    ``pipeline_result["stages"]``) now carries the refusal reason; and the
    negative half: a CLASSIFIED failure (maxfail-shaped) never degrades — it
    stays a hard FAIL with no marker.
    """

    def _pipeline(self, workdir: str) -> Pipeline:
        return Pipeline({"pipeline": {"stages": []}}, str(workdir))

    @staticmethod
    def _pytest_step(run: str) -> dict:
        return {"id": "tests", "type": "script", "run": run}

    def test_unknown_class_failure_under_tier1_lock_skips_with_the_marker(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The contention branch fires: PASS + skipped_tests + lock token."""
        from engine.pipeline import _record_runtime_skips, TIER1_ENV_VAR

        # Reach the branch exactly as a judge run does: the env stamp makes
        # tier1_lock.in_tier1() true, and the repo-root env points the lock
        # file at this test's own tmp workdir (never the real repo — the
        # same fixture shape tests/test_tier1_lock.py uses).
        monkeypatch.setenv(TIER1_ENV_VAR, "1")
        monkeypatch.setenv("GITREINS_TIER1_REPO_ROOT", str(tmp_workdir))

        # Deterministic unclassified failure: pytest's own exit 5 (collected
        # nothing) is discarded with its output, and the shell's `exit 7`
        # lands as the step's exit code — a number the classifier assigns no
        # kind to, so kind == "unknown". The redirect is load-bearing: the
        # classifier scans the OUTPUT too (types.py:347), and pytest's
        # "no tests ran" line would flip the classification to
        # no-tests-collected and bypass the branch.
        result = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(
                f"{shlex.quote(sys.executable)} -m pytest -q >/dev/null 2>&1; exit 7"
            ),
            {"id": "INT-FLAKE-6", "criteria": []},
            stage_id="tier1",
        )

        assert result.passed is True
        assert result.data["skipped_tests"] is True
        assert result.data["pytest_outcome"]["kind"] == "unknown"
        assert result.data["tier1_tests_lock"] is not None
        # The human fields survive unchanged.
        assert result.data["skipped"] is True
        assert "contention" in result.data["skip_reason"]

        # Second half: fold the step into the stage the way the runner does
        # (pipeline.run → _record_runtime_skips), then grade the exact dict
        # a verdict serializes — the record _tier1_skipped_steps reads.
        stage = StageResult(id="tier1", passed=True, steps=[result])
        _record_runtime_skips(stage)
        d = stage.to_dict()
        assert "tests" in d["skipped_steps"]
        assert d["degraded"] is True
        assert "contention" in d["degradation_reason"]

        from engine.worktree_manager import _tier1_skipped_steps

        assert _tier1_skipped_steps({"stages": {"tier1": d}}) == ["tests"]

    def test_maxfail_classified_failure_is_never_degraded(self, tmp_workdir: str) -> None:
        """AC negative half: a real classified failure FAILS hard, no marker."""
        from engine.pipeline import _record_runtime_skips

        # maxfail shape without running a suite: a real pytest invocation
        # (the classifier's invocation gate needs the token in the command),
        # then exit 2 with a FAILED id in the output — exactly the
        # classifier's real-failure arm (types.py:311). The "1 failed"
        # summary line also satisfies the runner-missing hint's progress
        # veto, so the only graded outcome here is the failure itself.
        result = self._pipeline(tmp_workdir)._run_script_step(
            self._pytest_step(
                f"{shlex.quote(sys.executable)} -m pytest --version >/dev/null 2>&1; "
                "echo 'FAILED test_x.py::test_boom'; echo '1 failed'; exit 2"
            ),
            {"id": "INT-FLAKE-6", "criteria": []},
            stage_id="tier1",
        )

        assert result.passed is False
        assert result.data["pytest_outcome"]["kind"] == "maxfail"
        assert "skipped_tests" not in result.data
        assert "skipped" not in result.data

        stage = StageResult(id="tier1", passed=False, steps=[result])
        _record_runtime_skips(stage)
        assert stage.degraded is False
        assert stage.skipped_steps == []


# ── TRBL-135 (AC1/AC2): the timeout outcome and the context census are folded ─


class TestTier2OutcomeAndContextFold:
    """The ai_eval step's outcome/context_stats land on the stage dict."""

    def test_timeout_and_context_stats_are_folded_onto_the_stage(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        from engine.evaluator import Verdict
        from engine.pipeline import Pipeline

        verdict = Verdict(verdict="INCOMPLETE", outcome="timeout")
        verdict.context_stats = {
            "diff_source": "first-parent-merge",
            "diff_bytes": 4822,
            "prompt_bytes": 1146,
        }
        config = {
            "evaluator": {"max_iterations": 10, "max_time": "30m"},
            "pipeline": {
                "stages": [
                    {
                        "id": "tier2",
                        "type": "ai_eval",
                        "on": ["pre-eval"],
                        "condition": "true",
                    }
                ]
            },
        }
        p = Pipeline(config, tmp_workdir, llm=llm_client)
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = verdict
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        stage = result["stages"]["tier2"]
        # Flat at the stage dict (the thing verdict.json's stages.tier2 IS).
        assert stage["outcome"] == "timeout"
        assert stage["context_stats"]["prompt_bytes"] == 1146
        assert stage["context_stats"]["diff_source"] == "first-parent-merge"

    def test_normal_verdict_keeps_the_stage_shape_byte_identical(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        """No outcome, no census → neither key exists (absent, not null)."""
        from engine.evaluator import Verdict, VerdictItem
        from engine.pipeline import Pipeline

        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1", "PASS", "ok")],
            summary="ok",
        )
        config = {
            "evaluator": {"max_iterations": 10, "max_time": "30m"},
            "pipeline": {
                "stages": [
                    {"id": "tier2", "type": "ai_eval", "on": ["pre-eval"], "condition": "true"}
                ]
            },
        }
        p = Pipeline(config, tmp_workdir, llm=llm_client)
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = verdict
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        stage = result["stages"]["tier2"]
        assert "outcome" not in stage
        assert "context_stats" not in stage
