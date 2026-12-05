"""Hermetic tests for GR-212: reflection scoring with deterministic caps.

The reflection pass scores every candidate finding 0-10, then PYTHON — never
the model — applies the declared per-category caps and the keep/drop
threshold. Category caps and hard-zero categories are tables declared in
``engine/review_profiles.py``; no model output can amend them.

Coverage map (spec R-numbers in parentheses):

* cap resolution + normalization (R3, R4, R5, R29)
* integer/bounded score validation (R2, R6)
* threshold inclusivity, validation, 0/10 edges (R10, R11, R27, R28)
* fail-closed on LLM failure / unparseable / malformed / duplicate (R12, R13, R34)
* independent scorer context and its broken-scorer negative control (R8, R21, R37)
* bounded diff context, prompt shape, ordering, exact detail (R1, R15, R17, R32, R35)
* legacy correctness/evidence records remain readable (R20)
* judge wiring: generator then scorer then persisted review (R22, R36)
* aggregate category scoring: caps cannot be exceeded, hard-zero is 0 (brief)

All model replies are scripted; no live LLM or network call is made.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from engine.judge import Judge, JudgeResult
from engine.llm import LLMResponse, LLMUsage
from engine.review_profiles import (
    DEFAULT_FINDING_THRESHOLD,
    DEFAULT_REFLECTION_THRESHOLD,
    REFLECTION_SCORE_MAX,
    SECOND_PASS_SYSTEM_PROMPT,
    FindingReflector,
    ReflectionScorer,
    ReflectionScoringResult,
    SecondPassFinding,
    SecondPassReviewer,
    aggregate_reflection_scores,
    clamp_reflection_score,
    reflection_category_cap,
    reflection_score_from_dict,
    score_reflection_category,
)


# ── helpers ──────────────────────────────────────────────────────────────────


def _resp(content: str) -> LLMResponse:
    return LLMResponse(content=content, usage=LLMUsage())


class _RecordingLLM:
    """Queued chat() responses in order; records every request verbatim."""

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def chat(self, messages: object, tools: object = None, max_tokens: object = None) -> object:
        self.calls.append({"messages": messages, "tools": tools, "max_tokens": max_tokens})
        if not self.responses:
            raise AssertionError("recording LLM ran out of responses")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _scores_json(rows: list[dict[str, object]]) -> str:
    return json.dumps({"scores": rows, "summary": "scored"})


def _finding(
    index: int = 0,
    category: str = "unknown",
    severity: str = "high",
    detail: str = "evidence citation",
) -> SecondPassFinding:
    return SecondPassFinding(
        severity=severity,
        file=f"engine/f{index}.py",
        line=index + 1,
        detection=f"rule {index}",
        detail=detail,
        category=category,
    )


def _findings(*categories: str) -> list[SecondPassFinding]:
    return [_finding(i, category) for i, category in enumerate(categories)]


def _user_prompt(llm: _RecordingLLM, call: int = 0) -> str:
    messages = llm.calls[call]["messages"]
    assert isinstance(messages, list) and len(messages) == 2
    assert messages[1]["role"] == "user"
    return str(messages[1]["content"])


def _candidates_in(prompt: str) -> list[dict[str, object]]:
    head = "## CANDIDATE FINDINGS TO SCORE\n\n"
    tail = "\n\nScore each candidate"
    return json.loads(prompt.split(head, 1)[1].split(tail, 1)[0])


def _assert_reflection_context_isolated(llm: _RecordingLLM) -> None:
    """R8/R21: the reflection call is a separate request with its own list."""
    assert len(llm.calls) == 2
    generator = llm.calls[0]["messages"]
    reflection = llm.calls[1]["messages"]
    assert isinstance(generator, list) and isinstance(reflection, list)
    assert reflection is not generator
    assert len(reflection) == 2
    assert [m["role"] for m in reflection] == ["system", "user"]
    joined = "\n".join(str(m.get("content", "")) for m in reflection)
    # The generator's own prompt and its candidate transcription are absent.
    marker = SECOND_PASS_SYSTEM_PROMPT.split("\n\n## YOUR INPUT")[0].strip()
    assert marker.split("\n")[0] not in joined


# ── cap resolution + normalization (R3, R4, R5, R29) ────────────────────────


def test_verify_only_cap_is_seven() -> None:
    assert reflection_category_cap("verify-only") == 7
    assert clamp_reflection_score(10, "verify-only") == (7, None)


def test_error_handling_cap_is_eight() -> None:
    assert reflection_category_cap("error-handling") == 8
    assert clamp_reflection_score(10, "error-handling") == (8, None)


def test_hard_zero_categories() -> None:
    spellings = (
        "docstring",
        "DOCSTRING",
        "type-hint",
        "type_hint",
        "TYPE HINT",
        "exception-narrowing",
        "exception_narrowing",
        "question-a-declaration",
        "Question A Declaration",
    )
    for name in spellings:
        assert reflection_category_cap(name) == 0, name
        capped, reason = clamp_reflection_score(9, name)
        assert capped == 0, name
        assert isinstance(reason, str) and "hard" in reason, name


def test_unknown_category_cap_is_ten() -> None:
    for name in ("security", "audit-extra", "", "unknown"):
        assert reflection_category_cap(name) == REFLECTION_SCORE_MAX
    assert clamp_reflection_score(10, "security") == (10, None)


def test_category_spellings_are_equivalent() -> None:
    assert (
        reflection_category_cap("Error Handling")
        == reflection_category_cap("error_handling")
        == reflection_category_cap("ERROR-HANDLING")
        == 8
    )


# ── score validation (R2, R6) ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [True, False, 5.0, 7.5, "7", "", None, float("nan"), float("inf"), float("-inf"), -1, 11],
)
def test_score_is_integer_and_bounded(bad: object) -> None:
    capped, reason = clamp_reflection_score(bad, "security")
    assert capped is None
    assert isinstance(reason, str) and reason
    parsed, why = reflection_score_from_dict({"index": 0, "score": bad})
    assert parsed is None
    assert isinstance(why, str) and why


def test_boundary_scores_are_accepted() -> None:
    assert clamp_reflection_score(0, "security") == (0, None)
    assert clamp_reflection_score(10, "security") == (10, None)
    for value in (0, 10):
        parsed, why = reflection_score_from_dict({"index": 0, "score": value})
        assert why is None
        assert parsed is not None
        assert parsed.score == parsed.raw_score == value
        assert parsed.score_unassigned is False


def test_no_cap_increases_a_score() -> None:
    # A table entry can only lower the model's score; an uncapped category
    # passes a legitimate score through untouched.
    for category in ("verify-only", "error-handling", "docstring", "unknown"):
        for raw in (0, 3, 7, 8, 10):
            capped, _ = clamp_reflection_score(raw, category)
            assert capped is not None
            assert capped <= raw


# ── threshold semantics (R10, R11, R27) ─────────────────────────────────────


def test_threshold_is_inclusive() -> None:
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 4}, {"index": 1, "score": 5}]))])
    result = ReflectionScorer(llm, ".", threshold=5).score(_findings("security", "security"), "")
    assert result.threshold == 5
    assert [f.file for f in result.kept] == ["engine/f1.py"]
    assert [d.index for d in result.dropped] == [0]
    assert "below threshold" in result.dropped[0].reason


def test_default_threshold_is_five() -> None:
    assert DEFAULT_FINDING_THRESHOLD == 5
    assert ReflectionScorer(_RecordingLLM([]), ".").threshold == 5


@pytest.mark.parametrize("bad", [True, -1, 11, "five", None, 5.5])
def test_invalid_threshold_falls_back_without_widening(bad: object) -> None:
    scorer = ReflectionScorer(_RecordingLLM([]), ".", threshold=bad)
    assert scorer.threshold == DEFAULT_FINDING_THRESHOLD


@pytest.mark.parametrize("value", [0, 10])
def test_valid_threshold_is_retained(value: int) -> None:
    assert ReflectionScorer(_RecordingLLM([]), ".", threshold=value).threshold == value


def test_threshold_zero_keeps_valid_zero_but_not_failure() -> None:
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 0}]))])
    kept = ReflectionScorer(llm, ".", threshold=0).score(_findings("security"), "")
    assert [f.file for f in kept.kept] == ["engine/f0.py"]
    assert kept.dropped == []

    failed = ReflectionScorer(_RecordingLLM([RuntimeError("boom")]), ".", threshold=0).score(
        _findings("security"), ""
    )
    assert failed.kept == []
    assert len(failed.dropped) == 1
    assert failed.scores[0].score_unassigned is True


# ── caps enforced in Python, not by the model (R9, R28, R30, R36) ───────────


def test_hard_caps_cannot_reach_threshold_ten() -> None:
    llm = _RecordingLLM(
        [
            _resp(
                _scores_json(
                    [
                        {"index": 0, "score": 10},
                        {"index": 1, "score": 10},
                        {"index": 2, "score": 10},
                    ]
                )
            )
        ]
    )
    result = ReflectionScorer(llm, ".", threshold=10).score(
        _findings("verify-only", "error-handling", "security"), ""
    )
    assert [f.file for f in result.kept] == ["engine/f2.py"]
    assert [s.score for s in result.scores] == [7, 8, 10]
    assert [s.raw_score for s in result.scores] == [10, 10, 10]
    assert [s.cap for s in result.scores] == [7, 8, 10]


def test_verify_only_model_ten_is_capped_to_seven() -> None:
    """Falsifier: trusting the model's 10 would keep this at threshold 9."""
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 10}]))])
    result = ReflectionScorer(llm, ".", threshold=9).score(_findings("verify-only"), "")
    assert result.kept == []
    assert result.scores[0].score == 7
    assert result.scores[0].raw_score == 10
    assert "cap" in result.scores[0].reason.lower()


