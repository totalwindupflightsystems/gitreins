"""
Guard Manager — Static checks at pre-commit time.

Tier 1 (no LLM, fast):
    1. Secrets scanning (gitleaks or built-in pattern scanner)
    2. Lint (ruff/flake8)
    3. Tests (full or diff-mode, configurable)

All checks are optional and configurable via .gitreins/config.yaml

Config:
    guards:
      secrets: true
      lint: true
      tests: true
      test_mode: "full" | "diff"     # default: full
      test_command: "pytest -x --tb=short"
"""

import fnmatch
import importlib.util
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone

# INT-CI-098: bound at IMPORT, not resolved off the module ``time`` object at
# call time — the GR-169 timeout tests patch ``engine.guard_manager.time``
# with a scripted monotonic fake to drive the budget checks, and a lane-time
# read through that patched module would consume (or crash on) their
# sequences. The lane-duration clock stays real; only the budget clock fakes.
from time import perf_counter
from typing import Any, Callable, cast

from engine import command_hygiene, lang_detect, scanner_nice
from engine.data_protection import (
    DataProtectionConfigError,
    DataProtectionPolicy,
)
from engine.data_protection import (
    build_policy as _build_data_protection_policy,
)
from engine.guards import (
    GoGuardResult,
    _coerce_timeout,
    check_data_protection,
    check_go_build,
    check_go_lint,
    check_go_tests,
)
from engine.lsp import find_lsp_tool, run_lsp_check, select_lsp_files
from engine.repo_paths import WorktreeResolutionError, resolve_worktree_identity
from engine.trace_validator import validate_trace_markers
from engine.types import (
    SCANNER_CLEAN,
    SCANNER_NOT_RUN,
    SCANNER_NOT_RUN_SCOPE,
    SCANNER_NOT_RUN_TIMEOUT,
    DataProtectionResult,
    GuardResult,
    Tier1Result,
    _step_id,
    parse_first_failing_test,
    parse_gitleaks_finding_count,
    render_secrets_scanners,
    scanner_config_error_status,
    scanner_finding_status,
)

# DF-032: the timeout pair smart init writes. These are the SAME numbers the
# derivation below uses for a config-less / key-less run, so an init-written
# explicit pair can never disagree with the guard's implicit budget — the
# mismatch warning ("set guards.hook_timeout above guards.test_timeout to fix
# it at the source") disappears at the source.
DEFAULT_TEST_TIMEOUT = 1200
HOOK_TIMEOUT_SLACK = 120

logger = logging.getLogger("gitreins.guard")


# ── Harness state (POC-17 / TRUST-002) ──────────────────────────────────────
# `.gitreins/` is the HARNESS's own state directory: config, verdict history,
# guard run logs, usage telemetry and disposable-worktree bookkeeping. It is
# never the repo's code, and neither scanner may grade it:
#   * guard run logs persist raw scanner output plus QA anti-tamper fixtures,
#   * `.gitreins/history/**` verdict artifacts embed the evidence of earlier
#     judgements (which can itself quote a fixture token),
# so a scan of that directory fails on tokens the tree's author cannot fix
# from a failing tree. Tick 285 burned a diagnosis cycle on exactly this:
# tier1 `secrets` failed while the code was clean.
HARNESS_STATE_DIRS: tuple[str, ...] = (".gitreins",)


def harness_state_allowlist_paths() -> list[str]:
    """gitleaks ``[allowlist].paths`` regexes for :data:`HARNESS_STATE_DIRS`.

    gitleaks' ``detect --no-git`` mode walks the working tree and does NOT
    honour ``.gitignore``, so a gitignored guard log under
    ``.gitreins/logs/`` is scanned unless the config allowlists it.
    """
    return [rf"(^|/){re.escape(d)}/.*" for d in HARNESS_STATE_DIRS]


# GR-244: generated/vendor/build directories the whole-tree ``--no-git``
# walk must never grade. ``--no-git`` ignores ``.gitignore`` entirely, so
# without config-level exclusions the walk descends into ``.venv``
# site-packages, ``node_modules``, build caches and vendored trees — the
# resource-exhaustion half of GR-244, and the finding-noise half a judge
# step trips on vendored doc fixtures (GR-GAP-039's jedi/pydantic hits).
# Mirrors the built-in scanner's prune list (:meth:`_workdir_files`
# ``skip_dirs`` + its venv-prefix filter, expressed as the regexes below)
# so the two whole-tree surfaces never disagree about which paths are
# graded (the DF-027 doctrine). VCS metadata (``.git``/``.hg``/``.svn``)
# is excluded by gitleaks itself in directory mode and is deliberately
# NOT listed here — an allowlisted ``.git/**`` would mask history-wide
# secrets in any surface that scans objects directly.
GENERATED_SCAN_SKIP_DIRS: tuple[str, ...] = (
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".vfs",
    "dist",
    "build",
    "vendor",
    "target",
    "coverage",
    ".next",
    ".turbo",
    ".pnpm-store",
    "site-packages",
    "dist-packages",
    "demo-slugify",
    "demo-calc",
)


def generated_dir_allowlist_paths() -> list[str]:
    """gitleaks ``[allowlist].paths`` regexes for generated/vendor trees.

    The last pattern is the venv FAMILY (``.venv``, ``venv``, ``.venv312``,
    ``venvs``, ...), mirroring :meth:`_workdir_files`' prefix prune — the
    judge's whole-tree walk used to grade ``.venv312/lib/.../site-packages``
    vendored code and trip danger patterns on docs-only commits.
    """
    exact = [rf"(^|/){re.escape(d)}/.*" for d in GENERATED_SCAN_SKIP_DIRS]
    return [*exact, r"(^|/)\.?venv[^/]*/.*"]


def harness_scan_gitleaks_config(workdir: str) -> str:
    """Render the gitleaks config every WHOLE-TREE scan runs with.

    POC-17 / TRUST-002: the judge's secrets step used to invoke
    ``gitleaks detect --no-git`` bare. That mode walks the working tree and
    does NOT honour ``.gitignore``, so gitignored harness state
    (``.gitreins/logs/guard-*.log`` from DF-018 persistence) and tracked
    verdict artifacts (``.gitreins/history/**``) were graded as if they were
    repo code — a QA anti-tamper canary there failed Tier 1 while every
    source file was clean, which cost a full diagnosis cycle (tick 285).

    The rendered config extends the repo's own ``.gitleaks.toml`` when one
    exists, so its custom rules and path allowlists still apply. gitleaks
    rejects ``extend.path`` together with ``extend.useDefault``, hence the
    either/or: a repo config carries the default ruleset itself
    (``useDefault = true``); without one we set it directly.

    GR-244: the allowlist also carries the generated/vendor/build dirs
    (:func:`generated_dir_allowlist_paths`) — ``--no-git`` ignores
    ``.gitignore``, so without config-level entries the walk descends into
    ``.venv``/``node_modules``/build caches. Verified empirically
    (2026-11-22, gitleaks v8): ``[allowlist].paths`` DOES bind in
    ``--no-git`` mode — allowlisted paths are pruned from the scanned-bytes
    tally — and child+parent (``[extend]``) allowlists MERGE, so the
    harness-state entries bind alongside a repo config's own.

    DF-027: the renderer lives HERE (next to :func:`harness_state_allowlist_paths`,
    its only dependency) because two lanes now scan the whole tree —
    ``gitreins guard --full``'s secrets lane and the Tier 1 judge step — and
    they must never disagree about which paths are graded. ``engine.pipeline``
    re-exports it for its callers and tests.
    """
    repo_config = os.path.join(workdir, ".gitleaks.toml")
    lines = [
        "# Generated by GitReins for a whole-tree secrets scan (TRUST-002).",
        "# Not written into the repo: callers pipe it through a temp file.",
        "[extend]",
    ]
    if os.path.isfile(repo_config):
        # A TOML basic string handles quotes/backslashes in valid file paths.
        lines.append(f"path = {json.dumps(repo_config)}")
    else:
        lines.append("useDefault = true")
    lines.extend(
        [
            "",
            "[allowlist]",
            'description = "GitReins harness state + generated/vendor trees — never graded"',
            "paths = [",
        ]
    )
    lines.extend(f"  '''{path_re}'''," for path_re in harness_state_allowlist_paths())
    lines.extend(f"  '''{path_re}'''," for path_re in generated_dir_allowlist_paths())
    lines.append("]")
    return "\n".join(lines)


def _is_harness_state_path(fpath: str) -> bool:
    """True when the workdir-relative *fpath* lives inside harness state.

    Callers pass repo-relative paths (``_workdir_files`` /
    ``_get_staged_files``), so a directory component match is enough.
    """
    if not fpath:
        return False
    parts = fpath.replace(os.sep, "/").split("/")
    return any(d in parts[:-1] for d in HARNESS_STATE_DIRS)


