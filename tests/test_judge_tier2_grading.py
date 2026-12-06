"""JUDGE-TIER2-001 — a tier2 grading must survive untrusted bytes and report
per-criterion coverage/cost when a cap ends the run.

Measured on 2026-11-06 (duckbrain SDK-PARITY-001, 5 machine-proven criteria):

* run 7055fae6: tier1 PASS, tier2 INCOMPLETE — "Cap exceeded: Iteration cap
  (250) reached (250.2 used)", ``items=[]``, 9.0M/10M input tokens compacted;
* the 400-iteration re-judge ran 48 minutes, wrote 3.1M tier2 input tokens and
  died in ``command_hygiene.run_bounded`` → ``subprocess._translate_newlines``
  → ``UnicodeDecodeError: 'utf-8' codec can't decode byte 0x93``, after which
  the process hung until it was killed.

So: one non-UTF-8 byte in a tool's output must not end an evaluation, a cap
must name which criteria were graded, and the tokens a run spent must be
visible while it runs and in the ledger even when it dies.
"""

from __future__ import annotations

import json
import logging
import pathlib
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from engine import command_hygiene as ch  # noqa: E402
from engine.eval_cap import EvalCap  # noqa: E402
from engine.evaluator import AgenticEvaluator, Verdict, VerdictItem  # noqa: E402
from engine.llm import LLMClient, LLMResponse  # noqa: E402


@pytest.fixture()
def emit_bad_byte(tmp_path: pathlib.Path) -> str:
    """A command whose stdout carries byte 0x93 (Windows-1252 curly quote)."""
    script = tmp_path / "emit_0x93.py"
    script.write_bytes(
        b'import sys\nsys.stdout.buffer.write(b"pre \\x93 post\\n")\nsys.stdout.buffer.flush()\n'
    )
    return f"{sys.executable} {script}"


# ── AC1: a non-UTF-8 line cannot abort the run ────────────────────────────


class TestUndecodableOutput:
    def test_control_strict_decode_still_raises(self, emit_bad_byte: str) -> None:
        """The falsifier: the PRE-FIX path (strict text=True) still blows up.

        Without this control the test below could pass for the wrong reason —
        a fixture that stopped emitting invalid bytes would make the fix look
        like it works when nothing was being tested.
        """
        with pytest.raises(UnicodeDecodeError):
            subprocess.run(emit_bad_byte.split(), capture_output=True, text=True, check=False)

    def test_run_bounded_returns_replacement_char(self, emit_bad_byte: str) -> None:
        result = ch.run_bounded(emit_bad_byte, timeout=30)
        assert "exception" not in str(result).lower()
        assert result["exit_code"] == 0
        assert "pre " in result["output"] and " post" in result["output"]
        assert "\ufffd" in result["output"], repr(result["output"])

    def test_evaluator_tool_result_carries_replacement_char(
        self, tmp_workdir: str, emit_bad_byte: str
    ) -> None:
        """The evaluation CONTINUES: a tool result, not an exception."""
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        result = ev._tool_run_command(cmd=emit_bad_byte)
        assert isinstance(result, dict)
        assert result.get("exit_code") == 0, result
        assert "\ufffd" in result.get("output", ""), result.get("output")


# ── AC2: a cap names the criteria instead of returning items=[] ───────────