def test_hard_zero_category_drops_at_any_positive_threshold() -> None:
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 10}]))])
    result = ReflectionScorer(llm, ".", threshold=1).score(_findings("docstring"), "")
    assert result.kept == []
    assert result.dropped[0].index == 0
    assert result.scores[0].score == 0
    assert result.scores[0].raw_score == 10
    assert "hard" in result.dropped[0].reason.lower()


# ── fail-closed paths (R12, R13, R19, R25, R26, R34) ────────────────────────


def test_reflection_failure_drops_all_and_marks_unassigned() -> None:
    llm = _RecordingLLM([RuntimeError("boom")])
    result = ReflectionScorer(llm, ".", threshold=5).score(_findings("security", "verify-only"), "")
    assert result.kept == []
    assert len(result.dropped) == 2
    assert result.error is not None and "boom" in result.error
    assert all(s.score_unassigned is True for s in result.scores)
    record = result.to_dict()
    assert record is not None
    assert record["score_unassigned"] is True
    assert record["error"] and "boom" in record["error"]
    assert record["dropped"] == 2


def test_unparseable_reply_drops_every_finding() -> None:
    llm = _RecordingLLM([_resp("no json here at all")])
    result = ReflectionScorer(llm, ".").score(_findings("security"), "")
    assert result.kept == []
    assert len(result.dropped) == 1
    assert result.error is not None and "unparseable" in result.error
    assert all(s.score_unassigned is True for s in result.scores)


