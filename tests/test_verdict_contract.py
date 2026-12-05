"""GR-204: declarative verdict contract (criteria, reviewers, on_pass/on_fail).

The row asks for an in-repo, versioned verdict contract: named criteria carrying
``blocking: true/false``, reviewer declarations, and an ``on_pass``/``on_fail``
mapping (plus the declared outcome used when a criterion was never graded).

The contract lives in ``.gitreins/review.yaml`` (the existing, already-loaded
review contract surface) under a ``verdict:`` block — no second file, no second
loader. These tests pin:

1. A committed fixture contract loads all three sections.
2. A broken contract is rejected by ``engine.config_schema`` with an error naming
   the FILE and the offending KEY.
3. Blocking semantics: a failing ``blocking: true`` criterion fails the overall
   verdict even when every other criterion passes; non-blocking failures alone
   do not.
4. ``on_pass``/``on_fail``/``on_unmapped`` map each outcome to its declared effect.
5. No contract file (and no ``verdict:`` block) behaves exactly like today.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from engine import config_schema
from engine.evaluator import Verdict, VerdictItem
from engine.judge import Judge, JudgeResult
from engine.review_contract import (
    ReviewContractError,
    ReviewLoadContext,
    enforce_verdict_contract,
    load_review_contract,
    normalize_outcome,
    parse_review_contract,
)
from engine.task_manager import Task

# A committed-shaped fixture: the full contract a repo would adopt. Only the
# ``verdict:`` block is new; every other section is the v1 contract GR-219
# already loads, so this fixture proves the new block rides the same loader.
CONTRACT = """\
version: 1
policy_source:
  ref: base
  require_protected_ref: true
  allow_pr_override: false
verdict:
  on_pass: pass
  on_fail: fail
  on_unmapped: warn
  criteria:
    - id: the full test suite passes
      description: every test in the repository passes
      blocking: true
      labels: [ci, blocking]
    - id: public API documented
      description: every new public symbol has a docstring
      blocking: false
      labels: [docs]
      on_pass: warn
      on_fail: warn
  reviewers:
    - id: security
      criteria: [the full test suite passes]
      labels: [security]
    - id: docs
      criteria: [public API documented]
"""

# The same contract with the whole feature removed: the red-proof control.
CONTRACT_WITHOUT_VERDICT = """\
version: 1
policy_source:
  ref: base