def _sanitized_env() -> dict[str, str]:
    """Return the current environment with every GIT_* variable removed.

    Git exports GIT_INDEX_FILE (plus GIT_DIR, GIT_WORK_TREE, and friends) to
    pre-commit hooks. Leaking them into subprocesses the guard spawns —
    pytest, linters, nested guards — makes those processes read the OUTER
    repository's index instead of the workdir's own, which breaks
    nested-guard tests and diff-mode test selection. (DF-008)
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _is_test_file(fpath: str) -> bool:
    """True for test/fixture files, which routinely embed deliberately
    fake keys (benchmarks, fixtures, examples).

    Mirrors the documentation-file exemption in the built-in secrets
    scan: gitleaks still scans every file, so this only relaxes the
    low-entropy regex cross-check for files whose secrets are by
    construction not real.
    """
    base = os.path.basename(fpath)
    if re.search(r"(^|/)test(s|data)?/", fpath):
        return True
    if base.endswith(("_test.go", "_test.py", "_test.rs", "_test.sh", "_test.rb")):
        return True
    if base.startswith("test_") and base.endswith(".py"):
        return True
    return bool(re.search(r"\.(test|spec)\.(js|ts|jsx|tsx|mjs|cjs)$", base))


# ── Sensitive-path class (REVIEW-GITREINS-027) ────────────────────
# Staging a file whose PATH is a credential store must fail the secrets
# guard regardless of the file's content shape: a credentials.json holding
# an OAuth client_secret and a .env holding a bare high-entropy value with
# no key name both passed every content pattern before this class existed.
# The class is EXACTLY this list — do not widen it here.
SENSITIVE_PATH_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".ssh/**",
    "credentials.json",
    ".npmrc",
    ".pypirc",
    "*.keystore",
    "*.jks",
    ".netrc",
    ".pgpass",
    "credentials*",
    "service-account*.json",
    "config/database.yml",
)

# The marker every sensitive-path finding line carries. The line has no
# ``path:line`` locator, so _merge_secret_findings passes it through
# verbatim — the gitleaks-failure merge would otherwise drop it from the
# report.
_SENSITIVE_PATH_MARK = "SENSITIVE PATH (credential-store path class)"

# The prefix of the override note a suppressed path-class finding leaves in
# the output — a pass that used guards.sensitive_paths.allow is never silent.
_SENSITIVE_OVERRIDE_PREFIX = "sensitive-path override applied: "

# Test fixture directories are exempt from the path class so the suite's
# deliberate fake-credential fixtures keep working (tests/fixtures/.env and
# friends). The content scan keeps applying its own rules to those paths.
_SENSITIVE_FIXTURE_DIR_RE = re.compile(r"(^|/)(tests?|fixtures)/")


def _glob_segment_re(segment: str) -> str:
    """One path segment of a sensitive-path glob: ``*``/``?`` stay in-segment."""
    parts = []
    for ch in segment:
        if ch == "*":
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


def _compile_sensitive_path_patterns() -> tuple[re.Pattern[str], ...]:
    """Compile SENSITIVE_PATH_PATTERNS to gitignore-flavoured regexes.

    A pattern with no ``/`` matches the FILENAME at any depth (``.env`` also
    covers ``config/.env``); a pattern with ``/`` is anchored to a path tail
    (``config/database.yml`` matches that path at root or nested). ``**`` as
    a full segment means everything below (``.ssh/**`` covers any ``.ssh``
    directory); ``*`` never crosses ``/``, so ``credentials*`` stays
    same-directory and cannot swallow an unrelated tree.
    """
    compiled = []
    for pattern in SENSITIVE_PATH_PATTERNS:
        segments = [".+" if seg == "**" else _glob_segment_re(seg) for seg in pattern.split("/")]
        compiled.append(re.compile(rf"(^|/){'/'.join(segments)}\Z"))
    return tuple(compiled)


_SENSITIVE_PATH_RES = _compile_sensitive_path_patterns()


def is_sensitive_path(path: str) -> bool:
    """True when *path* names a credential store in SENSITIVE_PATH_PATTERNS.

    Matching is gitignore-flavoured over the workdir-relative path with ``/``
    separators (see :func:`_compile_sensitive_path_patterns`). This is a PATH
    property only — content is never inspected. Callers exempt test fixture
    directories via :func:`_is_sensitive_fixture_path`.
    """
    normalized = path.replace(os.sep, "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized:
        return False
    return any(rx.search(normalized) for rx in _SENSITIVE_PATH_RES)


def _is_sensitive_fixture_path(fpath: str) -> bool:
    """True when *fpath* lives in a test fixture directory (``tests/``,
    ``test/``, ``fixtures/``) — exempt from the sensitive-path class so the
    suite's deliberate fake-credential fixtures keep working."""
    return bool(_SENSITIVE_FIXTURE_DIR_RE.search(fpath.replace(os.sep, "/")))


def _sensitive_path_override_globs(config: dict[str, Any]) -> list[str]:
    """guards.sensitive_paths.allow as a list of glob strings (default [])."""
    guards = config.get("guards", {}) if isinstance(config, dict) else {}
    if not isinstance(guards, dict):
        return []
    sp = guards.get("sensitive_paths", {})
    if not isinstance(sp, dict):
        return []
    allow = sp.get("allow", [])
    if not isinstance(allow, list):
        return []
    return [str(g) for g in allow if str(g).strip()]


# ── Diff-based test discovery ──────────────────────────────────

# Files that, when changed, force a full test run (too broad to narrow)
_FORCE_FULL_TEST_GLOBS = [
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "conftest.py",
    ".gitreins/config.yaml",
    ".github/workflows/*.yml",
    "Makefile",
]


def _discover_test_targets(
    workdir: str, changed_files: list[str] | None = None
) -> list[str] | None:
    """Return a list of test file paths to run, or None for full suite.

    None means "full suite" — returned when:
    - No staged or registered linked-worktree changes
    - A force-full file was changed
    - No test files map to the changed sources (safety fallback)

    ``changed_files`` lets the caller hand in the ALREADY COLLECTED change set
    for its scope (the guard's ``--scope working-tree`` set); omitting it keeps
    the historical discovery — staged files plus a registered linked
    worktree's committed task-branch changes.

    Returns absolute paths to test files.
    """
    # In a registered linked worktree this includes committed task-branch
    # changes, while ordinary repositories remain staged-only.
    if changed_files is None:
        changed_files = _get_worktree_changed_files(workdir)
    if not changed_files:
        return None

    # Check force-full triggers
    for changed_file in changed_files:
        for glob in _FORCE_FULL_TEST_GLOBS:
            if fnmatch.fnmatch(changed_file, glob):
                logger.debug("Force-full trigger: %s matches %s", changed_file, glob)
                return None

    # Map changed source files to test files using basename matching
    test_files: set[str] = set()
    for changed_file in changed_files:
        # If a test file itself changed, always include it
        basename = os.path.basename(changed_file)
        if basename.startswith("test_") and basename.endswith(".py"):
            test_files.add(os.path.join(workdir, changed_file))
            continue

        # Derive test file from source basename:
        #   engine/foo.py → tests/test_foo.py
        #   gitreins/bar.py → tests/test_bar.py
        #   gitreins_mcp/server.py → tests/test_mcp_server.py
        module = os.path.splitext(basename)[0]
        candidates = [
            os.path.join(workdir, "tests", f"test_{module}.py"),
        ]
        # Special case: gitreins_mcp/server.py → tests/test_mcp_server.py
        if os.path.dirname(changed_file).startswith("gitreins_mcp"):
            candidates.append(os.path.join(workdir, "tests", f"test_mcp_{module}.py"))

        for candidate in candidates:
            if os.path.isfile(candidate):
                test_files.add(candidate)
                logger.debug("Mapped %s → %s", changed_file, os.path.relpath(candidate, workdir))
                break
        else:
            logger.debug("No test file found for %s (tried: %s)", changed_file, candidates)

    if not test_files:
        # Changed files don't map to any known tests — skip in diff mode
        logger.debug("No test targets discovered for staged files, returning empty")
        return []

    return sorted(test_files)


def _get_staged_files(workdir: str) -> list[str]:
    """Return staged file paths relative to workdir.

    Uses git diff --cached when HEAD exists (only changed files),
    falls back to git ls-files --cached when no HEAD (all staged files
    are new and should still be scanned).
    """
    try:
        head_check = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "HEAD"],  # noqa: S607 - git resolved via PATH by design
            capture_output=True,
            text=True,
            timeout=5,
            cwd=workdir,
            env=_sanitized_env(),
        )
        if head_check.returncode != 0:
            # No HEAD — use ls-files to list all staged files.
            # In a fresh repo, every staged file is "new" but the
            # guard should still scan them for secrets/lint/etc.
            result = subprocess.run(
                ["git", "ls-files", "--cached"],  # noqa: S607 - git resolved via PATH by design
                capture_output=True,
                text=True,
                timeout=10,
                cwd=workdir,
                env=_sanitized_env(),
            )
        else:
            result = subprocess.run(
                ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],  # noqa: S607 - git resolved via PATH by design
                capture_output=True,
                text=True,
                timeout=10,
                cwd=workdir,
                env=_sanitized_env(),
            )
        return [f.strip() for f in result.stdout.split("\n") if f.strip()]
    except Exception:
        return []


def _worktree_tracked_paths(workdir: str) -> set[str]:
    """Paths tracked by git in *workdir* (committed content that ships).

    Used by the whole-workdir judge scan (``staged_only=False``) so the
    sensitive-path class fires for tracked credential stores (they ARE
    published) but not for a pre-existing, untracked, gitignored ``.env``
    that is local operator state and will never be pushed.
    """
    try:
        result = subprocess.run(
            ["git", "ls-files", "--cached"],  # noqa: S607 - git resolved via PATH by design
            capture_output=True,
            text=True,
            timeout=10,
            cwd=workdir,
            env=_sanitized_env(),
        )
        if result.returncode != 0:
            return set()
        return {f.strip() for f in result.stdout.split("\n") if f.strip()}
    except Exception:
        return set()


def _get_working_tree_files(workdir: str) -> list[str]:
    """Staged + unstaged + non-ignored untracked paths, collected READ-ONLY.

    The working-tree scope is the change set a reviewer would see in the tree,
    not just what is in the index. Collection therefore uses read-only git
    queries only — ``git diff``, ``git ls-files`` and the ``_get_staged_files``
    helper (a ``git diff --cached``/``git ls-files --cached`` read). It never
    calls ``git add``, ``git reset``, ``git stash``, ``git checkout`` or any
    other index-mutating operation, so a guard run cannot disturb what the
    caller staged (EVID-002 acceptance criterion 1).

    Sources:
      ``git diff --name-only --diff-filter=ACMRD HEAD``  tracked changes, staged or not
      ``git ls-files --others --exclude-standard``       untracked, non-ignored files
      ``_get_staged_files(workdir)``                     index entries (also the
                                                         no-HEAD / fresh-repo case)
    """
    files: set[str] = set()
    for command in (
        ["git", "diff", "--name-only", "--diff-filter=ACMRD", "HEAD"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=10,
                cwd=workdir,
                env=_sanitized_env(),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            files.update(line.strip() for line in result.stdout.splitlines() if line.strip())
    files.update(_get_staged_files(workdir))
    return sorted(files)


def _get_worktree_changed_files(workdir: str) -> list[str]:
    """Return staged files plus linked-task changes since the recorded base."""
    changed = set(_get_staged_files(workdir))
    try:
        identity = resolve_worktree_identity(workdir)
    except WorktreeResolutionError:
        return sorted(changed)

    if not identity.is_linked_worktree or not identity.branch_point:
        return sorted(changed)

    try:
        result = subprocess.run(
            [  # noqa: S607 - git resolved via PATH by design
                "git",
                "diff",
                "--name-only",
                "--diff-filter=ACM",
                "--end-of-options",
                f"{identity.branch_point}...HEAD",
                "--",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=workdir,
            env=_sanitized_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return sorted(changed)
    if result.returncode == 0:
        changed.update(f.strip() for f in result.stdout.splitlines() if f.strip())
    return sorted(changed)


def _tree_source_files(workdir: str, suffixes: tuple[str, ...]) -> list[str]:
    """Tracked + untracked-but-not-ignored source files, repo-relative (deduped).

    Same git invocation ``engine.lang_detect`` uses for its source-file
    listing, so whole-tree grading and language detection can never disagree
    about what the tree contains. Empty index is the normal case here — this
    is the whole-tree listing, not a staged-files listing.

    Parameterised by *suffixes* (DF-GITREINS-POC-42) so the Go lanes can ask
    for the same listing with ``.go`` instead of forking a second copy of the
    git call: the whole-tree promise must mean the same thing per language.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],  # noqa: S607 - git resolved via PATH by design
            cwd=workdir,
            capture_output=True,
            timeout=15,
            env=_sanitized_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out = proc.stdout.decode("utf-8", "replace")
    seen: set[str] = set()
    files: list[str] = []
    for path in out.split("\0"):
        # --cached + --others can list the same path twice (index + worktree).
        if path.endswith(suffixes) and path not in seen:
            seen.add(path)
            files.append(path)
    return files


def _tree_python_files(workdir: str) -> list[str]:
    """Whole-tree Python files (see :func:`_tree_source_files`)."""
    return _tree_source_files(workdir, (".py",))


def _tree_go_files(workdir: str) -> list[str]:
    """Whole-tree Go files — the Go lanes' ``--full`` scope (DF-GITREINS-POC-42).

    Twin of :func:`_tree_python_files`, deliberately sharing its git call: the
    Go lanes used to grade the INDEX while ``--full`` advertised the whole
    tree, so a Go tree that did not compile reported a green PASS off an empty
    index. The listing is what the flag always promised the lanes.
    """
    return _tree_source_files(workdir, (".go",))


def _tracked_go_files(workdir: str) -> list[str]:
    """Tracked Go files for the explicit ``tree`` guard scope.

    Unlike ``_tree_go_files``, this intentionally excludes untracked files:
    ``tree`` is a committed-tree audit, independent of the current change set,
    while the existing ``--full`` and ``working-tree`` scopes keep their
    established tracked-plus-untracked behavior.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached"],  # noqa: S607 - git resolved via PATH by design
            cwd=workdir,
            capture_output=True,
            timeout=15,
            env=_sanitized_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return [
        path
        for path in proc.stdout.decode("utf-8", "replace").split("\0")
        if path.endswith(".go") and os.path.isfile(os.path.join(workdir, path))
    ]


def _go_guard_result(r: GoGuardResult) -> GuardResult:
    """Convert a GoGuardResult into the tier-1 GuardResult, signal included.

    DF-GITREINS-POC-42: the conversion used to drop everything but
    name/passed/output/error, so a Go lane that graded no file reached the
    DEGRADED-PASS machinery looking exactly like a lane that passed. The skip
    signal (TRUST-001 shape) now rides through.

    DF-GITREINS-POC-55: so does the scanner nice note, for lanes that spawned
    an argv-prefixed scanner.

    DF-GITREINS-POC-46: so does a non-fatal ``warning`` (the fallback-tool
    note), which ``GuardResult.summary`` renders as its own ``⚠`` line.
    """
    return GuardResult(
        name=r.name,
        passed=r.passed,
        output=r.output,
        error=r.error,
        warning=r.warning,
        skipped=r.skipped,
        skip_reason=r.skip_reason,
        nice_note=r.nice_note,
    )


def _ruff_scoped_files(workdir: str, py_files: list[str], nice_level: int = 0) -> list[str] | None:
    """Which of *py_files* ruff actually grades once the repo's config applies.

    DF-GITREINS-POC-18: ruff honours ``exclude``/``extend-exclude`` only while
    it recurses into directories — a file named explicitly on the command line
    is linted even when the repo deliberately excludes it (scratch trees such
    as ``sandbox/``, stale ``build/`` copies, secret fixtures). ``--force-exclude``
    restores the configuration's authority over explicit paths; ``--show-files``
    with the same flags reports the resulting scope, so the lint lane can name
    how many files were graded and can never claim a clean pass when the config
    excluded every submitted file.

    ``nice_level`` (DF-GITREINS-POC-55) covers this spawn too — it is still
    ruff reading the tree, so it gets the same scanner priority as the graded
    run — and the prefix is withheld when ruff is not resolvable, which keeps
    the ``None`` ("ruff cannot answer") contract below intact.

    Returns repo-relative paths in ruff's order, or ``None`` when ruff cannot
    answer (binary absent, flag unsupported, unexpected exit code) — callers
    then keep the submitted list instead of inventing a scope.
    """
    argv = ["ruff", "check", "--force-exclude", "--show-files", *py_files]
    prefix, _note = scanner_nice.argv_prefix(nice_level, "ruff")
    try:
        proc = subprocess.run(
            [*prefix, *argv],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=workdir,
            env=_sanitized_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    scoped: list[str] = []
    for line in proc.stdout.splitlines():
        path = line.strip()
        if not path.endswith((".py", ".pyi")):
            continue
        with suppress(ValueError):  # pragma: no cover - different drive (Windows)
            path = os.path.relpath(path, workdir) if os.path.isabs(path) else path
        scoped.append(path)
    return scoped


def _ruff_format_command(py_files: list[str]) -> list[str]:
    """The ruff FORMATTER's exit-code-bearing check over *py_files* (GR-GAP-063).

    ``--check`` is the flag that sets the exit code (1 when a file would be
    reformatted); ``--diff`` prints the diff and exits 0, which is the exact
    false-green shape GR-GAP-061 hit in CI — a step that always passes. Never
    swap one for the other here.

    ``--force-exclude`` keeps the repo's own ``exclude`` / ``extend-exclude``
    authority over an explicitly named file list, exactly as the check command
    does (DF-GITREINS-POC-18), so the format sub-check grades the same scope
    the check lane graded.
    """
    return ["ruff", "format", "--check", "--force-exclude", *py_files]


_UNFORMATTED_LEGACY_PREFIX = "Would reformat:"


def _parse_unformatted_files(raw: str) -> list[str]:
    """Paths ruff's formatter reported as needing a reformat.

    Two output shapes exist in the wild and BOTH must parse, because CI
    installs ruff at its latest release while a developer's venv can hold an
    older one (measured 2026-09-20: ruff 0.16.8 in CI vs 0.15.22 locally, and
    the accompanying test only exercised the local shape — the gate's own
    parser failed in CI with ``2 failed`` on an otherwise green suite):

    * 0.15.x and earlier: ``Would reformat: <path>``, one line per offender.
    * 0.16.x and later:   ``unformatted: File would be reformatted`` followed by
      a diff hunk whose locator line is `` --> <path>:<line>:<col>``.

    Either shape names each offender exactly once, so the union of the two
    patterns is the file list; a line matching neither (the trailing count, the
    unified-diff body) is ignored.
    """
    files: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith(_UNFORMATTED_LEGACY_PREFIX):
            path = stripped[len(_UNFORMATTED_LEGACY_PREFIX) :].strip()
        elif stripped.startswith("-->"):
            # ``--> path:line:col`` (ruff >= 0.16). Split from the RIGHT so a
            # path containing a colon (Windows drive, POSIX name) survives.
            locator = stripped[3:].strip()
            parts = locator.rsplit(":", 2)
            path = parts[0].strip() if len(parts) == 3 else locator
        else:
            continue
        if path and path not in files:
            files.append(path)
    return files


def _format_failure_message(raw: str) -> str:
    """Name the offending files, then the command that fixes them (GR-GAP-063).

    The lane's failure must be actionable on its own: a reader sees which
    files drifted and the exact command to repair them, without consulting a
    brief. The raw ruff output is appended so a non-drift failure (a parse
    error, an excluded-everything list) still reads as itself instead of being
    flattened into "N files would be reformatted".
    """
    files = _parse_unformatted_files(raw)
    if files:
        head = (
            f"ruff format --check: {len(files)} file(s) would be reformatted — "
            f"run `ruff format {' '.join(files)}`"
        )
    else:
        head = "ruff format --check: failed — run `ruff format <paths>` (see output below)"
    return f"{head}\n{raw}"


def _build_diff_test_command(test_command: str, test_files: list[str], workdir: str) -> str:
    """Build a test command targeting specific test files.

    If test_command is a pytest invocation (bare `pytest ...` or
    `uv run pytest ...` / `python -m pytest ...` / `python3 -m pytest ...`),
    appends the test file paths. Otherwise returns the original command
    (custom runners can't be narrowed without user config).
    """
    cmd = test_command.strip()

    # Match pytest invocations regardless of runner prefix:
    #   pytest ... | uv run pytest ... | python -m pytest ... | python3 -m pytest ...
    #   | .venv/bin/pytest ...
    if re.search(r"(^|\s)((uv\s+run\s+)?pytest|python3?\s+-m\s+pytest)(\s|$)", cmd):
        # Convert absolute paths to relative for cleaner output
        rel_paths = [os.path.relpath(f, workdir) for f in test_files]
        return f"{cmd} {' '.join(rel_paths)}"

    # Non-pytest runner — can't narrow, run full
    return cmd


# Runner prefixes that wrap the real test binary in their own virtualenv.
# A config written by `gitreins init` on a uv machine (or the shipped
# uv-based default) fails on any machine without that runner: the shell
# dies with `uv: command not found` before pytest ever starts (GR-GAP-037).
_KNOWN_TEST_RUNNER_PREFIXES = ("uv run", "pipenv run", "poetry run")

# GR-GAP-064: a BARE pytest invocation (no runner prefix, no interpreter).
# `python -m pytest` already names its interpreter (needs no help), and
# runner-prefixed commands resolve through the GR-GAP-037 loop above.
_BARE_PYTEST_RE = re.compile(r"^pytest(\s|$)")


def _resolve_test_command(cmd: str) -> tuple[str, str | None]:
    """GR-GAP-037: runtime fallback when a configured test_command's runner is missing.

    When *cmd* starts with a known runner prefix (`uv run`, `pipenv run`,
    `poetry run`) but that runner's binary is not on PATH, rewrite pytest
    invocations to ``{sys.executable} -m pytest ...`` so a pip-only machine
    (no uv/pipenv/poetry) still passes the tests stage. Returns the effective
    command plus a warning line for guard output (None when no fallback
    applied).

    Commands without a known runner prefix (e.g. ``make test``) and
    runner-prefixed non-pytest commands (e.g. ``uv run tox`` — semantics
    can't be preserved) pass through unchanged.
    """
    import shutil
    import sys

    stripped = cmd.strip()
    for prefix in _KNOWN_TEST_RUNNER_PREFIXES:
        if not stripped.startswith(prefix):
            continue
        runner = prefix.split()[0]
        if shutil.which(runner):
            return cmd, None
        rest = stripped[len(prefix) :].lstrip()
        # pytest invocation → {sys.executable} -m pytest ...
        if rest == "pytest" or rest.startswith("pytest "):
            new_cmd = f"{sys.executable} -m {rest}"
        # interpreter invocation (uv run python -m pytest ...) → same interpreter
        elif re.match(r"^python3?(\s|$)", rest):
            new_cmd = re.sub(r"^python3?(\s|$)", f"{sys.executable}\\1", rest, count=1)
        else:
            # Custom runner command — cannot safely rewrite (tox != pytest).
            return cmd, None
        warning = (
            f"test runner '{runner}' not found on PATH — falling back to "
            f"'{new_cmd}' for this run. Install the runner (e.g. pip install "
            f"{runner}) to use the configured test_command verbatim."
        )
        return new_cmd, warning

    # GR-GAP-064: a bare pytest invocation (the shipped default
    # `pytest -x --tb=short`, and the form `gitreins init` writes) fails on a
    # fresh `gitreins install` venv: pytest is installed venv-local, gitreins
    # itself runs INSIDE that venv, but the guard subprocess cannot see the
    # venv-local console script on PATH — the lane dies with
    # `/bin/sh: 1: pytest: not found` before pytest ever starts. When the
    # running interpreter can import pytest, use it (same rewrite shape as
    # GR-GAP-037); when it cannot, pass through unchanged so the lane fails
    # with its natural exit 127 — a missing pytest is a real setup error and
    # the call site makes that failure actionable instead of swallowing it.
    if _BARE_PYTEST_RE.match(stripped):
        if shutil.which("pytest"):
            return cmd, None
        if importlib.util.find_spec("pytest") is not None:
            rest = stripped[len("pytest") :].lstrip()
            new_cmd = f"{sys.executable} -m pytest{(' ' + rest) if rest else ''}"
            warning = (
                "pytest not found on PATH — falling back to "
                f"'{new_cmd}' for this run (gitreins is running inside the "
                "venv that has it). Install pytest on PATH (e.g. pip install "
                "pytest) or set guards.test_command to use the venv interpreter."
            )
            return new_cmd, warning
    return cmd, None


def _pytest_not_found_hint(exit_code: int, cmd: str) -> str | None:
    """GR-GAP-064: actionable line for a shell exit 127 on a bare pytest command.

    When the bare-pytest passthrough above lets the lane run and it dies with
    `/bin/sh: 1: pytest: not found` (127), the raw output alone does not say
    how to fix the machine. Returns the fix line (naming the running
    interpreter) for a 127 exit on a pytest invocation, else None. The exit
    code and FAIL verdict are never touched by this — it is output text only.
    """
    import sys

    if exit_code != 127 or not _BARE_PYTEST_RE.match(cmd.strip()):
        return None
    return (
        "test runner 'pytest' not found on PATH and not importable by "
        f"{sys.executable} — install it with {sys.executable} -m pip install "
        "pytest (or set guards.test_command)"
    )


# ── pytest runner-missing classification (DF-GITREINS-POC-51) ──────────────
# A configured test_command whose pytest RUNNER is not on this machine — no
# `pytest` on PATH and not importable, a pinned `.venv/bin/python` that does
# not exist, a pinned interpreter that exists with pytest not installed in it,
# a `.venv/bin/pytest` that was never created — is a gap in the ENVIRONMENT,
# not a finding about the tree: nothing graded the code. The lane is SKIPPED
# with the fix named, exactly the way a missing linter is (`_check_lint`:
# "no linter on PATH"), so it is never a silent PASS and never the hard FAIL
# that blocked a fresh box's first commit.
#
# The row (POC-51): on a bare Debian box `gitreins install` + `init` were
# green, then `git commit` #1 died with `✗ tests (full) — /bin/sh: 1: pytest:
# not found` (hook exit 1) while the standalone guard a minute earlier printed
# green. Two invocations of the SAME command disagreed on the same tree: an
# empty index SKIPS the tests lane by scope (TRUST-001), and the staged hook
# run graded the runner's own exit code as FAIL. The user's only escapes were
# `--no-verify` (forbidden by the project's own doctrine) or hand-installing
# pytest, which no doc said.
#
# A REAL failing pytest run still FAILS. The classification needs BOTH
#   * output proving pytest never started — the shell's `not found` naming
#     that runner, or the interpreter's own `No module named pytest` — and
#   * the named runner genuinely unresolvable from this machine, checked per
#     invocation form below (PATH lookup, file existence, interpreter probe),
# and it stands down entirely when the output carries any pytest progress (a
# session banner, a passed/failed/error summary, a collection interrupt), so a
# failing suite can never be swallowed into a skip.
_SHELL_NOT_FOUND_RES: tuple[re.Pattern[str], ...] = (
    # dash/sh: "/bin/sh: 1: pytest: not found", "sh: 1: .venv/bin/python: not found"
    re.compile(r"(?m)^(?:[^\s:]+:\s+)?\d+:\s*(?P<name>[^\s:]+):\s*not found\s*$"),
    # bash: "bash: line 1: pytest: command not found"
    re.compile(r"(?m)^[^\s:]+:\s*line\s+\d+:\s*(?P<name>[^\s:]+):\s*command not found\s*$"),
    # zsh: "zsh: command not found: pytest"
    re.compile(r"(?m)^[^\s:]+:\s*command not found:\s*(?P<name>[^\s:]+)\s*$"),
)
# The pinned interpreter ran and could not import pytest (exit 1, no pytest
# session output). This is the bunker case: the interpreter exists, pytest was
# never installed inside it.
_PYTEST_MODULE_MISSING_RE = re.compile(r"(?m)^.*\bNo module named\s+['\"]?pytest['\"]?\s*$")
# Anything pytest itself prints once it starts — the veto that keeps a real
# failure out of the skip classification. Deliberately broad: a false positive
# here can only turn a skip back into a FAIL.
_PYTEST_PROGRESS_RE = re.compile(
    r"test session starts|no tests ran|=\s*(?:FAILURES|ERRORS)\s*=|"
    r"\b\d+\s+(?:passed|failed|error|errors|skipped|xfailed)\b|"
    r"short test summary info|Interrupted:",
    re.IGNORECASE,
)
# Shell separators that end one command and start the next in a chained
# test_command (`check_docs_drift.py && pytest ...`).
_SHELL_SEGMENT_RE = re.compile(r"&&|\|\||;|\|")


def _pytest_invocations(cmd: str) -> list[tuple[str, str]]:
    """Every pytest invocation in *cmd* as ``(kind, token)``.

    ``kind`` is the form the runner is named in, which decides how it is
    resolved:

    ``interpreter`` — ``<py> -m pytest``; *token* is the interpreter.
    ``path``        — ``.venv/bin/pytest``; *token* is the script path.
    ``bare``        — ``pytest``; *token* is the console script (PATH lookup).

    Returns [] when *cmd* runs no pytest at all — a custom runner such as
    ``make test`` is not ours to resolve.
    """
    found: list[tuple[str, str]] = []
    for segment in _SHELL_SEGMENT_RE.split(cmd or ""):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            # Unbalanced quotes: a shell would fail the same way, so fall back
            # to a whitespace split rather than dropping the invocation.
            tokens = segment.split()
        for i, token in enumerate(tokens):
            if os.path.basename(token) != "pytest":
                continue
            if i >= 2 and tokens[i - 1] == "-m":
                found.append(("interpreter", tokens[i - 2]))
            elif "/" in token:
                found.append(("path", token))
            else:
                found.append(("bare", token))
    return found


def _shell_not_found_names(output: str) -> set[str]:
    """Executable names a shell reported as ``not found``/``command not found``."""
    names: set[str] = set()
    for pattern in _SHELL_NOT_FOUND_RES:
        names.update(match.group("name") for match in pattern.finditer(output or ""))
    return names


def _pytest_interpreter_has_pytest(exe: str, workdir: str, timeout: float = 30) -> bool | None:
    """True/False whether *exe* can import pytest; None when unprobeable.

    Only a literal False marks the interpreter as a missing runner — a probe
    that could not run (OSError, an exotic interpreter) leaves the verdict to
    the exit code, i.e. FAIL, the conservative direction. ``find_spec``
    answers without importing pytest, so the probe costs one interpreter
    start and no plugins. *timeout* bounds that start: the DF-030 candidate
    scan walks every interpreter on PATH, so a hung interpreter must cost
    seconds, not the classifier's generous 30.
    """
    probe = "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pytest') else 3)"
    try:
        proc = subprocess.run(
            [exe, "-c", probe],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=workdir,
            env=_sanitized_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode == 0


# ── DF-030: deterministic tests-lane interpreter selection ──────────────────
# The tests lane used to let the SHELL pick the pytest interpreter: a
# `python3 -m pytest` test_command resolved `python3` through whatever PATH the
# guard process inherited. On a host whose session PATH puts a runtime venv
# first (the agent host does), the lane picked an interpreter without pytest,
# classified itself SKIPPED, and the gate's strength became a function of the
# ambient PATH — the same repo with the same staged change graded `✓ tests`
# under a short PATH and `~ tests (full) — skipped` under the ambient one
# (dogfood `gitreins-dogfood-2026-11-09-12-54-05`, gitreins 0.20.0, textkit
# consumer repo). A skip is the WEAK direction: the gate reports success
# without grading anything, and which way it lands is decided by a directory
# ordering nobody wrote down.
#
# Resolution is explicit, ordered, and independent of PATH ordering:
#   1. `guards.test_command`'s own pin — an interpreter token containing a
#      path separator (`.venv/bin/python`, an absolute path) is honoured
#      verbatim. We never second-guess a configured pin.
#   2. the repo's local environments — `.venv`, then `venv`, in both the
#      POSIX `bin/` and Windows `Scripts/` layouts.
#   3. PATH — EVERY candidate named by the token, in PATH order, each one
#      PROBED for pytest instead of trusting the first `python3` the shell
#      would have picked.
# The first candidate that can import pytest wins and the command segment is
# rewritten to that absolute path, so the run no longer depends on PATH at all
# and the same tree grades the same way under any PATH shape. When no
# candidate can import pytest the command is left untouched (the shell reports
# the gap exactly as before and the existing runner-missing classifier grades
# it a loud, named skip) and the resolution reports every interpreter it
# checked so the skip reason can name them instead of only the first.
#
# Out of scope by construction: a pinned `.venv/bin/python` that was never
# created (a genuine setup gap the existing hint names), a bare `pytest`
# command (resolved by GR-GAP-037/064), and a runner-prefixed command
# (`uv run ...` — explicitly configured, and GR-GAP-037 owns its fallback).

# `python`, `python3`, `python3.12`, `python.exe` — a BARE interpreter name.
# A token with a path separator is a pin and never enters the scan.
_PYTHON_INTERPRETER_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
# Split a chained test_command on shell separators, keeping the separators so
# the command can be reassembled byte-for-byte (`;`/`&&`/`||`/`|`).
_SEGMENT_SPLIT_RE = re.compile(r"(&&|\|\||;|\|)")
# `<interpreter> -m pytest` at the START of a segment. Mid-segment forms are
# left alone: `env python -m pytest` and friends do not name the runner the
# same way and the existing classifier already reports them honestly.
_INTERPRETER_INVOCATION_RE = re.compile(r"^(\s*)(\S+)(\s+-m\s+pytest\b)")
# Probe budget per candidate (see _pytest_interpreter_has_pytest).
_PYTEST_PROBE_TIMEOUT = 10
# Repo-local environments, in preference order. POSIX before Windows so a
# cross checkout cannot shadow a real venv.
_REPO_LOCAL_INTERPRETER_PARTS: tuple[tuple[str, ...], ...] = (
    (".venv", "bin", "python"),
    ("venv", "bin", "python"),
    (".venv", "Scripts", "python.exe"),
    ("venv", "Scripts", "python.exe"),
)
# (realpath, mtime_ns) -> verdict. One probe per interpreter per process: a
# guard run resolves once per lane, and keying on mtime means a later install
# into the same path is not masked by a stale answer. Deliberately NOT
# persisted to disk — a cached choice surviving into a later run is the bug,
# not the optimisation.
_PYTEST_PROBE_CACHE: dict[tuple[str, int], bool | None] = {}


@dataclass(frozen=True)
class PytestInterpreterResolution:
    """DF-030: the tests-lane command with its pytest interpreter decided.

    ``command`` is the effective command (rewritten to an absolute interpreter
    when one was chosen). ``interpreter`` is that absolute path, or None when
    nothing capable was found and the command was left as configured.
    ``considered`` names every interpreter the scan probed, in order, so a
    caller can say which ones were tried. ``warning`` explains a rewrite.
    """

    command: str
    interpreter: str | None = None
    considered: tuple[str, ...] = ()
    warning: str | None = None


def _repo_local_interpreters(workdir: str) -> list[str]:
    """Existing, executable repo-local interpreters, in preference order."""
    found: list[str] = []
    for parts in _REPO_LOCAL_INTERPRETER_PARTS:
        candidate = os.path.join(workdir, *parts)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            found.append(candidate)
    return found


def _path_interpreters(name: str) -> list[str]:
    """Every PATH hit for *name*, in PATH order, deduplicated by real path.

    Walks the same PATH the shell would, keeping ALL matches instead of only
    the first: the point of DF-030 is that the first `python3` is not the only
    candidate. ``shutil.which(name, path=<entry>)`` is the per-entry lookup
    (``all=True`` only exists on newer Pythons). Deduplicating on
    ``realpath`` keeps 40 symlinked bin directories from becoming 40 identical
    probes.
    """
    import shutil

    path_value = os.environ.get("PATH") or os.defpath
    ordered: list[str] = []
    seen: set[str] = set()
    for directory in path_value.split(os.pathsep):
        if not directory:
            continue
        exe = shutil.which(name, path=directory)
        if not exe:
            continue
        key = os.path.realpath(exe)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(exe)
    return ordered


def _probe_interpreter_cached(exe: str, workdir: str) -> bool | None:
    """``_pytest_interpreter_has_pytest`` memoised per (realpath, mtime)."""
    try:
        mtime = os.stat(exe).st_mtime_ns
    except OSError:
        return None
    key = (os.path.realpath(exe), mtime)
    if key not in _PYTEST_PROBE_CACHE:
        _PYTEST_PROBE_CACHE[key] = _pytest_interpreter_has_pytest(
            exe, workdir, timeout=_PYTEST_PROBE_TIMEOUT
        )
    return _PYTEST_PROBE_CACHE[key]


def _resolve_pytest_interpreter(cmd: str, workdir: str) -> PytestInterpreterResolution:
    """DF-030: pin the pytest interpreter instead of trusting PATH order.

    See the block comment above for the order of preference. Only a BARE
    interpreter name at the start of a command segment is resolved — a pinned
    path (the repo's own ``guards.test_command``, an absolute interpreter) and
    a runner-prefixed command are already deterministic and pass through.
    """
    original = cmd or ""
    segments = _SEGMENT_SPLIT_RE.split(original)
    considered: list[str] = []
    chosen: str | None = None
    warning: str | None = None

    for index in range(0, len(segments), 2):
        segment = segments[index]
        stripped = segment.strip()
        if not stripped or stripped.startswith(_KNOWN_TEST_RUNNER_PREFIXES):
            continue
        match = _INTERPRETER_INVOCATION_RE.match(segment)
        if match is None:
            continue
        indent, token, rest = match.groups()
        if "/" in token or "\\" in token or not _PYTHON_INTERPRETER_RE.match(token):
            # A pinned interpreter — guards.test_command's own choice.
            continue
        local = _repo_local_interpreters(workdir)
        candidates = local + _path_interpreters(token)
        for candidate in candidates:
            if candidate not in considered:
                considered.append(candidate)
        for candidate in candidates:
            if _probe_interpreter_cached(candidate, workdir) is not True:
                continue
            chosen = candidate
            where = "repo-local environment" if candidate in local else "PATH"
            segments[index] = f"{indent}{shlex.quote(candidate)}{rest}{segment[match.end() :]}"
            if warning is None:
                warning = (
                    f"tests interpreter '{token}' resolved to '{candidate}' "
                    f"({where}, pytest present) — interpreter selection no longer "
                    "depends on PATH order"
                )
            break

    if chosen is None:
        return PytestInterpreterResolution(command=original, considered=tuple(considered))
    return PytestInterpreterResolution(
        command="".join(segments),
        interpreter=chosen,
        considered=tuple(considered),
        warning=warning,
    )


def _pytest_runner_missing_reason(kind: str, token: str, workdir: str) -> str | None:
    """Why *token* cannot run pytest here, as a fix line — None when it can."""
    import shutil
    import sys

    if kind == "bare":
        if shutil.which(token) is not None or importlib.util.find_spec("pytest") is not None:
            return None
        return (
            f"test runner '{token}' not found on PATH and not importable by "
            f"{sys.executable} — install it with `{sys.executable} -m pip install "
            "pytest` (or set guards.test_command to your interpreter)"
        )

    # Resolve the interpreter/script the way the shell would: an absolute or
    # repo-relative path is a file check, a bare name (`python -m pytest`,
    # `env python -m pytest`) goes through PATH. A bare name that resolves must
    # then be probed, or the hint would blame a missing venv for an interpreter
    # that exists without pytest in it.
    exe: str | None
    if "/" in token:
        exe = token if os.path.isabs(token) else os.path.join(workdir, token)
    else:
        exe = shutil.which(token)
    if not (exe and os.path.isfile(exe) and os.access(exe, os.X_OK)):
        where = f"looked for {exe}" if exe else f"'{token}' is not on PATH"
        if kind == "path":
            return (
                f"test runner '{token}' not found ({where}) — install the repo's test "
                "extras (`uv sync`, or `pip install -e .[dev]`), or set "
                "guards.test_command"
            )
        return (
            f"test interpreter '{token}' not found ({where}) — create the environment "
            "(`uv sync`, or `python -m venv .venv && .venv/bin/pip install -e .[dev]`), "
            "or set guards.test_command"
        )
    if kind == "interpreter" and _pytest_interpreter_has_pytest(exe, workdir) is False:
        return (
            f"pytest is not installed in '{token}' — run `{token} -m pip install "
            "pytest` (or `uv sync`), or set guards.test_command"
        )
    return None


def _pytest_runner_missing_hint(
    cmd: str, workdir: str, exit_code: int | None, output: str
) -> str | None:
    """DF-GITREINS-POC-51: the fix line when the pytest RUNNER is missing.

    Returns None unless the run's own output shows pytest never started AND
    the named runner cannot be resolved from this machine. Callers grade a
    non-None return as SKIPPED, carrying this text as the reason — never as a
    pass (the raw exit code stays in the result) and never as the FAIL that
    blocked a repo whose only problem was an unprovisioned environment. The
    full contract is the block comment above.
    """
    if exit_code in (None, 0) or not output:
        return None
    invocations = _pytest_invocations(cmd)
    if not invocations:
        return None
    if _PYTEST_PROGRESS_RE.search(output):
        # pytest ran, or said why it did not — grade the run itself.
        return None

    not_found = _shell_not_found_names(output)
    module_missing = _PYTEST_MODULE_MISSING_RE.search(output) is not None
    if not not_found and not module_missing:
        return None

    if module_missing:
        # `<interpreter> -m pytest` whose interpreter cannot import pytest:
        # the interpreter is the runner to resolve. Prefer the interpreter
        # forms — a bare `pytest` earlier in the same chain did not report.
        candidates = [inv for inv in invocations if inv[0] == "interpreter"] or invocations
    else:
        # The shell named the executable it could not find, so only a pytest
        # invocation naming THAT executable is a runner gap (`make: not found`
        # in a chained command stays somebody else's failure, and a genuine
        # pytest failure never reaches this branch — the progress veto above).
        candidates = [
            inv
            for inv in invocations
            if inv[1] in not_found or os.path.basename(inv[1]) in not_found
        ]

    for kind, token in candidates:
        reason = _pytest_runner_missing_reason(kind, token, workdir)
        if reason:
            return reason
    return None


# ── pytest exit-5 ("no tests collected") handling ─────────────
# pytest exit codes: 0=all passed, 1=tests failed, 2=interrupted/
# collection error, 3=internal error, 4=usage error, 5=no tests collected.
# Exit 5 is benign on a fresh repo with zero test files, but the tests
# stage treated every non-zero code as a BLOCK — so `gitreins init` +
# first `gitreins guard` failed and a brand-new repo could not make its
# first commit (GR-GAP-048). Exit 5 with pytest's genuine "no tests ran"
# summary and NO collection errors is pass-with-warning; anything else
# (including exit 5 with collection errors mixed in) still blocks.
_PYTEST_NO_TESTS_RE = re.compile(r"\bno tests ran\b", re.IGNORECASE)
_PYTEST_ERRORS_RE = re.compile(r"(?m)^ERROR\b|\b[1-9]\d*\s+errors?\b", re.IGNORECASE)
_PYTEST_NO_TESTS_WARNING = (
    "pytest collected no tests (exit 5) — not blocking. Add tests to enable real test gating."
)


def _pytest_no_tests_benign(output: str) -> bool:
    """True when output is pytest's benign exit-5 "no tests collected" case.

    Requires pytest's signature "no tests ran" summary line (distinguishes
    a real pytest exit 5 from some other tool exiting 5) and REJECTS the
    output when collection errors are mixed in ("ERROR collecting ..."
    lines or an "N error(s)" summary count) — that case stays a failure.
    """
    if not _PYTEST_NO_TESTS_RE.search(output):
        return False
    return _PYTEST_ERRORS_RE.search(output) is None


def _load_guard_config(workdir: str) -> dict[str, Any]:
    """Load .gitreins/config.yaml and extract the guards section.

    Returns the full config dict, or {} if the file doesn't exist
    or can't be parsed. Handles missing PyYAML gracefully (returns {}
    with a log warning) since pre-commit hooks may run in a bare Python
    environment without the project's dependencies installed.
    """
    config_path = os.path.join(workdir, ".gitreins", "config.yaml")
    if not os.path.isfile(config_path):
        return {}
    try:
        import yaml as _yaml

        with open(config_path) as f:
            loaded: dict[str, Any] = _yaml.safe_load(f) or {}
            return loaded
    except ImportError:
        logger.warning(
            "PyYAML not available in this Python environment — "
            "cannot load .gitreins/config.yaml. Guards will use defaults. "
            "Install with: pip install pyyaml"
        )
        return {}
    except Exception:
        return {}


def _merge_secret_findings(gitleaks_output: str, builtin_output: str) -> str:
    """Merge gitleaks' verbose finding blocks with built-in scanner findings.

    gitleaks' verbose output carries ``File:/Line:`` pairs that the Tier1
    summary counts (_secrets_findings_detail), but no human-readable
    labels; the built-in scanner emits ``path:line: [label]`` lines with
    the labels. DF-016: when both scanners report (gitleaks nonzero exit),
    the merged output keeps the gitleaks block verbatim and appends each
    built-in finding — a ``File:/Line:`` block (only when that path:line is
    NOT already in the gitleaks pairs, so the summary never double-counts
    a location) plus the original labeled line (so every finding's label
    stays visible).
    """
    gitleaks_pairs: set[tuple[str, str]] = set()
    files: list[str] = []
    lines: list[str] = []
    for ln in gitleaks_output.splitlines():
        stripped = ln.strip()
        if stripped.startswith("File:"):
            value = stripped.removeprefix("File:").strip()
            if value:
                files.append(value)
        elif stripped.startswith("Line:"):
            value = stripped.removeprefix("Line:").strip()
            if value:
                lines.append(value)
    for path, line in zip(files, lines, strict=False):
        gitleaks_pairs.add((path, line))

    merged: list[str] = [gitleaks_output]
    seen = set(gitleaks_pairs)
    for ln in builtin_output.splitlines():
        # REVIEW-GITREINS-027: a sensitive-path finding has NO path:line
        # locator — it must survive the merge verbatim, not be dropped by a
        # regex built for locator lines.
        if _SENSITIVE_OVERRIDE_PREFIX in ln or _SENSITIVE_PATH_MARK in ln:
            merged.append(ln)
            continue
        m = re.match(r"^(?P<path>.*?):(?P<line>\d+): ", ln)
        if not m:
            continue
        key = (m.group("path"), m.group("line"))
        if key not in seen:
            seen.add(key)
            merged.append(f"File: {key[0]}")
            merged.append(f"Line: {key[1]}")
        merged.append(ln)
    return "\n".join(merged)


# ── Guard run log persistence (DF-018) ─────────────────────────
# The guard console summary is deliberately BOUNDED (head+tail bounding in
# engine/types.py + the tail-only slice in _run_test_command), so after a
# failed run the full pytest traceback was unrecoverable: the only way to
# learn what actually broke was to re-run pytest by hand.
#
# Every guard run now persists its COMPLETE, untruncated output to
# ``<workdir>/.gitreins/logs/guard-<UTC-stamp>.log`` — one file per run —
# and the newest path is exposed to callers (CLI, judge pipeline) through
# ``newest_guard_log()``. Same contract as the judge usage telemetry in
# engine/pipeline.py: BEST-EFFORT and NON-FATAL. Never raises, never
# changes the guard verdict, never blocks a commit.
# TRUST-003: scanner ids for the secrets guard's attribution pairs, rendered
# through engine.types.scanner_label() ("builtin" → "builtin cross-check").
GITLEAKS_SCANNER = "gitleaks"
BUILTIN_SCANNER = "builtin"

# DF-027: the scope token `gitreins guard --full` prints on the secrets cell
# line. The whole-tree lane grades everything a reader would call "the working
# tree" (committed content included), so the token is the scope vocabulary the
# CLI already prints in its banner for `--scope working-tree` — one word for
# one meaning, and never the empty string that means "index, as always".
FULL_TREE_SECRETS_SCOPE = "working-tree"
# Seconds allowed for the whole-tree gitleaks walk. `protect --staged` grades
# the handful of index entries and finishes in milliseconds; `detect --no-git`
# reads every file in the tree (measured: ~28 s on this repo's 50 MB checkout,
# ~6x headroom at 180 s). It is one scan per run, and the lane NEVER narrows
# its scope on a timeout: the timeout is reported as gitleaks' not-run reason
# and the built-in cross-check still grades the same whole-tree file listing.
FULL_TREE_SECRETS_TIMEOUT = 180

# GR-244: gitleaks is a Go program whose walker saturates every core by
# default (measured 2026-11-11: ~1010% CPU through routine lane commits).
# ``nice -n 10`` deprioritizes scheduling but does not CAP cpu, so the
# parallelism of every spawned gitleaks process is bounded here — ~4
# threads keeps a correctly-scoped scan in the couple-of-seconds band it
# was measured at, and bounds even a mis-scoped one. This is a hard env
# cap at the spawn sites (shell steps `export GOMAXPROCS=<N>` before the
# scan — a shell builtin, so the step grows no `env` binary dependency;
# argv spawns put it in the child env), not a new knob: nice/scanner_nice
# policy is untouched.
GITLEAKS_MAX_PROCS = 4

# DF-GITREINS-POC-54: gitleaks dies BEFORE scanning when ``.gitleaks.toml``
# carries a pattern Go's regexp package cannot compile. Pre-DF-001 configs (from
# a `gitreins init` older than 9a54e79) hold bare globs, and gitleaks v8.30.1
# panics with exit code 2:
#
#     panic: regexp: Compile('*.log'): error parsing regexp: missing argument
#     to repetition operator: *
#
# The guard classified that non-zero exit by looking for a finding tally, found
# none, and printed "reported findings (count unavailable)" — telling the
# operator a secret existed and no scan result at all was recorded. Treat it as
# a CONFIG/LOAD error instead: fail-closed (the leg still FAILS) but named, with
# the offending pattern, so the entry to fix is obvious.
_GITLEAKS_CONFIG_ERROR_MARKERS = (
    "error parsing regexp",
    "missing argument to repetition operator",
)
# Go's regexp package wraps the rejected pattern in Compile(<quoted>). Go ≥1.21
# renders it with BACKTICKS (`  Compile(`*.log`)  `), older toolchains with
# single/double quotes — accept both, plus a bare form, so the offending entry
# is named on every Go version.
_GITLEAKS_BAD_PATTERN_RE = re.compile(r"""Compile\((?P<q>['"`])(?P<pattern>.*?)(?P=q)\)""")
_GITLEAKS_BAD_PATTERN_BARE_RE = re.compile(r"Compile\((?P<pattern>[^)\n]*)\)")
# gitleaks keys exit 2 on a config/load failure. Kept as a named constant so the
# classification reads as the documented code, not a magic number.
GITLEAKS_CONFIG_ERROR_EXIT_CODE = 2

GUARD_LOG_SUBDIR = os.path.join(".gitreins", "logs")
GUARD_LOG_PREFIX = "guard-"
GUARD_LOG_SUFFIX = ".log"
# Newest N runs are retained; older files are pruned so the directory
# cannot grow without bound.
GUARD_LOG_KEEP = 20
# Single-log cap. Pathological output (a runaway suite) is cut with an
# explicit marker rather than filling the disk.
GUARD_LOG_MAX_BYTES = 2 * 1024 * 1024


def guard_log_dir(workdir: str) -> str:
    """Absolute path of the directory holding persisted guard run logs."""
    return os.path.join(os.path.abspath(workdir), GUARD_LOG_SUBDIR)


def _guard_log_name() -> str:
    """Log file name for one run.

    Fixed-width UTC stamp (microseconds) so lexical order == chronological
    order, which makes "newest" and "prune the oldest" both one sort.
    """
    return (
        f"{GUARD_LOG_PREFIX}{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')}"
        f"{GUARD_LOG_SUFFIX}"
    )


def _guard_log_files(workdir: str) -> list[str]:
    """Absolute paths of every persisted guard log, oldest first."""
    directory = guard_log_dir(workdir)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return sorted(
        os.path.join(directory, name)
        for name in names
        if name.startswith(GUARD_LOG_PREFIX) and name.endswith(GUARD_LOG_SUFFIX)
    )


def newest_guard_log(workdir: str) -> str | None:
    """Path of the newest persisted guard run log, or None when there is none.

    The single accessor for callers that cite the raw evidence — neither the
    CLI nor the judge pipeline guesses the timestamp embedded in the name.
    """
    files = _guard_log_files(workdir)
    return files[-1] if files else None


def _bound_guard_log(content: str, max_bytes: int | None = None) -> str:
    """Cap a log body at *max_bytes*, ending with an explicit marker."""
    limit = GUARD_LOG_MAX_BYTES if max_bytes is None else max_bytes
    raw = content.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return content
    marker = f"\n... [log truncated at {limit} bytes]\n"
    keep = max(0, limit - len(marker.encode("utf-8")))
    return raw[:keep].decode("utf-8", errors="ignore") + marker


def _log_test_scope(extra: dict[str, Any]) -> str:
    """Human-readable test scope for the log header.

    DF-GITREINS-POC-67: diff-mode runs carry ``extra["test_scope"]`` —
    ``"no-match"`` (changed sources mapped to zero test files: the lane
    SKIPPED) or ``"full-fallback"`` (the real safety-trigger full suite) —
    because ``test_targets=None`` alone cannot tell the two apart. Extras
    without the key render exactly as before (count, legacy None, whole
    tree, full mode).
    """
    mode = extra.get("test_mode", "unknown")
    scope = extra.get("test_scope")
    if scope == "no-match":
        return "no test files matched (diff mode skipped)"
    if scope == "full-fallback":
        return "full suite (safety trigger)"
    if "test_targets" not in extra:
        if extra.get("grade_full_tree"):
            return "all (whole tree)"
        return "all (full mode)" if mode == "full" else "unknown"
    targets = extra["test_targets"]
    if targets is None:
        return "full suite (safety trigger)"
    return f"{targets} file(s)"


def _diagnostics_lines(result: Tier1Result) -> list[str]:
    """TRUST-003: record the two console facts in the run log as well.

    The log is the post-mortem artifact (DF-018), so the first failing test id
    and the secrets scanner attribution must be readable there without
    re-parsing the untruncated bodies below.
    """
    first_id = ""
    source = ""
    for guard in result.results:
        if guard.passed or not guard.output:
            continue
        test_id = parse_first_failing_test(guard.output)
        if test_id:
            first_id, source = test_id, guard.name
            break
    # DF-027: the secrets lane reports the scope it graded alongside the
    # scanners, so the run log answers "which tree did this grade?" without the
    # reader reconstructing it from the CLI flags.
    secrets_guard = next(
        (guard for guard in result.results if guard.name.startswith("secrets") and guard.scanners),
        None,
    )
    scanners = secrets_guard.scanners if secrets_guard else ()
    scanned_scope = secrets_guard.graded_scope if secrets_guard else ""
    # DF-GITREINS-POC-55: the scanner nice prefix an argv-spawning lane ran
    # with (or its fail-open reason). Shell lanes echo the same line into their
    # own output, which the log prints in full below.
    nice = next((guard.nice_note for guard in result.results if guard.nice_note), "")
    lines = [
        "diagnostics:",
        f"  first_failing_test: {first_id or 'none detected'}"
        + (f"  (from {source})" if source else ""),
        f"  secrets_scanners: {render_secrets_scanners(scanners, scope=scanned_scope) if scanners else 'none ran'}",
        f"  scanner_nice: {nice or 'not recorded (off, or reported in a step output)'}",
    ]
    return lines


def _guard_log_content(
    workdir: str, result: Tier1Result, full_outputs: dict[str, str] | None = None
) -> str:
    """Render the full run log: header, then every guard's complete output.

    Failures are listed before passes — a post-mortem reads the top of the
    file. ``full_outputs`` carries the untruncated output captured before a
    guard applied its own 2000-char cap (DF-018); guards that bounded
    internally fall back to ``GuardResult.output``.
    """
    extra = result.extra or {}
    evidence = full_outputs or {}
    failed = [r for r in result.results if not r.passed]
    skipped = result.skipped_steps
    lines = [
        "GitReins guard run log — full output (the console summary is bounded)",
        f"run_utc: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"workdir: {os.path.abspath(workdir)}",
        f"test_mode: {extra.get('test_mode', 'unknown')}",
        f"test_targets: {_log_test_scope(extra)}",
        f"overall: {'PASS' if result.passed else 'FAIL'}"
        + (" (DEGRADED — skipped checks)" if result.degraded else ""),
        f"guards: {len(result.results)} ({len(failed)} failed, {len(skipped)} skipped)",
    ]
    lines += _diagnostics_lines(result)
    if skipped:
        # TRUST-001: the log keeps the machine-readable skip list for
        # post-mortems, matching the console's DEGRADED PASS line.
        lines.append("skipped_steps:")
        lines.extend(f"  - {step['step']}: {step['reason']}" for step in skipped)
    if result.warnings:
        lines.append("warnings:")
        lines.extend(f"  - {warning}" for warning in result.warnings)

    for r in sorted(result.results, key=lambda guard: (guard.skipped, guard.passed)):
        exit_code = "n/a" if r.exit_code is None else str(r.exit_code)
        status = "SKIP" if r.skipped else ("PASS" if r.passed else "FAIL")
        # INT-CI-098: per-lane wall seconds ride the header additively — every
        # token above is byte-identical to the pre-INT-CI-098 line, and the
        # wall token appears only when the lane was actually timed (results
        # built outside run_all carry wall_seconds=None and render as before).
        wall = "" if r.wall_seconds is None else f"  wall={r.wall_seconds:.1f}s"
        lines += [
            "",
            "=" * 78,
            f"[{status}] {r.name}"
            f"  passed={str(r.passed).lower()}  exit_code={exit_code}"
            + (f"  skip_reason={r.skip_reason}" if r.skipped else "")
            + wall,
            "=" * 78,
        ]
        if r.warning:
            lines.append(f"warning: {r.warning}")
        if r.error:
            lines.append(f"error: {r.error}")
        body = evidence.get(r.name, r.output)
        if body:
            lines.append("--- output (untruncated) ---")
            lines.append(body.rstrip("\n"))

    return "\n".join(lines) + "\n"


def _prune_guard_logs(directory: str, keep: int | None = None) -> None:
    """Delete all but the newest *keep* guard logs. Never raises."""
    limit = GUARD_LOG_KEEP if keep is None else keep
    if limit <= 0:
        return
    try:
        names = sorted(
            name
            for name in os.listdir(directory)
            if name.startswith(GUARD_LOG_PREFIX) and name.endswith(GUARD_LOG_SUFFIX)
        )
    except OSError:
        return
    for name in names[:-limit]:
        try:
            os.remove(os.path.join(directory, name))
        except OSError:
            logger.debug("could not prune guard log %s", name)


def write_guard_log(
    workdir: str, result: Tier1Result, full_outputs: dict[str, str] | None = None
) -> str:
    """Persist the complete run log for *result*; return the log file path.

    One timestamped file per run plus retention pruning. *full_outputs*
    supplies untruncated output per guard name (see GuardManager). Raises on
    a write failure (uncreatable directory, permission/disk errors) — the
    caller ``GuardManager._persist_run_log`` is what makes the whole thing
    best-effort and non-fatal.
    """
    directory = guard_log_dir(workdir)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, _guard_log_name())
    content = _bound_guard_log(_guard_log_content(workdir, result, full_outputs))
    with open(path, "w", encoding="utf-8", errors="replace") as f:
        f.write(content)
    _prune_guard_logs(directory)
    return path


class GuardManager:
    """Run static checks against staged changes."""

    def __init__(
        self,
        workdir: str = ".",
        config: dict[str, Any] | None = None,
        scope: str = "staged",
        *,
        grade_full_tree: bool = False,
        persist_log: bool = True,
        scan_root: str | None = None,
        quality_async: bool = False,
    ) -> None:
        self.workdir = os.path.abspath(workdir)
        self.scan_root = os.path.abspath(scan_root) if scan_root else self.workdir
        if not os.path.isdir(self.scan_root):
            raise ValueError(f"scan root is not a directory: {self.scan_root}")
        # Change scope (EVID-002): "staged" is the index (today's behaviour,
        # byte for byte); "working-tree" is the union of staged, unstaged and
        # non-ignored untracked files, collected read-only; "tree" is every
        # tracked file, independent of the current change set. Keyword-only and
        # defaulting to "staged" so every existing caller — judge, worktree
        # manager, MCP server, pipeline — keeps today's semantics.
        if scope not in ("staged", "working-tree", "tree"):
            raise ValueError("scope must be 'staged', 'working-tree', or 'tree'")
        self.scope = scope
        # EVID-003: the run log (DF-018) is written INSIDE the graded tree, so
        # a caller whose contract is "do not mutate the repository being
        # graded" (the ephemeral judge) turns it off here. Keyword-only and
        # defaulting True so every existing caller keeps writing the log.
        self.persist_log = persist_log
        # PERF-1: when True (the pre-commit hook), the repo-owned quality
        # producer is launched detached instead of run to completion, so a slow
        # measurement never delays the commit. Fresh numbers are still produced
        # before push by `gitreins quality-ensure` (the pre-push hook).
        self._quality_async = bool(quality_async)
        if config is None:
            config = _load_guard_config(self.workdir)
        self.config = config
        # DF-GITREINS-POC-55: one nice policy for every external scanner this
        # run spawns (env > guards.scanner_nice > default 10; 0 = off). Resolved
        # once per run — the availability probe is cached per (level, PATH) —
        # and reported per lane in GuardResult.nice_note.
        self._nice = scanner_nice.policy(config)
        guards_cfg = self.config.get("guards", {})
        self._enabled = {
            "secrets": guards_cfg.get("secrets", True),
            "lint": guards_cfg.get("lint", True),
            "tests": guards_cfg.get("tests", True),
            "trace": guards_cfg.get(
                "trace", False
            ),  # opt-in; this repo enables it in .gitreins/config.yaml
            "dead_code": guards_cfg.get("dead_code", False),  # opt-in: Python-only, can be noisy
            "skylos": guards_cfg.get("skylos", False),  # opt-in: needs pip install
            "static_analysis": guards_cfg.get("static_analysis", False),  # opt-in: type checkers
            "lsp": guards_cfg.get("lsp", False),  # opt-in: LSP servers
            "security_scan": guards_cfg.get("security_scan", {}).get(
                "enabled", False
            ),  # opt-in: Antares CVE scanner
        }
        self._static_tools = guards_cfg.get("static_analysis_tools", {})
        self._lsp_tools = guards_cfg.get("lsp_tools", ["pylsp"])
        # LSP timeouts (seconds). None = language-aware defaults
        # (clangd/cpp repos get 300s init / 120s per-file automatically).
        lsp_cfg = guards_cfg.get("lsp_timeouts", {})
        self._lsp_init_timeout: float | None = lsp_cfg.get("init")
        self._lsp_per_file_timeout: float | None = lsp_cfg.get("per_file")

        # Data-protection policy (GR-146). Resolved once per run from the same
        # top-level `data_protection:` block the Tier-1 judge pipeline reads, so
        # the guard and the verdict can never disagree. A malformed policy is
        # NOT swallowed: the lane reports it as a FAIL naming the offending key
        # (AC3) instead of silently running with a broadened default.
        dp_block = config.get("data_protection") if isinstance(config, dict) else None
        self._data_protection_enabled = (
            isinstance(dp_block, dict) and dp_block.get("enabled") is True
        )
        self._data_protection_error = ""
        try:
            self._data_protection = _build_data_protection_policy(
                config if isinstance(config, dict) else {}
            )
        except DataProtectionConfigError as exc:
            self._data_protection = DataProtectionPolicy.default()
            self._data_protection_error = str(exc)
        # None until the data-protection lane runs; holds the lane's
        # DataProtectionResult afterwards (redaction re-reads it).
        self._data_protection_result: DataProtectionResult | None = None

        # DF-018: untruncated guard outputs for the persisted run log. The
        # guard results keep their own bounded output (what the console
        # summary and the pipeline's step-evidence bounding consume); this
        # map is only read by write_guard_log, so the raw evidence — the
        # full pytest traceback — survives the run.
        self._full_outputs: dict[str, str] = {}

        # Test mode: "full" (default) or "diff"
        self._test_mode = str(guards_cfg.get("test_mode", "full"))

        # Whole-tree grading opt-in (DF-GITREINS-POC-11). Keyword-only in
        # __init__, default False so every existing caller — judge, worktree
        # manager, MCP server, pipeline subprocess — keeps today's behavior
        # byte for byte. When True, a clean tree no longer vacates the tests
        # and lint lanes: the full test_command runs and the linter grades
        # the whole tree instead of returning the TRUST-001 skips. The CLI
        # sets it from `gitreins guard --full`.
        self._grade_full_tree = bool(grade_full_tree)

        # Run the full test_command even when nothing is staged (AUDIT-GAP-002 /
        # GR-GAP-009): chained suites (e.g. totalstack ACM parity) otherwise
        # never execute on clean-tree guard runs → vacuous green audits.
        self._test_on_clean = guards_cfg.get("test_on_clean", False)
        # TRUST-001: when a substantive gate (lint/tests/lsp) does no work, the
        # run is a DEGRADED pass. Exit 0 is kept ONLY when this flag is true;
        # the code-level default is False (fail loud) while `gitreins init`
        # writes allow_skips: true for ergonomic first commits on a fresh repo.
        self._allow_skips = bool(guards_cfg.get("allow_skips", False))
        # Test timeout in seconds (default: 1200s). GR-001 / DF-WARPFS-180:
        # the 180s source default cut real ~5-20min suites off mid-run on
        # config-less call paths, so the deployed pipx venv carried a
        # hand-applied "INTERIM UNBLOCK" patch raising it to 1200 as a
        # stopgap. Landing 1200 here upstream retires that hand-patch:
        # config-less repos keep the deployed interim behavior, and
        # configured repos now get their real values on the task-complete
        # judge path too (cli passes load_config(workdir) as guard_config).
        # Still coerced to int — string config values like '300s' crash
        # subprocess.run(timeout=...) with a TypeError (GR-GAP-028,
        # Kobayashi-Maru ticks 240-242).
        self._test_timeout = _coerce_timeout(
            guards_cfg.get("test_timeout", DEFAULT_TEST_TIMEOUT),
            "test_timeout",
            DEFAULT_TEST_TIMEOUT,
        )
        # Hook timeout in seconds (default: 300s) — overall guard budget (GR-064e).
        # Same coercion as test_timeout: a string here breaks the _timed_out()
        # monotonic comparison with a TypeError.
        explicit_hook_timeout = guards_cfg.get("hook_timeout") is not None
        self._hook_timeout = _coerce_timeout(
            guards_cfg.get("hook_timeout", 300), "hook_timeout", 300
        )
        # A hook budget at or below the tests arm can never finish: the tests arm
        # is allowed to run to test_timeout, so the overall budget dies first and
        # the run ends in the GR-140 timeout path — which reports passed=True and
        # says "commit allowed to proceed (fail-open)" while the arms that never
        # ran (build, lint, dead-code) were never checked at all.
        #
        # Measured 2026-11-03 in the scheduler repo: test_timeout 900, hook_timeout
        # unset (300 default). The commit printed
        #   "Tier 1 Guards: PASS" beside "go_tests - FAIL"
        # and landed. An audit of the fleet's 695 gitreins configs that day found
        # 575 (83%) in the same shape — mostly test_timeout 900/1800 with an
        # implicit 300 hook budget, plus explicit pairs like 1800/1800.
        #
        # The IMPLICIT budget (no hook_timeout key) is therefore DERIVED, not
        # merely warned about: an impossible default pair is corrected to
        # test_timeout + slack, and the correction is loud, because silently
        # accepting it is what made the gate lie.
        #
        # An EXPLICIT hook_timeout is HONORED as configured (QA-GITREINS-REVIEW-1).
        # Deriving over an operator's explicit value made the knob un-settable: a
        # repo that deliberately configures a short budget — or a test that grades
        # the timeout path — could never observe it, because the manager silently
        # replaced it. The pair is still warned about loudly, and the timeout
        # early-return no longer launders a failed arm into PASS (see
        # `_timeout_result`), so honoring the value cannot turn a red arm green.
        if self._hook_timeout <= self._test_timeout:
            if explicit_hook_timeout:
                print(
                    f"WARN: hook_timeout={self._hook_timeout}s <= test_timeout="
                    f"{self._test_timeout}s in {self.workdir}: honoring the explicit "
                    f"hook_timeout, so a run can be cut off before the tests arm "
                    f"finishes. Set guards.hook_timeout above guards.test_timeout "
                    f"to keep the whole battery inside the budget.",
                    file=sys.stderr,
                )
            else:
                derived = self._test_timeout + HOOK_TIMEOUT_SLACK
                print(
                    f"WARN: hook_timeout={self._hook_timeout}s <= test_timeout="
                    f"{self._test_timeout}s in {self.workdir}: the guard would be cut "
                    f"off mid-run and report a fail-open PASS. Raising this run's "
                    f"budget to {derived}s — set guards.hook_timeout above "
                    f"guards.test_timeout to fix it at the source.",
                    file=sys.stderr,
                )
                self._hook_timeout = derived

        # Project type detection — every marker query comes from
        # engine.lang_detect, the single source of truth shared with the
        # judge's Tier 1 pipeline and `gitreins init`, so the gate and the
        # verdict can never disagree about what language this repo is
        # (DF-GITREINS-POC-16). Signatures only (no extension fallback): the
        # Go/Rust guards need a real ecosystem marker, not an inferred one.
        signatures = lang_detect.signature_languages(self.workdir)
        self._is_go = "go" in signatures
        self._go_guards = guards_cfg.get("go", {})
        self._is_ruby = "ruby" in signatures
        self._is_php = "php" in signatures
        self._is_cpp = (
            "cpp" in signatures
            or "c" in signatures
            or os.path.isfile(os.path.join(self.workdir, "compile_commands.json"))
            or any(f.endswith(lang_detect.CPP_SOURCE_SUFFIXES) for f in self.changed_files)
        )
        self._is_rust = "rust" in signatures
        self._has_sql = any(f.endswith(".sql") for f in self.changed_files) or os.path.isdir(
            os.path.join(self.workdir, "migrations")
        )

    @property
    def changed_files(self) -> list[str]:
        """The change set this manager grades, per the selected scope.

        Read on demand rather than cached at construction: a retry (or a
        sibling step that just wrote a file) must see the current set.
        ``staged`` is the index — exactly what the guard has always graded.
        """
        if self.scope == "working-tree":
            return _get_working_tree_files(self.workdir)
        if self.scope == "tree":
            return sorted(_worktree_tracked_paths(self.workdir))
        return _get_staged_files(self.workdir)

    def _scope_files_or_none(self) -> list[str] | None:
        """The scope's file list for delegated discovery, or ``None`` when staged.

        ``None`` keeps the delegated helpers' own staged discovery — the Go
        guards' historical wording ("No Go files staged") and the test
        discovery's linked-worktree behaviour — byte for byte; the
        ``working-tree`` and ``tree`` scopes hand them their collected sets.
        """
        return self.changed_files if self.scope in ("working-tree", "tree") else None

    def _go_scope_files_or_none(self) -> list[str] | None:
        """The Go lanes' file scope for this run, or ``None`` for staged discovery.

        DF-GITREINS-POC-42: the Go lanes were handed ``None`` for every scope
        except ``working-tree``, so they ran their own ``git diff --cached``
        discovery. Under ``--full`` (``grade_full_tree``) that graded the INDEX
        while the run advertised the whole tree — an empty index made all three
        lanes return a silent pass over a Go tree that does not compile.
        Precedence, in order:

        1. explicit ``tree`` and ``working-tree`` scopes hand over their
           collected sets;
        2. a non-empty staged ``.go`` set keeps ``None`` — the lanes then do
           their own index discovery byte for byte, which is exactly what the
           pre-commit hook grades;
        3. otherwise, under ``grade_full_tree``, the whole-tree Go listing.

        ``_scope_files_or_none`` is deliberately left alone: the Python test
        discovery reads it too, and that caller's contract is unchanged.
        """
        if self.scope == "tree":
            return _tracked_go_files(self.workdir)
        if self.scope == "working-tree":
            return self.changed_files
        if any(f.endswith(".go") for f in self.changed_files):
            return None
        if self._grade_full_tree:
            return _tree_go_files(self.workdir)
        return None

    def _timed(self, lane: Callable[[], GuardResult]) -> GuardResult:
        """Run one guard lane and stamp its wall-clock seconds (INT-CI-098).

        The per-lane duration is recorded nowhere else — the run-log header
        carried no wall and neither does any other surface — so a verdict
        could not say how long ``go_tests`` actually took (INT-CI-093's
        180s-vs-1200s attribution gap). Rounded to milliseconds: guard
        budgets are second-scale and a stable 3-dp value keeps the persisted
        verdict byte-comparable across runs.
        """
        started = perf_counter()
        result = lane()
        return replace(result, wall_seconds=round(perf_counter() - started, 3))

    def run_all(self, force_dead_code: bool = False) -> Tier1Result:
        """Run all enabled Tier 1 guards.

        For Go projects, the Python-specific guards (lint, tests, dead_code)
        are skipped in favor of Go-native equivalents (go vet, go test, go build).

        Args:
            force_dead_code: If True, enable dead_code guard regardless of config.
                             Used by CLI --dead-code flag and MCP dead_code param.

        The overall guard run is bounded by hook_timeout (default 120s). If the
        total elapsed time exceeds this budget, remaining checks are skipped and a
        warning is issued — the guard \"fails open\" to prevent blocking commits
        indefinitely (GR-064e).
        """
        start = time.monotonic()
        results: list[GuardResult] = []
        warnings: list[str] = []
        # Fresh evidence map per run — write_guard_log reads it (DF-018).
        self._full_outputs = {}

        def _timed_out() -> bool:
            return (time.monotonic() - start) >= self._hook_timeout

        def _finalize(result: Tier1Result) -> Tier1Result:
            """Persist the full run log (best-effort) on EVERY exit path.

            DF-018: the console summary is deliberately bounded, so the raw
            evidence has to outlive the run. Persistence never changes the
            verdict — a write failure is recorded in ``extra`` (the CLI
            prints the reason instead of a path) and the result is returned
            untouched.

            EVID-003: ``persist_log=False`` (the ephemeral judge) skips the
            write entirely — the log lives inside the graded tree, and that
            caller's contract is not to leave anything there. The skip is
            recorded so the absence of a ``guard_log`` path is attributable
            rather than a silent gap.
            """
            if self.persist_log:
                self._persist_run_log(result)
            else:
                result.extra["guard_log_skipped"] = "persist_log=False"
            return result

        if self._enabled["secrets"]:
            results.append(self._timed(self._check_secrets))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["trace"]:
            results.append(self._timed(self._check_trace))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        # GR-146: the data-protection lane runs immediately AFTER secrets.
        # Credentials are the fail-closed gate; this lane is opt-in and must
        # never run ahead of, or interfere with, the secrets scanner. It runs
        # when the operator enabled it — and when the block is MALFORMED, so a
        # bad policy fails loudly here instead of being silently ignored.
        if self._data_protection_enabled or self._data_protection_error:
            results.append(self._timed(self._check_data_protection))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["lint"] and not self._is_go:
            results.append(self._timed(self._check_lint))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["tests"] and not self._is_go:
            results.append(self._timed(self._check_tests))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        dead_code_enabled = self._enabled["dead_code"] or force_dead_code
        if dead_code_enabled and not self._is_go:
            results.append(self._timed(self._check_dead_code))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["skylos"]:
            results.append(self._timed(self._check_skylos))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["static_analysis"]:
            results.append(self._timed(self._check_static_analysis))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled["lsp"] and not self._is_go:
            results.append(self._timed(self._check_lsp))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._enabled.get("security_scan", False):
            results.append(self._timed(self._check_security_scan))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        # GR-156: the staged security review lane runs only when the
        # top-level `security_review:` block opts in (mode staged|full).
        # mode "off" — the shipped default and the value for every config
        # that predates GR-156 — runs NO step here, so guard output is
        # behavior-identical to before (AC1).
        from engine.config import SecurityReviewConfig

        sr_mode = SecurityReviewConfig.from_dict(
            self.config.get("security_review")
            if isinstance(self.config.get("security_review"), dict)
            else None
        ).mode
        if sr_mode != "off":
            results.append(self._timed(self._check_security_review))
            if _timed_out():
                warnings.append(
                    f"Guard timed out after {self._hook_timeout}s "
                    f"(hook_timeout). Remaining checks did not run — the run is "
                    f"DEGRADED, not a pass (GR-169)."
                )
                return _finalize(self._timeout_result(results, warnings))

        if self._is_go:
            if self._go_guards.get("build", True):
                results.append(self._timed(self._check_go_build))
                if _timed_out():
                    warnings.append(
                        f"Guard timed out after {self._hook_timeout}s "
                        f"(hook_timeout). Remaining checks did not run — the run is "
                        f"DEGRADED, not a pass (GR-169)."
                    )
                    return _finalize(self._timeout_result(results, warnings))
            if self._go_guards.get("lint", True):
                results.append(self._timed(self._check_go_lint))
                if _timed_out():
                    warnings.append(
                        f"Guard timed out after {self._hook_timeout}s "
                        f"(hook_timeout). Remaining checks did not run — the run is "
                        f"DEGRADED, not a pass (GR-169)."
                    )
                    return _finalize(self._timeout_result(results, warnings))
            if self._go_guards.get("tests", True):
                results.append(self._timed(self._check_go_tests))
                if _timed_out():
                    warnings.append(
                        f"Guard timed out after {self._hook_timeout}s "
                        f"(hook_timeout). Remaining checks did not run — the run is "
                        f"DEGRADED, not a pass (GR-169)."
                    )
                    return _finalize(self._timeout_result(results, warnings))

        spec_alignment_cfg = self.config.get("spec_alignment", {})
        if isinstance(spec_alignment_cfg, dict) and spec_alignment_cfg.get("enabled") is True:
            spec_result = self._timed(lambda: self._check_spec_alignment(spec_alignment_cfg))
            results.append(spec_result)
            self._full_outputs[spec_result.name] = spec_result.output or spec_result.error

        quality_cfg = self.config.get("quality", {})
        if isinstance(quality_cfg, dict) and quality_cfg.get("enabled") is True:
            from engine.config import QualityConfig
            from engine.quality_metrics import (
                format_quality_snapshot,
                quality_blocks,
                read_quality_snapshot,
            )

            # GR-143, one authority per run: the guard is the run's FIRST
            # surface, so this call runs the repo producer once and seeds the
            # process-wide snapshot cache; judge, doctor, CLI and MCP in the
            # same run read that cached snapshot. If a surface already
            # computed it (MCP guard.run then judge on one server), the guard
            # reuses those numbers and never re-runs the producer — every
            # surface in the run reports the same snapshot.
            # INT-CI-098: the lane's real cost is the producer run inside
            # read_quality_snapshot, so the timing window covers the whole
            # block, not just the GuardResult construction.
            quality_started = perf_counter()
            snapshot = read_quality_snapshot(
                self.workdir, QualityConfig.from_dict(quality_cfg), async_run=self._quality_async
            )
            self._quality_snapshot = snapshot
            quality_text = format_quality_snapshot(snapshot)
            results.append(
                GuardResult(
                    name="quality",
                    passed=not quality_blocks(snapshot),
                    output=quality_text,
                    warning=quality_text if snapshot.get("status") == "unavailable" else "",
                    wall_seconds=round(perf_counter() - quality_started, 3),
                )
            )

        passed = all(r.passed for r in results)
        extra = {
            "test_mode": self._test_mode,
            **(
                {"quality_snapshot": self._quality_snapshot}
                if hasattr(self, "_quality_snapshot")
                else {}
            ),
            # EVID-002: how many files the selected scope held, so the evidence
            # document can distinguish a clean 200-file run from a vacuous pass
            # over an empty change set.
            "changed_count": len(self.changed_files),
            # DF-GITREINS-POC-11: the CLI reads this for the whole-tree mode
            # note ("test mode: full, whole tree"); library callers can use
            # it to distinguish a whole-tree run from a staged run.
            "grade_full_tree": self._grade_full_tree,
            # TRUST-001: the CLI turns these into the DEGRADED PASS line and
            # the exit-code policy; library/MCP callers read them without
            # having to re-derive skips from the per-guard results.
            "allow_skips": self._allow_skips,
            # GR-156: per-stage security review status when the lane ran.
            **(
                {"security_review": self._security_review_summary}
                if hasattr(self, "_security_review_summary")
                else {}
            ),
        }
        if self._data_protection_result is not None:
            dp = self._data_protection_result
            # Machine-readable half of the lane (AC5): counts + redacted
            # findings ride in Tier1Result.extra so the CLI, MCP and the judge
            # verdict can consume them without re-running detection.
            extra["data_protection"] = {
                "blocked": dp.blocked_count,
                "warned": dp.warned_count,
                "suppressed": dp.suppressed_count,
                "scanned_files": dp.scanned_files,
                "findings": list(dp.findings),
            }
        if self._test_mode == "diff" and self._enabled.get("tests"):
            changed = self.changed_files
            # DF-GITREINS-POC-67: _discover_test_targets returns None for the
            # REAL full-suite fallback (no change set, or a force-full file
            # changed) and [] when the changed sources map to zero test files
            # — the lane then SKIPS. Collapsing both into test_targets=None
            # made the banner and the run log claim "full suite — safety
            # trigger" for runs where the full suite never ran. The extra
            # ``test_scope`` key carries the distinction; test_targets keeps
            # its historical count/None shape for existing consumers.
            targets = _discover_test_targets(self.workdir, self._scope_files_or_none())
            if targets:
                extra["test_targets"] = len(targets)
                extra["staged_count"] = len(changed)
            elif targets is not None:
                # [] — no test files map to the changed sources: skip, not
                # a full suite.
                extra["test_targets"] = None
                extra["test_scope"] = "no-match"
            elif changed or _get_worktree_changed_files(self.workdir):
                # None with a non-empty change set — a force-full glob fired;
                # the lane really runs the full suite.
                extra["test_targets"] = None
                extra["test_scope"] = "full-fallback"
            elif self._test_on_clean or self._grade_full_tree:
                # No change set, but the lane runs the full command by design
                # (test_on_clean / --full); legacy rendering applies.
                extra["test_targets"] = None
            else:
                # Empty change set — the lane skips ("no staged files"); the
                # run must not claim the full suite either.
                extra["test_targets"] = None
                extra["test_scope"] = "no-changes"
        result = _finalize(
            Tier1Result(passed=passed, results=results, extra=extra, warnings=warnings)
        )
        result.extra["degraded"] = result.degraded
        result.extra["skipped_steps"] = result.skipped_steps
        return result

    def _check_spec_alignment(self, raw_config: dict[str, Any]) -> GuardResult:
        """Run the opt-in Auger adapter over the index diff only (GR-154)."""
        from engine.config import SpecAlignmentConfig
        from engine.spec_alignment import run_checker

        try:
            cfg = SpecAlignmentConfig.from_dict(raw_config)
            outcome = run_checker(
                self.workdir,
                command=cfg.command,
                endpoint=cfg.endpoint,
                spec_root=cfg.spec_root,
                mode=cfg.mode,
                missing_checker=cfg.missing_checker,
                timeout=cfg.timeout,
                protocol_version=cfg.protocol_version,
                min_checker_version=cfg.min_checker_version,
            )
        except (
            Exception
        ) as exc:  # a malformed optional gate must be visible, not fatal to the harness
            return GuardResult(
                name="spec_alignment",
                passed=False,
                error=f"spec alignment: {type(exc).__name__}",
            )
        return GuardResult(
            name="spec_alignment",
            passed=outcome.passed,
            output=outcome.output,
            error=outcome.error,
            warning=outcome.warning,
            exit_code=outcome.exit_code,
            skipped=outcome.missing_checker and outcome.passed,
            skip_reason="checker missing" if outcome.missing_checker and outcome.passed else "",
        )

    def _timeout_result(self, results: list[GuardResult], warnings: list[str]) -> Tier1Result:
        """Build the Tier1Result for a hook_timeout early-return (GR-140).

        Every timeout exit shares the normal exit's ``extra`` contract: the
        CLI's DEGRADED / exit-code policy (TRUST-001) reads ``allow_skips``
        from it, and MCP/library callers read ``test_mode`` and
        ``grade_full_tree``.

        GR-169: a run that never finished grading the tree is DEGRADED, not a
        pass. ``passed`` used to be the AND of the arms that happened to run,
        so a budget that expired before the tests arm reported PASS — a guard
        that times out and reports PASS is worse than no guard. The result now
        carries ``extra["timeout"]`` (the guard whose arm consumed the budget,
        the budget itself, and a reason naming both), ``passed=False``, and
        ``degraded`` true through the marker, which the CLI turns into exit 2
        whatever ``guards.allow_skips`` says.
        """
        guard = _step_id(results[-1].name) if results else "guard"
        budget = self._hook_timeout
        reason = (
            f"{guard} exceeded the {budget}s hook_timeout budget; the remaining "
            "checks did not run, so this run is not evidence the tree passes"
        )
        return Tier1Result(
            passed=False,
            results=results,
            extra={
                "test_mode": self._test_mode,
                "grade_full_tree": self._grade_full_tree,
                "allow_skips": self._allow_skips,
                "timeout": {
                    "guard": guard,
                    "budget_seconds": budget,
                    "reason": reason,
                },
            },
            warnings=warnings,
        )

    def _remember_full_output(self, name: str, output: str) -> None:
        """Keep an untruncated guard output for the persisted run log (DF-018).

        Called BEFORE the guard's own 2000-char cap, so the log carries the
        complete traceback while the guard result stays bounded for the
        console.
        """
        self._full_outputs[name] = output

    def _persist_run_log(self, result: Tier1Result) -> None:
        """Write the full run log and record its path (or the failure) in extra.

        BEST-EFFORT and NON-FATAL (DF-018): a missing/unwritable
        ``.gitreins/``, a permission error or a full disk must never raise
        out of a guard run, and must never alter the verdict. The reason is
        surfaced through ``extra['guard_log_error']`` instead, which the CLI
        prints in place of a path.
        """
        try:
            logged_result, logged_outputs = self._redacted_for_artifact(result)
            path = write_guard_log(self.workdir, logged_result, logged_outputs)
        except Exception as exc:  # noqa: BLE001 — best-effort by contract
            logger.warning("guard run log not written: %s", exc)
            result.extra["guard_log_error"] = str(exc)
            return
        result.extra["guard_log"] = path

    def _redacted_for_artifact(self, result: Tier1Result) -> tuple[Tier1Result, dict[str, str]]:
        """Scrub the run log's text with the data-protection policy (AC5).

        The on-disk log is a machine-readable artifact built from EVERY lane's
        output, so a value one lane printed (a pytest traceback echoing a
        fixture, a lint snippet) would otherwise survive there even when the
        data-protection lane itself is clean. ``preserve`` is a no-op by
        contract; a disabled policy returns the run untouched.
        """
        policy = self._data_protection
        if not policy.active:
            return result, self._full_outputs
        redacted_results = [
            replace(
                r,
                output=policy.redact_text(r.output),
                error=policy.redact_text(r.error),
                warning=policy.redact_text(r.warning),
            )
            for r in result.results
        ]
        full_outputs = {name: policy.redact_text(body) for name, body in self._full_outputs.items()}
        return replace(result, results=redacted_results), full_outputs

    @property
    def test_mode(self) -> str:
        return self._test_mode

    def _spawn_argv(self, argv: list[str]) -> list[str]:
        """*argv* behind this run's scanner nice prefix (DF-GITREINS-POC-55).

        The single place the guard decides a spawned scanner's priority: every
        external scanner lane (gitleaks, ruff, golangci-lint, LSP) goes through
        here or through an equivalent call, so the policy cannot drift lane by
        lane. The prefix is withheld when the program itself is not on PATH —
        ``nice`` execs its argv, so a miss inside a prefix would surface as
        exit 127 text instead of the FileNotFoundError each lane uses to report
        a tool as *unavailable*.
        """
        prefix, _note = scanner_nice.argv_prefix(self._nice.level, argv[0])
        return [*prefix, *argv] if prefix else list(argv)

    def _nice_note(self, program: str) -> str:
        """Evidence line for a scanner spawned as *program* — ``""`` otherwise.

        ``""`` covers both "the knob is off" and "this tool is not on PATH"
        (nothing was spawned, so nothing may be claimed about its priority).
        """
        _prefix, note = scanner_nice.argv_prefix(self._nice.level, program)
        return note

    def _check_trace(self) -> GuardResult:
        """Validate repository trace markers over the configured text surfaces."""
        full = self._grade_full_tree or self.scope == "tree"
        changed_files = self.changed_files
        if not full:
            untracked = subprocess.run(
                ["git", "-C", self.workdir, "ls-files", "--others", "--exclude-standard"],
                capture_output=True,
                text=True,
            )
            if untracked.returncode == 0:
                changed_files = sorted(set(changed_files) | set(untracked.stdout.splitlines()))
        if not full and not changed_files:
            return GuardResult(
                name="trace",
                passed=True,
                output="no changed files in scope",
                skipped=True,
                skip_reason=(
                    "no files in scope" if self.scope == "working-tree" else "no staged files"
                ),
                graded_scope="diff",
            )
        cutoff = None
        if full:
            head_date = subprocess.run(
                ["git", "-C", self.workdir, "show", "-s", "--format=%cs", "HEAD"],
                capture_output=True,
                text=True,
            )
            if head_date.returncode == 0 and head_date.stdout.strip():
                cutoff = head_date.stdout.strip()
        findings = validate_trace_markers(
            self.workdir, full=full, changed_files=changed_files, scope=self.scope, cutoff=cutoff
        )
        if findings:
            output = "\n".join(finding.render() for finding in findings)
            return GuardResult(
                name="trace",
                passed=False,
                output=output,
                error=f"{len(findings)} ch:trace marker violation(s)",
                graded_scope="full repository trace surfaces",
            )
        return GuardResult(
            name="trace",
            passed=True,
            output="all discovered markers valid",
            graded_scope="full repository trace surfaces",
        )

    def _check_secrets(self) -> GuardResult:
        """Scan the selected change scope for secrets using gitleaks or built-in scanner."""
        if self.scope == "working-tree":
            # gitleaks' `protect --staged` grades the INDEX only, so it cannot
            # see unstaged or untracked files — the whole point of this scope.
            # `detect --no-git` would see everything (a superset, with every
            # pre-existing tree secret attached to this run). Grade exactly the
            # scope instead with the built-in provider-pattern scanner, and
            # NAME gitleaks as skipped-FOR-THIS-SCOPE so "clean" is never read
            # as "both scanners ran" (TRUST-003) — and so the label is not the
            # missing-binary one, which sent REVIEW-GITREINS-026 hunting a
            # gitleaks install that was present all along.
            result = self._builtin_secrets_scan(files=self.changed_files)
            return replace(
                result,
                scanners=((GITLEAKS_SCANNER, SCANNER_NOT_RUN_SCOPE), *result.scanners),
            )

        # DF-027: `--full` grades the WHOLE TREE. `protect --staged` grades the
        # index, so a credential that is already COMMITTED was invisible to the
        # advertised whole-tree gate: `gitreins guard --full` printed
        # "secrets — clean" and exited 0 while the same tree under
        # `--scope working-tree` exited non-zero. Same defect class as
        # DF-GITREINS-POC-42 (the Go lanes graded the index under --full).
        # Checked AFTER the working-tree scope: `--scope` selects the change
        # set, `--full` selects how much of the tree is graded, and an explicit
        # scope is the narrower, caller-chosen set — unchanged behaviour.
        if self._grade_full_tree:
            return self._check_secrets_full_tree()

        # Try gitleaks first
        try:
            # DF-GITREINS-POC-55: gitleaks is a spawned external scanner, so it
            # runs behind the run's nice policy (default `nice -n 10`). The
            # prefix is withheld when gitleaks itself is not on PATH: `nice`
            # EXECS its argv, so a prefixed argv with a missing program exits
            # 127 with stderr text instead of raising FileNotFoundError — the
            # signal the GR-GAP-043 fallback below keys on. That fallback (and
            # its install hint) therefore keeps working verbatim.
            nice_prefix, nice_note = scanner_nice.argv_prefix(self._nice.level, "gitleaks")
            cmd = [
                *nice_prefix,
                "gitleaks",
                "protect",
                "--staged",
                "--source",
                ".",
                "--verbose",
                "--no-banner",
            ]
            config_path = os.path.join(self.workdir, ".gitleaks.toml")
            if os.path.isfile(config_path):
                cmd.extend(["--config", config_path])
            # A separate variable: this local shadows the method's GuardResult
            # return shape on purpose, and mypy otherwise reads the reuse as a
            # CompletedProcess-assigned-to-GuardResult conflict.
            gitleaks_result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                cwd=self.workdir,
                errors="replace",
                env=_sanitized_env(),
            )
            if gitleaks_result.returncode == 0:
                # gitleaks clean — ALSO run the built-in scanner. gitleaks'
                # default rules carry entropy thresholds that skip low-entropy
                # keys (e.g. an AKIA-prefixed key in test fixtures), and the
                # built-in scanner catches provider patterns without that
                # filter (GR-GAP-005). gitleaks OR builtin must both be clean.
                builtin = self._builtin_secrets_scan()
                scanners = ((GITLEAKS_SCANNER, SCANNER_CLEAN), *builtin.scanners)
                if not builtin.passed:
                    return replace(builtin, scanners=scanners, nice_note=nice_note)
                # REVIEW-GITREINS-027: keep the pass auditable — a
                # guards.sensitive_paths.allow suppression the built-in scan
                # applied under a clean gitleaks run is echoed here, never
                # swallowed by the one-line "gitleaks: clean" summary.
                override_lines = [
                    ln
                    for ln in builtin.output.splitlines()
                    if ln.startswith(_SENSITIVE_OVERRIDE_PREFIX)
                ]
                clean_output = "gitleaks: clean" + (
                    "\n" + "\n".join(override_lines) if override_lines else ""
                )
                return GuardResult(
                    name="secrets",
                    passed=True,
                    output=clean_output,
                    scanners=scanners,
                    nice_note=nice_note,
                )
            else:
                # gitleaks found something — do NOT short-circuit (DF-016).
                # The built-in cross-check still runs and its findings are
                # merged into the output: gitleaks' verbose dump carries
                # File:/Line: pairs but no human-readable labels, so a
                # low-entropy key it skipped (e.g. a ghp_ token behind a
                # decoy-first sk- key) would otherwise vanish from the
                # report. The result stays failed until BOTH scanners are
                # clean — reporting-completeness only, no weakening.
                builtin = self._builtin_secrets_scan()
                gitleaks_output = gitleaks_result.stdout + gitleaks_result.stderr
                output = gitleaks_output
                if not builtin.passed:
                    output = _merge_secret_findings(output, builtin.output)
                # DF-GITREINS-POC-54: a config/load failure is not a finding. The
                # leg still FAILS (fail-closed) but the message names the broken
                # CONFIG and the offending pattern instead of implying a secret
                # was found — 'reported findings' sent operators hunting a
                # nonexistent secret while NO scan had run at all.
                config_error = self._gitleaks_config_error(gitleaks_output)
                if config_error is not None:
                    return GuardResult(
                        name="secrets",
                        passed=False,
                        output=output,
                        exit_code=gitleaks_result.returncode,
                        scanners=(
                            (GITLEAKS_SCANNER, scanner_config_error_status(config_error)),
                            *builtin.scanners,
                        ),
                        nice_note=nice_note,
                    )
                # TRUST-003 (AC2): name which scanner raised the finding and
                # what the other one saw — 'fail' alone was ambiguous.
                gitleaks_status = self._gitleaks_failure_status(output)
                return GuardResult(
                    name="secrets",
                    passed=False,
                    output=output,
                    exit_code=gitleaks_result.returncode,
                    scanners=((GITLEAKS_SCANNER, gitleaks_status), *builtin.scanners),
                    nice_note=nice_note,
                )
        except FileNotFoundError:
            # GR-GAP-043: the missing-gitleaks case must be VISIBLE, not a
            # silent debug line — AGENTS.md hardcodes $HOME/go/bin on PATH,
            # so a user without gitleaks there gets no hint otherwise.
            expected = os.path.join(os.path.expanduser("~"), "go", "bin", "gitleaks")
            result = self._builtin_secrets_scan()
            hint = (
                f"gitleaks not found at expected path {expected} — using the "
                "built-in secrets scanner instead. Install gitleaks "
                "(e.g. 'go install github.com/gitleaks/gitleaks/v8@latest') "
                "for full secret coverage."
            )
            logger.debug(hint)
            # TRUST-003: an absent scanner is NAMED, not silently implied —
            # the console line then reads "clean (builtin cross-check;
            # gitleaks not on PATH)".
            return replace(
                result,
                warning=hint,
                scanners=((GITLEAKS_SCANNER, SCANNER_NOT_RUN), *result.scanners),
            )
        except Exception as e:
            logger.warning("gitleaks failed: %s — falling back to built-in scanner", e)

        return self._builtin_secrets_scan()

    def _check_secrets_full_tree(self) -> GuardResult:
        """Grade every file in the tree for secrets — the ``--full`` scope (DF-027).

        ``gitleaks protect --staged`` grades the INDEX, so a credential that is
        already COMMITTED is invisible to it. ``gitreins guard --full``
        advertised the whole tree, extended the lint and test lanes to it, and
        left the secrets lane grading the index: a tree whose HEAD added a live
        Stripe key printed ``secrets — clean (gitleaks + builtin cross-check)``
        and exited 0, while the same tree under ``--scope working-tree`` exited
        non-zero. Same defect class as DF-GITREINS-POC-42.

        Both scanners are widened, never swapped:

        * gitleaks runs ``detect --no-git --source .`` — the exact mode the
          Tier 1 judge step uses, with the SAME generated config
          (:func:`harness_scan_gitleaks_config`), so harness state
          (``.gitreins/logs``, ``.gitreins/history``) is never graded by
          either surface;
        * the built-in cross-check runs ``staged_only=False`` — the same
          whole-tree listing the judge grades, which still covers the
          low-entropy provider patterns gitleaks' entropy filter skips
          (GR-GAP-005).

        The result carries ``graded_scope`` so the console line names WHAT it
        graded (``... ; scope: working-tree``): the index-scope wording made a
        whole-tree run indistinguishable from a staged one, which is how the
        defect stayed invisible.
        """
        nice_prefix, nice_note = scanner_nice.argv_prefix(self._nice.level, "gitleaks")
        config_file = ""
        try:
            # TRUST-002 / POC-17: `detect --no-git` does not honour
            # .gitignore, so the harness's own state — and, since GR-244, the
            # generated/vendor/build trees — are allowlisted through the
            # generated config, the one renderer both whole-tree surfaces
            # use. Allowlist paths DO bind in --no-git mode (verified
            # 2026-11-22: allowlisted paths are pruned from the scanned-bytes
            # tally); what .gitignore-based exclusions never did.
            fd, config_file = tempfile.mkstemp(prefix="gitreins-gitleaks-", suffix=".toml")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(harness_scan_gitleaks_config(self.workdir))
            gitleaks_result = subprocess.run(
                [
                    *nice_prefix,
                    "gitleaks",
                    "detect",
                    "--source",
                    ".",
                    "--no-git",
                    "--verbose",
                    "--no-banner",
                    # DF-GITREINS-POC-14: --no-color keeps logrus escapes out
                    # of the captured lane output and the persisted run log.
                    "--no-color",
                    "--config",
                    config_file,
                ],
                capture_output=True,
                text=True,
                timeout=FULL_TREE_SECRETS_TIMEOUT,
                cwd=self.workdir,
                errors="replace",
                # GR-244: cap the walker's parallelism — nice deprioritizes
                # scheduling but does not bound CPU (~1010% peak measured).
                env={**_sanitized_env(), "GOMAXPROCS": str(GITLEAKS_MAX_PROCS)},
            )
        except FileNotFoundError:
            # GR-GAP-043 parity: a missing gitleaks is NAMED and hinted, and the
            # built-in scanner still grades the SAME whole-tree listing.
            expected = os.path.join(os.path.expanduser("~"), "go", "bin", "gitleaks")
            result = self._builtin_secrets_scan(staged_only=False)
            hint = (
                f"gitleaks not found at expected path {expected} — the whole "
                "tree was graded by the built-in secrets scanner instead. "
                "Install gitleaks (e.g. 'go install "
                "github.com/gitleaks/gitleaks/v8@latest') for full secret coverage."
            )
            logger.debug(hint)
            return replace(
                result,
                warning=hint,
                graded_scope=FULL_TREE_SECRETS_SCOPE,
                scanners=((GITLEAKS_SCANNER, SCANNER_NOT_RUN), *result.scanners),
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            # An unfinished walk is NOT a clean verdict, and it is NOT a reason
            # to fall back to the index either: name it, and let the built-in
            # cross-check grade the same whole-tree listing (the lane's scope
            # never narrows — that is the bug this method exists to fix).
            logger.warning("gitleaks whole-tree scan did not complete: %s", exc)
            result = self._builtin_secrets_scan(staged_only=False)
            note = (
                f"gitleaks whole-tree scan did not complete ({exc}) — the tree "
                "was still graded by the built-in cross-check over every file "
                f"in scope (timeout {FULL_TREE_SECRETS_TIMEOUT}s)."
            )
            return replace(
                result,
                warning=note,
                graded_scope=FULL_TREE_SECRETS_SCOPE,
                scanners=((GITLEAKS_SCANNER, SCANNER_NOT_RUN_TIMEOUT), *result.scanners),
            )
        finally:
            if config_file:
                with suppress(OSError):
                    os.unlink(config_file)

        gitleaks_output = gitleaks_result.stdout + gitleaks_result.stderr
        # DF-016: both scanners always run; gitleaks OR builtin must be clean.
        builtin = self._builtin_secrets_scan(staged_only=False)
        if gitleaks_result.returncode == 0:
            scanners = ((GITLEAKS_SCANNER, SCANNER_CLEAN), *builtin.scanners)
            if not builtin.passed:
                return replace(
                    builtin,
                    scanners=scanners,
                    nice_note=nice_note,
                    graded_scope=FULL_TREE_SECRETS_SCOPE,
                )
            # REVIEW-GITREINS-027: a sensitive-path override applied under a
            # clean scan is echoed, never swallowed by the one-line summary.
            override_lines = [
                ln
                for ln in builtin.output.splitlines()
                if ln.startswith(_SENSITIVE_OVERRIDE_PREFIX)
            ]
            clean_output = "gitleaks: clean (whole tree)" + (
                "\n" + "\n".join(override_lines) if override_lines else ""
            )
            return GuardResult(
                name="secrets",
                passed=True,
                output=clean_output,
                scanners=scanners,
                nice_note=nice_note,
                graded_scope=FULL_TREE_SECRETS_SCOPE,
            )

        # Findings: keep gitleaks' block verbatim and append the built-in
        # findings it does not already carry (DF-016), so the console shows
        # WHICH file:line each scanner saw.
        output = gitleaks_output
        if not builtin.passed:
            output = _merge_secret_findings(output, builtin.output)
        config_error = self._gitleaks_config_error(gitleaks_output)
        if config_error is not None:
            # DF-GITREINS-POC-54: a config/load failure is not a finding.
            return GuardResult(
                name="secrets",
                passed=False,
                output=output,
                exit_code=gitleaks_result.returncode,
                scanners=(
                    (GITLEAKS_SCANNER, scanner_config_error_status(config_error)),
                    *builtin.scanners,
                ),
                nice_note=nice_note,
                graded_scope=FULL_TREE_SECRETS_SCOPE,
            )
        return GuardResult(
            name="secrets",
            passed=False,
            output=output,
            exit_code=gitleaks_result.returncode,
            scanners=(
                (GITLEAKS_SCANNER, self._gitleaks_failure_status(gitleaks_output)),
                *builtin.scanners,
            ),
            nice_note=nice_note,
            graded_scope=FULL_TREE_SECRETS_SCOPE,
        )

    @staticmethod
    def _gitleaks_failure_status(output: str) -> str:
        """Per-scanner status for a non-zero gitleaks exit (TRUST-003).

        The count comes from gitleaks' own report when it is parseable; a
        non-zero exit whose output carries no recognizable tally is reported
        as findings-found-without-a-count rather than misreported as zero.
        """
        count = parse_gitleaks_finding_count(output)
        if count is None:
            return "reported findings (count unavailable)"
        return scanner_finding_status(count)

    @staticmethod
    def _gitleaks_config_error(output: str) -> str | None:
        """First bad pattern when gitleaks died compiling its config (POC-54).

        Returns the offending ``[allowlist] paths`` entry — or
        ``"unknown pattern"`` when the panic names none — for a config/load
        failure, and ``None`` for every other non-zero exit (a real finding, a
        missing binary, any unrelated error). Keyed on Go's regexp compile
        failure text, which only a broken pattern produces.
        """
        if not output or not any(m in output for m in _GITLEAKS_CONFIG_ERROR_MARKERS):
            return None
        for pattern_re in (_GITLEAKS_BAD_PATTERN_RE, _GITLEAKS_BAD_PATTERN_BARE_RE):
            match = pattern_re.search(output)
            if match and match.group("pattern").strip():
                return match.group("pattern")
        return "unknown pattern"

    def _builtin_secrets_scan(
        self, staged_only: bool = True, files: list[str] | None = None
    ) -> GuardResult:
        """
        Built-in secrets scanner with whitelist patterns.

        Detects likely secrets (API keys, tokens, private keys) while
        ignoring common false positives like environment variable loading,
        form field access, and credential construction.

        ``staged_only=True`` scans the staged diff (pre-commit hook path).
        ``staged_only=False`` scans the whole workdir (judge/pipeline path,
        where the changes under evaluation are already committed — DF-012).
        ``files`` grades an EXPLICIT change set instead — the guard's
        ``--scope working-tree`` scope — reading each path from the working
        tree, so unstaged and untracked content is graded while the index is
        left untouched.
        """
        # Patterns that LIKELY represent actual secrets (high confidence)
        danger_patterns = [
            # Private key blocks (SSH, SSL, PGP, PKCS#8)
            (
                r"(?i)-----BEGIN\s+(RSA|DSA|EC|OPENSSH|PGP|ENCRYPTED\s+)?\s*PRIVATE\s+KEY(\s+BLOCK)?",
                "private key block",
            ),
            # GitHub tokens
            (r"\bghp_[A-Za-z0-9]{36,}", "GitHub personal access token"),
            (r"\bgho_[A-Za-z0-9]{36,}", "GitHub OAuth token"),
            # GitLab tokens
            (r"\bglpat-[A-Za-z0-9_\-]{20,}", "GitLab personal access token"),
            # OpenAI/OpenRouter keys (20+ chars, at least one uppercase/digit —
            # real keys are hex/base64; quoted doc strings that are all-lowercase
            # (e.g. 'premise-verification') are not keys)
            (
                r"\bsk-(?=[A-Za-z0-9_\-]{20,})[A-Za-z0-9_\-]*[A-Z0-9][A-Za-z0-9_\-]*",
                "OpenAI/OpenRouter API key",
            ),
            # AWS keys
            (r"(?i)AKIA[0-9A-Z]{16}", "AWS access key"),
            (
                r'(?i)(aws[_-]?secret[_-]?access[_-]?key|aws[_-]?secret|secret[_-]?access[_-]?key)\s*[:=]\s*["\'][A-Za-z0-9+/]{40,}["\']',
                "AWS secret access key",
            ),
            # GCP API keys
            (r"AIza[0-9A-Za-z\-_]{35,}", "GCP API key"),
            # DigitalOcean tokens
            (r"dop_v1_[a-z0-9]{64}", "DigitalOcean access token"),
            # Stripe live keys
            (r"sk_live_[0-9a-zA-Z]{24,}", "Stripe live secret key"),
            (r"rk_live_[0-9a-zA-Z]{24,}", "Stripe restricted key"),
            # Azure storage
            (
                r"(?i)DefaultEndpointsProtocol=https;AccountName=[^;]+;AccountKey=[A-Za-z0-9+/=]{60,}",
                "Azure storage connection string",
            ),
            (r'(?i)AccountKey\s*=\s*["\']?[A-Za-z0-9+/=]{60,}["\']?', "Azure storage account key"),
            # Slack API tokens
            (r"xox[baprs]-[0-9a-zA-Z\-]{20,}", "Slack API token"),
            # Generic patterns (check LAST — specific providers above)
            (
                r'(?i)(api[_-]?key|apikey)\s*[:=]\s*["\']([A-Za-z0-9_\-]{20,})["\']',
                "hardcoded API key",
            ),
            # JWTs assigned as literal strings
            (
                r'(?i)(token|jwt)\s*[:=]\s*["\']eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}["\']',
                "hardcoded JWT",
            ),
            # Passwords with literal-looking values
            (r'(?i)(password|passwd|pwd)\s*[:=]\s*["\'][^"\'$]{8,}["\']', "hardcoded password"),
            # Generic tokens/secrets (check LAST)
            (r'(?i)(secret|token)\s*[:=]\s*["\'][A-Za-z0-9+/=]{32,}["\']', "hardcoded secret"),
        ]

        # Patterns we explicitly IGNORE (common false positives)
        whitelist_patterns = [
            r"(?i)(api[_-]?key|apikey|secret|token|password|passwd|pwd)\s*[:=]\s*(os\.getenv|os\.environ|getenv|environ\[|request\.form|request\.args|\.env|config\[|settings\[)",
            r"(?i)\$\{[A-Z_]+\}",  # Shell variable substitution
            r"(?i)\$\w+",  # Shell variable reference ($KEY)
            r"(?i)\{\{[^}]*\}\}",  # Template variables ({{ }})
            r"(?i)\{%[^}]*%\}",  # Template variables ({% %})
            r'(?i)(password|passwd|pwd)\s*[:=]\s*""',  # Empty password assignments
            r"(?i)EXAMPLE|PLACEHOLDER|TODO|FIXME|xxx+|<your-[-a-z]+>|changeme",  # Placeholders
            r"(?i)jwt\.encode|jwt\.decode|b64encode",  # JWT construction, not hardcoded
            r"(?i)generate|random|uuid|hash",  # Generated values
        ]

        findings = []
        override_notes: list[str] = []
        # REVIEW-GITREINS-027: guards.sensitive_paths.allow globs — repo-owner
        # scoped; a matching sensitive path gets an AUDITABLE override note in
        # the output instead of a silent pass. Default: empty (nothing
        # suppressed out of the box).
        override_globs = _sensitive_path_override_globs(self.config)
        allowlist = self._load_gitleaks_allowlist()
        explicit_scope = files is not None
        try:
            if explicit_scope:
                scan_files = list(files or [])
            elif staged_only:
                scan_files = _get_staged_files(self.workdir)
            else:
                scan_files = self._scan_root_files()

            if not scan_files:
                if explicit_scope:
                    label = "No files in scope to scan"
                else:
                    label = f"No {'staged' if staged_only else 'workdir'} files to scan"
                return GuardResult(
                    name="secrets",
                    passed=True,
                    output=label,
                    scanners=((BUILTIN_SCANNER, SCANNER_CLEAN),),
                )

            for fpath in scan_files:
                # POC-17 / TRUST-002: the harness's own state directory is
                # never graded — neither scanner may fail a judgement on
                # GitReins' config, logs, verdict history or disposable
                # bookkeeping. Checked here as well as in _workdir_files so a
                # STAGED `.gitreins/**` path (config.yaml and history/ are
                # tracked) is skipped too.
                if _is_harness_state_path(fpath):
                    continue
                # REVIEW-GITREINS-027: a credential-store PATH fails the scan
                # REGARDLESS of content — the measured gap was a
                # credentials.json with an OAuth client_secret and a .env with
                # a bare high-entropy value passing every content pattern.
                # Checked BEFORE the doc/test-file skips and before the
                # .gitleaks.toml allowlist: an allowlist path may exempt
                # content findings (fixtures), but it must NOT silence the
                # path class (that is how GR-GAP-007 went quiet). Test fixture
                # directories stay exempt — fake-credential fixtures keep the
                # suite green — and guards.sensitive_paths.allow applies here
                # only, never to content findings (defence in depth).
                in_scope = (
                    not _is_sensitive_fixture_path(fpath)
                    and is_sensitive_path(fpath)
                    # Whole-workdir judge path (staged_only=False): a
                    # PRE-EXISTING, untracked, gitignored .env in the graded
                    # tree is local operator state, not an exfiltration about
                    # to be published — the class fires only for files that
                    # would actually be committed (tracked or staged), or
                    # when the caller passed an explicit change set
                    # (working-tree/explicit scope), which is always a
                    # change set under review.
                    and (
                        staged_only
                        or explicit_scope
                        or fpath in _worktree_tracked_paths(self.workdir)
                    )
                )
                overridden = in_scope and any(
                    fnmatch.fnmatch(fpath.replace(os.sep, "/"), glob)
                    or fnmatch.fnmatch(os.path.basename(fpath.replace(os.sep, "/")), glob)
                    for glob in override_globs
                )
                if overridden:
                    override_notes.append(f"{_SENSITIVE_OVERRIDE_PREFIX}{fpath}")
                elif in_scope:
                    findings.append(
                        f"{fpath}: {_SENSITIVE_PATH_MARK} — staging this "
                        "file is blocked regardless of content. Remedy: "
                        ".gitignore it, use a secret manager, or pass an "
                        "explicit override flag with a recorded reason."
                    )
                # Respect .gitleaks.toml [allowlist] paths — same exemptions
                # gitleaks applies (test fixtures with deliberate fake keys).
                if any(rx.search(fpath) for rx in allowlist):
                    continue
                full = os.path.join(self.scan_root, fpath)
                if not os.path.isfile(full):
                    continue

                # Skip documentation files — they routinely contain
                # example API keys, placeholder tokens, and credential
                # snippets that are not actual secrets.
                if any(
                    skip in fpath
                    for skip in (".memory-bank/", "docs/", "CONTRIBUTING.md", "SECURITY.md")
                ) or fpath.endswith(".md"):
                    continue

                # Skip test files — fixtures and benchmarks routinely
                # embed deliberately fake keys (e.g. sk-benchmark-...).
                # Same rationale as the documentation skip above; gitleaks
                # still scans everything, so this only exempts the
                # low-entropy built-in cross-check. (musterflow GAP-012)
                if _is_test_file(fpath):
                    continue

                try:
                    if staged_only and not explicit_scope:
                        staged_result = subprocess.run(
                            ["git", "show", f":{fpath}"],  # noqa: S607 - git resolved via PATH by design
                            capture_output=True,
                            text=True,
                            timeout=10,
                            cwd=self.workdir,
                            errors="replace",
                            env=_sanitized_env(),
                        )
                        if staged_result.returncode != 0:
                            continue
                        text = staged_result.stdout
                    else:
                        if os.path.getsize(full) > 1_000_000:
                            continue  # Skip very large files
                        with open(full, errors="replace") as f:
                            text = f.read()
                except Exception:
                    continue
                if len(text.encode("utf-8", errors="replace")) > 1_000_000:
                    continue

                for i, line in enumerate(text.splitlines(), 1):
                    # Skip whitelisted lines
                    if any(re.search(wp, line) for wp in whitelist_patterns):
                        continue

                    # Check danger patterns
                    for pattern, label in danger_patterns:
                        if re.search(pattern, line):
                            # Suppress the actual value in output
                            sanitized = re.sub(r'["\'][^"\']{6,}["\']', '"***"', line.rstrip())
                            findings.append(f"{fpath}:{i}: [{label}] {sanitized}")
                            break  # One finding per line

            if findings:
                logger.warning("Secrets scan: %d potential findings", len(findings))
                return GuardResult(
                    name="secrets",
                    passed=False,
                    output="Potential secrets found:\n" + "\n".join(findings[:20]),
                    scanners=((BUILTIN_SCANNER, scanner_finding_status(len(findings))),),
                )
            if override_notes:
                # REVIEW-GITREINS-027: a pass that suppressed a sensitive-path
                # finding via guards.sensitive_paths.allow says so — an
                # override is never silent.
                return GuardResult(
                    name="secrets",
                    passed=True,
                    output=(
                        f"Scanned {len(scan_files)} files — clean "
                        f"(excluded harness state: {', '.join(d + '/**' for d in HARNESS_STATE_DIRS)})\n"
                        + "\n".join(override_notes)
                    ),
                    scanners=((BUILTIN_SCANNER, SCANNER_CLEAN),),
                )
            return GuardResult(
                name="secrets",
                passed=True,
                output=(
                    f"Scanned {len(scan_files)} files — clean "
                    f"(excluded harness state: {', '.join(d + '/**' for d in HARNESS_STATE_DIRS)})"
                ),
                scanners=((BUILTIN_SCANNER, SCANNER_CLEAN),),
            )

        except Exception as e:
            logger.exception("Secrets scan failed")
            return GuardResult(
                name="secrets",
                passed=False,
                error=str(e),
                output="\n".join(override_notes),
                scanners=((BUILTIN_SCANNER, "scan error"),),
            )

    def _scan_root_files(self) -> list[str]:
        """List source-root files using the established scan exclusions."""
        if self.scan_root == self.workdir:
            return self._workdir_files()
        return self._workdir_files(self.scan_root)

    def _workdir_files(self, root: str | None = None) -> list[str]:
        """Relative paths of non-ignored files below *root* (default: workdir).

        Used by the judge/pipeline secrets cross-check (DF-012), where the
        changes under evaluation are already committed — nothing is staged.
        Mirrors the directories gitleaks' generated config allowlists.
        """
        scan_root = os.path.abspath(root or self.workdir)
        skip_dirs = {
            ".git",
            ".hg",
            ".svn",
            *HARNESS_STATE_DIRS,
            "node_modules",
            "__pycache__",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            ".vfs",
            "dist",
            "build",
            "vendor",
            "target",
            "coverage",
            ".next",
            ".turbo",
            ".pnpm-store",
            # Belt-and-braces: catch venvs with unusual root names (the
            # .venv*/venv* prefix filter below handles the normal ones).
            "site-packages",
            "dist-packages",
            # Gitignored stray demo-fixture dirs (other-uid, unreadable files) —
            # mirrors .gitignore and .gitleaks.toml allowlist
            "demo-slugify",
            "demo-calc",
        }
        files: list[str] = []
        for current_root, dirs, names in os.walk(scan_root):
            # Prune ANY venv-like dir, not just exact ".venv"/"venv":
            # .venv312, venv311, venvs, etc. The judge's workdir scan
            # (DF-012) walked .venv312/lib/python3.12/site-packages vendored
            # code and tripped danger patterns (jedi RECORD AKIA lines,
            # cryptography private-key markers, pydantic example passwords)
            # on docs-only commits. (GR-GAP-039)
            dirs[:] = [
                d
                for d in dirs
                if d not in skip_dirs and not (d.startswith(".venv") or d.startswith("venv"))
            ]
            for name in names:
                files.append(os.path.relpath(os.path.join(current_root, name), scan_root))
        return files

    def _load_gitleaks_allowlist(self) -> list[re.Pattern[str]]:
        """Load path allowlist regexes from .gitleaks.toml, if present.

        The built-in scanner applies the same path exemptions gitleaks gets
        via the repo's [allowlist] (test fixtures with deliberate fake keys,
        docs, generated dirs). Entries are emitted as Go-style regexps inside
        '''...''' quotes.
        """
        allowed: list[re.Pattern[str]] = []
        cfg = os.path.join(self.scan_root, ".gitleaks.toml")
        if not os.path.isfile(cfg):
            return allowed
        try:
            with open(cfg, errors="replace") as f:
                text = f.read()
            for m in re.finditer(r"'''(.+?)'''", text):
                try:
                    allowed.append(re.compile(m.group(1)))
                except re.error:
                    continue
        except Exception:
            logger.debug("Could not parse %s allowlist", cfg)
        return allowed

    def _check_lint(self) -> GuardResult:
        """Run linter on staged Python files.

        DF-GITREINS-POC-11: under grade_full_tree (CLI --full), an empty
        index no longer vacates the lane — the whole tree (tracked +
        untracked-but-not-ignored .py files) is graded instead.

        DF-GITREINS-POC-18: the graded scope is whatever the repo's own ruff
        configuration allows — a config-excluded path stays excluded even when
        it is named explicitly (``ruff check --force-exclude``), and a file
        list the config excludes ENTIRELY is an honest SKIP, never a clean pass.

        GR-GAP-063: the lane ALSO grades formatting (``ruff format --check``)
        over that same scope, because the two are one verdict — code the
        checker accepts can still have drifted from the repo's formatter, and
        nothing gated that before. ``--check`` rather than ``--diff``:
        ``--diff`` exits 0 on differences and would be a permanent green.
        Formatting failures keep the ``lint`` lane's name and fail the lane;
        the output names the offending files and the ``ruff format <files>``
        command that fixes them.
        """
        linters = ["ruff", "flake8"]
        # Get the Python files in the selected change scope
        changed_files = self.changed_files
        py_files = [f for f in changed_files if f.endswith(".py")]
        if self.scope == "working-tree":
            # A DELETED path is part of the working-tree change set but no
            # longer exists, and a linter cannot grade a file that is gone.
            py_files = [f for f in py_files if os.path.isfile(os.path.join(self.workdir, f))]
        if not py_files and self._grade_full_tree:
            # Nothing staged but whole-tree grading is on: lint the tree
            # (tracked + untracked-but-not-ignored). Never invoke the
            # linter with an empty file list — the honest skip below stays
            # for a tree with no Python files at all.
            py_files = _tree_python_files(self.workdir)
        if not py_files:
            # TRUST-001: nothing staged is not a graded lint pass.
            no_files_reason = (
                "no files in scope" if self.scope == "working-tree" else "no staged files"
            )
            return GuardResult(
                name="lint",
                passed=True,
                output=(
                    "No Python files in scope"
                    if self.scope == "working-tree"
                    else "No Python files staged"
                ),
                skipped=True,
                skip_reason=no_files_reason,
            )

        for linter in linters:
            try:
                if linter == "ruff":
                    # DF-GITREINS-POC-18: the repo's own ruff configuration
                    # governs an explicit file list too. Resolve the real
                    # scope first (see _ruff_scoped_files) so the lane can
                    # name how many files it graded and never report a clean
                    # lint over a list the config excluded entirely.
                    scoped = _ruff_scoped_files(self.workdir, py_files, self._nice.level)
                    graded = len(scoped) if scoped is not None else len(py_files)
                    excluded = len(py_files) - graded
                    if graded == 0:
                        return GuardResult(
                            name="lint",
                            passed=True,
                            output=(
                                f"ruff: 0 of {len(py_files)} file(s) in scope — all excluded "
                                "by the repo's ruff configuration"
                            ),
                            skipped=True,
                            skip_reason=f"all {len(py_files)} file(s) excluded by ruff config",
                        )
                    lint_cmd = ["ruff", "check", "--force-exclude", *py_files]
                else:
                    graded = len(py_files)
                    excluded = 0
                    lint_cmd = [linter, *py_files]
                lint_result = subprocess.run(
                    self._spawn_argv(lint_cmd),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    cwd=self.workdir,
                    env=_sanitized_env(),
                )
                output = lint_result.stdout + lint_result.stderr
                scope_note = f"{graded} tracked files"
                if excluded:
                    # The config dropped files from the submitted list — say
                    # so, or a reader cannot tell a smaller scope from a
                    # smaller tree.
                    scope_note += f", {excluded} excluded by config"
                # DF-018: untruncated lint output for the run log (the
                # GuardResult below keeps the capped head the summary reads).
                if lint_result.returncode == 0 and self._grade_full_tree:
                    # The raw ruff stdout for a clean tree is EMPTY, and the
                    # log's evidence lookup falls back to it — an empty body
                    # would shadow the graded scope ("ruff: clean (N tracked
                    # files)") in the persisted run log. Prefix the summary
                    # line so a post-mortem sees what was graded.
                    output = f"{linter}: clean ({scope_note})\n{output}"
                self._remember_full_output("lint", output)
                if len(output) > 2000:
                    output = output[:2000] + "\n... [truncated]"

                if lint_result.returncode == 0:
                    # GR-GAP-063: formatting is part of the lint verdict, not a
                    # lane of its own. `ruff check` grades correctness and is
                    # blind to formatting — the tree drifted from
                    # `ruff format` repeatedly with every gate green, so the
                    # same graded scope now runs `ruff format --check` too.
                    # --force-exclude keeps the scope identical to the check
                    # command's (a config-excluded file is never graded here
                    # either). A missing formatter is not a failure of a lint
                    # lane that just ran ruff successfully: it is reported in
                    # the clean line instead of inventing a red.
                    format_note = ""
                    format_failure: GuardResult | None = None
                    if linter == "ruff":
                        try:
                            fmt_result = subprocess.run(
                                self._spawn_argv(_ruff_format_command(py_files)),
                                capture_output=True,
                                text=True,
                                timeout=120,
                                cwd=self.workdir,
                                env=_sanitized_env(),
                            )
                        except (OSError, subprocess.SubprocessError):
                            format_note = "format: not run (formatter unavailable)"
                        else:
                            fmt_raw = fmt_result.stdout + fmt_result.stderr
                            if fmt_result.returncode != 0:
                                format_failure = GuardResult(
                                    name="lint",
                                    passed=False,
                                    output=_format_failure_message(fmt_raw),
                                    exit_code=fmt_result.returncode,
                                    nice_note=self._nice_note("ruff"),
                                )
                            else:
                                format_note = f"format: clean ({graded} files)"
                    if format_failure is not None:
                        # Persist the un-truncated formatter output for the run
                        # log, exactly as the check sub-step does.
                        self._remember_full_output("lint", format_failure.output)
                        return format_failure
                    # GR-GAP-063: the clean line names the formatter sub-check
                    # too — a reader (and the run log) can then tell a lane that
                    # graded formatting from one that never ran it.
                    clean_parts = [f"{linter}: clean"]
                    if self._grade_full_tree:
                        # Name the scope so a whole-tree run is
                        # distinguishable from a staged run in the console.
                        clean_parts[0] += f" ({scope_note})"
                    if format_note:
                        clean_parts.append(format_note)
                    return GuardResult(
                        name="lint",
                        passed=True,
                        output=", ".join(clean_parts),
                        exit_code=lint_result.returncode,
                        nice_note=self._nice_note(linter),
                    )
                else:
                    return GuardResult(
                        name="lint",
                        passed=False,
                        output=output,
                        exit_code=lint_result.returncode,
                        nice_note=self._nice_note(linter),
                    )
            except FileNotFoundError:
                continue

        # No linter binary ran (none of the candidates exist on PATH) —
        # TRUST-001: a skipped gate, not a clean one.
        return GuardResult(
            name="lint",
            passed=True,
            output="No linter found — skipped",
            skipped=True,
            skip_reason="no linter on PATH",
        )

    def _check_tests(self) -> GuardResult:
        """Run the configured test command.

        In 'diff' mode, only runs tests relevant to staged changes.
        In 'full' mode (default), runs the entire test suite.
        When no files are staged, tests are skipped unless guards.test_on_clean
        is true (then the full test_command runs — chained suites execute on
        clean-tree guard runs instead of silently passing). Under
        grade_full_tree (CLI --full) the full test_command runs even with an
        empty index — a --full run is expected to produce test evidence, not
        a skip.
        """
        test_command = self.config.get("guards", {}).get("test_command", "pytest -x --tb=short")

        # A linked task may have committed branch changes with an empty index.
        # Keep ordinary clean-tree behavior unchanged while allowing those
        # committed changes to participate in diff-mode discovery.
        in_scope = self.changed_files
        changed = (
            _get_worktree_changed_files(self.workdir)
            if self._test_mode == "diff" and not in_scope
            else []
        )
        if not in_scope and not changed:
            if self._grade_full_tree:
                # DF-GITREINS-POC-11: --full grades the whole tree even with
                # an empty index — fall through to the full test_command
                # instead of returning the TRUST-001 skip. (Only
                # test_on_clean's logger line is bypassed here; ordinary
                # construction keeps it.)
                pass
            elif not self._test_on_clean:
                # TRUST-001: the vacuous-green case from the dogfood verdict —
                # no tests ran, so this is a skip with a named reason, never a
                # silent pass.
                nothing_to_test = self.scope == "working-tree"
                return GuardResult(
                    name="tests",
                    passed=True,
                    output="No files in scope — skipped"
                    if nothing_to_test
                    else "No files staged — skipped",
                    skipped=True,
                    skip_reason="no files in scope" if nothing_to_test else "no staged files",
                )
            else:
                logger.info("test_on_clean: no files staged — running full test_command")

        if self._test_mode == "diff":
            if not changed and self._test_on_clean:
                return self._run_test_command(test_command, "tests (full)")
            test_files = _discover_test_targets(self.workdir, self._scope_files_or_none())
            if test_files is not None:
                if not test_files:
                    # No test files map to the changed sources — skip
                    return GuardResult(
                        name="tests",
                        passed=True,
                        output="No matching test files — skipped (diff mode)",
                        skipped=True,
                        skip_reason="no test files match the changed sources (diff mode)",
                    )
                # Narrowed — only run relevant tests
                cmd = _build_diff_test_command(test_command, test_files, self.workdir)
                label = f"tests (diff: {len(test_files)} files)"
                return self._run_test_command(cmd, label)
            # Fall through to full suite (safety default for force-full triggers)

        label = "tests (full)"
        return self._run_test_command(test_command, label)

    def _run_test_command(self, cmd: str, label: str) -> GuardResult:
        """Execute a test command and return a GuardResult.

        DF-CRIER-258: the command runs through
        ``engine.command_hygiene.run_bounded`` — own session, whole-group
        reap on return/timeout — instead of bare ``subprocess.run``, whose
        ``timeout=`` kills only the DIRECT child and leaves backgrounded
        grandchildren reparented to ``systemd --user`` (the 2026-09-18
        orphan fleet; DF-CRIER-254 measured a leaked ``make load-repro``
        running 33+ minutes after its judge had exited). The GuardResult
        semantics below are unchanged: same timeout message, same DF-018
        full-output capture (``max_output=10_000_000`` keeps the run-log
        capture untruncated in practice — a single guard output larger than
        10 MB would be head+tail bounded, which the 2000-char display cap
        makes unobservable), same GR-GAP-048 exit-5 benign classification
        on the full output, same GR-GAP-064 exit-127 hint shaping.
        """
        # DF-030: decide the pytest interpreter BEFORE the shell can, then let
        # GR-GAP-037/064 resolve any remaining runner fallback. The resolution
        # rewrites a bare `<pythonX> -m pytest` to an absolute interpreter
        # chosen repo-local-first and probed-for-pytest, so PATH order stops
        # deciding whether the lane grades anything or skips.
        resolution = _resolve_pytest_interpreter(cmd, self.workdir)
        resolved_cmd, fallback_warning = _resolve_test_command(resolution.command)
        lane_warning = "\n".join(part for part in (resolution.warning, fallback_warning) if part)
        # DF-GITREINS-POC-55: the SEMANTIC command stays `resolved_cmd` and the
        # spawn string is the nice-wrapped one. The two must not be conflated:
        # the runner-missing classifier below (POC-51) parses the command text
        # for pytest invocations, and inside a `sh -c '<cmd>'` wrapper the whole
        # body is a single quoted token — no invocation would be found, so a
        # missing runner would be graded a hard FAIL instead of a named SKIP.
        spawn_cmd = scanner_nice.shell_wrap(resolved_cmd, self._nice.level)
        result = command_hygiene.run_bounded(
            spawn_cmd,
            cwd=self.workdir,
            timeout=self._test_timeout,
            env=_sanitized_env(),
            max_output=10_000_000,
        )
        if result.get("refused"):
            # The busy-wait refusal is a misconfigured command, not a test
            # failure — the reason text already names the correct primitive.
            return GuardResult(
                name=label,
                passed=False,
                error=result["reason"],
                warning=lane_warning,
            )
        if "error" in result and "exit_code" not in result:
            # Spawn failure (OSError from Popen) — the old except-Exception
            # path surfaced the message in GuardResult.error; keep that.
            return GuardResult(
                name=label,
                passed=False,
                error=result["error"],
                warning=lane_warning,
            )
        output = result.get("output") or ""
        # DF-GITREINS-POC-51: the run's own words, before the GR-GAP-037
        # fallback warning is prepended. The runner-missing classifier reads
        # this copy so a warning ABOUT a missing runner cannot be mistaken for
        # the run's own evidence.
        raw_output = output
        if lane_warning:
            output = f"{lane_warning}\n{output}"
        # DF-018: keep the untruncated output for the run log BEFORE the
        # tail cap below. The GuardResult keeps the bounded tail the
        # console summary consumes; the log gets the whole traceback.
        # (run_bounded bounds at max_output=10MB — untruncated in practice.)
        self._remember_full_output(label, output)
        # GR-GAP-048: classify exit 5 on the FULL output (the "no tests
        # ran" summary is a tail line, but collection-error lines sit
        # earlier and must survive truncation for the check below).
        return_code = result.get("exit_code")
        no_tests_benign = return_code == 5 and _pytest_no_tests_benign(output)
        # DF-GITREINS-POC-51: the same reasoning for the runner-missing skip —
        # the evidence is a TAIL line (the shell's `not found`, the
        # interpreter's `No module named pytest`) while the veto against
        # swallowing a real failure must see the WHOLE output, because a
        # truncated view could hide pytest's session banner. Classified on the
        # raw output, before the tail cap below.
        runner_missing_hint = _pytest_runner_missing_hint(
            resolved_cmd, self.workdir, return_code, raw_output
        )
        if runner_missing_hint and resolution.interpreter is None and resolution.considered:
            # DF-030: when the scan walked several interpreters and none could
            # import pytest, name ALL of them — the old hint named only the one
            # the shell happened to pick, which is the same blindness that let a
            # capable interpreter sit unused one PATH entry away.
            runner_missing_hint = (
                f"{runner_missing_hint} — probed {len(resolution.considered)} interpreter(s) "
                "for pytest, none could import it: "
                + ", ".join(f"'{exe}'" for exe in resolution.considered)
            )
        if len(output) > 2000:
            output = output[-2000:]  # Keep last 2000 chars for failure context
        if result.get("timed_out"):
            return GuardResult(
                name=label,
                passed=False,
                output=(
                    f"Tests timed out after {self._test_timeout}s. "
                    f"To raise the limit: set guards.test_timeout in "
                    f".gitreins/config.yaml (e.g. test_timeout: 300)."
                ),
                warning=lane_warning,
            )
        if return_code == 0:
            return GuardResult(
                name=label,
                passed=True,
                output=output[:500],
                warning=lane_warning,
                exit_code=return_code,
            )
        elif no_tests_benign:
            # pytest exit 5 with zero tests collected and no collection
            # errors — fresh-repo case: pass with a warning instead of
            # blocking the repo's first commit.
            warning = (
                f"{lane_warning}\n{_PYTEST_NO_TESTS_WARNING}"
                if lane_warning
                else _PYTEST_NO_TESTS_WARNING
            )
            return GuardResult(
                name=label,
                passed=True,
                output=output[:500],
                warning=warning,
                exit_code=return_code,
                # TRUST-001: pytest collected zero tests — the gate graded
                # nothing, so say so instead of reporting a green step.
                skipped=True,
                skip_reason="no tests collected",
            )
        elif runner_missing_hint:
            # DF-GITREINS-POC-51: the runner itself is missing, so this lane
            # graded nothing — SKIPPED with the fix named, exactly like the
            # missing-linter case, instead of the FAIL that blocked a fresh
            # repo's first commit while the standalone guard (empty index)
            # passed the same tree. TRUST-001 keeps it honest: the skip makes
            # the run DEGRADED, the raw exit code stays on the result, and the
            # reason names the fix. A real failing run never lands here — the
            # classifier requires both the not-started evidence and an
            # unresolvable runner.
            tail_budget = max(0, 2000 - len(runner_missing_hint) - 1)
            shown = (
                f"{runner_missing_hint}\n{raw_output[-tail_budget:]}"
                if tail_budget and raw_output
                else runner_missing_hint[:2000]
            )
            return GuardResult(
                name=label,
                passed=True,
                output=shown,
                warning=lane_warning,
                exit_code=return_code,
                skipped=True,
                skip_reason=runner_missing_hint,
            )
        else:
            # GR-GAP-064: make a genuine not-found (127) actionable —
            # the hint line is prepended to the displayed output for a
            # FAILED pytest lane; the value of exit_code decides
            # pass/fail and is never reclassified or swallowed.
            # return_code is int here: the timed-out and spawn-error branches
            # above already returned on their own keys, and run_bounded always
            # records exit_code for a completed run.
            exit_code = cast(int, return_code)
            not_found_hint = _pytest_not_found_hint(exit_code, cmd)
            if not_found_hint:
                # DF-018 contract: the run log keeps the untruncated
                # output (already captured above); the GuardResult stays
                # inside the 2000-char display cap with the hint leading
                # and the tail shortened to make room — do NOT recompute
                # the untruncated output here.
                tail_budget = max(0, 2000 - len(not_found_hint) - 1)
                output = (
                    f"{not_found_hint}\n{output[-tail_budget:]}"
                    if tail_budget
                    else not_found_hint[:2000]
                )
            return GuardResult(
                name=label,
                passed=False,
                output=output,
                warning=lane_warning,
                exit_code=return_code,
            )

    def _check_dead_code(self) -> GuardResult:
        """Detect unreachable code, unused functions, and unused imports."""
        try:
            from engine.dead_code import DeadCodeDetector

            detector = DeadCodeDetector(self.workdir)
            report = detector.scan()

            # Also check for unused functions project-wide
            unused_funcs = detector.find_unused_functions()
            report.findings.extend(unused_funcs)

            if report.passed:
                return GuardResult(name="dead_code", passed=True, output="No dead code found")

            # Group by category for clear output
            output = report.summary
            if len(output) > 2000:
                output = output[:2000] + "\n... [truncated]"

            return GuardResult(name="dead_code", passed=False, output=output)
        except ImportError:
            return GuardResult(
                name="dead_code",
                passed=True,
                output="Dead code detector unavailable — skipped",
                skipped=True,
                skip_reason="dead-code detector unavailable",
            )
        except Exception as e:
            return GuardResult(name="dead_code", passed=False, error=str(e))

    def _check_skylos(self) -> GuardResult:
        """Multi-language dead code + AI mistake detection via Skylos.

        Requires: pip install skylos
        Detects: unused functions, imports, classes, variables, parameters,
                 unreachable code, AI-hallucinated patterns.
        Languages: Python, TS/JS, Go, Java, PHP, Rust, Dart, C#
        """
        try:
            result = subprocess.run(
                ["skylos", self.workdir, "--format", "json", "--no-grep-verify"],  # noqa: S607 - skylos is a user-installed tool resolved via PATH
                capture_output=True,
                text=True,
                timeout=120,
                cwd=self.workdir,
                env=_sanitized_env(),
            )
            if result.returncode != 0:
                return GuardResult(
                    name="skylos",
                    passed=True,
                    output=f"skylos exited {result.returncode}: {result.stderr[:200]}",
                )

            data = json.loads(result.stdout)

            findings = []
            for f in data.get("unused_functions", []):
                findings.append(f"{f['file']}:{f['line']} — unused function {f['name']}")
            for f in data.get("unused_imports", []):
                findings.append(f"{f['file']}:{f['line']} — unused import {f['name']}")
            for f in data.get("unused_classes", []):
                findings.append(f"{f['file']}:{f['line']} — unused class {f['name']}")

            # Dead symbols from definitions
            for name, info in data.get("definitions", {}).items():
                if info.get("dead"):
                    findings.append(f"{info['file']}:{info['line']} — dead: {name}")

            grade = data.get("grade", {}).get("overall", {})
            score = grade.get("score", "?")
            letter = grade.get("letter", "?")

            if not findings:
                return GuardResult(
                    name="skylos",
                    passed=True,
                    output=f"Skylos grade {letter} ({score}) — no dead code found",
                )

            output = f"Skylos grade {letter} ({score}) — {len(findings)} findings:\n"
            output += "\n".join(f"  • {f}" for f in findings[:20])
            if len(findings) > 20:
                output += f"\n  ... and {len(findings) - 20} more"

            if len(output) > 2000:
                output = output[:2000] + "\n... [truncated]"

            return GuardResult(name="skylos", passed=False, output=output)

        except FileNotFoundError:
            return GuardResult(
                name="skylos",
                passed=True,
                output="skylos not installed — install with: pip install skylos",
            )
        except json.JSONDecodeError:
            return GuardResult(name="skylos", passed=True, output="skylos output unparseable")
        except subprocess.TimeoutExpired:
            return GuardResult(name="skylos", passed=True, output="skylos timed out")
        except Exception as e:
            return GuardResult(name="skylos", passed=False, error=str(e))

    def _check_static_analysis(self) -> GuardResult:
        """Run configured static analysis tools against the project.

        Respects static_analysis_tools config key. Only runs tools that
        exist on PATH; a configured tool that is absent is reported as
        not-installed, and one that could not run (timeout, crash,
        unparseable output) is reported as DID NOT RUN with its reason —
        never folded into "clean" (DF-028). When no tool ran, the whole
        step is a skip naming each tool and its reason. A language with no
        tool selected is the same kind of skip (REVIEW-GITREINS-018).
        Returns FAIL if any tool finds errors.
        """
        if self._is_go:
            return GuardResult(
                name="static_analysis",
                passed=True,
                output="Go compiler covers static analysis — skipped",
            )
        # REVIEW-GITREINS-018: tool selection lives in
        # engine.static_analysis.select_tools, shared with `init`'s status line,
        # so the announcement and the gate read the same language→tool map and
        # cannot disagree about what will run. Marker queries underneath still
        # come from engine.lang_detect (single source of truth).
        from engine.static_analysis import (
            diff_files_match_tools,
            find_tool,
            run_static_check,
            select_tools,
            tool_languages,
        )

        changed = self.changed_files
        lang_tools, no_tool_reason = select_tools(self.workdir, self._static_tools, changed)

        if not lang_tools:
            # DF-019 follow-up: no tool was selected for this repo's language,
            # so there is nothing to grade — most often a tree of Python files
            # with no packaging marker, which `init` announced as enabled. A
            # green pass here is the vacuous green this lane kept producing:
            # report the SKIP with its reason and let the substantive-gate net
            # (TRUST-001) turn the run into a DEGRADED pass instead.
            return GuardResult(
                name="static_analysis",
                passed=True,
                output="No static analysis tools selected for this language",
                skipped=True,
                skip_reason=no_tool_reason,
            )

        # GR-MYPY-001: the tools run WHOLE-TREE (mypy checks "." with
        # --explicit-package-bases), so a diff with no file in the selected
        # language gives the run nothing commit-relevant to grade — and a cold
        # checker cache can still surface unrelated diagnostics (or blow the
        # timeout) and hard-block a board-only commit. Skip the run instead.
        # An empty diff set (nothing staged, non-repo probes) and tools in an
        # unclassifiable language keep the legacy whole-tree behavior inside
        # diff_files_match_tools.
        if changed and not diff_files_match_tools(changed, lang_tools):
            skip_reason = (
                "staged/diff set has no files matching the selected static-analysis "
                f"tools ({', '.join(lang_tools)}; languages: "
                f"{', '.join(tool_languages(lang_tools))}) — whole-tree run skipped: "
                "a cold tool cache would grade only files this commit cannot have touched"
            )
            return GuardResult(
                name="static_analysis",
                passed=True,
                output="No diff files match the selected static-analysis language",
                skipped=True,
                skip_reason=skip_reason,
            )

        # DF-019: `run_static_check` used to return [] when the binary was
        # absent, and that empty list was reported as "<tool> — clean" — a
        # vacuous green on a gate that never ran, while `init` announced the
        # tool as enabled. Check the binary first (same rule the LSP gate
        # learned in TRUST-001) and name the gap instead of grading nothing
        # as clean.
        all_diagnostics: list[str] = []
        had_errors = False
        missing: list[str] = []
        # DF-028: a tool that was found but could not run (timeout, crash,
        # unparseable output) is recorded with its reason — never folded into
        # "clean", and never masked by a sibling tool that did run.
        not_ran: list[tuple[str, str]] = []
        ran_any = False

        for tool in lang_tools:
            if not find_tool(tool):
                missing.append(tool)
                continue
            try:
                # cppcheck on a real C++ repo can exceed the default 120s —
                # grant C++/Rust tools the same generous budget as clangd.
                tool_timeout = 300.0 if (self._is_cpp or self._is_rust) else 120.0
                result = run_static_check(tool, self.workdir, timeout=tool_timeout)
            except Exception as exc:
                logger.warning("static_analysis %s failed: %s", tool, exc)
                not_ran.append((tool, f"crashed: {exc}"))
                continue

            if not result.ran:
                logger.warning("static_analysis %s did not run: %s", tool, result.reason)
                not_ran.append((tool, result.reason))
                continue
            ran_any = True

            if not result.diagnostics:
                all_diagnostics.append(f"  {tool} — clean")
                continue

            for d in result.diagnostics:
                severity = d.get("severity", "error")
                prefix = "✗" if severity == "error" else "⚠"
                all_diagnostics.append(
                    f"  {prefix} {d['file']}:{d['line']} [{tool}] {d['message']}"
                )
                if severity == "error":
                    had_errors = True

        if not ran_any:
            # DF-028: nothing was graded — every configured tool is either
            # absent or could not run. One working tool must not mask a broken
            # one, so name every tool and its reason; never a "clean" pass.
            reasons: list[str] = []
            if missing:
                reasons.append(
                    f"no static analysis tool on PATH ({', '.join(missing)} not installed)"
                )
            reasons.extend(f"{tool} did not run ({reason})" for tool, reason in not_ran)
            return GuardResult(
                name="static_analysis",
                passed=True,
                output="No static analysis tools ran — check static_analysis_tools config",
                skipped=True,
                skip_reason="; ".join(reasons) or "no configured static-analysis tool ran",
            )

        if missing:
            # Some tools ran, some are absent — keep the graded result and name
            # the gap in the output so "clean" is never read as full coverage.
            all_diagnostics.extend(f"  {tool} — not installed (skipped)" for tool in missing)
        for tool, reason in not_ran:
            all_diagnostics.append(f"  {tool} — DID NOT RUN ({reason})")

        output = "\n".join(all_diagnostics)
        if len(output) > 2000:
            output = output[:2000] + "\n... [truncated]"

        return GuardResult(
            name="static_analysis",
            passed=not had_errors,
            output=output,
        )

    def _check_lsp(self) -> GuardResult:
        """Run configured LSP servers against staged files.

        Uses lsp_tools config key. Only runs tools that exist on PATH.
        Returns FAIL if any tool finds errors.
        """
        if self._is_go:
            return GuardResult(
                name="lsp", passed=True, output="Go compiler covers static analysis — skipped"
            )

        if not self._lsp_tools:
            return GuardResult(name="lsp", passed=True, output="No LSP tools configured")

        all_diagnostics: list[str] = []
        had_errors = False
        missing: list[str] = []
        # DF-GITREINS-POC-55: the nice note of the first server that actually
        # ran; empty while none has (a lane that spawned nothing claims nothing).
        lsp_note = ""

        for tool in self._lsp_tools:
            # TRUST-001: `run_lsp_check` returns [] for a server that is not
            # installed, and an empty list used to read as "clean" — a vacuous
            # pass on the gate the dogfood verdict called out. Check the binary
            # first and record the tool as not-installed instead.
            if not find_lsp_tool(tool):
                missing.append(tool)
                continue
            # DF-GITREINS-POC-55: an LSP server is a long-lived spawned
            # scanner (it indexes the repo on every file), so it runs behind
            # the same nice policy as the one-shot scanners.
            if not lsp_note:
                lsp_note = self._nice_note(tool)
            try:
                # The staged scope keeps the LSP helper's own index discovery
                # (files=None) byte for byte; the working-tree scope hands it
                # the collected set, filtered to the files this tool can grade.
                diags = run_lsp_check(
                    tool,
                    self.workdir,
                    files=(
                        select_lsp_files(tool, self.workdir, self.changed_files)
                        if self.scope == "working-tree"
                        else None
                    ),
                    timeout_per_file=self._lsp_per_file_timeout,
                    init_timeout=self._lsp_init_timeout,
                    nice_level=self._nice.level,
                )
            except Exception as exc:
                logger.warning("lsp %s failed: %s", tool, exc)
                continue

            if not diags:
                all_diagnostics.append(f"  {tool} — clean")
                continue

            for d in diags:
                severity = d.get("severity", "error")
                prefix = "✗" if severity == "error" else "⚠"
                all_diagnostics.append(
                    f"  {prefix} {d['file']}:{d['line']} [{tool}] {d['message']}"
                )
                if severity == "error":
                    had_errors = True

        if not all_diagnostics and missing:
            # Nothing was graded: every configured server is absent.
            return GuardResult(
                name="lsp",
                passed=True,
                output="No LSP tools ran — check lsp_tools config",
                skipped=True,
                skip_reason=f"no LSP tool on PATH ({', '.join(missing)} not installed)",
            )

        if not all_diagnostics:
            # pylsp (or another configured server) never produced diagnostics:
            # it is missing on PATH or crashed on init. TRUST-001: the LSP gate
            # did no work — a skip, named for the tool the user can install.
            return GuardResult(
                name="lsp",
                passed=True,
                output="No LSP tools ran — check lsp_tools config",
                skipped=True,
                skip_reason="no LSP tool ran (install pylsp?)",
            )

        if missing:
            # Some servers ran, some are absent — keep the graded result but
            # name the gap in the output (TRUST-001).
            all_diagnostics.extend(f"  {tool} — not installed (skipped)" for tool in missing)

        output = "\n".join(all_diagnostics)
        if len(output) > 2000:
            output = output[:2000] + "\n... [truncated]"

        return GuardResult(
            name="lsp",
            passed=not had_errors,
            output=output,
            nice_note=lsp_note,
        )

    def _check_security_scan(self) -> GuardResult:
        """Run Antares CVE localization scan against staged files.

        Opt-in guard. The default scanner uses a keyword-based heuristic
        producing zero-confidence "CVE-SIMULATED" findings; real model
        inference requires accessible weights and the optional ML stack.
        Returns FAIL if any finding is produced; PASS otherwise. If the
        optional huggingface_hub/transformers stack isn't installed and
        the scanner can't be imported at all, returns PASS with a
        "not available" note — the guard is opt-in and must never block
        commits when its dependencies are missing.
        """
        try:
            from engine.antares import AntaresScanner
        except ImportError as exc:
            logger.debug("Antares scanner import failed: %s", exc)
            return GuardResult(
                name="security_scan",
                passed=True,
                output="Antares: not available — install huggingface_hub and transformers",
            )

        try:
            scanner = AntaresScanner(self.workdir)
            findings = scanner.scan_staged_files()
        except Exception as exc:
            logger.warning("Antares scan raised: %s", exc)
            return GuardResult(name="security_scan", passed=False, error=str(exc))

        if not findings:
            return GuardResult(name="security_scan", passed=True, output="Antares: clean")

        # Format: one line per finding, capped to keep output bounded.
        lines = [
            f"  • {f.file}:{f.line} [{f.cve_id} conf={f.confidence:.2f}] {f.description}"
            for f in findings[:20]
        ]
        if len(findings) > 20:
            lines.append(f"  ... and {len(findings) - 20} more")

        output = f"Antares: {len(findings)} potential finding(s):\n" + "\n".join(lines)
        if len(output) > 2000:
            output = output[:2000] + "\n... [truncated]"

        return GuardResult(name="security_scan", passed=False, output=output)

    def _check_security_review(self) -> GuardResult:
        """Run the staged security review pipeline over the change set (GR-156).

        Three stages (rules -> localize -> judge) live in
        engine.security_stages; this lane collects the change set, hands it to
        the pipeline, and renders the verdict. Findings fail the lane; a
        degraded stage fails or skips per ``security_review.missing_tool_policy``
        — never a silent pass (AC7). Machine-readable per-stage status rides in
        ``Tier1Result.extra["security_review"]``.
        """
        from engine import security_stages
        from engine.config import SecurityReviewConfig

        sr_block = self.config.get("security_review")
        cfg = SecurityReviewConfig.from_dict(sr_block if isinstance(sr_block, dict) else None)
        # Deleted paths are part of a scope but have no content to grade; the
        # pipeline skips missing files too, so filter them here to keep the
        # empty-scope skip honest.
        files = [f for f in self.changed_files if os.path.isfile(os.path.join(self.workdir, f))]
        if not files:
            return GuardResult(
                name="security_review",
                passed=True,
                output="No files in scope to review",
                skipped=True,
                skip_reason="no files in scope",
            )

        outcome = security_stages.run_staged_review(self.workdir, files, cfg)
        rendered = security_stages.render_outcome(outcome, cfg.min_confidence)
        self._remember_full_output("security_review", rendered)

        failed = outcome.failed_stages()
        skipped_stages = outcome.skipped_stages()
        error = "; ".join(f"{s.stage} ({s.status}): {s.detail}" for s in failed) if failed else ""
        if len(rendered) > 2000:
            rendered = rendered[:2000] + "\n... [truncated]"

        # The lane warning carries non-failing caveats: judge hypotheses it
        # could not cite, and rules-stage partial coverage (GR-GAP-067) — a
        # passing run must never read as full coverage when one of the two
        # optional rules tools is absent from this host.
        warning_lines = [f"unconfirmed: {u}" for u in outcome.unconfirmed[:5]]
        for stage in outcome.stages:
            if stage.notes and not stage.degraded:
                warning_lines.extend(f"{stage.stage} partial coverage: {n}" for n in stage.notes)

        result = GuardResult(
            name="security_review",
            passed=outcome.passed,
            output=rendered,
            error=error,
            skipped=bool(skipped_stages) and not outcome.findings and not failed,
            skip_reason=(
                "; ".join(f"{s.stage}: {s.detail}" for s in skipped_stages)
                if skipped_stages
                else ""
            ),
            warning="\n".join(warning_lines),
        )
        self._security_review_summary = security_stages.outcome_summary(outcome)
        return result

    def _check_data_protection(self) -> GuardResult:
        """Run the opt-in data-protection lane (GR-146).

        Delegates detection to :func:`engine.guards.check_data_protection` with
        the policy resolved for this run. A malformed policy is surfaced as a
        FAIL naming the offending key rather than being swallowed (AC3).
        """
        if self._data_protection_error:
            return GuardResult(
                name="data_protection",
                passed=False,
                error=f"invalid data_protection policy: {self._data_protection_error}",
            )
        separate_scan_root = os.path.realpath(self.scan_root) != os.path.realpath(self.workdir)
        if separate_scan_root and self.scope != "working-tree":
            return GuardResult(
                name="data_protection",
                passed=False,
                error="a separate scan_root requires working-tree scope for data_protection",
            )
        scan_root = self.scan_root
        changed_files = (
            self._scan_root_files() if separate_scan_root else self._scope_files_or_none()
        )
        result: DataProtectionResult = check_data_protection(
            scan_root, changed_files, policy=self._data_protection
        )
        self._data_protection_result = result
        # The lane's output is already scrubbed (safe_value); keep it as the
        # untruncated evidence for the run log so no raw value is reintroduced.
        self._full_outputs["data_protection"] = result.output
        return GuardResult(
            name="data_protection",
            passed=result.passed,
            output=result.output,
            error=result.error,
            warning=result.warning,
            skipped=result.skipped,
            skip_reason=result.skip_reason,
        )

    def _check_go_lint(self) -> GuardResult:
        """Run Go lint checks (delegates to engine.guards)."""
        r = check_go_lint(self.workdir, self._go_scope_files_or_none(), nice_level=self._nice.level)
        return _go_guard_result(r)

    def _check_go_tests(self) -> GuardResult:
        """Run Go tests (delegates to engine.guards)."""
        r = check_go_tests(
            self.workdir,
            timeout=self._test_timeout,
            changed_files=self._go_scope_files_or_none(),
            # DF-GITREINS-POC-45: the configured command now drives this lane
            # too — before, `guards.test_command` reached the Python lane only
            # while `init` printed and the docs promised it everywhere.
            test_command=self.config.get("guards", {}).get("test_command"),
            nice_level=self._nice.level,
            # DAGGER-1068: staged pre-commit commits grade the short argv
            # unless guards.staged_test_command opts back in.
            config=self.config.get("guards", {}),
        )
        return _go_guard_result(r)

    def _check_go_build(self) -> GuardResult:
        """Run Go build (delegates to engine.guards)."""
        r = check_go_build(
            self.workdir, self._go_scope_files_or_none(), nice_level=self._nice.level
        )
        return _go_guard_result(r)