def test_malformed_one_does_not_hide_valid_sibling() -> None:
    llm = _RecordingLLM(
        [
            _resp(
                _scores_json(
                    [
                        {"index": 0, "score": 9},
                        {"index": 1, "score": 7.5},
                        {"index": 2, "score": 8},
                        {"index": 2, "score": 8},
                    ]
                )
            )
        ]
    )
    result = ReflectionScorer(llm, ".").score(_findings("security", "security", "security"), "")
    assert [f.file for f in result.kept] == ["engine/f0.py"]
    assert [s.index for s in result.scores] == [0, 1, 2]
    assert result.scores[0].score_unassigned is False
    assert result.scores[1].score_unassigned is True
    assert result.scores[2].score_unassigned is True
    assert [d.index for d in result.dropped] == [1, 2]


def test_duplicate_index_is_not_last_write_wins() -> None:
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 4}, {"index": 0, "score": 9}]))])
    result = ReflectionScorer(llm, ".", threshold=5).score(_findings("security"), "")
    assert result.kept == []
    assert result.dropped[0].index == 0
    assert result.scores[0].score_unassigned is True


def test_empty_findings_skips_llm() -> None:
    llm = _RecordingLLM([])
    result = ReflectionScorer(llm, ".").score([], "")
    assert llm.calls == []
    assert result.kept == [] and result.dropped == [] and result.scores == []
    assert result.to_dict() is None


