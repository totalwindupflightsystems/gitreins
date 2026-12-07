"""GR-AUGER-220: the consumer accepts the same runner vocabulary auger does.

A judge packet emitted by auger may carry a ``go`` test ref (name or the
SPEC_RUNNERS['go'] argv tail). The pytest path keeps its prefix-loose shape, and
an unregistered runner still refuses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from engine.auger_packet import TaskPacketAdapter


def _adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TaskPacketAdapter:
    adapter = TaskPacketAdapter(str(tmp_path))
    monkeypatch.setattr(adapter, "_valid_tracked_path", lambda _path: True)
    return adapter


@pytest.mark.parametrize(
    "runner", ["pytest", "go", ["python", "-m", "pytest"], ["x", "go", "test"]]
)
def test_registered_runner_shapes_validate(tmp_path, monkeypatch, runner):
    adapter = _adapter(tmp_path, monkeypatch)
    ref = {"id": "T-GO-1", "path": "tests/test_x.py", "selector": "TestX"}
    if runner is not None:
        ref["runner"] = runner
    assert adapter._valid_test_ref(ref) is True, ref


@pytest.mark.parametrize("runner", ["deno", "ruby", ["deno", "run"], ["python", "-m", "ruff"]])
def test_unregistered_runner_shapes_refuse(tmp_path, monkeypatch, runner):
    adapter = _adapter(tmp_path, monkeypatch)
    ref = {
        "id": "T-GO-1",
        "path": "tests/test_x.py",
        "selector": "TestX",
        "runner": runner,
    }
    assert adapter._valid_test_ref(ref) is False, ref


def test_a_go_packet_resolves_through_the_real_consumer(tmp_path, monkeypatch):
    """A packet carrying a runner=go ref has no unresolved ids."""
    adapter = _adapter(tmp_path, monkeypatch)
    board_row = {"id": "AUG-000", "acceptance_criteria": ["criterion"]}

    go_ref = {
        "id": "T-GO-1",
        "status": "active",
        "digest": "d" * 64,
        "path": "tests/test_x.py",
        "selector": "TestX",
        "runner": "go",
    }
    packet = {
        "board_id": "AUG-000",
        "id_mapping": {"board_id": "AUG-000"},
        "ch_trace": {"row": "AUG-000", "spec": "SPEC-1", "test": ["T-GO-1"]},
        "scope": {"in_scope": ["SPEC-1"], "out_of_scope": []},
        "spec_blocks": [
            {
                "id": "SPEC-1",
                "status": "active",
                "digest": "a" * 64,
            }
        ],
        "test_refs": [go_ref],
        "digests": {"SPEC-1": "a" * 64},
    }

    assert adapter._unresolved(board_row, packet) == []
