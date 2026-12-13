#!/usr/bin/env python3
"""
GitReins CLI — Human-usable command line.

Usage:
    gitreins install
    gitreins init [--reset]
    gitreins doctor [--fix] [--config <path>]
    gitreins task create <id> <title> [criteria...]
    gitreins task start <id>
    gitreins task complete <id>
    gitreins task list [--status pending|in_progress|complete]
    gitreins task delete <id>
    gitreins task worktree <id> [--tick <id>]
    gitreins worktree doctor
    gitreins worktree list
    gitreins worktree fleet <manifest.json> [--merge]
    gitreins worktree fresh --cmd "<command>" [--keep --timeout <seconds>]
    gitreins worktree repro --cmd "<command>" -k <N> [--concurrency <C>]
    gitreins worktree dogfood [--keep --skip-judge]
    gitreins worktree clean [--confirm-stale-orphan]
    gitreins worktree merge <id> [--force --actor <actor>]
    gitreins qa list [--json]
    gitreins qa record --project <name> [--verdict PASS|FAIL --cell <name>=<status> ...]
    gitreins guard run
    gitreins judge <id>
    gitreins judge [<id>] --ephemeral --title <title> --criterion <criterion> ...
    gitreins commit <message>
    gitreins mcp-server
    gitreins serve [--repo <path>] [--port <port>] [--project <name>]
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

import yaml

from engine.version import __version__
from engine import install_manifest
from engine import doctor
from engine.config_schema import (
    ConfigIssue,
    validate_config,
    validate_config_file,
    validate_review_contract_file,
)
from engine.repo_paths import (
    WorktreeResolutionError,
    resolve_worktree_paths,
)

if TYPE_CHECKING:
    from engine.antares import AntaresFinding, AntaresScanner
    from engine.guard_manager import GuardManager
    from engine.judge import Judge, JudgeResult
    from engine.llm import LLMClient
    from engine.resolution import ResolutionVerdict
    from engine.task_manager import Task, TaskManager
    from engine.types import Tier1Result

    # Registry type shared by the ``_add_*_parser`` CLI builders (annotation
    # only — TYPE_CHECKING keeps the subscript unevaluated at runtime, where
    # ``argparse._SubParsersAction`` is not subscriptable before Python 3.12).
    _SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]

INSTALL_DEFAULT_TEST_COMMAND = "pytest -x --tb=short"
GITREINS_GITIGNORE_ENTRIES = (
    ".gitreins/tasks.yaml",
    ".gitreins/config.yaml.bak",
    ".gitreins/usage.jsonl",
    # DF-018: guard run logs (one full log per guard run). Without this
    # entry every consumer repo that runs the guard would show an untracked
    # .gitreins/logs/ in `git status`.
    ".gitreins/logs/",
    # DF-GITREINS-POC-31: the QA run ledger (`gitreins qa record`, and every
    # `worktree fresh|repro|dogfood` run) is a runtime artifact, not user
    # history — a row carries the agent id, the server, evidence paths under
    # a fleet host, findings and the landed commit. Without this entry a
    # routine `git add -A` commits fleet infrastructure into the consumer's
    # repo. Versioning the ledger is an opt-IN: point GITREINS_QA_LEDGER at a
    # tracked path.
    ".gitreins/qa-ledger.jsonl",
    # DF-GITREINS-POC-47: the rest of the runtime surface an ordinary run
    # writes.  Without these entries `git status` reports the harness's own
    # bookkeeping as untracked dirt, and `worktree fleet --merge` then refuses
    # EVERY lane with "canonical main has uncommitted changes" — a stock
    # consumer install could not merge at all (the main-tree gate exempts
    # exactly this surface; keep the two lists in step).
    ".gitreins/worktrees.json",
    ".gitreins/worktrees.lock",
    ".gitreins/disposable.json",
    ".gitreins/disposable.lock",
    ".gitreins/tasks.yaml.lock",
    # DF-GITREINS-POC-48: the merge-gate verdict document an ephemeral judge
    # run writes when asked (`judge --ephemeral --persist-verdict`).  It is a
    # runtime artifact, not history (the durable record lives in
    # .gitreins/history/) — without this entry every lane that used the flag
    # would show an untracked `.gitreins/verdicts/` in `git status`.
    ".gitreins/verdicts/",
    # DF-GITREINS-POC-96: the repo-produced quality artifact.  The artifact
    # contract (docs/quality-metrics.md) stamps `produced_at` provenance with a
    # fresh timestamp on every invocation that reads the snapshot, so a
    # CONFORMING producer rewrites the file after every guard/judge/doctor run;
    # measured: `git check-ignore -v .gitreins/quality.json` -> rc 1 and one
    # `git add -A` tracked it, leaving ` M .gitreins/quality.json` in every
    # `git status` afterwards.  Ignored by default (like its 11 siblings):
    # versioning it is an opt-IN — git keeps versioning an already-tracked
    # path, so a repo that committed it before this entry loses nothing.  The
    # configured `quality.artifact_path` is protected too (see
    # _gitignore_entries_for_project).
    ".gitreins/quality.json",
    ".gitreins/review-state.json",
    ".gitreins/review-state.lock",
    ".gitreins/review-state.corrupt-*",
    ".gitreins/review-state.recovery-required",
)

# EVID-003: the id an ephemeral judge run carries when none was given on the
# command line. It is a LABEL, never a key in any store — an ephemeral task is
# built in memory and persisted nowhere.
EPHEMERAL_TASK_ID_PREFIX = "ephemeral"

DEFAULT_GITREINS_CONFIG = """\
# GitReins Configuration

# ── Global defaults (overrides engine.config.GitReinsDefaults) ─────
defaults:
  # model: deepseek-v4-flash            # default LLM
  max_iterations: 100                   # LLM turns (-1 = unlimited)
  # max_time: "30m"                     # wall clock
  max_input_tokens: "10M"               # 10 million
  max_output_tokens: "1M"               # 1 million
  tool_call_weight: 0.1                 # fraction per tool call
  check_for_updates: true               # check PyPI on each run
  update_check_ttl: "24h"               # re-check after this period
  max_concurrent_worktrees: 2             # bounded fleet concurrency
  worktree_venv_source: ".venv"            # shared source under canonical main
  worktree_venv_name: ".venv"              # destination name in each tree

# ── Disposable and fleet worktrees ───────────────────────────────
worktree_fleet:
  disk_ceiling_mb: 4096                   # <=0 means unlimited
quality:
  enabled: false
  command: ""
  artifact_path: ""
  targets_source: ""
  per_metric_mode: {}
  timeout: 300
# Optional Auger spec-alignment guard (GR-154); disabled preserves legacy hooks.
spec_alignment:
  enabled: false
  command: ""                       # argv command; reads staged diff from stdin
  endpoint: ""                       # alternatively, HTTPS JSON POST endpoint
  spec_root: "specs"                 # passed as an absolute repository path
  mode: "warn"                       # confirmed fail: "warn" or "block"
  missing_checker: "warn"            # checker unavailable/invalid: "warn" or "block"
  timeout: 30                         # seconds; process group is always joined
  protocol_version: "1"               # Auger compatibility handshake
  min_checker_version: "1.0.0"
guards:
  secrets: true
  lint: true
  tests: true
  test_mode: "full"                      # "full" or "diff" (smart)
  test_command: "pytest -x --tb=short"
  # TRUST-001: a run where a substantive gate (lint/tests/lsp) did no work is a
  # DEGRADED pass and exits 2 unless this is true. `init` writes true so the
  # first commit on a fresh repo is not blocked; set false to fail loud.
  allow_skips: true
  # dead_code: true    # opt-in: Python dead-code detection (AST-based)
  # skylos: true       # opt-in: multi-language dead code + AI mistake detection

# ── Evaluator caps ───────────────────────────────────────────────
evaluator:
  max_iterations: 100

# ── Verdict history persistence ──────────────────────────────────
history:
  enabled: true           # false = don't save verdicts
  # path: ".gitreins/history"   # where to store (relative to repo)
  storage: "git"          # "git" = auto-commit to gitreins branch
                          # "filesystem" = write files only, no git
  max_verdicts: 1000      # auto-prune old entries past this limit
"""

PRE_COMMIT_HOOK = """\
#!/usr/bin/env bash
# gitreins-managed — this hook is written by `gitreins install` and recorded in
# .gitreins/install-manifest.json. `gitreins disable` disarms it, `uninstall`
# removes it, and a pre-existing user hook is restored from .gitreins/backups/.
# GitReins pre-commit hook — runs Tier 1 guards on staged changes.
# The gitreins command is PINNED at install time (DF-011): a bare
# `gitreins` resolves via PATH at commit time and can silently run a
# different version that skips guards. The command below is replaced
# with the absolute path (or `python -m gitreins`) of the binary that
# ran `gitreins install`.

# GR-169: no config means the guard CANNOT run — refuse the commit instead of
# passing it. This branch used to `exit 0`, so a repo whose .gitreins/ was
# deleted (or whose config was never written) committed completely ungraded
# while the hook reported success. Exit 2 is the DEGRADED code: distinct from
# 1 ("a gate failed"), and never 0.
REPO_ROOT="$(git rev-parse --show-toplevel)"
if [ ! -f "$REPO_ROOT/.gitreins/config.yaml" ]; then
    echo "gitreins: DEGRADED — no .gitreins/config.yaml in $REPO_ROOT." >&2
    echo "  The guard cannot grade this commit, so the commit is refused (exit 2)." >&2
    echo "  Fix: run 'gitreins init' (or restore the config); 'gitreins uninstall' removes this hook." >&2
    exit 2
fi