"""


@dataclass
class Source:
    """Minimal PolicySource stand-in returning one protected-base blob."""

    base_text: str | None
    protected: str = "base-sha"
    reads: list[tuple[str, str]] = field(default_factory=list)

    def protected_ref(self, requested_ref: str) -> str:
        return self.protected

    def resolve_base_ref(self, requested_ref: str) -> str:
        return self.protected

    def changed_files(self, base_ref: str, head_ref: str) -> tuple[str, ...]:
        return ("src/app.py",)

    def read_base_file(self, base_ref: str, relative_path: str) -> str | None:
        self.reads.append((base_ref, relative_path))
        return self.base_text


def parse(text: str = CONTRACT):
    return parse_review_contract(text, source_ref="origin/main", source_commit="base-sha")


# ── 1. the committed fixture contract loads all three sections ───────────────


def test_committed_fixture_loads_criteria_reviewers_and_mapping() -> None:
    contract = parse()
    verdict = contract.verdict

    assert verdict.on_pass == "pass"
    assert verdict.on_fail == "fail"
    assert verdict.on_unmapped == "warn"

    assert [criterion.id for criterion in verdict.criteria] == [
        "the full test suite passes",
        "public API documented",
    ]
    blocking = verdict.criteria[0]
    assert blocking.blocking is True
    assert blocking.labels == ("ci", "blocking")
    assert blocking.on_pass == "pass"  # inherited from the contract default
    assert blocking.on_fail == "fail"

    non_blocking = verdict.criteria[1]
    assert non_blocking.blocking is False
    assert non_blocking.on_pass == "warn"  # per-criterion override
    assert non_blocking.on_fail == "warn"

    assert [(r.id, r.criteria) for r in verdict.reviewers] == [
        ("security", ("the full test suite passes",)),
        ("docs", ("public API documented",)),
    ]
    assert verdict.reviewers[0].labels == ("security",)


def test_verdict_block_participates_in_the_contract_hash() -> None:
    from engine.review_contract import contract_hash

    assert contract_hash(parse()) != contract_hash(parse(CONTRACT_WITHOUT_VERDICT))


def test_resolved_policy_carries_the_declared_contract() -> None:
    """The loader -> resolver path the judge consumes carries the block."""
    from engine.review_contract import resolve_review_policy

    loaded = load_review_contract(
        ReviewLoadContext(Path("."), "base", "head", "base-sha", Source(CONTRACT))
    )
    policy = resolve_review_policy(loaded, changed_files=["src/app.py"])
    assert [criterion.id for criterion in policy.verdict.criteria] == [
        "the full test suite passes",
        "public API documented",
    ]
    assert [reviewer.id for reviewer in policy.verdict.reviewers] == ["security", "docs"]


# ── 2. schema validation names the file and the offending key ───────────────


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".gitreins"
    path.mkdir(parents=True, exist_ok=True)
    contract = path / "review.yaml"
    contract.write_text(text)
    return contract


def test_unknown_key_is_rejected_naming_file_and_key(tmp_path: Path) -> None:
    broken = CONTRACT.replace("  reviewers:\n", "  reviewerz:\n")
    path = _write(tmp_path, broken)
    issues = config_schema.validate_review_contract_file(str(path))

    assert [issue.severity for issue in issues] == ["error"]
    issue = issues[0]
    assert issue.path == "verdict.reviewerz"
    assert str(path) in issue.message
    assert "verdict.reviewerz" in issue.render()


@pytest.mark.parametrize(
    ("old", "new", "key_path"),
    [
        ("      labels: [ci, blocking]", "      labels: ci", "verdict.criteria[0].labels"),
        ("      blocking: true", "      blocking: 'yes'", "verdict.criteria[0].blocking"),
    ],
)
def test_wrong_label_or_flag_type_is_rejected_naming_key(
    tmp_path: Path, old: str, new: str, key_path: str
) -> None:
    path = _write(tmp_path, CONTRACT.replace(old, new))
    issues = config_schema.validate_review_contract_file(str(path))

    assert [issue.severity for issue in issues] == ["error"]
    assert issues[0].path == key_path
    assert str(path) in issues[0].message


def test_unknown_effect_and_unknown_reviewer_criterion_are_rejected() -> None:
    with pytest.raises(ReviewContractError) as caught:
        parse(CONTRACT.replace("  on_fail: fail\n", "  on_fail: explode\n"))
    assert caught.value.code == "REVIEW_UNKNOWN_EFFECT"
    assert caught.value.path == "verdict.on_fail"

    with pytest.raises(ReviewContractError) as caught:
        parse(CONTRACT.replace("criteria: [public API documented]", "criteria: [nope]"))
    assert caught.value.code == "REVIEW_UNKNOWN_CRITERION"
    assert caught.value.path == "verdict.reviewers[1].criteria[0]"


def test_absent_contract_file_is_not_an_issue(tmp_path: Path) -> None:
    assert config_schema.validate_review_contract_file(str(tmp_path / "missing.yaml")) == []


def test_loader_denial_names_file_and_offending_key() -> None:
    """The engine's own loader denial names the file, not just a bare key."""
    broken = CONTRACT.replace("  on_fail: fail\n", "  on_fail: explode\n")
    loaded = load_review_contract(
        ReviewLoadContext(Path("."), "base", "head", "base-sha", Source(broken))
    )
    assert loaded.used_defaults is False
    diagnostic = loaded.diagnostics[0]
    assert diagnostic.code == "REVIEW_UNKNOWN_EFFECT"
    assert diagnostic.path == "verdict.on_fail"
    assert ".gitreins/review.yaml" in diagnostic.message
    assert "verdict.on_fail" in diagnostic.message


# ── 3. blocking semantics ───────────────────────────────────────────────────


def test_blocking_failure_fails_verdict_even_when_others_pass() -> None:
    contract = parse()
    decision = enforce_verdict_contract(
        contract.verdict,
        {
            "the full test suite passes": "fail",
            "public API documented": "pass",
        },
    )
    assert decision.verdict == "fail"
    assert decision.passed is False
    assert decision.blocking_failures == ("the full test suite passes",)


def test_non_blocking_failures_alone_do_not_fail_the_verdict() -> None:
    contract = parse()
    decision = enforce_verdict_contract(
        contract.verdict,
        {
            "the full test suite passes": "pass",
            "public API documented": "fail",
        },
    )
    assert decision.verdict == "pass"
    assert decision.passed is True
    assert decision.blocking_failures == ()
    effects = {effect.criterion_id: effect.effect for effect in decision.effects}
    assert effects["public API documented"] == "warn"  # declared on_fail override


# ── 4. on_pass / on_fail / on_unmapped mapping ──────────────────────────────


