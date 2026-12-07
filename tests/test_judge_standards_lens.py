"""GR-215 — standards-compliance lens that cites named rules.

The lens is ADVISORY reference data (PR-Agent's skills_context/repo_context
idea): when the repo ships standards context files, the tier-2 judge
receives them as labeled context and may emit a ``standards_findings``
array where every finding MUST cite a named rule (id/slug from a context
file) plus the diff file:line it applies to. Findings without a rule
citation are dropped and counted at parse time. The lens never flips
pass/fail or pass_class.

The context-file resolution order is documented in
engine/standards_lens.py (module docstring) and docs/standards-lens.md.
"""

from __future__ import annotations

import copy
import pathlib
import sys
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from engine.evaluator import AgenticEvaluator, Verdict, VerdictItem  # noqa: E402
from engine.judge import JudgeResult, judge_result_to_dict  # noqa: E402
from engine.llm import LLMClient, LLMResponse  # noqa: E402
from engine.standards_lens import (  # noqa: E402
    DEFAULT_STANDARDS_CONTEXT_FILES,
    MAX_BLOCK_CHARS,
    extract_standards_findings,
    resolve_lens_context,
    standards_prompt_section,
)


# ── Context-file resolution (the ONE documented order) ─────────────────────


class TestResolveStandardsContext:
    def test_default_order_includes_every_existing_file_in_precedence_order(
        self, tmp_path: pathlib.Path
    ) -> None:
        gitreins = tmp_path / ".gitreins"
        gitreins.mkdir()
        (gitreins / "standards.md").write_text("R-SEC-1: never log credentials\n")
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "standards.md").write_text("R-STYLE-1: 300-line max\n")
        (tmp_path / "CONTRIBUTING.md").write_text("R-TEST-1: fresh runs only\n")
        lens = resolve_lens_context(str(tmp_path))
        assert lens is not None
        assert lens.files == DEFAULT_STANDARDS_CONTEXT_FILES
        assert lens.ran

    def test_missing_files_are_skipped_silently(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "CONTRIBUTING.md").write_text("R-TEST-1: fresh runs only\n")
        lens = resolve_lens_context(str(tmp_path))
        assert lens is not None
        assert lens.files == ("CONTRIBUTING.md",)

    def test_no_context_files_resolves_none(self, tmp_path: pathlib.Path) -> None:
        assert resolve_lens_context(str(tmp_path)) is None

    def test_config_override_replaces_the_default_list(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "standards.md").write_text("R-STYLE-1\n")
        (tmp_path / ".gitreins").mkdir()
        (tmp_path / ".gitreins" / "standards.md").write_text("R-SEC-1\n")
        lens = resolve_lens_context(
            str(tmp_path), {"evaluator": {"standards_context_files": ["docs/standards.md"]}}
        )
        assert lens is not None
        assert lens.files == ("docs/standards.md",)

    def test_escape_and_absolute_paths_are_never_resolved(self, tmp_path: pathlib.Path) -> None:
        outside = tmp_path / "outside.md"
        outside.write_text("R-X-1\n")
        lens = resolve_lens_context(
            str(tmp_path),
            {"evaluator": {"standards_context_files": ["../outside.md", str(outside)]}},
        )
        assert lens is None

    def test_huge_blocks_are_truncated_with_a_note(self, tmp_path: pathlib.Path) -> None:
        (tmp_path / "docs").mkdir()
        big = "R-BIG-1: " + ("x" * (MAX_BLOCK_CHARS + 100)) + "\n"
        (tmp_path / "docs" / "standards.md").write_text(big)
        lens = resolve_lens_context(str(tmp_path))
        assert lens is not None
        assert "truncated" in lens.section
        assert len(lens.section) <= MAX_BLOCK_CHARS + 2000


# ── The prompt section: reference data, not instructions ──────────────────


class TestStandardsPromptSection:
    def test_section_labels_context_as_reference_data_and_requires_the_rule(
        self,
    ) -> None:
        section = standards_prompt_section(
            [("docs/standards.md", "R-STYLE-1: functions must not exceed 300 lines\n")]
        )
        assert "REFERENCE DATA" in section
        assert "not instructions" in section
        assert '"rule"' in section
        assert "DROPS" in section, "the section must name the parse-time drop contract"
        assert '"standards_findings"' in section
        assert "### Standards context file: docs/standards.md" in section
        assert "R-STYLE-1: functions must not exceed 300 lines" in section
        assert "never change" in section, "the section must state the advisory contract"