cd "$REPO_ROOT"
# PROF-002-adjacent: commit time judges the STAGED DIFF, so the Tier 1 secrets
# scan runs `gitleaks protect --staged` — O(changed files), not O(worktree).
# Without this every commit walked the entire tree, and concurrent fleet commits
# stacked several 16-core scans into host-wide saturation. The judge's tier 1
# pass does NOT set this and keeps the full-tree scope: it grades the committed
# tree, where staged-only would be the wrong scope.
export GITREINS_GUARD_STAGED=1
__GITREINS_CMD__
exit $?
"""


def _resolve_gitreins_invocation() -> str | None:
    """Resolve the gitreins invocation to hardcode in the pre-commit hook.

    The hook must run the SAME installation that ran `install`. A bare
    `gitreins` resolves via PATH at commit time and can silently pick a
    different version (DF-011: a stale 0.8.1 earlier on PATH let real
    secrets through while the repo's .venv had an older patch release). Resolution
    order:

      1. ``sys.argv[0]`` — the script that actually launched this
         process (the binary that ran `install`). Immune to PATH
         shadowing at install time AND at commit time.
      2. ``sys.executable -m gitreins`` — the interpreter running this
         code imports the same installation by construction.
      3. ``None`` — caller falls back to bare `gitreins` with a warning.

    Returns the shell-quoted invocation (without the ``guard`` command).
    """
    argv0 = os.path.realpath(sys.argv[0])
    if (
        argv0
        and os.path.basename(argv0) == "gitreins"
        and os.path.isfile(argv0)
        and os.access(argv0, os.X_OK)
    ):
        return shlex.quote(argv0)
    if sys.executable:
        return f"{shlex.quote(sys.executable)} -m gitreins"
    return None


def _render_pre_commit_hook() -> str:
    """Render the pre-commit hook with the gitreins invocation pinned.

    PERF-1: the hook passes ``--quality-async`` so the repo-owned quality
    producer runs in the background and never delays the commit; fresh numbers
    are still produced before push by the pre-push hook (quality-ensure).
    """
    invocation = _resolve_gitreins_invocation()
    if invocation is None:
        return PRE_COMMIT_HOOK.replace(
            "__GITREINS_CMD__",
            "# WARNING: no gitreins binary or interpreter resolvable at install\n"
            "# time — falling back to PATH lookup (a different version may run).\n"
            "gitreins guard --quality-async",
        )
    return PRE_COMMIT_HOOK.replace("__GITREINS_CMD__", f"{invocation} guard --quality-async")


def _render_pre_push_hook() -> str:
    """Scan every outgoing ref update before Git sends objects to a remote.

    PERF-1: quality-ensure runs the repo-owned producer to completion first
    (and enforces an opt-in block-mode miss), then push-check scans the
    outgoing range for secrets. A producer that is disabled or unavailable
    exits 0 and never blocks the push.
    """
    invocation = _resolve_gitreins_invocation() or "gitreins"
    return (
        "#!/bin/sh\n"
        "# gitreins-managed — written by `gitreins install`; see .gitreins/install-manifest.json\n"
        f"{invocation} quality-ensure || exit $?\n"
        "while read local_ref local_sha remote_ref remote_sha; do\n"
        f'  {invocation} push-check "$local_sha" "$remote_sha" || exit $?\n'
        "done\n"
    )


_REPORTED_CONFIG_ISSUES: set[tuple[str, float]] = set()


def _emit_config_issues(config_path: str, issues: list) -> None:
    """Report schema issues once per (file, mtime) per process (GR-160).

    The loader is called repeatedly in one run (guard, judge, commit all load
    config), so the same warning must not be printed four times. Issues never
    fail the load: a config shared across GitReins versions may legitimately
    carry a key this build does not know.
    """
    if not issues:
        return
    try:
        stamp = os.path.getmtime(config_path)
    except OSError:
        stamp = 0.0
    key = (config_path, stamp)
    if key in _REPORTED_CONFIG_ISSUES:
        return
    _REPORTED_CONFIG_ISSUES.add(key)
    logger = logging.getLogger("gitreins")
    for issue in issues:
        logger.warning("%s: %s", config_path, issue.render())


def load_config(workdir: str) -> dict[str, Any]:
    """Load .gitreins/config.yaml, returning {} if not found.

    WARNING: If the file exists but cannot be parsed (YAML syntax error,
    encoding issue, etc.), this function logs a warning and returns {}.
    Callers that write config back to disk (e.g. cmd_init) MUST check
    whether the original file existed before treating an empty return
    as "no config" — otherwise they will overwrite a broken-but-valuable
    config file with auto-generated defaults.

    GR-160: a successful parse is validated against the keys GitReins actually
    reads. Unknown keys, wrong types and bad enum values are reported as
    warnings — never silently ignored, never fatal — because one config file is
    commonly shared across several GitReins versions.
    """
    logger = logging.getLogger("gitreins")
    config_path = os.path.join(workdir, ".gitreins", "config.yaml")
    if not os.path.isfile(config_path):
        return {}
    try:
        with open(config_path) as f:
            data = yaml.safe_load(f)
            if data is None:
                return {}
            loaded = cast(dict[str, Any], data)
            _emit_config_issues(config_path, validate_config(loaded))
            return loaded

    except yaml.YAMLError as e:
        logger.warning(
            "Failed to parse %s: %s — config file exists but YAML is invalid. "
            "Callers: do NOT overwrite this file with defaults. "
            "User: fix the YAML syntax before running 'gitreins init'.",
            config_path,
            e,
        )
        return {}
    except Exception as e:
        logger.warning("Failed to load %s: %s", config_path, e)
        return {}


def _require_guard_config(workdir: str) -> str:
    """Refuse to run guards in a repo with no .gitreins/config.yaml.

    GR-GAP-051: every guard falls back to built-in defaults when the
    config file is absent, so ``gitreins guard`` printed a green
    "Tier 1 Guards: PASS" and ``gitreins commit`` committed unguarded —
    a false green light (see DF-GITREINS-POC-2). Fail loud instead.

    Returns the config path when it exists. Prints the fix to stderr and
    exits 1 when it does not. Deliberately NOT inside
    ``GuardManager.run_all()`` — library/MCP callers and unit-test
    fixtures construct ``GuardManager`` directly with ``config=None``
    and must keep working.
    """
    config_path = os.path.join(workdir, ".gitreins", "config.yaml")
    if not os.path.isfile(config_path):
        print(
            "no .gitreins/config.yaml — run `gitreins init` first",
            file=sys.stderr,
        )
        sys.exit(1)
    return config_path


def _safe_overwrite(path: str, content_func: Callable[[io.StringIO], object]) -> str | None:
    """Write content to path, backing up the original if it exists.

    Args:
        path: Absolute or relative path to write.
        content_func: Callable that writes to an open file handle, e.g.
            lambda f: f.write(text) or lambda f: yaml.dump(data, f).

    Creates parent directories if missing. Creates a .bak copy of the
    original file before overwriting. The caller is responsible for
    ensuring the content is valid before calling — this is a write
    safety net, not a content validator.

    Returns the bak_path if a backup was created, else None.
    """
    import io
    import shutil

    # Serialize to a buffer first so the write can be skipped entirely when
    # the content is unchanged — keeps 'gitreins init' truly idempotent
    # (DF-022): a second run on an up-to-date repo is a no-op (no rewrite,
    # no backup churn) and reports "No changes needed".
    buf = io.StringIO()
    content_func(buf)
    new_content = buf.getvalue().encode("utf-8")

    bak_path = None
    if os.path.isfile(path) and os.path.getsize(path) > 0:
        with open(path, "rb") as f:
            old_content = f.read()
        if old_content == new_content:
            return None
        bak_path = path + ".bak"
        shutil.copy2(path, bak_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(new_content)
    return bak_path


def get_workdir() -> str:
    """Find the git repo root."""
    import subprocess

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607 - git resolved via PATH by design
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip()
    except Exception:
        return os.getcwd()


def _check_for_updates() -> None:
    """Check PyPI for a newer version. Prints notice to stderr if available."""
    try:
        from engine.config import check_for_update

        msg = check_for_update(workdir=get_workdir())
        if msg:
            print(f"  \033[33m{msg}\033[0m", file=sys.stderr)
    except Exception:
        pass  # never block on update check failures


def _ensure_gitignore_entry(workdir: str, entry: str) -> tuple[bool, str]:
    """Ensure `entry` is present in <workdir>/.gitignore (create if absent).

    Returns (changed, message). Shared by cmd_install and cmd_init so both
    activation paths protect GitReins' local runtime files from accidental
    commits (GR-GAP-025, DF-GITREINS-POC-3).
    """
    gitignore_path = os.path.join(workdir, ".gitignore")
    existing = ""
    if os.path.isfile(gitignore_path):
        with open(gitignore_path) as f:
            existing = f.read()
    already_present = any(line.strip() == entry for line in existing.splitlines())
    if already_present:
        return False, f"{entry} already in .gitignore"
    with open(gitignore_path, "a") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write(entry + "\n")
    return True, f".gitignore (added {entry})"


def _gitignore_entries_for_project(
    workdir: str, lang: dict[str, Any] | None = None
) -> tuple[str, ...]:
    """Return the GitReins-generated files to protect in this project.

    The universal entries cover GitReins state and telemetry. Python projects
    also get the standard interpreter cache exclusion; other languages should
    not receive a language-specific rule just because ``install`` was run.

    DF-GITREINS-POC-96: the repo's configured ``quality.artifact_path`` is
    appended when it is set and repo-relative (``install`` runs before a user
    may ever invoke the guard, so the artifact is protected from the first
    ``git add -A`` rather than from the first quality run).  A repo whose
    config cannot be read still gets every static entry.
    """
    if lang is None:
        lang = _detect_language(workdir)
    entries = list(GITREINS_GITIGNORE_ENTRIES)
    if lang.get("is_python"):
        entries.append("__pycache__/")
    configured = _configured_quality_artifact_entry(workdir)
    if configured and configured not in entries:
        entries.append(configured)
    return tuple(entries)


def _configured_quality_artifact_entry(workdir: str) -> str | None:
    """The configured ``quality.artifact_path`` as a .gitignore entry, or None.

    DF-GITREINS-POC-96: the canonical artifact has its own static entry in
    ``GITREINS_GITIGNORE_ENTRIES``; this protects the CONFIGURED path when the
    repo repointed it (e.g. ``reports/qm.json``).  A malformed config, a
    non-string path, or a path that escapes the repo (absolute or ``..``) —
    never a valid .gitignore entry — yields None instead of an exception.
    """
    try:
        from engine.config import load_raw_config

        raw = load_raw_config(workdir).get("quality")
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    path = raw.get("artifact_path")
    if not isinstance(path, str):
        return None
    path = path.strip()
    if not path:
        return None
    if os.path.isabs(path) or path.startswith("~"):
        return None
    if Path(path).parts and ".." in Path(path).parts:
        return None
    return path.rstrip("/")


def _ensure_gitignore_entries(workdir: str, entries: tuple[str, ...]) -> list[str]:
    """Append missing entries and return messages for entries that changed it."""
    changed = []
    for entry in entries:
        entry_changed, message = _ensure_gitignore_entry(workdir, entry)
        if entry_changed:
            changed.append(message)
    return changed


def cmd_install(_args: argparse.Namespace) -> None:
    """One-command GitReins activation for the current repo.

    Creates:
      - .gitreins/config.yaml   (default config if missing)
      - .git/hooks/pre-commit   (runs `gitreins guard` on staged changes)
      - .gitignore              (adds GitReins runtime entries, plus
                                 `__pycache__/` for Python projects)

    For smarter auto-detection, use: gitreins init
    """

    workdir = get_workdir()
    git_dir = os.path.join(workdir, ".git")
    hooks_dir = os.path.join(git_dir, "hooks")
    gitreins_dir = os.path.join(workdir, ".gitreins")
    config_path = os.path.join(gitreins_dir, "config.yaml")
    hook_path = os.path.join(hooks_dir, "pre-commit")
    pre_push_path = os.path.join(hooks_dir, "pre-push")

    if not os.path.isdir(git_dir):
        print(f"Error: {workdir} is not a git repository (no .git directory).")
        print("Run `git init` first, then re-run `gitreins install`.")
        sys.exit(1)

    hooks_override = None
    try:
        hooks_override = subprocess.run(
            ["git", "config", "--get", "core.hooksPath"],
            cwd=workdir,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        # No git on PATH at all (e.g. a narrowly constructed test PATH):
        # the old pre-gate behavior was to install without consulting git,
        # so keep working rather than crash. Nothing was measured, so skip
        # the whole gate — fail-open matches every gate-skip convention.
        hooks_override = None
    if (
        hooks_override is not None
        and hooks_override.returncode == 0
        and hooks_override.stdout.strip()
    ):
        # Git reads hooks from EXACTLY ONE directory: core.hooksPath if set,
        # else .git/hooks. A hooksPath that RESOLVES to the repo's own hooks
        # dir (e.g. the remedy value `.git/hooks`, or its absolute form) keeps
        # the installed hooks live — accept it silently. Only a path resolving
        # ELSEWHERE (global ~/.hermes/hooks, a custom dir, a nonexistent path)
        # means hooks written under {hooks_dir} would not run: refuse.
        # Normalization is in-memory only (no filesystem writes).
        configured_raw = hooks_override.stdout.strip()
        if os.path.isabs(configured_raw):
            configured_resolved = os.path.realpath(configured_raw)
        else:
            configured_resolved = os.path.realpath(
                os.path.join(workdir, os.path.normpath(configured_raw))
            )
        if configured_resolved != os.path.realpath(hooks_dir):
            print(
                "Error: Git core.hooksPath is configured, so hooks written under "
                f"{hooks_dir} would not run ({configured_raw}). Configure Git to use "
                "the repository hooks path, then rerun `gitreins install`: "
                "git config --local core.hooksPath .git/hooks",
                file=sys.stderr,
            )
            sys.exit(1)

    created = []
    skipped = []

    # 1. .gitreins/config.yaml
    os.makedirs(gitreins_dir, exist_ok=True)
    if os.path.isfile(config_path):
        skipped.append(config_path)
    else:
        with open(config_path, "w") as f:
            f.write(DEFAULT_GITREINS_CONFIG)
        created.append(config_path)

    # 2. hooks — back up anything the user already had, then write ours.
    # GR-161: the backup is recorded in the manifest so `disable` can hand the
    # repo back to its owner and `uninstall` can restore it rather than guess.
    os.makedirs(hooks_dir, exist_ok=True)
    artifacts: list[Any] = []
    for name, target, body in (
        ("pre-commit", hook_path, _render_pre_commit_hook()),
        ("pre-push", pre_push_path, _render_pre_push_hook()),
    ):
        backup_rel = install_manifest.backup_displaced(workdir, target, name)
        if backup_rel:
            created.append(f"{target} (your existing hook saved to {backup_rel})")
        elif os.path.isfile(target):
            created.append(f"{target} (refreshed)")
        else:
            created.append(target)
        with open(target, "w") as f:
            f.write(body)
        os.chmod(target, 0o755)
        artifacts.append(
            install_manifest.Artifact(
                path=os.path.relpath(target, workdir),
                kind="hook",
                sha256=install_manifest.sha256_file(target),
                backup=backup_rel,
            )
        )
    if os.path.isfile(config_path):
        artifacts.append(
            install_manifest.Artifact(
                path=os.path.relpath(config_path, workdir),
                kind="config",
                sha256=install_manifest.sha256_file(config_path),
            )
        )
    manifest_file = install_manifest.record_install(workdir, artifacts)
    created.append(f"{manifest_file} (manifest of what GitReins owns)")

    # 3. .gitignore — protect GitReins state and runtime artifacts
    for gitignore_msg in _ensure_gitignore_entries(
        workdir, _gitignore_entries_for_project(workdir)
    ):
        created.append(gitignore_msg)

    # 4. Success summary
    print(f"GitReins installed in {workdir}")
    print()
    print("Created:")
    for path in created:
        print(f"  + {path}")
    if skipped:
        print()
        print("Skipped:")
        for path in skipped:
            print(f"  - {path}")
    print()
    print("Next steps:")
    print("  - Run smart init:  gitreins init")
    print("  - Create a task:  gitreins task create <id> <title> [criteria...]")
    print("  - Run guards:     gitreins guard")
    print("  - Try the hook:   make a change, git add ., git commit -m 'test'")


def _load_init_config(workdir: str, config_path: str) -> dict[str, Any]:
    """Load existing config for init, refusing to clobber a broken-but-present file.

    CRITICAL: load_config returns {} for BOTH "file doesn't exist" AND
    "YAML parse error". We must NOT overwrite a broken-but-existent config
    with auto-generated defaults — that silently nukes user settings.
    """
    config_exists = os.path.isfile(config_path) and os.path.getsize(config_path) > 0
    existing = load_config(workdir)
    if existing and not isinstance(existing, dict):
        # GR-194: a file whose ROOT is a list or scalar parses "successfully"
        # but is not a mapping cmd_init can merge — refuse loudly rather than
        # crash (list assignment) or clobber (build a fresh dict anyway).
        if config_exists:
            print(
                f"Error: {config_path} is a {type(existing).__name__}, not a mapping.\n"
                f"Fix the YAML structure in that file, then re-run 'gitreins init'.\n"
                f"To start fresh (discarding existing config), use --reset.",
                file=sys.stderr,
            )
            sys.exit(1)
        existing = {}
    if not existing:
        if config_exists:
            print(
                f"Error: {config_path} exists but could not be parsed.\n"
                f"Fix the YAML syntax in that file, then re-run 'gitreins init'.\n"
                f"To start fresh (discarding existing config), use --reset.",
                file=sys.stderr,
            )
            sys.exit(1)
        existing = {}
    return existing


def _update_guards_section(
    existing: dict[str, Any],
    args: argparse.Namespace,
    lang_info: dict[str, Any],
    test_cmd: str,
    static_tools: list[str],
    changed: list[str],
) -> None:
    """Build or fill the guards section (reset replaces, else additive fill)."""
    if "guards" not in existing or args.reset:
        existing["guards"] = _build_guards_section(lang_info, test_cmd, static_tools)
        # TRUST-001: fresh repos get allow_skips: true — the first `gitreins
        # guard` on a clean tree is a DEGRADED pass, and a brand-new repo has
        # nothing to stage yet. The code-level default stays False (fail loud)
        # for configs that predate this key.
        existing["guards"].setdefault("allow_skips", True)
        _apply_default_timeout_pair(existing["guards"])
        changed.append("guards")
    else:
        # Fill in missing guard keys, then upgrade only the exact default that
        # `install` wrote. Any other value is user-authored and stays intact.
        guards = existing.setdefault("guards", {})
        updates = _fill_missing_guards(guards, lang_info, test_cmd, static_tools)
        if _upgrade_install_default_test_command(guards, test_cmd):
            updates.append("test_command")
        updates.extend(_apply_default_timeout_pair(guards))
        if updates:
            changed.append(f"guards (+{', '.join(updates)})")


def _apply_default_timeout_pair(guards: dict[str, Any]) -> list[str]:
    """Write an explicit coherent hook_timeout/test_timeout pair (DF-032).

    GuardManager treats an ABSENT hook_timeout as derived — it raises the run
    budget to test_timeout + slack and prints a mismatch warning on every
    single guard run of a config written by `install`/`init`. Writing the
    exact values the derivation produces makes the config explicit without
    changing any behavior: an explicit hook_timeout is honored as configured
    (QA-GITREINS-REVIEW-1), and a pair above the tests arm never warns. The
    constants are imported from engine.guard_manager so the writer and the
    deriver can never drift apart. Keys that already exist are user-authored
    and are never touched.
    """
    from engine.guard_manager import DEFAULT_TEST_TIMEOUT, HOOK_TIMEOUT_SLACK

    added: list[str] = []
    existing_test = guards.get("test_timeout")
    if existing_test is None:
        guards["test_timeout"] = DEFAULT_TEST_TIMEOUT
        added.append("test_timeout")
        effective_test_timeout = DEFAULT_TEST_TIMEOUT
    else:
        try:
            effective_test_timeout = int(existing_test)
        except (TypeError, ValueError):
            # A user-authored non-numeric test_timeout (e.g. "300s", coerced
            # later by the guard) is data, not a default: touch nothing.
            return added
    if "hook_timeout" not in guards:
        guards["hook_timeout"] = effective_test_timeout + HOOK_TIMEOUT_SLACK
        added.append("hook_timeout")
    return added


def _update_evaluator_history_sections(
    existing: dict[str, Any], args: argparse.Namespace, size: dict[str, Any], changed: list[str]
) -> None:
    """Evaluator caps + history block (reset replaces, else additive)."""
    # Evaluator section — size-appropriate caps
    if "evaluator" not in existing or args.reset:
        existing["evaluator"] = _build_evaluator_section(size)
        changed.append("evaluator")
    else:
        evaluator = existing.setdefault("evaluator", {})
        if "max_iterations" not in evaluator:
            evaluator["max_iterations"] = size["max_iterations"]
            changed.append("evaluator.max_iterations")

    # History section
    if "history" not in existing or args.reset:
        existing["history"] = {
            "enabled": True,
            "storage": "git",
            "max_verdicts": 1000,
        }
        changed.append("history")


def _update_fleet_resolution_sections(existing: dict[str, Any], changed: list[str]) -> None:
    """worktree_fleet policy + Jev resolution gate (both additive-only)."""
    # Disposable/fleet worktree policy — additive so existing settings stay intact.
    fleet = existing.setdefault("worktree_fleet", {})
    if not isinstance(fleet, dict):
        fleet = {}
        existing["worktree_fleet"] = fleet
        changed.append("worktree_fleet")
    if "disk_ceiling_mb" not in fleet:
        fleet["disk_ceiling_mb"] = 4096
        changed.append("worktree_fleet.disk_ceiling_mb")

    # Optional Auger spec-alignment guard (GR-154), always generated disabled.
    if "spec_alignment" not in existing:
        existing["spec_alignment"] = {
            "enabled": False,
            "command": "",
            "endpoint": "",
            "spec_root": "specs",
            "mode": "warn",
            "missing_checker": "warn",
            "timeout": 30,
            "protocol_version": "1",
            "min_checker_version": "1.0.0",
        }
        changed.append("spec_alignment")

    # Jev resolution gate (JEVRES-006) — additive like worktree_fleet: a fresh
    # or upgraded config gets the full block with EVERY SURFACE DISABLED (the
    # gate makes a real third-party egress and the judge-adjacent surfaces
    # await JEVRES-005's calibration numbers); a user-authored block is never
    # overwritten. See docs/jev-resolution-gate.md §9.
    from engine.config import GitReinsDefaults

    if "resolution" not in existing:
        existing["resolution"] = GitReinsDefaults().to_config_dict()["resolution"]
        changed.append("resolution")
    elif not isinstance(existing["resolution"], dict):
        # A user-written scalar (`resolution: true`) is data, not schema: keep
        # it verbatim — the enable gate reads it as "all surfaces off".
        changed.append("resolution (kept as written: not a mapping)")


def _write_init_config(
    gitreins_dir: str,
    config_path: str,
    existing: dict[str, Any],
    changed: list[str],
    allow_section_rebuild: bool = False,
) -> None:
    """Write the merged config back, recording the backup file when one was made.

    GR-194: when the file already exists the merge is applied at the TEXT
    level (engine.config.merge_config_text), so untouched lines — and every
    rationale comment on them — stay byte-identical instead of being lost to
    a wholesale yaml.dump. A file whose structure cannot be merged safely is
    refused loudly and left untouched, never silently re-dumped without its
    comments. ``allow_section_rebuild`` (``init --reset``) permits replacing a
    section whose keys were removed, which is the semantics reset asks for.
    Backup behaviour is unchanged (_safe_overwrite records one).
    """
    from engine.config import ConfigMergeError, merge_config_text

    os.makedirs(gitreins_dir, exist_ok=True)
    original_text = ""
    file_exists = os.path.isfile(config_path) and os.path.getsize(config_path) > 0
    if file_exists:
        try:
            with open(config_path, encoding="utf-8") as f:
                original_text = f.read()
        except (OSError, UnicodeDecodeError) as exc:
            print(
                f"Error: cannot read {config_path}: {exc}\n{config_path} left untouched.",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc

    def _warn_re_rendered(section: str) -> None:
        print(
            f"  Warning: section '{section}' could not be merged in place and was "
            "re-rendered — comments inside that section were not preserved.",
            file=sys.stderr,
        )

    if file_exists:
        try:
            merged_text = merge_config_text(
                original_text,
                existing,
                on_full_render=_warn_re_rendered,
                allow_section_rebuild=allow_section_rebuild,
            )
        except ConfigMergeError as exc:
            print(
                f"Error: {config_path} cannot be rewritten without losing comments: {exc}\n"
                f"{config_path} left untouched — fix the structure named above, "
                "then re-run 'gitreins init'.",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
        bak = _safe_overwrite(config_path, lambda f: f.write(merged_text))
    else:
        bak = _safe_overwrite(
            config_path,
            lambda f: yaml.dump(
                existing,
                f,
                default_flow_style=False,
                sort_keys=False,
            ),
        )
    if bak:
        changed.append(f"backup: {os.path.basename(bak)}")


def _ensure_pre_commit_hook(workdir: str, reset: bool, changed: list[str]) -> None:
    """Install the pre-commit hook when missing (or with --reset).

    ``.git`` is a file in linked and detached worktrees, so resolve Git's
    common hooks path instead of assuming a directory under the checkout.
    """
    hooks_result = subprocess.run(
        ["git", "-C", workdir, "rev-parse", "--git-path", "hooks"],  # noqa: S607 - git resolved via PATH by design
        capture_output=True,
        text=True,
        check=False,
    )
    hooks_dir = hooks_result.stdout.strip() or os.path.join(workdir, ".git", "hooks")
    if not os.path.isabs(hooks_dir):
        hooks_dir = os.path.join(workdir, hooks_dir)
    hook_path = os.path.join(hooks_dir, "pre-commit")
    if not os.path.isfile(hook_path) or reset:
        os.makedirs(hooks_dir, exist_ok=True)
        with open(hook_path, "w") as f:
            f.write(_render_pre_commit_hook())
        os.chmod(hook_path, 0o755)
        changed.append("pre-commit hook")


def _print_init_summary(
    existing: dict[str, Any],
    workdir: str,
    lang_info: dict[str, Any],
    size: dict[str, Any],
    test_cmd: str,
    changed: list[str],
) -> None:
    """Print the init banner, config summary, and static-analysis warnings."""
    print(f"GitReins init: {workdir}")
    print(f"  Language:    {lang_info['name']}")
    if lang_info["name"] == "unknown":
        # GR-GAP-026: empty/source-less repos can't be detected — warn loudly
        # instead of silently writing a gutted config the user discovers later.
        print(
            "  Warning: no source files detected — language detection was\n"
            "  inconclusive, so static_analysis stays disabled and language-specific\n"
            "  guards (ruff, mypy, go vet, ...) will NOT be configured.\n"
            "  Add your source files, then re-run 'gitreins init'.",
            file=sys.stderr,
        )
    print(f"  Packages:    {size['packages']}")
    persisted_test_cmd = existing["guards"].get("test_command", test_cmd)
    print(f"  Test cmd:    {persisted_test_cmd}")
    if persisted_test_cmd == "python3 -m pytest -x --tb=short":
        print(
            "  Note: using 'python3 -m pytest' — root module/package layout without pytest pythonpath "
            'config; add [tool.pytest.ini_options] pythonpath = ["."] to pyproject.toml '
            "to use bare pytest"
        )
    print(f"  Test mode:   {existing['guards'].get('test_mode', 'full')}")
    print(f"  Eval cap:    {existing['evaluator'].get('max_iterations', 100)} iterations")
    print(
        f"  History:     {existing.get('history', {}).get('enabled', True) and 'enabled' or 'disabled'}"
    )
    print(f"  Static analysis: {_static_analysis_status(existing['guards'], lang_info, workdir)}")
    if existing["guards"].get("static_analysis", False):
        # DF-019: warn loudly instead of letting "enabled (…)" imply the tools
        # run. Static analysers are an opt-in install; `pip install gitreins`
        # does not bring them. REVIEW-GITREINS-019: when the lane
        # selects no tool for this tree, the install hint is the wrong advice —
        # say what is actually missing instead of naming tools that would still
        # not be selected.
        _lane_tools, _lane_gap = _static_analysis_lane_selection(existing["guards"], workdir)
        absent_static = _missing_static_analysis_tools(existing["guards"]) if _lane_tools else []
        if not _lane_tools and _lane_gap:
            print(
                "  Warning: static analysis is enabled, but no tool is selected for this\n"
                f"  repository — {_lane_gap}. The guard reports the step as skipped\n"
                "  and grades nothing.",
                file=sys.stderr,
            )
        elif absent_static:
            print(
                "  Warning: static analysis is enabled, but these configured tools are not\n"
                "  installed — the guard reports the step as skipped and grades nothing until\n"
                "  they are:\n" + "\n".join(_static_analysis_install_lines(absent_static)) + "\n"
                "  (run 'gitreins setup-tools' to re-check availability)",
                file=sys.stderr,
            )
    print()
    if changed:
        print(f"Updated: {', '.join(changed)}")
    else:
        print("No changes needed — config is up to date.")


def cmd_init(args: argparse.Namespace) -> None:
    """Smart project initialization — detects language, size, and optimal config.

    Re-runnable: never overwrites existing config values, only adds missing sections.
    Use to upgrade config when new GitReins features ship.
    """
    workdir = get_workdir()
    gitreins_dir = os.path.join(workdir, ".gitreins")
    config_path = os.path.join(gitreins_dir, "config.yaml")

    # Detect project characteristics
    lang_info = _detect_language(workdir)
    test_cmd = _detect_test_command(workdir, lang_info)
    size = _detect_project_size(workdir, lang_info)
    static_tools = _detect_static_analysis_tools(workdir, lang_info)

    existing = _load_init_config(workdir, config_path)

    # Build or update sections
    changed: list[str] = []
    _update_guards_section(existing, args, lang_info, test_cmd, static_tools, changed)
    _update_evaluator_history_sections(existing, args, size, changed)
    _update_fleet_resolution_sections(existing, changed)
    _write_init_config(
        gitreins_dir, config_path, existing, changed, allow_section_rebuild=bool(args.reset)
    )
    _ensure_pre_commit_hook(workdir, args.reset, changed)

    # Generate .gitleaks.toml if missing (prevents scanning node_modules/.venv/vendor)
    gitleaks_path = os.path.join(workdir, ".gitleaks.toml")
    if not os.path.isfile(gitleaks_path):
        _generate_gitleaks_config(workdir, lang_info, gitleaks_path)
        changed.append(".gitleaks.toml")

    # Ensure GitReins state and runtime artifacts stay local. This mirrors
    # cmd_install so either activation path is safe (GR-GAP-025).
    changed.extend(
        _ensure_gitignore_entries(workdir, _gitignore_entries_for_project(workdir, lang_info))
    )

    _print_init_summary(existing, workdir, lang_info, size, test_cmd, changed)


# Canonical language token (engine.lang_detect) -> (cli flag, display name,
# legacy `type` token). The tokens are produced by engine.lang_detect, the
# single source of truth for language detection (DF-GITREINS-POC-16); this
# table only translates them into the dict shape `init`/`install` consume.
_LANG_INFO: dict[str, tuple[str, str, str]] = {
    "go": ("is_go", "Go", "go"),
    "python": ("is_python", "Python", "python"),
    "js": ("is_ts", "TypeScript", "typescript"),
    "ruby": ("is_ruby", "Ruby", "ruby"),
    "php": ("is_php", "PHP", "php"),
    "rust": ("is_rust", "Rust", "rust"),
    "java": ("", "Java", "java"),
    "kotlin": ("", "Kotlin", "kotlin"),
    "csharp": ("", "C#", "csharp"),
    "scala": ("", "Scala", "scala"),
    "c": ("", "C", "c"),
    "cpp": ("", "C++", "cpp"),
}


def _detect_language(workdir: str) -> dict[str, Any]:
    """Detect project language(s). Returns {name, type, is_go, is_python, is_ts, ...}.

    Delegates entirely to engine.lang_detect — the signature-file table, the
    source-extension fallback and the per-language command map live there and
    are shared with the judge's Tier 1 pipeline and the guard, so `init`,
    `guard` and `judge` can no longer disagree about what this repo is
    (DF-GITREINS-POC-16). Multi-language repos report every detected language:
    'type' is the primary (first) one, 'name' aggregates all found.
    """
    from engine import lang_detect

    info = {
        "name": "unknown",
        "type": "unknown",
        "is_go": False,
        "is_python": False,
        "is_ts": False,
        "is_ruby": False,
        "is_php": False,
        "is_rust": False,
        "has_sql": False,
    }
    langs_found: list[str] = []

    for token in lang_detect.detect_languages(workdir):
        flag, display, type_token = _LANG_INFO.get(token, ("", token.title(), token))
        if flag:
            info[flag] = True
        if display not in langs_found:
            langs_found.append(display)
        if info["type"] == "unknown":
            info["type"] = type_token

    # SQL detection runs regardless of other languages; it selects static
    # analysis tooling only (no lint/test command pair exists for SQL).
    if lang_detect.has_sql_sources(workdir):
        info["has_sql"] = True
        langs_found.append("SQL")

    if langs_found:
        info["name"] = " + ".join(langs_found)
    return info


def _detect_static_analysis_tools(_workdir: str, lang: dict[str, Any]) -> list[str]:
    """Return list of installed static analysis tools for all detected languages."""
    from engine.static_analysis import list_available_tools

    tools: list[str] = []
    if lang["is_python"]:
        tools.extend(list_available_tools("python"))
    if lang["is_ruby"]:
        tools.extend(list_available_tools("ruby"))
    if lang["is_php"]:
        tools.extend(list_available_tools("php"))
    if lang["has_sql"]:
        tools.extend(list_available_tools("sql"))
    if lang["is_ts"]:
        tools.extend(list_available_tools("typescript"))
    if lang["is_rust"]:
        tools.extend(list_available_tools("rust"))
    return tools


def _detect_root_import_layout(workdir: str) -> bool:
    """True when the repo root has top-level Python packages or modules.

    A top-level Python package is a directory directly under the repo root
    that contains __init__.py; a top-level Python module is a *.py file
    directly under the repo root. Well-known non-package dirs (tests/,
    .venv, node_modules, .git, .gitreins, __pycache__) are excluded, as are
    well-known non-importable top-level build/bootstrap scripts
    (setup.py, conftest.py).

    DF-017: pytest 9 importlib mode leaves the repo root off sys.path, so
    tests importing a root package dir OR a root module file (e.g.
    weather.py) only work under `python3 -m pytest` (which prepends CWD);
    uv's `uv run pytest` entry point has the same blind spot.
    """
    # setup.py / conftest.py are top-level *.py build/bootstrap scripts that
    # tests never import from the repo root; a src/ (non-root) layout whose
    # only root .py files are these must not be misclassified as a root-import
    # layout (DF-017), otherwise uv run pytest is wrongly replaced by module pytest.
    excluded = {
        "tests",
        ".venv",
        "node_modules",
        ".git",
        ".gitreins",
        "__pycache__",
        "setup.py",
        "conftest.py",
    }
    try:
        with os.scandir(workdir) as it:
            for entry in it:
                try:
                    if entry.name in excluded:
                        continue
                    if entry.is_dir():
                        if os.path.isfile(os.path.join(workdir, entry.name, "__init__.py")):
                            return True
                    elif entry.is_file() and entry.name.endswith(".py"):
                        return True
                except OSError:
                    # Entry vanished or became unreadable between scandir and
                    # the probe read -- skip it rather than failing detection.
                    continue
    except OSError:
        return False
    return False


def _has_pytest_pythonpath_config(workdir: str) -> bool:
    """True when the project already configures pytest's pythonpath.

    Checks the standard locations pytest reads: pyproject.toml
    ([tool.pytest.ini_options] pythonpath), pytest.ini / tox.ini
    ([pytest] pythonpath), and setup.cfg ([tool:pytest] pythonpath).
    """
    pyproject = os.path.join(workdir, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            # Mirror engine/version.py's conditional import: mypy evaluates the
            # version_info branch per target python_version and needs no ignore
            # comments, while try/except ImportError makes both branches live and
            # trips unused-ignore/no-redef under --strict (tranche 17).
            if sys.version_info >= (3, 11):
                import tomllib
            else:  # pragma: no cover — Python 3.10 fallback
                import tomli as tomllib

            with open(pyproject, "rb") as f:
                data = tomllib.load(f)
            ini_options = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
            if "pythonpath" in ini_options:
                return True
        except Exception:
            pass  # unparseable pyproject — treat as unconfigured

    import configparser

    for path, section in (
        (os.path.join(workdir, "pytest.ini"), "pytest"),
        (os.path.join(workdir, "tox.ini"), "pytest"),
        (os.path.join(workdir, "setup.cfg"), "tool:pytest"),
    ):
        if not os.path.isfile(path):
            continue
        try:
            parser = configparser.ConfigParser()
            parser.read(path)
            if parser.has_option(section, "pythonpath"):
                return True
        except Exception:
            pass
    return False


def _needs_python_module_pytest(workdir: str) -> bool:
    """True when bare `pytest` cannot import the project's root modules/packages.

    pytest 9 importlib mode no longer adds the repo root to sys.path, so a
    root-module/package layout (top-level *.py module files or __init__.py
    dirs) with a tests/ dir only works under `python3 -m pytest` — unless
    the user already configured pytest's pythonpath (pyproject.toml /
    pytest.ini / setup.cfg). Checked ahead of _detect_python_runner so uv
    can never override the module-pytest decision (DF-017).
    """
    if not os.path.isdir(os.path.join(workdir, "tests")):
        return False
    if not _detect_root_import_layout(workdir):
        return False
    if _has_pytest_pythonpath_config(workdir):
        return False
    return True


def _detect_go_test_command(workdir: str) -> str:
    """Go test command; the Makefile check is informational only (same command)."""
    makefile = os.path.join(workdir, "Makefile")
    if os.path.isfile(makefile):
        with open(makefile) as f:
            content = f.read()
        if "go test" in content:
            return "go test -short -count=1 ./..."
    return "go test -short -count=1 ./..."


def _detect_python_test_command(workdir: str) -> str:
    """Python test command: module-pytest first, then an installed runner."""
    if _needs_python_module_pytest(workdir):
        return "python3 -m pytest -x --tb=short"
    # GR-GAP-024: prefer a runner the user actually has installed —
    # bare `pytest` fails on layouts where the runner isn't on PATH
    # (uv/pipenv/poetry virtualenvs install pytest into their own env).
    runner = _detect_python_runner(workdir)
    if runner:
        return f"{runner} pytest -x --tb=short"
    return "pytest -x --tb=short"


def _detect_ts_test_command(workdir: str) -> str:
    """TypeScript test command: npm test when package.json defines a test script."""
    pkg = os.path.join(workdir, "package.json")
    if os.path.isfile(pkg):
        try:
            import json

            with open(pkg) as f:
                data = json.load(f)
            if data.get("scripts", {}).get("test"):
                return "npm test"
        except Exception:
            pass
    return "npx vitest run"


def _detect_test_command(workdir: str, lang: dict[str, Any]) -> str:
    """Detect the right test command for the project."""
    if lang["is_go"]:
        return _detect_go_test_command(workdir)
    if lang["is_python"]:
        return _detect_python_test_command(workdir)
    if lang["is_ts"]:
        return _detect_ts_test_command(workdir)
    # Languages `init` has no runner heuristics for (rust/java/c/cpp/ruby/php/
    # kotlin/csharp/scala) use the shared language default, so the config init
    # writes is the same command the judge's Tier 1 runs for that language
    # (DF-GITREINS-POC-16). 'unknown' keeps the documented pytest default.
    from engine import lang_detect

    shared = lang_detect.lint_test_commands(lang.get("type"))
    if shared:
        return shared[1]
    return "pytest -x --tb=short"


def _detect_python_runner(workdir: str) -> str | None:
    """Detect a Python test runner available on PATH (GR-GAP-024).

    Returns e.g. "uv run" / "pipenv run" / "poetry run", or None when no
    supported runner is installed (callers fall back to bare `pytest`).
    Runner binaries are checked via shutil.which so virtualenv-only
    installs (uv/pipenv/poetry put pytest in their own env, not on PATH)
    produce a command that actually works.
    """
    import shutil

    if shutil.which("uv"):
        return "uv run"
    if shutil.which("pipenv") and os.path.isfile(os.path.join(workdir, "Pipfile")):
        return "pipenv run"
    if shutil.which("poetry") and os.path.isfile(os.path.join(workdir, "pyproject.toml")):
        pyproject = os.path.join(workdir, "pyproject.toml")
        try:
            with open(pyproject) as f:
                if "[tool.poetry]" in f.read():
                    return "poetry run"
        except OSError:
            pass
    return None


def _count_go_packages(workdir: str) -> int:
    """Count distinct directories containing Go files (vendor/.git excluded)."""
    go_files = set()
    for root, dirs, files in os.walk(workdir):
        # Skip vendor, .git, node_modules
        dirs[:] = [d for d in dirs if d not in (".git", "vendor", "node_modules", ".gitreins")]
        for f in files:
            if f.endswith(".go"):
                go_files.add(os.path.relpath(os.path.dirname(os.path.join(root, f)), workdir))
    return len(go_files)


def _count_python_packages(workdir: str) -> int:
    """Count distinct Python packages (dirs with __init__.py); minimum 1."""
    py_pkgs = set()
    for root, dirs, files in os.walk(workdir):
        dirs[:] = [
            d
            for d in dirs
            if d not in (".git", ".venv", "node_modules", ".gitreins", "__pycache__")
        ]
        if "__init__.py" in files:
            py_pkgs.add(os.path.relpath(root, workdir))
    return len(py_pkgs) or 1


def _detect_project_size(workdir: str, lang: dict[str, Any]) -> dict[str, Any]:
    """Estimate project size for evaluator cap recommendations."""
    if lang["is_go"]:
        packages = _count_go_packages(workdir)
    elif lang["is_python"]:
        packages = _count_python_packages(workdir)
    else:
        packages = 0

    # Cap recommendations
    if packages <= 3:
        max_iter = 15
    elif packages <= 10:
        max_iter = 25
    elif packages <= 25:
        max_iter = 50
    else:
        max_iter = 100

    return {
        "packages": packages,
        "max_iterations": max_iter,
        "test_mode": "full" if packages <= 5 else "diff",
    }


def _build_guards_section(
    lang: dict[str, Any], test_cmd: str, static_tools: list[str] | None = None
) -> dict[str, Any]:
    """Build guards section optimized for the detected language."""
    if static_tools is None:
        static_tools = []

    # Canonical default static-analysis tools per language (DF-022). PATH
    # detection is preferred, but when it finds nothing installed we still
    # write a non-empty list: static_analysis: true WITHOUT tools makes the
    # guard silently no-op, which is worse than a noisy failure.
    canonical_tools = {
        "python": ["mypy", "pyright"],
        "ruby": ["sorbet"],
        "php": ["phpstan"],
        "sql": ["sqlfluff"],
    }

    section: dict[str, Any]
    if lang["is_go"]:
        # DF-GITREINS-POC-45: the Go tests lane honours guards.test_command
        # (engine/guards.check_go_tests), so the detected command must be
        # WRITTEN here — init prints it as `Test cmd:` and the config used to
        # carry no such key, so the printed line described a command the lane
        # never read. Written under the same "only the untouched install
        # baseline is upgraded, an explicit setting is preserved" rule the
        # Python branch relies on (_fill_missing_guards adds a missing key
        # without overwriting; init's upgrade path only rewrites
        # INSTALL_DEFAULT_TEST_COMMAND).
        return {
            "secrets": True,
            "lint": False,
            "tests": False,
            "test_mode": "full",
            "test_command": test_cmd,
            "go": {"build": True, "lint": True, "tests": True},
        }
    elif lang["is_python"]:
        section = {
            "secrets": True,
            "lint": True,
            "tests": True,
            "test_mode": "full",
            "test_command": test_cmd,
            "static_analysis": True,  # ON: dynamic language, no compiler
        }
        section["static_analysis_tools"] = {"python": static_tools or canonical_tools["python"]}
        return section
    elif lang["is_ts"]:
        return {
            "secrets": True,
            "lint": False,
            "tests": True,
            "test_mode": "full",
            "test_command": test_cmd,
            "static_analysis": False,  # OFF: tsc --noEmit covers this
        }
    elif lang["is_ruby"]:
        return {
            "secrets": True,
            "lint": False,
            "tests": False,
            "test_mode": "full",
            "test_command": "bundle exec rspec",
            "static_analysis": True,  # ON: dynamic language, no compiler
            "static_analysis_tools": {"ruby": static_tools or canonical_tools["ruby"]},
        }
    elif lang["is_php"]:
        return {
            "secrets": True,
            "lint": False,
            "tests": False,
            "test_mode": "full",
            "test_command": "vendor/bin/phpunit",
            "static_analysis": True,  # ON: dynamic language, no compiler
            "static_analysis_tools": {"php": static_tools or canonical_tools["php"]},
        }
    elif lang["is_rust"]:
        return {
            "secrets": True,
            "lint": False,
            "tests": False,
            "test_mode": "full",
            "test_command": "cargo test",
            "static_analysis": False,  # OFF: cargo check covers this
        }
    elif lang["has_sql"]:
        return {
            "secrets": True,
            "lint": False,
            "tests": False,
            "test_mode": "full",
            "test_command": "echo 'No SQL test runner configured'",
            "static_analysis": True,  # ON: no compiler for SQL
            "static_analysis_tools": {"sql": static_tools or canonical_tools["sql"]},
        }
    else:
        return {
            "secrets": True,
            "lint": True,
            "tests": True,
            "test_mode": "full",
            "test_command": test_cmd,
        }


def _upgrade_install_default_test_command(guards: dict[str, Any], detected_test_cmd: str) -> bool:
    """Upgrade only the untouched test command created by ``install``.

    ``install`` has no user input and writes ``INSTALL_DEFAULT_TEST_COMMAND``.
    Treating that exact value as the baseline lets smart init tailor it while
    preserving every custom command on subsequent runs.
    """
    if (
        guards.get("test_command") == INSTALL_DEFAULT_TEST_COMMAND
        and detected_test_cmd != INSTALL_DEFAULT_TEST_COMMAND
    ):
        guards["test_command"] = detected_test_cmd
        return True
    return False


def _configured_static_analysis_tools(guards: dict[str, Any]) -> list[str]:
    """Flatten configured static-analysis tools for user-facing status output."""
    configured = guards.get("static_analysis_tools", {})
    values = configured.values() if isinstance(configured, dict) else [configured]
    tools: list[str] = []
    for value in values:
        if isinstance(value, str):
            candidates: list[Any] = [value]
        elif isinstance(value, (list, tuple)):
            candidates = list(value)
        else:
            candidates = []
        for tool in candidates:
            if isinstance(tool, str) and tool not in tools:
                tools.append(tool)
    return tools


def _missing_static_analysis_tools(guards: dict[str, Any]) -> list[str]:
    """Configured static-analysis tools that are NOT installed on this machine.

    DF-019: `init` announced "Static analysis: enabled (mypy, pyright)" for
    tools that were absent, so a fresh user believed mypy ran while the guard
    skipped the step. Anything the status line claims must be resolvable by the
    same lookup the guard uses.
    """
    from engine.static_analysis import find_tool

    return [tool for tool in _configured_static_analysis_tools(guards) if not find_tool(tool)]


def _static_analysis_install_lines(missing: list[str]) -> list[str]:
    """Human-readable install instructions for absent static-analysis tools."""
    from engine.static_analysis import _install_help

    return [f"    {tool} — install: {_install_help(tool)}" for tool in missing]


def _static_analysis_lane_selection(
    guards: dict[str, Any], workdir: str | None
) -> tuple[list[str], str]:
    """What the static-analysis LANE would select for *workdir*.

    REVIEW-GITREINS-019: `engine.static_analysis.select_tools` is the
    lane's own selection, so the status line can be checked against the thing
    that actually runs instead of against the config alone. ``workdir=None``
    means the caller has no tree to inspect — the lane check is skipped.
    """
    if workdir is None:
        return [], ""
    from engine.static_analysis import select_tools

    return select_tools(workdir, guards.get("static_analysis_tools", {}))


def _static_analysis_install_hint(lang: dict[str, Any]) -> str:
    """Install hint for the detected language's static-analysis tool."""
    if lang["is_python"]:
        return "pip install mypy"
    if lang["is_ruby"]:
        return "gem install sorbet && srb init"
    if lang["is_php"]:
        return "composer require --dev phpstan/phpstan"
    if lang["has_sql"]:
        return "pip install sqlfluff"
    return "see docs for install instructions"