# ── independent context (R8, R21) + broken-scorer negative control (R37) ────


FINDINGS_JSON = json.dumps(
    {
        "findings": [
            {
                "severity": "high",
                "file": "engine/a.py",
                "line": 1,
                "detection": "rule a",
                "detail": "d a",
                "category": "verify-only",
            },
            {
                "severity": "medium",
                "file": "engine/b.py",
                "line": 2,
                "detection": "rule b",
                "detail": "d b",
                "category": "error-handling",
            },
        ],
        "summary": "two candidates",
    }
)


def test_independent_context_has_no_generator_transcript() -> None:
    llm = _RecordingLLM(
        [
            _resp(FINDINGS_JSON),
            _resp(_scores_json([{"index": 0, "score": 9}, {"index": 1, "score": 9}])),
        ]
    )
    review = SecondPassReviewer(llm, ".").review(diff_text="+def f():\n+    return 1\n")
    ReflectionScorer(llm, ".").score(review.findings, "+def f():\n+    return 1\n")
    _assert_reflection_context_isolated(llm)


def test_deliberately_broken_scorer_fails_the_isolation_check() -> None:
    """Negative control: a scorer that reuses the generator's message list —
    the exact bypass R8/R21 forbid — must be caught by the same assertion."""

    class _LeakyScorer(ReflectionScorer):
        def score(self, findings: object, diff_text: str) -> ReflectionScoringResult:
            generator_messages = self.llm.calls[0]["messages"]
            assert isinstance(generator_messages, list)
            leaky = list(generator_messages)
            leaky.append({"role": "user", "content": "score these"})
            self.llm.chat(leaky, max_tokens=4096)
            return ReflectionScoringResult(threshold=self.threshold)

    llm = _RecordingLLM([_resp(FINDINGS_JSON), _resp(_scores_json([{"index": 0, "score": 9}]))])
    review = SecondPassReviewer(llm, ".").review(diff_text="+x\n")
    _LeakyScorer(llm, ".").score(review.findings, "+x\n")
    with pytest.raises(AssertionError):
        _assert_reflection_context_isolated(llm)


# ── prompt shape, ordering, bounded diff (R1, R17, R32, R35) ────────────────


def test_prompt_carries_one_candidate_per_index_with_category() -> None:
    llm = _RecordingLLM([_resp(_scores_json([{"index": i, "score": 5} for i in range(3)]))])
    ReflectionScorer(llm, ".").score(_findings("verify-only", "error-handling", "security"), "diff")
    rows = _candidates_in(_user_prompt(llm))
    assert [row["index"] for row in rows] == [0, 1, 2]
    assert [row["category"] for row in rows] == ["verify-only", "error-handling", "security"]
    assert len(rows) == 3


def test_legacy_finding_without_category_defaults_to_unknown() -> None:
    finding = SecondPassFinding(
        severity="high", file="engine/a.py", line=1, detection="rule", detail=""
    )
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 5}]))])
    ReflectionScorer(llm, ".").score([finding], "diff")
    rows = _candidates_in(_user_prompt(llm))
    assert rows[0]["category"] == "unknown"


def test_scores_preserve_input_order() -> None:
    llm = _RecordingLLM(
        [
            _resp(
                json.dumps(
                    {
                        "scores": [
                            {"index": 2, "score": 9},
                            {"index": 0, "score": 2},
                            {"index": 1, "score": 6},
                        ]
                    }
                )
            )
        ]
    )
    result = ReflectionScorer(llm, ".", threshold=5).score(
        _findings("security", "security", "security"), "diff"
    )
    assert [s.index for s in result.scores] == [0, 1, 2]
    assert [f.file for f in result.kept] == ["engine/f1.py", "engine/f2.py"]
    assert [d.index for d in result.dropped] == [0]


def test_diff_context_is_bounded() -> None:
    huge = "x" * 40_000
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 5}]))])
    ReflectionScorer(llm, ".").score(_findings("security"), huge)
    prompt = _user_prompt(llm)
    diff_part = prompt.split("## DIFF UNDER REVIEW\n\n", 1)[1].split(
        "\n\n## CANDIDATE FINDINGS TO SCORE", 1
    )[0]
    assert len(diff_part) <= 15_000
    assert "truncated" in diff_part