class TestCapVerdictNamesCriteria:
    def test_no_graded_criteria_still_yields_one_item_each(self, tmp_workdir: str) -> None:
        """The measured failure: 250 iterations, items=[] — impossible now."""
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        verdict = ev._extract_partial_verdict(["c0", "c1", "c2"])
        assert len(verdict.items) == 3
        assert [i.status for i in verdict.items] == ["UNVERIFIED"] * 3
        assert verdict.verdict == "INCOMPLETE"
        assert "0 of 3 criteria graded" in verdict.summary
        assert "3 ungraded" in verdict.summary

    def test_cap_verdict_is_never_bare_incomplete(self, tmp_workdir: str) -> None:
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        verdict = ev._cap_verdict(["c0", "c1"], "Iteration cap (250) reached (250.2 used)")
        assert verdict.items, "a cap-hit verdict must carry per-criterion items"
        assert verdict.verdict == "INCOMPLETE"
        assert verdict.summary.startswith("Cap exceeded: Iteration cap (250)")

    def test_graded_and_ungraded_are_both_named(self, tmp_workdir: str) -> None:
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        ev._tool_sandbox_write("verified_0", "PASS — pytest: 1 passed")
        verdict = ev._extract_partial_verdict(["c0", "c1"])
        assert verdict.items[0].status == "PASS"
        assert "graded at iteration" in verdict.items[0].detail
        assert verdict.items[1].status == "UNVERIFIED"
        assert "Not examined" in verdict.items[1].detail
        assert "1 of 2 criteria graded" in verdict.summary

    def test_task_without_criteria_does_not_invent_items(self, tmp_workdir: str) -> None:
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        verdict = ev._cap_verdict([], "Time cap (5s) exceeded")
        assert verdict.items == []
        assert verdict.verdict == "INCOMPLETE"
        assert "Cap exceeded" in verdict.summary


# ── AC3: cost per criterion, visible before and after the cap ─────────────


class TestGradingCostIsVisible:
    def test_each_graded_criterion_carries_its_own_spend(self, tmp_workdir: str) -> None:
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        cap = ev.eval_cap
        cap.iteration_credit = 40.0
        cap.cumulative_input_tokens = 1_500_000
        cap.cumulative_output_tokens = 20_000
        ev._tool_sandbox_write("verified_0", "PASS — first")
        cap.iteration_credit = 90.0
        cap.cumulative_input_tokens = 3_000_000
        cap.cumulative_output_tokens = 45_000
        ev._tool_sandbox_write("verified_1", "FAIL — second")
        verdict = ev._extract_partial_verdict(["c0", "c1"])
        first, second = verdict.items
        assert "1,500,000 in" in first.detail, first.detail
        assert "1,500,000 in" in second.detail, second.detail  # the delta, not the total
        assert "3,000,000 in / 45,000 out over 90.0 iterations" in verdict.summary

    def test_progress_line_is_logged_before_the_cap(self, tmp_workdir: str, caplog) -> None:
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        ev.eval_cap = EvalCap(max_iterations=250, max_input_tokens=10_000_000)
        ev.eval_cap.start()
        ev.eval_cap.iteration_credit = 120.0
        ev.eval_cap.cumulative_input_tokens = 4_000_000
        ev._tool_sandbox_write("verified_0", "PASS — one")
        with caplog.at_level(logging.INFO, logger="gitreins.evaluator"):
            ev._log_grading_progress(121, 250, 5)
        line = [r.getMessage() for r in caplog.records if "Grading progress" in r.getMessage()]
        assert line, [r.getMessage() for r in caplog.records]
        assert "1/5 criteria graded" in line[0]
        assert "4,000,000/10,000,000" in line[0]
        assert "4,000,000 in tokens per graded criterion" in line[0]


# ── AC3 (ledger): the cost row lands even when the run dies ───────────────