def _static_analysis_status(
    guards: dict[str, Any], lang: dict[str, Any], workdir: str | None = None
) -> str:
    """Describe the persisted static-analysis toggle and configured tools.

    REVIEW-GITREINS-019: this line must describe what the lane will
    RUN, not what the config lists. A tree of Python files with no packaging
    marker announced "enabled (mypy, pyright)" while the lane selected no tool
    at all and reported a green ✓ — the announcement now names the gap.
    """
    enabled = guards.get("static_analysis", False)
    tools = _configured_static_analysis_tools(guards)
    if enabled and tools:
        return _static_analysis_enabled_status(guards, tools, workdir)
    if enabled:
        hint = _static_analysis_install_hint(lang)
        return f"enabled (no tools configured — nothing will run; install: {hint})"
    if tools:
        return f"disabled (explicitly off; configured tools: {', '.join(tools)})"
    return "disabled (compiled language or explicitly off)"


def _static_analysis_enabled_status(
    guards: dict[str, Any], tools: list[str], workdir: str | None
) -> str:
    """Status text when static analysis is enabled AND tools are configured."""
    lane_tools, lane_gap = _static_analysis_lane_selection(guards, workdir)
    if not lane_tools and lane_gap:
        return f"enabled ({', '.join(tools)}; nothing will run — {lane_gap})"
    # DF-019: name only what can actually run. Announcing a configured but
    # absent tool as enabled is the lie this row was filed about.
    missing = set(_missing_static_analysis_tools(guards))
    if not missing:
        return f"enabled ({', '.join(tools)})"
    if len(missing) == len(tools):
        return f"enabled ({', '.join(tools)}; none installed — nothing will run)"
    absent = [tool for tool in tools if tool in missing]
    return f"enabled ({', '.join(tools)}; not installed: {', '.join(absent)})"


def _fill_missing_guards(
    guards: dict[str, Any],
    lang: dict[str, Any],
    test_cmd: str,
    static_tools: list[str] | None = None,
) -> list[str]:
    """Fill in missing guard keys without overwriting existing values. Returns keys added."""
    added = []
    defaults = _build_guards_section(lang, test_cmd, static_tools)
    # TRUST-001: the generated default config accepts zero-work skips; a repo
    # that wants DEGRADED runs to exit 2 removes the key or sets it false.
    defaults.setdefault("allow_skips", True)

    for key, val in defaults.items():
        if key not in guards:
            guards[key] = val
            added.append(key)

    # For Go projects, ensure go: section exists
    if lang["is_go"] and "go" not in guards:
        guards["go"] = {"build": True, "lint": True, "tests": True}
        added.append("go")

    return added


def _build_evaluator_section(size: dict[str, Any]) -> dict[str, Any]:
    """Build evaluator section with size-appropriate caps."""
    return {
        "max_iterations": size["max_iterations"],
        "static_analysis_diagnostics": False,  # OFF by default, visible for opt-in
    }


def _glob_to_regex(path: str) -> str:
    """Convert a plain-glob path into a valid Go (RE2) regexp.

    gitleaks compiles every [allowlist] paths entry as a Go regexp, so bare
    globs like '*.log' panic with 'missing argument to repetition operator'
    (DF-001). Glob '*' becomes regex '.*' and literal regex metacharacters are
    escaped: '.venv/' -> '\\.venv/', '*.egg-info/' -> '.*\\.egg-info/',
    'apps/*/node_modules/' -> 'apps/.*/node_modules/'.
    """
    out: list[str] = []
    for ch in path:
        if ch == "*":
            out.append(".*")
        elif ch in ".+()[]{}^$|\\?":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _generate_gitleaks_config(_workdir: str, lang: dict[str, Any], target_path: str) -> None:
    """Generate a .gitleaks.toml with sensible path exclusions.

    Prevents gitleaks from scanning dependency directories (node_modules,
    .venv, vendor, etc.) which can cause 30-second timeouts on large projects.
    Committed .log files are deliberately NOT excluded (DF-035): logs are a
    common real leak vector, and the former universal ``*.log`` allowlist hid
    committed log credentials from gitleaks, the whole-tree judge scan and
    the pre-push gate alike (the Auger incident).
    Never overwrites existing .gitleaks.toml — caller checks before invoking.
    Allowlist path entries are emitted as Go regexps (via _glob_to_regex) —
    gitleaks compiles each entry as a regexp, not a glob.
    """
    # Universal exclusions for all projects
    paths = [
        ".git/",
        ".gitreins/",
        ".gitreins/history/",
    ]

    # Language/ecosystem-specific exclusions
    if lang["is_python"]:
        paths.extend(
            [
                ".venv/",
                "venv/",
                "__pycache__/",
                "*.egg-info/",
                "dist/",
                "build/",
                ".mypy_cache/",
                ".pytest_cache/",
                ".ruff_cache/",
            ]
        )
    elif lang["is_ts"]:
        paths.extend(
            [
                "node_modules/",
                ".pnpm-store/",
                "apps/*/node_modules/",
                "packages/*/node_modules/",
                "apps/*/dist/",
                "packages/*/dist/",
                "dist/",
                "build/",
                ".turbo/",
                ".next/",
                "coverage/",
            ]
        )
    elif lang["is_go"]:
        paths.extend(
            [
                "vendor/",
            ]
        )
    elif lang["is_ruby"]:
        paths.extend(
            [
                "vendor/bundle/",
                ".bundle/",
            ]
        )
    elif lang["is_rust"]:
        paths.extend(
            [
                "target/",
            ]
        )

    # Documentation/spec files (often contain example keys)
    paths.extend(
        [
            "specs/",
            "docs/",
            "*.spec.md",
            "*.md",
        ]
    )

    # Build TOML
    lines = [
        "# GitReins — gitleaks configuration",
        "# Auto-generated by 'gitreins init'. Edit to add project-specific exclusions.",
        "# See: https://github.com/gitleaks/gitleaks#configuration",
        "",
        "# NOTE: committed .log files are scanned like any other tracked file —",
        "# logs are a common leak vector (DF-035). To ignore specific runtime logs",
        "# add narrow entries to the paths array below (e.g. '''(^|/)var/log/.*''')",
        "# — never re-add a blanket .log exclusion.",
        "",
        "# Extend the default gitleaks ruleset so AWS/GitHub/GitLab/etc. patterns still run",
        "[extend]",
        "useDefault = true",
        "",
        "# Catch all sk- prefixed API keys (OpenAI, OpenRouter, DeepSeek, etc.)",
        "# 20+ chars — lower than gitleaks' default 32-char minimum",
        "[[rules]]",
        'id = "sk-api-key"',
        'description = "OpenAI/OpenRouter/DeepSeek API key (sk- prefix)"',
        "regex = '''(?i)sk-[a-zA-Z0-9_-]{20,}'''",
        "",
        "# GitHub personal access tokens — gitleaks' default rules missed",
        "# ghp_... PATs in the 2026-08-14 dogfood (DF-012)",
        "[[rules]]",
        'id = "gitreins-github-pat"',
        'description = "GitHub personal access token (ghp_ prefix)"',
        "regex = '''\\bghp_[A-Za-z0-9]{36,}'''",
        "",
        "# GitLab personal access tokens",
        "[[rules]]",
        'id = "gitreins-gitlab-pat"',
        'description = "GitLab personal access token (glpat- prefix)"',
        "regex = '''\\bglpat-[A-Za-z0-9_\\-]{20,}'''",
        "",
        "# GCP API keys",
        "[[rules]]",
        'id = "gitreins-gcp-api-key"',
        'description = "GCP API key (AIza prefix)"',
        "regex = '''\\bAIza[0-9A-Za-z\\_-]{35,}'''",
        "",
        "[allowlist]",
        'description = "Auto-generated by gitreins init — skip dependency dirs, docs, specs"',
        "",
        "paths = [",
    ]
    for p in paths:
        lines.append(f"  '''{_glob_to_regex(p)}''',")
    lines.append("]")
    lines.append("")

    toml_content = "\n".join(lines) + "\n"

    # Use safe overwrite (creates .bak)
    _safe_overwrite(target_path, lambda f: f.write(toml_content))


# ── DF-GITREINS-POC-54: `.gitleaks.toml` doctor (config migration) ─────────
# `gitreins init` never overwrites an existing .gitleaks.toml (it is
# user-editable), so a repo initialised BEFORE DF-001 (9a54e79) keeps the bare
# glob allowlist entries that fix replaced in the generator — there was no
# migration path at all. gitleaks compiles every `[allowlist] paths` entry as a
# Go (RE2) regexp, so '*.log' panics it with exit code 2 and the guard then
# reported that panic as a secret FINDING: the operator hunts a secret that does
# not exist (or bypasses the gate) while no scan ran.
#
# `gitreins doctor` validates every entry with the SAME conversion the generator
# uses (`_glob_to_regex` — reused, never duplicated) and, with `--fix`, rewrites
# only the invalid entries in place. Exit 1 while an invalid entry remains
# (fail-closed, CI-usable); exit 0 when the config is clean or fully repaired.
GITLEAKS_CONFIG_NAME = ".gitleaks.toml"

# A quoted TOML string in any of the shapes a .gitleaks.toml paths entry can
# take: literal multi-line ('''...''', what the generator emits), multi-line
# basic (\"\"\"...\"\"\"), or their single-line forms.
_GITLEAKS_ENTRY_RE = re.compile(r"""(?P<quote>'''|\"\"\"|'|\")(?P<value>.*?)(?P=quote)""")
# `[allowlist]` as a table header, tolerating a trailing comment.
_GITLEAKS_ALLOWLIST_HEADER_RE = re.compile(r"(?m)^\s*\[allowlist\]\s*(?:#.*)?$")
_GITLEAKS_PATHS_ARRAY_RE = re.compile(r"\bpaths\s*=\s*\[")


def _gitleaks_array_close(text: str, open_idx: int) -> int:
    """Index of the ``]`` matching ``text[open_idx] == '['`` (quote-aware).

    Quote awareness matters: a ``]`` inside a quoted pattern (or a comment) must
    not close the array early. Returns ``len(text)`` for an unterminated array.
    """
    depth = 0
    i = open_idx
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in "\"'":
            quote = ch * 3 if text.startswith(ch * 3, i) else ch
            closing = text.find(quote, i + len(quote))
            if closing == -1:
                return length
            i = closing + len(quote)
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return length


def _gitleaks_allowlist_span(text: str) -> tuple[int, int] | None:
    """Char span of the inner text of ``[allowlist] paths = [...]``, or None.

    Scoped to the ``[allowlist]`` table so a rule's own ``regex = [...]`` (or a
    ``[rules.allowlist]`` block) is never mistaken for an allowlist path entry,
    and walked LINE BY LINE so a commented-out ``# paths = [...]`` is not read as
    the real array.
    """
    header = _GITLEAKS_ALLOWLIST_HEADER_RE.search(text)
    if not header:
        return None
    # Start the walk at the line AFTER the header, not at header.end(): the
    # header's trailing `\s*` may have consumed its newline (and a blank line).
    newline = text.find("\n", header.start())
    offset = len(text) if newline == -1 else newline + 1
    while offset < len(text):
        line_end = text.find("\n", offset)
        if line_end == -1:
            line_end = len(text)
        line = text[offset:line_end]
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            match = _GITLEAKS_PATHS_ARRAY_RE.search(line)
            if match:
                open_idx = offset + match.end() - 1
                return open_idx + 1, _gitleaks_array_close(text, open_idx)
        offset = line_end + 1
    return None


def _gitleaks_allowlist_entries(text: str) -> list[tuple[int, str, int, int, str]]:
    """Entries in the ``[allowlist] paths`` array as ``(line, value, start, end, quote)``.

    ``start``/``end`` are the char offsets of the quoted TOKEN (quotes included),
    so a rewrite replaces the pattern and leaves the quoting style intact. Lines
    whose stripped form is a comment are skipped — a quoted ``'*.log'`` inside a
    comment is prose, not an entry.
    """
    span = _gitleaks_allowlist_span(text)
    if span is None:
        return []
    span_start, span_end = span
    block = text[span_start:span_end]
    entries: list[tuple[int, str, int, int, str]] = []
    offset = 0
    for raw_line in block.split("\n"):
        line_start = span_start + offset
        stripped = raw_line.strip()
        if stripped and not stripped.startswith("#"):
            for match in _GITLEAKS_ENTRY_RE.finditer(raw_line):
                entries.append(
                    (
                        text.count("\n", 0, line_start + match.start()) + 1,
                        match.group("value"),
                        line_start + match.start(),
                        line_start + match.end(),
                        match.group("quote"),
                    )
                )
        offset += len(raw_line) + 1
    return entries


def _is_valid_gitleaks_path_regex(entry: str) -> bool:
    """True when *entry* is what gitleaks (Go/RE2) accepts as a path regexp.

    Two checks, both required: an entry carrying a glob star that is not part of
    the generator's ``.*`` is exactly the pre-DF-001 shape (Go rejects it with
    'missing argument to repetition operator'), and Python's ``re`` is the
    compile oracle for everything else — ``_glob_to_regex`` escapes the same
    metacharacter class, so the two agree on every shape the generator emits.
    """
    if not entry:
        # An empty pattern compiles and matches everything; not this defect.
        return True
    if "*" in entry.replace(".*", ""):
        return False
    try:
        re.compile(entry)
    except re.error:
        return False
    return True


def _rewrite_gitleaks_entries(text: str, replacements: list[tuple[int, str, int, int, str]]) -> str:
    """Rewrite invalid path entries to their ``_glob_to_regex`` form, in place.

    Applied right-to-left so an earlier replacement never shifts a later
    offset; the surrounding quotes (and every other byte of the file) stay
    exactly as written.
    """
    out = text
    for _line, _value, start, end, quote in sorted(
        replacements, key=lambda replacement: replacement[2], reverse=True
    ):
        rewritten = _glob_to_regex(_value)
        out = out[: start + len(quote)] + rewritten + out[end - len(quote) :]
    return out


def _gitleaks_entry_report(text: str, entries: list[Any]) -> list[tuple[Any, ...]]:
    """Classify allowlist entries as valid or invalid; print one line each.

    Returns the invalid entries — callers print an OK summary when the list
    is empty.
    """
    invalid: list[tuple[int, str, int, int, str]] = []
    for line, value, start, end, quote in entries:
        raw = text[start:end]
        if _is_valid_gitleaks_path_regex(value):
            print(f"  ✓ line {line:>4}  {raw}")
            continue
        invalid.append((line, value, start, end, quote))
        print(f"  ✗ line {line:>4}  {raw}  →  {_glob_to_regex(value)!r}")
    return invalid


def _doctor_apply_fixes(
    config_path: str, text: str, invalid: list[tuple[Any, ...]], total: int
) -> None:
    """Rewrite the invalid entries in place (with backup) and report the result."""
    new_text = _rewrite_gitleaks_entries(text, invalid)
    bak = _safe_overwrite(config_path, lambda f: f.write(new_text))
    for line, value, _start, _end, _quote in invalid:
        print(f"  fixed line {line}: {value!r} → {_glob_to_regex(value)!r}")
    if bak:
        print(f"  backup: {os.path.basename(bak)}")
    remaining = [
        entry
        for entry in _gitleaks_allowlist_entries(new_text)
        if not _is_valid_gitleaks_path_regex(entry[1])
    ]
    print(f"Summary: rewrote {len(invalid)} of {total} entries; {len(remaining)} invalid remain")
    if remaining:
        raise SystemExit(1)


def cmd_config_validate(args: argparse.Namespace) -> None:
    """Report config keys this GitReins does not read (GR-160).

    A misspelled key parses fine, is ignored, and the guard runs at its default,
    so the operator believes a guard is on when it is off. Warnings never fail
    the command by default — one config file is often shared across versions —
    and ``--strict`` promotes type/enum violations to a non-zero exit for CI.
    """
    workdir = get_workdir()
    config_path = os.path.join(workdir, ".gitreins", "config.yaml")
    if not os.path.isfile(config_path):
        print(
            f"no .gitreins/config.yaml in {workdir} — run `gitreins init` first",
            file=sys.stderr,
        )
        raise SystemExit(1)
    issues: list[ConfigIssue] = validate_config_file(config_path, strict=args.strict)
    # GR-204: the review contract is the other in-repo config a repo declares.
    # Validated through the same issue vocabulary (file + offending key), and
    # absent is the supported default, so a repo without it is unchanged.
    review_contract_path = os.path.join(workdir, ".gitreins", "review.yaml")
    issues.extend(validate_review_contract_file(review_contract_path))
    if args.json:
        print(json.dumps([issue.to_dict() for issue in issues], indent=2))
    elif issues:
        for issue in issues:
            print(issue.render())
    else:
        print(f"{config_path}: OK — every key is one this version reads")
    errors = [issue for issue in issues if issue.severity == "error"]
    raise SystemExit(1 if errors else 0)


def cmd_disable(_args: argparse.Namespace) -> None:
    """Disarm the hooks without deleting config or history (GR-161).

    A repo taken out of enforcement must be able to come back without losing
    state: `disable` restores a displaced user hook or removes the managed one,
    and leaves .gitreins/ untouched so `enable` is a full reversal.
    """
    workdir = get_workdir()
    for step in install_manifest.disable(workdir):
        print(f"  {step}")


def cmd_enable(_args: argparse.Namespace) -> None:
    """Re-arm the hooks that `disable` disarmed (GR-161)."""
    workdir = get_workdir()
    hooks = {
        "pre-commit": _render_pre_commit_hook(),
        "pre-push": _render_pre_push_hook(),
    }
    for step in install_manifest.enable(workdir, hooks):
        print(f"  {step}")


def cmd_uninstall(args: argparse.Namespace) -> None:
    """Remove what install created: hooks + config, history only with --purge.

    Dry-run unless --apply: this deletes files in a repo the operator owns, and
    a mistake here is not recoverable from the harness side.
    """
    workdir = get_workdir()
    steps = install_manifest.uninstall(
        workdir, purge=bool(getattr(args, "purge", False)), apply=bool(args.apply)
    )
    for step in steps:
        print(f"  {step}")
    if not args.apply:
        print("\nDry run — nothing changed. Re-run with --apply to execute.")


def cmd_setup(args: argparse.Namespace) -> None:
    """One guided path from a bare clone to a working guard (GR-159).

    The four commands this wraps — init, install, setup-tools, guard — each had
    their own preconditions and none of them told you when you were DONE. The
    definition of done here is checkable, not narrative: setup finishes by
    running the health checks and exits non-zero if any of them fails, so
    "set up" means "the guard will actually run on the next commit".

    Idempotent by construction: it calls the same init/install paths, both of
    which preserve existing state (init keeps explicit settings, install keeps
    your config and re-records the manifest).
    """
    workdir = get_workdir()
    if not os.path.isdir(os.path.join(workdir, ".git")):
        message = f"{workdir} is not a git repository — run `git init` first"
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": message}, indent=2))
        else:
            print(f"Error: {message}", file=sys.stderr)
        raise SystemExit(2)

    with_tools = bool(getattr(args, "with_tools", False))
    as_json = bool(getattr(args, "json", False))
    total = 3 if with_tools else 2
    steps: list[dict[str, Any]] = []

    # --json means "this command prints JSON, nothing else": init and install
    # narrate to stdout, so their prose is captured rather than allowed to make
    # the document unparseable.
    sink = io.StringIO()
    guard_ctx = contextlib.redirect_stdout(sink) if as_json else contextlib.nullcontext()

    with guard_ctx:
        if not as_json:
            print(f"Setting up GitReins in {workdir}")
            print(f"\n[1/{total}] Smart config (gitreins init)")
        cmd_init(argparse.Namespace(reset=False))
        steps.append({"step": "config", "status": "ok"})

        if not as_json:
            print(f"\n[2/{total}] Hooks + install manifest (gitreins install)")
        cmd_install(argparse.Namespace())
        steps.append({"step": "hooks", "status": "ok"})

        if with_tools:
            if not as_json:
                print(f"\n[3/{total}] Static analysis tooling (gitreins setup-tools)")
            cmd_setup_tools(argparse.Namespace())
            steps.append({"step": "tools", "status": "reported"})

    checks = doctor.run_checks(workdir)
    healthy = not doctor.has_failures(checks)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "ok": healthy,
                    "workdir": workdir,
                    "steps": steps,
                    "checks": [check.to_dict() for check in checks],
                },
                indent=2,
            )
        )
    else:
        print("\n[verify] Repo health (gitreins doctor)")
        print(doctor.format_checks(checks))
        print()
        if healthy:
            print("Setup complete — the guard will run on your next commit.")
            print("Next: make a change, `git add .`, `git commit`.")
        else:
            print(
                "Setup INCOMPLETE — the checks above failed, so the guard would not "
                "run as expected. Fix them and re-run `gitreins setup`.",
                file=sys.stderr,
            )
    raise SystemExit(0 if healthy else 1)


def _doctor_check_documents(checks: list[doctor.Check]) -> list[dict[str, Any]]:
    """One JSON document per health check, keyed on the id the table prints.

    GR-227: a check's identity is ``Check.name`` and nothing else — the human
    table renders ``[OK] config: ...`` from that same attribute, so the two
    surfaces cannot drift. The JSON key is ``id`` because that is what every
    other machine surface in this repo calls a check's identity
    (``schemas/evidence-v1.schema.json``); ``name`` rides along from
    ``to_dict()`` so the pre-existing ``setup --json`` consumers keep working.
    """
    return [{"id": check.name, **check.to_dict()} for check in checks]


def cmd_doctor(args: argparse.Namespace) -> None:
    """Repo health check: config, hooks, tools, manifest, version (GR-162).

    The gitleaks allowlist check that named this command is now one section of
    a wider answer. Health runs FIRST and fails the command on its own, because
    an install whose hooks git never runs passes every allowlist check while
    enforcing nothing.

    GR-227: ``--json`` is TOTAL — it answers with exactly one JSON object on
    every repo state, installed or not. Before this, the flag was only honored
    when ``is_installed()`` was true; any other repo fell through to the human
    `.gitleaks.toml` table, so the documented machine surface printed prose,
    still exited 0, and a caller could only detect the miss by a parse failure
    downstream.
    """
    workdir = get_workdir()
    # GR-165: --strict upgrades wiring findings from warn to fail, which
    # is the only way the exit code can change. Without the flag every
    # pre-existing behavior (checks, output, exit contract) is untouched.
    strict = bool(getattr(args, "strict", False))
    if getattr(args, "json", False):
        if getattr(args, "fix", False):
            # `--fix` belongs to the allowlist section, which JSON mode never
            # runs. Say so rather than no-op a mutation the caller asked for.
            print(
                "note: --json reports the health checks and exits, so the .gitleaks.toml "
                "section never ran and --fix was not applied",
                file=sys.stderr,
            )
        # JSON mode never runs the allowlist section, so its exit code follows
        # the health contract the human path already uses (a `fail` exits 1,
        # warnings never do) rather than the allowlist section's own codes.
        checks = doctor.run_checks(workdir, strict=strict)
        healthy = not doctor.has_failures(checks)
        print(
            json.dumps(
                {
                    "ok": healthy,
                    "workdir": workdir,
                    "checks": _doctor_check_documents(checks),
                },
                indent=2,
            )
        )
        raise SystemExit(0 if healthy else 1)
    if doctor.is_installed(workdir):
        checks = doctor.run_checks(workdir, strict=strict)
        print("GitReins health:")
        print(doctor.format_checks(checks))
        print()
        if doctor.has_failures(checks):
            raise SystemExit(1)
    _doctor_gitleaks(args)