def test_dropped_finding_retains_exact_detail() -> None:
    weird = "línea uno\nlínea dos — ¡exacto! \t tab"
    finding = SecondPassFinding(
        severity="low",
        file="engine/ñandú.py",
        line=9,
        detection="докстринг",
        detail=weird,
        category="docstring",
    )
    llm = _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 10}]))])
    result = ReflectionScorer(llm, ".", threshold=5).score([finding], "diff")
    assert result.kept == []
    assert result.dropped[0].finding.detail == weird
    assert result.dropped[0].finding.file == "engine/ñandú.py"


def test_serialization_exposes_all_score_metadata() -> None:
    llm = _RecordingLLM(
        [_resp(_scores_json([{"index": 0, "score": 10}, {"index": 1, "score": 3}]))]
    )
    result = ReflectionScorer(llm, ".", threshold=5).score(
        _findings("verify-only", "security"), "diff"
    )
    record = result.to_dict()
    assert record is not None
    assert record["threshold"] == 5
    assert record["dropped"] == 1
    assert record["score_unassigned"] is False
    assert "error" not in record
    assert set(record["scores"][0]) == {
        "index",
        "score",
        "raw_score",
        "cap",
        "category",
        "reason",
        "score_unassigned",
    }
    assert record["scores"][0]["score"] == 7
    assert record["scores"][0]["raw_score"] == 10
    assert record["scores"][0]["cap"] == 7
    assert record["dropped_findings"][0]["index"] == 1


# ── legacy adapter (R20, R38) ───────────────────────────────────────────────


LEGACY_SCORES_DROP_B = json.dumps(
    {
        "scores": [
            {"index": 0, "correctness": 0.9, "evidence": 0.8, "reason": "visible"},
            {"index": 1, "correctness": 0.2, "evidence": 0.2, "reason": "speculation"},
        ]
    }
)


def test_legacy_reflection_shape_remains_readable() -> None:
    findings = _findings("unknown", "unknown")
    result = FindingReflector(_RecordingLLM([_resp(LEGACY_SCORES_DROP_B)]), ".").reflect(findings)
    assert [f.file for f in result.kept] == ["engine/f0.py"]
    assert [d.index for d in result.dropped] == [1]
    assert result.threshold == DEFAULT_REFLECTION_THRESHOLD


def test_legacy_adapter_reads_new_single_score_shape() -> None:
    result = FindingReflector(
        _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 9}]))]), "."
    ).reflect(_findings("verify-only"))
    assert [f.file for f in result.kept] == ["engine/f0.py"]
    assert result.dropped == []


def test_legacy_adapter_applies_category_caps_to_new_scores() -> None:
    result = FindingReflector(
        _RecordingLLM([_resp(_scores_json([{"index": 0, "score": 10}]))]),
        ".",
        threshold=0.9,
    ).reflect(_findings("verify-only"))
    # 10 capped to the verify-only cap of 7 → 0.7 < 0.9 threshold.
    assert result.kept == []
    assert len(result.dropped) == 1


# ── judge wiring (R22, R36) ─────────────────────────────────────────────────


