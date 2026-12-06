"""Persist the policy decision when strong probability has weak evidence."""

import json

import pytest

from engine import resolution
from engine.config import GitReinsDefaults
from engine.persist import build_report
from engine.preflight import preflight


@pytest.fixture
def run_preflight(tmp_path, monkeypatch):
    manifest = [
        resolution.ManifestEntry(
            file="evidence.py",
            provenance="ast_exact",
            score=1.0,
            bytes=8,
            truncated=False,
            source="understand",
            lines=1,
        )
    ]
    monkeypatch.setattr(
        resolution,
        "assemble_bundle",
        lambda *args, **kwargs: resolution.AssembledBundle(text="evidence", manifest=manifest),
    )

    def run(quality, surface="predispatch"):
        typed = {
            "resolves": resolution.TypedAnswer("resolves", "noul", 0.87),
            "missing_kind": resolution.TypedAnswer("missing_kind", "choice", "implementation"),
            "evidence_quality": resolution.TypedAnswer(
                "evidence_quality",
                "score",
                quality,
                legend={"0": "topic", "1": "adjacent", "2": "exact", "3": "exact+test"},
            ),
        }
        monkeypatch.setattr(
            resolution,
            "call_jev",
            lambda *args, **kwargs: resolution.JevCallResult(
                payload={"_typed": typed, "usage": {}}
            ),
        )
        defaults = GitReinsDefaults()
        setattr(defaults, f"resolution_enabled_{surface}", True)
        record = preflight(
            "Is the behavior implemented?",
            workdir=str(tmp_path),
            surface=surface,
            defaults=defaults,
            bootstrap_index=False,
        )
        paths = list((tmp_path / ".gitreins" / "history").glob("*/*/verdict.json"))
        assert len(paths) == 1
        return record, json.loads(paths[0].read_text())

    return run


@pytest.mark.parametrize("surface", ["predispatch", "cli"])
def test_demotion_persists_the_preflight_decision(run_preflight, surface):
    decision, persisted = run_preflight(2.0, surface)
    assert decision["band"] == "REVIEW"
    assert persisted["band"] == "RESOLVED"
    assert persisted["decision"] == decision["decision"] == "dispatch-with-note"
    assert persisted["demotion_reason"] == decision["demotion_reason"]
    assert persisted["demotion_reason"] == (
        "evidence_quality 2 is below MIN_RESOLVED_EVIDENCE_QUALITY (3)"
    )


def test_strong_evidence_retains_the_old_serialized_shape(run_preflight):
    decision, persisted = run_preflight(3.0)
    assert decision["decision"] == "skip-dispatch"
    assert persisted["band"] == "RESOLVED"
    assert "decision" not in persisted and "demotion_reason" not in persisted
    # Compare the complete pre-persistence payload to the original schema and order.
    verdict = persisted["verdict"]
    expected = {
        "kind": "resolution",
        "source": "predispatch",
        "band": "RESOLVED",
        "probability": 0.87,
        "missing_kind": "implementation",
        "question": decision["question"],
        "task_title": decision["question"],
        "verdict": verdict,
    }
    actual = {key: persisted[key] for key in expected}
    assert json.dumps(actual) == json.dumps(expected)
    assert set(persisted) - set(expected) == {
        "task_id",
        "evaluated_at",
        "version",
        "supersedes",
        "superseded_by",
    }


def test_report_shows_demotion_and_decision(run_preflight, tmp_path):
    decision, _ = run_preflight(2.0)
    report = build_report(str(tmp_path))
    assert "RESOLVED (0.87) (demoted:" in report
    assert decision["demotion_reason"] in report
    assert "decision: dispatch-with-note" in report