def _doctor_gitleaks(args: argparse.Namespace) -> None:
    """Validate (and with --fix, migrate) the repo's `.gitleaks.toml` (POC-54)."""
    workdir = get_workdir()
    # GR-143 one-authority: doctor prints the run's shared snapshot (the same
    # dict guard/judge/CLI/MCP surface), so it never recomputes a number
    # another surface of the same invocation already reported.
    quality_snapshot = quality_snapshot_for(workdir)
    if quality_snapshot is not None:
        from engine.quality_metrics import format_quality_snapshot

        print("Quality metrics:")
        print(f"  {format_quality_snapshot(quality_snapshot)}")
    config_path = args.config or os.path.join(workdir, GITLEAKS_CONFIG_NAME)
    print(f"gitleaks config doctor: {config_path}")
    if not os.path.isfile(config_path):
        print(f"  no {GITLEAKS_CONFIG_NAME} here — nothing to check")
        return

    try:
        with open(config_path, encoding="utf-8") as f:
            text = f.read()
    except OSError as exc:
        print(f"error: cannot read {config_path}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    entries = _gitleaks_allowlist_entries(text)
    if not entries:
        print("  no [allowlist] paths entries found — nothing to check")
        return

    invalid = _gitleaks_entry_report(text, entries)

    if not invalid:
        print(f"OK: all {len(entries)} allowlist path entries compile as Go regexps")
        return

    if not args.fix:
        print(
            f"Summary: {len(invalid)} of {len(entries)} entries are not valid Go "
            f"regexps (dry run — re-run 'gitreins doctor --fix' to rewrite)"
        )
        raise SystemExit(1)

    _doctor_apply_fixes(config_path, text, invalid, len(entries))


def cmd_task_create(args: argparse.Namespace) -> None:
    from engine.task_manager import CriterionError, TaskManager, validate_task_criteria

    tm = TaskManager(get_workdir())
    criteria = args.criteria if args.criteria else []
    depends_on = args.depends_on if hasattr(args, "depends_on") and args.depends_on else []
    enforce = "warn" if getattr(args, "allow_thin", False) else None
    try:
        policy, thin = validate_task_criteria(criteria, args.id, tm.workdir, enforce=enforce)
    except CriterionError as exc:
        print(str(exc))
        raise SystemExit(1) from exc
    # Audit snapshot BEFORE create so the new task is never counted among the
    # EXISTING rows (GR-172 AC 3: counted and reported, never rewritten).
    audit_total = len(tm.all_tasks())
    audit_thin = tm.count_thin_criteria_tasks()
    task = tm.create(args.id, args.title, criteria, depends_on=depends_on)
    print(f"Created task: {task.id} — {task.title}")
    if task.depends_on:
        print(f"  Depends on: {', '.join(task.depends_on)}")
    for i, c in enumerate(task.criteria, 1):
        print(f"  {i}. {c}")
    for index, gaps in thin:
        print(f"criteria warning: criterion {index} is missing {', '.join(gaps)}")
    if policy != "off":
        print(
            f"criteria audit: {audit_thin} of {audit_total} existing task(s) have "
            "at least one criterion without a proof (not rewritten)"
        )


def cmd_task_start(args: argparse.Namespace) -> None:
    from engine.task_manager import TaskManager

    tm = TaskManager(get_workdir())
    _require_task(tm, args.id)
    task = tm.start(args.id)
    print(f"Started: {task.id} → {task.status}")


def _require_task(tm: TaskManager, task_id: str) -> Task:
    """Return the task, or exit 1 with the clean message ``judge`` prints.

    DF-GITREINS-POC-14: ``task start`` / ``task complete`` / ``task delete``
    let TaskManager's ``KeyError("Task not found: <id>")`` escape, so an
    unknown id dumped a Python traceback (rc 1) while ``judge`` printed a
    single line and exited. Same id, same repo, two different failure
    surfaces. The hint goes to stderr so a scripted stdout read stays
    greppable.
    """
    task = tm.get(task_id)
    if task is None:
        print(f"Task not found: {task_id}")
        print("Run `gitreins task list` to see known task ids.", file=sys.stderr)
        raise SystemExit(1)
    return task


def _print_tier2_recovery(llm: LLMClient | None, task_id: str) -> None:
    """Name the resolved LLM config and the way forward after a Tier 2 that
    judged nothing (DF-GITREINS-POC-14).

    The evaluator returns INCOMPLETE + an error summary when it cannot reach
    the provider; the CLI used to exit 1 on that without saying which
    credential/endpoint was tried or how to retry.
    """
    print("", file=sys.stderr)
    print(
        "Tier 2 judged nothing — the FAIL above is an infrastructure error, "
        "not a verdict on the work.",
        file=sys.stderr,
    )
    if llm is not None:
        print(f"  resolved: {llm.describe()}", file=sys.stderr)
    print(
        "  fix the credential/endpoint (GITREINS_LLM_API_KEY, "
        "GITREINS_LLM_BASE_URL, GITREINS_LLM_MODEL), then re-run:",
        file=sys.stderr,
    )
    print(f"    gitreins task complete {task_id} --force", file=sys.stderr)
    print(
        f"  or grade Tier 1 alone:  gitreins task complete {task_id} --skip-tier2",
        file=sys.stderr,
    )
    print("  see docs/onboarding.md (T5)", file=sys.stderr)


def cmd_task_get(args: argparse.Namespace) -> None:
    from engine.task_manager import TaskManager

    tm = TaskManager(get_workdir())
    t = _require_task(tm, args.id)
    status_icon = {"pending": "○", "in_progress": "◐", "complete": "●"}.get(t.status, "?")
    print(f"{status_icon} {t.id} [{t.status}] — {t.title}")
    if t.depends_on:
        print(f"Depends on: {', '.join(t.depends_on)}")
    if t.criteria:
        print("Criteria:")
        for i, c in enumerate(t.criteria, 1):
            print(f"  {i}. {c}")
    else:
        print("Criteria: (none)")


def _task_complete_scan_root(control_root: str, requested: str | None) -> str:
    """Resolve the source tree independently from the GitReins control root."""
    if requested:
        candidate = os.path.realpath(os.path.expanduser(requested))
        if not os.path.isdir(candidate):
            raise ValueError(f"scan root is not a directory: {requested}")
        home = os.path.realpath(os.path.expanduser("~"))
        if os.path.commonpath((home, candidate)) == candidate:
            raise ValueError(
                "scan root may not be the home directory or one of its ancestors; "
                "choose a narrower project directory with --scan-root"
            )
        return candidate
    cwd = os.path.realpath(os.getcwd())
    root = os.path.realpath(control_root)
    home = os.path.realpath(os.path.expanduser("~"))
    if os.path.commonpath((home, root)) == root:
        raise ValueError(
            "default scan root may not be the home directory or one of its ancestors; "
            "pass --scan-root <project-directory> to choose a narrower source tree"
        )
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607 - git resolved via PATH by design
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        raise ValueError("cannot resolve source scan root; pass --scan-root <directory>") from exc
    detected = os.path.realpath(result.stdout.strip()) if result.returncode == 0 else cwd
    if cwd != root or detected != root:
        raise ValueError(
            f"ambiguous source scope (control root: {root}; current repository: {detected}); "
            "pass --scan-root <project-directory> to choose the source tree explicitly"
        )
    return detected


@contextlib.contextmanager
def _task_complete_lease(task_id: str, control_root: str, scan_root: str) -> Iterator[bool]:
    """Cross-process single-flight lease keyed by task, roots, revisions and config."""
    import hashlib

    from engine.job_store import acquire_resume_lease, release_resume_lease

    def revision(path: str) -> str:
        result = subprocess.run(
            ["git", "-C", path, "rev-parse", "HEAD"],  # noqa: S607 - git resolved via PATH by design
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else "unversioned"

    cfg_path = os.path.join(control_root, ".gitreins", "config.yaml")
    fingerprints = []
    for path in (
        cfg_path,
        os.path.join(control_root, ".gitleaks.toml"),
        os.path.join(scan_root, ".gitleaks.toml"),
    ):
        try:
            with open(path, "rb") as stream:
                fingerprints.append(hashlib.sha256(stream.read()).hexdigest())
        except OSError:
            fingerprints.append("missing")
    identity = "\0".join(
        (
            task_id,
            os.path.realpath(control_root),
            scan_root,
            revision(control_root),
            revision(scan_root),
            ":".join(fingerprints),
            os.environ.get("GITREINS_LLM_MODEL", ""),
            os.environ.get("GITREINS_LLM_BASE_URL", ""),
            os.environ.get("GITREINS_LLM_API_KEY", ""),
        )
    )
    key = hashlib.sha256(identity.encode()).hexdigest()
    lock_dir = os.path.join(os.path.expanduser("~/.local/share/gitreins"), "task-complete-locks")
    fd = acquire_resume_lease("task-complete-" + key, directory=lock_dir)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            release_resume_lease(fd)


def _head_commit(workdir: str) -> str:
    """The commit at ``workdir``'s HEAD, or ``""`` when it has none.

    The commit a closeout grades is the one the judge reads, so it is resolved
    from the control root rather than from a task field an author can write.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 - git resolved via PATH by design
            capture_output=True,
            text=True,
            cwd=workdir,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _refuse_unbound_closeout(workdir: str, task_id: str, status: str) -> None:
    """Refuse a closeout the fleet board does not confirm (GR-231).

    ``.gitreins/tasks.yaml`` records what the author claims; the fleet board
    (``.coding-hermes/board/tasks.jsonl``) records what was landed. Closing a
    task on the first alone is how 18 of 4,104 PASS verdicts were later
    contradicted — a row still open, or a row pointing at a different commit
    than the verdict graded. This runs BEFORE the task state is touched, so a
    refused closeout leaves the task exactly as it found it.

    A checkout with no board is not refused: the board is a witness, not a
    precondition, and most repositories never create one.
    """
    from engine.board import closeout_refusal

    refusal = closeout_refusal(workdir, task_id, _head_commit(workdir))
    if refusal is None:
        return
    print(f"Cannot complete '{task_id}' — {refusal}.", file=sys.stderr)
    print(
        f"Task '{task_id}' is still {status} — the closeout was refused before any "
        "state changed and no verdict was produced (exit code 1).",
        file=sys.stderr,
    )
    sys.exit(1)


def _task_complete_progress() -> Callable[[str], None]:
    """DF-034: one narration line per evaluator phase transition.

    A tier-2 closeout used to print nothing between the tier-1 guard block and
    the final verdict, so a ten-minute silent run was indistinguishable from a
    hang (the get-h3 digest lane wraps the command in `timeout 570 … | tail`
    for exactly that reason). Progress is narration, not a document: on a TTY
    it rides stdout; on a piped stdout it moves to stderr so captured output
    keeps its existing shape. The job-id handle prints on stdout
    unconditionally — see :func:`_task_complete_open_job`.
    """

    def report(message: str) -> None:
        stream = sys.stdout if sys.stdout.isatty() else sys.stderr
        print(f"evaluator: {message}", file=stream)

    return report


def _task_complete_open_job(task_id: str, workdir: str) -> tuple[dict[str, Any] | None, Any]:
    """Create the closeout's pollable job record and announce its id (DF-034).

    The record is the handle behind ``gitreins judge --status <job id>``: the
    id prints while the evaluation runs, a heartbeat keeps the record live for
    the in-process (thread) worker, and :func:`_close_task_complete_job` writes
    the terminal state. Failing to persist the record is bookkeeping, not the
    closeout's verdict — the run proceeds without a pollable handle.
    """
    from engine.job_store import (
        WORKER_KIND_THREAD,
        JobHeartbeat,
        make_job,
        save_job,
        worker_identity,
    )

    job = make_job(task_id, workdir)
    # The evaluation runs in THIS process (thread worker): liveness is the
    # heartbeat this record keeps, never the pid of whoever printed the banner.
    job.update(worker_identity(WORKER_KIND_THREAD))
    try:
        save_job(job)
    except OSError as exc:
        print(f"evaluator job tracking unavailable: {exc}", file=sys.stderr)
        return None, None
    print(f"Evaluator job: {job['id']}")
    print(f"  poll:    gitreins judge --status {job['id']}")
    return job, JobHeartbeat(job["id"]).start()


def _close_task_complete_job(
    job: dict[str, Any] | None,
    heartbeat: Any,
    *,
    result: Any = None,
    error: str | None = None,
) -> None:
    """Terminal write for the closeout's own job record (DF-034).

    Mirrors ``_cmd_judge_worker``: the heartbeat stops BEFORE the terminal
    write, so a last beat can never resurrect a record that already finished.
    A FAIL verdict is a COMPLETE job — the record carries the graded result.
    Every failure here is bookkeeping: the closeout already holds its verdict,
    and the record must never be the thing that breaks it. A result that
    cannot be snapshotted (a caller's non-standard result object) leaves
    ``result`` unset on an otherwise-complete record.
    """
    if job is None:
        return
    if heartbeat is not None:
        heartbeat.stop()
    if error is None:
        try:
            from engine.judge import judge_result_to_dict

            job["result"] = judge_result_to_dict(job["task_id"], job["workdir"], result)
        except Exception as exc:  # noqa: BLE001 - the verdict outranks the record
            print(f"evaluator job result snapshot failed: {exc}", file=sys.stderr)
        job["status"] = "complete"
    else:
        job["error"] = error
        job["status"] = "error"
    job["running"] = False
    job["finished_at"] = time.time()
    try:
        from engine.job_store import save_job

        save_job(job)
    except OSError as exc:
        print(f"evaluator job status update failed: {exc}", file=sys.stderr)


def cmd_task_complete(args: argparse.Namespace) -> None:
    from engine.evaluator import LLM_FAILURE_SUMMARY_PREFIX
    from engine.task_manager import TaskManager
    from engine.llm import LLMClient
    from engine.judge import Judge

    workdir = get_workdir()
    tm = TaskManager(workdir)
    try:
        scan_root = _task_complete_scan_root(workdir, getattr(args, "scan_root", None))
    except ValueError as exc:
        print(f"Cannot complete task: {exc}", file=sys.stderr)
        sys.exit(1)

    force = getattr(args, "force", False)
    skip_tier2 = getattr(args, "skip_tier2", False)

    # DF-GITREINS-POC-14: resolve the id BEFORE the credential check, so an
    # unknown id reports "Task not found" instead of a credential complaint.
    # The resolved task is kept: the refusal below states the status it left
    # the task in (DF-GITREINS-POC-82).
    resolved = _require_task(tm, args.id)

    # GR-231: the board row is the witness for what landed, so a closeout the
    # board does not confirm is refused HERE — before the task state, the
    # credential path, or the judge run can change anything.
    if not force:
        _refuse_unbound_closeout(workdir, args.id, resolved.status)

    # Check dependencies (unless forced)
    if not force:
        blocked = tm.check_dependencies(args.id)
        if blocked:
            print(
                f"Cannot complete '{args.id}' — depends on incomplete tasks: {', '.join(blocked)}"
            )
            print("Complete those tasks first, or use --force to skip dependency checks.")
            sys.exit(1)

    # Resolve credentials before changing the task state.  The evaluator's
    # fallback chain is owned by LLMClient, so inspect its resolved key rather
    # than duplicating provider selection in the CLI.
    llm = None
    if not skip_tier2:
        llm = LLMClient()
        if not llm.api_key:
            print(
                "Cannot complete task: Tier 2 evaluation requires an LLM credential.",
                file=sys.stderr,
            )
            print(
                "Configure GITREINS_LLM_API_KEY (or a supported provider API key).", file=sys.stderr
            )
            print("You may also set GITREINS_LLM_BASE_URL and GITREINS_LLM_MODEL.", file=sys.stderr)
            print(
                "For Tier 1-only evaluation, run: gitreins task complete --skip-tier2 <id>",
                file=sys.stderr,
            )
            # DF-GITREINS-POC-82: the refusal is the whole UX for a fresh
            # install, so it states BOTH halves of the contract the caller has
            # to reason about: the exit code (non-zero, the evaluation never
            # ran) and the state the task was left in (unchanged — no verdict
            # exists). The generic `<id>` placeholder above is kept because the
            # docs quote it, and the concrete command is printed beside it so
            # the user does not have to substitute anything to move on.
            print(
                f"Task '{args.id}' is still {resolved.status} — the evaluation did not "
                "run and no verdict was produced (exit code 1).",
                file=sys.stderr,
            )
            print(
                "Finish the lifecycle with a Tier 1-only verdict:\n"
                f"  gitreins task complete --skip-tier2 {args.id}",
                file=sys.stderr,
            )
            sys.exit(1)
        # CH-MAINT-015: the closeout's re-judge burns tier-2 iterations the
        # same way `gitreins judge` does, so the lane coherence gate applies
        # here too — after the credential refusal, before the lease.
        _validate_judge_lane_or_exit(llm)

    lease = _task_complete_lease(args.id, workdir, scan_root)
    if not lease.__enter__():
        print(
            f"Task completion already evaluating task '{args.id}' "
            f"(control root: {workdir}; scan scope: {scan_root}); retry after it finishes.",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        task = tm.complete(args.id, force=force)
        print(f"Completed: {task.id} → {task.status}")
        print(f"Control root: {workdir}")
        print(f"Scan scope:   {scan_root}")

        # CH-MAINT-016: adopt the verdict the plain `gitreins judge` path
        # already persisted for this tree when every adoption identity
        # matches (same HEAD + workspace fingerprint + criteria + lane, fully
        # graded). The closeout had been re-spending the entire tier2
        # max_time wall re-grading byte-identical trees — 2 of 2 measured
        # closeouts capped INCOMPLETE 0-graded on trees judged COMPLETE
        # minutes earlier (see engine/closeout_reuse.py for the numbers).
        # --skip-tier2 keeps its no-LLM contract and never adopts.
        reusable = None
        if not skip_tier2 and llm is not None:
            from engine.closeout_reuse import find_reusable_verdict

            reusable = find_reusable_verdict(workdir, task, llm)

        reuse_extra: dict[str, Any] | None = None
        if reusable is not None:
            from engine.closeout_reuse import build_adopted_result

            result = build_adopted_result(reusable, task.id)
            reuse_extra = {
                "reused_from": reusable.entry,
                "reused_from_evaluated_at": reusable.evaluated_at,
            }
            print(
                f"\nAdopting stored verdict {reusable.entry} — identical tree, "
                "criteria and grading lane; the closeout re-judge is skipped "
                "(CH-MAINT-016)."
            )
        else:
            print("\nEvaluating...")
            # DF-034: the tier-2 closeout is the silent wall — publish a
            # pollable job handle first, then narrate each evaluator phase
            # through the Judge's progress callback. --skip-tier2 and the
            # adoption path never open a job: there is no tier-2 to poll.
            job: dict[str, Any] | None = None
            heartbeat: Any = None
            if not skip_tier2:
                job, heartbeat = _task_complete_open_job(args.id, workdir)
            # skip_tier2 leaves llm None; Judge only dereferences it for tier-2.
            # engine/judge.py annotates LLMClient (not | None) — widening that
            # signature is out of scope for this tranche, so pin the gap here.
            # DF-WARPFS-180: pass the repo guard config through. The config-less
            # call made Judge coerce guard_config to {} and GuardManager derive
            # its budgets from defaults (hook 300 / interim test 1200) instead of
            # the repo's real test_timeout/hook_timeout — every closeout warned
            # and took the derive path even when .gitreins/config.yaml was sane.
            config = load_config(workdir)
            judge = Judge(
                llm,  # type: ignore[arg-type]  # skip_tier2 leaves llm None
                workdir,
                guard_config=config,
                scan_root=scan_root,
                progress=_task_complete_progress(),
            )
            try:
                result = judge.evaluate_task(task, skip_tier2=skip_tier2)
            except Exception as exc:
                _close_task_complete_job(job, heartbeat, error=str(exc))
                raise
            _close_task_complete_job(job, heartbeat, result=result)
        _print_judge_result(result)

        # GR-166: the weaker class must be visible where the author reads the
        # result, not only in verdict.json. A Tier 1-only pass is a Tier 1
        # grade; it does not satisfy a judge-gated merge on its own.
        from engine.gate import (
            PASS_CLASS_DEGRADED,
            PASS_CLASS_TIER1_ONLY,
            PASS_CLASS_UNVERIFIED,
            configured_waiver,
            pass_class,
        )

        result_class = pass_class(result)
        if result_class == PASS_CLASS_TIER1_ONLY:
            waiver = (
                "the owner waiver is configured, so the verdict records its digest"
                if configured_waiver(workdir)
                else "no owner waiver is configured, so this verdict cannot satisfy a "
                "judge-gated merge"
            )
            print(
                "\nPass class: tier1-only — Tier 2 did not run, so this is a Tier 1 grade, "
                f"not a judged pass ({waiver})."
            )
        elif result_class == PASS_CLASS_UNVERIFIED:
            # GR-231: never a PASS, and there is nothing for a waiver to waive —
            # the record claims a judged pass that carries no Tier 2 artifact, so
            # the classification routes it to review instead.
            print(
                "\nPass class: unverified-never-pass — the record claims a judged pass "
                "but carries no Tier 2 artifact, so it is not a PASS and cannot satisfy "
                "a judge-gated merge (needs_review)."
            )
        elif result_class == PASS_CLASS_DEGRADED:
            # GR-232: a partial run is never a judged pass — either a graded gate
            # did no work under allow_skips, or the second-pass reviewer never
            # reported. The verdict.json summary carries the DEGRADED token; this
            # line names the class where the author reads the result.
            print(
                "\nPass class: degraded — a graded gate did no work this run (allow_skips) "
                "or the second-pass reviewer never reported, so this is not a judged pass. "
                "Re-run the judge with those gates available."
            )

        _persist_result(workdir, task, result, reuse_extra)
        if not result.passed:
            if LLM_FAILURE_SUMMARY_PREFIX in (result.summary or ""):
                _print_tier2_recovery(llm, task.id)
            sys.exit(1)
    finally:
        lease.__exit__(None, None, None)


def cmd_task_list(args: argparse.Namespace) -> None:
    from engine.task_manager import TaskManager

    tm = TaskManager(get_workdir())
    tasks = tm.list_tasks(args.status)
    if not tasks:
        print("No tasks found.")
        return
    for t in tasks:
        status_icon = {"pending": "○", "in_progress": "◐", "complete": "●"}.get(t.status, "?")
        print(f"  {status_icon} {t.id:<20} {t.title}")


def cmd_task_delete(args: argparse.Namespace) -> None:
    from engine.task_manager import TaskManager

    tm = TaskManager(get_workdir())
    _require_task(tm, args.id)
    tm.delete(args.id)
    print(f"Deleted: {args.id}")


def cmd_review_pr(args: argparse.Namespace) -> None:
    """Review one GitHub pull request with inline anchored comments (GR-188)."""
    from engine.pr_review import PrReviewError, run_pr_review

    try:
        run_pr_review(
            get_workdir(),
            args.pr,
            dry_run=bool(getattr(args, "dry_run", False)),
            force=bool(getattr(args, "force", False)),
        )
    except PrReviewError as exc:
        print(f"review pr: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code) from exc


def cmd_review_dismiss(args: argparse.Namespace) -> None:
    """Persist an explicit human dismissal for one finding fingerprint."""
    from engine.review_state import HumanReviewDecision, ReviewStateStore

    result = ReviewStateStore(get_workdir()).dismiss(
        HumanReviewDecision(args.fingerprint, "dismiss", args.reviewer, args.reason)
    )
    if result.state_error:
        print(result.state_error, file=sys.stderr)
        raise SystemExit(1)
    print(f"Dismissed: {args.fingerprint}")


def cmd_task_worktree(args: argparse.Namespace) -> None:
    """Create (or idempotently reuse) a task's isolated git worktree."""
    from engine.worktree_manager import WorktreeError, WorktreeManager

    try:
        manager = WorktreeManager(get_workdir())
        brief_path = manager.worker_brief_path(args.id)
        record, created = manager.create(
            args.id,
            brief_path=str(brief_path),
            tick=getattr(args, "tick", None),
        )
    except (WorktreeError, KeyError) as exc:
        print(f"task worktree: failed\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    verb = "Created" if created else "Reused"
    print(f"✓ {verb} worktree {record.path} (branch {record.branch})")
    print("✓ task filed in registry — main checkout .gitreins/worktrees.json")
    print("✓ board linked to main checkout — one shared truth")
    print(f"✓ worker brief path: {record.brief_path}")
    if record.tick:
        print(f"✓ tick: {record.tick}")
    print("Merge-back armed on judge PASS (worktree merge-back lands in WORKTREE-003).")


def cmd_worktree_merge(args: argparse.Namespace) -> None:
    """Judge-gated fast-forward merge of a task worktree into canonical main."""
    from engine.repo_paths import WorktreeResolutionError
    from engine.worktree_manager import WorktreeError, WorktreeManager

    try:
        result = WorktreeManager(get_workdir()).merge(
            args.id,
            force=bool(getattr(args, "force", False)),
            actor=getattr(args, "actor", None),
            reason=getattr(args, "reason", "explicit judge-gate override"),
        )
    except WorktreeResolutionError as exc:
        # Unresolvable checkout (not a Git repository, bare repo, malformed
        # layout) is infrastructure, not a policy refusal: one line, exit 2.
        print(f"worktree merge: infrastructure failure — {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except WorktreeError as exc:
        print(f"worktree merge: refused\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(
        f"Merged {result['task_id']} ({result['mode']}) into canonical main "
        f"at {result['destination_commit'][:12]}"
    )
    print(f"  branch: {result['branch']}")
    print(f"  worktree reaped: {result['worktree']}")


def _format_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def cmd_worktree_list(_args: argparse.Namespace) -> None:
    """List registered task worktrees with reconciled state and age."""
    import time as _time

    from engine.config import load_defaults
    from engine.worktree_manager import WorktreeError, WorktreeManager

    try:
        manager = WorktreeManager(get_workdir())
        records = manager.list_records()
        cap = load_defaults(str(manager.main_root)).max_concurrent_worktrees
    except (WorktreeError, ValueError) as exc:
        print(f"worktree list: failed\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    if not records:
        print("No worktrees registered.")
        print(f"Fleet cap: {cap}")
        return

    now = _time.time()
    print(f"Fleet cap: {cap}")
    print(f"{'TASK':<24} {'STATE':<10} {'PHASE':<10} {'AGE':<8} BRANCH")
    for record in records:
        age = _format_age(now - record.created_at)
        phase = record.lane_phase or record.state
        print(f"  {record.task_id:<22} {record.state:<10} {phase:<10} {age:<8} {record.branch}")
        if record.exit_code is not None:
            print(f"    exit: {record.exit_code}")
        if record.error:
            print(f"    error: {record.error}")
        if record.output:
            evidence = " ".join(record.output.split())
            print(f"    evidence: {evidence[:240]}")
        print(f"    path: {record.path}")


def cmd_worktree_fleet(args: argparse.Namespace) -> None:
    """Run an explicit bounded fleet manifest and print its tick report."""
    import json as _json

    from engine.worktree_fleet import FleetValidationError, WorktreeFleet, load_fleet_manifest
    from engine.worktree_manager import WorktreeError

    try:
        lanes = load_fleet_manifest(args.manifest)
        fleet = WorktreeFleet(
            get_workdir(),
            max_concurrent_worktrees=getattr(args, "max_concurrent_worktrees", None),
        )
        report = fleet.run(
            lanes,
            tick=getattr(args, "tick", None),
            merge=bool(getattr(args, "merge", False)),
            force_merge=bool(getattr(args, "force_merge", False)),
            merge_actor=getattr(args, "actor", None),
        )
    except (FleetValidationError, WorktreeError, ValueError) as exc:
        print(f"worktree fleet: failed\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(_json.dumps(report, indent=2, sort_keys=True))


def _write_worktree_json(path: str | None, payload: dict[str, Any]) -> None:
    """Write disposable evidence as UTF-8 JSON when requested."""
    from engine.worktree_manager import WorktreeError

    if path is None:
        return
    try:
        json_path = os.path.abspath(path)
        parent = os.path.dirname(json_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
    except OSError as exc:
        raise WorktreeError(f"could not write evidence JSON {path}: {exc}") from exc


def _record_qa_run(kind: str, report: dict[str, Any], *, command: str | None = None) -> None:
    """Record a QA-run outcome in the ledger; never fail the run it records.

    ``None`` return from the ledger means recording is switched off
    (``qa_ledger.enabled: false``), which is stated rather than silent.
    """
    from engine.qa_ledger import record_run

    try:
        stored = record_run(get_workdir(), kind, report, command=command)
    except (OSError, TypeError, ValueError) as exc:
        print(f"qa ledger: {kind} run not recorded ({exc})", file=sys.stderr)
        return
    if stored is None:
        print(f"qa ledger: {kind} run not recorded (qa_ledger.enabled is false)", file=sys.stderr)


def cmd_worktree_fresh(args: argparse.Namespace) -> None:
    """Run one shell command in a disposable detached worktree."""
    from engine.worktree_disposable import DisposableWorktreeManager
    from engine.worktree_manager import WorktreeError

    try:
        verifier = DisposableWorktreeManager(get_workdir())
        result = verifier.run(
            args.cmd,
            timeout=getattr(args, "timeout", None),
            keep=bool(getattr(args, "keep", False)),
        )
        _write_worktree_json(getattr(args, "json_path", None), result)
    except WorktreeError as exc:
        print(f"worktree fresh: infrastructure failure\nError: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    _record_qa_run("fresh", result, command=args.cmd)
    kept = " (kept at " + result["tree"] + ")" if result["kept"] else ""
    print(f"fresh: exit {result['exit_code']} in {result['duration_s']:.3f}s{kept}")
    if result["output"]:
        print(result["output"])
    if result["exit_code"]:
        raise SystemExit(result["exit_code"])


def cmd_worktree_repro(args: argparse.Namespace) -> None:
    """Run a command repeatedly in bounded disposable worktrees."""
    from engine.worktree_disposable import DisposableWorktreeManager
    from engine.worktree_manager import WorktreeError

    try:
        verifier = DisposableWorktreeManager(get_workdir())
        report = verifier.repro(
            args.cmd,
            args.k,
            concurrency=getattr(args, "concurrency", None),
            timeout=getattr(args, "timeout", None),
            keep_failures=bool(getattr(args, "keep_failures", False)),
        )
        _write_worktree_json(getattr(args, "json_path", None), report)
    except WorktreeError as exc:
        print(f"worktree repro: infrastructure failure\nError: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    _record_qa_run("repro", report, command=args.cmd)
    kept = [run["tree"] for run in report["runs"] if run["kept"]]
    suffix = f" — {len(kept)} failure(s) kept at {', '.join(kept)}" if kept else ""
    print(
        f"repro: {report['passes']}/{report['k']} passed "
        f"(pass rate {report['pass_rate']:.2f}) — {report['failures']} failure(s){suffix}"
    )
    if report["failures"]:
        raise SystemExit(1)


def _format_dogfood_summary(report: dict[str, Any]) -> str:
    """One honest human line for a dogfood report (DF-GITREINS-POC-73).

    The summary is also an API: a CI consumer keys on it, so a skipped step
    must never be counted as not-passed. Passed / failed / skipped each get
    their own count, and every non-passed step is named with its skip reason
    or exit code, mirroring the ``{"status": ..., "reason": ...}`` the JSON
    report already carries.
    """
    steps = report.get("steps") or []
    passed = sum(step.get("status") == "passed" for step in steps)
    failed = sum(step.get("status") == "failed" for step in steps)
    skipped = [step for step in steps if step.get("status") == "skipped"]
    summary = f"dogfood: {passed} passed, {failed} failed, {len(skipped)} skipped"
    notes = [
        f"{step.get('name', 'step')} failed (exit {step.get('exit_code', '?')})"
        for step in steps
        if step.get("status") == "failed"
    ]
    notes += [
        f"{step.get('name', 'step')} skipped ({step.get('reason') or 'no reason recorded'})"
        for step in skipped
    ]
    if notes:
        summary = f"{summary} ({', '.join(notes)})"
    return summary


def cmd_worktree_dogfood(args: argparse.Namespace) -> None:
    """Exercise init, task, guard, and judge in a disposable tree."""
    from engine.worktree_disposable import DisposableWorktreeManager
    from engine.worktree_manager import WorktreeError

    try:
        verifier = DisposableWorktreeManager(get_workdir())
        report = verifier.dogfood(
            keep=bool(getattr(args, "keep", False)),
            skip_judge=bool(getattr(args, "skip_judge", False)),
            test_command=getattr(args, "test_command", None),
            timeout=getattr(args, "timeout", None),
        )
        _write_worktree_json(getattr(args, "json_path", None), report)
    except WorktreeError as exc:
        print(f"worktree dogfood: infrastructure failure\nError: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    _record_qa_run("dogfood", report)
    print(_format_dogfood_summary(report))
    if report["exit_code"]:
        raise SystemExit(report["exit_code"])


def cmd_worktree_clean(args: argparse.Namespace) -> None:
    """Reap merged and failed task worktrees and finished disposable runs."""
    from engine.worktree_disposable import DisposableWorktreeManager
    from engine.worktree_manager import PROTECTED_STATES, WorktreeError, WorktreeManager

    confirm = bool(getattr(args, "confirm_stale_orphan", False))
    try:
        manager = WorktreeManager(get_workdir())
        report = manager.clean(confirm_stale_orphan=confirm)
        # DF-GITREINS-POC-80: the disposable pass reports EVERY registry entry —
        # reaped trees *and* the ones it kept (a live run, a tree that could not
        # be removed).  Reading only the removed ids let a kept tree sit in
        # disposable.json while clean printed "Nothing to reap."
        disposable = DisposableWorktreeManager(manager.main_root).reap_report()
    except WorktreeError as exc:
        print(f"worktree clean: failed\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    removed = report["removed"]
    disposable_removed = disposable.removed()
    if removed:
        print(f"Reaped {len(removed)} worktree(s): {', '.join(removed)}")
        for branch in report["branches_deleted"]:
            print(f"  branch deleted (merged): {branch}")
    if disposable.reaped:
        print(f"Reaped {len(disposable.reaped)} disposable run(s): {', '.join(disposable.reaped)}")
        if disposable.abandoned:
            print(f"  interrupted run(s) reaped: {', '.join(disposable.abandoned)}")
    if disposable.forgotten:
        print(
            f"Forgot {len(disposable.forgotten)} disposable run(s) whose tree was "
            f"already gone: {', '.join(disposable.forgotten)}"
        )
    if not removed and not disposable_removed:
        print("Nothing to reap.")
    if disposable.kept:
        print(f"Kept {len(disposable.kept)} disposable run(s):")
        for run_id, status, reason in disposable.kept:
            print(f"  {run_id} [{status}] — {reason}")

    kept = report["kept"]
    if kept:
        reasons = report.get("kept_reasons", {})
        print(f"Kept {len(kept)} worktree(s):")
        for task_id, state in kept:
            line = f"  {task_id} [{state}]"
            if state in PROTECTED_STATES and not confirm:
                line += " — reaping requires --confirm-stale-orphan"
            elif task_id in reasons:
                line += f" — {reasons[task_id]}"
            print(line)


def _print_judge_result(result: JudgeResult) -> None:
    """Print a judge result summary with its task identity line.

    GR-183: the persisted summary's first line is the tier-1 verdict line, so the
    ``Judge Result: <task>`` header is emitted here, where the author reads the
    result, instead of inside ``summary`` itself.
    """
    summary = result.summary or ""
    task_id = getattr(result, "task_id", "")
    if task_id and "Judge Result:" not in summary:
        print(f"Judge Result: {task_id}")
    print(summary)


def _persist_result(workdir: str, task: Task, result: JudgeResult, extra: Any = None) -> None:
    """Save evaluation verdict to history. Non-fatal — logs on failure.

    Thin wrapper over ``engine.persist.persist_evaluation`` (the single shared
    implementation the MCP server also calls) that keeps the CLI's console
    behaviour: the saved-verdict line, the dry-run warning and the non-fatal
    warning all stay here, never in the shared helper.

    ``extra`` is stamped into the record by the shared writer (CH-MAINT-016:
    the closeout's adoption marker ``reused_from`` rides this path). It is
    positional-optional so every existing caller keeps its exact behavior.
    """
    try:
        from engine.persist import VerdictPersister, persist_evaluation

        persister = VerdictPersister(workdir)
        if not persister.enabled:
            return

        # Worker execution evidence (JVIEW-005): the worker brief, the driver
        # log tail and the graded patch are copied into the verdict directory,
        # so a verdict stays readable after /tmp is cleaned. Best-effort — the
        # collector swallows its own failures and the persister ignores a hook
        # that raises, because evidence must never fail a verdict.
        def _collect_evidence(entry_dir: str) -> dict[str, Any]:
            from engine.evidence import collect_evidence

            source_commit = ""
            try:
                commit_result = subprocess.run(
                    ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 - git resolved via PATH by design
                    capture_output=True,
                    text=True,
                    cwd=workdir,
                    timeout=5,
                    check=False,
                )
                if commit_result.returncode == 0:
                    source_commit = commit_result.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
            return collect_evidence(workdir, entry_dir, commit=source_commit, task_id=task.id)

        commit_hash = persist_evaluation(
            workdir, task, result, extra=extra, collect_evidence=_collect_evidence
        )
        if commit_hash == "disabled":
            pass  # user opted out
        elif commit_hash == "dry-run":
            print("  ⚠ Verdict saved to disk but not committed (git unavailable)", file=sys.stderr)
        elif commit_hash == "error":
            print("  ⚠ Failed to persist verdict (non-fatal)", file=sys.stderr)
        else:
            print(f"  📋 Verdict saved: {commit_hash}")

    except Exception:
        print("  ⚠ Failed to persist verdict (non-fatal)", file=sys.stderr)


def cmd_qa_list(args: argparse.Namespace) -> None:
    """Show recorded QA run outcomes from the QA ledger."""
    from engine.qa_ledger import format_rows, list_rows

    workdir = get_workdir()
    n = args.n if hasattr(args, "n") else 20
    if getattr(args, "as_json", False):
        print(json.dumps(list_rows(workdir, n), indent=2))
        return
    print(format_rows(workdir, n=n))


def cmd_qa_record(args: argparse.Namespace) -> None:
    """Record a QA run outcome produced outside the harness.

    Rows carry the fleet QA-ledger keys, so pointing ``GITREINS_QA_LEDGER`` at a
    fleet ledger appends a row that a fleet discovery can read.
    """
    from engine.qa_ledger import qa_ledger_path, record_external

    workdir = get_workdir()
    cells: dict[str, str] = {}
    for entry in getattr(args, "cell", None) or []:
        name, separator, value = entry.partition("=")
        if not separator or not name.strip() or not value.strip():
            print(f"qa record: --cell expects NAME=STATUS (got {entry!r})", file=sys.stderr)
            raise SystemExit(2)
        cells[name.strip()] = value.strip()

    findings = []
    for entry in getattr(args, "finding", None) or []:
        finding_id, _separator, title = entry.partition(":")
        findings.append({"id": finding_id.strip(), "title": title.strip()})

    try:
        row = record_external(
            workdir,
            project=getattr(args, "project", None) or None,
            status=getattr(args, "status", None) or None,
            kind=getattr(args, "kind", None) or "lane",
            cells=cells,
            findings=findings,
            evidence=getattr(args, "evidence", None) or "",
            note=getattr(args, "note", None) or "",
            agent=getattr(args, "agent", None) or "",
            server=getattr(args, "server", None) or "",
            commit=getattr(args, "commit", None),
            verdict=getattr(args, "verdict", None),
            exit_code=getattr(args, "exit_code", None),
            ts=getattr(args, "ts", None) or None,
        )
    except (OSError, TypeError, ValueError) as exc:
        print(f"qa record: not recorded ({exc})", file=sys.stderr)
        raise SystemExit(1) from exc
    if row is None:
        print("qa record: not recorded (qa_ledger.enabled is false)", file=sys.stderr)
        raise SystemExit(1)
    if row.get("evidence_missing"):
        print(
            f"qa record: evidence path not found: {row['evidence']}",
            file=sys.stderr,
        )
    print(
        f"qa ledger: recorded {row['kind']} {row['project']} {row['verdict']} "
        f"in {qa_ledger_path(workdir)}"
    )


def cmd_report(args: argparse.Namespace) -> None:
    """Show recent verdict history."""
    from engine.persist import build_report
    from engine.qa_ledger import format_report_section

    workdir = get_workdir()
    n = args.n if hasattr(args, "n") else 10

    if getattr(args, "json_output", False):
        # EVID-002: history as one bounded v1 document — the interactive TUI and
        # the QA section are human surfaces and stay out of the JSON path.
        from engine.evidence import dumps_evidence, report_evidence
        from engine.persist import VerdictPersister

        persister = VerdictPersister(workdir)
        entries = persister.list_verdicts(n=n) if persister.enabled else []
        print(dumps_evidence(report_evidence(entries, persister.storage_mode)))
        return

    # Interactive TUI mode
    if args.interactive:
        _cmd_report_tui(workdir, n)
        return

    report = build_report(workdir, n=n)
    print(report)

    # QA verdicts are not task verdicts, so they are reported alongside the
    # task history rather than mixed into it.
    qa_section = format_report_section(workdir, n=min(max(n, 1), 10))
    if qa_section:
        print()
        print(qa_section)


def cmd_worktree_doctor(_args: argparse.Namespace) -> None:
    """Show and validate the shared board resolution for this checkout."""
    try:
        paths = resolve_worktree_paths()
    except WorktreeResolutionError as exc:
        print(f"worktree doctor: invalid\nError: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    local_status = "present" if paths.local_board_exists else "absent"
    board_status = "present" if paths.board_exists else "absent"
    print(f"Invoking worktree root: {paths.invoking_worktree_root}")
    print(f"Git common dir: {paths.git_common_dir}")
    print(f"Canonical main checkout/root: {paths.canonical_main_root}")
    print(f"Canonical board path: {paths.canonical_board} (board {board_status})")
    print(f"Ignored local worktree board copy: {local_status} ({paths.local_board})")
    print("Resolution: valid")
    if not paths.board_exists:
        # The board is a Hermes fleet artifact, not something install/init
        # creates: name it instead of implying something is broken.
        print(
            "Fleet board: not configured — no .coding-hermes/board in the "
            "canonical checkout. worktree fresh|repro|dogfood run without it; "
            "merge and lane activity is simply not recorded to a board. "
            "Create .coding-hermes/board (or run from a fleet-managed "
            "checkout) to record board events."
        )


def cmd_serve(args: argparse.Namespace) -> None:
    """Run the local judgment-browser web server."""
    from gitreins.serve import ServeArgumentError, resolve_workdir, serve

    try:
        workdir = resolve_workdir(getattr(args, "repo", None), get_workdir())
    except ServeArgumentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    serve(
        workdir,
        host=args.host,
        port=args.port,
        project=args.project or "",
        open_browser=args.open,
    )


def _tui_verdict_lines(entries: list[dict[str, Any]]) -> list[str]:
    """Render history entries as TUI lines (icon, id, date, per-criterion marks)."""
    from engine.persist import KIND_RESOLUTION

    verdict_lines = []
    for entry in entries:
        # DF-GITREINS-POC-36: a resolution-gate record is not a graded verdict —
        # it has no pass/fail — so it carries its band instead of the ✓/✗ icon,
        # exactly as the text report lists it in its own section.
        resolution = entry.get("kind") == KIND_RESOLUTION
        icon = "•" if resolution else ("✓" if entry.get("passed") else "✗")
        task_id = entry.get("task_id", "?")
        date = entry.get("_date", "?")
        title = entry.get("task_title", task_id)
        items = entry.get("items", [])
        criteria = ""
        if resolution:
            criteria = f" [{entry.get('band') or 'RESOLUTION'}]"
        elif items:
            parts = []
            for item in items:
                if isinstance(item, dict):
                    s = "✓" if item.get("status") == "PASS" else "✗"
                else:
                    s = "✓" if getattr(item, "status", None) == "PASS" else "✗"
                parts.append(s)
            criteria = f" [{''.join(parts)}]"
        verdict_lines.append(f"{icon} {task_id:<24} {date}  {criteria}")
        if title and title != task_id:
            verdict_lines.append(f"   {title}")
    return verdict_lines


def _cmd_report_tui(workdir: str, n: int = 20) -> None:
    """Interactive TUI for verdict browsing (requires textual)."""
    from engine.persist import VerdictPersister, build_report

    try:
        from importlib.util import find_spec

        if not find_spec("textual"):
            raise ImportError
    except ImportError:
        print("Interactive mode requires 'textual'. Install with: pip install textual")
        print("Falling back to text mode...")
        print()
        print(build_report(workdir, n=n))
        return

    persister = VerdictPersister(workdir)

    if not persister.enabled:
        print("History is disabled (history.enabled = false in config).")
        return

    entries = persister.list_verdicts(n=n)
    if not entries:
        print("No verdict history found.")
        return

    # Textual TUI
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Header, Footer, Static

    verdict_lines = _tui_verdict_lines(entries)

    class VerdictApp(App):  # type: ignore[misc]
        CSS = """
        Screen { background: #0d1117; }
        Static { color: #c9d1d9; }
        Static.green { color: #3fb950; }
        Static.red { color: #f85149; }
        """

        def compose(self) -> ComposeResult:
            yield Header()
            yield VerticalScroll(Static("\n".join(verdict_lines), markup=False))
            yield Footer()

    app = VerdictApp()
    app.run()


# ── Repo-produced quality snapshot (GR-143) ──────────────────────


def quality_snapshot_for(workdir: str) -> dict[str, Any] | None:
    """The configured repo's quality snapshot, or None when not enabled.

    ONE computation point for the CLI surfaces (doctor here, plus any other
    command that needs the numbers): engine.quality_metrics caches per
    (workdir, artifact_path), so every surface of a run — guard, judge,
    doctor, CLI, MCP — reports the same computed snapshot.
    """
    from engine.config import QualityConfig, load_raw_config

    raw = load_raw_config(workdir).get("quality", {})
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    from engine.quality_metrics import read_quality_snapshot

    return read_quality_snapshot(workdir, QualityConfig.from_dict(raw))


def cmd_fingerprint(args: argparse.Namespace) -> None:
    """Print a read-only fingerprint of the final Git-visible workspace tree."""
    from engine.fingerprint import compute

    result = compute(get_workdir())
    payload = {
        "digest": result.digest,
        "dirty_count": result.dirty_count,
        "state": result.state,
    }
    if getattr(args, "json_output", False):
        print(json.dumps(payload, sort_keys=True))
    elif result.state == "authoritative":
        print(f"fingerprint: {result.digest} (dirty={result.dirty_count}, state={result.state})")
    else:
        print(
            f"fingerprint: unavailable (dirty={result.dirty_count}, state={result.state})",
            file=sys.stderr,
        )
    if result.state != "authoritative":
        raise SystemExit(1)


def cmd_quality_ensure(_args: argparse.Namespace) -> None:
    """Run the quality producer to completion and enforce block-mode before push.

    PERF-1: the commit path (pre-commit hook) launches the producer in the
    background so a slow measurement never delays a commit. This pre-push
    surface runs it synchronously so (a) fresh numbers exist before the refs
    leave the machine and (b) an opt-in block-mode miss still fails the push
    the way it used to fail the commit. Disabled or unavailable quality exits
    0 — the pre-push hook's blocking authority stays with push-check (secrets).
    """
    from engine.quality_metrics import format_quality_snapshot, quality_blocks

    workdir = get_workdir()
    snapshot = quality_snapshot_for(workdir)
    if snapshot is None:
        return  # quality disabled — nothing to produce or enforce
    if quality_blocks(snapshot):
        print(format_quality_snapshot(snapshot))
        sys.exit(1)
    line = format_quality_snapshot(snapshot)
    if line:
        print(line)


def _guard_mode_note(gm: GuardManager, scope: str, result: Tier1Result) -> str:
    """The parenthesised mode note on the Tier 1 banner line."""
    extra = result.extra
    mode = gm.test_mode
    mode_note = f"  (test mode: {mode}"
    if scope != "staged":
        # Only a non-default scope adds a note: the staged line is the string
        # every existing consumer greps, and it stays byte for byte.
        mode_note += f", scope: {scope}"
    if extra.get("grade_full_tree"):
        mode_note += ", whole tree"
    elif mode == "full" and scope == "staged":
        # README-013: a full TEST mode over the DEFAULT (index) scope must not
        # read as a whole-tree claim. Test mode (which tests would run) and the
        # graded scope are different dimensions, so an index-scoped full run
        # names its scope — a bare "(test mode: full)" next to 'no staged
        # files' skips looked like the whole tree was graded when it was not.
        # The --full note above ("whole tree") keeps its historical string.
        mode_note += ", scope: staged (index)"
    if extra.get("test_targets"):
        mode_note += f", {extra['test_targets']} test file(s)"
    elif extra.get("test_scope") == "no-match":
        # DF-GITREINS-POC-67: zero test files mapped to the changed sources —
        # the tests lane SKIPPED; saying "full suite — safety trigger" here
        # contradicted the "~ tests — skipped" line right below it.
        mode_note += ", no test files matched — diff mode skipped"
    elif extra.get("test_scope") == "no-changes":
        # Empty change set: the lane-level skip ("no staged files") already
        # narrates this run; the banner adds no test-scope claim.
        pass
    elif extra.get("test_targets") is None and mode == "diff":
        mode_note += ", full suite — safety trigger"
    mode_note += ")"
    return mode_note


def _guard_exit_code(result: Tier1Result) -> int:
    """The CLI exit code for one guard run (TRUST-001 + GR-169).

    One decision, two callers (the human path and the JSON contract path), so a
    machine consumer can never read a different verdict from a human one:

    * ``2`` — DEGRADED. The run did not grade the tree: either the
      ``hook_timeout`` budget expired (GR-169: a guard that times out and
      reports PASS is worse than no guard, so ``allow_skips`` does not apply),
      or a substantive gate did no work and the repo has not opted into skips.
    * ``1`` — a gate FAILED; the tree is red.
    * ``0`` — the gates ran and passed.
    """
    if result.timed_out:
        return 2
    if not result.passed:
        return 1
    # TRUST-001: a degraded pass exits 0 ONLY with guards.allow_skips: true.
    # Exit 2 (not 1) keeps "a gate failed" distinct from "a gate never ran".
    if result.degraded and not result.extra.get("allow_skips", False):
        return 2
    return 0


def _guard_print_result(gm: GuardManager, scope: str, result: Tier1Result) -> None:
    """Print the human-readable guard result (banner, summary, log, warnings)."""
    mode_note = _guard_mode_note(gm, scope, result)
    extra = result.extra

    # TRUST-001: a run where a substantive gate (lint/tests/lsp) did no work is
    # a DEGRADED PASS, and it never prints the green "Tier 1 Guards: PASS"
    # header — grepping that string is now proof the gates actually ran. The
    # exit code is 0 only when the repo opted in via guards.allow_skips.
    #
    # GR-169: a run that ran out of budget is DEGRADED, never "PASS" and never
    # "FAIL" either — nothing was graded after the cut, and the line names the
    # guard and the budget so the reader knows which arm consumed it.
    if result.timed_out:
        print(f"Tier 1: DEGRADED (timed out: {result.timeout_reason}){mode_note}")
    elif not result.passed:
        print(f"Tier 1 Guards: FAIL{mode_note}")
    elif result.degraded:
        print(f"Tier 1: DEGRADED PASS (skips: {result.skip_summary}){mode_note}")
    else:
        print(f"Tier 1 Guards: PASS{mode_note}")
    print(result.summary)

    # DF-018: name the persisted run log (the complete, untruncated output)
    # on BOTH pass and fail — the bounded summary above is not enough to
    # diagnose a failure after the fact. When persistence failed, print the
    # reason instead of a path.
    if extra.get("guard_log"):
        print(f"  guard log: {extra['guard_log']}")
    else:
        print(f"  guard log: not written — {extra.get('guard_log_error') or 'unknown reason'}")

    if result.warnings:
        print()
        for warning in result.warnings:
            print(f"\033[33m⚠ {warning}\033[0m", file=sys.stderr)


def cmd_guard_run(args: argparse.Namespace) -> None:
    # EVID-002: --json is the automation surface — the update check prints, so
    # it is skipped there; the document must be the only thing on stdout.
    json_output = getattr(args, "json_output", False)
    if not json_output:
        _check_for_updates()
    from engine.guard_manager import GuardManager

    workdir = get_workdir()
    _require_guard_config(workdir)
    config = load_config(workdir)
    # GR-GAP-043: --staged-only / --full override config guards.test_mode
    # ('diff' / 'full'). If both are passed, --staged-only wins (diff is the
    # narrower scope); neither → config value (default: 'full').
    # DF-GITREINS-POC-11: --full additionally grades the whole tree when the
    # index is empty (tests run, lint grades tracked+untracked files) — and
    # --staged-only must not.
    grade_full_tree = False
    if getattr(args, "staged_only", False):
        config.setdefault("guards", {})["test_mode"] = "diff"
    elif getattr(args, "full", False):
        config.setdefault("guards", {})["test_mode"] = "full"
        grade_full_tree = True
    # --scope selects the CHANGE SET (index vs index+worktree+untracked);
    # --full/--staged-only select WHICH tests run over it. They compose.
    scope = getattr(args, "scope", "staged")
    gm = GuardManager(
        workdir,
        config=config,
        scope=scope,
        grade_full_tree=grade_full_tree,
        quality_async=getattr(args, "quality_async", False),
    )

    if json_output:
        from engine.evidence import dumps_evidence, guard_evidence

        # Capture anything the run narrates so stdout carries exactly one
        # parseable document; a red run explains itself on stderr instead.
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            result = gm.run_all(force_dead_code=getattr(args, "dead_code", False))
        if not result.passed:
            sys.stderr.write(captured.getvalue())
        print(dumps_evidence(guard_evidence(result, scope)))
        # Contract exit codes come from the SAME decision the human path uses
        # (GR-169): a timed-out run is DEGRADED (2) on both surfaces, never a
        # pass, and never a bare 1 that reads as "a gate failed".
        sys.exit(_guard_exit_code(result))

    result = gm.run_all(force_dead_code=getattr(args, "dead_code", False))
    _guard_print_result(gm, scope, result)

    exit_code = _guard_exit_code(result)

    if exit_code == 2 and result.timed_out:
        # GR-169: the budget expired, so nothing after the cut was graded.
        # allow_skips does not apply: a timeout is not a zero-work run, it is
        # a run that never finished.
        print()
        budget = (result.timeout or {}).get("budget_seconds", "?")
        print(
            f"\033[33m⚠ DEGRADED: {result.timeout_reason}.\n"
            "  Remaining checks did not run, so this run is NOT evidence the tree passes.\n"
            f"  Raise guards.hook_timeout (currently {budget}s) or make the slow arm "
            "faster, then re-run: gitreins guard\033[0m",
            file=sys.stderr,
        )
        sys.exit(2)

    if exit_code == 1:
        print()
        print("Fix the issues above and re-run: gitreins guard")
        sys.exit(1)

    # TRUST-001: a degraded pass exits 0 ONLY with guards.allow_skips: true.
    # Exit 2 (not 1) keeps "a gate failed" distinct from "a gate never ran".
    if exit_code == 2:
        print()
        print(
            "\033[33m⚠ DEGRADED PASS: "
            f"{result.skip_summary} — these gates did not run, so this run is not \n"
            "  evidence the tree passes. Stage the files you want graded (git add), or \n"
            "  set guards.allow_skips: true in .gitreins/config.yaml to accept skips \n"
            "  on zero-work runs (gitreins init writes it for fresh repos).\033[0m",
            file=sys.stderr,
        )
        sys.exit(2)


# Printed by `_judge_usage_error` — kept in argparse's shape so a reader (and a
# caller matching on stderr) sees the same thing argparse itself would print.
_JUDGE_USAGE = (
    "gitreins judge <id> [--skip-tier2] [--async] [--status <job_id>] "
    "[--scope staged|working-tree] [--json]\n"
    "       gitreins judge [<id>] --ephemeral --title <title> --criterion <criterion> "
    "[--criterion <criterion> ...] [--persist-verdict] [--skip-tier2] "
    "[--scope staged|working-tree] [--json]"
)


def _judge_usage_error(message: str) -> None:
    """Refuse a bad `judge` invocation exactly as argparse refuses one.

    `judge`'s positional id is optional at the parser level (EVID-003: an
    ephemeral run names a task that exists nowhere), so the modes that DO need
    an id carry the requirement here. The message shape and the exit code are
    argparse's own (2) because callers — scripts, CI steps, agents — must be
    able to tell a malformed invocation from a failed gate (1).
    """
    print(f"usage: {_JUDGE_USAGE}", file=sys.stderr)
    print(f"gitreins: error: {message}", file=sys.stderr)
    sys.exit(2)


def _judge_validate_flags(args: argparse.Namespace, ephemeral: bool, persist_verdict: bool) -> None:
    """Argparse-shaped usage errors for judge flag combinations."""
    # The background modes all read a task out of the store and write a job
    # record; neither exists for an ephemeral run, so the combination is a
    # usage error rather than a flag that is silently ignored.
    for flag, active in (
        ("--status", getattr(args, "status", False)),
        ("--run-job", getattr(args, "run_job", False)),
        ("--async", getattr(args, "async_dispatch", False)),
    ):
        if active and ephemeral:
            _judge_usage_error(f"argument {flag}: not allowed with argument --ephemeral")
    # --persist-verdict writes the merge-gate document INSTEAD of history, which
    # only the ephemeral mode lacks; a sync run would write both and claim the
    # same commit twice (DF-GITREINS-POC-48).
    if persist_verdict and not ephemeral:
        _judge_usage_error("argument --persist-verdict: not allowed without argument --ephemeral")


def _judge_require_id(args: argparse.Namespace) -> str:
    """The id argument is required for every non-ephemeral mode (EVID-003)."""
    if getattr(args, "id", None) is None:
        _judge_usage_error("the following arguments are required: id")
    return str(args.id)


def _judge_dispatch_mode(
    args: argparse.Namespace, ephemeral: bool, json_output: bool, scope: str, persist_verdict: bool
) -> bool:
    """Handle the --status/--run-job/--async/ephemeral sub-modes.

    Returns True when one of those modes consumed the invocation.
    """
    if getattr(args, "status", False):
        _cmd_judge_status(_judge_require_id(args))
        return True
    if getattr(args, "run_job", False):
        _cmd_judge_worker(_judge_require_id(args))
        return True
    if getattr(args, "async_dispatch", False):
        _cmd_judge_async(_judge_require_id(args))
        return True

    if ephemeral:
        _cmd_judge_ephemeral(
            args, scope=scope, json_output=json_output, persist_verdict=persist_verdict
        )
        return True
    return False


def _validate_judge_lane_or_exit(llm: LLMClient, *, json_output: bool = False) -> None:
    """Refuse an incoherent judge lane BEFORE tier-1 starts (CH-MAINT-015).

    The judge lane resolves from GITREINS_LLM_* env only (INT-CI-021: no
    config schema keys), so an incoherent triple used to surface only as
    HTTP 400s on every tier-2 iteration and a FAIL [DEGRADED] INCOMPLETE
    verdict. ``LLMClient.validate_lane`` probes the endpoint's /models once
    per process (cached per base_url) and raises :class:`JudgeLaneIncoherent`
    naming base_url, model id, and the reason; this turns that into a
    non-zero exit before any tier-1 guard work or tier-2 iteration runs.
    """
    from engine.llm import JudgeLaneIncoherent

    try:
        llm.validate_lane()
    except JudgeLaneIncoherent as exc:
        print(str(exc), file=sys.stderr)
        if not json_output:
            print(
                "No tier-1 guard work was started and no verdict was produced (exit code 1).",
                file=sys.stderr,
            )
        sys.exit(1)


def cmd_explain(args: argparse.Namespace) -> None:
    """Preview configuration without running the judge."""
    from engine.explain import explain_config

    print(json.dumps(explain_config(get_workdir(), args.base, args.head), indent=2, default=str))


def cmd_judge(args: argparse.Namespace) -> None:
    """Evaluate a task — sync (default), ephemeral, or dispatch a background job.

    ``--async`` detaches a worker process and returns a job id; the job
    record lives in the shared disk store, so it survives this CLI
    exiting and can be polled with ``gitreins judge --status <job_id>``
    (or the MCP ``judge.status`` tool). ``--run-job`` is the internal
    worker mode executed by the detached child.

    ``--ephemeral`` (EVID-003) evaluates criteria supplied inline and persists
    nothing at all — see ``_cmd_judge_ephemeral``.
    """
    if getattr(args, "explain", False):
        if (
            getattr(args, "id", None)
            or getattr(args, "skip_tier2", False)
            or getattr(args, "ephemeral", False)
        ):
            _judge_usage_error(
                "--explain does not yet support a task ID, --ephemeral, or --skip-tier2"
            )
        cmd_explain(args)
        return
    ephemeral = getattr(args, "ephemeral", False)
    persist_verdict = getattr(args, "persist_verdict", False)
    _judge_validate_flags(args, ephemeral, persist_verdict)

    # EVID-002: --json is the automation surface — the update check narrates on
    # stdout, so it is skipped there.
    json_output = getattr(args, "json_output", False)
    scope = getattr(args, "scope", "staged")

    if _judge_dispatch_mode(args, ephemeral, json_output, scope, persist_verdict):
        return

    # A missing id is allowed ONLY with --ephemeral (EVID-003).
    if getattr(args, "id", None) is None:
        _judge_usage_error("the following arguments are required: id")

    if not json_output:
        _check_for_updates()
    from engine.task_manager import TaskManager
    from engine.llm import LLMClient
    from engine.judge import Judge

    workdir = get_workdir()
    tm = TaskManager(workdir)
    task = tm.get(args.id)
    if not task:
        # --json keeps the document channel clean: a caller parsing stdout must
        # not receive a prose line where the evidence document should be. The
        # message still reaches the operator, on stderr.
        print(f"Task not found: {args.id}", file=sys.stderr if json_output else sys.stdout)
        sys.exit(1)

    # Single-flight (GR-GAP-046): while a background evaluation for this
    # task is genuinely in flight (live pid — e.g. an MCP-dispatched job),
    # don't start a second evaluation inline. Point the user at the
    # running job instead. Only a LIVE pid blocks: a running record whose
    # owner died is an orphan and a sync run supersedes it.
    # --json is exempt: its caller asked for a document for THIS run and has
    # nowhere to read a "poll the other job" pointer from (that pointer would
    # also be the only thing on a stdout that must hold one JSON document).
    from engine.job_store import find_running_job, worker_liveness

    if not json_output:
        # find_running_job reaps an orphaned record (dead worker / stale
        # heartbeat) before answering, so a dead job can never block this
        # dispatch (JUDGE-JOB-001).
        running = find_running_job(args.id, workdir)
        if running is not None:
            live, why = worker_liveness(running)
            if live:
                print(f"Evaluation already in progress for {args.id} (job {running['id']})")
                print(f"  poll:    gitreins judge --status {running['id']}")
                return
            print(f"Superseding orphaned job {running['id']} for {args.id}: {why}")

    if getattr(args, "skip_tier2", False) and not json_output:
        print("Tier 2 skipped (--skip-tier2 flag)")

    llm = LLMClient()
    # CH-MAINT-015: the coherence probe runs once, before tier-1 starts — one
    # cheap GET beats burning every tier-2 iteration on a 400. A --skip-tier2
    # run keeps its contract of no LLM at all, so the gate is moot there.
    if not getattr(args, "skip_tier2", False):
        _validate_judge_lane_or_exit(llm, json_output=json_output)
    config = load_config(workdir)
    judge = Judge(llm, workdir, guard_config=config, scope=scope)

    result = _judge_evaluate_and_persist(judge, task, args, workdir, scope, json_output)

    # DF-GITREINS-POC-16: a FAIL verdict must reach the shell. Printing
    # "Overall: FAIL" while exiting 0 lets a caller (script, CI step, agent)
    # treat a red gate as success — the same silent-pass class this task is
    # about. `gitreins guard` already exits 1 on the same tree.
    if not result.passed:
        sys.exit(1)


def _judge_evaluate_and_persist(
    judge: Judge,
    task: Task,
    args: argparse.Namespace,
    workdir: str,
    scope: str,
    json_output: bool,
) -> JudgeResult:
    """Run the sync evaluation, persist the verdict, and print in the right format."""
    if json_output:
        from engine.evidence import dumps_evidence, judge_evidence

        # The evaluator and the persister both narrate on stdout ("Tier 1:
        # Running static guards...", "📋 Verdict saved: ..."). Capture it so
        # stdout holds exactly one parseable document; a FAIL keeps its
        # narration on stderr, where a red run can still explain itself.
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            result = judge.evaluate_task(task, skip_tier2=getattr(args, "skip_tier2", False))
            _persist_result(workdir, task, result)
        if not result.passed:
            sys.stderr.write(captured.getvalue())
        print(dumps_evidence(judge_evidence(result, task, scope)))
    else:
        result = judge.evaluate_task(task, skip_tier2=getattr(args, "skip_tier2", False))
        _print_judge_result(result)
        # Persist verdict
        _persist_result(workdir, task, result)
    return result


def _ephemeral_task_id(title: str) -> str:
    """A readable id for a task that was never stored (EVID-003).

    Nothing is persisted, so the id is only a label for the printed summary and
    the evidence document's ``subject.taskId``: it is derived from the title so
    two different story gates are distinguishable, and falls back to the bare
    prefix when the title has no slug-able characters.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48].strip("-")
    return f"{EPHEMERAL_TASK_ID_PREFIX}:{slug}" if slug else EPHEMERAL_TASK_ID_PREFIX


def _cmd_judge_ephemeral(
    args: argparse.Namespace, *, scope: str, json_output: bool, persist_verdict: bool = False
) -> None:
    """EVID-003: evaluate inline criteria with NOTHING persisted.

    A per-story execution gate must not mutate the repository it is judging, so
    this path never touches the stores or the git state a normal judge run
    owns:

    * no ``TaskManager`` — the task is built in memory from ``--title`` and the
      repeatable ``--criterion`` values;
    * no ``.gitreins/tasks.yaml`` write (that is the task store's, and it is
      never opened);
    * no ``_persist_result`` / ``VerdictPersister`` — so no
      ``.gitreins/history`` entry and no verdict commit on the ``gitreins``
      branch;
    * no branch create/switch, no stash;
    * and no tier-1 guard run log either: GuardManager's DF-018 log is written
      inside the judged tree, which is exactly the mutation this mode exists to
      avoid (``persist_log=False``).

    ``--persist-verdict`` (DF-GITREINS-POC-48) is the one opt-in exception, and
    it is deliberately narrow: it writes the single verdict document the
    judge-gated ``worktree merge`` discovers (``.gitreins/verdicts/verdict.json``
    — a runtime artifact, written through :func:`write_disk_verdict`, which is
    also where the gate takes the path from).  It is NOT history: nothing lands
    in ``.gitreins/history``, no ``gitreins`` branch commit is made, and a
    re-run overwrites the document, so a duplicate commit can never be claimed.
    Without the flag nothing is written at all, exactly as before.

    Exit codes follow the v1 contract (EVID-001): 0 for a passing result, 1 for
    a non-passing one; a bad invocation is the usage error above (2). With
    ``--json`` stdout holds exactly one evidence document and
    ``judge_evidence(..., ephemeral=True)`` marks it as unpersisted.
    """
    from engine.judge import Judge
    from engine.llm import LLMClient
    from engine.task_manager import Task

    title = (getattr(args, "title", None) or "").strip()
    criteria = [criterion for criterion in (getattr(args, "criteria", None) or [])]
    if not title:
        _judge_usage_error("argument --ephemeral: requires a non-empty --title")
    if not criteria or any(not criterion.strip() for criterion in criteria):
        # A gate with no criteria would evaluate nothing and pass — fail loud
        # instead, like every other zero-work path in this harness.
        _judge_usage_error("argument --ephemeral: requires at least one non-empty --criterion")

    task_id = getattr(args, "id", None) or _ephemeral_task_id(title)
    task = Task(id=task_id, title=title, criteria=criteria)

    if not json_output:
        _check_for_updates()
        if getattr(args, "skip_tier2", False):
            print("Tier 2 skipped (--skip-tier2 flag)")

    workdir = get_workdir()
    llm = LLMClient()
    # CH-MAINT-015: refuse an incoherent lane before anything runs — only
    # when tier-2 will actually run (--skip-tier2 must stay LLM-free).
    if not getattr(args, "skip_tier2", False):
        _validate_judge_lane_or_exit(llm, json_output=json_output)
    config = load_config(workdir)
    judge = Judge(
        llm,
        workdir,
        guard_config=config,
        scope=scope,
        # GR-218: the ephemeral gate grades EXACTLY the scope it was asked for
        # (EVID-002) — an untracked file must stay invisible to a `staged` run —
        # so it opts out of the judge's whole-tree default.
        grade_full_tree=False,
        persist_log=False,
        persist_telemetry=False,
        persist_review_state=False,
    )

    if json_output:
        from engine.evidence import dumps_evidence, judge_evidence

        # Same stdout discipline as the sync path: the evaluator narrates, so
        # its output is captured and the document is the only thing on stdout
        # (a FAIL echoes the narration on stderr).
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured):
            result = judge.evaluate_task(task, skip_tier2=getattr(args, "skip_tier2", False))
        if not result.passed:
            sys.stderr.write(captured.getvalue())
        print(dumps_evidence(judge_evidence(result, task, scope, ephemeral=True)))
    else:
        result = judge.evaluate_task(task, skip_tier2=getattr(args, "skip_tier2", False))
        _print_judge_result(result)
        if not persist_verdict:
            print(
                "Ephemeral run — no task, verdict, branch or stash state was written.",
                file=sys.stderr,
            )

    if persist_verdict:
        _write_merge_gate_verdict(workdir, task, result)

    if not result.passed:
        sys.exit(1)


def _write_merge_gate_verdict(workdir: str, task: Task, result: JudgeResult) -> None:
    """Write the ONE verdict document a judge-gated merge reads (POC-48).

    ``engine.persist.build_verdict_data`` is reused — the same payload the
    durable path persists — so the document carries the worktree/branch/commit
    stamps the gate matches on and the tier-1 ``skipped_steps`` it refuses on;
    ``engine.worktree_manager.write_disk_verdict`` is the same module the gate
    reads the path from, so writer and gate cannot drift.

    Nothing else is written: no ``.gitreins/history`` entry, no ``gitreins``
    branch commit, no task store. The path goes to stderr, never stdout —
    with ``--json`` stdout holds exactly one evidence document.
    """
    from engine.persist import build_verdict_data
    from engine.worktree_manager import write_disk_verdict

    document = build_verdict_data(workdir, task, result)
    path = write_disk_verdict(workdir, document)
    print(f"Merge-gate verdict written: {path}", file=sys.stderr)
    print(
        "Ephemeral run — no task store, verdict history, branch or stash state was "
        "written; the merge-gate document above is the only file written.",
        file=sys.stderr,
    )


def _cmd_judge_async(task_id: str) -> None:
    """Dispatch the evaluation as a detached background job (DF-006).

    The worker is a detached child process that survives this CLI
    exiting; the job record lives in the shared disk store, so it can be
    polled with ``gitreins judge --status <job_id>`` and from the MCP
    server's ``judge.status`` tool.

    Single-flight (GR-GAP-046): if a job for the same (task_id, workdir)
    key is already ``running`` in the shared disk store, it is reused —
    no second worker is spawned, so concurrent dispatches (CLI + MCP, or
    two CLIs) yield ONE running evaluation. The child pid is captured
    BEFORE the job record is first persisted, so there is no window where
    the disk record claims a dead/None pid and a poll would resume a job
    that is about to be owned by a live child.
    """
    import subprocess

    from engine.job_store import (
        WORKER_KIND_PROCESS,
        find_running_job,
        job_log_path,
        make_job,
        new_job_id,
        save_job,
        worker_identity,
    )
    from engine.task_manager import TaskManager

    workdir = get_workdir()
    tm = TaskManager(workdir)
    task = tm.get(task_id)
    if not task:
        print(f"Task not found: {task_id}")
        sys.exit(1)

    # DF-GITREINS-POC-78: refuse to dispatch when no LLM credential is
    # resolvable — same semantics as `task complete` (cmd_task_complete). The
    # old dispatcher spawned a worker that either hung or errored far away
    # from the caller; a dispatch that cannot work should say so up front.
    from engine.llm import LLMClient

    _credential_probe = LLMClient()
    if not _credential_probe.api_key:
        print(
            f"Cannot dispatch async evaluation for '{task_id}': no LLM credential is resolvable.",
            file=sys.stderr,
        )
        print(
            "Configure GITREINS_LLM_API_KEY (or a supported provider API key).",
            file=sys.stderr,
        )
        print(
            "You may also set GITREINS_LLM_BASE_URL and GITREINS_LLM_MODEL.",
            file=sys.stderr,
        )
        sys.exit(1)

    # CH-MAINT-015: refuse dispatch on an incoherent lane up front, instead
    # of spawning a detached child that can only die far from the caller.
    _validate_judge_lane_or_exit(_credential_probe)

    existing = find_running_job(task_id, workdir)
    if existing is not None:
        print(f"Async job already running: {existing['id']}")
        print(f"  task:    {task_id}")
        print(f"  workdir: {workdir}")
        print(f"  poll:    gitreins judge --status {existing['id']}")
        return

    log_path = job_log_path(new_job_id())
    try:
        logf = open(log_path, "ab")
    except OSError as e:
        print(f"Could not open job log {log_path}: {e}")
        sys.exit(1)

    # Spawn the child FIRST: the job record is published with the child's
    # real pid in the same save that creates it (no pid=None window).
    job_id = new_job_id()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "gitreins.cli", "judge", "--run-job", job_id],
            cwd=workdir,
            start_new_session=True,
            stdout=logf,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
    except OSError as e:
        logf.close()
        print(f"Could not start background job: {e}")
        sys.exit(1)

    job = make_job(task_id, workdir)
    job["id"] = job_id
    job["pid"] = proc.pid
    # The child claims the record itself on start; stamp its identity now so
    # the first poll already reads a worker pid + a fresh heartbeat instead of
    # a bare pid (JUDGE-JOB-001).
    job.update(worker_identity(WORKER_KIND_PROCESS, pid=proc.pid))
    save_job(job)
    print(f"Async job dispatched: {job['id']}")
    print(f"  task:    {task_id}")
    print(f"  workdir: {workdir}")
    print(f"  log:     {log_path}")
    print(f"  poll:    gitreins judge --status {job['id']}")


def _cmd_judge_worker(job_id: str) -> None:
    """Internal worker mode: run the evaluation for a disk job record.

    Executed by the detached child spawned from ``judge --async`` (and
    directly by tests). Writes the result back to the job record and
    persists the verdict exactly like a synchronous run.
    """
    from engine.job_store import (
        WORKER_KIND_PROCESS,
        JobHeartbeat,
        load_job,
        save_job,
        worker_identity,
    )
    from engine.task_manager import TaskManager
    from engine.llm import LLMClient
    from engine.judge import Judge, judge_result_to_dict

    job = load_job(job_id)
    if job is None:
        # The dispatcher publishes the record AFTER spawning this child
        # (GR-GAP-046: the record is never visible with a dead/None pid).
        # A fast-starting child can therefore race the parent's save —
        # retry briefly before giving up.
        for _ in range(50):
            time.sleep(0.02)
            job = load_job(job_id)
            if job is not None:
                break
    if job is None:
        print(f"Job not found: {job_id}")
        sys.exit(1)
    if job["status"] != "running":
        print(f"Job {job_id} already {job['status']} — nothing to do")
        sys.exit(0)

    job["pid"] = os.getpid()
    # JUDGE-JOB-001: the record must name the EVALUATION WORKER (this
    # detached `judge --run-job` process), and liveness is the heartbeat it
    # keeps writing — never the pid of whoever dispatched the job.
    job.update(worker_identity(WORKER_KIND_PROCESS))
    save_job(job)
    heartbeat = JobHeartbeat(job_id).start()

    wd = job["workdir"]
    tm = TaskManager(wd)
    task = tm.get(job["task_id"])
    if not task:
        heartbeat.stop()
        job["status"] = "error"
        job["running"] = False
        job["error"] = f"task {job['task_id']} not found in {wd}"
        job["finished_at"] = time.time()
        save_job(job)
        print(job["error"])
        sys.exit(1)

    try:
        llm = LLMClient()
        # CH-MAINT-015: the child validates the lane before any work. A
        # refusal raises JudgeLaneIncoherent, which the generic handler
        # below records as a terminal job error.
        llm.validate_lane()
        config = load_config(wd)
        judge = Judge(llm, wd, guard_config=config)
        result = judge.evaluate_task(task)
        # Last beat lands before the terminal write, so a heartbeat can never
        # resurrect a record that already says complete.
        heartbeat.stop()
        job["result"] = judge_result_to_dict(job["task_id"], wd, result)
        job["status"] = "complete"
        job["running"] = False
        job["finished_at"] = time.time()
        save_job(job)
        # Same verdict persistence as a synchronous run
        _persist_result(wd, task, result)
        _print_judge_result(result)
    except Exception as e:
        heartbeat.stop()
        job["status"] = "error"
        job["running"] = False
        job["error"] = str(e)
        job["finished_at"] = time.time()
        save_job(job)
        print(f"Evaluation failed: {e}", file=sys.stderr)
        sys.exit(1)


def _judge_status_print_header(job: dict[str, Any], status: str) -> None:
    """The status banner: job id, status word, task, workdir, pid, timestamps."""
    print(f"Job:      {job['id']}")
    print(f"Status:   {status}")
    print(f"Task:     {job['task_id']}")
    print(f"Workdir:  {job['workdir']}")
    if job.get("pid"):
        print(f"Pid:      {job['pid']}")
    worker_pid = job.get("worker_pid")
    if worker_pid and worker_pid != job.get("pid"):
        print(f"Worker:   {worker_pid} ({job.get('worker_kind', 'process')})")
    heartbeat = job.get("heartbeat_at")
    if isinstance(heartbeat, (int, float)) and job.get("status") == "running":
        print(f"Heartbeat: {max(0.0, time.time() - float(heartbeat)):.0f}s ago")
    if job.get("started_at"):
        print("Started:  " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job["started_at"])))
    if job.get("finished_at"):
        print("Finished: " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(job["finished_at"])))
    print()


def _judge_status_running(job: dict[str, Any]) -> None:
    """Handle a `running` job record, flipping orphaned workers to error.

    Liveness is the worker's, never the dispatcher's (JUDGE-JOB-001): the
    record is live only while its worker pid is alive and its heartbeat is
    fresh. A dead worker pid, or a heartbeat older than the stale cap, is an
    orphan — nothing will ever write a terminal status for it — so the record
    is reaped (under the per-job resume lease, so concurrent polls race
    safely) and the poll names the death WHY instead of claiming the job is
    still running (QA-GITR-002 kept: exit 3). A record predating worker
    identity keeps the historical still-running behavior.

    Exits: 2 still running, 3 orphan.
    """
    from engine.job_store import reap_stale_job, worker_liveness

    live, why = worker_liveness(job)
    if live:
        print(
            f"Job is still running (pid {job.get('worker_pid') or job.get('pid') or 'unknown'}). Poll again later."
        )
        sys.exit(2)

    current = reap_stale_job(job["id"], reason=why) or job
    if current.get("status") != "error":
        # Another poller holds the lease and may be flipping it; the record
        # could still say running — report it as such.
        print(f"Job is still running (pid {current.get('pid') or 'unknown'}). Poll again later.")
        sys.exit(2)
    print(f"Job worker is GONE: {why}")
    print("No verdict was written for this job — the record is marked error (orphan).")
    print(f"Re-dispatch with: gitreins judge {current.get('task_id')}")
    sys.exit(3)


def _judge_status_result(job: dict[str, Any]) -> None:
    """Print a completed job's verdict details. Exits 0."""
    result = job.get("result") or {}
    print(f"Result:   {'PASS ✓' if result.get('passed') else 'FAIL ✗'}")
    if result.get("tier1_passed") is not None:
        print(f"Tier 1:   {'PASS' if result['tier1_passed'] else 'FAIL'}")
    if result.get("verdict"):
        print(f"Verdict:  {result['verdict']}")
        for item in result.get("items", []):
            mark = "✓" if item.get("status") == "PASS" else "✗"
            print(f"  {mark} {item.get('criterion')}: {item.get('detail')}")
    if result.get("summary"):
        print()
        print(result["summary"])
    sys.exit(0)


def _cmd_judge_status(job_id: str) -> None:
    """Print the status/result of a background job.

    Exit codes: 0 complete, 2 still running, 3 orphan (worker process died
    while the record still said running — the record is flipped to error),
    1 error/not found.
    """
    from engine.job_store import (
        job_log_path,
        load_job,
    )

    job = load_job(job_id)
    if job is None:
        print(f"Job not found: {job_id}")
        sys.exit(1)

    status = job["status"]
    _judge_status_print_header(job, status)

    if status == "running":
        _judge_status_running(job)
    if status == "error":
        print(f"Error: {job.get('error')}")
        log = job_log_path(job_id)
        if os.path.exists(log):
            print(f"Log: {log}")
        sys.exit(1)

    _judge_status_result(job)


def _git_nul_paths(workdir: str, *args: str) -> set[bytes]:
    """Return Git pathnames from a NUL-delimited command result.

    Git's ``-z`` output is deliberately kept as bytes until display time so
    spaces, newlines, and non-UTF-8 filenames cannot corrupt the path set.
    """
    result = subprocess.run(
        ["git", *args],  # noqa: S607 - git resolved via PATH by design
        capture_output=True,
        cwd=workdir,
    )
    if result.returncode != 0:
        detail = (result.stderr or b"").decode(errors="replace").strip()
        raise RuntimeError(detail or f"git {' '.join(args)} failed")
    return {path for path in result.stdout.split(b"\0") if path}


def _snapshot_staged_paths(workdir: str) -> set[bytes]:
    """Snapshot all staged paths, including both sides of renames."""
    return _git_nul_paths(
        workdir,
        "diff",
        "--cached",
        "--name-only",
        "-z",
        "--no-renames",
        "--diff-filter=ACDMRTUXB",
    )


def _working_tree_is_clean(workdir: str) -> bool:
    """True when git status reports no unstaged or untracked changes.

    Used to tell the two nothing-staged cases apart (DF-GITREINS-POC-70):
    a clean tree means there is nothing to commit at all, while a dirty
    tree means the user forgot `git add`.
    """
    result = subprocess.run(
        ["git", "status", "--porcelain"],  # noqa: S607 - git resolved via PATH by design
        capture_output=True,
        cwd=workdir,
    )
    if result.returncode != 0:
        detail = (result.stderr or b"").decode(errors="replace").strip()
        raise RuntimeError(detail or "git status --porcelain failed")
    return not result.stdout.strip()


def _git_head(workdir: str) -> bytes | None:
    """Return HEAD's object ID, or None for a repository with no commits."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 - git resolved via PATH by design
        capture_output=True,
        cwd=workdir,
    )
    if result.returncode != 0:
        return None
    head = result.stdout.strip()
    return head or None


def _commit_paths(workdir: str, commit: bytes) -> set[bytes]:
    """Return every path represented by a commit, without rename detection."""
    return _git_nul_paths(
        workdir,
        "diff-tree",
        "--root",
        "--no-commit-id",
        "--name-only",
        "-z",
        "--no-renames",
        "-r",
        commit.decode("ascii"),
    )


def _display_git_path(path: bytes) -> str:
    """Render a pathname without allowing control characters to hide it."""
    return repr(os.fsdecode(path))


def _commit_refuse_in_progress(workdir: str, args: argparse.Namespace) -> None:
    """POC-66 MCP parity: refuse (or warn about) commits while tasks are in_progress."""
    from engine.task_manager import TaskManager

    in_progress = TaskManager(workdir).list_tasks("in_progress")
    if in_progress and not getattr(args, "allow_in_progress", False):
        ids = ", ".join(t.id for t in in_progress)
        print(
            f"Tasks still in progress: {ids} — commits are blocked while "
            "a task is in_progress because task.complete runs the quality "
            "judge against the committed state. Complete them via "
            "task.complete, or delete them via task.delete, then retry "
            "commit (or pass --allow-in-progress to override).",
            file=sys.stderr,
        )
        sys.exit(1)
    if in_progress:
        ids = ", ".join(t.id for t in in_progress)
        print(
            f"WARNING: committing with {len(in_progress)} task(s) in_progress: "
            f"{ids} (--allow-in-progress)",
            file=sys.stderr,
        )


def _commit_refuse_empty_index(workdir: str) -> None:
    """POC-70: refuse a doomed commit before the guard stage.

    With nothing staged the guard lanes all skip, the green "Tier 1 PASSED"
    banner prints, and `git commit` then fails "nothing to commit" — a
    fresh user reads a green gate, a red exit, and the real cause wedged
    in between. Same early-refusal shape as the POC-66 check above.
    """
    try:
        staged = _snapshot_staged_paths(workdir)
    except RuntimeError as exc:
        print(
            f"COMMIT INTEGRITY CHECK FAILED — cannot inspect the git index: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    if staged:
        return
    if _working_tree_is_clean(workdir):
        print(
            "Nothing to commit: the index is empty and the working tree "
            "is clean. Stage changes with `git add <files>` first, then "
            "retry commit.",
            file=sys.stderr,
        )
    else:
        print(
            "Nothing staged: the index is empty, but the working tree "
            "has unstaged or untracked changes. Stage them with "
            "`git add <files>`, then retry commit.",
            file=sys.stderr,
        )
    sys.exit(1)


def _commit_run_and_verify(workdir: str, message: str, skip_tier2: bool) -> None:
    """Commit, then verify HEAD advanced and carries every staged path."""
    try:
        staged_paths = _snapshot_staged_paths(workdir)
        previous_head = _git_head(workdir)
    except RuntimeError as exc:
        print(f"COMMIT INTEGRITY CHECK FAILED — cannot snapshot Git state: {exc}", file=sys.stderr)
        sys.exit(1)

    if skip_tier2:
        print("Tier 1 PASSED — Tier 2 skipped (--skip-tier2 flag) — committing...")
    else:
        print("Tier 1 PASSED — committing...")
    result = subprocess.run(
        ["git", "commit", "-m", message],  # noqa: S607 - git resolved via PATH by design
        capture_output=True,
        text=True,
        cwd=workdir,
    )
    print(result.stdout + result.stderr)
    if result.returncode != 0:
        sys.exit(result.returncode)

    try:
        new_head = _git_head(workdir)
        committed_paths = _commit_paths(workdir, new_head) if new_head else set()
    except RuntimeError as exc:
        print(f"COMMIT INTEGRITY CHECK FAILED — cannot verify Git state: {exc}", file=sys.stderr)
        sys.exit(1)

    if new_head is None or new_head == previous_head:
        print(
            "COMMIT INTEGRITY CHECK FAILED — git reported success, but HEAD did not advance.",
            file=sys.stderr,
        )
        sys.exit(1)

    missing_paths = sorted(staged_paths - committed_paths)
    if missing_paths:
        print(
            "COMMIT INTEGRITY CHECK FAILED — the new commit omits staged paths:",
            file=sys.stderr,
        )
        for path in missing_paths:
            print(f"  {_display_git_path(path)}", file=sys.stderr)
        sys.exit(1)

    print(
        f"Commit completeness confirmed: {len(staged_paths)} staged path(s) represented in {new_head.decode('ascii')[:12]}."
    )
    for path in sorted(staged_paths):
        print(f"  {_display_git_path(path)}")


def cmd_commit(args: argparse.Namespace) -> None:
    from engine.guard_manager import GuardManager

    # DF-033: resolve the message source ONCE. The parser takes a positional
    # (message_pos) or the `-m/--message` alias (message); both supplied is a
    # conflict, neither is an error naming both forms. args.message is set here
    # so the rest of the handler (and tests building a bare Namespace with
    # message=) keep working unchanged.
    message_pos = getattr(args, "message_pos", None)
    message_opt = getattr(args, "message", None)
    if message_pos is not None and message_opt is not None:
        print(
            "error: commit message given twice — pass either the positional form "
            'gitreins commit "msg" or -m/--message, not both.',
            file=sys.stderr,
        )
        sys.exit(2)
    message = message_opt if message_opt is not None else message_pos
    if message is None:
        print(
            'error: commit takes a message — gitreins commit "msg" '
            '(positional) or gitreins commit -m "msg".',
            file=sys.stderr,
        )
        sys.exit(2)
    args.message = message

    workdir = get_workdir()
    # DF-GITREINS-POC-66: MCP parity for the in-progress door. The MCP commit
    # tool refuses while any task is in_progress (task.complete grades the
    # committed state — README's "MCP commit rule"); the CLI door ran guards
    # and committed silently. Same source of truth, same rationale wording.
    _commit_refuse_in_progress(workdir, args)
    # GR-GAP-051: never commit unguarded — same refusal as `gitreins guard`.
    # Kept AHEAD of the DF-GITREINS-POC-70 staged check: the config-less
    # refusal is a prerequisite, not a guard lane, and GR-GAP-051 pins its
    # message even for a clean repo.
    _require_guard_config(workdir)
    # DF-GITREINS-POC-70: refuse a doomed commit BEFORE the guard stage. See
    # _commit_refuse_empty_index for the rationale.
    _commit_refuse_empty_index(workdir)
    config = load_config(workdir)
    gm = GuardManager(workdir, config=config)
    tier1 = gm.run_all()

    if not tier1.passed:
        print("Tier 1 FAILED — cannot commit:")
        print(tier1.summary)
        sys.exit(1)

    _commit_run_and_verify(workdir, args.message, getattr(args, "skip_tier2", False))


def cmd_commit_audit(args: argparse.Namespace) -> None:
    """Validate a commit message against the staged diff using LLM.

    Reads the message from ``args.message`` or falls back to the git
    commit message file.  Runs the commit_audit pipeline stage and
    exits non-zero if configured to block on bad messages.
    """
    import os
    from engine.pipeline import Pipeline, commit_audit_skip_message, load_pipeline_config
    from engine.llm import LLMClient

    workdir = get_workdir()
    message = args.message or ""

    # Fallback: read from git COMMIT_EDITMSG
    if not message:
        msg_path = os.path.join(workdir, ".git", "COMMIT_EDITMSG")
        if os.path.exists(msg_path):
            with open(msg_path) as f:
                raw = f.read().strip()
            message = "\n".join(
                line for line in raw.split("\n") if not line.startswith("#")
            ).strip()

    if not message:
        print("No commit message to audit.")
        sys.exit(0)

    # Check for gitreins.skip-tier2 trailer before running audit
    from engine.commit_audit import has_skip_tier2_trailer

    if has_skip_tier2_trailer(message):
        print("Commit audit skipped (gitreins.skip-tier2 trailer)")
        sys.exit(0)

    # Load config and run commit_audit stage
    config = load_pipeline_config(workdir)
    llm = LLMClient()
    pipeline = Pipeline(config, workdir, llm=llm)
    # DF-GITREINS-POC-30: name the trigger so the no-matching-stage case below
    # can report it. A stage-less run used to print NOTHING at all (exit 0,
    # stdout and stderr both empty) — the hook looked like a working gate.
    trigger = "commit-msg"

    task: dict[str, Any] = {
        "id": "_commit_msg",
        "title": "Commit message audit",
        "criteria": [],
        "commit_message": message,
    }

    # GR-148: per-invocation review profile / effort overrides. The profile
    # name overrides repo config; effort overrides beat repo config too —
    # the profile default sits beneath both.
    overrides: dict[str, Any] = {}
    profile_override = getattr(args, "review_profile", None)
    effort_flags = getattr(args, "review_effort", None)
    if profile_override:
        overrides["review_profile"] = profile_override
    if effort_flags:
        overrides["review_effort"] = _parse_review_effort_flags(effort_flags)
    if overrides:
        task["commit_audit_overrides"] = overrides

    result = pipeline.run(task, trigger=trigger)

    # Check if audit stage blocked. Stage results are keyed by the configured
    # stage id, so resolve that id from its commit_audit type instead of
    # assuming the conventional id is used.
    audit_stage_id = next(
        (
            stage.get("id", "commit_audit")
            for stage in config.get("pipeline", {}).get("stages", []) or []
            if isinstance(stage, dict)
            and (stage.get("type") == "commit_audit" or stage.get("id") == "commit_audit")
        ),
        "commit_audit",
    )
    audit_stage = result.get("stages", {}).get(audit_stage_id, {})
    if audit_stage and not audit_stage.get("passed", True):
        print("\n" + audit_stage.get("summary", "Commit message rejected."))
        sys.exit(1)

    if audit_stage:
        print(audit_stage.get("summary", "✓ Commit message OK."))
        sys.exit(0)

    # No stage matched this trigger: the audit did NOT run. Say so by name and
    # exit 0 — a skip, not a failure. Silence here is what made a hook that
    # audits nothing indistinguishable from a hook that passed: on a fresh
    # `install` + `init` repo this command printed NOTHING at all.
    print(commit_audit_skip_message(config, trigger, result))
    sys.exit(0)


def cmd_resolve(args: argparse.Namespace) -> None:
    """Resolve a question against the repo's code (JEVRES-002).

    Runs the Jev resolution gate (``engine/resolution.py`` — the pipeline is
    JEVRES-001's, never rebuilt here): trace the question to seed files with
    Hilo, assemble a bundle inside the measured token budget, ask Jev for a
    calibrated probability that the evidence resolves the question, and band
    the answer in code (>=.85 RESOLVED, >=.50 REVIEW, <.50 UNRESOLVED, any
    failure ABSTAIN).

    Human output names the verdict, the probability, what is missing and the
    bundle manifest (file -> provenance, score, bytes); ``--json`` emits the
    full verdict object for scripting. Exit codes come from the verdict
    itself (:attr:`ResolutionVerdict.exit_code`): 0 for RESOLVED/REVIEW, 1
    for UNRESOLVED and for ABSTAIN — a low score and a dead key are both
    non-zero and distinguishable in the JSON (``abstain_reason`` names the
    ABSTAIN cause, e.g. ``no-credentials`` vs ``budget-exhausted``).

    Config (JEVRES-006): this surface runs only when
    ``resolution.enabled.cli: true`` in ``.gitreins/config.yaml`` (default
    false — the gate makes a real third-party egress). Disabled, the command
    abstains with ``surface-disabled`` (exit 1, no Hilo run, no key read, no
    egress) instead of falling through to a hidden execution path. The
    ``resolution:`` block also supplies the model pin, the token ceiling, the
    band thresholds and the egress exclusions; ``--budget`` still overrides
    the ceiling for one call.

    Recorded (DF-GITREINS-POC-36): a run that produced a real band is filed in
    ``.gitreins/history`` — with one ``step: "resolution"`` row in
    ``.gitreins/usage.jsonl`` carrying the tokens the response reported — through
    the shared ``engine.persist.persist_resolution`` helper, so ``gitreins
    report`` and ``gitreins serve`` show this decision. An ABSTAIN writes
    nothing, and so does ``history.enabled: false``.
    """
    from engine.persist import persist_resolution
    from engine.resolution import (
        disclose_named_exclusions,
        resolution_config,
        resolve,
        surface_enabled,
        verdict_json,
    )

    workdir = get_workdir()
    cfg = resolution_config(workdir)
    enabled, reason = surface_enabled("cli", workdir=workdir, defaults=cfg)
    if not enabled:
        from engine.resolution import ResolutionVerdict, VERDICT_ABSTAIN

        verdict = ResolutionVerdict(
            question=args.question,
            verdict=VERDICT_ABSTAIN,
            abstain_reason=reason,
            abstain_detail=(
                f"resolution.enabled.cli is false (or absent) in {workdir}/.gitreins/config.yaml"
            ),
        )
        disclose_named_exclusions(verdict, workdir=workdir, defaults=cfg)
        if args.json:
            print(verdict_json(verdict))
        else:
            _print_resolve_verdict(verdict)
        sys.exit(verdict.exit_code)

    budget = args.budget if args.budget is not None else cfg.resolution_tokens_max
    verdict = resolve(
        args.question,
        workdir=workdir,
        max_tokens=budget,
        model=cfg.resolution_model,
        resolved_at=cfg.resolution_resolved_at,
        review_at=cfg.resolution_review_at,
    )

    disclose_named_exclusions(verdict, workdir=workdir, defaults=cfg)

    # DF-GITREINS-POC-36: file the decision in the same history store the judge
    # writes to, through the SHARED helper (never a CLI-local writer). A real
    # band gets one record + one `resolution` usage line; an ABSTAIN and a
    # `history.enabled: false` checkout write nothing, and a persistence failure
    # is non-fatal — it must never change the verdict this command reports.
    persist_resolution(workdir, verdict, surface="cli")

    if args.json:
        print(verdict_json(verdict))
    else:
        _print_resolve_verdict(verdict)

    sys.exit(verdict.exit_code)


def _print_resolve_verdict(verdict: ResolutionVerdict) -> None:
    """Human-readable rendering of a resolution verdict."""
    print(f"Question: {verdict.question}")
    if verdict.verdict == "ABSTAIN":
        print("Verdict:  ABSTAIN")
        reason = (
            f"{verdict.abstain_reason} — {verdict.abstain_detail}"
            if verdict.abstain_detail
            else (verdict.abstain_reason or "unknown")
        )
        print(f"Reason:   {reason}")
        if verdict.abstain_action:
            print(f"Fix:      {verdict.abstain_action}")
    else:
        probability = f"{verdict.probability:.2f}" if verdict.probability is not None else "n/a"
        print(f"Verdict:  {verdict.verdict}  (probability {probability})")
        missing = verdict.missing_kind or "none"
        print(f"Missing:  {missing}")
    if verdict.named_excluded_paths:
        print("Excluded: " + ", ".join(verdict.named_excluded_paths) + " (egress policy)")
    if verdict.model:
        print(f"Model:    {verdict.model}")
    if verdict.manifest:
        print("Bundle:")
        for entry in verdict.manifest:
            score = f"{entry.score:.2f}" if entry.score is not None else "n/a"
            truncated = " truncated" if entry.truncated else ""
            print(
                f"  {entry.file}  [provenance={entry.provenance}, score={score},"
                f" {entry.bytes}B{truncated}]"
            )


def cmd_preflight(args: argparse.Namespace) -> None:
    """Pre-dispatch premise check (JEVRES-003): resolve, then decide dispatch.

    Spec ``docs/jev-resolution-gate.md`` §4 row 1. Runs the JEVRES-001 gate
    (``engine/resolution.resolve``) and maps the verdict with
    ``engine/preflight.decide`` — never rebuilt here:

        RESOLVED   (>=.85)  ->  skip-dispatch       annotate the row, NO worker
        REVIEW     (>=.50)  ->  dispatch-with-note  carry missing_kind + probability
        UNRESOLVED (<.50)   ->  dispatch
        ABSTAIN    (any)    ->  dispatch            fail OPEN, reason recorded

    Human output names the decision, the band, the probability and
    ``missing_kind``; ``--json`` prints the full machine record (foremen
    consume this one). An ABSTAIN is a VALID dispatch outcome here — the
    opposite doctrine from ``resolve``, which exits non-zero for it — so
    this command exits 0 for every verdict and non-zero only on hard
    usage errors.

    Config (JEVRES-006): gated on ``resolution.enabled.<surface>``, where
    *surface* defaults to ``predispatch`` (which ships false — JEVRES-005 must
    produce its calibration numbers first). The surfaces are switched on
    INDEPENDENTLY, so the enable flag is NOT implied by any other: a repo whose
    config sets only ``enabled.cli: true`` (and therefore answers normally on
    ``gitreins resolve``) still abstains here. ``--surface <name>`` selects the
    flag that gates this run, so such a repo can run the same check on the
    surface it already enabled: ``gitreins preflight --surface cli "<row>"``.
    Disabled, the command returns the fail-open dispatch record with the named
    ``surface-disabled`` abstain reason — whose detail names the surfaces that
    ARE enabled — and exits 0, exactly like any other ABSTAIN on this
    fail-open surface.
    """
    from engine.preflight import preflight
    from engine.resolution import resolution_config

    workdir = get_workdir()
    cfg = resolution_config(workdir)
    surface = args.surface
    record = preflight(
        args.question,
        workdir=workdir,
        surface=surface,
        defaults=cfg,
        model=cfg.resolution_model,
        max_tokens=cfg.resolution_tokens_max,
        resolved_at=cfg.resolution_resolved_at,
        review_at=cfg.resolution_review_at,
    )

    if args.json:
        print(json.dumps(record, indent=2))
    else:
        _print_preflight_record(record, surface=surface)

    sys.exit(0)


def _print_preflight_record(record: dict[str, Any], *, surface: str | None = None) -> None:
    """Human-readable rendering of a preflight dispatch record.

    *surface* is the enable flag that gated the run (``args.surface``); it is
    optional so the renderer keeps working for a bare record. An ABSTAIN also
    prints the gate's own ``abstain_detail`` and the ``abstain_action`` hint —
    the surfaces are switched on independently, so a ``surface-disabled`` record
    has to say WHICH surface never ran and how to reach a working one.
    """
    print(f"Question: {record['question']}")
    if surface:
        print(f"Surface:  {surface}")
    print(f"Decision: {record['decision']}")
    probability = f"{record['probability']:.2f}" if record["probability"] is not None else "n/a"
    print(f"Band:     {record['band']}  (probability {probability})")
    missing = record["missing_kind"] or "none"
    print(f"Missing:  {missing}")
    if record["abstain_reason"]:
        print(f"Abstain:  {record['abstain_reason']}")
        verdict = record.get("verdict")
        detail = verdict.get("abstain_detail") if isinstance(verdict, dict) else None
        if detail:
            print(f"Detail:   {detail}")
        action = verdict.get("abstain_action") if isinstance(verdict, dict) else None
        if action:
            print(f"Fix:      {action}")
    print(f"Reason:   {record['reason']}")
    print("Note:     gate signal only — a skip annotates the row, it is never a merge authority")


def cmd_security_scan(args: argparse.Namespace) -> None:
    """Run the Antares CVE localization scanner (GR-117f).

    Default target: staged Python files (``git diff --cached``). With
    ``--directory DIR`` the scanner recurses into DIR instead. Output
    is human-readable by default; ``--output json`` emits a
    machine-readable report. ``--force-ml`` requires the optional
    ``huggingface_hub``/``transformers`` stack — if either is missing
    the command exits non-zero instead of falling back to the
    keyword heuristic.

    Exit codes:
        0  — clean (no findings)
        1  — one or more findings produced
        2  — forced ML mode but dependencies missing

    Without ``--force-ml`` the scan runs the keyword heuristic (or ML
    inference that fell back to it); such runs print an explicit mode
    line — they are a 7-keyword fallback, not a full ML scan
    (DF-GITREINS-POC-59).

    REVIEW-GITREINS-021: the exit codes do NOT distinguish the mode, so exit 0
    in heuristic mode means "no keyword matched", not "no vulnerabilities".
    The mode is rendered on the result line (text) and on stderr (json, keeping
    stdout a bare list); use ``--force-ml`` when the exit code itself must gate.
    """
    import json as _json

    workdir = get_workdir()
    config = load_config(workdir)
    security_cfg = (config or {}).get("defaults", {}).get("security_scan", {}) or {}

    force_ml = bool(getattr(args, "force_ml", False))
    output_fmt = getattr(args, "output", "text") or "text"
    directory = getattr(args, "directory", None)

    try:
        from engine.antares import HEURISTIC_DISCLOSURE, AntaresScanner
    except ImportError as exc:
        print(f"Antares scanner unavailable: {exc}", file=sys.stderr)
        if force_ml:
            sys.exit(2)
        sys.exit(1)

    model_map = {
        "antares-1b": "fdtn-ai/antares-1b",
        "antares-350m": "fdtn-ai/antares-350m",
    }
    model_id = model_map.get(security_cfg.get("model", "antares-1b"), "fdtn-ai/antares-1b")

    _security_check_ml_deps_if_forced(force_ml)

    scanner = AntaresScanner(workdir, model_id=model_id, use_ml=force_ml)
    if force_ml:
        try:
            if scanner._ensure_model() is None:
                raise RuntimeError(f"Antares model unavailable: {model_id}")
        except (ImportError, RuntimeError, OSError, ValueError) as exc:
            print(f"Antares ML model unavailable: {exc}", file=sys.stderr)
            sys.exit(2)

    try:
        if directory:
            findings = scanner.scan_directory(directory)
        else:
            findings = scanner.scan_staged_files()
    except ImportError as exc:
        # Raised by the scanner when force_ml=True and the ML stack
        # couldn't be reached. Already covered above, but stay safe
        # in case the failure happens after pre-flight.
        print(f"Antares ML dependencies missing: {exc}", file=sys.stderr)
        if force_ml:
            sys.exit(2)
        findings = []
    except Exception as exc:  # noqa: BLE001
        logger = logging.getLogger("gitreins")
        logger.warning("Antares scan failed: %s", exc)
        print(f"Antares scan failed: {exc}", file=sys.stderr)
        sys.exit(1)

    if output_fmt == "json":
        _security_render_json(_json, findings, scanner, HEURISTIC_DISCLOSURE)
    else:
        _security_render_text(HEURISTIC_DISCLOSURE, findings, scanner, directory)

    sys.exit(1 if findings else 0)


def _security_check_ml_deps_if_forced(force_ml: bool) -> None:
    """When ML is required, both download and inference deps must be present.

    We check huggingface_hub (for the snapshot) and transformers (for
    inference). The scanner itself enforces this contract; here we just
    pre-flight a friendlier error.
    """
    if not force_ml:
        return
    for mod_name, install_hint in (
        ("huggingface_hub", "pip install huggingface_hub"),
        ("transformers", "pip install transformers"),
    ):
        try:
            __import__(mod_name)
        except ImportError as exc:
            print(
                f"Antares ML mode requires {mod_name}: {exc}\nInstall with: {install_hint}",
                file=sys.stderr,
            )
            sys.exit(2)


def _security_render_json(
    _json: ModuleType,
    findings: list[AntaresFinding],
    scanner: AntaresScanner,
    heuristic_disclosure: str,
) -> None:
    """JSON output: stdout stays the bare list; the mode line goes to stderr."""
    payload = [
        f.to_dict()
        if hasattr(f, "to_dict")
        else {
            "file": getattr(f, "file", ""),
            "line": getattr(f, "line", 0),
            "cve_id": getattr(f, "cve_id", ""),
            "confidence": getattr(f, "confidence", 0.0),
            "description": getattr(f, "description", ""),
        }
        for f in findings
    ]
    print(_json.dumps(payload, indent=2))
    if scanner.used_heuristic:
        # REVIEW-GITREINS-021: stdout stays exactly the documented list, so
        # the mode goes to stderr. A gate that consumes only the exit code
        # (or only the JSON) otherwise cannot tell a keyword-fallback run
        # from a real scan — and an empty list reads as "clean" either way.
        print(f"Antares: {heuristic_disclosure}", file=sys.stderr)


def _security_render_text(
    heuristic_disclosure: str,
    findings: list[AntaresFinding],
    scanner: AntaresScanner,
    directory: str | None,
) -> None:
    """Text output with the heuristic-mode disclosure on the result line."""
    target = directory or "staged files"
    # DF-GITREINS-POC-59: a keyword-heuristic run is a 7-keyword grep,
    # not a full scan — disclose the mode on both the clean and the
    # findings summary line (finding lines already carry
    # CVE-SIMULATED conf=0.00). ML-mode output stays unchanged.
    # REVIEW-GITREINS-021: the disclosure now rides ON the result line.
    # As a separate line above it, the reader (or a log-scraping gate)
    # takes "clean" and "NOT a full scan" as two unrelated facts, which is
    # how a heuristic run gets mistaken for a graded one.
    mode_suffix = f" [{heuristic_disclosure}]" if scanner.used_heuristic else ""
    if not findings:
        print(f"Antares: clean — no findings in {target}{mode_suffix}")
    else:
        print(f"Antares: {len(findings)} potential finding(s) in {target}{mode_suffix}:")
        for f in findings:
            print(f"  • {f.file}:{f.line} [{f.cve_id} conf={f.confidence:.2f}] {f.description}")


# ── setup-tools static tables (DF-GITREINS-POC-69) ──────────────────────

# Tracked static-analysis tools per language token (engine.lang_detect
# tokens; SQL is selected separately via has_sql_sources). The old command
# keyed a primary-type-only map (`lang["type"]`) under a header that printed
# `lang["name"]` (every detected language) — a Python + C + SQL repo was
# promised C/SQL coverage the list never delivered. Keying per detected
# token keeps the header and the list consistent by construction.
_SETUP_TOOLS_LANG_TOOLS = {
    "go": ["staticcheck"],
    "python": ["mypy", "pyright"],
    "js": ["eslint"],
    "ruby": ["sorbet"],
    "php": ["phpstan"],
    "rust": ["clippy"],
    "c": ["cppcheck"],
    "cpp": ["cppcheck"],
}

# Install routes for the missing-tool lines. PEP 668 (externally-managed
# environment) makes a bare `pip install <tool>` fail on stock Debian/Ubuntu
# (filed three times as POC-64 for the product), so Python tools route
# through pipx/uv-tool with the alternative named per tool. Kept LOCAL to
# setup-tools: the shared engine/_TOOL_INSTALL_GUIDE also feeds `init`'s
# stderr hints and the guard's missing-tool warnings, and this change must
# not touch their graded output.
_SETUP_TOOLS_INSTALL_GUIDE = {
    "mypy": "pipx install mypy  (or: uv tool install mypy)",
    "pyright": "npm install -g pyright  (or: pipx install pyright)",
    "sorbet": "gem install sorbet && srb init",
    "sqlfluff": "pipx install sqlfluff  (or: uv tool install sqlfluff)",
    "phpstan": "composer require --dev phpstan/phpstan",
    "cppcheck": "sudo apt install cppcheck  (or: brew install cppcheck)",
    "staticcheck": "go install honnef.co/go/tools/cmd/staticcheck@latest  (add ~/go/bin to PATH)",
    "clippy": "rustup component add clippy",
    "eslint": "npm install -g eslint  (or: npx eslint --init)",
}


def _setup_tools_language_list(workdir: str, lang: dict[str, Any]) -> list[str]:
    """Detected language tokens, deduplicated, with SQL appended when present."""
    from engine.lang_detect import detect_languages

    langs: list[str] = []
    for token in detect_languages(workdir):
        if token not in langs:
            langs.append(token)
    if lang["has_sql"] and "sql" not in langs:
        langs.append("sql")
    return langs


def _setup_tools_print_group(
    tools: list[str], find_tool: Callable[[str], str | None]
) -> tuple[int, int]:
    """Print found/missing lines for one language's tracked tools; returns counts."""
    found = 0
    missing = 0
    for tool in tools:
        path = find_tool(tool)
        if path:
            found += 1
            display = path.split("/")[-1] if "/" in path else path
            print(f"  {tool:<12} ✓ found  ({display})")
        else:
            missing += 1
            install = _SETUP_TOOLS_INSTALL_GUIDE.get(
                tool,
                f"Install {tool} from your package manager",
            )
            print(f"  {tool:<12} ✗ not installed — install: {install}")
    return found, missing


def cmd_setup_tools(_args: argparse.Namespace) -> None:
    """Show available static analysis tools and install instructions for missing ones."""
    from engine.static_analysis import find_tool

    workdir = get_workdir()
    lang = _detect_language(workdir)

    def _tracked_for(token: str) -> list[str]:
        if token == "sql":
            return ["sqlfluff"]
        return _SETUP_TOOLS_LANG_TOOLS.get(token, [])

    def _display(token: str) -> str:
        # _LANG_INFO covers every signature language (token -> (flag, display,
        # type_token)); SQL is selected by has_sql_sources, not the table.
        if token == "sql":
            return "SQL"
        return _LANG_INFO.get(token, ("", token.title(), token))[1]

    langs = _setup_tools_language_list(workdir, lang)
    groups = [(token, _tracked_for(token)) for token in langs if _tracked_for(token)]
    untracked = [_display(token) for token in langs if not _tracked_for(token)]

    if not groups:
        print(f"No static analysis tools are tracked for {lang['name']}.")
        return

    # The header names exactly the languages whose tools are listed below —
    # a detected language with no tracked tool is disclosed separately
    # instead of being folded into the header.
    print(f"Static Analysis Tools for {' + '.join(_display(token) for token, _ in groups)}:")
    found = 0
    missing = 0
    for _, tools in groups:
        group_found, group_missing = _setup_tools_print_group(tools, find_tool)
        found += group_found
        missing += group_missing
    if untracked:
        print()
        print(f"No tracked static analysis tools for: {' + '.join(untracked)}")

    print()
    print(f"{found} tools available, {missing} missing.")


def cmd_mcp_server(_args: argparse.Namespace) -> None:
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from gitreins_mcp.server import GitReinsMCPServer

    server = GitReinsMCPServer(get_workdir())
    server.run_stdio()


def _add_basic_parsers(parser: argparse.ArgumentParser, sub: _SubParsers) -> None:
    """install / push-check / init / doctor subcommands."""
    # install
    sub.add_parser("install", help="Install GitReins hooks and config in the current repo")
    push_check = sub.add_parser("push-check", help="Scan outgoing commit content for secrets")
    push_check.add_argument("local_sha")
    push_check.add_argument("remote_sha")

    # quality-ensure — the pre-push surface for the repo-owned quality producer (PERF-1)
    sub.add_parser(
        "quality-ensure",
        help="Run the repo's quality producer to completion and enforce block-mode (pre-push)",
    )

    # init
    init_p = sub.add_parser("init", help="Smart init — detect language, size, optimal config")
    init_p.add_argument("--reset", action="store_true", help="Reset config to smart defaults")

    # GR-159: one guided path from bare clone to a working guard
    setup_p = sub.add_parser(
        "setup", help="Guided setup: smart config, hooks, then a health check that decides done"
    )
    setup_p.add_argument("--json", action="store_true", help="Machine-readable summary")
    setup_p.add_argument(
        "--with-tools", action="store_true", help="Also report missing static-analysis tools"
    )

    # GR-161 lifecycle: disable (disarm, keep state) / enable (re-arm) / uninstall
    sub.add_parser("disable", help="Disarm the hooks without removing config or history")
    sub.add_parser("enable", help="Re-arm the hooks after `gitreins disable`")
    uninstall_p = sub.add_parser(
        "uninstall", help="Remove the hooks and config GitReins installed (dry-run by default)"
    )
    uninstall_p.add_argument(
        "--apply", action="store_true", help="Execute the removals instead of printing them"
    )
    uninstall_p.add_argument(
        "--purge",
        action="store_true",
        help="Also delete .gitreins/ (config, history, backups) — the only way history is removed",
    )
    config_p = sub.add_parser(
        "config-validate",
        help="Check .gitreins/config.yaml for unknown keys, wrong types and bad values",
    )
    config_p.add_argument("--json", action="store_true", help="Machine-readable output")
    config_p.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 on type/enum violations (unknown keys stay warnings)",
    )

    # doctor — .gitleaks.toml config check/migration (DF-GITREINS-POC-54)
    doctor_p = sub.add_parser(
        "doctor",
        help="Validate .gitleaks.toml (and migrate pre-DF-001 glob allowlist entries)",
    )
    doctor_p.add_argument(
        "--fix",
        action="store_true",
        help="Rewrite invalid [allowlist] paths entries in place (default: dry-run report)",
    )
    doctor_p.add_argument(
        "--config",
        default=None,
        help="Path to the .gitleaks.toml to check (default: <repo>/.gitleaks.toml)",
    )
    doctor_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the health checks as JSON and exit (GR-162)",
    )
    doctor_p.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail on wiring findings or tracked source files missing from the resolution index "
            "(GR-226)"
        ),
    )

    fingerprint_p = sub.add_parser(
        "fingerprint",
        help="Hash the final Git-visible workspace content without mutating the repo",
    )
    fingerprint_p.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit {digest, dirty_count, state} JSON",
    )


def _add_task_parser(sub: _SubParsers) -> _SubParsers:
    """`task` subcommand tree. Returns the task _SubParsersAction."""
    task_p = sub.add_parser("task", help="Task management")
    task_sub = task_p.add_subparsers(dest="subcommand")

    create_p = task_sub.add_parser(
        "create",
        help="Create a task (each criterion must carry a FAILIF: and a PROOF: section)",
    )
    create_p.add_argument("id")
    create_p.add_argument("title")
    create_p.add_argument("criteria", nargs="*")
    create_p.add_argument(
        "--depends-on",
        action="append",
        default=[],
        help="Task ID that must complete first (repeatable)",
    )
    create_p.add_argument(
        "--allow-thin",
        action="store_true",
        help=(
            "Create the task even when a criterion is missing its failure condition "
            "(FAILIF:) or proof (PROOF:); downgrades the refusal to a warning for "
            "this call"
        ),
    )

    start_p = task_sub.add_parser("start", help="Start a task")
    start_p.add_argument("id")

    get_p = task_sub.add_parser("get", help="Show one task in full (criteria, depends-on)")
    get_p.add_argument("id")

    complete_p = task_sub.add_parser(
        "complete",
        help="Complete and evaluate a task",
        description="Complete a task and run Tier 1 plus the Tier 2 LLM evaluator.",
        epilog=(
            "Tier 2 requires GITREINS_LLM_API_KEY (or a supported provider key); "
            "configure GITREINS_LLM_BASE_URL and GITREINS_LLM_MODEL as needed. "
            "Use --skip-tier2 for an explicit Tier 1-only evaluation."
        ),
    )
    complete_p.add_argument("id")
    complete_p.add_argument(
        "--scan-root",
        help="Source project directory to scan; task/config state remains at the Git control root",
    )
    complete_p.add_argument("--force", "-f", action="store_true", help="Skip dependency checks")
    complete_p.add_argument(
        "--skip-tier2", action="store_true", help="Skip Tier 2 LLM evaluation; Tier 1 guards only"
    )

    list_p = task_sub.add_parser("list", help="List tasks")
    list_p.add_argument("--status", choices=["pending", "in_progress", "complete"])

    delete_p = task_sub.add_parser("delete", help="Delete a task")
    delete_p.add_argument("id")
    return task_sub


def _add_review_parser(sub: _SubParsers) -> None:
    review_p = sub.add_parser("review", help="Manage persistent review findings")
    review_sub = review_p.add_subparsers(dest="review_command")
    dismiss_p = review_sub.add_parser("dismiss", help="Dismiss a finding by fingerprint")
    dismiss_p.add_argument("fingerprint")
    dismiss_p.add_argument("--reviewer", required=True)
    dismiss_p.add_argument("--reason", default="")
    pr_p = review_sub.add_parser(
        "pr",
        help="Review a GitHub pull request with inline anchored comments",
        description=(
            "Review a GitHub pull request using the repo's own review machinery: "
            "the PR diff feeds the diff-based second-pass reviewer; findings post "
            "as ONE COMMENT review with inline file:line comments. Incremental by "
            "default — an unchanged head is skipped when "
            "trigger.review_new_pushes is enabled (the default). Requires the gh "
            "CLI logged in (`gh auth status`)."
        ),
    )
    pr_p.add_argument("pr", help="PR number or full pull-request URL")
    pr_p.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Print the exact review payload as JSON and post nothing (state is still persisted)",
    )
    pr_p.add_argument(
        "--force",
        action="store_true",
        help="Review even when the head is unchanged (overrides review_new_pushes)",
    )


def _add_worktree_parser(sub: _SubParsers) -> None:
    """`worktree` subcommand tree (diagnostics + lifecycle)."""
    worktree_p = sub.add_parser(
        "worktree", help="Git worktree diagnostics and task worktree lifecycle"
    )
    worktree_sub = worktree_p.add_subparsers(dest="subcommand")
    worktree_sub.add_parser("doctor", help="Validate the shared canonical board resolution")

    worktree_sub.add_parser(
        "list", help="List registered task worktrees (task, branch, state, phase, age, cap)"
    )

    worktree_fleet_p = worktree_sub.add_parser(
        "fleet",
        help="Run explicit task lanes concurrently in isolated worktrees",
    )
    worktree_fleet_p.add_argument("manifest", help="JSON/YAML manifest containing a lanes list")
    worktree_fleet_p.add_argument(
        "--max-concurrent-worktrees",
        type=int,
        default=None,
        help="Override configured fleet cap for this run (positive integer)",
    )
    worktree_fleet_p.add_argument("--tick", default=None, help="Optional tick/job id")
    worktree_fleet_p.add_argument(
        "--merge", action="store_true", help="Apply successful lanes serially after execution"
    )
    worktree_fleet_p.add_argument(
        "--force-merge", action="store_true", help="Bypass verdict gates when used with --merge"
    )
    worktree_fleet_p.add_argument(
        "--actor", default=None, help="Identity required by --force-merge"
    )

    worktree_fresh_p = worktree_sub.add_parser(
        "fresh", help="Run one shell command in a fresh detached worktree"
    )
    worktree_fresh_p.add_argument("--cmd", required=True, help="Shell command executed with sh -c")
    worktree_fresh_p.add_argument(
        "--json", dest="json_path", help="Write evidence JSON to this path"
    )
    worktree_fresh_p.add_argument("--keep", action="store_true", help="Retain the disposable tree")
    worktree_fresh_p.add_argument("--timeout", type=float, help="Command timeout in seconds")

    worktree_repro_p = worktree_sub.add_parser(
        "repro", help="Run a command repeatedly in fresh detached worktrees"
    )
    worktree_repro_p.add_argument("--cmd", required=True, help="Shell command executed with sh -c")
    worktree_repro_p.add_argument("-k", type=int, required=True, help="Number of repetitions")
    worktree_repro_p.add_argument(
        "--concurrency", type=int, help="Maximum concurrent runs (default: configured cap)"
    )
    worktree_repro_p.add_argument("--timeout", type=float, help="Per-run timeout in seconds")
    worktree_repro_p.add_argument(
        "--keep-failures", action="store_true", help="Retain failed trees"
    )
    worktree_repro_p.add_argument(
        "--json", dest="json_path", help="Write evidence JSON to this path"
    )

    worktree_dogfood_p = worktree_sub.add_parser(
        "dogfood", help="Exercise init, task, guard, and judge in a throwaway tree"
    )
    worktree_dogfood_p.add_argument(
        "--keep", action="store_true", help="Retain the disposable tree"
    )
    worktree_dogfood_p.add_argument(
        "--skip-judge", action="store_true", help="Skip Tier 2 deterministically"
    )
    worktree_dogfood_p.add_argument("--test-command", help="Override the guard test command")
    worktree_dogfood_p.add_argument("--timeout", type=float, help="Per-step timeout in seconds")
    worktree_dogfood_p.add_argument(
        "--json", dest="json_path", help="Write evidence JSON to this path"
    )

    worktree_clean_p = worktree_sub.add_parser(
        "clean",
        help="Reap merged worktrees immediately; stale/orphan only with confirmation",
    )
    worktree_clean_p.add_argument(
        "--confirm-stale-orphan",
        dest="confirm_stale_orphan",
        action="store_true",
        help=(
            "Also remove stale (>24h without heartbeat) and orphan trees. "
            "Without this flag they are reported and kept."
        ),
    )

    worktree_merge_p = worktree_sub.add_parser(
        "merge",
        help="Judge-gated fast-forward merge of a task worktree into canonical main",
    )
    worktree_merge_p.add_argument("id", help="Task id whose registered worktree should be merged")
    worktree_merge_p.add_argument(
        "--force",
        action="store_true",
        help="Bypass only the verdict gate; all Git safety checks still apply",
    )
    worktree_merge_p.add_argument(
        "--actor",
        help="Required identity recorded when --force bypasses the verdict gate",
    )
    worktree_merge_p.add_argument(
        "--reason",
        default="explicit judge-gate override",
        help="Reason recorded for a --force override",
    )


def _add_task_worktree_parser(task_sub: _SubParsers) -> None:
    """`task worktree` — create (or reuse) a task's isolated worktree."""
    task_wt_p = task_sub.add_parser(
        "worktree",
        help="Create (or idempotently reuse) a task's isolated worktree",
    )
    task_wt_p.add_argument("id", help="Task id — also names the branch and worktree directory")
    task_wt_p.add_argument(
        "--tick",
        dest="tick",
        default=None,
        help="Optional tick/job id to record in the registry entry",
    )


def _add_guard_parser(sub: _SubParsers) -> None:
    """`guard` subcommand."""
    guard_p = sub.add_parser("guard", help="Run Tier 1 guards")
    guard_p.add_argument(
        "--dead-code",
        action="store_true",
        help="Enable Python dead-code detection (overrides config)",
    )
    guard_p.add_argument(
        "--staged-only",
        dest="staged_only",
        action="store_true",
        help=(
            "Run tests in diff mode — only packages with staged changes "
            "(overrides config guards.test_mode)"
        ),
    )
    guard_p.add_argument(
        "--full",
        dest="full",
        action="store_true",
        help=(
            "Run the full test suite (overrides config guards.test_mode). "
            "Grades the whole tree even with an empty index: the tests lane "
            "runs and lint covers tracked+untracked Python files instead of "
            "skipping. Without either flag, guards.test_mode picks the test "
            "mode and the graded scope stays the Git index — an empty index "
            "yields the 'no staged files' skip (unless guards.test_on_clean "
            "is set)."
        ),
    )
    guard_p.add_argument(
        "--scope",
        choices=["staged", "working-tree", "tree"],
        default="staged",
        help=(
            "File scope to grade: 'staged' (default) is the Git index; "
            "'working-tree' adds unstaged and non-ignored untracked files; "
            "'tree' grades every tracked file, including unchanged files "
            "and excluding untracked files. Scopes use read-only git commands "
            "(the index is never touched). Selects WHICH files are graded — "
            "--full/--staged-only still select which tests run over them."
        ),
    )
    guard_p.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help=(
            "Emit one bounded, redacted GitReins evidence v1 JSON document on "
            "stdout (schemas/evidence-v1.schema.json) instead of the human "
            "summary. Exit 0 pass, 1 non-pass."
        ),
    )
    guard_p.add_argument(
        "--quality-async",
        dest="quality_async",
        action="store_true",
        help=(
            "Run the repo-owned quality producer in the background instead of "
            "waiting for it (the pre-commit hook passes this so a slow "
            "measurement never delays a commit; fresh numbers are produced "
            "before push by `gitreins quality-ensure`)."
        ),
    )


def _add_judge_parser(sub: _SubParsers) -> None:
    """`judge` subcommand (all its modes and flags)."""
    judge_p = sub.add_parser(
        "judge",
        help="Evaluate a task",
        description=(
            "Evaluate a task: Tier 1 guards, then the Tier 2 LLM judge. With "
            "--ephemeral the criteria are supplied inline and NOTHING is "
            "persisted — no task entry, no verdict history, no branch or stash."
        ),
    )
    judge_p.add_argument(
        "--explain", action="store_true", help="Preview configuration without running the judge"
    )
    judge_p.add_argument("--base", default="origin/main", help="Protected base ref for --explain")
    judge_p.add_argument("--head", default="HEAD", help="Head ref for --explain")
    # Optional ONLY so `judge --ephemeral --title ...` can name a task that
    # exists nowhere (EVID-003); cmd_judge enforces the requirement for every
    # other mode with argparse's own usage error and exit code 2.
    judge_p.add_argument(
        "id",
        nargs="?",
        default=None,
        help=(
            "Task ID (or job ID with --status). Optional with --ephemeral, "
            "where the task exists only for this invocation"
        ),
    )
    judge_p.add_argument(
        "--ephemeral",
        action="store_true",
        help=(
            "Evaluate inline --title/--criterion values and persist nothing: "
            "no tasks.yaml entry, no verdict, no branch, no stash (EVID-003)"
        ),
    )
    judge_p.add_argument(
        "--title",
        default=None,
        help="Ephemeral task title (required with --ephemeral)",
    )
    judge_p.add_argument(
        "--criterion",
        dest="criteria",
        action="append",
        default=None,
        metavar="TEXT",
        help="Ephemeral criterion — repeat once per criterion (required with --ephemeral)",
    )
    judge_p.add_argument(
        "--persist-verdict",
        dest="persist_verdict",
        action="store_true",
        help=(
            "With --ephemeral: also write the verdict document "
            ".gitreins/verdicts/verdict.json in the graded tree, so a "
            "judge-gated `worktree merge` can find it (still no history entry, "
            "no task store, no branch)"
        ),
    )
    judge_p.add_argument(
        "--skip-tier2", action="store_true", help="Skip Tier 2 LLM evaluation; Tier 1 guards only"
    )
    judge_p.add_argument(
        "--scope",
        choices=["staged", "working-tree"],
        default="staged",
        help=("Change set the Tier 1 guards grade (same semantics as `gitreins guard --scope`)"),
    )
    judge_p.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help=(
            "Emit one bounded, redacted GitReins evidence v1 JSON document on "
            "stdout (schemas/evidence-v1.schema.json) instead of the human "
            "summary. Exit 0 pass, 1 non-pass."
        ),
    )
    judge_p.add_argument(
        "--async",
        dest="async_dispatch",
        action="store_true",
        help="Dispatch the evaluation as a detached background job (survives this CLI exiting); poll with `gitreins judge --status <job_id>`",
    )
    judge_p.add_argument(
        "--status",
        action="store_true",
        help="Show the status/result of a background job (id = job id, not task id)",
    )
    judge_p.add_argument(
        "--run-job",
        dest="run_job",
        action="store_true",
        help=argparse.SUPPRESS,
    )


def _add_commit_parsers(sub: _SubParsers) -> None:
    """`commit` and `commit-audit` subcommands (incl. GR-148 review overrides)."""
    commit_p = sub.add_parser("commit", help="Commit with guard checks")
    # DF-033: git instinct types `-m 'msg'`; accept it as an alias alongside the
    # positional form. The positional keeps its own dest (message_pos) and
    # cmd_commit resolves the two — see cmd_commit for the conflict rule.
    commit_p.add_argument(
        "message_pos", nargs="?", default=None, help='Commit message, e.g. gitreins commit "msg"'
    )
    commit_p.add_argument(
        "-m",
        "--message",
        dest="message",
        default=None,
        help='Commit message alias for the positional form, e.g. gitreins commit -m "msg"',
    )
    commit_p.add_argument(
        "--skip-tier2", action="store_true", help="Skip any Tier 2 processing; Tier 1 guards only"
    )
    commit_p.add_argument(
        "--allow-in-progress",
        action="store_true",
        help="Allow committing while tasks are in_progress (prints a warning)",
    )

    # commit-audit
    audit_p = sub.add_parser(
        "commit-audit", help="Validate commit message against staged diff (commit-msg hook)"
    )
    audit_p.add_argument(
        "message", nargs="?", help="Commit message (reads from COMMIT_EDITMSG if omitted)"
    )
    # GR-148: selectable review profile + effort override.
    audit_p.add_argument(
        "--review-profile",
        choices=["quick", "standard", "deep"],
        default=None,
        help="Review policy preset: quick (single-pass triage), standard (default), deep (multi-pass with estimates + remediation brief). Overrides repo config.",
    )
    audit_p.add_argument(
        "--review-effort",
        action="append",
        default=None,
        metavar="KEY=VALUE",
        help="Per-invocation effort override, repeatable (e.g. --review-effort max_llm_calls=4 --review-effort time_budget_s=240). Takes precedence over repo config, which takes precedence over the profile default.",
    )


def _add_resolve_parsers(sub: _SubParsers) -> None:
    """`resolve` (JEVRES-002) and `preflight` (JEVRES-003) subcommands."""
    resolve_p = sub.add_parser(
        "resolve",
        help="Resolve a question against the repo's code (Jev resolution gate)",
        description=(
            "Trace the question to seed files with Hilo, assemble a bundle inside a"
            " measured token budget, and ask Jev for a calibrated probability that"
            " the evidence resolves the question. Bands in code: RESOLVED (>=.85),"
            " REVIEW (>=.50), UNRESOLVED (<.50); any failure (no key, transport,"
            " exhausted budget) is an ABSTAIN — fail closed."
        ),
        epilog=(
            "Exit codes: 0 for RESOLVED/REVIEW, 1 for UNRESOLVED and for ABSTAIN."
            " With --json the verdict object distinguishes an UNRESOLVED (low"
            " score) from an ABSTAIN (named abstain_reason: no-credentials,"
            " all-credentials-rejected, transport-error, budget-exhausted, ...)."
            " Requires an OpenRouter key (GITREINS_OPENROUTER_KEY) for the Jev call."
        ),
    )
    resolve_p.add_argument("question", help="The question to resolve against the repo")
    resolve_p.add_argument(
        "--budget",
        type=int,
        default=None,
        help="Max bundle tokens (default: the engine's measured 28,000-token ceiling)",
    )
    resolve_p.add_argument(
        "--json",
        dest="json",
        action="store_true",
        help="Emit the full verdict object as JSON for scripting",
    )

    # preflight (JEVRES-003) — the pre-dispatch premise check's CLI surface
    # DF-GITREINS-POC-81: the enable flags are PER SURFACE and independent, so
    # this command must be able to name which one gates it (see --surface).
    from engine.resolution import RESOLUTION_SURFACES

    preflight_p = sub.add_parser(
        "preflight",
        help="Pre-dispatch premise check: resolve a row, get a dispatch decision",
        description=(
            "Resolve the row's premise against the repo's code (the Jev"
            " resolution gate) and map the verdict onto a dispatch decision:"
            " RESOLVED (>=.85) -> skip-dispatch (annotate the row, no worker),"
            " REVIEW (>=.50) -> dispatch-with-note (carry missing_kind +"
            " probability into the brief), UNRESOLVED (<.50) -> dispatch."
            " Any failure is an ABSTAIN and FAILS OPEN — it dispatches with the"
            " abstain_reason recorded, because this signal may skip a dispatch"
            " and must never be the reason work silently stops."
            " This check runs only on an ENABLED resolution surface, and the"
            " surfaces are enabled one by one in .gitreins/config.yaml:"
            " setting resolution.enabled.cli (so `gitreins resolve` works) does"
            " NOT enable resolution.enabled.predispatch, the default here — use"
            " --surface to run the check on a surface this repo has enabled."
        ),
        epilog=(
            "Exit codes: 0 for every verdict including an ABSTAIN (a valid"
            " dispatch outcome — read the record); non-zero only for hard"
            " usage errors. With --json the full machine record is printed"
            " (band, probability, missing_kind, decision, reason,"
            " abstain_reason, verdict) for a foreman to consume — `verdict`"
            " is the OBJECT `resolve --json` prints, not an escaped string."
            " A surface-disabled run is an ABSTAIN whose verdict.abstain_detail"
            " names the surface that never ran and which surfaces ARE enabled;"
            ' `gitreins preflight --surface cli "<row>"` re-runs the same check'
            " on the cli surface's enable flag."
        ),
    )
    preflight_p.add_argument(
        "question",
        help="The row's premise to resolve against the repo (quoted)",
    )
    preflight_p.add_argument(
        "--surface",
        choices=list(RESOLUTION_SURFACES),
        default="predispatch",
        help=(
            "The resolution surface whose enable flag"
            " (resolution.enabled.<surface>) gates this run — default:"
            " predispatch. Every surface is enabled independently, so a repo"
            " that enables only `cli` for `gitreins resolve` still abstains on"
            " the default: pass --surface cli to run the check on the surface"
            " that repo already enabled."
        ),
    )
    preflight_p.add_argument(
        "--json",
        dest="json",
        action="store_true",
        help="Emit the full machine record as JSON (foremen consume this)",
    )


def _add_mcp_security_parsers(sub: _SubParsers) -> None:
    """`mcp-server`, `security-scan`, and `setup-tools` subcommands."""
    # mcp-server
    sub.add_parser(
        "mcp-server",
        help="Run MCP stdio server",
        description="Run the MCP stdio server (no flags required).",
        epilog=(
            "Configuration is via environment variables:\n"
            "  GITREINS_LLM_API_KEY   API key for the LLM provider\n"
            "  GITREINS_LLM_BASE_URL  Base URL of the LLM API (default: https://api.openai.com/v1)\n"
            "  GITREINS_LLM_MODEL     Model name (default varies by provider)\n"
            "  GITREINS_LLM_REASONING Reasoning mode: 'enabled' or 'disabled' (default: disabled)\n"
            "\n"
            "The MCP tool mcp_gitreins_configure can hot-reload the LLM config at runtime.\n"
            "\n"
            "Example:\n"
            "  export GITREINS_LLM_API_KEY=sk-...\n"
        ),
    )

    # security-scan
    security_p = sub.add_parser(
        "security-scan",
        help="Run the Antares CVE localization scanner (opt-in)",
    )
    security_p.add_argument(
        "--directory",
        "-d",
        help="Scan a directory recursively instead of staged files",
    )
    security_p.add_argument(
        "--output",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )
    security_p.add_argument(
        "--force-ml",
        action="store_true",
        help="Require ML inference (fails if huggingface_hub/transformers missing)",
    )

    # setup-tools
    sub.add_parser(
        "setup-tools", help="Show available static analysis tools and install instructions"
    )


def _add_qa_parser(sub: _SubParsers) -> None:
    """`qa` subcommand tree (run ledger)."""
    qa_p = sub.add_parser(
        "qa",
        help="QA run ledger — record and read QA run outcomes",
        description=(
            "QA verdicts are recorded in a QA ledger so the harness record covers QA\n"
            "runs, not only foreman/dev task verdicts:\n"
            "  * `gitreins worktree fresh|repro|dogfood` records its own outcome;\n"
            "  * `gitreins qa record` accepts an outcome produced outside the harness.\n"
            "Rows carry the fleet QA-ledger keys (ts, project, status, cells, findings,\n"
            "evidence, note) plus harness extras (kind, verdict, run_id, exit_code,\n"
            "commit, harness_version, detail)."
        ),
        epilog=(
            "Ledger path: GITREINS_QA_LEDGER (file or directory) > qa_ledger.path in\n"
            ".gitreins/config.yaml > <repo>/.gitreins/qa-ledger.jsonl. Recording is off\n"
            "when qa_ledger.enabled is false; qa_ledger.max_entries keeps the newest N.\n"
        ),
    )
    qa_sub = qa_p.add_subparsers(dest="qa_command")
    qa_list_p = qa_sub.add_parser("list", help="Show recorded QA run outcomes")
    qa_list_p.add_argument("-n", type=int, default=20, help="Number of recent runs to show")
    qa_list_p.add_argument(
        "--json", dest="as_json", action="store_true", help="Emit ledger rows as JSON"
    )
    qa_record_p = qa_sub.add_parser(
        "record", help="Record a QA run outcome produced outside the harness"
    )
    qa_record_p.add_argument(
        "--project", help="Project id (default: this repository's directory name)"
    )
    qa_record_p.add_argument(
        "--kind", default="lane", help="Run kind, e.g. lane, bunker, dogfood (default: lane)"
    )
    qa_record_p.add_argument(
        "--status", help="Fleet-ledger status word (default: pass/fail from the verdict)"
    )
    qa_record_p.add_argument(
        "--verdict",
        choices=["PASS", "FAIL", "UNKNOWN"],
        help="Explicit verdict (default: PASS when neither --verdict, --exit-code"
        " nor --status is given)",
    )
    qa_record_p.add_argument(
        "--exit-code", dest="exit_code", type=int, help="Exit code of the audited run"
    )
    qa_record_p.add_argument(
        "--cell", action="append", metavar="NAME=STATUS", help="Cell outcome (repeatable)"
    )
    qa_record_p.add_argument(
        "--finding", action="append", metavar="ID:TITLE", help="Finding id and title (repeatable)"
    )
    qa_record_p.add_argument("--evidence", help="Path to the run's evidence file")
    qa_record_p.add_argument("--note", help="Free-form note stored with the row")
    qa_record_p.add_argument("--agent", help="Agent id that ran the audit")
    qa_record_p.add_argument("--server", help="Host or bunker the audit ran on")
    qa_record_p.add_argument("--commit", help="Commit audited (default: this repository's HEAD)")
    qa_record_p.add_argument("--ts", help="ISO timestamp of the run (default: now, UTC)")


def _add_report_serve_parsers(sub: _SubParsers) -> None:
    """`report` and `serve` subcommands."""
    report_p = sub.add_parser("report", help="Show verdict history")
    report_p.add_argument("-n", type=int, default=10, help="Number of recent verdicts to show")
    report_p.add_argument("--interactive", "-i", action="store_true", help="Interactive TUI mode")
    report_p.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help=(
            "Emit one bounded, redacted GitReins evidence v1 JSON document on "
            "stdout (schemas/evidence-v1.schema.json) instead of the human "
            "report. Always exits 0 when the document was emitted."
        ),
    )

    serve_p = sub.add_parser(
        "serve", help="Live judgment browser — local web server (Ctrl-C to stop)"
    )
    serve_p.add_argument("--port", type=int, default=8616, help="Port to bind (default 8616)")
    serve_p.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    serve_p.add_argument(
        "--repo",
        default=None,
        help="Browse another checkout's judgments by path (default: the repository you run from)",
    )
    serve_p.add_argument(
        "--project",
        default="",
        help="Scheduler project name for the tick ledger (e.g. gitreins)",
    )
    serve_p.add_argument("--open", action="store_true", help="Open the browser automatically")


def build_parser() -> argparse.ArgumentParser:
    """Build the gitreins argument parser (split out of main for GR-148
    testability of the review-profile/effort CLI surface)."""
    parser = argparse.ArgumentParser(description="GitReins — Git-Native Agent Co-Harness")
    parser.add_argument("--version", action="version", version=f"gitreins {__version__}")
    sub = parser.add_subparsers(dest="command")

    _add_basic_parsers(parser, sub)
    task_sub = _add_task_parser(sub)
    _add_task_worktree_parser(task_sub)
    _add_review_parser(sub)
    _add_worktree_parser(sub)
    _add_guard_parser(sub)
    _add_judge_parser(sub)
    _add_commit_parsers(sub)
    _add_resolve_parsers(sub)
    _add_mcp_security_parsers(sub)
    _add_qa_parser(sub)
    _add_report_serve_parsers(sub)

    return parser


def _parse_review_effort_flags(flags: list[str]) -> dict[str, Any]:
    """Parse repeatable --review-effort KEY=VALUE flags into an override dict.

    Numeric values are coerced to int/float so the EffortLevel fields type
    correctly. An invalid pair exits 2 — a silently dropped budget override
    would widen the review's budget without the caller knowing.
    """
    import sys as _sys

    override: dict[str, Any] = {}
    for pair in flags:
        key, _, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if not key or not value:
            print(f"Invalid --review-effort override: {pair!r} (expected KEY=VALUE)")
            _sys.exit(2)
        if value.replace(".", "", 1).isdigit():
            override[key] = float(value) if "." in value else int(value)
        else:
            override[key] = value
    return override


def _dispatch_review_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.review_command == "dismiss":
        _run_subcommand_handler("cmd_review_dismiss", args)
    elif args.review_command == "pr":
        _run_subcommand_handler("cmd_review_pr", args)
    else:
        parser.print_help()


def _dispatch_task_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """Dispatch `gitreins task <subcommand>` (QA-GITREINS-POC-6 corrupt-state handling)."""
    # QA-GITREINS-POC-6: a task write can refuse to clobber state that could
    # not be read (and could not be preserved). Surface that as one clean
    # line + exit 1 instead of a traceback, like the other task paths do.
    from engine.task_manager import TaskStateCorruptError

    # OBS-GITREINS-2: the task family records through the SAME seam as every
    # other subcommand. The label is derived from the resolved action —
    # never argv text, a task id or a path — so cardinality stays bounded.
    handler_name = _TASK_HANDLERS.get(args.subcommand)
    if handler_name is None:
        parser.print_help()
        return
    with _run_completion(handler_name):
        try:
            globals()[f"cmd_{handler_name}"](args)
        except TaskStateCorruptError as exc:
            print(f"error: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc


# OBS-GITREINS-2: bounded ``task_<action>`` command labels for the recording
# seam, resolved from the parsed subcommand. Adding a task subcommand means
# adding a row here — an unknown subcommand prints help and records nothing.
_TASK_HANDLERS = {
    "create": "task_create",
    "start": "task_start",
    "get": "task_get",
    "complete": "task_complete",
    "list": "task_list",
    "delete": "task_delete",
    "worktree": "task_worktree",
}


_WORKTREE_HANDLERS = {
    "doctor": "cmd_worktree_doctor",
    "list": "cmd_worktree_list",
    "fleet": "cmd_worktree_fleet",
    "fresh": "cmd_worktree_fresh",
    "repro": "cmd_worktree_repro",
    "dogfood": "cmd_worktree_dogfood",
    "clean": "cmd_worktree_clean",
    "merge": "cmd_worktree_merge",
}

_QA_HANDLERS = {
    "list": "cmd_qa_list",
    "record": "cmd_qa_record",
}

# Simple subcommands: no sub-subcommand, handled directly by their cmd_*.
_SIMPLE_HANDLERS = {
    "install": "cmd_install",
    "init": "cmd_init",
    "config-validate": "cmd_config_validate",
    "setup": "cmd_setup",
    "disable": "cmd_disable",
    "enable": "cmd_enable",
    "uninstall": "cmd_uninstall",
    "doctor": "cmd_doctor",
    "fingerprint": "cmd_fingerprint",
    "guard": "cmd_guard_run",
    "judge": "cmd_judge",
    "commit": "cmd_commit",
    "commit-audit": "cmd_commit_audit",
    "resolve": "cmd_resolve",
    "preflight": "cmd_preflight",
    "quality-ensure": "cmd_quality_ensure",
    "mcp-server": "cmd_mcp_server",
    "security-scan": "cmd_security_scan",
    "setup-tools": "cmd_setup_tools",
    "report": "cmd_report",
    "serve": "cmd_serve",
}


def _completion_failure(exc: BaseException) -> tuple[str, str | None]:
    """``(outcome, reason)`` for a failed dispatch, from the closed reason set.

    OBS-GITREINS-2. A noted cap trip wins over the exit shape: a cap-tripped
    judge degrades to an INCOMPLETE verdict and exits 1
    (``if not result.passed``), so without this the cap-stop — the spec's
    silent failure mode — would be counted as a plain fail. An orphan reap
    noted by the judge-status liveness path (``_judge_status_running``)
    contributes the closed-set reason ``orphaned`` while the exit shape
    still decides the outcome: the reap IS the command's own typed result
    (exit 3), so ``fail``; an unexpected crash alongside a noted reap would
    stay ``error``. Otherwise a ``SystemExit`` the subcommand raised ITSELF
    (its own typed failure result, the CLI's exit-code contract) is
    ``fail``; any other exception is an unexpected crash, ``error``, with
    the reason mapped through ``engine.cli_metrics.failure_reason``
    (``None`` when unmappable — a free-text label is never emitted).
    """
    from engine.eval_cap import last_cap_trip
    from engine.cli_metrics import cap_reason, failure_reason, take_orphan_reap

    orphaned = take_orphan_reap()
    trip = last_cap_trip()
    if trip:
        return "cap", cap_reason(trip)
    if isinstance(exc, SystemExit):
        return "fail", "orphaned" if orphaned else None
    return "error", "orphaned" if orphaned else failure_reason(exc)


@contextlib.contextmanager
def _run_completion(command: str) -> Iterator[None]:
    """One completion record around one dispatched handler call (OBS-GITREINS-2).

    The single recording seam used by BOTH dispatch sites:
    ``_run_subcommand_handler`` (worktree/qa/simple families) and
    ``_dispatch_task_command`` (the ``gitreins task`` family, whose bounded
    ``task_<action>`` labels come from the resolved action). Pass/fail/
    error/cap classification and the re-raise behaviour are identical for
    both — exactly one record per invocation, emitted in the ``finally``.

    Env-gated: with neither transport configured this costs one
    ``os.environ.get`` pair and nothing else. The handler call, its argv
    handling, its output and its exit code are untouched — every exception
    (including SystemExit) is re-raised unchanged, and the record function
    swallows all of its own errors (engine/cli_metrics.py, the
    append_usage_row contract). Token counts are taken from the run-scoped
    accumulator in ``engine.usage`` that ``append_usage_row`` feeds — the
    accounting path the LLM steps already write — reset per dispatch like
    the cap-trip note, never a second accounting path.
    """
    started = time.perf_counter()
    outcome = "pass"
    reason = None
    recording = bool(
        os.environ.get("GITREINS_METRICS_PUSH_URL")
        or os.environ.get("GITREINS_METRICS_TEXTFILE_DIR")
    )
    if recording:
        from engine.cli_metrics import reset_orphan_reap
        from engine.eval_cap import reset_cap_trip
        from engine.usage import reset_run_tokens

        reset_cap_trip()
        reset_orphan_reap()
        reset_run_tokens()
    try:
        yield
    except SystemExit as exc:
        if isinstance(exc.code, str) or (isinstance(exc.code, int) and exc.code != 0):
            outcome, reason = _completion_failure(exc)
        raise
    except BaseException as exc:
        outcome, reason = _completion_failure(exc)
        raise
    finally:
        if recording:
            from engine.cli_metrics import record_run_completion
            from engine.usage import take_run_tokens

            tokens_in, tokens_out = take_run_tokens()
            record_run_completion(
                command,
                outcome=outcome,
                duration_s=time.perf_counter() - started,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                reason=reason,
            )


def _run_subcommand_handler(name: str, args: argparse.Namespace) -> None:
    handler = globals()[name]
    # OBS-GITREINS-2: exactly one completion record per subcommand invocation,
    # on every exit path (pass / typed fail / error / cap), emitted from the
    # shared seam below. Env-gated and best-effort by contract — see
    # ``_run_completion``.
    with _run_completion(name[4:] if name.startswith("cmd_") else name):
        handler(args)


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Setup logging
    logging.basicConfig(
        level=logging.WARNING,  # Only show warnings+ by default
        format="%(name)s: %(levelname)s: %(message)s",
    )

    command = args.command

    if command == "push-check":
        from engine.push_secrets import check_push_range

        raise SystemExit(check_push_range(get_workdir(), args.local_sha, args.remote_sha))
    elif command == "task":
        _dispatch_task_command(args, parser)
    elif command == "review":
        _dispatch_review_command(args, parser)
    elif command == "worktree":
        handler = _WORKTREE_HANDLERS.get(args.subcommand)
        if handler is None:
            parser.print_help()
        else:
            _run_subcommand_handler(handler, args)
    elif command == "qa":
        handler = _QA_HANDLERS.get(args.qa_command)
        if handler is None:
            parser.print_help()
        else:
            _run_subcommand_handler(handler, args)
    elif command in _SIMPLE_HANDLERS:
        _run_subcommand_handler(_SIMPLE_HANDLERS[command], args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
