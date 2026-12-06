"""GR-203 — worktree reconciliation must CLAIM worktrees, never write foreign ones.

A :class:`WorktreeManager` may modify or clean ONLY the worktrees it created —
registry matches recorded at creation.  A worktree that exists in
``git worktree list`` but was never registered is FOREIGN: it must appear in
the reconciliation/clean reports classified as foreign/unclaimed and its tree
must never be touched.  Every test builds its own real temporary git
repository — the developer's repo and global git config are never touched.
"""

import subprocess
from pathlib import Path

from engine.worktree_manager import WorktreeManager


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _make_repo(tmp_path: Path) -> Path:
    """A committed repo with no worktrees yet (canonical main checkout)."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "config", "user.name", "GitReins Tests")
    _git(main, "config", "user.email", "gitreins-tests@example.invalid")
    (main / "base.txt").write_text("base\n", encoding="utf-8")
    _git(main, "add", "base.txt")
    _git(main, "commit", "-qm", "initial")
    return main


def _tree_hash(tree: Path) -> str:
    """The tree object the worktree's index resolves to (byte-stable probe)."""
    return _git(tree, "write-tree").stdout.strip()


def _merge_task_branch(main: Path, branch: str) -> None:
    _git(main, "merge", "--ff-only", "-q", branch)


def test_reconciliation_claims_owned_and_never_touches_foreign(tmp_path: Path) -> None:
    """A1: the owned worktree is cleaned as today; the foreign one is untouched
    (tree hash byte-equal) and is reported classified as foreign/unclaimed."""
    main = _make_repo(tmp_path)
    manager = WorktreeManager(main)

    owned_record, created = manager.create("TASK-A")
    assert created is True
    owned_tree = Path(owned_record.path)

    # The foreign worktree: created directly with plain `git worktree add`,
    # never registered with the manager.
    foreign_tree = tmp_path / "main-wt" / "foreign"
    _git(main, "worktree", "add", "-b", "feature/foreign", str(foreign_tree))
    (foreign_tree / "tracked.txt").write_text("foreign work\n", encoding="utf-8")
    _git(foreign_tree, "add", "tracked.txt")  # staged, uncommitted: hash ≠ HEAD
    (foreign_tree / "UNTRACKED.txt").write_text("untracked evidence\n", encoding="utf-8")
    foreign_hash_before = _tree_hash(foreign_tree)

    # The owned worktree carries real merged work — clean reaps it as today.
    (owned_tree / "work.txt").write_text("work\n", encoding="utf-8")
    _git(owned_tree, "add", "work.txt")
    _git(owned_tree, "commit", "-qm", "task work")
    _merge_task_branch(main, owned_record.branch)

    report = manager.clean()
    reconciliation = manager.reconcile_report()

    # Owned worktree: cleaned exactly as before GR-203.
    assert report["removed"] == ["TASK-A"]
    assert not owned_tree.exists()

    # Foreign worktree: tree hash byte-equal before and after; every file intact.
    assert foreign_tree.is_dir()
    assert _tree_hash(foreign_tree) == foreign_hash_before
    assert (foreign_tree / "UNTRACKED.txt").read_text(encoding="utf-8") == ("untracked evidence\n")

    # Foreign worktree: reported, classified as foreign/unclaimed.
    foreign_entry = {
        "path": str(foreign_tree.resolve()),
        "branch": "refs/heads/feature/foreign",
        "classification": "foreign",
    }
    assert foreign_entry in report["foreign"]
    assert foreign_entry in reconciliation["foreign"]
    assert all(entry["classification"] == "foreign" for entry in report["foreign"])


def test_clean_never_reaps_a_foreign_tree_on_a_registered_path(tmp_path: Path) -> None:
    """The ownership gate: a registry record whose default-path tree was
    replaced by a foreign worktree on another branch is kept and reported —
    the foreign tree (its uncommitted work included) is never modified."""
    main = _make_repo(tmp_path)
    manager = WorktreeManager(main)
    record, _created = manager.create("TASK-B")
    tree = Path(record.path)
    (tree / "work.txt").write_text("work\n", encoding="utf-8")
    _git(tree, "add", "work.txt")
    _git(tree, "commit", "-qm", "task work")
    _merge_task_branch(main, record.branch)  # record is reapable (merged)

    # Replace the managed tree with a foreign worktree on another branch.
    _git(main, "worktree", "remove", "--force", str(tree))
    _git(main, "branch", "side-foreign")
    _git(main, "worktree", "add", str(tree), "side-foreign")
    (tree / "FOREIGN.txt").write_text("foreign\n", encoding="utf-8")
    _git(tree, "add", "FOREIGN.txt")
    foreign_hash = _tree_hash(tree)

    report = manager.clean()

    # The foreign tree survived byte-identical, and the record was kept with a
    # reason naming the refusal instead of being reaped through it.
    assert tree.is_dir()
    assert _tree_hash(tree) == foreign_hash
    assert (tree / "FOREIGN.txt").read_text(encoding="utf-8") == "foreign\n"
    assert ("TASK-B", "merged") in report["kept"]
    assert "TASK-B" in report["kept_reasons"]
    assert "foreign" in report["kept_reasons"]["TASK-B"]
    assert "TASK-B" in manager._load_registry()