class TestUsageRowOnFailedRun:
    def _pipeline(self, workdir: str, llm: LLMClient):
        from engine.pipeline import Pipeline

        config = {
            "pipeline": {
                "stages": [
                    {
                        "id": "tier2",
                        "type": "ai_eval",
                        "on": ["pre-eval"],
                        "condition": "true",
                    }
                ]
            }
        }
        return Pipeline(config, workdir, llm=llm)

    def _usage_rows(self, workdir: str) -> list[dict]:
        path = pathlib.Path(workdir) / ".gitreins" / "usage.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_row_written_when_evaluate_raises(self, tmp_workdir: str, llm_client) -> None:
        p = self._pipeline(tmp_workdir, llm_client)
        cap = SimpleNamespace(
            cumulative_input_tokens=3_100_000,
            cumulative_output_tokens=40_000,
            cumulative_cache_read=900_000,
            cumulative_cache_write=10_000,
        )
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.eval_cap = cap
            mock_eval.return_value.evaluate.side_effect = UnicodeDecodeError(
                "utf-8", b"\x93", 0, 1, "invalid start byte"
            )
            result = p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        assert result["passed"] is False
        rows = self._usage_rows(tmp_workdir)
        assert len(rows) == 1, rows
        assert rows[0]["tokens_in"] == 3_100_000
        assert rows[0]["tokens_out"] == 40_000
        assert rows[0]["step"] == "tier2"
        assert rows[0]["outcome"] == "error"

    def test_row_written_when_a_verdict_lands(self, tmp_workdir: str, llm_client) -> None:
        p = self._pipeline(tmp_workdir, llm_client)
        verdict = MagicMock()
        verdict.verdict = "INCOMPLETE"
        verdict.summary = "Cap exceeded: Iteration cap (250) reached"
        verdict.items = []
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.eval_cap = SimpleNamespace(
                cumulative_input_tokens=9_000_000,
                cumulative_output_tokens=120_000,
                cumulative_cache_read=2_000_000,
                cumulative_cache_write=0,
            )
            mock_eval.return_value.evaluate.return_value = verdict
            p.run({"id": "t1", "title": "x", "criteria": ["c1"]}, trigger="pre-eval")
        rows = self._usage_rows(tmp_workdir)
        assert len(rows) == 1, rows
        assert rows[0]["tokens_in"] == 9_000_000
        assert rows[0]["outcome"] == "graded"

    def test_ephemeral_run_still_writes_nothing(self, tmp_workdir: str, llm_client) -> None:
        """persist_telemetry=False keeps the documented skip (EVID-003)."""
        from engine.pipeline import Pipeline

        p = Pipeline(
            {"pipeline": {"stages": []}}, tmp_workdir, llm=llm_client, persist_telemetry=False
        )
        p._append_judge_usage(
            SimpleNamespace(eval_cap=SimpleNamespace()), "tier2", outcome="graded"
        )
        assert self._usage_rows(tmp_workdir) == []

    def test_cap_error_is_not_double_punctuated(self, tmp_workdir: str) -> None:
        """Cap messages already end with '. ' — the joined summary must not '..'."""
        ev = AgenticEvaluator(LLMClient(), tmp_workdir)
        verdict = ev._cap_verdict(
            ["c0"], "Iteration cap (2) reached (2.2 used). Increase max_iterations."
        )
        assert ".." not in verdict.summary, verdict.summary
        assert verdict.summary.startswith("Cap exceeded: Iteration cap (2) reached")


# ── GR-198: an unparseable verdict reply gets exactly ONE re-ask ──────────


