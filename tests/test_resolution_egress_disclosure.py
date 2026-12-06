"""Named egress exclusions must survive both public resolve surfaces."""

import argparse
import json

import pytest

from engine import resolution
from gitreins import cli
from gitreins_mcp import server


@pytest.fixture
def surfaces(tmp_path, monkeypatch):
    (tmp_path / ".gitreins").mkdir()
    (tmp_path / ".gitreins" / "config.yaml").write_text(
        "resolution:\n  enabled:\n    cli: true\n    mcp: true\n  egress_exclude:\n    - private/*\n"
    )
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "report.txt").write_text("private")
    (tmp_path / ".gitreins" / "existing.yaml").write_text("local")
    (tmp_path / "ordinary.py").write_text("pass")
    monkeypatch.setattr(cli, "get_workdir", lambda: str(tmp_path))
    monkeypatch.setattr("engine.persist.persist_resolution", lambda *a, **k: None)
    monkeypatch.setattr(
        resolution, "assemble_bundle", lambda *a, **k: resolution.AssembledBundle(text="unrelated")
    )
    typed = {
        "resolves": resolution.TypedAnswer("resolves", "noul", 0.18),
        "missing_kind": resolution.TypedAnswer("missing_kind", "choice", "none"),
        "evidence_quality": resolution.TypedAnswer("evidence_quality", "score", 1),
    }
    monkeypatch.setattr(
        resolution, "call_jev", lambda *a, **k: resolution.JevCallResult(payload={"_typed": typed})
    )
    real_resolve = resolution.resolve

    def run(question, **kwargs):
        return real_resolve(question, bootstrap_index=False, **kwargs)

    monkeypatch.setattr(resolution, "resolve", run)
    monkeypatch.setattr(server, "resolve_question", run)
    return server.GitReinsMCPServer(str(tmp_path))


def test_cli_and_mcp_disclose_named_exclusions(surfaces, capsys):
    question = "Does `.gitreins/existing.yaml` or private/report.txt answer this?"
    expected = [".gitreins/existing.yaml", "private/report.txt"]
    args = argparse.Namespace(question=question, budget=None, json=True)
    with pytest.raises(SystemExit):
        cli.cmd_resolve(args)
    result = json.loads(capsys.readouterr().out)
    assert result["named_excluded_paths"] == expected
    assert surfaces._context_resolve(question)["named_excluded_paths"] == expected
    args.json = False
    with pytest.raises(SystemExit):
        cli.cmd_resolve(args)
    output = capsys.readouterr().out
    assert "excluded" in output.lower()
    assert all(path in output for path in expected)

    for question in (
        'check "private/report.txt" please',
        "check 'private/report.txt' please",
        "check a.txt, private/report.txt",
        "check private/report.txt, a.txt",
        "check ordinary.py\tprivate/report.txt\nplease",
    ):
        args = argparse.Namespace(question=question, budget=None, json=True)
        with pytest.raises(SystemExit):
            cli.cmd_resolve(args)
        assert json.loads(capsys.readouterr().out)["named_excluded_paths"] == ["private/report.txt"]
        assert surfaces._context_resolve(question)["named_excluded_paths"] == ["private/report.txt"]


def test_absolute_and_relative_named_paths(surfaces, tmp_path):
    absolute = str(tmp_path / "private" / "report.txt")
    question = f"Compare `{absolute}:12` and `./private/report.txt`."
    result = surfaces._context_resolve(question)
    assert result["named_excluded_paths"] == ["./private/report.txt", absolute]


def test_excluded_paths_on_disabled_surfaces(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_workdir", lambda: str(tmp_path))
    question = "Is `.gitreins/missing.yaml` configured?"
    args = argparse.Namespace(question=question, budget=None, json=True)
    with pytest.raises(SystemExit):
        cli.cmd_resolve(args)
    assert json.loads(capsys.readouterr().out)["named_excluded_paths"] == [".gitreins/missing.yaml"]
    result = server.GitReinsMCPServer(str(tmp_path))._context_resolve(question)
    assert result["named_excluded_paths"] == [".gitreins/missing.yaml"]
    assert result["abstain_reason"] == "surface-disabled"


def test_unexcluded_verdict_shape_is_unchanged(surfaces, capsys):
    question = "Does ordinary.py answer this?"
    args = argparse.Namespace(question=question, budget=None, json=True)
    with pytest.raises(SystemExit):
        cli.cmd_resolve(args)
    record = json.loads(capsys.readouterr().out)
    assert "named_excluded_paths" not in record
    assert "named_excluded_paths" not in surfaces._context_resolve(question)
    assert record["verdict"] == "UNRESOLVED"
