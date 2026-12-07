"""GR-199: second opinion on FAIL / tier1-only verdicts.

The judge asks ONE independent second judgment whenever the primary outcome
would gate a merge decision on a single judge's word (FAIL, or a tier1-only
pass class). The block it records is RECORDED EVIDENCE ONLY: the merge gate
(engine.gate) stays keyed on the primary verdict + pass_class — every outcome
is byte-identical with and without the block (see TestGateInvariantUnchanged).
"""

from __future__ import annotations

from typing import Any

PASS_SECOND_OPINION = "The tier-1 lanes cover the criteria; every graded item holds.\nverdict: PASS"


class _ScriptedLLM:
    """Queued chat() responses in order; records every call; raises on empty.

    Carries a ``model`` attribute so the second-opinion block can record the
    same model id the primary config serves (the delegation path records it).
    """

    def __init__(self, responses: list[object], model: str = "primary-model") -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []
        self.model = model

    def chat(self, messages: object, tools: object = None, max_tokens: object = None) -> object:
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        if not self.responses:
            raise AssertionError("scripted LLM ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class _RecordingSecondClient:
    """Stub for engine.judge.LLMClient: captures its constructor args and the
    second call's prompt. Proves GITREINS_LLM_SECOND_MODEL was applied."""

    instances: list["_RecordingSecondClient"] = []

    def __init__(
        self,
        base_url: object = None,
        api_key: object = None,
        model: object = None,
        provider: object = None,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.provider = provider
        self.messages: object = None
        _RecordingSecondClient.instances.append(self)

    def chat(
        self,
        messages: object,
        max_tokens: int = 2048,
        tools: object = None,
        temperature: float = 0.1,
    ) -> object:
        self.messages = messages
        return _llm_response(PASS_SECOND_OPINION)


def _llm_response(content: str) -> object:
    from engine.llm import LLMResponse, LLMUsage

    return LLMResponse(content=content, usage=LLMUsage())


def _judge(workdir: str, llm: object) -> Any:
    from engine.judge import Judge

    return Judge(llm, workdir, persist_log=False, persist_telemetry=False)


def _verdict(verdict_word: str, items: list[tuple[str, str]]) -> Any:
    from engine.judge import Verdict, VerdictItem

    return Verdict(verdict=verdict_word, items=[VerdictItem(c, s, "detail") for c, s in items])


def _stage_shape(word: str, status: str) -> dict[str, Any]:
    """The pipeline stage shape a persisted record needs for the gate's
    verdict-word lookup (legacy records carry no top-level ``verdict`` key)."""
    return {
        "tier2": {
            "steps": [
                {
                    "data": {
                        "verdict": word,
                        "items": [{"criterion": "c1", "status": status, "detail": "detail"}],
                    }
                }
            ]
        }
    }


def _failing_result() -> Any:
    """A judged FAIL: outcome AND per-criterion grade below PASS."""
    from engine.judge import JudgeResult

    verdict = _verdict("INCOMPLETE", [("c1", "FAIL")])
    return JudgeResult(
        task_id="GR-199",
        passed=False,
        tier2=verdict,
        verdict=verdict,
        pipeline_result={"stages": _stage_shape("INCOMPLETE", "FAIL")},
    )


def _judged_pass_result() -> Any:
    from engine.judge import JudgeResult

    verdict = _verdict("COMPLETE", [("c1", "PASS")])
    return JudgeResult(
        task_id="GR-199",
        passed=True,
        tier2=verdict,
        verdict=verdict,
        pipeline_result={"stages": _stage_shape("COMPLETE", "PASS")},
    )


def _delenv(monkeypatch: Any, name: str) -> None:
    monkeypatch.delenv(name, raising=False)


def _del_second_envs(monkeypatch: Any) -> None:
    _delenv(monkeypatch, "GITREINS_LLM_SECOND_MODEL")
    _delenv(monkeypatch, "GITREINS_LLM_SECOND_BASE_URL")
    _delenv(monkeypatch, "GITREINS_LLM_SECOND_API_KEY")


class TestTrigger:
    """Which primary outcomes request the second opinion."""

    def test_fail_verdict_triggers_second_opinion(self, tmp_path: Any, monkeypatch: Any) -> None:
        """(a) a FAIL outcome records the independent second judgment."""
        from engine.judge import JudgeResult, judge_result_to_dict

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([_llm_response(PASS_SECOND_OPINION)])
        result = JudgeResult(
            task_id="GR-199",
            passed=False,
            tier2=_verdict("INCOMPLETE", [("c1", "FAIL")]),
        )
        _judge(workdir, llm)._run_second_opinion(result)
        block = result.second_opinion
        assert isinstance(block, dict)
        assert block["ran"] is True
        assert block["verdict"] == "pass"
        assert "model" in block
        assert block["model"] == "primary-model"
        assert "graded item" in block["summary"]
        # exactly ONE independent call was made
        assert len(llm.calls) == 1
        # the block rides the machine-readable status dict
        status = judge_result_to_dict("GR-199", workdir, result)
        assert status["second_opinion"] == block

    def test_fail_second_opinion_disagreement_recorded_gate_unchanged(
        self, tmp_path: Any, monkeypatch: Any
    ) -> None:
        """A second judgment that DISAGREES with the primary FAIL is recorded
        verbatim — and gates exactly like a record without one."""
        from engine.gate import merge_recommendation, pass_class, verdict_is_passing
        from engine.persist import build_verdict_data
        from engine.judge import JudgeResult
        from engine.task_manager import Task

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([_llm_response("The criteria are genuinely missed.\nverdict: PASS")])
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result)
        block = result.second_opinion
        assert block["ran"] is True
        assert block["verdict"] == "pass"  # the second judge DISAGREES with the primary FAIL
        assert pass_class(result) == "judged"

        task = Task(id="GR-199", title="t", criteria=["c1"])
        verdict = _verdict("INCOMPLETE", [("c1", "FAIL")])
        clean = JudgeResult(task_id="GR-199", passed=False, tier2=verdict, verdict=verdict)
        without_data = build_verdict_data(workdir, task, clean)
        clean.second_opinion = block
        with_data = build_verdict_data(workdir, task, clean)
        assert pass_class(with_data) == pass_class(without_data) == "judged"
        assert (
            verdict_is_passing(with_data, ["c1"])
            is verdict_is_passing(without_data, ["c1"])
            is False
        )
        assert merge_recommendation(with_data, ["c1"]) == merge_recommendation(without_data, ["c1"])

    def test_tier1_only_triggers_second_opinion(self, tmp_path: Any, monkeypatch: Any) -> None:
        """(b) a tier1-only pass class triggers the independent call even when
        the verdict itself PASSED on tier 1 alone."""
        from engine.judge import JudgeResult, judge_result_to_dict

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([_llm_response(PASS_SECOND_OPINION)])
        # no tier2 at all: pass_class == tier1-only, passed == True
        result = JudgeResult(task_id="GR-199", passed=True)
        _judge(workdir, llm)._run_second_opinion(result)
        block = result.second_opinion
        assert isinstance(block, dict)
        assert block["ran"] is True
        assert block["verdict"] == "pass"
        assert len(llm.calls) == 1
        assert "second_opinion" in judge_result_to_dict("GR-199", workdir, result)

    def test_clean_judged_pass_no_second_call(self, tmp_path: Any, monkeypatch: Any) -> None:
        """(c) a clean judged pass makes NO second call and records no block —
        the historical result shape is untouched."""
        from engine.judge import JudgeResult, judge_result_to_dict

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([])  # any call would raise "ran out of responses"
        result = JudgeResult(
            task_id="GR-199",
            passed=True,
            tier2=_verdict("COMPLETE", [("c1", "PASS")]),
        )
        _judge(workdir, llm)._run_second_opinion(result)
        assert result.second_opinion is None
        assert llm.calls == []
        assert "second_opinion" not in judge_result_to_dict("GR-199", workdir, result)


class TestSecondCallDegradation:
    """(e) every second-call failure degrades into a recorded error — no
    exception escapes the second-opinion step."""

    def test_llm_error_is_recorded_not_raised(self, tmp_path: Any, monkeypatch: Any) -> None:
        from engine.judge import JudgeResult

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([RuntimeError("provider 503")])
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result)  # must not raise
        block = result.second_opinion
        assert block["ran"] is True
        assert "provider 503" in block["error"]
        assert "verdict" not in block

    def test_unparseable_reply_is_recorded_not_raised(
        self, tmp_path: Any, monkeypatch: Any
    ) -> None:
        from engine.judge import JudgeResult

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([_llm_response("It all looks fine, I am confident.")])
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result)  # must not raise
        block = result.second_opinion
        assert block["ran"] is True
        assert "no parseable verdict" in block["error"]
        assert "It all looks fine" in block["error"]

    def test_no_llm_client_records_not_requested(self, tmp_path: Any) -> None:
        """A judge without an LLM client (dry-run) records the honest
        {ran: false} block instead of silently dropping the trigger."""
        from engine.judge import JudgeResult

        workdir = str(tmp_path)
        result = JudgeResult(task_id="GR-199", passed=False)
        _judge(workdir, llm=None)._run_second_opinion(result)  # type: ignore[arg-type]
        block = result.second_opinion
        assert block == {
            "ran": False,
            "summary": "second opinion not requested: no LLM client configured",
        }

    def test_client_build_failure_is_recorded(self, tmp_path: Any, monkeypatch: Any) -> None:
        """A broken second-opinion client must degrade the second call the same
        way a transport failure does — recorded error, no exception, and the
        primary LLM untouched."""
        from engine.judge import JudgeResult

        monkeypatch.setenv("GITREINS_LLM_SECOND_MODEL", "independent-model")

        def _boom(*args: object, **kwargs: object) -> object:
            raise ValueError("Invalid GITREINS_LLM_PROVIDER=garbage")

        monkeypatch.setattr("engine.judge.LLMClient", _boom)
        workdir = str(tmp_path)
        llm = _ScriptedLLM([])
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result)  # must not raise
        block = result.second_opinion
        assert block["ran"] is True
        assert "second-opinion client build failed" in block["error"]
        assert llm.calls == []  # the primary queue was never touched