def _wired_repo(tmp_path: object) -> str:
    repo = tmp_path / "gr212-repo"  # type: ignore[attr-defined]
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "author@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Author A"], cwd=repo, check=True)
    (repo / "code.py").write_text("def f():\n    return 1\n")
    subprocess.run(["git", "add", "code.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return str(repo)


def _write_review_config(workdir: str, review_block: str) -> None:
    import pathlib

    cfg = pathlib.Path(workdir) / ".gitreins" / "config.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("review:\n" + review_block)


def _judge(workdir: str, llm: object) -> Judge:
    return Judge(llm, workdir, persist_log=False, persist_telemetry=False)


def test_judge_wires_generator_then_reflection_then_result(tmp_path: object) -> None:
    workdir = _wired_repo(tmp_path)
    _write_review_config(
        workdir,
        "  second_pass: true\n  reflection: true\n  reflection_score_threshold: 7\n",
    )
    llm = _RecordingLLM(
        [
            _resp(FINDINGS_JSON),
            _resp(_scores_json([{"index": 0, "score": 10}, {"index": 1, "score": 4}])),
        ]
    )
    result = JudgeResult(task_id="t1")
    _judge(workdir, llm)._run_second_pass(result)
    # Deterministic order: generator first, reflection second.
    generator_prompt = str(llm.calls[0]["messages"][0]["content"])
    reflection_prompt = str(llm.calls[1]["messages"][0]["content"])
    assert "independent second-pass code reviewer" in generator_prompt
    assert "0-10" in reflection_prompt
    assert "independent second-pass code reviewer" not in reflection_prompt
    block = result.second_pass_review
    assert isinstance(block, dict)
    assert [f["file"] for f in block["findings"]] == ["engine/a.py"]
    reflection = block["reflection"]
    assert reflection["threshold"] == 7
    assert reflection["scores"][0]["score"] == 7
    assert reflection["scores"][0]["raw_score"] == 10
    assert reflection["scores"][0]["cap"] == 7
    assert reflection["dropped"] == 1
    assert reflection["dropped_findings"][0]["file"] == "engine/b.py"


def test_reflection_scoring_disabled_leaves_review_unchanged(tmp_path: object) -> None:
    """Negative control: without review.reflection the scorer is never called,
    findings ride untouched and no reflection key appears."""
    workdir = _wired_repo(tmp_path)
    _write_review_config(
        workdir,
        "  second_pass: true\n  reflection: false\n  reflection_score_threshold: 5\n",
    )
    llm = _RecordingLLM([_resp(FINDINGS_JSON)])
    result = JudgeResult(task_id="t1")
    _judge(workdir, llm)._run_second_pass(result)
    block = result.second_pass_review
    assert isinstance(block, dict)
    assert len(block["findings"]) == 2
    assert "reflection" not in block
    assert len(llm.calls) == 1


# ── aggregate rubric scoring (brief) ────────────────────────────────────────


def test_aggregate_respects_per_category_caps() -> None:
    aggregate = aggregate_reflection_scores(
        {"verify-only": 500, "error-handling": 500, "security": 500}
    )
    by_name = {entry.category: entry for entry in aggregate.categories}
    assert by_name["verify-only"].score == 7
    assert by_name["error-handling"].score == 8
    assert by_name["security"].score == 10
    assert aggregate.score == 25
    assert aggregate.max_score == 25
    assert aggregate.score <= aggregate.max_score


def test_hard_zero_category_with_one_violation_yields_zero() -> None:
    entry = score_reflection_category("docstring", 10, violations=1)
    assert entry.hard_zero is True
    assert entry.score == 0
    assert entry.raw_score == 10

    aggregate = aggregate_reflection_scores(
        {"docstring": 50, "type_hint": 50, "security": 9},
        violations={"docstring": 1, "type_hint": 3},
    )
    by_name = {item.category: item for item in aggregate.categories}
    assert by_name["docstring"].score == 0
    assert by_name["type-hint"].score == 0
    assert by_name["security"].score == 9
    assert aggregate.score == 9


def test_uncapped_category_behaviour_is_unchanged() -> None:
    entry = score_reflection_category("security", 6)
    assert entry.cap == REFLECTION_SCORE_MAX
    assert entry.hard_zero is False
    assert entry.score == 6
    # normalization is shared with the finding-level path
    assert score_reflection_category("Audit Extra", 6).category == "audit-extra"


def test_aggregate_rejects_non_integer_scores() -> None:
    with pytest.raises(ValueError):
        score_reflection_category("security", -1)
    with pytest.raises(ValueError):
        aggregate_reflection_scores({"security": True})
    with pytest.raises(ValueError):
        aggregate_reflection_scores({"security": 5}, violations={"security": -2})


def test_aggregate_serializes_for_receipts() -> None:
    record = aggregate_reflection_scores({"verify-only": 10, "docstring": 4}).to_dict()
    assert record["score"] == 7
    assert record["max_score"] == 7
    assert record["score"] <= record["max_score"]
    assert [entry["category"] for entry in record["categories"]] == ["verify-only", "docstring"]
    assert record["categories"][1]["hard_zero"] is True