def test_outcomes_map_to_their_declared_effects() -> None:
    contract = parse()
    decision = enforce_verdict_contract(
        contract.verdict,
        {
            "the full test suite passes": "PASS",  # case/aliases normalise
            "public API documented": None,  # never graded → unmapped
        },
    )
    effects = {effect.criterion_id: effect for effect in decision.effects}
    assert effects["the full test suite passes"].outcome == "pass"
    assert effects["the full test suite passes"].effect == "pass"
    assert effects["public API documented"].outcome == "unmapped"
    assert effects["public API documented"].effect == "warn"
    assert decision.unmapped == ("public API documented",)
    assert decision.verdict == "pass"


def test_missing_outcome_is_unmapped_and_uses_the_declared_default() -> None:
    contract = parse(CONTRACT.replace("  on_unmapped: warn\n", "  on_unmapped: fail\n"))
    decision = enforce_verdict_contract(contract.verdict, {})
    assert {effect.outcome for effect in decision.effects} == {"unmapped"}
    assert {effect.effect for effect in decision.effects} == {"fail"}
    # An unmapped outcome is not an observed failure: the gate is unchanged.
    assert decision.verdict == "pass"


def test_normalize_outcome_aliases() -> None:
    assert normalize_outcome(True) == "pass"
    assert normalize_outcome(False) == "fail"
    assert normalize_outcome("PASSED") == "pass"
    assert normalize_outcome("FAILED") == "fail"
    assert normalize_outcome("NOT_VERIFIABLE") == "unmapped"
    assert normalize_outcome(None) == "unmapped"


# ── 5. no contract file (and no verdict block) == today's behaviour ─────────


def test_no_contract_file_keeps_todays_defaults() -> None:
    loaded = load_review_contract(
        ReviewLoadContext(Path("."), "base", "head", "base-sha", Source(None))
    )
    assert loaded.used_defaults is True
    assert loaded.contract.verdict.criteria == ()
    assert loaded.contract.verdict.reviewers == ()
    decision = enforce_verdict_contract(loaded.contract.verdict, {})
    assert decision.verdict == "pass"
    assert decision.effects == ()


def test_contract_without_verdict_block_is_the_negative_control() -> None:
    """Red-proof: remove the block and the feature is absent, behaviour unchanged."""
    contract = parse(CONTRACT_WITHOUT_VERDICT)
    assert contract.verdict.criteria == ()
    assert enforce_verdict_contract(contract.verdict, {"anything": "fail"}).passed is True


def test_judge_ignores_the_contract_when_no_verdict_block_exists(tmp_path: Path) -> None:
    result = _judge_with_contract(tmp_path, CONTRACT_WITHOUT_VERDICT, blocking_status="FAIL")
    assert result.passed is True
    assert getattr(result, "verdict_contract", None) is None


# ── engine wiring: the judge applies the declared contract ──────────────────


def _judge_with_contract(tmp_path: Path, text: str, *, blocking_status: str) -> JudgeResult:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    source = Source(text)
    judge = Judge(None, str(workdir))  # type: ignore[arg-type]
    tier2 = Verdict(
        verdict="COMPLETE",
        items=[
            VerdictItem("the full test suite passes", blocking_status, "detail"),
            VerdictItem("public API documented", "FAIL", "detail"),
        ],
        summary="fixture",
    )
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr("engine.judge.GitPolicySource", lambda _workdir: source)
        patcher.setattr("engine.judge.load_pipeline_config", lambda *_a, **_k: {})
        patcher.setattr(
            judge,
            "_run_legacy",
            lambda _task: JudgeResult(task_id="gr-204", passed=True, tier2=tier2),
        )
        task = Task(id="gr-204", title="declared verdict contract", criteria=[])
        task.base_ref = "base-sha"
        task.head_ref = "head-sha"
        task.protected_base_ref = "base-sha"
        return judge.evaluate_task(task)


def test_judge_fails_when_a_blocking_criterion_fails(tmp_path: Path) -> None:
    result = _judge_with_contract(tmp_path, CONTRACT, blocking_status="FAIL")
    assert result.passed is False
    assert result.verdict_contract["verdict"] == "fail"
    assert result.verdict_contract["blocking_failures"] == ["the full test suite passes"]


def test_judge_passes_when_only_non_blocking_criteria_fail(tmp_path: Path) -> None:
    result = _judge_with_contract(tmp_path, CONTRACT, blocking_status="PASS")
    # public API documented is FAIL but non-blocking; it maps to its declared warn.
    assert result.passed is True
    assert result.verdict_contract["verdict"] == "pass"
    assert result.verdict_contract["blocking_failures"] == []
