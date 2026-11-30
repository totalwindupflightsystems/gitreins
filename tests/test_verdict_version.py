"""GR-201: every verdict records the gitreins that wrote it.

The persisted record carries a top-level ``version`` equal to what
``gitreins --version`` prints (both read the installed package metadata), and a
legacy record written before the field existed still reads — as ``"unknown"``,
never as the version that happens to be running now.
"""

import importlib.metadata
import json
import os
from pathlib import Path

from engine.persist import (
    VERDICT_VERSION_UNKNOWN,
    VerdictPersister,
    build_verdict_data,
    verdict_version,
)
from engine.version import __version__ as engine_version


#: A verdict.json as written before GR-201: no ``version`` key at all.
LEGACY_VERDICT = {
    "task_id": "legacy-task",
    "task_title": "A verdict from before the field existed",
    "passed": True,
    "pass_class": "judged",
    "commit": "",
    "branch": "",
    "worktree": "/tmp/legacy-worktree",
    "evaluated_at": "2026-01-01T00:00:00",
    "items": [],
}


def _judge_result() -> object:
    """A minimal judged JudgeResult-shaped stand-in for build_verdict_data."""
    return type(
        "R",
        (),
        {
            "passed": True,
            "verdict": None,
            "tier1": None,
            "summary": "Judge Result: t",
            "pipeline_result": {
                "passed": True,
                "stages": {
                    "tier2": {
                        "id": "tier2",
                        "passed": True,
                        "steps": [
                            {
                                "id": "eval",
                                "type": "ai_eval",
                                "passed": True,
                                "data": {"verdict": "COMPLETE", "items": []},
                            }
                        ],
                    }
                },
            },
        },
    )()


def _task() -> object:
    return type("T", (), {"id": "gr-201", "title": "record the version", "criteria": []})()


def _persister(workdir: Path) -> VerdictPersister:
    persister = VerdictPersister(str(workdir))
    persister.config["storage"] = "filesystem"  # no git commit in a test repo
    persister.config["max_verdicts"] = 0  # no pruning
    return persister


def _only_verdict_path(persister: VerdictPersister) -> str:
    date_dirs = os.listdir(persister.history_dir)
    assert len(date_dirs) == 1
    hash_dirs = os.listdir(os.path.join(persister.history_dir, date_dirs[0]))
    assert len(hash_dirs) == 1
    return os.path.join(persister.history_dir, date_dirs[0], hash_dirs[0], "verdict.json")


def test_fresh_judged_verdict_records_the_writing_gitreins_version(tmp_path: Path) -> None:
    """A newly persisted verdict carries the metadata version that wrote it."""
    # One line proving both sources agree: the field, the package metadata and
    # what ``gitreins --version`` prints (engine.version) are the same string.
    printed = importlib.metadata.version("gitreins")
    assert engine_version == printed

    persister = _persister(tmp_path)
    verdict_data = build_verdict_data(str(tmp_path), _task(), _judge_result())
    assert verdict_data["pass_class"] == "judged"  # the run really was judged
    persister.persist("gr-201", verdict_data)

    with open(_only_verdict_path(persister), encoding="utf-8") as f:
        written = json.load(f)

    assert written["version"] == printed
    assert written["version"] != VERDICT_VERSION_UNKNOWN


def test_legacy_verdict_without_version_reads_as_unknown(tmp_path: Path) -> None:
    """A pre-GR-201 record reads back ``version="unknown"`` and never raises."""
    persister = _persister(tmp_path)
    entry_dir = os.path.join(persister.history_dir, "2026-01-01", "deadbeef")
    os.makedirs(entry_dir, exist_ok=True)
    with open(os.path.join(entry_dir, "verdict.json"), "w", encoding="utf-8") as f:
        json.dump(LEGACY_VERDICT, f)

    entries = persister.list_verdicts()

    assert len(entries) == 1
    assert entries[0]["task_id"] == "legacy-task"
    assert entries[0]["version"] == VERDICT_VERSION_UNKNOWN == "unknown"
    # Nothing fabricated: the running version is not stamped onto the old record.
    assert entries[0]["version"] != engine_version


def test_verdict_version_treats_blank_and_non_string_values_as_unknown() -> None:
    """Only a non-empty string dates a record; anything else is "unknown"."""
    assert verdict_version({"version": "0.22.0"}) == "0.22.0"
    assert verdict_version({}) == VERDICT_VERSION_UNKNOWN
    assert verdict_version({"version": ""}) == VERDICT_VERSION_UNKNOWN
    assert verdict_version({"version": None}) == VERDICT_VERSION_UNKNOWN
