"""
Tests for GR-207 — flat judge fan-out with per-sub-judge tool allowlists.

The existing panel (engine.judge.run_judge_panel) fans out isolated concern
sub-judges by role. These tests pin the additive `judge_subagents` config
surface:
  - a configured sub-agent judge advertises ONLY its allowlisted tool schemas;
  - an unconfigured member gets the full historical tool set;
  - an off-allowlist tool call is rejected at the dispatch boundary with a
    typed error and its handler never executes (and the rejected call still
    lands in the GR-179 run record);
  - unknown roles / unknown tools / malformed mappings fail closed with a
    NOT_VERIFIABLE verdict naming the exact reason;
  - the fan-out is strictly depth-1: a member's evaluate() never receives the
    subagent config, so no panel can recursively spawn another panel.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

from engine.evaluator import AgenticEvaluator, Verdict, VerdictItem
from engine.judge import _PANEL_CRITERIA, run_judge_panel
from engine.llm import LLMClient, LLMResponse, ToolCall

_TOOL_SCHEMA_NAMES = lambda tools: sorted(t["function"]["name"] for t in tools)  # noqa: E731


def _full_tool_names() -> list[str]:
    """The historical (unconfigured) advertised tool set: every schema except
    read_static_analysis, which is filtered unless the config enables it."""
    from engine.evaluator import EVALUATOR_TOOLS

    return sorted(
        t["function"]["name"]
        for t in EVALUATOR_TOOLS
        if t["function"]["name"] != "read_static_analysis"
    )


class TestToolAllowlistConstruction:
    def test_none_keeps_historical_full_tool_set(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
        assert evaluator._tool_allowlist is None

    def test_allowlist_normalizes_to_frozenset_of_strings(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = AgenticEvaluator(
            llm_client, tmp_workdir, max_iterations=5, tool_allowlist=["read_file", "sandbox_write"]
        )
        assert evaluator._tool_allowlist == frozenset({"read_file", "sandbox_write"})


class TestToolSchemaFiltering:
    """The advertised tool schemas narrow to the allowlist (and only there)."""

    @staticmethod
    def _run(llm_client: LLMClient, tmp_workdir: str, allowlist) -> list[list[str]]:
        captured: list[list[str] | None] = []

        def chat(messages, tools=None, max_tokens=None):
            captured.append(None if tools is None else _TOOL_SCHEMA_NAMES(tools))
            return LLMResponse(
                content='{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"ok"}],"summary":"ok"}'
            )

        evaluator = AgenticEvaluator(
            llm_client, tmp_workdir, max_iterations=5, tool_allowlist=allowlist
        )
        with patch.object(llm_client, "chat", side_effect=chat):
            verdict = evaluator.evaluate({"id": "t", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "COMPLETE"
        return captured

    def test_configured_member_advertises_only_allowlisted_tools(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        captured = self._run(llm_client, tmp_workdir, ("read_file", "sandbox_write"))
        tool_calls = [entry for entry in captured if entry is not None]
        assert tool_calls, "evaluate() never advertised tool schemas to the LLM"
        for names in tool_calls:
            assert sorted(names) == ["read_file", "sandbox_write"]

    def test_unconfigured_member_advertises_full_historical_set(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        captured = self._run(llm_client, tmp_workdir, None)
        tool_calls = [entry for entry in captured if entry is not None]
        assert tool_calls, "evaluate() never advertised tool schemas to the LLM"
        expected = _full_tool_names()
        for names in tool_calls:
            assert sorted(names) == expected


class TestDispatchBoundary:
    """An off-allowlist call is rejected before any handler runs."""

    def _allowlisted_evaluator(self, llm_client: LLMClient, tmp_workdir: str) -> AgenticEvaluator:
        return AgenticEvaluator(
            llm_client, tmp_workdir, max_iterations=5, tool_allowlist=("read_file",)
        )

    def test_execute_tool_with_dedup_rejects_off_allowlist_call_without_running_handler(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = self._allowlisted_evaluator(llm_client, tmp_workdir)
        tc = ToolCall(id="t1", name="sandbox_write", arguments={"key": "k", "content": "x"})
        with patch.object(AgenticEvaluator, "_tool_sandbox_write") as handler:
            result, was_dup = evaluator._execute_tool_with_dedup(tc)
        handler.assert_not_called()
        assert was_dup is False
        assert result["error"].startswith("TOOL_NOT_ALLOWED")
        assert "sandbox_write" in result["error"]
        assert "read_file" in result["error"]

    def test_execute_tool_rejects_off_allowlist_call_directly(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = self._allowlisted_evaluator(llm_client, tmp_workdir)
        tc = ToolCall(id="t2", name="run_command", arguments={"cmd": "echo hi"})
        with patch.object(AgenticEvaluator, "_tool_run_command") as handler:
            result = evaluator._execute_tool(tc)
        handler.assert_not_called()
        assert result["error"].startswith("TOOL_NOT_ALLOWED")

    def test_on_allowlist_call_still_runs_handler(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = self._allowlisted_evaluator(llm_client, tmp_workdir)
        tc = ToolCall(id="t3", name="read_file", arguments={"path": "x.txt"})
        with patch.object(
            AgenticEvaluator, "_tool_read_file", return_value={"content": "data"}
        ) as handler:
            result, was_dup = evaluator._execute_tool_with_dedup(tc)
        handler.assert_called_once()
        assert result == {"content": "data"}
        assert was_dup is False

    def test_rejected_call_lands_in_run_record(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """The rejection rides the normal loop path, so the GR-179 run record
        captures the rejected call instead of silently dropping it."""
        evaluator = self._allowlisted_evaluator(llm_client, tmp_workdir)
        responses = [
            LLMResponse(
                content="sneaking a write",
                tool_calls=[
                    ToolCall(id="t1", name="sandbox_write", arguments={"key": "k", "content": "x"})
                ],
            ),
            LLMResponse(
                content='{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"ok"}],"summary":"ok"}'
            ),
        ]
        with patch.object(llm_client, "chat", side_effect=responses):
            verdict = evaluator.evaluate({"id": "t", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "COMPLETE"
        records = [json.loads(line) for line in evaluator._tool_record]
        rejected = [r for r in records if r["tool"] == "sandbox_write"]
        assert len(rejected) == 1
        assert "TOOL_NOT_ALLOWED" in rejected[0]["result"]["error"]
        # The handler never executed: the sandbox stayed empty.
        assert evaluator._sandbox == {}


class TestPanelMemberAllowlists:
    def _config(self, tmp_workdir, roles, subagents=None):
        config = {
            "judge_panel": roles,
            "review": {"second_pass": False},
            "evaluator": {"prescreen": False},
            "pipeline": {
                "stages": [
                    {"id": "tier2", "type": "ai_eval", "on": ["pre-eval"], "condition": "true"}
                ]
            },
        }
        if subagents is not None:
            config["judge_subagents"] = subagents
        path = Path(tmp_workdir) / ".gitreins" / "config.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(yaml.safe_dump(config))

    def test_per_role_allowlist_reaches_panel_members(self, judge, tmp_workdir) -> None:
        from engine.task_manager import Task

        self._config(
            tmp_workdir,
            ["criteria", "security", "trace"],
            subagents={"security": {"tools": ["read_file", "sandbox_write"]}},
        )
        calls = []

        def evaluate(evaluator, scoped):
            role = scoped["_overlay_instructions"][-1].split()[2].rstrip(".")
            calls.append((role, evaluator._tool_allowlist))
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        with patch.object(AgenticEvaluator, "evaluate", evaluate):
            judge.evaluate_task(Task(id="panel", title="test", criteria=["c1"]))
        assert [role for role, _ in calls] == ["criteria", "security", "trace"]
        allowlist_by_role = dict(calls)
        # The configured role gets its allowlist...
        assert allowlist_by_role["security"] == frozenset({"read_file", "sandbox_write"})
        # ...every unconfigured role keeps the exact historical behavior.
        assert allowlist_by_role["criteria"] is None
        assert allowlist_by_role["trace"] is None

    def test_criteria_allowlist_replaces_the_prebuilt_first_member(
        self, judge, tmp_workdir
    ) -> None:
        """The first member keeps the prebuilt evaluator ONLY when it has no
        allowlist — with one configured it is factory-built like the others."""
        from engine.task_manager import Task

        self._config(tmp_workdir, ["criteria", "security"])
        # INT-FLAKE-14: hold the evaluator OBJECTS, not id() addresses. A dead
        # object's address is reused by CPython, so id() from the first panel
        # can equal id() of a later, unrelated instance under load; keeping
        # strong references makes `is not` an identity-stable comparison.
        seen_plain: dict[str, AgenticEvaluator] = {}

        def evaluate_plain(evaluator, scoped):
            role = scoped["_overlay_instructions"][-1].split()[2].rstrip(".")
            seen_plain[role] = evaluator
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        with patch.object(AgenticEvaluator, "evaluate", evaluate_plain):
            judge.evaluate_task(Task(id="panel2", title="test", criteria=["c1"]))

        self._config(
            tmp_workdir,
            ["criteria", "security"],
            subagents={"criteria": {"tools": ["read_file"]}},
        )
        seen_cfg: dict[str, AgenticEvaluator] = {}

        def evaluate_cfg(evaluator, scoped):
            role = scoped["_overlay_instructions"][-1].split()[2].rstrip(".")
            seen_cfg[role] = evaluator
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        with patch.object(AgenticEvaluator, "evaluate", evaluate_cfg):
            judge.evaluate_task(Task(id="panel3", title="test", criteria=["c1"]))

        # Historical run sanity: the criteria member is the prebuilt Judge
        # evaluator, distinct from the factory-built security member.
        assert seen_plain["criteria"] is not seen_plain["security"]
        assert seen_plain["criteria"]._tool_allowlist is None
        # With a criteria allowlist the criteria member is a DIFFERENT,
        # factory-built instance — the allowlist could not have reached the
        # prebuilt evaluator any other way. Field equality (INT-FLAKE-14) is
        # identity-stable where a reused id() address is not.
        assert seen_cfg["criteria"] is not seen_plain["criteria"]
        assert seen_cfg["criteria"]._tool_allowlist == frozenset({"read_file"})


class TestSubagentConfigFailClosed:
    """Malformed judge_subagents config never passes a panel."""

    @staticmethod
    def _run(tmp_workdir, panel, subagents):
        llm = LLMClient(base_url="https://test.local/v1", api_key="k")
        evaluator = AgenticEvaluator(llm, tmp_workdir, max_iterations=5)
        factory = MagicMock()
        factory.side_effect = lambda *args, **kwargs: AgenticEvaluator(
            llm, tmp_workdir, max_iterations=5
        )
        seen: list = []

        def evaluate(evaluator, scoped):
            seen.append(scoped)
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        with patch.object(AgenticEvaluator, "evaluate", evaluate):
            verdict = run_judge_panel(
                evaluator,
                {"id": "t", "title": "x", "criteria": ["c1"]},
                panel,
                factory,
                judge_subagents=subagents,
            )
        return verdict, factory, seen

    def test_unknown_role_fails_closed(self, tmp_workdir):
        verdict, factory, seen = self._run(
            tmp_workdir, ["criteria", "security"], {"trace": {"tools": ["read_file"]}}
        )
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "unknown role 'trace'" in verdict.summary
        factory.assert_not_called()
        assert seen == []

    def test_unknown_tool_name_fails_closed(self, tmp_workdir):
        verdict, factory, seen = self._run(
            tmp_workdir,
            ["criteria", "security"],
            {"security": {"tools": ["read_file", "nuclear_launch"]}},
        )
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "unknown tool name(s) ['nuclear_launch']" in verdict.summary
        factory.assert_not_called()
        assert seen == []

    def test_non_mapping_config_fails_closed(self, tmp_workdir):
        verdict, _, _ = self._run(tmp_workdir, ["criteria"], ["security"])
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "expected a mapping" in verdict.summary

    def test_tools_not_a_list_fails_closed(self, tmp_workdir):
        verdict, _, seen = self._run(
            tmp_workdir, ["criteria"], {"criteria": {"tools": "read_file"}}
        )
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "'tools' must be a non-empty list" in verdict.summary
        assert seen == []

    def test_unexpected_mapping_key_fails_closed(self, tmp_workdir):
        verdict, _, _ = self._run(
            tmp_workdir,
            ["criteria"],
            {"criteria": {"tools": ["read_file"], "write_tools": ["sandbox_write"]}},
        )
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "only 'tools' is supported" in verdict.summary

    def test_subagents_without_panel_fails_closed(self, tmp_workdir):
        verdict, factory, _ = self._run(tmp_workdir, None, {"criteria": {"tools": ["read_file"]}})
        assert verdict.verdict == "NOT_VERIFIABLE"
        assert "without a valid judge_panel" in verdict.summary
        factory.assert_not_called()

    def test_empty_subagent_mapping_is_historical(self, tmp_workdir):
        verdict, _, seen = self._run(tmp_workdir, ["criteria"], {})
        assert verdict.verdict == "COMPLETE"
        assert len(seen) == 1

    def test_valid_config_passes_validation_and_dispatches(self, tmp_workdir) -> None:
        verdict, _, seen = self._run(
            tmp_workdir, ["criteria", "security"], {"security": {"tools": ["read_file"]}}
        )
        assert verdict.verdict == "COMPLETE"
        assert len(seen) == 2
        security_scoped = seen[1]
        assert security_scoped["criteria"] == [_PANEL_CRITERIA["security"]]


class TestDepthOne:
    """The fan-out stays strictly depth-1: members never consume judge_subagents."""

    def test_member_scoped_task_never_carries_judge_subagents(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        evaluator = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5)
        factory = MagicMock(return_value=None)
        seen_scoped: list[dict] = []

        def evaluate(eval_self, scoped):
            seen_scoped.append(scoped)
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        task = {
            "id": "t",
            "title": "x",
            "criteria": ["c1"],
            # The key a recursive consumer would look for, parked exactly where
            # the panel deep-copies member tasks from.
            "judge_subagents": {"criteria": {"tools": ["read_file"]}},
        }
        with patch.object(AgenticEvaluator, "evaluate", evaluate):
            factory.side_effect = [
                AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5),
                AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5),
            ]
            verdict = run_judge_panel(
                evaluator,
                task,
                ["criteria", "security", "trace"],
                factory,
                judge_subagents={"trace": {"tools": ["read_file"]}},
            )
        assert verdict.verdict == "COMPLETE"
        # One flat member run per role — a member re-consuming the config would
        # re-enter evaluate() and inflate this count.
        assert len(seen_scoped) == len(["criteria", "security", "trace"])
        for scoped in seen_scoped:
            assert "judge_subagents" not in scoped, (
                "a panel member received the subagent config: depth-1 violated"
            )


class TestRegressionHistoricalBehavior:
    def test_panel_without_subagents_config_unchanged(self, judge, tmp_workdir) -> None:
        from engine.task_manager import Task

        path = Path(tmp_workdir) / ".gitreins" / "config.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            yaml.safe_dump(
                {
                    "judge_panel": ["criteria", "security"],
                    "review": {"second_pass": False},
                    "evaluator": {"prescreen": False},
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
            )
        )
        calls = []

        def evaluate(evaluator, scoped):
            role = scoped["_overlay_instructions"][-1].split()[2].rstrip(".")
            calls.append((role, evaluator._tool_allowlist))
            return Verdict("COMPLETE", [VerdictItem(scoped["criteria"][0], "PASS", "ok")])

        with patch.object(AgenticEvaluator, "evaluate", evaluate):
            result = judge.evaluate_task(Task(id="panel", title="test", criteria=["c1"]))
        assert [role for role, _ in calls] == ["criteria", "security"]
        assert result.passed is True
        assert dict(calls)["security"] is None
