"""Frozen prompt-style stage and its pipeline contract (GR-236)."""

import hashlib
from pathlib import Path

import pytest

from engine.pipeline import Pipeline

FIXTURES = Path(__file__).parent / "fixtures"


def run_fixture(name):
    config = {
        "pipeline": {
            "stages": [
                {
                    "id": "prompt_style",
                    "type": "prompt_style",
                    "on": ["pre-eval"],
                    "paths": [name],
                }
            ]
        }
    }
    return Pipeline(config, str(FIXTURES)).run({"id": "style"})


def test_violating_skill_fails_pipeline():
    result = run_fixture("prompt_style_violation.md")
    step = result["stages"]["prompt_style"]["steps"][0]
    assert not result["passed"]
    assert not step["passed"]
    assert {f["rule_id"] for f in step["data"]["findings"]} == {"name-slug", "description-trigger"}


def test_conforming_skill_passes_pipeline():
    result = run_fixture("prompt_style_conforming.md")
    step = result["stages"]["prompt_style"]["steps"][0]
    assert result["passed"]
    assert step["data"]["findings"] == []


def test_crlf_delimiters_parse_without_missing_frontmatter(tmp_path):
    from engine.prompt_style_stage import grade_prompt_style

    fixture = tmp_path / "skill.md"
    fixture.write_bytes(
        b"---\r\nname: example-skill\r\n"
        b"description: Use when testing. Check parsing.\r\n---\r\nBody.\r\n"
    )
    assert grade_prompt_style(str(tmp_path), [fixture.name]) == []


def test_frozen_rule_hash_matches_content():
    from engine.prompt_style_stage import (
        PROMPT_STYLE_RULES,
        PROMPT_STYLE_RULES_SHA256,
        PROMPT_STYLE_RULES_VERSION,
    )

    assert PROMPT_STYLE_RULES_VERSION == "1.0.0"
    assert (
        hashlib.sha256(PROMPT_STYLE_RULES.encode("utf-8")).hexdigest() == PROMPT_STYLE_RULES_SHA256
    )


def test_unreadable_or_missing_paths_fail_closed():
    result = run_fixture("missing.md")
    assert not result["passed"]
    assert result["stages"]["prompt_style"]["steps"][0]["error"]


def test_empty_scope_fails_closed():
    config = {"pipeline": {"stages": [{"id": "style", "type": "prompt_style"}]}}
    assert not Pipeline(config, str(FIXTURES)).run({"id": "style"})["passed"]


def test_pin_mismatch_rejected(monkeypatch):
    import engine.prompt_style_stage as stage

    monkeypatch.setattr(stage, "PROMPT_STYLE_RULES", "changed")
    with pytest.raises(ValueError, match="hash"):
        stage.load_prompt_style_rules()