class TestSecondModelEnv:
    """GITREINS_LLM_SECOND_MODEL routes the independent call to a different
    model; unset means the primary config is simply called a second time."""

    def test_second_model_env_used(self, tmp_path: Any, monkeypatch: Any) -> None:
        from engine.judge import JudgeResult
        from engine.task_manager import Task

        monkeypatch.setenv("GITREINS_LLM_SECOND_MODEL", "independent-model")
        _RecordingSecondClient.instances = []
        monkeypatch.setattr("engine.judge.LLMClient", _RecordingSecondClient)
        workdir = str(tmp_path)
        task = Task(id="GR-199", title="GR-199 second opinion", criteria=["criteria-one"])
        llm = _ScriptedLLM([])
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result, task)
        block = result.second_opinion
        assert block["model"] == "independent-model"
        assert len(_RecordingSecondClient.instances) == 1
        second_client = _RecordingSecondClient.instances[0]
        # the prompt carries the task evidence and the independent framing
        user_prompt = second_client.messages[1]["content"]
        assert "c1" in user_prompt
        assert "independent second-opinion judge" in user_prompt
        # the prompt does NOT carry the primary verdict's aggregate word
        assert "INCOMPLETE" not in user_prompt
        assert "COMPLETE" not in user_prompt

    def test_primary_config_recalled_when_env_unset(self, tmp_path: Any, monkeypatch: Any) -> None:
        """No GITREINS_LLM_SECOND_MODEL: the judge's own client is called a
        second time (same model id recorded, one fresh request)."""
        from engine.judge import JudgeResult

        _del_second_envs(monkeypatch)
        monkeypatch.setenv("GITREINS_LLM_MODEL", "irrelevant-to-delegation")
        workdir = str(tmp_path)
        llm = _ScriptedLLM([_llm_response(PASS_SECOND_OPINION)], model="config-model")
        result = JudgeResult(
            task_id="GR-199", passed=False, tier2=_verdict("INCOMPLETE", [("c1", "FAIL")])
        )
        _judge(workdir, llm)._run_second_opinion(result)
        assert result.second_opinion["model"] == "config-model"
        assert len(llm.calls) == 1


