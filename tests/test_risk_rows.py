"""GR-216: deterministic risk rows are persisted but never graded."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from engine.judge import JudgeResult, judge_result_to_dict
from engine.persist import VerdictPersister, build_verdict_data
from engine.risk_rows import build_risk_rows
from engine.task_manager import Task
from engine.types import Tier1Result


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Risk Tests",
            "-c",
            "user.email=risk-tests@example.invalid",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _repository_with_base_commit(parent: Path) -> Path:
    repo = parent / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / "base.txt").write_text("base\n")
    _git(repo, "add", "--", "base.txt")
    _git(repo, "commit", "--quiet", "-m", "base")
    return repo


def _task() -> Task:
    return Task(id="risk-task", title="risk task", criteria=[])


def test_risk_sensitive_path_diff_produces_persisted_advisory_row(tmp_path: Path) -> None:
    repo = _repository_with_base_commit(tmp_path)
    (repo / "config").mkdir()
    (repo / "config" / ".env.production").write_text("PLACEHOLDER=not-a-secret\n")
    _git(repo, "add", "--", "config/.env.production")
    result = JudgeResult(task_id="risk-sensitive", passed=True)

    verdict = build_verdict_data(str(repo), _task(), result)

    rows = verdict["risk_rows"]
    assert any(row["kind"] == "sensitive-path" for row in rows)
    sensitive = next(row for row in rows if row["kind"] == "sensitive-path")
    assert sensitive["paths"] == ["config/.env.production"]
    assert sensitive["ungraded"] is True
    assert sensitive["reason"]

    persister = VerdictPersister(str(repo))
    persister.config["storage"] = "filesystem"
    persister.persist("risk-sensitive", verdict)
    entry = next(Path(persister.history_dir).rglob("verdict.json"))
    stored = json.loads(entry.read_text())
    assert stored["risk_rows"] == rows
    summary = entry.with_name("summary.md").read_text()
    assert "Advisory risk rows (ungraded)" in summary
    assert "config/.env.production" in summary

    config_dir = repo / ".gitreins"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.yaml").write_text(
        "guards:\n  sensitive_paths:\n    allow:\n      - 'docker/.env.*'\n"
    )
    (repo / "docker").mkdir()
    (repo / "docker" / ".env.example").write_text("EXAMPLE=placeholder\n")
    _git(repo, "add", "--", "docker/.env.example")
    allowed_result = JudgeResult(task_id="risk-allowed", passed=True)
    allowed_verdict = build_verdict_data(str(repo), _task(), allowed_result)
    assert allowed_verdict["risk_rows"][0]["paths"] == ["config/.env.production"]

    _git(repo, "reset", "--", "config/.env.production")
    only_allowed = build_verdict_data(
        str(repo), _task(), JudgeResult(task_id="allowed", passed=True)
    )
    assert "risk_rows" not in only_allowed


def test_risk_clean_small_diff_omits_key_from_every_serialized_surface(tmp_path: Path) -> None:
    repo = _repository_with_base_commit(tmp_path)
    (repo / "module.py").write_text("VALUE = 1\n")
    _git(repo, "add", "--", "module.py")
    result = JudgeResult(task_id="risk-clean", passed=True)

    verdict = build_verdict_data(str(repo), _task(), result)
    status = judge_result_to_dict("risk-clean", str(repo), result)
    summary = VerdictPersister(str(repo))._build_summary("risk-clean", verdict)

    assert "risk_rows" not in verdict
    assert "risk_rows" not in status
    assert "Advisory risk rows" not in summary


def test_risk_rows_never_change_passed_tier_status_or_pass_class(tmp_path: Path) -> None:
    result = JudgeResult(
        task_id="risk-invariance",
        passed=True,
        tier1=Tier1Result(passed=True, results=[]),
        pipeline_result={
            "passed": True,
            "stages": {"tier1": {"passed": True, "summary": "all guards passed"}},
        },
    )
    result.risk_rows = []
    plain_status = judge_result_to_dict("risk-invariance", str(tmp_path), result)
    plain_verdict = build_verdict_data(str(tmp_path), _task(), result)

    result.risk_rows = build_risk_rows(["config/private.pem"])
    risky_status = judge_result_to_dict("risk-invariance", str(tmp_path), result)
    risky_verdict = build_verdict_data(str(tmp_path), _task(), result)
    assert risky_status["risk_rows"]

    outcome_keys = ("passed", "pass_class", "tier1_passed", "tier2_skipped")
    assert {key: risky_status[key] for key in outcome_keys} == {
        key: plain_status[key] for key in outcome_keys
    }
    assert risky_verdict["passed"] is plain_verdict["passed"]
    assert risky_verdict["pass_class"] == plain_verdict["pass_class"]
    assert risky_verdict["stages"] == plain_verdict["stages"]
    assert {
        key: value for key, value in risky_status.items() if key not in {"risk_rows", "summary"}
    } == {key: value for key, value in plain_status.items() if key != "summary"}
    assert "Advisory risk rows" in risky_status["summary"]
    assert {
        key: value for key, value in risky_verdict.items() if key not in {"risk_rows", "summary"}
    } == {key: value for key, value in plain_verdict.items() if key != "summary"}
    assert "Advisory risk rows" in risky_verdict["summary"]
    assert risky_verdict["summary"].splitlines()[-1] == plain_verdict["summary"].splitlines()[-1]


def test_risk_blast_radius_flags_broad_and_wide_engine_diffs() -> None:
    broad = build_risk_rows([f"src/module_{index}.py" for index in range(21)])
    assert [row["kind"] for row in broad] == ["blast-radius"]
    assert broad[0]["ungraded"] is True
    assert len(broad[0]["paths"]) == 21

    wide_engine = build_risk_rows([f"engine/module_{index}.py" for index in range(5)])
    assert [row["kind"] for row in wide_engine] == ["blast-radius"]
    assert wide_engine[0]["paths"] == [f"engine/module_{index}.py" for index in range(5)]


def test_risk_rows_reach_committed_head_diff_when_worktree_is_clean(tmp_path: Path) -> None:
    repo = _repository_with_base_commit(tmp_path)
    (repo / "id_rsa_backup").write_text("not a private key\n")
    _git(repo, "add", "--", "id_rsa_backup")
    _git(repo, "commit", "--quiet", "-m", "sensitive path fixture")
    result = JudgeResult(task_id="risk-committed", passed=True)

    verdict: dict[str, Any] = build_verdict_data(str(repo), _task(), result)

    assert verdict["risk_rows"][0]["kind"] == "sensitive-path"
    assert verdict["risk_rows"][0]["paths"] == ["id_rsa_backup"]
