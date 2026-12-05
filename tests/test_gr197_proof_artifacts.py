"""GR-197 — proof outputs persist inside the run's history directory.

A tier-2 verdict's proof (the command output, the file read, the evidence
fragment the judge actually observed) lived only in the process that graded the
run: ``verdict.json`` keeps a hash of each tool result (GR-195), never the text,
so a PASS whose proof cites a scratch path is uncorroboratable the moment the
process and ``/tmp`` are gone.

The persister now writes that proof material as ``proofs.json`` beside the
verdict it supports, and the verdict carries a reference to it — a path that
resolves inside the same entry directory (and therefore inside the history ref,
where the entry is committed as one unit). The reference is ADDITIVE and
only-when-present: a run that produced no proof material leaves no key and no
file, and a pre-GR-197 fixture verdict still serializes byte-identically. That
contract mirrors GR-176 ``derived`` / GR-178 ``not_verifiable_reason`` /
GR-195 ``tool_calls``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from engine.persist import (
    HISTORY_REF,
    VerdictPersister,
    build_verdict_data,
    persist_evaluation,
)

#: The serialized fixture verdict captured from the PRE-GR-197 tree (the
#: ``worktree`` path normalized to ``<worktree>`` because the fixture's tmp dir
#: changes per run). A run without proof material must still produce exactly
#: this document — the additive-only contract.
GOLDEN_VERDICT = """{
  "task_id": "t",
  "task_title": "ti",
  "task_criteria": [],
  "passed": true,
  "worktree": "<worktree>",
  "branch": "",
  "commit": "",
  "pass_class": "tier1-only",
  "tier2_skipped": true,
  "items": [],
  "stages": {
    "tier2": {
      "id": "tier2",
      "passed": true,
      "any_failed": false,
      "summary": "COMPLETE",
      "steps": []
    }
  },
  "summary": "Judge Result: t"
}"""

#: Runtime stamps ``persist`` adds on top of the built document. They are not
#: part of the shape contract, so the byte-identical check removes them.
_RUNTIME_STAMPS = ("evaluated_at", "version", "supersedes", "superseded_by")


def _plain_dir(tmp_path: Path) -> str:
    """A non-git directory — the fixture shape that has no fingerprint stamps."""
    plain = tmp_path / "plain"
    plain.mkdir(exist_ok=True)
    return str(plain)


def _task(criteria: tuple[str, ...] = ()) -> object:
    return type("T", (), {"id": "t", "title": "ti", "criteria": list(criteria)})()


def _tier2_pipeline_result() -> dict:
    return {
        "passed": True,
        "stages": {
            "tier2": {
                "id": "tier2",
                "passed": True,
                "any_failed": False,
                "summary": "COMPLETE",
                "steps": [],
            }
        },
    }


def _result(
    *,
    proof_outputs: object = ...,
    pipeline_result: dict | None = None,
    passed: bool = True,
) -> object:
    """A JudgeResult-shaped stand-in.

    ``proof_outputs`` is omitted from the stand-in entirely when the caller
    passes ``...`` — the shape every pre-GR-197 caller produces.
    """
    attrs = {
        "passed": passed,
        "verdict": None,
        "tier1": None,
        "pipeline_result": pipeline_result or {},
        "provenance": {},
        "summary": "Judge Result: t",
    }
    if proof_outputs is not ...:
        attrs["proof_outputs"] = proof_outputs
    return type("R", (), attrs)()


def _proof_outputs() -> dict:
    """Two observed tool results — the proof material a verdict cites."""
    return {
        "entries": [
            {
                "tool": "run_command",
                "command": "pytest -q tests/test_auth.py",
                "exit_code": 0,
                "output": "1 passed in 0.02s\n",
                "output_truncated": False,
            },
            {
                "tool": "read_file",
                "command": 'read_file {"path": "engine/auth.py"}',
                "exit_code": 0,
                "output": '{"path": "engine/auth.py", "content": "def login(): ..."}',
                "output_truncated": False,
            },
        ],
        "omitted": 0,
    }


def _entry_dir(workdir: str) -> str:
    """The single history entry written by a test run."""
    history = VerdictPersister(workdir).history_dir
    entries: list[str] = []
    for date_dir in sorted(os.listdir(history)):
        date_path = os.path.join(history, date_dir)
        if not os.path.isdir(date_path):
            continue
        for hash_dir in sorted(os.listdir(date_path)):
            entry = os.path.join(date_path, hash_dir)
            if os.path.isfile(os.path.join(entry, "verdict.json")):
                entries.append(entry)
    assert len(entries) == 1, entries
    return entries[0]


def _read_json(path: str) -> dict:
    with open(path) as handle:
        return json.load(handle)


# ── AC1: the artifact lands and the verdict cites a path that resolves ───────


def test_judged_run_persists_proof_artifact_and_verdict_references_it(
    tmp_workdir: str,
) -> None:
    """A judged run with proof output writes ``proofs.json`` and cites it.

    The citation must resolve AFTER the run: the test only ever reads the entry
    directory as a reader would (no in-memory state), and asserts the verdict's
    reference path points at a real file whose content is the observed proof.
    """
    result = _result(proof_outputs=_proof_outputs())

    outcome = persist_evaluation(tmp_workdir, _task(), result)

    assert outcome not in ("error", "disabled")
    entry = _entry_dir(tmp_workdir)
    record = _read_json(os.path.join(entry, "verdict.json"))

    reference = record["proofs"]
    artifact_path = os.path.join(entry, reference["path"])
    assert os.path.isfile(artifact_path), f"{artifact_path} missing after the run"

    artifact = _read_json(artifact_path)
    assert [entry_["command"] for entry_ in artifact["entries"]] == [
        "pytest -q tests/test_auth.py",
        'read_file {"path": "engine/auth.py"}',
    ]
    # The observed output text survives — that is the whole point: the proof the
    # verdict cites can be checked against what the judge really saw.
    assert artifact["entries"][0]["output"] == "1 passed in 0.02s\n"
    assert artifact["entries"][0]["exit_code"] == 0
    assert artifact["task_id"] == "t"
    # The reference is honest about the artifact it names.
    assert reference["entries"] == len(artifact["entries"])
    assert reference["bytes"] == os.path.getsize(artifact_path)


# ── Negative control: no proof output → no key, no file ─────────────────────


def test_run_without_proof_output_leaves_no_key_and_no_stray_file(
    tmp_workdir: str,
) -> None:
    """The absent-never-empty contract: no proof material, no key, no file."""
    result = _result()  # no proof_outputs attribute at all

    assert persist_evaluation(tmp_workdir, _task(), result) not in ("error", "disabled")

    entry = _entry_dir(tmp_workdir)
    record = _read_json(os.path.join(entry, "verdict.json"))
    assert "proofs" not in record
    assert sorted(os.listdir(entry)) == ["summary.md", "verdict.json"]


def test_empty_proof_output_is_absent_not_empty(tmp_workdir: str) -> None:
    """An empty material set is absence, not an empty key or an empty file."""
    result = _result(proof_outputs={"entries": [], "omitted": 0})

    assert persist_evaluation(tmp_workdir, _task(), result) not in ("error", "disabled")

    entry = _entry_dir(tmp_workdir)
    record = _read_json(os.path.join(entry, "verdict.json"))
    assert "proofs" not in record
    assert not os.path.exists(os.path.join(entry, "proofs.json"))


def test_a_proof_document_without_entries_is_ignored(tmp_workdir: str) -> None:
    """A malformed/empty proof document never produces a dangling reference."""
    result = _result(proof_outputs={"omitted": 2})

    assert persist_evaluation(tmp_workdir, _task(), result) not in ("error", "disabled")

    entry = _entry_dir(tmp_workdir)
    record = _read_json(os.path.join(entry, "verdict.json"))
    assert "proofs" not in record
    assert not os.path.exists(os.path.join(entry, "proofs.json"))


# ── Regression: a fixture verdict without proofs serializes byte-identically ─


def test_fixture_verdict_without_proofs_serializes_byte_identically(
    tmp_path: Path,
) -> None:
    """The pre-GR-197 document, byte for byte — built AND persisted."""
    plain = _plain_dir(tmp_path)

    built = build_verdict_data(plain, _task(), _result(pipeline_result=_tier2_pipeline_result()))
    built["worktree"] = "<worktree>"
    assert json.dumps(built, indent=2, default=str) == GOLDEN_VERDICT

    persister = VerdictPersister(plain)
    persister.config["storage"] = "filesystem"  # no git: the files are the record
    persister.config["max_verdicts"] = 0
    fixture = _result(pipeline_result=_tier2_pipeline_result())
    assert persister.persist("t", build_verdict_data(plain, _task(), fixture)) == "dry-run"

    entry = _entry_dir(plain)
    stored = _read_json(os.path.join(entry, "verdict.json"))
    for stamp in _RUNTIME_STAMPS:
        stored.pop(stamp, None)
    stored["worktree"] = "<worktree>"
    assert json.dumps(stored, indent=2, default=str) == GOLDEN_VERDICT
    assert sorted(os.listdir(entry)) == ["summary.md", "verdict.json"]


# ── Proof survives a FAILING run (board AC2 of the row) ─────────────────────


def _record_entry() -> str:
    return json.dumps(
        {
            "tool": "run_command",
            "arguments": {"command": "pytest -q tests/test_auth.py"},
            "result": {
                "cmd": "pytest -q tests/test_auth.py",
                "exit_code": 0,
                "stdout": "1 passed in 0.02s",
                "stderr": "",
            },
        }
    )


def test_proof_outputs_survive_a_failed_eval_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that raises inside evaluate() still hands its proof to the writer.

    The row's AC2: the harness must persist what ran, not lose the transcript
    with the exception. The pipeline captures the evaluator's in-run record in a
    ``finally``, so a raise (provider 500, decode error) keeps the evidence.
    """
    from engine import evaluator as evaluator_module
    from engine.pipeline import Pipeline

    class _RaisingEvaluator:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._tool_record = [_record_entry()]
            self.eval_cap = None

        def evaluate(self, task: object) -> object:  # noqa: ARG002 - stub
            raise RuntimeError("provider 500 mid-run")

    monkeypatch.setattr(evaluator_module, "AgenticEvaluator", _RaisingEvaluator)

    pipeline = Pipeline(
        {"pipeline": {"stages": []}}, str(tmp_path), llm=object(), persist_telemetry=False
    )
    step = pipeline._run_ai_eval(
        {"id": "tier2", "type": "ai_eval"},
        {"id": "t", "title": "ti", "criteria": ["c"], "status": "in_progress"},
    )

    assert step.passed is False
    assert "provider 500" in str(step.error)
    captured = pipeline._last_proof_outputs
    assert captured is not None
    assert captured["entries"][0]["command"] == "pytest -q tests/test_auth.py"
    assert captured["entries"][0]["output"] == "1 passed in 0.02s"

    # And the partial proof lands on disk for a run that produced no verdict.
    persister = VerdictPersister(str(tmp_path))
    persister.config["storage"] = "filesystem"
    persister.config["max_verdicts"] = 0
    data = build_verdict_data(
        str(tmp_path),
        _task(),
        _result(proof_outputs=captured, pipeline_result={"passed": False}, passed=False),
    )
    persister.persist("t", data, proof_outputs=captured)

    entry = _entry_dir(str(tmp_path))
    record = _read_json(os.path.join(entry, "verdict.json"))
    artifact = _read_json(os.path.join(entry, record["proofs"]["path"]))
    assert artifact["entries"][0]["output"] == "1 passed in 0.02s"