class TestUnparseableVerdictRetry:
    """A reply that yields no parseable structured grading must not end the run
    silently: the loop re-asks once (JSON-only instruction) and uses the retry's
    verdict if it parses; a second failure is terminal INCOMPLETE that names
    both the parse reason and the retry. Nothing here can grade PASS with an
    empty item list — the GR-168 invariant holds on every path."""

    def test_parseable_first_reply_is_not_retried(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """Regression guard: a parseable verdict never triggers the retry."""
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"done"}'
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=verdict_json)) as m:
            verdict = evaluator.evaluate({"id": "t1", "title": "x", "criteria": []})
        assert m.call_count == 1, "a parseable first reply must be graded with one call"
        assert verdict.verdict == "COMPLETE"

    def test_unparseable_reply_is_retried_once_and_retry_wins(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """(a) prose first, JSON second → the retry's verdict is graded, calls == 2."""
        seen: list[list[dict]] = []

        def chat(messages, **kwargs):
            seen.append(list(messages))
            if len(seen) == 1:
                return LLMResponse(content="After reviewing, all criteria pass.")
            return LLMResponse(
                content=(
                    '{"verdict":"COMPLETE","items":'
                    '[{"criterion":"c1","status":"PASS","detail":"tests pass"}],'
                    '"summary":"graded on retry"}'
                )
            )

        with patch.object(llm_client, "chat", side_effect=chat) as m:
            verdict = evaluator.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert m.call_count == 2, "the grading prompt must be sent exactly twice"
        # The re-ask repeats the grading conversation plus the JSON-only nudge.
        assert "JSON" in seen[1][-1]["content"], seen[1][-1]["content"]
        assert m.call_args_list[1].kwargs.get("tools") is None
        assert verdict.verdict == "COMPLETE"
        assert [i.status for i in verdict.items] == ["PASS"]
        assert "graded on retry" in verdict.summary

    def test_both_replies_unparseable_terminal_incomplete(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """(b) prose twice → terminal INCOMPLETE naming the parse reason AND the retry."""

        def chat(messages, **kwargs):
            return LLMResponse(content="After reviewing, all criteria pass.")

        with patch.object(llm_client, "chat", side_effect=chat) as m:
            verdict = evaluator.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert m.call_count == 2, "exactly one re-ask — never a loop"
        assert verdict.verdict == "INCOMPLETE"
        assert verdict.verdict != "COMPLETE"
        assert all(i.status != "PASS" for i in verdict.items)
        assert "no JSON object found" in verdict.summary
        assert "after 1 retry" in verdict.summary

    def test_retry_transport_error_degrades_to_incomplete(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """A raise in the retry call must not propagate — INCOMPLETE, reason recorded."""
        calls = {"n": 0}

        def chat(messages, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return LLMResponse(content='{"verdict": "COMPLETE", "items": [}')
            raise RuntimeError("connection reset by peer")

        with patch.object(llm_client, "chat", side_effect=chat):
            verdict = evaluator.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert calls["n"] == 2
        assert verdict.verdict == "INCOMPLETE"
        assert "JSON parse failed" in verdict.summary
        assert "retry LLM call failed" in verdict.summary
        assert "after 1 retry" in verdict.summary


# ── GR-175: the review scope line, snapshotted ─────────────────────────────


class TestReviewScopeSummarySnapshot:
    """GR-175: the rendered summary states the review scope on ONE line, for
    each scope value. The golden lines below are the committed snapshot — a
    wording change breaks the snapshot here instead of drifting silently into
    every verdict consumers read.
    axiom:trace work_item=GR-175
    """

    _SNAPSHOT = {
        "repo-read": "Review scope: repo-read (whole worktree; criteria source: task)",
        "diff-only": (
            "Review scope: diff-only (changed files plus mapped tests and common config; "
            "criteria source: task)"
        ),
        "diff-only-excluding-tests": (
            "Review scope: diff-only (changed files, excluding tests; criteria source: task+derived)"
        ),
    }

    @staticmethod
    def _summary(scope: str, excludes: list[str], items: list) -> str:
        from engine.judge import JudgeResult

        verdict = Verdict(verdict="COMPLETE", items=items, summary="all good")
        result = JudgeResult(task_id="GR-175", passed=True, tier2=verdict, verdict=verdict)
        result.review_scope, result.scope_excludes = scope, excludes
        return result.summary

    @pytest.mark.parametrize("scope", ["repo-read", "diff-only"])
    def test_scope_line_snapshot(self, scope: str) -> None:
        summary = self._summary(scope, [], [VerdictItem("c1", "PASS", "ok")])
        scope_lines = [ln for ln in summary.splitlines() if "Review scope" in ln]
        assert len(scope_lines) == 1, summary
        assert scope_lines[0] == self._SNAPSHOT[scope], scope_lines[0]

    def test_excluding_scope_snapshot(self) -> None:
        summary = self._summary(
            "diff-only",
            ["tests"],
            [VerdictItem("c1", "PASS", "ok"), VerdictItem("c2", "FAIL", "unreached", derived=True)],
        )
        scope_lines = [ln for ln in summary.splitlines() if "Review scope" in ln]
        assert len(scope_lines) == 1, summary
        assert scope_lines[0] == self._SNAPSHOT["diff-only-excluding-tests"], scope_lines[0]


# ── GR-205: rubric-decomposed grading (PROMETHEUS-2 pattern) ────────────────


class TestRubricBands:
    """GR-205: every graded criterion carries a named score band (closed
    vocabulary, PROMETHEUS-2 pattern — the grade cites the band it matched
    rather than a holistic PASS), each criterion's explanation is serialised
    AHEAD of its verdict, and the band only reaches the persisted surfaces
    when it exists (absent, never empty)."""

    def test_vocabulary_is_closed(self) -> None:
        from engine.evaluator import RUBRIC_BANDS

        assert set(RUBRIC_BANDS) == {"pass", "fail", "partial", "not_verifiable"}

    def test_every_band_is_accepted(self) -> None:
        from engine.evaluator import RUBRIC_BANDS, validate_rubric_band

        for band in RUBRIC_BANDS:
            assert validate_rubric_band(band) == band

    def test_unknown_band_is_rejected_never_coerced(self) -> None:
        from engine.evaluator import validate_rubric_band

        for bad in ("excellent", "PASS", "Pass", "", "  ", "succès", None, 3, True):
            with pytest.raises(ValueError):
                validate_rubric_band(bad)

    def test_parsed_items_carry_their_band(self, evaluator: AgenticEvaluator) -> None:
        verdict_json = (
            '{"verdict":"COMPLETE","items":['
            '{"criterion":"c1","status":"PASS","band":"pass","detail":"ok"},'
            '{"criterion":"c2","status":"FAIL","band":"partial","detail":"half"},'
            '{"criterion":"c3","status":"NOT_VERIFIABLE","band":"not_verifiable","detail":"ui"}'
            '],"summary":"s"}'
        )
        verdict, reason = evaluator._try_parse_verdict(verdict_json)
        assert verdict is not None, reason
        assert [i.rubric_band for i in verdict.items] == ["pass", "partial", "not_verifiable"]

    def test_unknown_band_in_reply_fails_closed(self, evaluator: AgenticEvaluator) -> None:
        """An unknown band in a model reply is REFUSED: the whole reply
        becomes unparseable (fail closed, reason named), never silently
        coerced."""
        verdict_json = (
            '{"verdict":"COMPLETE","items":['
            '{"criterion":"c1","status":"PASS","band":"excellent","detail":"ok"}'
            '],"summary":"s"}'
        )
        verdict, reason = evaluator._try_parse_verdict(verdict_json)
        assert verdict is None
        assert "excellent" in (reason or ""), reason

    def test_status_band_matrix_fails_closed(self, evaluator: AgenticEvaluator) -> None:
        allowed = {
            "PASS": {"pass"},
            "FAIL": {"fail", "partial"},
            "NOT_VERIFIABLE": {"not_verifiable"},
        }
        for status, valid_bands in allowed.items():
            for band in ("pass", "fail", "partial", "not_verifiable"):
                reply = json.dumps(
                    {
                        "verdict": "COMPLETE",
                        "items": [
                            {
                                "criterion": "c1",
                                "status": status,
                                "band": band,
                                "detail": "evidence",
                            }
                        ],
                    }
                )
                verdict, reason = evaluator._try_parse_verdict(reply)
                if band in valid_bands:
                    assert verdict is not None, (status, band, reason)
                else:
                    assert verdict is None, (status, band)
                    assert status in reason and band in reason

    def test_pipeline_summary_cites_each_band(self, tmp_workdir: str, llm_client) -> None:
        pipeline = TestUsageRowOnFailedRun()._pipeline(tmp_workdir, llm_client)
        verdict = Verdict(
            verdict="INCOMPLETE",
            items=[
                VerdictItem("c1", "PASS", "ok", rubric_band="pass"),
                VerdictItem("c2", "FAIL", "missing", rubric_band="partial"),
                VerdictItem("c3", "PASS", "legacy"),
            ],
            summary="graded",
        )
        with patch("engine.evaluator.AgenticEvaluator") as mock_eval:
            mock_eval.return_value.evaluate.return_value = verdict
            result = pipeline.run(
                {"id": "t1", "title": "x", "criteria": ["c1", "c2", "c3"]}, trigger="pre-eval"
            )
        stage = result["stages"]["tier2"]
        assert "c1 [band: pass]" in stage["summary"]
        assert "c2 [band: partial]" in stage["summary"]
        assert "c3 [band:" not in stage["summary"]
        assert "c1 [band: pass]" in stage["steps"][0]["output"]
        assert "rubric_band" not in stage["steps"][0]["data"]["items"][2]

    def test_absent_band_keeps_historical_shape(self) -> None:
        """A band-less item serialises exactly the historical shape (the
        rubric_band key is absent, never empty) — pre-existing verdicts stay
        byte-identical."""
        from engine.persist import _verdict_item_dict

        d = _verdict_item_dict(VerdictItem("c1", "PASS", "ok"))
        assert list(d.keys()) == ["criterion", "status", "detail"]
        assert "rubric_band" not in d

    def test_explanation_is_serialised_before_verdict(self) -> None:
        """The explanation (detail) is serialised BEFORE the verdict
        (status), with the band in between — asserted order, not assumed."""
        from engine.persist import _verdict_item_dict

        d = _verdict_item_dict(VerdictItem("c1", "PASS", "ok", rubric_band="pass"))
        keys = list(d.keys())
        assert keys == ["criterion", "detail", "rubric_band", "status"]
        assert keys.index("detail") < keys.index("status")

    def test_status_dict_carries_band_with_same_order(self, tmp_path: pathlib.Path) -> None:
        from engine.judge import JudgeResult, judge_result_to_dict

        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1", "FAIL", "ok", rubric_band="partial")],
            summary="s",
        )
        result = JudgeResult(task_id="t1", passed=True, tier2=verdict, verdict=verdict)
        d = judge_result_to_dict("t1", str(tmp_path), result)
        item = d["items"][0]
        keys = list(item.keys())
        assert keys.index("detail") < keys.index("status")
        assert item["rubric_band"] == "partial"

    def test_summary_cites_the_band(self) -> None:
        from engine.judge import JudgeResult

        verdict = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1", "FAIL", "ok", rubric_band="partial")],
            summary="s",
        )
        result = JudgeResult(task_id="t1", passed=True, tier2=verdict, verdict=verdict)
        assert "[band: partial]" in result.summary, result.summary

    def test_summary_without_band_is_unchanged(self) -> None:
        from engine.judge import JudgeResult

        verdict = Verdict(verdict="COMPLETE", items=[VerdictItem("c1", "PASS", "ok")], summary="s")
        result = JudgeResult(task_id="t1", passed=True, tier2=verdict, verdict=verdict)
        assert "  ✓ c1: ok" in result.summary, result.summary
        assert "band" not in result.summary

    def test_pipeline_roundtrip_keeps_the_band(self) -> None:
        """The band survives step serialization and verdict reconstruction."""
        from engine.judge import _find_pipeline_verdict
        from engine.pipeline import _verdict_item_data

        data = _verdict_item_data(VerdictItem("c1", "FAIL", "ok", rubric_band="fail"))
        assert data["rubric_band"] == "fail"
        verdict = _find_pipeline_verdict(
            {
                "stages": {
                    "tier2": {
                        "steps": [
                            {"data": {"verdict": "COMPLETE", "items": [data], "summary": "s"}}
                        ]
                    }
                }
            }
        )
        assert verdict is not None
        assert verdict.items[0].rubric_band == "fail"

    def test_pipeline_item_without_band_keeps_historical_shape(self) -> None:
        from engine.pipeline import _verdict_item_data

        data = _verdict_item_data(VerdictItem("c1", "PASS", "ok"))
        assert list(data.keys()) == ["criterion", "status", "detail"]
        assert "rubric_band" not in data