class TestPersistence:
    """The block rides the persisted verdict shape additively."""

    def test_build_verdict_data_persists_block(self, tmp_path: Any, monkeypatch: Any) -> None:
        from engine.persist import build_verdict_data
        from engine.judge import JudgeResult
        from engine.task_manager import Task

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        result = JudgeResult(task_id="GR-199", passed=True)
        result.second_opinion = {
            "ran": True,
            "verdict": "fail",
            "summary": "disagrees",
            "model": "m",
        }
        data = build_verdict_data(workdir, Task(id="GR-199", title="t", criteria=["c1"]), result)
        assert data["second_opinion"]["verdict"] == "fail"

        clean = JudgeResult(task_id="GR-199", passed=True)
        clean_data = build_verdict_data(
            workdir, Task(id="GR-199", title="t", criteria=["c1"]), clean
        )
        assert "second_opinion" not in clean_data


class TestGateInvariantUnchanged:
    """(d) gate outcomes are byte-identical with and without the block; the
    gate module never reads it."""

    def test_outcomes_identical_with_and_without_block(
        self, tmp_path: Any, monkeypatch: Any
    ) -> None:
        from engine.gate import merge_recommendation, pass_class, verdict_is_passing
        from engine.persist import build_verdict_data
        from engine.task_manager import Task

        _del_second_envs(monkeypatch)
        workdir = str(tmp_path)
        task = Task(id="GR-199", title="t", criteria=["c1"])

        # PASS record: judged pass with and without a dissenting 2nd opinion.
        clean = _judged_pass_result()
        without_data = build_verdict_data(workdir, task, clean)
        clean.second_opinion = {
            "ran": True,
            "verdict": "fail",
            "summary": "disagrees",
            "model": "m",
        }
        with_data = build_verdict_data(workdir, task, clean)
        assert "second_opinion" in with_data
        assert "second_opinion" not in without_data
        assert pass_class(with_data) == pass_class(without_data) == "judged"
        assert (
            verdict_is_passing(with_data, ["c1"])
            is verdict_is_passing(without_data, ["c1"])
            is True
        )
        assert merge_recommendation(with_data, ["c1"]) == "no_concerns_found"
        assert merge_recommendation(with_data, ["c1"]) == merge_recommendation(without_data, ["c1"])

        # FAIL record: same equality with a second opinion that DISAGREES.
        failing = _failing_result()
        fail_without = build_verdict_data(workdir, task, failing)
        failing.second_opinion = {
            "ran": True,
            "verdict": "pass",
            "summary": "disagrees",
            "model": "m",
        }
        fail_with = build_verdict_data(workdir, task, failing)
        assert pass_class(fail_with) == pass_class(fail_without) == "judged"
        assert verdict_is_passing(fail_with, ["c1"]) is False
        assert verdict_is_passing(fail_with, ["c1"]) == verdict_is_passing(fail_without, ["c1"])
        assert merge_recommendation(fail_with, ["c1"]) == merge_recommendation(fail_without, ["c1"])

    def test_gate_module_never_reads_the_block(self) -> None:
        """Source invariant: engine/gate.py only ever NAMES the GR-199 second
        opinion in its docstring — no code path reads or routes the block."""
        import pathlib

        gate_path = pathlib.Path(__file__).parent.parent / "engine" / "gate.py"
        gate_source = gate_path.read_text(encoding="utf-8")
        without_docstring = gate_source.split('"""', 2)[2]  # after the module docstring
        assert "second_opinion" not in without_docstring
