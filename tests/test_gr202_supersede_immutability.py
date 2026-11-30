"""GR-202: superseding a verdict must not rewrite the historical verdict file.

The history store is an audit trail. When a job id is re-dispatched (resume)
the supersede path must write the successor as a NEW run dir carrying a
``supersedes`` pointer to the old run, and leave the superseded verdict.json
byte-identical (the legacy in-place ``superseded_by`` rewrite is gone).
"""

import hashlib
from datetime import datetime
from pathlib import Path

import pytest

from engine.persist import VerdictPersister


def _record_path(verdict_file: Path, workdir: Path) -> str:
    """The workdir-relative posix path shape stored in ``supersedes``."""
    return verdict_file.parent.relative_to(workdir).as_posix()


def _verdict_files(repo: Path) -> list[Path]:
    root = repo / ".gitreins" / "history"
    return sorted(root.glob("*/*/verdict.json"), key=str)


@pytest.fixture()
def persister(tmp_path: Path) -> VerdictPersister:
    repo = tmp_path / "repo"
    repo.mkdir()
    p = VerdictPersister(str(repo))
    p.config["storage"] = "filesystem"
    p.config["max_verdicts"] = 0
    return p


def _persist(persister: VerdictPersister, task_id: str, job_id: object, minute: int) -> None:
    persister.persist(
        task_id,
        {"passed": True, "job_id": job_id, "source": "mcp"},
        evaluated_at=datetime(2026, 12, 1, 12, minute, 0),
    )


class TestSupersedeLeavesHistoryImmutable:
    """AC1: the superseded verdict file is byte-identical after a supersede."""

    def test_supersede_writes_a_new_run_and_never_touches_the_old_file(
        self, tmp_path: Path, persister: VerdictPersister
    ) -> None:
        repo = Path(persister.workdir)
        _persist(persister, "gr202-immutable", "job-1", 0)

        files = _verdict_files(repo)
        assert len(files) == 1
        old_file = files[0]
        old_bytes = old_file.read_bytes()
        old_sha = hashlib.sha256(old_bytes).hexdigest()

        # Resume: the same job id is re-persisted -> a supersede happens.
        _persist(persister, "gr202-immutable", "job-1", 1)

        # The historical file is byte-identical — no in-place rewrite.
        assert old_file.read_bytes() == old_bytes
        assert hashlib.sha256(old_file.read_bytes()).hexdigest() == old_sha
        first_data = __import__("json").loads(old_bytes)
        # No in-place rewrite happened: no legacy marker and no successor label.
        assert first_data.get("superseded_by") is None
        assert first_data.get("superseded_at", None) is None
        assert first_data.get("supersedes") is None

        # A NEW run dir exists and carries a supersedes pointer naming the old run.
        files = _verdict_files(repo)
        assert len(files) == 2, "the successor must be a NEW run dir, not a rewrite"
        new_file = next(f for f in files if f != old_file)
        new_data = __import__("json").loads(new_file.read_text())
        assert new_data["supersedes"] == _record_path(old_file, repo)

    def test_supersede_is_keyed_on_job_id_and_leaves_unrelated_runs_unlabelled(
        self, tmp_path: Path, persister: VerdictPersister
    ) -> None:
        """Only a successor for the SAME job id names a run; unrelated runs are
        never rewritten (no in-place marker would appear on them anyway)."""
        repo = Path(persister.workdir)
        _persist(persister, "gr202-keyed", "job-a", 0)
        _persist(persister, "gr202-keyed", "job-b", 2)
        _persist(persister, "gr202-keyed", "job-a", 4)

        files = _verdict_files(repo)
        assert len(files) == 3
        by_time = {__import__("json").loads(f.read_text())["evaluated_at"]: f for f in files}

        job_a_first = by_time[[k for k in by_time if k.startswith("2026-12-01T12:00")][0]]
        job_a_new = by_time[[k for k in by_time if k.startswith("2026-12-01T12:04")][0]]
        job_b_new = by_time[[k for k in by_time if k.startswith("2026-12-01T12:02")][0]]

        # Nothing was rewritten in place: every surviving file names only its own run.
        assert __import__("json").loads(job_a_first.read_text()).get("superseded_by") is None
        assert __import__("json").loads(job_b_new.read_text()).get("supersedes") is None
        assert __import__("json").loads(job_a_new.read_text())["supersedes"] == _record_path(
            job_a_first, repo
        )


class TestSupersedeChainResolvable:
    """AC2: the reader walks supersedes pointers old -> new."""

    def test_chain_walk_resolves_oldest_to_newest(
        self, tmp_path: Path, persister: VerdictPersister
    ) -> None:
        repo = Path(persister.workdir)
        _persist(persister, "gr202-chain", "job-x", 0)
        _persist(persister, "gr202-chain", "job-x", 11)
        _persist(persister, "gr202-chain", "job-x", 22)

        files = _verdict_files(repo)
        assert len(files) == 3
        data_by_path = {
            _record_path(f, repo): __import__("json").loads(f.read_text()) for f in files
        }
        pointers = {d["supersedes"] for d in data_by_path.values() if d.get("supersedes")}
        heads = [path for path in data_by_path if path not in pointers]
        assert len(heads) == 1, (heads, data_by_path)
        newest = heads[0]

        # Walk from the OLDEST record (the one nothing supersedes... i.e. whose
        # supersedes is null) to the newest, one hop at a time.
        oldest = next(p for p, d in data_by_path.items() if d.get("supersedes") is None)
        hops = [oldest]
        predecessor_of = {
            d["supersedes"]: p for p, d in data_by_path.items() if d.get("supersedes")
        }
        while hops[-1] in predecessor_of:
            hops.append(predecessor_of[hops[-1]])
        assert hops[-1] == newest
        assert len(hops) == 3, hops

        # The live-record lookup itself resolves through the chain: the newest
        # attempt is live even though the old records carry no in-place marker.
        live = persister._find_live_entry_for_job("job-x")
        assert live is not None
        live_record_path = persister._entry_record_path(live)
        assert live_record_path == newest

    def test_live_lookup_resolves_after_one_supersede(
        self, tmp_path: Path, persister: VerdictPersister
    ) -> None:
        repo = Path(persister.workdir)
        _persist(persister, "gr202-live", "job-1", 0)
        _persist(persister, "gr202-live", "job-1", 0 + 1)

        files = _verdict_files(repo)
        by_time = {__import__("json").loads(f.read_text())["evaluated_at"]: f for f in files}
        new_file = by_time[[k for k in by_time if k.endswith("01:00")][0]]

        live = persister._find_live_entry_for_job("job-1")
        # live is history-relative: <date>/<hash> of the NEW run dir.
        assert live == f"{new_file.parent.parent.name}/{new_file.parent.name}"