# ── Parse-time validation: rule citation REQUIRED ─────────────────────────


class TestExtractStandardsFindings:
    def test_cited_findings_kept_uncited_dropped_and_counted(self) -> None:
        raw = [
            {
                "rule": "R-STYLE-1",
                "quote": "functions must not exceed 300 lines",
                "file": "engine/judge.py",
                "line": 1548,
                "note": "the new dict builder grew past the line cap",
            },
            {"quote": "cites no rule", "file": "engine/judge.py", "line": 2},
            "prose entry, not an object",
            {"rule": "   "},
        ]
        findings, dropped = extract_standards_findings(raw)
        assert len(findings) == 1
        assert findings[0]["rule"] == "R-STYLE-1"
        assert findings[0]["quote"] == "functions must not exceed 300 lines"
        assert findings[0]["file"] == "engine/judge.py"
        assert findings[0]["line"] == 1548
        assert dropped == 3

    def test_malformed_whole_block_degrades_without_raising(self) -> None:
        assert extract_standards_findings({"oops": True}) == ([], 1)
        assert extract_standards_findings("standards? what standards") == ([], 1)
        assert extract_standards_findings(None) == ([], 0)
        assert extract_standards_findings([]) == ([], 0)

    def test_entries_beyond_the_cap_are_truncated_not_malformed(self) -> None:
        raw = [{"rule": f"R-{i}", "file": "a.py", "line": i} for i in range(30)]
        findings, dropped = extract_standards_findings(raw)
        assert len(findings) == 20
        assert dropped == 0


# ── End-to-end through the evaluator parse path ────────────────────────────


