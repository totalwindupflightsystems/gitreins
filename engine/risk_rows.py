"""Deterministic, advisory risk rows derived from the evaluated change set.

These rows deliberately have no connection to the grading decision. They name
changes a human may want to inspect (credential-shaped paths and broad diffs)
without involving an LLM or changing the task verdict.
"""

from __future__ import annotations

import fnmatch
import subprocess
from collections.abc import Iterable
from typing import Any

SENSITIVE_PATH_PATTERNS = (
    "*.pem",
    "*.key",
    "id_rsa*",
    ".env*",
    "*credential*",
    "*secret*",
    "*token*",
)
BROAD_DIFF_FILE_THRESHOLD = 20
ENGINE_BLAST_RADIUS_THRESHOLD = 5


def _git_paths(workdir: str, args: list[str]) -> list[str]:
    """Return NUL-delimited paths from one best-effort git read."""
    try:
        completed = subprocess.run(
            ["git", *args],  # noqa: S607 - git resolved via PATH by design
            cwd=workdir,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if completed.returncode != 0:
        return []
    return [path.decode(errors="replace") for path in completed.stdout.split(b"\0") if path]


def collect_changed_files(workdir: str) -> list[str]:
    """Collect the same evaluated diff used by the judge, including clean HEADs.

    ``git diff HEAD`` covers staged and unstaged work. When it is empty, the
    judge anchors on the latest commit; use that commit's first-parent diff
    here too, which also handles merge commits whose combined diff is empty.
    Unavailable git metadata yields no paths and therefore no risk rows.
    """
    paths = _git_paths(workdir, ["diff", "--name-only", "-z", "HEAD"])
    if not paths:
        paths = _git_paths(
            workdir,
            ["diff", "--first-parent", "--name-only", "-z", "HEAD~1", "HEAD"],
        )
    return sorted(set(paths))


def _is_sensitive_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    basename = normalized.rsplit("/", 1)[-1]
    return any(
        fnmatch.fnmatchcase(normalized, pattern) or fnmatch.fnmatchcase(basename, pattern)
        for pattern in SENSITIVE_PATH_PATTERNS
    )


def build_risk_rows(
    changed_files: Iterable[str], config: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Return deterministic advisory rows for *changed_files*, or ``[]``.

    No row has a graded status and no caller needs to consult ``passed`` to
    construct these. ``ungraded: true`` is explicit so downstream consumers
    cannot mistake the advisory entries for failing criteria.
    """
    paths = sorted({path.replace("\\", "/") for path in changed_files if path})
    rows: list[dict[str, Any]] = []

    from engine.guard_manager import _sensitive_path_override_globs

    override_globs = _sensitive_path_override_globs(config or {})
    sensitive = [
        path
        for path in paths
        if _is_sensitive_path(path)
        and not any(
            fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], glob)
            for glob in override_globs
        )
    ]
    if sensitive:
        rows.append(
            {
                "kind": "sensitive-path",
                "paths": sensitive,
                "reason": (
                    "Changed paths match sensitive-name patterns; review for exposed "
                    "credentials or private keys."
                ),
                "ungraded": True,
            }
        )

    engine_paths = [path for path in paths if path.startswith("engine/")]
    broad_diff = len(paths) > BROAD_DIFF_FILE_THRESHOLD
    wide_engine_diff = len(engine_paths) >= ENGINE_BLAST_RADIUS_THRESHOLD
    if broad_diff or wide_engine_diff:
        reasons: list[str] = []
        if broad_diff:
            reasons.append(
                f"diff touches {len(paths)} files (more than {BROAD_DIFF_FILE_THRESHOLD})"
            )
        if wide_engine_diff:
            reasons.append(
                f"diff touches {len(engine_paths)} engine/ files "
                f"(at least {ENGINE_BLAST_RADIUS_THRESHOLD})"
            )
        rows.append(
            {
                "kind": "blast-radius",
                "paths": paths if broad_diff else engine_paths,
                "reason": "Broad change set: " + "; ".join(reasons) + ".",
                "ungraded": True,
            }
        )

    return rows


def risk_rows_for_result(workdir: str, result: Any) -> list[dict[str, Any]]:  # noqa: ANN401 - judge result is intentionally duck-typed
    """Read a result's precomputed rows, or derive and cache them once.

    Both verdict.json and the status dict call this helper, so they share one
    deterministic row list. An explicit empty list suppresses git discovery,
    which is useful for callers that already measured a clean change set.
    """
    cached = getattr(result, "risk_rows", None)
    if isinstance(cached, list):
        return cached
    from gitreins.cli import load_config

    rows = build_risk_rows(collect_changed_files(workdir), load_config(workdir))
    try:
        result.risk_rows = rows
    except (AttributeError, TypeError):
        pass
    return rows