# ── Wiring: the judge lifts the pipeline's proof onto its result ────────────


def test_judge_lifts_pipeline_proof_outputs_onto_the_result(
    judge: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pipeline captures proof; the judge must carry it to the persister."""
    from engine import pipeline as pipeline_module

    proof = _proof_outputs()

    class _FakePipeline:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self._last_tool_transcript = None
            self._last_proof_outputs = proof

        def run(self, task: object, trigger: str = "pre-eval") -> dict:  # noqa: ARG002
            return {
                "passed": True,
                "stages": {
                    "tier2": {
                        "id": "tier2",
                        "passed": True,
                        "any_failed": False,
                        "summary": "COMPLETE",
                        "steps": [],
                    }
                },
            }

    monkeypatch.setattr(pipeline_module, "Pipeline", _FakePipeline)

    task = type("T", (), {"id": "t", "title": "ti", "criteria": ["c"], "status": "in_progress"})()
    result = judge._run_pipeline(task, {"pipeline": {"stages": []}})  # type: ignore[attr-defined]

    assert result.proof_outputs == proof


# ── Survival: the artifact is committed with its verdict ────────────────────


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    return env


def test_proof_artifact_is_committed_to_the_history_ref(tmp_path: Path) -> None:
    """A reader holding only the history ref finds the artifact it cites.

    Local ``.gitreins/history/`` is gitignored (the ref IS the durable copy), so
    the reference has to resolve inside the commit, not just on this disk.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    env = _git_env()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    (repo / "app.py").write_text("print('x')\n")
    subprocess.run(["git", "add", "app.py"], check=True, cwd=str(repo), env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], check=True, cwd=str(repo), env=env)

    persister = VerdictPersister(str(repo))
    commit_hash = persister.persist(
        "t", build_verdict_data(str(repo), _task(), _result()), proof_outputs=_proof_outputs()
    )

    assert commit_hash not in ("dry-run", "disabled")
    tree_paths = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", HISTORY_REF],
        capture_output=True,
        text=True,
        cwd=str(repo),
        env=env,
        check=True,
    ).stdout.split()
    verdict_path = next(p for p in tree_paths if p.endswith("verdict.json"))
    proofs_path = next(p for p in tree_paths if p.endswith("proofs.json"))

    stored_verdict = json.loads(
        subprocess.run(
            ["git", "show", f"{HISTORY_REF}:{verdict_path}"],
            capture_output=True,
            text=True,
            cwd=str(repo),
            env=env,
            check=True,
        ).stdout
    )
    # The citation resolves AGAINST THE REF: same entry directory, same name.
    assert os.path.dirname(proofs_path) == os.path.dirname(verdict_path)
    assert stored_verdict["proofs"]["path"] == "proofs.json"

    stored_proofs = json.loads(
        subprocess.run(
            ["git", "show", f"{HISTORY_REF}:{proofs_path}"],
            capture_output=True,
            text=True,
            cwd=str(repo),
            env=env,
            check=True,
        ).stdout
    )
    assert stored_proofs["entries"][0]["output"] == "1 passed in 0.02s\n"