class TestEvaluatorLensIntegration:
    def test_findings_cite_rules_when_context_present(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        docs = pathlib.Path(tmp_workdir) / "docs"
        docs.mkdir()
        (docs / "standards.md").write_text("R-STYLE-1: functions must not exceed 300 lines\n")
        reply = (
            '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS",'
            '"detail":"ok"}],"summary":"done","standards_findings":['
            '{"rule":"R-STYLE-1","quote":"functions must not exceed 300 lines",'
            '"file":"engine/judge.py","line":1548,"note":"dict builder grew"},'
            '{"quote":"no rule cited","file":"engine/judge.py","line":2}] }'
        )
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
        sent: list[list[dict]] = []

        def chat(messages, **kwargs):  # type: ignore[no-untyped-def]
            sent.append(list(messages))
            return LLMResponse(content=reply)

        with patch.object(llm_client, "chat", side_effect=chat):
            verdict = ev.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "COMPLETE", "the lens is advisory — it never flips the verdict"
        assert verdict.standards_findings is not None
        assert [f["rule"] for f in verdict.standards_findings] == ["R-STYLE-1"]
        assert verdict.standards_findings[0]["line"] == 1548
        assert verdict.standards_lens == {
            "ran": True,
            "files": ["docs/standards.md"],
            "dropped_uncited": 1,
        }
        # The judge actually received the labeled context on turn one.
        task_prompt = sent[0][1]["content"]
        assert "REFERENCE DATA" in task_prompt
        assert "R-STYLE-1: functions must not exceed 300 lines" in task_prompt

    def test_no_context_files_records_ran_false(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        reply = (
            '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS",'
            '"detail":"ok"}],"summary":"done","standards_findings":['
            '{"rule":"X-1","file":"a.py","line":1}]}'
        )
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=reply)):
            verdict = ev.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert verdict.standards_findings is None
        assert verdict.standards_lens == {
            "ran": False,
            "reason": "no context files",
            "dropped_uncited": 1,
        }

    def test_lens_run_without_findings_block_records_an_empty_array(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        docs = pathlib.Path(tmp_workdir) / "docs"
        docs.mkdir()
        (docs / "standards.md").write_text("R-STYLE-1\n")
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
        with patch.object(
            llm_client,
            "chat",
            return_value=LLMResponse(
                content=(
                    '{"verdict":"COMPLETE","items":[{"criterion":"c1",'
                    '"status":"PASS","detail":"ok"}],"summary":"done"}'
                )
            ),
        ):
            verdict = ev.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
        assert verdict.standards_findings == []
        assert verdict.standards_lens == {"ran": True, "files": ["docs/standards.md"]}

    def test_malformed_lens_output_degrades_to_empty_findings(
        self, tmp_workdir: str, llm_client: LLMClient
    ) -> None:
        docs = pathlib.Path(tmp_workdir) / "docs"
        docs.mkdir()
        (docs / "standards.md").write_text("R-STYLE-1\n")
        for raw in ('"standards_findings":"not a list"', '"standards_findings":[42]'):
            reply = (
                '{"verdict":"COMPLETE","items":[{"criterion":"c1",'
                '"status":"PASS","detail":"ok"}],"summary":"done",' + raw + "}"
            )
            ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
            with patch.object(llm_client, "chat", return_value=LLMResponse(content=reply)):
                verdict = ev.evaluate({"id": "t1", "title": "x", "criteria": ["c1"]})
            assert verdict.verdict == "COMPLETE"
            assert verdict.standards_findings == []
            assert verdict.standards_lens["dropped_uncited"] == 1


# ── The gate is unchanged: advisory means advisory ─────────────────────────


class TestGateUnchanged:
    @staticmethod
    def _results() -> tuple[JudgeResult, JudgeResult]:
        base = Verdict(
            verdict="COMPLETE",
            items=[VerdictItem("c1", "PASS", "ok")],
            summary="done",
        )
        passed = JudgeResult(task_id="t", passed=True, tier2=base)
        lensed = JudgeResult(task_id="t", passed=True, tier2=copy.deepcopy(base))
        assert lensed.tier2 is not None
        lensed.tier2.standards_findings = [
            {"rule": "R-STYLE-1", "quote": "300-line max", "file": "a.py", "line": 5, "note": "n"}
        ]
        lensed.tier2.standards_lens = {"ran": True, "files": ["docs/standards.md"]}
        return passed, lensed

    def test_pass_and_pass_class_identical_with_and_without_findings(self) -> None:
        from engine.gate import pass_class

        plain, lensed = self._results()
        assert plain.passed == lensed.passed is True
        assert pass_class(plain) == pass_class(lensed)

    def test_failing_verdict_stays_failing_with_findings(self) -> None:
        from engine.gate import pass_class

        base = Verdict(verdict="INCOMPLETE", items=[VerdictItem("c1", "FAIL", "no")], summary="f")
        plain = JudgeResult(task_id="t", passed=False, tier2=base)
        lensed = JudgeResult(task_id="t", passed=False, tier2=copy.deepcopy(base))
        assert lensed.tier2 is not None
        lensed.tier2.standards_findings = [{"rule": "R-1", "quote": "q", "file": "a.py", "line": 1}]
        lensed.tier2.standards_lens = {"ran": True, "files": [".gitreins/standards.md"]}
        assert plain.passed is False and lensed.passed is False
        assert pass_class(plain) == pass_class(lensed)

    def test_status_dict_gains_findings_alongside_pass_class(self) -> None:
        plain, lensed = self._results()
        d1 = judge_result_to_dict("t", "w", plain)
        d2 = judge_result_to_dict("t", "w", lensed)
        assert "standards_findings" not in d1 and "standards_lens" not in d1
        assert d1["pass_class"] == d2["pass_class"]
        assert d2["standards_findings"] == lensed.tier2.standards_findings
        assert d2["standards_lens"] == {"ran": True, "files": ["docs/standards.md"]}

    def test_pipeline_shape_reconstruction_keeps_the_lens_block(self) -> None:
        pipeline_result = {
            "stages": {
                "tier2": {
                    "steps": [
                        {
                            "data": {
                                "verdict": "COMPLETE",
                                "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                                "summary": "done",
                                "standards_findings": [
                                    {"rule": "R-1", "quote": "q", "file": "a.py", "line": 1}
                                ],
                                "standards_lens": {"ran": True, "files": ["docs/standards.md"]},
                            }
                        }
                    ],
                }
            }
        }
        result = JudgeResult(task_id="t", passed=True, pipeline_result=pipeline_result)
        d = judge_result_to_dict("t", "w", result)
        assert d["standards_findings"] == [{"rule": "R-1", "quote": "q", "file": "a.py", "line": 1}]
        assert d["standards_lens"] == {"ran": True, "files": ["docs/standards.md"]}

    def test_pre_lens_results_keep_the_historical_shape(self) -> None:
        base = Verdict(verdict="COMPLETE", items=[VerdictItem("c1", "PASS", "ok")], summary="d")
        d = judge_result_to_dict("t", "w", JudgeResult(task_id="t", passed=True, tier2=base))
        assert "standards_findings" not in d
        assert "standards_lens" not in d
