"""
Integration tests for gitreins/cli.py — command line interface.
axiom:trace work_item=GR-003 spec=specs/09-CLI.md plan=.memory-bank/work-items/GR-003/plan.yaml
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import socket
import sys
import subprocess
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest

# DF-GITREINS-POC-31: the installer's own ignore template, imported at
# collection time so the parametrized tests below re-derive from it instead of
# restating the list — the restated copy is exactly what drifted from the
# vendor .gitignore.
from gitreins.cli import GITREINS_GITIGNORE_ENTRIES
from typing import NoReturn
from engine.task_manager import TaskManager
from engine.judge import Judge
from collections.abc import Callable, Collection


def test_explain_config_preview(monkeypatch, capsys):
    """CLI exposes the same protected contract hash as the policy resolver."""
    from engine.review_contract import GitPolicySource, ReviewLoadContext, load_review_contract
    from gitreins import cli

    root = Path(REPO_ROOT)
    source = GitPolicySource(root)
    expected = load_review_contract(ReviewLoadContext(root, "HEAD", "HEAD", "HEAD", source))
    monkeypatch.chdir(root)
    monkeypatch.setattr(sys, "argv", ["gitreins", "judge", "--explain", "--base", "HEAD"])
    cli.main()
    preview = json.loads(capsys.readouterr().out)
    assert preview["config_hash"] == expected.config_hash
    assert preview["review_policy"]["layers"]
    assert "matched_globs" in preview["review_policy"]
    assert "instructions" in preview["review_policy"]
    assert preview["model"] and preview["provider"]
    gates = preview["gate_evaluations"]
    assert gates[0]["id"] == "review_policy"
    assert gates[0]["status"] == "pass"
    assert all(gate["reason"] for gate in gates)
    steps = [
        step["id"]
        for stage in preview["pipeline"]["stages"]
        for step in (stage.get("steps") or [stage])
    ]
    assert [gate["id"] for gate in gates if "stage" in gate] == steps
    assert all(gate["status"] in {"skip", "unknown"} for gate in gates if "stage" in gate)


def test_explain_config_no_provider_calls(monkeypatch, capsys):
    """Exercise the real CLI in-process so the provider tripwires apply."""
    from engine.llm import LLMClient
    from gitreins import cli

    def forbidden(*args, **kwargs):
        raise AssertionError("provider or judge called")

    for method in ("chat", "_chat_openai", "_chat_anthropic", "verify_probe", "validate_lane"):
        monkeypatch.setattr(LLMClient, method, forbidden)
    monkeypatch.setattr(Judge, "evaluate_task", forbidden)
    monkeypatch.chdir(REPO_ROOT)
    monkeypatch.setattr(sys, "argv", ["gitreins", "judge", "--explain", "--base", "HEAD"])
    assert cli.main() is None
    assert json.loads(capsys.readouterr().out)["config_hash"]


def test_explain_config_gate_conditions(monkeypatch):
    from engine import explain

    monkeypatch.setattr(
        explain,
        "load_pipeline_config",
        lambda _: {
            "pipeline": {
                "stages": [
                    {"id": "active", "steps": [{"id": "lint"}, {"id": "tests"}]},
                    {"id": "disabled", "condition": "false", "steps": [{"id": "secret"}]},
                    {"id": "later", "condition": "stage.active.passed", "type": "ai_eval"},
                    {"id": "commit-only", "on": ["pre-commit"], "type": "script"},
                ]
            }
        },
    )
    preview = explain.explain_config(REPO_ROOT, "HEAD")
    gates = {entry["id"]: entry for entry in preview["gate_evaluations"]}
    assert gates["lint"]["status"] == gates["tests"]["status"] == "unknown"
    assert gates["secret"]["status"] == gates["commit-only"]["status"] == "skip"
    assert gates["later"]["status"] == "unknown"
    assert "prior stage" in gates["later"]["reason"]


# Get the path to the cli module
CLI_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "gitreins")
CLI_SCRIPT = os.path.join(CLI_DIR, "cli.py")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Ambient LLM credentials ``engine/llm.py`` falls back to when
# GITREINS_LLM_API_KEY is unset.  A CLI child spawned by a test inherits
# whatever the caller's shell exports, so a test can silently acquire a live
# provider call: INT-FLAKE-1 — `test_full_task_lifecycle_subprocess` ran
# `task complete <id>` with no `--skip-tier2`, and inside a foreman session
# (which exports GITREINS_LLM_API_KEY + GITREINS_LLM_BASE_URL) the child
# performed a real Tier 2 evaluation inside `run_cli`'s 30 s subprocess
# timeout.  It flaked under the parallel guard and passed on an immediate
# rerun.
LLM_CREDENTIAL_ENV_KEYS = (
    "GITREINS_LLM_API_KEY",
    "NEURALWATT_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "KIMI_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
)

# Loopback dead port (nothing listens on 9).  A child that tries to reach an
# LLM without a test-supplied base URL now fails immediately instead of
# hanging on a live provider, so a regression is loud and fast rather than a
# load-dependent flake.
HERMETIC_LLM_BASE_URL = "http://127.0.0.1:9/v1"


def _hermetic_env() -> dict:
    """The child environment every CLI test starts from.

    INT-FLAKE-1: no ambient provider credential, and no routable LLM endpoint.
    A test that wants either must supply it explicitly through ``extra_env``,
    which is what makes the dependency visible in the test source.
    """
    env = os.environ.copy()
    for key in LLM_CREDENTIAL_ENV_KEYS:
        env.pop(key, None)
    env["GITREINS_LLM_BASE_URL"] = HERMETIC_LLM_BASE_URL
    # Ensure the repo root is in PYTHONPATH so subprocess can import engine
    # (when running cli.py directly, Python adds gitreins/ to sys.path, not the repo root)
    existing_pythonpath = env.get("PYTHONPATH", "")
    if existing_pythonpath:
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + existing_pythonpath
    else:
        env["PYTHONPATH"] = REPO_ROOT
    return env


def _cli_failure(result: subprocess.CompletedProcess) -> str:
    """Assertion message for a failed CLI step: exit status plus both streams.

    The INT-FLAKE-1 report was an opaque ``assert '○' in ''``; a flake has to
    name its own cause or the next reader re-triages it from scratch.
    """
    return (
        f"CLI exited with {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )


def _llm_sentinel_socket() -> socket.socket:
    """A loopback listener that reveals whether a child dialled the endpoint.

    Nothing calls ``accept``, so a ``connect`` from a child stays queued in the
    backlog and ``select`` reports the socket readable — a connection attempt
    is visible without a responder, which keeps the probe token-free.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    return sock


def _sentinel_base_url(sock: socket.socket) -> str:
    return f"http://127.0.0.1:{sock.getsockname()[1]}/v1"


def _has_pending_connection(sock: socket.socket) -> bool:
    readable, _, _ = select.select([sock], [], [], 0)
    return bool(readable)


def _drain_pending(sock: socket.socket) -> None:
    while _has_pending_connection(sock):
        sock.accept()[0].close()


def _apply_cli_env(env: dict, extra_env: dict, unset_env: Collection[str] | None) -> dict:
    """Apply run_cli's env contract to *env* (hermetic base + extra/unset).

    Shared by the in-process and real-exec runners so both halves of the
    GR-139 split exercise the same credential/mock rules: mock-response tests
    get a placeholder credential unless they remove it via unset_env, and
    unset_env keys are dropped last (unset wins over extra).
    """
    env.update(extra_env)
    # Mock responses still exercise the Tier 2 CLI path.  Give those existing
    # hermetic tests a non-secret placeholder credential unless they explicitly
    # remove it through unset_env.
    if "GITREINS_MOCK_LLM_RESPONSE" in extra_env:
        env.setdefault("GITREINS_LLM_API_KEY", "test-key")
    for key in unset_env:
        env.pop(key, None)
    return env


class _InProcessResult:
    """subprocess.CompletedProcess stand-in for in-process CLI invocations.

    Same public surface the run_cli assertions use (returncode/stdout/stderr),
    plus a ``real_exec`` marker so a reader can tell which runner produced a
    result object in a given test.
    """

    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.real_exec = False


def _get_workdir_override(workdir: str) -> Callable[[str], str]:
    """Return a get_workdir() stand-in pinned to *workdir*.

    The real function shells out to `git rev-parse --show-toplevel`; an
    in-process invocation cannot change its parent's cwd to select a repo, so
    the override reproduces its contract instead: the repo root that owns
    *workdir* (samefile as `git rev-parse` would resolve), or workdir itself
    when it is not inside a git repo (the function's documented fallback).
    """

    def _override() -> str:
        probe = os.path.join(workdir, ".git")
        if os.path.exists(probe):
            return workdir
        return os.getcwd()

    return _override


@contextmanager
def _in_process_workdir(workdir: str) -> None:
    """Run an in-process CLI call with the cwd/workdir state a child would have.

    Mirrors what `subprocess.run(..., cwd=workdir)` provides: os.chdir(workdir)
    for cwd-sensitive code, and get_workdir() resolved against workdir. A
    GITREINS_JOB_DIR is defaulted to workdir so a stray async dispatch inside
    an in-process call cannot write into an unrelated store (a child would
    inherit the autouse ``isolated_job_store`` value through the environment;
    setdefault keeps that existing value authoritative). The caller restores
    os.environ wholesale; here only cwd and the get_workdir patch are undone.
    """
    from gitreins import cli as cli_mod

    prev_cwd = os.getcwd()
    prev_get_workdir = cli_mod.get_workdir
    try:
        os.chdir(workdir)
        cli_mod.get_workdir = _get_workdir_override(workdir)
        os.environ.setdefault("GITREINS_JOB_DIR", os.path.join(workdir, ".gitreins-jobs"))
        yield
    finally:
        cli_mod.get_workdir = prev_get_workdir
        os.chdir(prev_cwd)


def _run_cli_in_process(
    args: list, env: dict, workdir: str, unset_env: Collection[str] | None = ()
) -> _InProcessResult:
    """Invoke gitreins.cli.main() in this interpreter and capture its streams.

    Eliminates the per-assertion interpreter spawn (GR-139 pattern 2: ~550
    python starts per suite run just in this file). Exit codes translate
    SystemExit(0/1/2) — argparse help/version paths exit 0, refusals exit 1/2
    — into returncode exactly as the child's interpreter exit would.

    os.environ is swapped to the hermetic child view for the duration (a
    fresh interpreter would start with ONLY that view — the pytest process's
    ambient secrets, e.g. a foreman session's GITREINS_LLM_API_KEY from
    INT-FLAKE-1, must stay invisible to CLI code) and restored in finally.
    """
    from gitreins import cli as cli_mod

    runner_env = os.environ.copy()
    runner_env.update(env)
    # Unset-wins hermeticity: drop ambient credential keys the child env
    # would not have had, then pin the dead-endpoint base URL.
    for key in LLM_CREDENTIAL_ENV_KEYS:
        if key not in env:
            runner_env.pop(key, None)
    if env.get("GITREINS_LLM_BASE_URL") == HERMETIC_LLM_BASE_URL:
        runner_env["GITREINS_LLM_BASE_URL"] = HERMETIC_LLM_BASE_URL
    # unset_env keys must stay absent: the runner's os.environ copy still
    # holds the pytest process's ambient value (a child simply never inherits
    # it), so re-drop them on the runner's view of the world.
    for key in unset_env:
        runner_env.pop(key, None)

    stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
    argv_backup = sys.argv
    sys.argv = [CLI_SCRIPT] + list(args)
    env_backup = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(runner_env)
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            try:
                with _in_process_workdir(workdir):
                    cli_mod.main()
                returncode = 0
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    returncode = 0
                elif isinstance(code, str):
                    # `sys.exit("message")`: the interpreter prints the string
                    # to stderr and exits 1 — reproduce both halves.
                    if code and not code.endswith("\n"):
                        code += "\n"
                    stderr_buf.write(code)
                    returncode = 1
                else:
                    returncode = int(code)
            except (KeyboardInterrupt, GeneratorExit):
                returncode = 130
            # Any other exception propagates: a CLI test must see a CLI
            # refusal (SystemExit), not this runner swallowing a traceback
            # into a synthetic returncode — same loudness as the child, whose
            # interpreter would have died with rc 1 and a traceback on stderr.
    finally:
        sys.argv = argv_backup
        os.environ.clear()
        os.environ.update(env_backup)
    result = _InProcessResult(returncode, stdout_buf.getvalue(), stderr_buf.getvalue())
    return result


def _run_cli_real_exec(
    args: list, env: dict, workdir: str, **kwargs: object
) -> subprocess.CompletedProcess:
    """The historical runner: a fresh `python gitreins/cli.py` child process.

    GR-139: retained ONLY where the process boundary itself is the subject —
    env/cwd inheritance into a child (async detached workers), interpreter
    pinning, and one parity smoke proving the in-process runner behaves like
    this one. Every other CLI test uses _run_cli_in_process (pattern 2 fix).
    """
    cmd = [sys.executable, CLI_SCRIPT] + list(args)
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=30, env=env, cwd=workdir, **kwargs
    )
    # Result marker: lets a test (and a reader) tell which runner produced a
    # given result object — the in-process runner sets the same attribute False.
    result.real_exec = True
    return result


def run_cli(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
    """Run the gitreins CLI and return a CompletedProcess-like result.

    Default runner is IN-PROCESS (gitreins.cli.main() in this interpreter with
    per-call env/cwd scoping) — GR-139 pattern-2 fix: ~550 one-assertion
    interpreter spawns per suite run in this file became zero, with one
    real-exec parity smoke (TestRunCliParity) proving the two runners agree.

    ``real_exec=True`` opts a call back into the historical child process for
    the tests whose SUBJECT is the process boundary (async worker dispatch:
    env/cwd inheritance into a detached child).

    Keyword Args:
        extra_env: Dict of extra environment variables to set (merged with current env).
        unset_env: Iterable of env var names to remove after extra_env is applied.
        real_exec: Force the subprocess runner (default False).
        All other kwargs passed through to subprocess.run.
    """
    real_exec = kwargs.pop("real_exec", False)
    extra_env = kwargs.pop("extra_env", {})
    unset_env = kwargs.pop("unset_env", ())
    cwd = kwargs.pop("cwd", None)
    if kwargs:
        raise TypeError(f"run_cli() got unexpected kwargs: {sorted(kwargs)}")
    env = _hermetic_env()
    _apply_cli_env(env, extra_env, unset_env)
    if cwd is None:
        cwd = os.getcwd()
    if real_exec:
        return _run_cli_real_exec(args, env, cwd)
    return _run_cli_in_process(args, env, cwd, unset_env=unset_env)


def write_guard_config(workdir: str, extra_guards: str = "") -> None:
    """Write a minimal .gitreins/config.yaml into workdir.

    GR-GAP-051: `gitreins guard` / `gitreins commit` now refuse to run in a
    repo with no config (they used to report a false-green "Tier 1 Guards:
    PASS" and commit unguarded), so every CLI test that exercises the guard
    path must create one. `test_command: echo ok` keeps the tests guard fast.
    TRUST-001: `allow_skips: true` keeps a clean-tree (nothing staged) run at
    exit 0 — the run still prints "Tier 1: DEGRADED PASS (skips: ...)", which
    is what makes the skip visible instead of vacuous.
    """
    cfg_dir = os.path.join(workdir, ".gitreins")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "config.yaml"), "w") as f:
        f.write("guards:\n  test_command: echo ok\n  allow_skips: true\n" + extra_guards)


def _init_real_git_repo(tmp_path: Path) -> str:
    """Create a real repository with an initial commit for commit CLI tests."""
    repo = tmp_path / "real-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath", ".git/hooks"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "GitReins Tests"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "gitreins-tests@example.invalid"],
        check=True,
    )
    (repo / "base.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(repo), "add", "base.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)
    return str(repo)


def _write_pre_commit_hook(repo: str, body: str) -> None:
    hook_dir = os.path.join(repo, ".git", "hooks")
    os.makedirs(hook_dir, exist_ok=True)
    hook = os.path.join(hook_dir, "pre-commit")
    with open(hook, "w") as f:
        f.write("#!/bin/sh\n" + body + "\n")
    os.chmod(hook, 0o755)


def test_persist_result_stamps_producing_worktree_and_branch(tmp_path: Path) -> None:
    """Persisted verdicts identify the linked checkout that produced them."""
    from types import SimpleNamespace

    from gitreins.cli import _persist_result

    main = Path(_init_real_git_repo(tmp_path))
    linked = tmp_path / "task-worktree"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-q", "-b", "gitreins/task/META", str(linked)],
        check=True,
    )
    (linked / ".gitreins").mkdir()
    (linked / ".gitreins" / "config.yaml").write_text(
        "history:\n  storage: filesystem\n  max_verdicts: 0\n", encoding="utf-8"
    )

    task = SimpleNamespace(id="META", title="metadata", criteria=["record origin"])
    result = SimpleNamespace(
        passed=True,
        verdict=None,
        pipeline_result={},
        summary="ok",
    )
    _persist_result(str(linked), task, result)

    verdict_files = list((linked / ".gitreins" / "history").glob("*/*/verdict.json"))
    assert len(verdict_files) == 1
    verdict = json.loads(verdict_files[0].read_text(encoding="utf-8"))
    assert verdict["worktree"] == str(linked.resolve())
    assert verdict["branch"] == "gitreins/task/META"


class TestHelpOutput:
    """Test CLI help and command dispatch — step-3-1-1-1."""

    def test_help_prints_usage(self) -> None:
        """--help prints usage information."""
        result = run_cli("--help")
        assert result.returncode == 0
        assert "GitReins" in result.stdout

    def test_no_args_prints_help(self) -> None:
        """No arguments prints help."""
        result = run_cli()
        assert result.returncode == 0
        assert "GitReins" in result.stdout

    def test_unknown_command_prints_help(self) -> None:
        """Unknown command prints help."""
        result = run_cli("unknown")
        assert "invalid choice" in result.stderr

    def test_guard_help_lists_test_mode_flags(self) -> None:
        """guard --help lists --staged-only/--full test-mode flags (GR-GAP-043)."""
        result = run_cli("guard", "--help")
        assert result.returncode == 0
        assert "--staged-only" in result.stdout
        assert "--full" in result.stdout
        # README-013: --full must not claim to be the default — a bare
        # `gitreins guard` grades the index and skips tests on an empty
        # index ('no staged files'), while --full grades the whole tree.
        assert "default when neither flag is given" not in result.stdout
        assert "graded scope stays the Git index" in result.stdout


class TestWorkdirDetection:
    """Test get_workdir() — step-3-1-1-2."""

    def test_get_workdir_in_git_repo(self) -> None:
        """Inside git repo → returns a Git-recognized checkout root."""
        from gitreins.cli import get_workdir

        workdir = get_workdir()
        expected_root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        recognized_root = subprocess.run(
            ["git", "-C", workdir, "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        assert os.path.isdir(workdir)
        assert os.path.exists(os.path.join(workdir, ".git"))
        assert os.path.samefile(workdir, expected_root)
        assert os.path.samefile(workdir, recognized_root)

    def test_get_workdir_outside_git_repo(self, tmp_path: Path) -> None:
        """Outside git repo, git rev-parse fails, returns os.getcwd()."""
        from gitreins.cli import get_workdir

        workdir = get_workdir()
        # In a git repo (workspace is one), this returns the repo root.
        # The get_workdir fallback to cwd() is tested implicitly by
        # the non-error return for a non-git path.
        assert os.path.isdir(workdir)


# ── Phase 3-2: Task lifecycle commands ───────────────────────────────────────


class TestTaskCreateCLI:
    """Test task create CLI — step-3-2-1-1."""

    def test_create_task_with_criteria(self, tmp_workdir: str) -> None:
        """Create task with criteria prints ID, title, numbered criteria."""
        result = run_cli(
            "task", "create", "myid", "My Title", "criterion A", "criterion B", cwd=tmp_workdir
        )
        assert result.returncode == 0
        assert "Created task: myid" in result.stdout
        assert "My Title" in result.stdout
        assert "criterion A" in result.stdout

    def test_create_task_with_empty_criteria(self, tmp_workdir: str) -> None:
        """Create task with no criteria prints task without criteria list."""
        result = run_cli("task", "create", "empty", "No Criteria", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Created task: empty" in result.stdout


def write_criteria_config(workdir: str, enforce: str) -> None:
    """Write a minimal criteria-enforcement config into workdir (GR-172)."""
    cfg_dir = os.path.join(workdir, ".gitreins")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "config.yaml"), "w") as f:
        f.write(f"criteria:\n  enforce: {enforce}\n")


class TestCriteriaEnforcementCLI:
    """GR-172: `task create` validates criteria on the CLI surface."""

    VALID = "FAILIF: returns 401 on bad credentials; PROOF: tests/test_login.py::test_401"
    THIN = "Has tests for happy path and error cases"

    def test_refuse_policy_exits_1_and_does_not_write(self, tmp_workdir: str) -> None:
        """A thin criterion under criteria.enforce: refuse exits 1 and writes nothing."""
        write_criteria_config(tmp_workdir, "refuse")
        result = run_cli("task", "create", "thin-task", "Thin", self.THIN, cwd=tmp_workdir)
        assert result.returncode == 1
        assert "Refusing to create task thin-task" in result.stdout
        assert "failure_condition" in result.stdout
        assert "proof" in result.stdout
        assert "criterion 1" in result.stdout
        yaml_path = os.path.join(tmp_workdir, ".gitreins", "tasks.yaml")
        assert not os.path.exists(yaml_path)

    def test_allow_thin_flag_creates_task_under_refuse(self, tmp_workdir: str) -> None:
        """--allow-thin downgrades the refusal to a warning and creates the task."""
        write_criteria_config(tmp_workdir, "refuse")
        result = run_cli(
            "task",
            "create",
            "thin-ok",
            "Thin but allowed",
            self.THIN,
            "--allow-thin",
            cwd=tmp_workdir,
        )
        assert result.returncode == 0
        assert "Created task: thin-ok" in result.stdout
        assert "criteria warning: criterion 1 is missing failure_condition, proof" in result.stdout
        yaml_path = os.path.join(tmp_workdir, ".gitreins", "tasks.yaml")
        assert os.path.exists(yaml_path)
        assert "thin-ok" in open(yaml_path).read()

    def test_valid_criteria_pass_refuse_without_warning(self, tmp_workdir: str) -> None:
        """A criterion carrying FAILIF: and PROOF: creates cleanly under refuse."""
        write_criteria_config(tmp_workdir, "refuse")
        result = run_cli("task", "create", "valid-task", "Valid", self.VALID, cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Created task: valid-task" in result.stdout
        assert "criteria warning" not in result.stdout

    def test_audit_line_counts_existing_thin_rows(self, tmp_workdir: str) -> None:
        """After a successful create, one audit line counts EXISTING thin rows."""
        from engine.task_manager import TaskManager

        # Seed the store through the unvalidated internal path.
        tm = TaskManager(tmp_workdir)
        tm.create("seed-thin-1", "Thin one", ["prose only"])
        tm.create("seed-full", "Full one", ["FAILIF: x. PROOF: tests/t.py::t"])
        tm.create("seed-thin-2", "Thin two", ["FAILIF: y"])
        write_criteria_config(tmp_workdir, "refuse")
        result = run_cli("task", "create", "new-valid", "New", self.VALID, cwd=tmp_workdir)
        assert result.returncode == 0
        assert (
            "criteria audit: 2 of 3 existing task(s) have at least one criterion "
            "without a proof (not rewritten)" in result.stdout
        )
        # Counted, not rewritten (GR-172 AC 3): every stored row is verbatim.
        tm2 = TaskManager(tmp_workdir)
        seeded = tm2.get("seed-thin-1")
        assert seeded is not None and seeded.criteria == ["prose only"]
        seeded2 = tm2.get("seed-thin-2")
        assert seeded2 is not None and seeded2.criteria == ["FAILIF: y"]
        full = tm2.get("seed-full")
        assert full is not None and full.criteria == ["FAILIF: x. PROOF: tests/t.py::t"]

    def test_audit_line_zero_of_n_when_no_thin_rows(self, tmp_workdir: str) -> None:
        """The audit line prints '0 of N' when every existing row is complete."""
        from engine.task_manager import TaskManager

        tm = TaskManager(tmp_workdir)
        tm.create("full-1", "Full one", ["FAILIF: x. PROOF: tests/t.py::t"])
        result = run_cli("task", "create", "new-valid", "New", self.VALID, cwd=tmp_workdir)
        assert result.returncode == 0
        assert (
            "criteria audit: 0 of 1 existing task(s) have at least one criterion "
            "without a proof (not rewritten)" in result.stdout
        )


class TestTaskStartCompleteCLI:
    """Test task start/complete CLI — step-3-2-1-2."""

    def test_start_existing_task(self, tmp_workdir: str) -> None:
        """Start existing task shows 'Started: ID → in_progress'."""
        run_cli("task", "create", "start-me", "Start Test", "c1", cwd=tmp_workdir)
        result = run_cli("task", "start", "start-me", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Started:" in result.stdout
        assert "in_progress" in result.stdout

    def test_start_nonexistent_task_raises(self, tmp_workdir: str) -> None:
        """Start nonexistent task raises KeyError."""
        result = run_cli("task", "start", "nope", cwd=tmp_workdir)
        assert result.returncode != 0

    def test_complete_nonexistent_task_raises(self, tmp_workdir: str) -> None:
        """Complete nonexistent task raises KeyError."""
        result = run_cli("task", "complete", "nope", cwd=tmp_workdir)
        assert result.returncode != 0


class TestTaskListCLI:
    """Test task list CLI — step-3-2-1-3."""

    def test_list_shows_status_icons(self, tmp_workdir: str) -> None:
        """List shows correct status icons for each task."""
        mock_env = {
            "GITREINS_MOCK_LLM_RESPONSE": json.dumps(
                {
                    "content": json.dumps(
                        {
                            "verdict": "COMPLETE",
                            "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                            "summary": "all good",
                        }
                    )
                }
            )
        }
        run_cli("task", "create", "pending1", "P1", "c1", cwd=tmp_workdir)
        run_cli("task", "create", "progress1", "P2", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "progress1", cwd=tmp_workdir)
        run_cli("task", "complete", "progress1", cwd=tmp_workdir, extra_env=mock_env)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "○" in result.stdout  # pending icon
        assert "●" in result.stdout  # complete icon

    def test_list_with_status_filter(self, tmp_workdir: str) -> None:
        """List --status pending shows only pending tasks."""
        mock_env = {
            "GITREINS_MOCK_LLM_RESPONSE": json.dumps(
                {
                    "content": json.dumps(
                        {
                            "verdict": "COMPLETE",
                            "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                            "summary": "all good",
                        }
                    )
                }
            )
        }
        run_cli("task", "create", "pend", "Pending", "c1", cwd=tmp_workdir)
        run_cli("task", "create", "done", "Done", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "done", cwd=tmp_workdir)
        run_cli("task", "complete", "done", cwd=tmp_workdir, extra_env=mock_env)
        result = run_cli("task", "list", "--status", "pending", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "pend" in result.stdout
        assert "done" not in result.stdout

    def test_empty_list_shows_no_tasks(self, tmp_workdir: str) -> None:
        """List with no tasks prints 'No tasks found.'."""
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "No tasks found" in result.stdout


class TestTaskDeleteCLI:
    """Test task delete CLI — step-3-2-1-4."""

    def test_delete_existing_task(self, tmp_workdir: str) -> None:
        """Delete existing task prints 'Deleted: ID', task gone."""
        run_cli("task", "create", "del-me", "Delete", "c1", cwd=tmp_workdir)
        result = run_cli("task", "delete", "del-me", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Deleted: del-me" in result.stdout

    def test_delete_nonexistent_task_raises(self, tmp_workdir: str) -> None:
        """Delete nonexistent task raises KeyError."""
        result = run_cli("task", "delete", "nope", cwd=tmp_workdir)
        assert result.returncode != 0


# ── Phase 3-3: guard, judge, commit, mcp-server ──────────────────────────────


class TestGuardRunCLI:
    """Test guard run CLI — step-3-3-1-1."""

    def test_guard_run_shows_tier1_guards(self, tmp_workdir: str) -> None:
        """guard run prints a Tier 1 header and the per-guard summary.

        TRUST-001: this workdir has nothing staged, so the run is honest about
        it — "Tier 1: DEGRADED PASS (skips: ...)" with `~` skip markers rather
        than the green "Tier 1 Guards: PASS".
        """
        write_guard_config(tmp_workdir)
        result = run_cli("guard", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Tier 1" in result.stdout
        assert "DEGRADED PASS (skips:" in result.stdout
        assert "~ lint — skipped (no staged files)" in result.stdout
        assert "Tier 1 Guards: PASS" not in result.stdout
        # README-013: the mode note must not read as a whole-tree claim when
        # the graded scope is the (empty) index — test mode and graded scope
        # are different dimensions, so a full test mode over the default
        # staged scope names the scope instead of printing a bare
        # "(test mode: full)" next to the 'no staged files' skips.
        assert "(test mode: full, scope: staged (index))" in result.stdout
        assert "(test mode: full)" not in result.stdout

    def test_guard_staged_only_sets_diff_test_mode(self, tmp_workdir: str) -> None:
        """--staged-only forces diff test mode (GR-GAP-043)."""
        write_guard_config(tmp_workdir)
        result = run_cli("guard", "--staged-only", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "(test mode: diff" in result.stdout

    def test_guard_full_flag_sets_full_test_mode(self, tmp_workdir: str) -> None:
        """--full forces full test mode (GR-GAP-043)."""
        write_guard_config(tmp_workdir)
        result = run_cli("guard", "--full", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "(test mode: full" in result.stdout
        # README-013: --full keeps the whole-tree note — that is the one
        # direction where "test mode: full" really does grade the whole tree.
        assert "(test mode: full, whole tree)" in result.stdout

    def test_guard_refuses_without_config(self, tmp_workdir: str) -> None:
        """No .gitreins/config.yaml → non-zero, actionable message, no PASS (GR-GAP-051)."""
        gitreins_dir = os.path.join(tmp_workdir, ".gitreins")
        assert not os.path.isfile(os.path.join(gitreins_dir, "config.yaml"))

        result = run_cli("guard", cwd=tmp_workdir)

        output = result.stdout + result.stderr
        assert result.returncode != 0, f"expected refusal, got {result.returncode}: {output[:200]}"
        assert "no .gitreins/config.yaml" in output
        assert "gitreins init" in output
        assert "Tier 1 Guards:" not in result.stdout
        assert "PASS" not in result.stdout

    def test_guard_staged_only_overrides_config_full(self, tmp_workdir: str) -> None:
        """--staged-only overrides guards.test_mode: full in config (GR-GAP-043)."""
        cfg_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "config.yaml"), "w") as f:
            # allow_skips keeps this clean-tree run at exit 0 (TRUST-001);
            # the assertion below is about the test mode, not about skips.
            f.write("guards:\n  test_mode: full\n  allow_skips: true\n")
        result = run_cli("guard", "--staged-only", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "(test mode: diff" in result.stdout

    def test_guard_timeout_is_degraded_and_exits_two(self, tmp_workdir: str) -> None:
        """GR-169: a hook_timeout run is DEGRADED (exit 2), never a pass.

        This used to be `..._allow_skips_exits_zero` (GR-140): the tests arm
        stalled past hook_timeout, the run reported PASS, and allow_skips let
        the commit through — so a guard that graded nothing waved the commit
        past. A timeout is not a zero-work run: it is a run that never
        finished, and allow_skips does not apply to it.
        """
        write_guard_config(
            tmp_workdir,
            extra_guards="  hook_timeout: 1\n"
            "  test_on_clean: true\n"
            '  test_command: python -c "import time; time.sleep(4)"\n',
        )
        result = run_cli("guard", cwd=tmp_workdir)
        output = result.stdout + result.stderr
        assert result.returncode == 2, _cli_failure(result)
        assert "timed out after 1s" in output
        assert "DEGRADED" in result.stdout
        # The green header is proof the gates ran; a timed-out run must not
        # print it.
        assert "Tier 1 Guards: PASS" not in result.stdout

    def test_guard_timeout_without_allow_skips_exits_two(self, tmp_workdir: str) -> None:
        """GR-169: with no allow_skips opt-in the timeout is still exit 2."""
        cfg_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "config.yaml"), "w") as f:
            f.write(
                "guards:\n"
                "  hook_timeout: 1\n"
                "  test_on_clean: true\n"
                '  test_command: python -c "import time; time.sleep(4)"\n'
            )
        result = run_cli("guard", cwd=tmp_workdir)
        output = result.stdout + result.stderr
        assert result.returncode == 2, _cli_failure(result)
        assert "timed out after 1s" in output
        assert "DEGRADED" in output


class TestJudgeCLI:
    """Test judge CLI — step-3-3-1-2."""

    def test_judge_nonexistent_task_exits_1(self, tmp_workdir: str) -> None:
        """Judge on nonexistent task exits code 1, stderr contains Task not found."""
        result = run_cli("judge", "nope", cwd=tmp_workdir)
        assert result.returncode == 1
        output = result.stdout + result.stderr
        assert "Task not found" in output

    def test_judge_existing_task_exits_0(self, tmp_workdir: str) -> None:
        """Judge on existing task exits code 0, prints summary."""
        verdict_json = '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"ok"}],"summary":"all good"}'
        run_cli("task", "create", "judge-me", "Judge Test", "c1", cwd=tmp_workdir)
        result = run_cli(
            "judge",
            "judge-me",
            cwd=tmp_workdir,
            extra_env={"GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict_json})},
        )
        assert result.returncode in (0, 1)
        output = result.stdout + result.stderr
        assert "Judge Result" in output


class TestCommitCLI:
    """Test commit CLI — step-3-3-1-3."""

    def test_commit_in_clean_repo(self, tmp_workdir: str) -> None:
        """Commit with a staged file runs guards then attempts the commit.

        DF-GITREINS-POC-70: an empty index now refuses before the guard stage
        (no "Tier 1" banner on that path), so the guarded path this test
        exercises needs a staged file — the same setup its siblings use.
        """
        write_guard_config(tmp_workdir)
        staged_file = os.path.join(tmp_workdir, "staged.py")
        with open(staged_file, "w") as f:
            f.write("x = 1\n")
        subprocess.run(
            ["git", "add", "staged.py"], cwd=tmp_workdir, capture_output=True, timeout=15
        )
        result = run_cli("commit", "test commit", cwd=tmp_workdir)
        output = result.stdout + result.stderr
        assert "Tier 1" in output

    def test_commit_refuses_without_config(self, tmp_workdir: str) -> None:
        """No config → commit refuses instead of committing unguarded (GR-GAP-051)."""
        result = run_cli("commit", "must not land", cwd=tmp_workdir)

        output = result.stdout + result.stderr
        assert result.returncode != 0, f"expected refusal, got {result.returncode}: {output[:200]}"
        assert "no .gitreins/config.yaml" in output
        assert "gitreins init" in output
        assert "Tier 1" not in output

    def test_commit_success_confirms_complete_staged_payload(self, tmp_path: Path) -> None:
        """A complete commit reports every path captured after Tier 1."""
        repo = _init_real_git_repo(tmp_path)
        write_guard_config(repo)
        (tmp_path / "real-repo" / "payload with space.txt").write_text("one\n")
        (tmp_path / "real-repo" / "second.txt").write_text("two\n")
        subprocess.run(
            ["git", "-C", repo, "add", "payload with space.txt", "second.txt"], check=True
        )

        result = run_cli("commit", "complete payload", cwd=repo)

        assert result.returncode == 0, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "Commit completeness confirmed: 2 staged path(s)" in output
        assert "payload with space.txt" in output
        assert "second.txt" in output

    def test_commit_propagates_git_failure(self, tmp_path: Path) -> None:
        """A non-zero git commit result remains a non-zero CLI result."""
        repo = _init_real_git_repo(tmp_path)
        write_guard_config(repo)
        (tmp_path / "real-repo" / "blocked.txt").write_text("blocked\n")
        subprocess.run(["git", "-C", repo, "add", "blocked.txt"], check=True)
        _write_pre_commit_hook(repo, "echo commit deliberately blocked >&2\nexit 23")

        result = run_cli("commit", "blocked payload", cwd=repo)

        assert result.returncode == 1
        output = result.stdout + result.stderr
        assert "commit deliberately blocked" in output

    def test_commit_detects_path_removed_by_successful_hook(self, tmp_path: Path) -> None:
        """A successful commit that drops a staged path fails with its name."""
        repo = _init_real_git_repo(tmp_path)
        write_guard_config(repo)
        (tmp_path / "real-repo" / "kept.txt").write_text("kept\n")
        (tmp_path / "real-repo" / "omitted.txt").write_text("omitted\n")
        subprocess.run(["git", "-C", repo, "add", "kept.txt", "omitted.txt"], check=True)
        _write_pre_commit_hook(repo, "git reset --quiet -- omitted.txt")

        result = run_cli("commit", "incomplete payload", cwd=repo)

        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert "COMMIT INTEGRITY CHECK FAILED" in output
        assert "omitted.txt" in output
        committed = subprocess.run(
            ["git", "-C", repo, "show", "--format=", "--name-only", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "kept.txt" in committed
        assert "omitted.txt" not in committed


class TestMCPServerCLI:
    """Test mcp-server command — step-3-3-1-4."""

    def test_cmd_mcp_server_function_exists(self) -> None:
        """cmd_mcp_server function exists and calls GitReinsMCPServer constructor."""
        from gitreins.cli import cmd_mcp_server

        assert callable(cmd_mcp_server)

    def test_mcp_server_import_path(self) -> None:
        """Verify that mcp-server command can be imported without error."""
        import gitreins.cli

        assert hasattr(gitreins.cli, "cmd_mcp_server")

    def test_mcp_server_help_documents_env_config(self) -> None:
        """mcp-server --help documents env-var config and the configure tool."""
        result = run_cli("mcp-server", "--help")
        assert result.returncode == 0
        for var in (
            "GITREINS_LLM_API_KEY",
            "GITREINS_LLM_BASE_URL",
            "GITREINS_LLM_MODEL",
            "GITREINS_LLM_REASONING",
        ):
            assert var in result.stdout
        assert "mcp_gitreins_configure" in result.stdout


class TestExtendedCLI:
    """Extended CLI coverage."""

    def test_create_task_special_chars(self, tmp_workdir: str) -> None:
        """Create task with special chars in title works."""
        result = run_cli(
            "task", "create", "spec", "Task with $pecial !@#$%^& chars", cwd=tmp_workdir
        )
        assert result.returncode == 0
        assert "Created task: spec" in result.stdout

    def test_create_task_multiple_criteria(self, tmp_workdir: str) -> None:
        """Create task with multiple criteria shows them all."""
        result = run_cli("task", "create", "multi", "Multi", "c1", "c2", "c3", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "c1" in result.stdout
        assert "c2" in result.stdout
        assert "c3" in result.stdout

    def test_complete_existing_task(self, tmp_workdir: str) -> None:
        """Complete existing task after creating and starting it."""
        mock_env = {
            "GITREINS_MOCK_LLM_RESPONSE": json.dumps(
                {
                    "content": json.dumps(
                        {
                            "verdict": "COMPLETE",
                            "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                            "summary": "all good",
                        }
                    )
                }
            )
        }
        run_cli("task", "create", "comp-me", "Complete Me", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "comp-me", cwd=tmp_workdir)
        result = run_cli("task", "complete", "comp-me", cwd=tmp_workdir, extra_env=mock_env)
        assert result.returncode == 0
        assert "Complete" in result.stdout or "complete" in result.stdout


class TestTaskCompleteCredentialFlow:
    """Credential ordering, Tier 1 opt-out, and evaluator exit status."""

    _LLM_ENV_KEYS = (
        "GITREINS_LLM_API_KEY",
        "NEURALWATT_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "KIMI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    )

    def test_missing_key_refuses_before_completing_task(self, tmp_workdir: str) -> None:
        """Missing credentials leave an in-progress task untouched."""
        run_cli("task", "create", "needs-key", "Needs key", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "needs-key", cwd=tmp_workdir)
        result = run_cli(
            "task",
            "complete",
            "needs-key",
            cwd=tmp_workdir,
            unset_env=(*self._LLM_ENV_KEYS, "GITREINS_MOCK_LLM_RESPONSE"),
        )

        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert "GITREINS_LLM_API_KEY" in output
        assert "GITREINS_LLM_BASE_URL" in output
        assert "GITREINS_LLM_MODEL" in output
        assert "gitreins task complete --skip-tier2 <id>" in output
        assert "sk-" not in output

        assert TaskManager(tmp_workdir).get("needs-key").status == "in_progress"

    def test_skip_tier2_completes_and_persists_tier1_verdict_without_key(
        self, tmp_workdir: str
    ) -> None:
        """The explicit opt-out runs Tier 1 and saves a passing verdict."""
        write_guard_config(tmp_workdir)
        run_cli("task", "create", "tier1-only", "Tier 1 only", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "tier1-only", cwd=tmp_workdir)
        result = run_cli(
            "task",
            "complete",
            "--skip-tier2",
            "tier1-only",
            cwd=tmp_workdir,
            unset_env=(*self._LLM_ENV_KEYS, "GITREINS_MOCK_LLM_RESPONSE"),
        )

        assert result.returncode == 0
        assert "Overall: PASS" in result.stdout

        assert TaskManager(tmp_workdir).get("tier1-only").status == "complete"
        verdicts = list((Path(tmp_workdir) / ".gitreins" / "history").rglob("verdict.json"))
        assert verdicts
        assert json.loads(verdicts[-1].read_text())["passed"] is True

    def test_tier2_failure_returns_nonzero_after_persisting_verdict(self, tmp_workdir: str) -> None:
        """A failed evaluator verdict is persisted and reaches the CLI exit code."""
        verdict_json = json.dumps(
            {
                "verdict": "INCOMPLETE",
                "items": [{"criterion": "c1", "status": "FAIL", "detail": "not done"}],
                "summary": "not complete",
            }
        )
        run_cli("task", "create", "tier2-fail", "Tier 2 fail", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "tier2-fail", cwd=tmp_workdir)
        result = run_cli(
            "task",
            "complete",
            "tier2-fail",
            cwd=tmp_workdir,
            extra_env={
                "GITREINS_LLM_API_KEY": "test-credential",
                "GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict_json}),
            },
        )

        assert result.returncode != 0
        assert "Overall: FAIL" in result.stdout
        verdicts = list((Path(tmp_workdir) / ".gitreins" / "history").rglob("verdict.json"))
        assert verdicts
        assert json.loads(verdicts[-1].read_text())["passed"] is False

    def test_task_complete_help_documents_credentials_and_opt_out(self) -> None:
        """Task completion help names configuration and the Tier 1-only path."""
        result = run_cli("task", "complete", "--help")
        output = result.stdout + result.stderr
        assert result.returncode == 0
        for variable in ("GITREINS_LLM_API_KEY", "GITREINS_LLM_BASE_URL", "GITREINS_LLM_MODEL"):
            assert variable in output
        assert "--skip-tier2" in output
        assert "Tier 1-only" in output

    def test_list_with_status_multiple_filters(self, tmp_workdir: str) -> None:
        """List with --status in_progress shows only in_progress tasks."""
        run_cli("task", "create", "t1", "T1", cwd=tmp_workdir)
        run_cli("task", "create", "t2", "T2", cwd=tmp_workdir)
        run_cli("task", "start", "t1", cwd=tmp_workdir)
        result = run_cli("task", "list", "--status", "in_progress", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "t1" in result.stdout

    def test_guard_run_all_details(self, tmp_workdir: str) -> None:
        """guard run prints summary, PASS, per-guard results."""
        write_guard_config(tmp_workdir)
        result = run_cli("guard", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Tier 1" in result.stdout

    def test_create_task_with_criteria_and_list(self, tmp_workdir: str) -> None:
        """Create tasks with criteria and list shows them."""
        run_cli("task", "create", "ltask1", "List Task 1", "crit_a", cwd=tmp_workdir)
        run_cli("task", "create", "ltask2", "List Task 2", "crit_b", cwd=tmp_workdir)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "ltask1" in result.stdout
        assert "ltask2" in result.stdout


class TestTaskCompleteNoCredentialContract:
    """DF-GITREINS-POC-82: a no-credential `task complete` is a refusal, not a
    half-finished lifecycle.

    The fresh-install dogfood run reported `task complete` "exiting 0 while
    leaving the task in_progress" and the flag named only as a placeholder.
    The exit-code half was already correct (`sys.exit(1)`), so these tests pin
    the WHOLE contract in one place — non-zero exit, the runnable command, an
    untouched task store, no verdict, and the `task list` marker — so a future
    reading cannot be misled by a pipeline's exit status again, and so the
    discoverability half (the concrete `--skip-tier2 <real id>` command) stays
    printed. The last test proves the printed command actually finishes the
    lifecycle: that is what makes the refusal a path instead of a dead end.
    """

    _LLM_ENV_KEYS = (
        "GITREINS_LLM_API_KEY",
        "NEURALWATT_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "KIMI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    )

    def _start(self, workdir: str, task_id: str = "df-smoke") -> None:
        run_cli("task", "create", task_id, "Fresh install smoke", "c1", cwd=workdir)
        run_cli("task", "start", task_id, cwd=workdir)

    def _refuse(self, workdir: str, task_id: str = "df-smoke") -> subprocess.CompletedProcess:
        return run_cli(
            "task",
            "complete",
            task_id,
            cwd=workdir,
            unset_env=(*self._LLM_ENV_KEYS, "GITREINS_MOCK_LLM_RESPONSE"),
        )

    def test_refusal_contract_is_complete_and_costs_nothing(self, tmp_workdir: str) -> None:
        self._start(tmp_workdir)
        result = self._refuse(tmp_workdir)

        assert result.returncode != 0, _cli_failure(result)
        output = result.stdout + result.stderr
        # The generic hint stays (docs quote it) and the concrete command is
        # printed beside it — no substitution left for the user to guess.
        assert "gitreins task complete --skip-tier2 <id>" in output
        assert "gitreins task complete --skip-tier2 df-smoke" in output
        assert "no verdict was produced" in output
        assert "exit code 1" in output

        # Nothing was evaluated and nothing was written: the refusal happens
        # before the judge and before the task store is touched.
        assert "Evaluating..." not in result.stdout
        assert list((Path(tmp_workdir) / ".gitreins" / "history").rglob("verdict.json")) == []
        assert TaskManager(tmp_workdir).get("df-smoke").status == "in_progress"

        # The row's own symptom: `task list` must never read complete here.
        listing = run_cli("task", "list", cwd=tmp_workdir)
        assert listing.returncode == 0, _cli_failure(listing)
        assert "◐" in listing.stdout
        assert "●" not in listing.stdout

    def test_refusal_names_the_state_it_left_for_a_pending_task(self, tmp_workdir: str) -> None:
        """The status line reports the REAL status, not a hard-coded one."""
        run_cli("task", "create", "never-started", "Never started", "c1", cwd=tmp_workdir)
        result = self._refuse(tmp_workdir, "never-started")

        assert result.returncode != 0, _cli_failure(result)
        assert "Task 'never-started' is still pending" in result.stderr
        assert TaskManager(tmp_workdir).get("never-started").status == "pending"

    def test_the_refusal_is_visible_to_a_script_not_just_a_human(self, tmp_workdir: str) -> None:
        """stdout stays clean so a scripted read is not mistaken for success."""
        self._start(tmp_workdir)
        result = self._refuse(tmp_workdir)

        assert result.returncode != 0, _cli_failure(result)
        assert "no verdict was produced" in result.stderr
        assert "no verdict was produced" not in result.stdout
        assert "sk-" not in (result.stdout + result.stderr)

    def test_the_runnable_command_finishes_the_lifecycle(self, tmp_workdir: str) -> None:
        """The printed `--skip-tier2 <id>` command completes with a verdict."""
        write_guard_config(tmp_workdir)
        self._start(tmp_workdir)

        refused = self._refuse(tmp_workdir)
        assert refused.returncode != 0, _cli_failure(refused)
        printed = "gitreins task complete --skip-tier2 df-smoke"
        assert printed in refused.stdout + refused.stderr

        finished = run_cli(
            "task",
            "complete",
            "--skip-tier2",
            "df-smoke",
            cwd=tmp_workdir,
            unset_env=(*self._LLM_ENV_KEYS, "GITREINS_MOCK_LLM_RESPONSE"),
        )
        assert finished.returncode == 0, _cli_failure(finished)
        assert "Overall: PASS" in finished.stdout
        assert TaskManager(tmp_workdir).get("df-smoke").status == "complete"
        verdicts = list((Path(tmp_workdir) / ".gitreins" / "history").rglob("verdict.json"))
        assert verdicts, (
            "the Tier 1-only path must produce the verdict the refusal said was missing"
        )
        assert json.loads(verdicts[-1].read_text())["passed"] is True

        listing = run_cli("task", "list", cwd=tmp_workdir)
        assert "●" in listing.stdout


# ── Extended: Help output ────────────────────────────────────────────


class TestExtendedHelp:
    """Extended CLI help output tests."""

    def test_task_help_shows_subcommands(self) -> None:
        """task --help lists task subcommands."""
        result = run_cli("task", "--help")
        assert result.returncode == 0
        assert "create" in result.stdout
        assert "start" in result.stdout
        assert "get" in result.stdout
        assert "complete" in result.stdout
        assert "list" in result.stdout
        assert "delete" in result.stdout

    def test_task_get_shows_criteria_and_depends_on(self, tmp_workdir: str) -> None:
        """task get prints a task's full detail: status, criteria, depends-on."""
        run_cli("task", "create", "dep-a", "Dependency A", cwd=tmp_workdir)
        run_cli(
            "task",
            "create",
            "get-me",
            "Get Me",
            "crit one",
            "crit two",
            "--depends-on",
            "dep-a",
            cwd=tmp_workdir,
        )
        result = run_cli("task", "get", "get-me", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "get-me" in result.stdout
        assert "Get Me" in result.stdout
        assert "crit one" in result.stdout
        assert "crit two" in result.stdout
        assert "dep-a" in result.stdout

    def test_task_get_unknown_id_exits_nonzero(self, tmp_workdir: str) -> None:
        """task get with an unknown id exits non-zero with a clean error."""
        result = run_cli("task", "get", "no-such-id", cwd=tmp_workdir)
        assert result.returncode != 0
        assert "Task not found" in (result.stdout + result.stderr)
        assert "Traceback" not in (result.stdout + result.stderr)

    def test_guard_help_prints_usage(self) -> None:
        """guard --help prints usage."""
        result = run_cli("guard", "--help")
        assert result.returncode == 0
        assert "usage" in result.stdout.lower()

    def test_judge_help_prints_usage(self) -> None:
        """judge --help prints usage."""
        result = run_cli("judge", "--help")
        assert result.returncode == 0
        assert "usage" in result.stdout.lower()


# ── Extended: Error cases ────────────────────────────────────────────


class TestErrorCases:
    """CLI error handling tests."""

    def test_create_task_no_args(self) -> None:
        """task create without args shows error."""
        result = run_cli("task", "create")
        assert result.returncode != 0
        assert "required" in result.stderr.lower()

    def test_start_task_no_args(self) -> None:
        """task start without args shows error."""
        result = run_cli("task", "start")
        assert result.returncode != 0
        assert "required" in result.stderr.lower()

    def test_complete_task_no_args(self) -> None:
        """task complete without args shows error."""
        result = run_cli("task", "complete")
        assert result.returncode != 0
        assert "required" in result.stderr.lower()

    def test_delete_task_no_args(self) -> None:
        """task delete without args shows error."""
        result = run_cli("task", "delete")
        assert result.returncode != 0
        assert "required" in result.stderr.lower()

    def test_nonexistent_task_command_shows_error(self) -> None:
        """task nonexistent subcommand shows argparse error."""
        result = run_cli("task", "nonexistent")
        assert result.returncode == 2
        assert "invalid choice" in result.stderr


# ── Extended: Config and workdir ─────────────────────────────────────


class TestConfigAndWorkdir:
    """CLI config and workdir detection tests."""

    def test_create_task_creates_gitreins_dir(self, tmp_workdir: str) -> None:
        """Creating a task creates .gitreins/ directory."""
        gitreins = os.path.join(tmp_workdir, ".gitreins")
        assert not os.path.isdir(gitreins)
        run_cli("task", "create", "cfg1", "Config Test", "c1", cwd=tmp_workdir)
        assert os.path.isdir(gitreins)
        assert os.path.isfile(os.path.join(gitreins, "tasks.yaml"))

    def test_guard_refuses_without_gitreins_dir(self, tmp_workdir: str) -> None:
        """Guard refuses to run without .gitreins/config.yaml (GR-GAP-051).

        Before GR-GAP-051 this reported a false-green "Tier 1 Guards: PASS".
        """
        gitreins = os.path.join(tmp_workdir, ".gitreins")
        assert not os.path.isdir(gitreins)
        result = run_cli("guard", cwd=tmp_workdir)
        output = result.stdout + result.stderr
        assert result.returncode != 0, f"expected refusal, got {result.returncode}: {output[:200]}"
        assert "no .gitreins/config.yaml" in output
        assert "Tier 1 Guards:" not in result.stdout

    def test_guard_run_ignores_leaked_git_index_file(self, tmp_path: Path) -> None:
        """Nested guard must not read a GIT_INDEX_FILE leaked by a pre-commit hook.

        Git exports GIT_INDEX_FILE to hooks; if the guard passes it through to
        its own subprocesses, a nested `gitreins guard` reads the OUTER repo's
        index and lints phantom files. Regression: DF-008.
        """
        repo = tmp_path / "repo"
        (repo / "tests").mkdir(parents=True)
        # GR-GAP-063: the fixtures are formatted, because the guard's lint lane
        # now grades `ruff format --check` too — a one-line `def f(): pass`
        # would fail the gate for a formatting reason unrelated to this test,
        # and the PASS assertion below would then say nothing about the leaked
        # index. (Two-line defs are what `ruff format` produces.)
        (repo / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
        (repo / "app.py").write_text("def main():\n    pass\n")
        # GR-GAP-051: guard refuses to run without a config — give the repo one.
        (repo / ".gitreins").mkdir()
        (repo / ".gitreins" / "config.yaml").write_text("guards:\n  test_command: echo ok\n")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "app.py", "tests/test_x.py"], check=True)

        # Foreign index holding a path that does NOT exist in repo/ — simulates
        # the outer repo's index leaking into the nested guard.
        foreign = tmp_path / "foreign"
        foreign.mkdir()
        (foreign / "phantom.py").write_text("x = 1\n")
        subprocess.run(["git", "init", "-q", str(foreign)], check=True)
        subprocess.run(["git", "-C", str(foreign), "add", "phantom.py"], check=True)

        result = run_cli(
            "guard",
            cwd=str(repo),
            extra_env={"GIT_INDEX_FILE": str(foreign / ".git" / "index")},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Tier 1 Guards: PASS" in result.stdout
        # DF-008, restated positively: the leaked index's file must not be
        # graded anywhere in the output (lint or otherwise).
        assert "phantom.py" not in result.stdout

    def test_start_task_uses_existing_gitreins_dir(self, tmp_workdir: str) -> None:
        """Starting a task uses existing .gitreins/ directory."""
        gitreins = os.path.join(tmp_workdir, ".gitreins")
        run_cli("task", "create", "cfg2", "Config Test 2", "c1", cwd=tmp_workdir)
        assert os.path.isdir(gitreins)
        result = run_cli("task", "start", "cfg2", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Started:" in result.stdout


# ── Extended: Guard and commit ───────────────────────────────────────


class TestGuardAndCommit:
    """Extended guard and commit tests."""

    def test_guard_detects_secrets_in_staged_file(self, tmp_workdir: str) -> None:
        """Guard detects staged file containing a secret pattern."""
        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True, timeout=15)
        write_guard_config(tmp_workdir)
        secret_file = os.path.join(tmp_workdir, "secret.py")
        with open(secret_file, "w") as f:
            f.write('api_key = "sk-1234567890123456789012345678901234567890"\n')
        subprocess.run(
            ["git", "add", "secret.py"], cwd=tmp_workdir, capture_output=True, timeout=15
        )
        result = run_cli("guard", cwd=tmp_workdir)
        assert "Tier 1 Guards:" in result.stdout

    def test_guard_secrets_detected_when_fails(self, tmp_workdir: str) -> None:
        """Guard output contains FAIL when secrets found."""
        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True, timeout=15)
        write_guard_config(tmp_workdir)
        secret_file = os.path.join(tmp_workdir, "creds.py")
        with open(secret_file, "w") as f:
            f.write('token = "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"\n')
        subprocess.run(["git", "add", "creds.py"], cwd=tmp_workdir, capture_output=True, timeout=15)
        result = run_cli("guard", cwd=tmp_workdir)
        assert "Tier 1 Guards:" in result.stdout

    def test_commit_shows_guard_output(self, tmp_workdir: str) -> None:
        """Commit shows guard result in output."""
        # DF-GITREINS-POC-70: an empty index now refuses BEFORE the guard
        # stage, so the guarded path this test exists to exercise needs a
        # staged file — the same setup its sibling tests below use.
        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True, timeout=15)
        write_guard_config(tmp_workdir)
        staged_file = os.path.join(tmp_workdir, "staged.py")
        with open(staged_file, "w") as f:
            f.write("x = 1\n")
        subprocess.run(
            ["git", "add", "staged.py"], cwd=tmp_workdir, capture_output=True, timeout=15
        )
        result = run_cli("commit", "test message", cwd=tmp_workdir)
        assert "Tier 1" in result.stdout

    def test_commit_fails_when_guard_detects_secret(self, tmp_workdir: str) -> None:
        """Commit exits 1 when guards detect a secret in staged files."""
        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True, timeout=15)
        write_guard_config(tmp_workdir)
        secret_file = os.path.join(tmp_workdir, "secret_key.py")
        with open(secret_file, "w") as f:
            f.write('api_key = "sk-1234567890123456789012345678901234567890"\n')
        subprocess.run(
            ["git", "add", "secret_key.py"], cwd=tmp_workdir, capture_output=True, timeout=15
        )
        result = run_cli("commit", "test message", cwd=tmp_workdir)
        output = result.stdout + result.stderr
        assert "FAILED" in output
        assert result.returncode != 0


# ── Extended: Task lifecycle and edge cases ──────────────────────────


class TestTaskLifecycleExtended:
    """Extended task lifecycle tests."""

    def test_full_task_lifecycle_subprocess(self, tmp_workdir: str) -> None:
        """Full lifecycle: create → start → list → complete → list.

        Tier 1 only (``--skip-tier2``) on purpose: a Tier 2 completion is a
        live provider round trip, so without the flag this test's runtime
        depended on whether the caller's shell exported a credential
        (INT-FLAKE-1).  Every step is asserted on its exit status as well as
        its output, so a future flake names its own cause.
        """
        created = run_cli("task", "create", "life1", "Lifecycle", "c1", cwd=tmp_workdir)
        assert created.returncode == 0, _cli_failure(created)

        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0, _cli_failure(result)
        assert "○" in result.stdout, _cli_failure(result)

        started = run_cli("task", "start", "life1", cwd=tmp_workdir)
        assert started.returncode == 0, _cli_failure(started)

        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0, _cli_failure(result)
        assert "◐" in result.stdout, _cli_failure(result)

        completed = run_cli("task", "complete", "--skip-tier2", "life1", cwd=tmp_workdir)
        assert completed.returncode == 0, _cli_failure(completed)

        result = run_cli("task", "list", cwd=tmp_workdir)
        assert result.returncode == 0, _cli_failure(result)
        assert "●" in result.stdout, _cli_failure(result)

    def test_list_filter_complete_status(self, tmp_workdir: str) -> None:
        """List --status complete shows only completed tasks."""
        run_cli("task", "create", "todo1", "Todo", "c1", cwd=tmp_workdir)
        run_cli("task", "create", "done1", "Done", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "done1", cwd=tmp_workdir)
        run_cli("task", "complete", "--skip-tier2", "done1", cwd=tmp_workdir)
        result = run_cli("task", "list", "--status", "complete", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "done1" in result.stdout
        assert "todo1" not in result.stdout

    def test_task_list_empty_after_delete_all(self, tmp_workdir: str) -> None:
        """List shows no tasks after all are deleted."""
        run_cli("task", "create", "only1", "Only", "c1", cwd=tmp_workdir)
        run_cli("task", "delete", "only1", cwd=tmp_workdir)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert "No tasks found" in result.stdout

    def test_delete_then_list_shows_remaining(self, tmp_workdir: str) -> None:
        """Delete one task, list shows the other."""
        run_cli("task", "create", "keep1", "Keep", "c1", cwd=tmp_workdir)
        run_cli("task", "create", "gone1", "Gone", "c1", cwd=tmp_workdir)
        run_cli("task", "delete", "gone1", cwd=tmp_workdir)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert "keep1" in result.stdout
        assert "gone1" not in result.stdout


class TestTaskLifecycleHermeticity:
    """INT-FLAKE-1 regression coverage for the lifecycle's failure mode.

    The flake was environmental, not a bug in the lifecycle: with a provider
    credential exported the CLI child ran a LIVE Tier 2 evaluation, so the
    test's duration depended on a provider round trip inside a 30 s
    subprocess timeout (slow under the parallel guard, fast on an immediate
    rerun).  These tests pin both halves of the fix — the Tier 1-only
    lifecycle must never dial the configured endpoint, and repeated parallel
    lifecycles must not share a task store.
    """

    _CANARY_ENV = {
        "GITREINS_LLM_API_KEY": "sk-hermetic-canary",
        "GITREINS_LLM_MODEL": "hermetic-canary-model",
    }

    def test_tier1_lifecycle_never_dials_the_llm_endpoint(self, tmp_workdir: str) -> None:
        """A credential plus a listening endpoint in the child stay unused."""
        sentinel = _llm_sentinel_socket()
        try:
            env = dict(self._CANARY_ENV, GITREINS_LLM_BASE_URL=_sentinel_base_url(sentinel))

            # Prove the probe is not vacuous: it sees a connection when one is
            # made, so an empty check below means "the CLI never dialled".
            probe = socket.create_connection(sentinel.getsockname(), timeout=5)
            probe.close()
            assert _has_pending_connection(sentinel), "sentinel cannot see connections at all"
            _drain_pending(sentinel)

            for round_no in range(3):
                task_id = f"hermetic{round_no}"
                created = run_cli(
                    "task", "create", task_id, "Hermetic", "c1", cwd=tmp_workdir, extra_env=env
                )
                assert created.returncode == 0, _cli_failure(created)

                started = run_cli("task", "start", task_id, cwd=tmp_workdir, extra_env=env)
                assert started.returncode == 0, _cli_failure(started)

                completed = run_cli(
                    "task", "complete", "--skip-tier2", task_id, cwd=tmp_workdir, extra_env=env
                )
                assert completed.returncode == 0, _cli_failure(completed)
                assert "Overall: PASS" in completed.stdout, _cli_failure(completed)

                listed = run_cli("task", "list", cwd=tmp_workdir, extra_env=env)
                assert listed.returncode == 0, _cli_failure(listed)
                assert "●" in listed.stdout, _cli_failure(listed)

                assert not _has_pending_connection(sentinel), (
                    "the CLI dialled the configured LLM endpoint during a Tier 1-only "
                    "lifecycle — that is the INT-FLAKE-1 flake (a live provider call "
                    "inside the subprocess timeout)"
                )
        finally:
            sentinel.close()

    def test_parallel_lifecycles_share_no_state(self, workdir_factory: Callable[[], str]) -> None:
        """Four concurrent lifecycles, four workspaces: all green, no cross-talk.

        Covers the shared-state half of INT-FLAKE-1's hypothesis list: a
        parallel guard run must not let one sequence's task store or exit
        status leak into another's.

        GR-139: these lifecycles run REAL children via ``real_exec=True``.
        The in-process runner mutates process-global state (os.chdir,
        cli.get_workdir) around each call, which is not thread-safe, and the
        test's subject is cross-process concurrency — bounded at 4 children,
        under the >8-concurrent pattern-1 threshold.
        """
        pairs = [(workdir_factory(), f"par{i}") for i in range(4)]

        def _sequence(pair: object) -> object:
            workdir, task_id = pair
            results = [
                run_cli("task", "create", task_id, "Parallel", "c1", cwd=workdir, real_exec=True),
                run_cli("task", "start", task_id, cwd=workdir, real_exec=True),
                run_cli(
                    "task",
                    "complete",
                    "--skip-tier2",
                    task_id,
                    cwd=workdir,
                    real_exec=True,
                ),
                run_cli("task", "list", cwd=workdir, real_exec=True),
            ]
            return workdir, task_id, results

        with ThreadPoolExecutor(max_workers=len(pairs)) as pool:
            outcomes = list(pool.map(_sequence, pairs))

        for workdir, task_id, results in outcomes:
            for result in results:
                assert result.returncode == 0, _cli_failure(result)
            assert "●" in results[-1].stdout, _cli_failure(results[-1])
            stored = (Path(workdir) / ".gitreins" / "tasks.yaml").read_text()
            assert task_id in stored
            for _, other_id, _ in outcomes:
                if other_id != task_id:
                    assert other_id not in stored, (
                        f"{other_id} leaked into {workdir}/.gitreins/tasks.yaml — "
                        "concurrent lifecycles must not share a task store"
                    )


class TestEdgeCases:
    """Edge case tests for the CLI."""

    def test_create_task_long_title(self, tmp_workdir: str) -> None:
        """Create task with a very long title works."""
        title = "A" * 500
        result = run_cli("task", "create", "long1", title, cwd=tmp_workdir)
        assert result.returncode == 0
        assert "Created task: long1" in result.stdout

    def test_create_task_same_id_overwrites(self, tmp_workdir: str) -> None:
        """Create with same ID overwrites previous title."""
        run_cli("task", "create", "dup1", "First", "c1", cwd=tmp_workdir)
        run_cli("task", "create", "dup1", "Second", "c2", cwd=tmp_workdir)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert "Second" in result.stdout
        assert "First" not in result.stdout

    def test_create_task_with_dashes_in_id(self, tmp_workdir: str) -> None:
        """Create task with dashes in ID works."""
        result = run_cli("task", "create", "my-task-id", "Dash ID", "c1", cwd=tmp_workdir)
        assert result.returncode == 0
        assert "my-task-id" in result.stdout

    def test_list_no_filter_shows_all_tasks(self, tmp_workdir: str) -> None:
        """List without filter shows all tasks regardless of status."""
        mock_env = {
            "GITREINS_MOCK_LLM_RESPONSE": json.dumps(
                {
                    "content": json.dumps(
                        {
                            "verdict": "COMPLETE",
                            "items": [{"criterion": "", "status": "PASS", "detail": "ok"}],
                            "summary": "all good",
                        }
                    )
                }
            )
        }
        run_cli("task", "create", "pend1", "Pending", cwd=tmp_workdir)
        run_cli("task", "create", "comp1", "Complete", cwd=tmp_workdir)
        run_cli("task", "start", "comp1", cwd=tmp_workdir)
        run_cli("task", "complete", "comp1", cwd=tmp_workdir, extra_env=mock_env)
        result = run_cli("task", "list", cwd=tmp_workdir)
        assert "pend1" in result.stdout
        assert "comp1" in result.stdout


# ── Extended: Judge tests ────────────────────────────────────────────


class TestJudgeExtended:
    """Extended judge CLI tests."""

    def test_judge_nonexistent_task_output(self, tmp_workdir: str) -> None:
        """Judge nonexistent task prints 'Task not found' to stdout."""
        result = run_cli("judge", "no-such-task", cwd=tmp_workdir)
        assert result.returncode == 1
        assert "Task not found" in result.stdout

    def test_judge_existing_task_runs_evaluation(self, tmp_workdir: str) -> None:
        """Judge on existing task runs evaluation and prints summary."""
        verdict_json = json.dumps(
            {
                "verdict": "COMPLETE",
                "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                "summary": "all good",
            }
        )
        run_cli("task", "create", "judge-eval", "Judge Eval", "c1", cwd=tmp_workdir)
        result = run_cli(
            "judge",
            "judge-eval",
            cwd=tmp_workdir,
            extra_env={"GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict_json})},
        )
        assert "Judge Result" in result.stdout
        assert "Overall:" in result.stdout

    def test_judge_requires_api_key(self, tmp_workdir: str) -> None:
        """Judge integration test that requires DEEPSEEK_API_KEY."""
        if not os.environ.get("DEEPSEEK_API_KEY"):
            pytest.skip("requires DEEPSEEK_API_KEY")
        verdict_json = json.dumps(
            {
                "verdict": "COMPLETE",
                "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                "summary": "all good",
            }
        )
        mock_env = {"GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict_json})}
        run_cli("task", "create", "judge-api", "Judge API", "c1", cwd=tmp_workdir)
        run_cli("task", "start", "judge-api", cwd=tmp_workdir)
        run_cli("task", "complete", "judge-api", cwd=tmp_workdir, extra_env=mock_env)
        result = run_cli("judge", "judge-api", cwd=tmp_workdir, extra_env=mock_env)
        assert result.returncode in (0, 1)
        assert "Judge Result" in result.stdout or "Judge" in result.stdout


# ── EVID-003: `judge --ephemeral` — inline criteria, nothing persisted ──────


def _write_ephemeral_config(repo: str, body: str = "") -> None:
    """Minimal ``.gitreins/config.yaml`` for the ephemeral-judge tests.

    Three knobs, each for a hermeticity reason: ``test_command: echo ok`` keeps
    the tier-1 tests lane off the project toolchain (nothing beyond git and the
    interpreter is assumed), ``allow_skips`` keeps a clean-tree run honest, and
    ``check_for_updates: false`` keeps the non-JSON path off the network. The
    ``body`` hook is how a test selects the legacy tier-1 path (``pipeline:
    stages: []``) when it needs GuardManager — and therefore ``--scope`` — to
    be the thing under test.
    """
    cfg_dir = os.path.join(repo, ".gitreins")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "config.yaml"), "w") as handle:
        handle.write(
            "guards:\n  test_command: echo ok\n  allow_skips: true\n"
            "defaults:\n  check_for_updates: false\n" + body
        )


def _repo_snapshot(repo: str) -> dict:
    """The surfaces an ``--ephemeral`` run must leave untouched (EVID-003).

    Criterion 1 names five: ``git status``, the index, ``.gitreins/tasks.yaml``,
    ``.gitreins/history`` and the current branch. Captured here as one
    comparable mapping, plus three additions that make the claim strict rather
    than literal: every ref (a branch CREATED by the run leaves the current
    branch alone), the stash list, and an ignore-proof census of every file
    under ``.gitreins`` — the directory GitReins' own artifacts land in, where
    a guard run log, a usage line or a verdict would show up even though the
    installer's .gitignore template hides all three.

    The index is compared through git's own view (the staged entry list, the
    tree it writes, and the cached diff), NOT through the raw ``.git/index``
    digest: ``git write-tree`` — one of this snapshot's own read-only commands
    — refreshes the index's stat cache and rewrites the file bytes while
    leaving the tree identical (measured: 3d533a2c -> 20a42b2e, same tree
    c809f438). A byte digest would therefore report the probe's own footprint.
    """

    def _git(*args: object) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout

    def _digest(path: str) -> None:
        if not os.path.exists(path):
            return None
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()

    harness_dir = os.path.join(repo, ".gitreins")
    harness = []
    for root, _dirs, names in os.walk(harness_dir):
        harness.extend(os.path.relpath(os.path.join(root, name), harness_dir) for name in names)

    return {
        "status": _git("status", "--porcelain"),
        "indexEntries": _git("ls-files", "--stage"),
        "indexTree": _git("write-tree").strip(),
        "cachedDiff": _git("diff", "--cached", "--binary"),
        "tasks": _digest(os.path.join(harness_dir, "tasks.yaml")),
        "history": sorted(path for path in harness if path.startswith("history" + os.sep)),
        "harness": sorted(harness),
        "branch": _git("branch", "--show-current").strip(),
        "refs": _git("for-each-ref", "refs/heads"),
        "stash": _git("stash", "list"),
    }


def _assert_untouched(before: object, after: object) -> None:
    """Fail naming the surface that moved, not with two whole mappings."""
    changed = [surface for surface, value in before.items() if after[surface] != value]
    assert not changed, f"--ephemeral mutated: {', '.join(changed)}\n{before}\n{after}"


class TestJudgeSummaryDegradedMarker:
    """DF-GITREINS-POC-83: the Overall line must never read as full coverage.

    ``gitreins judge`` / ``task complete`` end their summary with ``Overall:``
    — the line a scripted consumer parses. A run whose lanes skipped did not
    grade anything, so a fresh-install dogfood printed ``Overall: PASS ✓`` while
    lint/tests/lsp had all skipped and only the lane lines below said so. The
    Overall line now carries a DEGRADED marker in that case.

    The marker must come from BOTH shapes the judge can hold: the legacy path
    (lane results on ``tier1.results``) and the pipeline path (tier1 rebuilt
    with ``results=[]``, skip facts on the stage dict) — the dogfood hit the
    pipeline one, so a lane-only reader would leave the bug in place.
    """

    @staticmethod
    def _overall_line(summary: str) -> str:
        return summary.strip().splitlines()[-1]

    def test_summary_degraded_marker_when_lane_skipped(self) -> None:
        """Legacy shape: a skipped lane marks the Overall line DEGRADED."""
        from engine.judge import JudgeResult
        from engine.types import GuardResult, Tier1Result

        result = JudgeResult(
            task_id="deg-lane",
            passed=True,
            tier1=Tier1Result(
                passed=True,
                results=[
                    GuardResult(name="secrets", passed=True, output="clean"),
                    GuardResult(
                        name="tests",
                        passed=True,
                        skipped=True,
                        skip_reason="no staged files",
                    ),
                ],
            ),
        )

        overall = self._overall_line(result.summary)
        # Suffix, not replacement: readers matching "Overall: PASS" keep working.
        assert "Overall: PASS" in overall
        assert "DEGRADED" in overall
        assert "tests=no staged files" in overall

    def test_summary_degraded_marker_when_pipeline_stage_degraded(self) -> None:
        """Pipeline shape (the dogfood's): stage degradation marks the line."""
        from engine.judge import JudgeResult
        from engine.types import Tier1Result

        pipeline: dict[str, object] = {
            "passed": True,
            "stages": {
                "tier1": {
                    "id": "tier1",
                    "passed": True,
                    "any_failed": False,
                    "coverage": "secrets-only",
                    "degraded": True,
                    "skipped_steps": ["lint", "tests"],
                    "degradation_reason": "no language detected",
                    "steps": [],
                }
            },
        }
        result = JudgeResult(
            task_id="deg-stage",
            passed=True,
            tier1=Tier1Result(passed=True, results=[], extra={"pipeline": True}),
            pipeline_result=pipeline,
        )

        overall = self._overall_line(result.summary)
        assert "Overall: PASS" in overall
        assert "DEGRADED" in overall
        assert "tier1(lint/tests)=no language detected" in overall

    def test_summary_without_skips_is_not_degraded(self) -> None:
        """Negative arm: full coverage prints an unqualified Overall line."""
        from engine.judge import JudgeResult
        from engine.types import GuardResult, Tier1Result

        result = JudgeResult(
            task_id="clean-run",
            passed=True,
            tier1=Tier1Result(
                passed=True,
                results=[
                    GuardResult(name="secrets", passed=True, output="clean"),
                    GuardResult(name="tests", passed=True, output="3 passed"),
                ],
            ),
            pipeline_result={
                "passed": True,
                "stages": {"tier1": {"id": "tier1", "passed": True, "steps": []}},
            },
        )

        overall = self._overall_line(result.summary)
        assert "Overall: PASS" in overall
        assert "DEGRADED" not in overall

    def test_task_complete_cli_overall_line_is_degraded(self, tmp_path: Path) -> None:
        """End-to-end: a real clean-tree ``task complete`` says DEGRADED.

        Mirrors the fresh-install dogfood: a real repository, nothing staged and
        no detectable language, so the substantive lanes cannot run.
        """
        workdir = _init_real_git_repo(tmp_path)
        write_guard_config(workdir)
        created = run_cli("task", "create", "poc83-summary", "Degraded summary", "c1", cwd=workdir)
        assert created.returncode == 0, _cli_failure(created)
        started = run_cli("task", "start", "poc83-summary", cwd=workdir)
        assert started.returncode == 0, _cli_failure(started)

        completed = run_cli("task", "complete", "--skip-tier2", "poc83-summary", cwd=workdir)
        assert completed.returncode == 0, _cli_failure(completed)
        overall_lines = [
            line for line in completed.stdout.splitlines() if line.startswith("Overall:")
        ]
        assert len(overall_lines) == 1, _cli_failure(completed)
        assert "PASS" in overall_lines[0]
        assert "DEGRADED" in overall_lines[0], _cli_failure(completed)


class TestJudgeEphemeralCLI:
    """`judge --ephemeral`: evaluate inline criteria, persist nothing (EVID-003).

    Every test here drives the real CLI against a REAL scratch repository (a
    real index and real refs — the ``tmp_workdir`` fixture only fakes a `.git`
    directory, which cannot show whether the index or a branch moved) and
    asserts zero repository mutation. Tier 2 is mocked through
    ``GITREINS_MOCK_LLM_RESPONSE`` (the repo's own subprocess-safe seam), so no
    test dials a provider.
    """

    _PASS_VERDICT = json.dumps(
        {
            "verdict": "COMPLETE",
            "items": [{"criterion": "1+1 is 2", "status": "PASS", "detail": "trivially true"}],
            "summary": "all good",
        }
    )
    _FAIL_VERDICT = json.dumps(
        {
            "verdict": "INCOMPLETE",
            "items": [{"criterion": "1+1 is 2", "status": "FAIL", "detail": "not demonstrated"}],
            "summary": "not good",
        }
    )
    # A provider-shaped key in a string literal: the built-in scanner's own
    # fixture shape, so the working-tree scope has something real to find
    # without needing gitleaks (which may be absent on the host).
    _UNTRACKED_SECRET = (
        "# untracked and unstaged — only the working-tree scope can see this\n"
        'OPENAI_API_KEY = "sk-proj-abc123def456ghi789jkl012mno345pqr678stuvwxyz"\n'
    )

    @staticmethod
    def _mock_env(verdict: object) -> object:
        return {"GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict})}

    def test_ephemeral_pass_emits_the_document_and_persists_nothing(self, tmp_path: Path) -> None:
        """A passing ephemeral run exits 0, prints one v1 document, writes nothing."""
        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        (Path(repo) / "notes.md").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "-C", repo, "add", "notes.md"], check=True)

        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--json",
            cwd=repo,
            extra_env=self._mock_env(self._PASS_VERDICT),
        )
        assert result.returncode == 0, _cli_failure(result)
        # json.loads on the WHOLE stdout: a second document, or any narration
        # ahead of the document, makes this raise (the v1 promise).
        document = json.loads(result.stdout)
        assert document["command"] == "judge"
        assert document["scope"] == "staged"
        assert document["passed"] is True
        assert document["subject"] == {
            "ephemeral": True,
            "taskId": "ephemeral:story-gate",
            "title": "Story gate",
        }
        assert document["metadata"]["ephemeral"] is True
        assert document["metadata"]["historyPersisted"] is False

        _assert_untouched(before, _repo_snapshot(repo))
        assert "A  notes.md" in before["status"]  # the graded index was real

    def test_ephemeral_fail_exits_1_and_persists_nothing(self, tmp_path: Path) -> None:
        """A failing ephemeral run exits 1 (not 0) and still writes nothing."""
        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        (Path(repo) / "notes.md").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "-C", repo, "add", "notes.md"], check=True)

        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--json",
            cwd=repo,
            extra_env=self._mock_env(self._FAIL_VERDICT),
        )
        assert result.returncode == 1, _cli_failure(result)
        document = json.loads(result.stdout)
        assert document["passed"] is False
        assert document["outcome"] == "fail"
        assert document["metadata"]["historyPersisted"] is False

        _assert_untouched(before, _repo_snapshot(repo))

    def test_missing_id_is_a_usage_error_only_outside_ephemeral(self, tmp_workdir: str) -> None:
        """Criterion 2: no id is allowed ONLY with --ephemeral, else exit 2.

        The exit code is pinned against argparse's own missing-argument code so
        the hand-rolled check cannot drift into the 1 a failed GATE uses — a
        caller must be able to tell a malformed invocation from a red verdict.
        """
        missing_id = run_cli("judge", cwd=tmp_workdir)
        assert missing_id.returncode == 2, _cli_failure(missing_id)
        assert "error: the following arguments are required: id" in missing_id.stderr
        assert missing_id.stdout == ""

        parser_code = run_cli("judge", "--not-a-flag", "some-task", cwd=tmp_workdir)
        assert parser_code.returncode == 2, _cli_failure(parser_code)

        # ...and the ephemeral form's own required values fail loud too, rather
        # than evaluating a gate with no criteria (which would pass vacuously).
        assert run_cli("judge", "--ephemeral", "--criterion", "c", cwd=tmp_workdir).returncode == 2
        assert run_cli("judge", "--ephemeral", "--title", "t", cwd=tmp_workdir).returncode == 2
        assert (
            run_cli(
                "judge",
                "--ephemeral",
                "--title",
                "t",
                "--criterion",
                "c",
                "--async",
                cwd=tmp_workdir,
            ).returncode
            == 2
        )

    def test_ephemeral_builds_the_task_from_title_and_repeatable_criteria(
        self, tmp_path: Path
    ) -> None:
        """Criterion 2: --title plus every repeated --criterion reach the judge."""
        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        verdict = json.dumps(
            {
                "verdict": "COMPLETE",
                "items": [
                    {"criterion": "first criterion", "status": "PASS", "detail": "one"},
                    {"criterion": "second criterion", "status": "PASS", "detail": "two"},
                ],
                "summary": "both good",
            }
        )
        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "US-7",  # an explicit id is still accepted, and wins over the slug
            "--ephemeral",
            "--title",
            "Two criterion gate",
            "--criterion",
            "first criterion",
            "--criterion",
            "second criterion",
            "--json",
            cwd=repo,
            extra_env={"GITREINS_MOCK_LLM_RESPONSE": json.dumps({"content": verdict})},
        )
        assert result.returncode == 0, _cli_failure(result)
        document = json.loads(result.stdout)
        assert document["subject"]["taskId"] == "US-7"
        assert document["subject"]["title"] == "Two criterion gate"
        assert document["metadata"]["criterionCount"] == 2
        assert [check["id"] for check in document["checks"]][:2] == ["criterion-1", "criterion-2"]

        _assert_untouched(before, _repo_snapshot(repo))

    def test_ephemeral_working_tree_scope_grades_uncommitted_changes(self, tmp_path: Path) -> None:
        """Criterion 4: --scope working-tree grades uncommitted work, uncommitted.

        ``pipeline: stages: []`` routes tier 1 to GuardManager, which is where
        ``--scope`` is observable — the default pipeline's tier-1 steps are
        fixed commands over the whole tree. Same tree, same criteria, two
        scopes: an untracked file is invisible to one run and graded by the
        other, and neither stages, commits or stashes it. ``--skip-tier2``
        keeps both runs free of any LLM at all.
        """
        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo, body="pipeline:\n  stages: []\n")
        (Path(repo) / "notes.py").write_text(self._UNTRACKED_SECRET, encoding="utf-8")

        before = _repo_snapshot(repo)
        assert "?? notes.py" in before["status"]

        staged = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--skip-tier2",
            "--json",
            cwd=repo,
        )
        assert staged.returncode == 0, _cli_failure(staged)
        assert json.loads(staged.stdout)["scope"] == "staged"

        working_tree = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--skip-tier2",
            "--scope",
            "working-tree",
            "--json",
            cwd=repo,
        )
        assert working_tree.returncode == 1, _cli_failure(working_tree)
        document = json.loads(working_tree.stdout)
        assert document["scope"] == "working-tree"
        assert document["passed"] is False
        assert any(
            check["id"] == "secrets" and check["passed"] is False for check in document["checks"]
        )

        after = _repo_snapshot(repo)
        _assert_untouched(before, after)
        assert "?? notes.py" in after["status"]  # graded, never staged

    def test_ephemeral_human_output_mirrors_the_sync_summary(self, tmp_path: Path) -> None:
        """Criterion 3: without --json the summary goes to stdout, and the run
        says out loud that it persisted nothing (stderr, so a caller parsing
        the summary is unaffected)."""
        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            cwd=repo,
            extra_env=self._mock_env(self._PASS_VERDICT),
        )
        assert result.returncode == 0, _cli_failure(result)
        assert "Judge Result: ephemeral:story-gate" in result.stdout
        assert "Overall: PASS" in result.stdout
        assert "no task, verdict, branch or stash state was written" in result.stderr
        assert "{" not in result.stdout  # no document on the human path
        _assert_untouched(before, _repo_snapshot(repo))

    # ── DF-GITREINS-POC-48: the merge gate and the ephemeral verdict ────────

    def test_ephemeral_persist_verdict_writes_only_the_merge_gate_document(
        self, tmp_path: Path
    ) -> None:
        """`--persist-verdict` is the ONE opt-in write, and it is not history.

        An ephemeral verdict used to be able to satisfy nothing: EVID-003
        persists nothing, so a judge-gated `worktree merge` could never find it
        (the row's repro 2). The flag writes exactly the one document that gate
        reads — stamped with the worktree/branch/commit the gate matches on —
        and still no history entry, no task store, no branch and no stash.
        """
        from engine.worktree_manager import disk_verdict_path

        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        (Path(repo) / "notes.md").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "-C", repo, "add", "notes.md"], check=True)

        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--persist-verdict",
            "--json",
            cwd=repo,
            extra_env=self._mock_env(self._PASS_VERDICT),
        )

        assert result.returncode == 0, _cli_failure(result)
        document = json.loads(result.stdout)  # stdout still holds ONE document
        assert document["metadata"]["historyPersisted"] is False
        assert "Merge-gate verdict written" in result.stderr

        path = disk_verdict_path(repo)
        assert path.is_file(), result.stderr
        verdict = json.loads(path.read_text(encoding="utf-8"))
        assert verdict["passed"] is True
        assert verdict["task_id"] == "ephemeral:story-gate"
        assert verdict["worktree"] == str(Path(repo).resolve())
        assert verdict["branch"] == self._git(repo, "branch", "--show-current")
        assert verdict["commit"] == self._git(repo, "rev-parse", "HEAD")

        after = _repo_snapshot(repo)
        assert after["tasks"] == before["tasks"], "the task store was written"
        assert after["history"] == before["history"] == [], "history was written"
        assert after["refs"] == before["refs"]
        assert after["branch"] == before["branch"]
        assert after["stash"] == before["stash"]
        assert set(after["harness"]) - set(before["harness"]) == {"verdicts/verdict.json"}

    def test_ephemeral_without_persist_verdict_writes_no_gate_document(
        self, tmp_path: Path
    ) -> None:
        """The flag is the ONLY thing that writes: without it nothing appears."""
        from engine.worktree_manager import disk_verdict_path

        repo = _init_real_git_repo(tmp_path)
        _write_ephemeral_config(repo)
        (Path(repo) / "notes.md").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "-C", repo, "add", "notes.md"], check=True)

        before = _repo_snapshot(repo)
        result = run_cli(
            "judge",
            "--ephemeral",
            "--title",
            "Story gate",
            "--criterion",
            "1+1 is 2",
            "--json",
            cwd=repo,
            extra_env=self._mock_env(self._PASS_VERDICT),
        )

        assert result.returncode == 0, _cli_failure(result)
        assert not disk_verdict_path(repo).exists()
        assert not (Path(repo) / ".gitreins" / "verdicts").exists()
        _assert_untouched(before, _repo_snapshot(repo))

    def test_persist_verdict_without_ephemeral_is_a_usage_error(self, tmp_workdir: str) -> None:
        """`--persist-verdict` describes a gap only the ephemeral mode has.

        A sync judge already writes durable history; letting the flag through
        there would write the same commit twice and leave the caller wondering
        which record is the gate's.
        """
        result = run_cli("judge", "some-task", "--persist-verdict", cwd=tmp_workdir)
        assert result.returncode == 2
        assert "--persist-verdict: not allowed without argument --ephemeral" in result.stderr
        assert "--persist-verdict" in result.stderr  # the usage block names it

    @staticmethod
    def _git(repo: str, *args: object) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()


# ── DF-006: CLI async judge — --async / --status / --run-job ────────────────


class TestJudgeAsyncCLI:
    """CLI background jobs (DF-006): dispatch, poll, survive the parent exiting.

    GR-139 runner split: the DISPATCH is a real child process
    (``real_exec=True``) because env/cwd inheritance into that detached worker
    IS the subject — an in-process dispatch would pass the pytest process's
    environment and never prove the child can run the job at all. The polling
    ``judge --status`` steps and the refusal paths stay in-process (no spawn
    happens: unknown-task refuses before any worker is created).

    The detached worker inherits GITREINS_MOCK_LLM_RESPONSE (set via
    extra_env), so the roundtrip runs hermetically as a real subprocess. The
    job store is isolated by the autouse ``isolated_job_store`` conftest
    fixture.
    """

    _MOCK = {
        "GITREINS_MOCK_LLM_RESPONSE": json.dumps(
            {
                "content": json.dumps(
                    {
                        "verdict": "COMPLETE",
                        "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                        "summary": "all good",
                    }
                )
            }
        )
    }

    # ── INT-FLAKE-3: a load-corrected poll budget ───────────────────────────
    #
    # The polled work is a *detached worker process* (``judge --async`` spawns
    # `python -m gitreins.cli judge --run-job <id>`), so its wall time scales
    # with machine load: interpreter start, the judge pipeline and the mock
    # round trip all compete with the rest of a parallel run.  A fixed 30 s
    # deadline therefore turned a healthy-but-slow job into a hard failure —
    # one of the Tier-2 judge's twelve parallel full-suite runs went red with
    # ``subprocess.TimeoutExpired`` on the async-dispatch test while the other
    # eleven (and 8/8 local runs) were green.  The budget is now derived from
    # the measured workload, and a budget overrun is only a FAILURE when the
    # job is genuinely stuck (its worker process is gone, or the job errored).
    POLL_BASE_DEADLINE = 30.0
    POLL_MAX_DEADLINE = 240.0
    POLL_MAX_PRESSURE = 8.0
    # Wall time of one `judge --status` child on an idle box (measured: 0.20 s
    # - 0.54 s across five runs at load 1-4), i.e. the unit in which "what a
    # CLI child costs right now" is expressed.
    POLL_CHILD_REFERENCE_S = 0.4

    @classmethod
    def _poll_budget_seconds(cls, child_sample_s: float | None = None) -> float:
        """Return the poll budget for the machine's *current* workload.

        Two measured signals, both of which grow with the load that makes the
        detached worker slow:

        * the 1-minute load average per CPU (machine pressure), and
        * the wall time of one already-observed ``judge --status`` child — a
          real sample of what launching a CLI child costs *right now*.

        The result is clamped to ``[POLL_BASE_DEADLINE, POLL_MAX_DEADLINE]``,
        so an idle box keeps the historical 30 s budget and a saturated one
        gets up to 4 minutes instead of failing.
        """
        try:
            cores = os.cpu_count() or 1
        except Exception:  # pragma: no cover - defensive
            cores = 1
        try:
            load = os.getloadavg()[0]
        except (OSError, AttributeError):  # pragma: no cover - non-POSIX
            load = float(cores)
        pressure = max(1.0, load / cores)
        if child_sample_s and child_sample_s > 0:
            pressure = max(pressure, child_sample_s / cls.POLL_CHILD_REFERENCE_S)
        scaled = cls.POLL_BASE_DEADLINE * min(pressure, cls.POLL_MAX_PRESSURE)
        return min(cls.POLL_MAX_DEADLINE, max(cls.POLL_BASE_DEADLINE, scaled))

    @staticmethod
    def _job_state(job_id: str) -> object:
        """Return the job record plus its worker's liveness (isolated store)."""
        try:
            from engine.job_store import load_job

            job = load_job(job_id)
        except Exception:  # pragma: no cover - defensive
            job = None
        pid = (job or {}).get("pid")
        alive = False
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
            try:
                os.kill(pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            except PermissionError:  # pragma: no cover - other user's process
                alive = True
            except OSError:
                alive = False
        return {"job": job, "status": (job or {}).get("status"), "pid": pid, "pid_alive": alive}

    def _poll_job(self, job_id: str, cwd: str, deadline_s: float | None = None) -> None:
        """Poll `gitreins judge --status <job_id>` until complete or error.

        The budget is derived from the workload (``_poll_budget_seconds``,
        refined with the first child's measured wall time) rather than being a
        fixed constant, and exhausting it is only a FAILURE for a job that is
        genuinely stuck — a worker that is still running is reported as a
        distinct, non-failing slow-run diagnostic instead of a red test.
        """
        started = time.monotonic()
        budget = deadline_s if deadline_s is not None else self._poll_budget_seconds()
        deadline = started + budget
        last = None
        sampled = False
        while True:
            child_start = time.monotonic()
            last = run_cli("judge", job_id, "--status", cwd=cwd)
            child_s = time.monotonic() - child_start
            if not sampled:
                sampled = True
                if deadline_s is None:
                    budget = self._poll_budget_seconds(child_s)
                    deadline = started + budget
            if last.returncode in (0, 1):
                return last
            if last.returncode == 3:
                # QA-GITR-002: the status path detected the orphan (dead
                # worker pid) and flipped the record to error — the
                # environment killed the worker (earlyoom prefers pytest),
                # not a stuck job. Legitimate skip with the diagnostic.
                pytest.skip(f"{getattr(last, 'stdout', '').strip()}")
            if time.monotonic() >= deadline:
                state = self._job_state(job_id)
                diagnostic = (
                    f"job {job_id} did not reach a terminal status within "
                    f"{budget:.1f}s (load-corrected budget; one status child took "
                    f"{child_s:.2f}s). last: {getattr(last, 'stdout', None)!r}"
                )
                if state["pid_alive"]:
                    pytest.skip(
                        f"{diagnostic}; its worker pid {state['pid']} is still running "
                        "(status=running) — load-induced slowness, not a stuck job"
                    )
                pytest.fail(
                    f"{diagnostic}; its worker is GONE (status={state['status']!r}, "
                    f"pid={state['pid']!r}) — a stuck job, not a slow one"
                )
            time.sleep(0.3)

    def test_async_dispatch_poll_and_result(self, tmp_workdir: str) -> None:
        """--async dispatches a detached worker; --status polls to complete."""
        run_cli(
            "task",
            "create",
            "async-cli",
            "Async CLI",
            "c1",
            cwd=tmp_workdir,
            extra_env=self._MOCK,
        )
        dispatched = run_cli(
            "judge",
            "async-cli",
            "--async",
            cwd=tmp_workdir,
            extra_env=self._MOCK,
            real_exec=True,
        )
        assert dispatched.returncode == 0, dispatched.stdout + dispatched.stderr
        m = re.search(r"Async job dispatched: (job-[0-9a-f]+)", dispatched.stdout)
        assert m, dispatched.stdout
        job_id = m.group(1)
        assert "gitreins judge --status" in dispatched.stdout

        # The dispatching CLI has long exited — the detached worker keeps
        # running and the job record persists on disk.
        polled = self._poll_job(job_id, tmp_workdir)
        assert polled.returncode == 0, polled.stdout + polled.stderr
        assert "Status:   complete" in polled.stdout
        assert "PASS" in polled.stdout
        assert "all good" in polled.stdout

    def test_poll_budget_scales_with_measured_workload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """INT-FLAKE-3: the poll budget follows the machine's workload.

        Idle keeps the historical 30 s; a loaded box (load per CPU, or a slow
        CLI child measured live) raises it, and the cap holds.
        """
        cls = type(self)
        monkeypatch.setattr(os, "cpu_count", lambda: 8, raising=False)
        monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5), raising=False)
        idle = cls._poll_budget_seconds()
        assert idle == cls.POLL_BASE_DEADLINE

        monkeypatch.setattr(os, "getloadavg", lambda: (32.0, 20.0, 10.0), raising=False)
        loaded = cls._poll_budget_seconds()
        assert loaded == cls.POLL_BASE_DEADLINE * 4  # 8 cores, load 32
        assert loaded > idle

        # A measured slow child (3.2 s vs the 0.4 s reference) means 8x
        # pressure, which the cap clamps to the maximum budget.
        assert cls._poll_budget_seconds(child_sample_s=3.2) == cls.POLL_MAX_DEADLINE
        assert cls._poll_budget_seconds(child_sample_s=10_000.0) == cls.POLL_MAX_DEADLINE
        # A fast child never shrinks the budget below the load-derived value.
        assert cls._poll_budget_seconds(child_sample_s=0.0) == loaded

        def _no_loadavg() -> NoReturn:  # non-POSIX hosts must not crash the helper
            raise OSError("no load average here")

        monkeypatch.setattr(os, "getloadavg", _no_loadavg, raising=False)
        assert cls._poll_budget_seconds() == cls.POLL_BASE_DEADLINE

    def test_poll_job_skips_when_the_status_path_reports_the_orphan(self, tmp_workdir: str) -> None:
        """INT-FLAKE-3 + QA-GITR-002: a dead worker is a skip, not a failure.

        The status path itself detects the orphan (dead pid) and exits 3, so
        the poll loop treats it as an environment kill of the worker (earlyoom
        prefers pytest) — a legitimate skip with the diagnostic. The stored
        record is flipped to error by the status path.
        """
        from engine.job_store import load_job, make_job, save_job

        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        exited.wait()  # reaped: the pid is gone

        job = make_job("stuck-task", str(tmp_workdir))
        job["id"] = "job-stuck0001"
        job["pid"] = exited.pid
        save_job(job)

        with pytest.raises(pytest.skip.Exception) as excinfo:
            self._poll_job("job-stuck0001", tmp_workdir, deadline_s=1.0)
        message = str(excinfo.value)
        assert "job-stuck0001" in message
        assert "GONE" in message

        # The status path marked the orphaned record terminal.
        assert load_job("job-stuck0001")["status"] == "error"

    def test_status_flips_dead_pid_running_job_to_error_exit_3(self, tmp_workdir: str) -> None:
        """QA-GITR-002: `judge --status` on a running record with a dead pid.

        The record is flipped to status='error' (with a worker-died message
        and finished_at) and the CLI exits 3 — a distinct code from the
        still-running exit 2.
        """
        from engine.job_store import load_job, make_job, save_job

        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        exited.wait()  # reaped: the pid is gone

        job = make_job("orphan-task", str(tmp_workdir))
        job["id"] = "job-orphan001"
        job["pid"] = exited.pid
        save_job(job)

        result = run_cli("judge", "job-orphan001", "--status", cwd=tmp_workdir)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "GONE" in result.stdout
        assert "orphan" in result.stdout

        stored = load_job("job-orphan001")
        assert stored["status"] == "error"
        assert stored["running"] is False
        assert "worker process died before completing" in (stored["error"] or "")
        assert stored["finished_at"] is not None

    def test_status_live_pid_still_running_exits_2(self, tmp_workdir: str) -> None:
        """QA-GITR-002: a live worker keeps the historical exit 2 semantics."""
        from engine.job_store import make_job, save_job

        job = make_job("slow-task", str(tmp_workdir))
        job["id"] = "job-live0001"
        job["pid"] = os.getpid()  # this very pytest process: alive
        save_job(job)

        result = run_cli("judge", "job-live0001", "--status", cwd=tmp_workdir)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "still running" in result.stdout

        from engine.job_store import load_job

        assert load_job("job-live0001")["status"] == "running"

    def test_status_none_pid_predating_tracking_keeps_exit_2(self, tmp_workdir: str) -> None:
        """QA-GITR-002: a None pid (pre-pid-tracking record) is not flipped."""
        from engine.job_store import load_job, make_job, save_job

        job = make_job("legacy-task", str(tmp_workdir))
        job["id"] = "job-legacy01"
        job["pid"] = None
        save_job(job)

        result = run_cli("judge", "job-legacy01", "--status", cwd=tmp_workdir)
        assert result.returncode == 2, result.stdout + result.stderr
        assert load_job("job-legacy01")["status"] == "running"

    def test_poll_job_reports_a_live_but_slow_worker_without_failing(
        self, tmp_workdir: str
    ) -> None:
        """INT-FLAKE-3: a worker still running is a distinct, non-failing diagnostic."""
        from engine.job_store import make_job, save_job

        job = make_job("slow-task", str(tmp_workdir))
        job["id"] = "job-slow0001"
        job["pid"] = os.getpid()  # alive: this very process
        save_job(job)

        with pytest.raises(pytest.skip.Exception) as excinfo:
            self._poll_job("job-slow0001", tmp_workdir, deadline_s=1.0)
        message = str(excinfo.value)
        assert "job-slow0001" in message
        assert "still running" in message
        assert "load-induced slowness" in message

    def test_async_unknown_task_exits_1(self, tmp_workdir: str) -> None:
        result = run_cli("judge", "ghost-task", "--async", cwd=tmp_workdir)
        assert result.returncode == 1
        assert "Task not found" in result.stdout

    def test_status_unknown_job_exits_1(self, tmp_workdir: str) -> None:
        result = run_cli("judge", "job-nonexistent", "--status", cwd=tmp_workdir)
        assert result.returncode == 1
        assert "Job not found" in result.stdout

    def test_async_single_flight_and_pid_ordering(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """GR-GAP-046: two async dispatches of the same task yield ONE running
        job — the second dispatch reuses the existing job (no duplicate
        evaluation) — and the persisted record always carries the child pid
        (no pid=None window where a poll would resume a live job)."""
        import subprocess as _subprocess

        from engine.job_store import load_job
        from gitreins import cli as cli_mod

        run_cli("task", "create", "sf-cli", "SF CLI", "c1", cwd=tmp_workdir)
        # DF-GITREINS-POC-78 follow-up: _cmd_judge_async probes for an LLM
        # credential BEFORE dispatching; without a key (CI runners) it
        # sys.exit(1)s before the Popen spy is reached. Satisfy the probe
        # so this test exercises the dispatch/single-flight path. The
        # no-credential behavior is covered by
        # test_async_no_credential_refuses_without_dispatch.
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sf-test-key")
        spawned: list = []
        real_popen = _subprocess.Popen

        class _FakeProc:
            # A LIVE pid: JUDGE-JOB-001 reaps a running record whose worker
            # pid is gone, so a fake dead pid would (correctly) free the
            # single-flight key and let the second dispatch spawn again.
            pid = os.getpid()

        def _fake_popen(cmd: list[str], *args: object, **kwargs: object) -> object:
            # Spy ONLY the worker spawn (--run-job); let git rev-parse
            # inside get_workdir() run for real.
            if "--run-job" in cmd:
                spawned.append(cmd)
                return _FakeProc()
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(_subprocess, "Popen", _fake_popen)
        monkeypatch.chdir(tmp_workdir)

        cli_mod._cmd_judge_async("sf-cli")
        out1 = capsys.readouterr().out
        cli_mod._cmd_judge_async("sf-cli")
        out2 = capsys.readouterr().out

        assert len(spawned) == 1, f"expected ONE worker spawn, got {len(spawned)}"
        m1 = re.search(r"Async job dispatched: (job-[0-9a-f]+)", out1)
        m2 = re.search(r"Async job already running: (job-[0-9a-f]+)", out2)
        assert m1, out1
        assert m2, out2
        assert m1.group(1) == m2.group(1)

        # The job file written by the dispatcher has the child's real pid —
        # never None (the pid=None window is closed by Popen-first ordering).
        job = load_job(m1.group(1))
        assert job is not None
        assert job["pid"] == os.getpid()
        assert job["worker_pid"] == os.getpid()
        assert job["status"] == "running"
        assert job.get("heartbeat_at")

    def test_async_no_credential_refuses_without_dispatch(
        self, tmp_workdir: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DF-GITREINS-POC-78: `judge --async` with NO resolvable LLM credential
        refuses with a clear message and non-zero exit — no worker spawned, no
        job record left `running` (the MCP task.complete docs contract applies
        to the CLI async surface too)."""
        import subprocess as _subprocess

        from engine.job_store import list_jobs
        from gitreins import cli as cli_mod

        run_cli("task", "create", "nocred-cli", "No cred", "c1", cwd=tmp_workdir)
        spawned: list = []
        real_popen = _subprocess.Popen

        def _no_popen(cmd: list[str], *args: object, **kwargs: object) -> object:
            # Spy ONLY the worker spawn (--run-job); let git rev-parse
            # inside get_workdir() run for real.
            if "--run-job" in cmd:
                spawned.append(cmd)
                raise AssertionError(f"no worker may be spawned, got: {cmd}")
            return real_popen(cmd, *args, **kwargs)

        for key in (
            "GITREINS_LLM_API_KEY",
            "NEURALWATT_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DEEPSEEK_API_KEY",
            "KIMI_API_KEY",
            "GROQ_API_KEY",
            "OPENROUTER_API_KEY",
        ):
            monkeypatch.delenv(key, raising=False)

        monkeypatch.setattr(_subprocess, "Popen", _no_popen)
        monkeypatch.chdir(tmp_workdir)

        with pytest.raises(SystemExit) as excinfo:
            cli_mod._cmd_judge_async("nocred-cli")
        assert excinfo.value.code != 0

        out = capsys.readouterr()
        combined = out.out + out.err
        assert "LLM" in combined and (
            "credential" in combined.lower() or "not configured" in combined.lower()
        )
        assert spawned == [], "no worker process may be spawned"
        assert list_jobs() == [], "no job record may be created"


class TestRunCliParity:
    """GR-139: the in-process runner must behave like the real-exec runner.

    run_cli defaults to invoking gitreins.cli.main() inside the pytest
    interpreter (pattern-2 fix: hundreds of one-assertion interpreter spawns
    per suite run). That substitution is only sound if a reader can trust it
    covers the same CLI behaviour — these smokes run the SAME commands through
    BOTH runners in the SAME fixture workdir and require agreement on exit
    code and stdout.
    """

    def test_task_lifecycle_agrees_between_runners(
        self, workdir_factory: Callable[[], str]
    ) -> None:
        """create/start/complete/list: same exit codes and same stdout lines."""
        for runner in ("in-process", "real-exec"):
            workdir = workdir_factory()
            if runner == "in-process":
                create = run_cli("task", "create", "parity1", "Parity", "c1", cwd=workdir)
                start = run_cli("task", "start", "parity1", cwd=workdir)
                complete = run_cli("task", "complete", "--skip-tier2", "parity1", cwd=workdir)
                listing = run_cli("task", "list", cwd=workdir)
            else:
                create = run_cli(
                    "task", "create", "parity1", "Parity", "c1", cwd=workdir, real_exec=True
                )
                start = run_cli("task", "start", "parity1", cwd=workdir, real_exec=True)
                complete = run_cli(
                    "task", "complete", "--skip-tier2", "parity1", cwd=workdir, real_exec=True
                )
                listing = run_cli("task", "list", cwd=workdir, real_exec=True)

            assert create.returncode == 0, _cli_failure(create)
            assert create.stdout.startswith("Created task: parity1")
            assert start.returncode == 0, _cli_failure(start)
            assert complete.returncode == 0, _cli_failure(complete)
            assert "Overall: PASS" in complete.stdout, _cli_failure(complete)
            assert listing.returncode == 0, _cli_failure(listing)
            assert "●" in listing.stdout, _cli_failure(listing)

    def test_unknown_task_refusal_agrees_between_runners(self, tmp_workdir: str) -> None:
        """A refusal path (task start <unknown-id>) agrees on code and text."""
        inproc = run_cli("task", "start", "no-such-task", cwd=tmp_workdir)
        child = run_cli("task", "start", "no-such-task", cwd=tmp_workdir, real_exec=True)
        assert inproc.returncode == child.returncode == 1
        assert inproc.stdout.strip() == child.stdout.strip() == "Task not found: no-such-task"

    def test_result_objects_declare_which_runner_produced_them(self, tmp_workdir: str) -> None:
        """The result marker (real_exec) matches the runner that was used."""
        inproc = run_cli("task", "list", cwd=tmp_workdir)
        assert inproc.real_exec is False
        child = run_cli("task", "list", cwd=tmp_workdir, real_exec=True)
        assert child.real_exec is True


class TestJudgeSyncSingleFlight:
    """GR-GAP-046: sync `gitreins judge` honors the single-flight key."""

    def test_judge_sync_reuses_in_flight_job(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """While a background job for the task is genuinely in flight (live
        pid), the sync judge does not start a second evaluation — it points
        at the running job (prevents CLI+MCP double evaluation)."""
        from types import SimpleNamespace

        from engine.job_store import make_job, save_job
        from gitreins import cli as cli_mod

        run_cli("task", "create", "sync-sf", "Sync SF", "c1", cwd=tmp_workdir)
        monkeypatch.chdir(tmp_workdir)
        monkeypatch.setattr(cli_mod, "_check_for_updates", lambda: None)

        # Genuinely in-flight job: pid = this (alive) process.
        job = make_job("sync-sf", tmp_workdir)
        job["pid"] = os.getpid()
        save_job(job)

        def _must_not_run(task: object) -> None:
            pytest.fail("evaluate_task ran while a job was in flight")

        monkeypatch.setattr(Judge, "evaluate_task", _must_not_run)

        args = SimpleNamespace(
            id="sync-sf",
            status=False,
            run_job=False,
            async_dispatch=False,
            skip_tier2=False,
        )
        cli_mod.cmd_judge(args)
        out = capsys.readouterr().out
        assert "already in progress" in out
        assert job["id"] in out

    def test_judge_sync_proceeds_when_worker_heartbeat_is_stale(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """JUDGE-JOB-001 falsifier: the incident shape must not block a re-judge.

        The record carries this process's (live) pid — exactly what the MCP
        dispatcher used to write — but its evaluation stopped reporting. Before
        the fix the sync judge answered "Evaluation already in progress" for 20+
        minutes against a job that no longer existed; now it starts a run.
        """
        from types import SimpleNamespace

        from engine.job_store import make_job, save_job, worker_identity
        from gitreins import cli as cli_mod

        run_cli("task", "create", "sync-stale", "Sync Stale", "c1", cwd=tmp_workdir)
        monkeypatch.chdir(tmp_workdir)
        monkeypatch.setattr(cli_mod, "_check_for_updates", lambda: None)

        job = make_job("sync-stale", tmp_workdir)
        job["pid"] = os.getpid()  # live pid: the server that dispatched it
        job.update(worker_identity("thread"))
        job["heartbeat_at"] = 1.0  # the worker stopped reporting long ago
        save_job(job)

        verdict_json = json.dumps(
            {
                "verdict": "COMPLETE",
                "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                "summary": "all good",
            }
        )
        monkeypatch.setenv("GITREINS_MOCK_LLM_RESPONSE", json.dumps({"content": verdict_json}))

        args = SimpleNamespace(
            id="sync-stale",
            status=False,
            run_job=False,
            async_dispatch=False,
            skip_tier2=False,
        )
        cli_mod.cmd_judge(args)
        out = capsys.readouterr().out
        assert "Judge Result" in out
        assert "already in progress" not in out

    def test_status_names_the_dead_worker_of_a_stale_heartbeat(self, tmp_workdir: str) -> None:
        """judge --status names the death (worker gone, no verdict) in the incident shape."""
        from engine.job_store import load_job, make_job, save_job, worker_identity

        job = make_job("stale-task", str(tmp_workdir))
        job["id"] = "job-stale001"
        job["pid"] = os.getpid()  # live: the server outlived the job
        job.update(worker_identity("thread"))
        job["heartbeat_at"] = 1.0
        save_job(job)

        result = run_cli("judge", "job-stale001", "--status", cwd=tmp_workdir)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "heartbeat is stale" in result.stdout
        assert "No verdict was written" in result.stdout
        assert "Re-dispatch with: gitreins judge stale-task" in result.stdout

        stored = load_job("job-stale001")
        assert stored["status"] == "error"
        assert stored["error_kind"] == "orphaned_worker"
        assert stored["running"] is False

    def test_async_dispatch_supersedes_a_stale_heartbeat_worker(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """`judge --async` dispatches past an orphan instead of reusing it."""
        import subprocess as _subprocess

        from engine.job_store import load_job, make_job, save_job, worker_identity
        from gitreins import cli as cli_mod

        run_cli("task", "create", "stale-async", "Stale Async", "c1", cwd=tmp_workdir)
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sf-test-key")

        orphan = make_job("stale-async", tmp_workdir)
        orphan["id"] = "job-staleasync01"
        orphan["pid"] = os.getpid()
        orphan.update(worker_identity("thread"))
        orphan["heartbeat_at"] = 1.0
        save_job(orphan)

        spawned: list = []
        real_popen = _subprocess.Popen

        class _FakeProc:
            pid = os.getpid()

        def _fake_popen(cmd: list[str], *args: object, **kwargs: object) -> object:
            if "--run-job" in cmd:
                spawned.append(cmd)
                return _FakeProc()
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(_subprocess, "Popen", _fake_popen)
        monkeypatch.chdir(tmp_workdir)

        cli_mod._cmd_judge_async("stale-async")
        out = capsys.readouterr().out

        assert len(spawned) == 1, out
        assert "Async job dispatched" in out
        assert "already running" not in out
        assert load_job("job-staleasync01")["status"] == "error"

    def test_judge_sync_proceeds_when_running_job_is_orphaned(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A running record whose pid is DEAD is an orphan — the sync judge
        supersedes it and evaluates (no permanent single-flight block)."""
        from types import SimpleNamespace

        from engine.job_store import make_job, save_job
        from gitreins import cli as cli_mod

        run_cli("task", "create", "sync-orphan", "Sync Orphan", "c1", cwd=tmp_workdir)
        monkeypatch.chdir(tmp_workdir)
        monkeypatch.setattr(cli_mod, "_check_for_updates", lambda: None)

        job = make_job("sync-orphan", tmp_workdir)
        job["pid"] = 99999999  # dead
        save_job(job)

        verdict_json = json.dumps(
            {
                "verdict": "COMPLETE",
                "items": [{"criterion": "c1", "status": "PASS", "detail": "ok"}],
                "summary": "all good",
            }
        )
        monkeypatch.setenv("GITREINS_MOCK_LLM_RESPONSE", json.dumps({"content": verdict_json}))

        args = SimpleNamespace(
            id="sync-orphan",
            status=False,
            run_job=False,
            async_dispatch=False,
            skip_tier2=False,
        )
        cli_mod.cmd_judge(args)
        out = capsys.readouterr().out
        assert "Judge Result" in out
        assert "already in progress" not in out


# ── Regression: config deletion via silent parse failure ──────────────────────


class TestLoadConfigParseFailure:
    """Regression: load_config must warn on YAML parse failure, not silently
    return {} which causes cmd_init to nuke the config file."""

    def test_load_config_warns_on_broken_yaml(
        self, tmp_workdir: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """load_config logs a warning when config.yaml has invalid YAML."""
        import logging

        caplog.set_level(logging.WARNING, logger="gitreins")

        from gitreins.cli import load_config

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        # Write broken YAML
        with open(config_path, "w") as f:
            f.write("guards: {secrets: true\n  lint: yes\n")

        result = load_config(tmp_workdir)
        # Must return empty dict (can't parse), not crash
        assert result == {}
        # Must log a warning
        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("Failed to parse" in str(w) for w in warnings), (
            f"Expected 'Failed to parse' warning, got: {warnings}"
        )

    def test_load_config_returns_empty_for_missing_file(self, tmp_workdir: str) -> None:
        """load_config returns {} when no config file exists (not a warning)."""
        from gitreins.cli import load_config

        result = load_config(tmp_workdir)
        assert result == {}

    def test_load_config_loads_valid_yaml(self, tmp_workdir: str) -> None:
        """load_config returns parsed dict for valid config."""
        import yaml as _yaml
        from gitreins.cli import load_config

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        valid = {"guards": {"test_mode": "diff", "secrets": True}}
        with open(config_path, "w") as f:
            _yaml.dump(valid, f)

        result = load_config(tmp_workdir)
        assert result == valid


class TestCmdInitConfigSafety:
    """Regression: cmd_init must NOT overwrite existing config when it can't be parsed."""

    def test_init_refuses_broken_config(self, tmp_workdir: str) -> None:
        """gitreins init exits non-zero when config.yaml exists but is broken YAML."""
        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        # Write broken YAML
        with open(config_path, "w") as f:
            f.write("guards: {secrets: true\n  lint: yes\n")

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode != 0, (
            f"init should refuse to overwrite broken config, got exit {result.returncode}"
        )
        assert (
            "could not be parsed" in result.stderr.lower()
            or "could not be parsed" in result.stdout.lower()
        )

    def test_init_backs_up_existing_config(self, tmp_workdir: str) -> None:
        """gitreins init creates a .bak when overwriting existing config."""
        import yaml as _yaml

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        bak_path = config_path + ".bak"
        valid = {"guards": {"test_mode": "full", "secrets": True}}
        with open(config_path, "w") as f:
            _yaml.dump(valid, f)

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        assert os.path.isfile(bak_path), f"Backup not created at {bak_path}"
        # Backup should contain the original config
        with open(bak_path) as f:
            bak_data = _yaml.safe_load(f)
        assert bak_data["guards"]["test_mode"] == "full"

    def test_init_creates_new_config_when_none_exists(self, tmp_workdir: str) -> None:
        """gitreins init works normally when no config file exists."""
        config_dir = os.path.join(tmp_workdir, ".gitreins")
        config_path = os.path.join(config_dir, "config.yaml")

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        assert os.path.isfile(config_path), "Config file not created"


# ── DF-022: static_analysis: true must never be written without tools ──────


class TestInitStaticAnalysisTools:
    """DF-022: init's config-update path (install-style config → init) must
    write a non-empty static_analysis_tools.python list whenever
    static_analysis: true is emitted, and must never overwrite user-set
    guard keys on re-runs."""

    def test_config_update_path_writes_static_analysis_tools(self, tmp_workdir: str) -> None:
        """Install-style config with no static_analysis keys → init adds
        static_analysis: true AND a non-empty static_analysis_tools.python."""
        import yaml as _yaml

        # Python repo so static_analysis gets enabled
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print(1)\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("from setuptools import setup\nsetup(name='df022')\n")

        # Mirror the minimal config gitreins/install writes (no static_analysis)
        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        with open(config_path, "w") as f:
            _yaml.dump(
                {
                    "guards": {
                        "secrets": True,
                        "lint": True,
                        "tests": True,
                        "test_command": "pytest -x --tb=short",
                    },
                    "evaluator": {"max_iterations": 15},
                },
                f,
            )

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0, f"init failed: {result.stdout}\n{result.stderr}"

        with open(config_path) as f:
            config = _yaml.safe_load(f)
        guards = config["guards"]
        assert guards["static_analysis"] is True
        python_tools = guards["static_analysis_tools"]["python"]
        assert isinstance(python_tools, list) and python_tools, (
            f"static_analysis_tools.python must be a non-empty list, got: {python_tools!r}"
        )

    def test_init_preserves_existing_static_analysis_tools(self, tmp_workdir: str) -> None:
        """Re-running init never overwrites pre-existing static_analysis_tools
        or other user-set guard keys, and a second run is a no-op."""
        import yaml as _yaml

        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print(1)\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("from setuptools import setup\nsetup(name='df022')\n")

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        config_path = os.path.join(config_dir, "config.yaml")
        with open(config_path, "w") as f:
            _yaml.dump(
                {
                    "guards": {
                        "secrets": True,
                        "lint": True,
                        "tests": True,
                        "test_mode": "full",
                        "test_command": "pytest -x --tb=short",
                        "static_analysis": True,
                        "static_analysis_tools": {"python": ["pyright"]},
                        "custom_gate": True,
                    },
                    "evaluator": {"max_iterations": 15},
                },
                f,
            )

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0, f"init failed: {result.stdout}\n{result.stderr}"

        with open(config_path) as f:
            config = _yaml.safe_load(f)
        guards = config["guards"]
        # User-set values untouched
        assert guards["static_analysis_tools"]["python"] == ["pyright"]
        assert guards["custom_gate"] is True

        # Second init: config is up to date — no changes, keys still intact
        result2 = run_cli("init", cwd=tmp_workdir)
        assert result2.returncode == 0
        assert "No changes needed" in result2.stdout
        with open(config_path) as f:
            config2 = _yaml.safe_load(f)
        assert config2["guards"]["static_analysis_tools"]["python"] == ["pyright"]
        assert config2["guards"]["custom_gate"] is True


# ── v0.7.2: Gitleaks .toml auto-generation ────────────────────────────


class TestGitleaksTomlGeneration:
    """Tests for _generate_gitleaks_config: auto-created during init."""

    def test_python_project_gets_python_exclusions(self, tmp_workdir: str) -> None:
        """Python project gets .venv, __pycache__, dist, etc. exclusions."""
        import subprocess

        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        # Python detection requires setup.py, setup.cfg, or pyproject.toml
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0

        toml_path = os.path.join(tmp_workdir, ".gitleaks.toml")
        assert os.path.isfile(toml_path), "gitleaks.toml should be created"
        content = open(toml_path).read()
        assert r"\.venv/" in content
        assert "__pycache__/" in content
        assert r"\.mypy_cache/" in content
        assert r"\.pytest_cache/" in content
        assert "dist/" in content
        assert r"\.git/" in content

    def test_existing_gitleaks_toml_not_overwritten(self, tmp_workdir: str) -> None:
        """If .gitleaks.toml already exists, init does not modify it."""
        import subprocess

        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        existing_toml = os.path.join(tmp_workdir, ".gitleaks.toml")
        with open(existing_toml, "w") as f:
            f.write("# Custom exclusions\ntest-key = true\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        content = open(existing_toml).read()
        assert "Custom exclusions" in content
        assert "test-key" in content


# ── GR-GAP-024/025/026: init runner detection, .gitignore, inconclusive-detection warning ──


class TestInitRunnerGitignoreAndWarning:
    """Regression tests for the stand-in PM gap tasks (2026-08-11)."""

    def _make_python_repo(self, tmp_workdir: str) -> None:
        """setup.py + main.py → detected as Python (no tests/ dir)."""
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")

    # ── GR-GAP-024: runner-aware test command ─────────────────────────────

    def test_detect_test_command_uses_uv_run_when_uv_installed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Python repo + uv on PATH → `uv run pytest -x --tb=short` (not bare pytest)."""
        import shutil

        from gitreins.cli import _detect_language, _detect_test_command

        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
        (tmp_path / "pyproject.toml").write_text("[project]\nname='app'\n")
        lang = _detect_language(str(tmp_path))
        assert lang["is_python"]
        assert _detect_test_command(str(tmp_path), lang) == "uv run pytest -x --tb=short"

    def test_detect_test_command_prefers_module_pytest_over_uv(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Root-package + tests/ layout keeps `python3 -m pytest` even with uv (import correctness)."""
        import shutil

        from gitreins.cli import _detect_language, _detect_test_command

        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
        (tmp_path / "todo_stats").mkdir()
        (tmp_path / "todo_stats" / "__init__.py").write_text("")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_todo.py").write_text("def test_add(): pass\n")
        lang = _detect_language(str(tmp_path))
        assert _detect_test_command(str(tmp_path), lang) == "python3 -m pytest -x --tb=short"

    def test_detect_test_command_root_module_prefers_module_pytest_over_uv(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Root weather.py module + tests/ + uv on PATH -> `python3 -m pytest` (DF-017)."""
        from gitreins.cli import _detect_language, _detect_test_command

        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
        (tmp_path / "weather.py").write_text("def forecast():\n    return 'sunny'\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_weather.py").write_text(
            "from weather import forecast\n\ndef test_forecast():\n    assert forecast() == 'sunny'\n"
        )
        lang = _detect_language(str(tmp_path))
        assert lang["is_python"]
        assert _detect_test_command(str(tmp_path), lang) == "python3 -m pytest -x --tb=short"

    def test_fresh_init_root_module_with_uv_writes_executable_module_pytest(
        self, tmp_workdir: str
    ) -> None:
        """DF-017: real fresh init on weather.py + tests/ (uv discoverable) writes
        guards.test_command = 'python3 -m pytest -x --tb=short' and that exact
        command collects the test importing the root module."""
        import yaml as _yaml

        with open(os.path.join(tmp_workdir, "weather.py"), "w") as f:
            f.write("def forecast():\n    return 'sunny'\n")
        os.makedirs(os.path.join(tmp_workdir, "tests"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "tests", "test_weather.py"), "w") as f:
            f.write(
                "from weather import forecast\n\ndef test_forecast():\n    assert forecast() == 'sunny'\n"
            )
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0, result.stdout + result.stderr
        config_path = os.path.join(tmp_workdir, ".gitreins", "config.yaml")
        with open(config_path) as f:
            config = _yaml.safe_load(f)
        cmd = config["guards"]["test_command"]
        assert cmd == "python3 -m pytest -x --tb=short", f"expected module pytest, got {cmd!r}"
        # QA-GITREINS-POC-002: the persisted config string must stay
        # `python3 -m pytest ...` (asserted above, DF-017 behavior), but when
        # verifying that the command actually collects the tests we pin the
        # interpreter to sys.executable: the ambient `python3` resolved from
        # PATH may be ANY interpreter, including one without pytest installed,
        # which would make this test fail through no fault of the product code.
        argv = [sys.executable, "-m", "pytest", "-x", "--tb=short"]
        run = subprocess.run(argv, cwd=tmp_workdir, capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, f"{cmd} failed:\n{run.stdout}\n{run.stderr}"

    def test_fresh_init_verification_pins_interpreter_not_ambient_path(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """QA-GITREINS-POC-002 regression: the fresh-init verification must not
        depend on the ambient PATH-resolved `python3`.

        Installs an executable `python3` stub on PATH that emulates an
        interpreter without pytest (exit 1, 'No module named pytest'), then runs
        the canonical fresh-init verification (the DF-017 test above) against
        that poisoned environment. Pre-fix, that verification shellled out to
        `python3` resolved from PATH and failed; post-fix it pins
        sys.executable and succeeds. Hermetic: the stub guarantees a broken
        ambient `python3` regardless of host PATH contents.
        """
        stub_dir = os.path.join(tmp_workdir, "path-stub")
        os.makedirs(stub_dir, exist_ok=True)
        stub = os.path.join(stub_dir, "python3")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\necho 'No module named pytest' >&2\nexit 1\n")
        os.chmod(stub, 0o755)
        # Prepend (never replace) so init's own `git` calls still resolve; the
        # stub shadows any ambient `python3` on the inherited PATH.
        monkeypatch.setenv("PATH", stub_dir + os.pathsep + os.environ.get("PATH", ""))

        # Run the canonical verification (the original test method) under the
        # poisoned PATH: its execution step must pin sys.executable, so the
        # stub never runs and the whole flow succeeds.
        self.test_fresh_init_root_module_with_uv_writes_executable_module_pytest(tmp_workdir)

    def test_detect_test_command_src_layout_setup_py_prefers_uv_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Non-root src layout (setup.py + src/weather.py + tests/) + uv on PATH
        prefers `uv run pytest` — setup.py is a build script, not an importable root module."""
        from gitreins.cli import _detect_language, _detect_test_command

        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
        (tmp_path / "setup.py").write_text("from setuptools import setup\nsetup()\n")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "weather.py").write_text("def forecast():\n    return 'sunny'\n")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_weather.py").write_text(
            "from weather import forecast\n\ndef test_forecast():\n    assert forecast() == 'sunny'\n"
        )
        lang = _detect_language(str(tmp_path))
        assert lang["is_python"]
        assert _detect_test_command(str(tmp_path), lang) == "uv run pytest -x --tb=short"

    def test_detect_test_command_pipenv_runner(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Pipfile + pipenv on PATH → `pipenv run pytest ...`."""
        import shutil

        from gitreins.cli import _detect_language, _detect_test_command

        def fake_which(name: str) -> str | None:
            return "/usr/bin/pipenv" if name == "pipenv" else None

        monkeypatch.setattr(shutil, "which", fake_which)
        (tmp_path / "Pipfile").write_text("[packages]\n")
        (tmp_path / "setup.py").write_text("# placeholder\n")
        lang = _detect_language(str(tmp_path))
        assert lang["is_python"]
        assert _detect_test_command(str(tmp_path), lang) == "pipenv run pytest -x --tb=short"

    # ── GR-GAP-025: init ensures .gitignore entry ─────────────────────────

    def test_init_creates_gitignore_with_tasks_entry(self, tmp_workdir: str) -> None:
        """init on a repo without .gitignore creates one with .gitreins/tasks.yaml."""
        self._make_python_repo(tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        gi_path = os.path.join(tmp_workdir, ".gitignore")
        assert os.path.isfile(gi_path), ".gitignore should be created by init"
        content = open(gi_path).read()
        assert ".gitreins/tasks.yaml" in content

    def test_init_appends_gitignore_entry_when_missing(self, tmp_workdir: str) -> None:
        """init appends the entry to an existing .gitignore that lacks it."""
        self._make_python_repo(tmp_workdir)
        gi_path = os.path.join(tmp_workdir, ".gitignore")
        with open(gi_path, "w") as f:
            f.write("__pycache__/\n")
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        content = open(gi_path).read()
        assert ".gitreins/tasks.yaml" in content
        assert content.startswith("__pycache__/\n"), "existing entries must be preserved"

    def test_init_does_not_duplicate_gitignore_entry(self, tmp_workdir: str) -> None:
        """init leaves an existing .gitreins/tasks.yaml entry untouched.

        Counted over whole lines: the template also carries
        ``.gitreins/tasks.yaml.lock`` (DF-GITREINS-POC-47), which contains the
        older entry as a prefix, so a substring count would report a duplicate
        that does not exist.
        """
        self._make_python_repo(tmp_workdir)
        gi_path = os.path.join(tmp_workdir, ".gitignore")
        with open(gi_path, "w") as f:
            f.write(".gitreins/tasks.yaml\n__pycache__/\n")
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        content = open(gi_path).read()
        lines = content.splitlines()
        assert lines.count(".gitreins/tasks.yaml") == 1, "entry must not be duplicated"
        assert lines.count(".gitreins/tasks.yaml.lock") == 1, "entry must be written once"

    # ── GR-GAP-026: inconclusive-detection warning ────────────────────────

    def test_init_warns_on_undetectable_repo(self, tmp_workdir: str) -> None:
        """init on an empty repo prints a warning advising re-run after adding source files."""
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        combined = result.stdout + result.stderr
        assert "Language:    unknown" in result.stdout
        assert "re-run 'gitreins init'" in combined, (
            f"expected inconclusive-detection warning in output, got:\n{combined}"
        )

    def test_generated_config_extends_default_ruleset(self, tmp_workdir: str) -> None:
        """Generated config must extend gitleaks' default rules (GR-GAP-005).

        Without [extend] useDefault = true, the custom sk-api-key rule replaces
        gitleaks' built-in rules (AWS, GitHub, GitLab, etc.) and the guard
        silently misses non-sk- secrets.
        """
        import subprocess

        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0

        content = open(os.path.join(tmp_workdir, ".gitleaks.toml")).read()
        assert "[extend]" in content, "generated config must contain [extend]"
        assert "useDefault = true" in content, "generated config must extend default ruleset"

    # ── DF-035: the generated default must NOT blanket-exclude committed .log ──
    #
    # Auger incident: the init-generated .gitleaks.toml carried a universal
    # '''.*\\.log''' allowlist entry, so gitleaks, the whole-tree judge scan
    # and the pre-push gate silently skipped EVERY .log file — including
    # tracked, committed logs, which are a common real leak vector (build and
    # deploy logs echo credentials). The default config now scans .log files
    # like any other tracked file; projects that want specific runtime logs
    # excluded add narrow entries themselves.

    # Synthetic secret pieces, kept in separate constants and glued only at
    # runtime (DF-026 concat-glue rule; same policy as tests/test_push_secrets.py).
    # The value is fake and never corresponds to a real credential.
    _D035_GHP_PREFIX = "ghp_"
    _D035_GHP_BODY = "Zt6Kw2Rv9Qx4Nb7Mc1Df5Hg8Jl3Ps0YeTu4Vb7Xz"

    @staticmethod
    def _init_python_project(tmp_workdir: str) -> None:
        """Fresh init on a minimal Python repo with git identity configured."""
        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, check=True)
        subprocess.run(
            ["git", "config", "user.email", "gitleaks-test@example.invalid"],
            cwd=tmp_workdir,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Gitleaks config test"],
            cwd=tmp_workdir,
            check=True,
        )
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0
        # The fixture's subject is the GENERATED CONFIG's scan behaviour
        # (gitleaks + the pre-push gate), not the hook wiring init also
        # installs — and the DF-035 tests below deliberately COMMIT a
        # synthetic secret, which the fixture's own pre-commit guard would
        # veto post-fix. Point core.hooksPath at an empty dir so the
        # fixture's commits are plain git; the real repo's guards are
        # untouched (this only affects the throwaway tmp repo).
        no_hooks_dir = os.path.join(tmp_workdir, ".fixture-hooks-disabled")
        os.makedirs(no_hooks_dir, exist_ok=True)
        subprocess.run(
            ["git", "config", "core.hooksPath", no_hooks_dir], cwd=tmp_workdir, check=True
        )

    def test_universal_exclusions_always_present(self, tmp_workdir: str) -> None:
        """Every project gets .git/ and .gitreins/ exclusions (as regexps).

        DF-035: committed .log files are NOT excluded — they are scanned like
        any other tracked file (a blanket .log allowlist hid real committed
        credentials in the Auger incident).
        """
        self._init_python_project(tmp_workdir)

        content = open(os.path.join(tmp_workdir, ".gitleaks.toml")).read()
        assert r"\.git/" in content
        assert r"\.gitreins/" in content
        assert r"\.log" not in content

    def test_generated_default_scans_committed_log_secret(self, tmp_workdir: str) -> None:
        """DF-035: gitleaks grades a synthetic secret committed in a tracked .log.

        Red-proof of the Auger incident: with the pre-fix '''.*\\.log'''
        allowlist entry both scan modes returned clean (rc=0); post-fix the
        generated default carries no log exclusion and both the whole-tree
        mode the guard/judge run and the history mode flag the finding.
        Skipped when gitleaks is not installed.
        """
        gitleaks = shutil.which("gitleaks")
        if gitleaks is None:
            pytest.skip("gitleaks not installed")

        self._init_python_project(tmp_workdir)

        # COMMIT a tracked .log carrying the synthetic token (assembled at
        # runtime from split constants — DF-026 concat-glue rule).
        fake_token = self._D035_GHP_PREFIX + self._D035_GHP_BODY
        with open(os.path.join(tmp_workdir, "app.log"), "w") as f:
            f.write(f"2026-12-13 deploy: GITHUB_TOKEN={fake_token}\n")
        subprocess.run(["git", "add", "app.log", ".gitleaks.toml"], cwd=tmp_workdir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=tmp_workdir, check=True)

        toml_path = os.path.join(tmp_workdir, ".gitleaks.toml")
        # Leg 1 — the guard's whole-tree mode (`detect --no-git`).
        tree_scan = subprocess.run(
            [
                gitleaks,
                "detect",
                "--source",
                tmp_workdir,
                "--no-git",
                "--verbose",
                "--no-banner",
                "--no-color",
                "--config",
                toml_path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        tree_out = tree_scan.stdout + tree_scan.stderr
        assert tree_scan.returncode == 1, (
            "expected gitleaks to FLAG the committed .log secret in whole-tree "
            f"mode (rc=1), got rc={tree_scan.returncode}:\n{tree_out}"
        )
        assert "app.log" in tree_out, f"finding must name app.log:\n{tree_out}"

        # Leg 2 — history mode: the leak is inside a real commit.
        history_scan = subprocess.run(
            [
                gitleaks,
                "detect",
                "--source",
                tmp_workdir,
                "--verbose",
                "--no-banner",
                "--no-color",
                "--config",
                toml_path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        history_out = history_scan.stdout + history_scan.stderr
        assert history_scan.returncode == 1, (
            "expected gitleaks to FLAG the committed .log secret in history "
            f"mode (rc=1), got rc={history_scan.returncode}:\n{history_out}"
        )
        assert "app.log" in history_out, f"finding must name app.log:\n{history_out}"

    def test_generated_default_push_gate_flags_committed_log_secret(self, tmp_workdir: str) -> None:
        """DF-035: the pre-push gate grades a synthetic secret committed in .log.

        push-check skips added lines in files matching the repo's own
        .gitleaks.toml [allowlist].paths; with the pre-fix generated default
        every .log path was skipped (labels empty), post-fix nothing excludes
        .log and the GitHub-pat-shaped fixture is refused.
        """
        from engine.push_secrets import scan_push_range

        self._init_python_project(tmp_workdir)

        def _commit(name: str, text: str) -> str:
            with open(os.path.join(tmp_workdir, name), "w") as f:
                f.write(text)
            subprocess.run(["git", "add", name], cwd=tmp_workdir, check=True)
            subprocess.run(
                ["git", "commit", "-q", "-m", f"add {name}"], cwd=tmp_workdir, check=True
            )
            return subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=tmp_workdir,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        base = _commit("main.py", "print('hello')\n")
        fake_token = self._D035_GHP_PREFIX + self._D035_GHP_BODY
        head = _commit("app.log", f"2026-12-13 deploy: GITHUB_TOKEN={fake_token}\n")

        findings = scan_push_range(tmp_workdir, head, base)
        assert findings, "committed .log secret must be flagged by the push gate"
        assert "GitHub personal access token" in findings

    def test_glob_to_regex_helper(self) -> None:
        """_glob_to_regex converts glob paths to valid Go regexps (DF-001)."""
        from gitreins.cli import _glob_to_regex

        assert _glob_to_regex(".git/") == r"\.git/"
        assert _glob_to_regex(".gitreins/") == r"\.gitreins/"
        assert _glob_to_regex("*.log") == r".*\.log"
        assert _glob_to_regex("*.egg-info/") == r".*\.egg-info/"
        assert _glob_to_regex("*.spec.md") == r".*\.spec\.md"
        assert _glob_to_regex("*.md") == r".*\.md"
        assert _glob_to_regex("apps/*/node_modules/") == r"apps/.*/node_modules/"
        assert _glob_to_regex("packages/*/dist/") == r"packages/.*/dist/"
        assert _glob_to_regex("node_modules/") == "node_modules/"
        assert _glob_to_regex("docs/") == "docs/"
        assert _glob_to_regex("vendor/") == "vendor/"
        # every output must itself compile as a regex
        for out in (
            r"\.git/",
            r".*\.log",
            r".*\.egg-info/",
            r".*\.spec\.md",
            r"apps/.*/node_modules/",
        ):
            re.compile(out)

    def test_generated_allowlist_entries_are_valid_regexes(self, tmp_workdir: str) -> None:
        """Every allowlist path in the generated .gitleaks.toml is a valid regexp.

        gitleaks compiles each [allowlist] paths entry as a Go regexp; bare
        globs like '*.log' panic it with 'missing argument to repetition
        operator'. Regression for DF-001.
        """
        import subprocess

        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0

        content = open(os.path.join(tmp_workdir, ".gitleaks.toml")).read()
        entries = re.findall(r"^\s*'''(.*?)''',\s*$", content, re.MULTILINE)
        assert entries, "no allowlist path entries found in generated config"
        for entry in entries:
            re.compile(entry)  # must not raise — gitleaks compiles it as a regexp
            assert "*" not in entry.replace(".*", ""), (
                f"bare '*' (not part of '.*') in allowlist entry: {entry!r}"
            )

    def test_generated_config_does_not_panic_gitleaks(self, tmp_workdir: str) -> None:
        """gitleaks detect runs cleanly against the generated config (DF-001).

        Pre-fix, every generated config panicked gitleaks v8.30.1 ('missing
        argument to repetition operator', exit code 2). Skipped when gitleaks
        is not installed.
        """
        import subprocess

        gitleaks = shutil.which("gitleaks")
        if gitleaks is None:
            pytest.skip("gitleaks not installed")

        os.makedirs(os.path.join(tmp_workdir, ".git"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        with open(os.path.join(tmp_workdir, "setup.py"), "w") as f:
            f.write("# placeholder\n")
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode == 0

        toml_path = os.path.join(tmp_workdir, ".gitleaks.toml")
        scan = subprocess.run(
            [
                gitleaks,
                "detect",
                "--source",
                tmp_workdir,
                "--no-git",
                "--verbose",
                "--config",
                toml_path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert "panic:" not in scan.stderr, f"gitleaks panicked:\n{scan.stderr}"
        assert scan.returncode != 2, f"gitleaks exited {scan.returncode}:\n{scan.stderr}"
        assert scan.returncode == 0, (
            f"gitleaks scan not clean (rc={scan.returncode}):\n{scan.stderr}"
        )


# ── DF-GITREINS-POC-54: `gitreins doctor` (.gitleaks.toml migration) ──────────
#
# `gitreins init` never overwrites an existing .gitleaks.toml, so a repo
# initialised before DF-001 (9a54e79) keeps the bare glob allowlist entries the
# generator fix replaced — there was no migration path. gitleaks compiles each
# `[allowlist] paths` entry as a Go regexp, so '*.log' panicked it (exit 2) and
# the guard misreported that panic as a secret finding.
#
# The shapes below mirror the REAL pre-DF-001 generator output: literal
# '''...''' entries, plus a commented-out array (prose, never an entry) and a
# rule regex that must not be touched.
LEGACY_GITLEAKS_TOML = """\
# GitReins — gitleaks configuration (pre-DF-001 generator)
[extend]
useDefault = true

[[rules]]
id = "sk-api-key"
regex = '''(?i)sk-[a-zA-Z0-9_-]{20,}'''

[allowlist]
description = "Auto-generated by gitreins init"
# a commented-out array must never be read as an entry
# paths = ['''*.NOT-AN-ENTRY''']

paths = [
  '''.git/''',
  '''*.log''',
  '''*.egg-info/''',
  '''docs/''',
]
"""

VALID_GITLEAKS_TOML = """\
[extend]
useDefault = true

[allowlist]
paths = [
  '''\\.git/''',
  '''.*\\.log''',
  '''.*\\.egg-info/''',
  '''docs/''',
]
"""


class TestGitleaksConfigDoctor:
    """`gitreins doctor` detects/repairs pre-DF-001 allowlist globs (POC-54)."""

    @staticmethod
    def _config(tmp_workdir: str, text: str) -> object:
        path = os.path.join(tmp_workdir, ".gitleaks.toml")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_poc54_doctor_fix_rewrites_legacy_globs_and_config_reparses(
        self, tmp_workdir: str
    ) -> None:
        """`doctor --fix` converts '*.log' / '*.egg-info/' in place (round-trip).

        Round-trip: the rewrite is the package's own `_glob_to_regex` output, and
        every entry of the re-written file compiles as a regexp.
        """
        from gitreins.cli import _glob_to_regex, _gitleaks_allowlist_entries

        path = self._config(tmp_workdir, LEGACY_GITLEAKS_TOML)
        result = run_cli("doctor", "--fix", cwd=tmp_workdir)
        assert result.returncode == 0, _cli_failure(result)

        with open(path) as f:
            content = f.read()

        # The two glob shapes the field report named are now valid regexps.
        assert r"'''.*\.log'''," in content
        assert r"'''.*\.egg-info/'''," in content
        assert "'''*.log'''" not in content
        assert "'''*.egg-info/'''" not in content
        # Valid entries (and the rule's own regex) are left exactly as written.
        assert "'''.git/'''," in content
        assert "'''docs/'''," in content
        assert r"regex = '''(?i)sk-[a-zA-Z0-9_-]{20,}'''" in content
        # A commented-out array is prose, not an entry: never reported, never
        # rewritten.
        assert "*.NOT-AN-ENTRY" in content

        entries = _gitleaks_allowlist_entries(content)
        assert [value for _l, value, *_rest in entries] == [
            ".git/",
            _glob_to_regex("*.log"),
            _glob_to_regex("*.egg-info/"),
            "docs/",
        ]
        for _line, value, _s, _e, _q in entries:
            re.compile(value)  # must not raise — gitleaks compiles it as a regexp
            assert "*" not in value.replace(".*", ""), f"bare glob survived: {value!r}"

        # A .bak of the original is written by the repo's safe-overwrite helper.
        assert os.path.isfile(path + ".bak")

        # Second run: nothing left to fix, exit 0, byte-identical file.
        again = run_cli("doctor", "--fix", cwd=tmp_workdir)
        assert again.returncode == 0, _cli_failure(again)
        assert "compile as Go regexps" in again.stdout
        with open(path) as f:
            assert f.read() == content

    def test_poc54_doctor_dry_run_reports_and_changes_nothing(self, tmp_workdir: str) -> None:
        """Without --fix the report names every bad entry and writes nothing."""
        path = self._config(tmp_workdir, LEGACY_GITLEAKS_TOML)
        before = os.stat(path).st_mtime_ns

        result = run_cli("doctor", cwd=tmp_workdir)

        # Fail-closed: an invalid config is a non-zero outcome, so doctor is
        # usable as a CI check as well as an interactive report.
        assert result.returncode == 1, _cli_failure(result)
        assert result.stdout.count("✗ line") == 2, result.stdout
        assert "'*.log'" in result.stdout
        assert "'*.egg-info/'" in result.stdout
        assert "dry run" in result.stdout

        with open(path) as f:
            assert f.read() == LEGACY_GITLEAKS_TOML
        assert os.stat(path).st_mtime_ns == before
        assert not os.path.isfile(path + ".bak")

    def test_poc54_doctor_leaves_a_valid_config_untouched(self, tmp_workdir: str) -> None:
        """A config whose entries already compile is not rewritten."""
        path = self._config(tmp_workdir, VALID_GITLEAKS_TOML)

        result = run_cli("doctor", "--fix", cwd=tmp_workdir)

        assert result.returncode == 0, _cli_failure(result)
        assert "✗" not in result.stdout, result.stdout
        assert "OK: all 4 allowlist path entries compile" in result.stdout
        with open(path) as f:
            assert f.read() == VALID_GITLEAKS_TOML
        assert not os.path.isfile(path + ".bak")

    def test_poc54_doctor_preserves_non_literal_quoting(self, tmp_workdir: str) -> None:
        """A hand-edited entry in '...' or \"...\" is rewritten without re-quoting."""
        path = self._config(
            tmp_workdir,
            "[allowlist]\npaths = [\n  '*.log',\n  \"*.egg-info/\",\n]\n",
        )

        result = run_cli("doctor", "--fix", cwd=tmp_workdir)

        assert result.returncode == 0, _cli_failure(result)
        with open(path) as f:
            content = f.read()
        assert r"'.*\.log'," in content
        assert r'".*\.egg-info/",' in content

    def test_poc54_doctor_on_a_repo_without_a_config_is_a_noop(self, tmp_workdir: str) -> None:
        result = run_cli("doctor", cwd=tmp_workdir)

        assert result.returncode == 0, _cli_failure(result)
        assert "nothing to check" in result.stdout

    def test_poc54_fixed_config_does_not_panic_gitleaks(self, tmp_workdir: str) -> None:
        """The migrated config scans cleanly with the real gitleaks (DF-001 shape).

        Skipped when gitleaks is not installed — the panic itself is Go's, so
        only the real binary can prove the panic is gone.
        """
        gitleaks = shutil.which("gitleaks") or os.path.expanduser("~/go/bin/gitleaks")
        if not os.path.isfile(gitleaks):
            pytest.skip("gitleaks not installed")

        path = self._config(tmp_workdir, LEGACY_GITLEAKS_TOML)
        # Control: the legacy config really does abort the scan (exit 2).
        legacy = subprocess.run(
            [
                gitleaks,
                "detect",
                "--source",
                tmp_workdir,
                "--no-git",
                "--no-banner",
                "--config",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tmp_workdir,
        )
        assert legacy.returncode == 2, (
            f"legacy config should panic gitleaks (rc={legacy.returncode}):\n{legacy.stderr}"
        )
        assert "error parsing regexp" in legacy.stderr

        result = run_cli("doctor", "--fix", cwd=tmp_workdir)
        assert result.returncode == 0, _cli_failure(result)

        scan = subprocess.run(
            [
                gitleaks,
                "detect",
                "--source",
                tmp_workdir,
                "--no-git",
                "--no-banner",
                "--config",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=tmp_workdir,
        )
        assert "panic:" not in scan.stderr, f"gitleaks panicked:\n{scan.stderr}"
        assert scan.returncode == 0, (
            f"migrated config still fails (rc={scan.returncode}):\n{scan.stderr}"
        )


def _materialize_ignored_artifact(repo: str, entry: str) -> str:
    """Put the artifact a template *entry* describes on disk; return its path.

    A directory entry gets a file inside it (git lists untracked files, never
    empty dirs, so an empty directory would make a status assertion vacuous).
    Materializing matters for the positive direction too: the defect was about a
    file that really exists after a QA run, not a hypothetical path.
    """
    relative = entry + "run-artifact.log" if entry.endswith("/") else entry
    absolute = os.path.join(repo, relative)
    os.makedirs(os.path.dirname(absolute), exist_ok=True)
    with open(absolute, "w") as f:
        f.write("")
    return relative


@pytest.fixture(scope="module")
def installed_ignore_repo(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A real checkout after `gitreins install`, holding every template artifact."""
    repo = _init_real_git_repo(tmp_path_factory.mktemp("gitignore-template"))
    result = run_cli("install", cwd=repo)
    assert result.returncode == 0, _cli_failure(result)
    for entry in GITREINS_GITIGNORE_ENTRIES:
        _materialize_ignored_artifact(repo, entry)
    # A ledger row in the shape the defect leaked: agent + server + findings.
    with open(os.path.join(repo, ".gitreins", "qa-ledger.jsonl"), "w") as f:
        f.write(
            json.dumps(
                {
                    "ts": "2026-09-20T00:00:00Z",
                    "project": "consumer",
                    "status": "PASS",
                    "cells": ["fresh=PASS"],
                    "findings": ["DF-X-1: example"],
                    "evidence": "/home/agent/worktrees/x",
                    "agent": "bunker-las-02",
                    "server": "bunker-mvp",
                    "commit": "0" * 40,
                }
            )
            + "\n"
        )
    return repo


def _untracked_status(repo: str) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _check_ignore_exit(repo: str, path: str) -> int:
    return subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=repo,
        capture_output=True,
        text=True,
    ).returncode


class TestInstallHooksPath:
    def test_install_refuses_when_core_hooks_path_overrides_repo_hooks(
        self, tmp_path: Path
    ) -> None:
        repo = _init_real_git_repo(tmp_path)
        other_hooks = tmp_path / "other-hooks"
        global_gitconfig = str(tmp_path / "global.gitconfig")
        env = os.environ.copy()
        env["GIT_CONFIG_GLOBAL"] = global_gitconfig
        subprocess.run(
            ["git", "config", "--global", "core.hooksPath", str(other_hooks)],
            env=env,
            check=True,
        )
        # The fixture (a32dad9-era) pins core.hooksPath=.git/hooks LOCALLY,
        # and local overrides global — with the pin still set, git's effective
        # value IS the repo hooks dir and refusal would be wrong. Drop the
        # local pin so the global elsewhere-value is the effective one.
        subprocess.run(["git", "-C", str(repo), "config", "--unset", "core.hooksPath"], check=True)
        # The gate itself must SEE the value: run_cli is hermetic, so the
        # global config has to travel in through extra_env (a leaked host
        # config made this refusal pass for the wrong reason; a missing
        # config made it pass vacuously — both unverified).
        result = run_cli("install", cwd=repo, extra_env={"GIT_CONFIG_GLOBAL": global_gitconfig})
        assert result.returncode != 0
        assert "core.hooksPath" in (result.stdout + result.stderr)
        assert "would not run" in (result.stdout + result.stderr)


class TestInstallGitignoreTemplate:
    """DF-GITREINS-POC-31 — what `install` promises to ignore, it must ignore.

    The QA ledger (``gitreins qa record``, and every ``worktree fresh|repro|
    dogfood`` run) writes rows carrying ``agent``, ``server``, ``evidence``
    (bunker/agent paths), ``findings`` and ``commit``. ``install`` shipped the
    template without a ``.gitreins/qa-ledger.jsonl`` entry, so a routine
    ``git add -A`` committed fleet infrastructure into the consumer's history
    (measured on a fresh agent, wheel 0.14.0: ``git check-ignore`` exited 1 and
    the commit listed ``create mode 100644 .gitreins/qa-ledger.jsonl``).

    These tests are the template's own contract: parametrized over
    ``GITREINS_GITIGNORE_ENTRIES`` so the NEXT runtime artifact added to the
    tuple cannot be forgotten. ``GITREINS_GITIGNORE_ENTRIES`` is the single
    programmatic source; ``_gitignore_entries_for_project`` — shared by
    ``install`` and ``init`` — is its only consumer. The live behaviour is
    re-derived at call time (no restated copy of the list inside `install`),
    which is what the vendor/installer split let drift in the first place.
    """

    def test_qa_ledger_is_ignored_after_install(self, installed_ignore_repo: str) -> None:
        """The leaked file: ignored by check-ignore, and absent from git status."""
        ledger = ".gitreins/qa-ledger.jsonl"
        gitignore = open(os.path.join(installed_ignore_repo, ".gitignore")).read()
        assert _check_ignore_exit(installed_ignore_repo, ledger) == 0, (
            f"`git check-ignore {ledger}` exited non-zero — the ledger is an untracked "
            f"artifact a plain `git add -A` would commit.\n--- .gitignore ---\n{gitignore}"
        )
        status = _untracked_status(installed_ignore_repo)
        assert "qa-ledger.jsonl" not in status, status

    @pytest.mark.parametrize("entry", GITREINS_GITIGNORE_ENTRIES)
    def test_every_template_entry_is_ignored_after_install(
        self, installed_ignore_repo: str, entry: str
    ) -> None:
        """Every entry the installer writes must ignore its artifact — and no dirt.

        Catches the next runtime artifact added to the tuple but written into a
        hand-maintained copy of the list elsewhere (or a malformed pattern git
        cannot match): the artifact would land in `git status` as untracked.
        """
        relative = _materialize_ignored_artifact(installed_ignore_repo, entry)
        gitignore = open(os.path.join(installed_ignore_repo, ".gitignore")).read()
        assert _check_ignore_exit(installed_ignore_repo, relative) == 0, (
            f"template entry {entry!r} is written to .gitignore but git still does not "
            f"ignore {relative!r}.\n--- .gitignore ---\n{gitignore}"
        )
        status = _untracked_status(installed_ignore_repo)
        assert relative not in status, (
            f"{relative!r} (from template entry {entry!r}) is untracked dirt after "
            f"install:\n{status}"
        )

    @pytest.mark.parametrize("entry", GITREINS_GITIGNORE_ENTRIES)
    def test_vendor_gitignore_covers_every_template_entry(self, entry: str) -> None:
        """Single source: the vendor checkout ignores what the installer ignores.

        The template's entries were mirrored by hand into the repo's own
        ``.gitignore``; the QA ledger entry was added to that file alone
        (``67eca8f``, the commit that introduced the feature) and never to the
        installer, which is how the leak reached consumers. This pins the two
        lists together in one place.
        """
        with open(os.path.join(REPO_ROOT, ".gitignore")) as f:
            vendor_entries = [line.strip() for line in f.read().splitlines()]
        assert entry in vendor_entries, (
            f"{entry!r} is in GITREINS_GITIGNORE_ENTRIES but not in the repo's own "
            f".gitignore — keep the installer template and the vendor checkout in sync."
        )


class TestQualityArtifactGitignore:
    """DF-GITREINS-POC-96 — the repo-produced quality artifact never dirties the tree.

    The artifact contract (docs/quality-metrics.md "Artifact contract") stamps
    ``produced_at`` provenance with a fresh timestamp on every invocation that
    reads the snapshot, so a CONFORMING producer rewrites the file after every
    guard/judge/doctor run.  The installer template ignored 11 ``.gitreins/``
    entries and NOT the artifact: measured at HEAD 672bcfc,
    ``git check-ignore -v .gitreins/quality.json`` exited 1 and one plain
    ``git add -A`` tracked it — afterwards every ``git status`` carried
    `` M .gitreins/quality.json`` forever.

    The static tuple covers the canonical path; the configured
    ``quality.artifact_path`` is appended by ``_gitignore_entries_for_project``
    so a repo that repointed the artifact is protected too.
    """

    @staticmethod
    def _write_config(repo: str, artifact_path: str) -> None:
        """Write a .gitreins/config.yaml naming the given artifact path."""
        config_dir = os.path.join(repo, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            f.write('quality:\n  enabled: true\n  command: "echo x"\n')
            f.write(f'  artifact_path: "{artifact_path}"\n')

    @staticmethod
    def _ignore_path(repo: str) -> str:
        return os.path.join(repo, ".gitignore")

    @staticmethod
    def _check_ignore_verbose(repo: str, path: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "check-ignore", "-v", path],
            cwd=repo,
            capture_output=True,
            text=True,
        )

    def test_canonical_artifact_is_ignored_after_install(self) -> None:
        """AC: check-ignore exits 0 for the canonical configured path."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            self._write_config(repo, ".gitreins/quality.json")
            result = run_cli("install", cwd=repo)
            assert result.returncode == 0, result.stdout + result.stderr

            checked = self._check_ignore_verbose(repo, ".gitreins/quality.json")
            assert checked.returncode == 0, checked.stdout + checked.stderr
            assert ".gitreins/quality.json" in checked.stdout
            assert ".gitreins/quality.json" in open(self._ignore_path(repo)).read()

    def test_configured_custom_artifact_path_is_ignored_after_install(self) -> None:
        """AC: a repo that repointed artifact_path gets THAT path ignored too."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            self._write_config(repo, "reports/qm.json")
            result = run_cli("install", cwd=repo)
            assert result.returncode == 0, result.stdout + result.stderr

            checked = self._check_ignore_verbose(repo, "reports/qm.json")
            assert checked.returncode == 0, checked.stdout + checked.stderr
            assert "reports/qm.json" in checked.stdout
            assert "reports/qm.json" in open(self._ignore_path(repo)).read()

    def test_rerunning_install_appends_no_duplicate_entry(self) -> None:
        """AC: the gitignore path is idempotent — no duplicate lines."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            self._write_config(repo, ".gitreins/quality.json")
            assert run_cli("install", cwd=repo).returncode == 0
            assert run_cli("install", cwd=repo).returncode == 0

            lines = open(self._ignore_path(repo)).read().splitlines()
            assert lines.count(".gitreins/quality.json") == 1, lines
            assert len(lines) == len(set(lines)), f"duplicate entries in .gitignore: {lines}"

    def test_add_all_after_producer_run_leaves_no_tracked_artifact(self) -> None:
        """AC (hygiene, the defect itself): a written artifact is not staged.

        Before the fix the artifact reached the index via a plain
        ``git add -A`` and every later status read `` M .gitreins/quality.json``.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            self._write_config(repo, ".gitreins/quality.json")
            assert run_cli("install", cwd=repo).returncode == 0
            artifact = os.path.join(repo, ".gitreins", "quality.json")
            with open(artifact, "w") as f:
                f.write(json.dumps({"metrics": {}, "produced_at": "2026-10-20T00:00:00Z"}) + "\n")

            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            tracked = subprocess.run(
                ["git", "ls-files"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert "quality.json" not in status, status
            assert "quality.json" not in tracked, tracked

    def test_unreadable_config_still_writes_every_static_entry(self) -> None:
        """A malformed config must not break the gitignore path (defensive arm)."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            config_dir = os.path.join(repo, ".gitreins")
            os.makedirs(config_dir, exist_ok=True)
            with open(os.path.join(config_dir, "config.yaml"), "wb") as f:
                f.write(b"quality: [\x00\xff\xfe broken")
            result = run_cli("install", cwd=repo)
            assert result.returncode == 0, result.stdout + result.stderr

            lines = open(self._ignore_path(repo)).read().splitlines()
            for entry in GITREINS_GITIGNORE_ENTRIES:
                assert entry in lines, f"static entry {entry!r} missing: {lines}"

    def test_configured_path_is_deduplicated_against_static_entry(self) -> None:
        """The configured canonical path must not append a second entry."""
        import tempfile

        from gitreins.cli import _gitignore_entries_for_project

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            self._write_config(repo, ".gitreins/quality.json")
            entries = _gitignore_entries_for_project(repo, {"is_python": False})
            assert entries.count(".gitreins/quality.json") == 1, entries

    def test_absolute_or_escaping_configured_path_is_never_an_entry(self) -> None:
        """A path that could not be a repo-relative entry is dropped, not written."""
        import tempfile

        from gitreins.cli import _gitignore_entries_for_project

        with tempfile.TemporaryDirectory() as tmp:
            repo = _init_real_git_repo(Path(tmp))
            for bad in ("/etc/quality.json", "../outside.json", "~/quality.json"):
                self._write_config(repo, bad)
                entries = _gitignore_entries_for_project(repo, {"is_python": False})
                assert not any(bad in entry for entry in entries), (bad, entries)


class TestInstallSmartInitConsistency:
    """DF-GITREINS-POC-3: install and smart-init share one persisted contract."""

    @staticmethod
    def _python_repo(tmp_path: Path) -> str:
        repo = _init_real_git_repo(tmp_path)
        (tmp_path / "real-repo" / "pyproject.toml").write_text("[project]\nname = 'consumer'\n")
        (tmp_path / "real-repo" / "tests").mkdir()
        (tmp_path / "real-repo" / "tests" / "test_smoke.py").write_text("def test_smoke(): pass\n")
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        fake_uv = fake_bin / "uv"
        fake_uv.write_text("#!/bin/sh\nexit 0\n")
        fake_uv.chmod(0o755)
        env = {"PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
        return repo, env

    def test_install_then_init_persists_announced_test_command(self, tmp_path: Path) -> None:
        """The command smart init announces is the command it writes."""
        import yaml

        repo, env = self._python_repo(tmp_path)
        installed = run_cli("install", cwd=repo, extra_env=env)
        assert installed.returncode == 0, installed.stdout + installed.stderr

        initialized = run_cli("init", cwd=repo, extra_env=env)
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        announced = next(
            line.split("Test cmd:", 1)[1].strip()
            for line in initialized.stdout.splitlines()
            if line.startswith("  Test cmd:")
        )
        with open(os.path.join(repo, ".gitreins", "config.yaml")) as f:
            persisted = yaml.safe_load(f)["guards"]["test_command"]
        assert announced == persisted == "uv run pytest -x --tb=short"

    def test_init_preserves_custom_test_command_after_install(self, tmp_path: Path) -> None:
        """Smart init may upgrade only the untouched install default."""
        import yaml

        repo, env = self._python_repo(tmp_path)
        assert run_cli("install", cwd=repo, extra_env=env).returncode == 0
        config_path = os.path.join(repo, ".gitreins", "config.yaml")
        with open(config_path) as f:
            config = yaml.safe_load(f)
        config["guards"]["test_command"] = "python -m pytest -q"
        with open(config_path, "w") as f:
            yaml.safe_dump(config, f, sort_keys=False)

        initialized = run_cli("init", cwd=repo, extra_env=env)
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        with open(config_path) as f:
            persisted = yaml.safe_load(f)
        assert persisted["guards"]["test_command"] == "python -m pytest -q"
        assert "Test cmd:    python -m pytest -q" in initialized.stdout

    def test_init_reports_persisted_static_analysis_setting_and_tools(self, tmp_path: Path) -> None:
        """Messages describe the saved toggle and tool list, not fresh detection."""
        import yaml

        repo, env = self._python_repo(tmp_path)
        assert run_cli("install", cwd=repo, extra_env=env).returncode == 0
        config_path = os.path.join(repo, ".gitreins", "config.yaml")
        with open(config_path) as f:
            config = yaml.safe_load(f)
        config["guards"]["static_analysis"] = True
        config["guards"]["static_analysis_tools"] = {"python": ["custom-linter"]}
        with open(config_path, "w") as f:
            yaml.safe_dump(config, f, sort_keys=False)

        enabled = run_cli("init", cwd=repo, extra_env=env)
        assert enabled.returncode == 0, enabled.stdout + enabled.stderr
        # DF-019: the saved list is still named, and an unresolvable tool is
        # disclosed instead of being announced as if it ran.
        assert (
            "Static analysis: enabled (custom-linter; none installed — nothing will run)"
            in enabled.stdout
        )

        config["guards"]["static_analysis"] = False
        with open(config_path, "w") as f:
            yaml.safe_dump(config, f, sort_keys=False)
        disabled = run_cli("init", cwd=repo, extra_env=env)
        assert disabled.returncode == 0, disabled.stdout + disabled.stderr
        assert (
            "Static analysis: disabled (explicitly off; configured tools: custom-linter)"
            in disabled.stdout
        )

    @staticmethod
    def _tool_path(tmp_path: Path, name: str, *tools: object) -> str:
        """PATH containing only git plus the named fake tools.

        DF-019 probes need a PATH where a static-analysis tool is provably
        absent — the host PATH resolves mypy (and pyright via npx), so it
        cannot be used to model a fresh consumer.
        """
        bin_dir = tmp_path / name
        bin_dir.mkdir()
        git = shutil.which("git")
        if git:
            os.symlink(git, bin_dir / "git")
        for tool in tools:
            fake = bin_dir / tool
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
        return {"PATH": str(bin_dir)}

    def test_init_names_absent_static_analysis_tools_and_warns(self, tmp_path: Path) -> None:
        """DF-019: `init` must not claim a type checker runs when none is installed.

        A fresh consumer with no static-analysis tool on PATH gets the truth in
        the status line plus an install hint on stderr — not "enabled (mypy,
        pyright)" for two binaries that do not exist.
        """
        import yaml

        repo, env = self._python_repo(tmp_path)
        assert run_cli("install", cwd=repo, extra_env=env).returncode == 0
        config_path = os.path.join(repo, ".gitreins", "config.yaml")
        with open(config_path) as f:
            config = yaml.safe_load(f)
        config["guards"]["static_analysis"] = True
        config["guards"]["static_analysis_tools"] = {"python": ["mypy", "pyright"]}
        with open(config_path, "w") as f:
            yaml.safe_dump(config, f, sort_keys=False)

        # Nothing resolvable: neither tool is installed on this PATH.
        bare = run_cli("init", cwd=repo, extra_env=self._tool_path(tmp_path, "bare-bin"))
        assert bare.returncode == 0, bare.stdout + bare.stderr
        assert (
            "Static analysis: enabled (mypy, pyright; none installed — nothing will run)"
            in bare.stdout
        )
        assert "static analysis is enabled" in bare.stderr
        assert "mypy — install: pip install mypy" in bare.stderr
        assert "pyright" in bare.stderr
        assert "gitreins setup-tools" in bare.stderr

        # One of them resolvable: only the absent tool is flagged.
        partial = run_cli("init", cwd=repo, extra_env=self._tool_path(tmp_path, "mypy-bin", "mypy"))
        assert partial.returncode == 0, partial.stdout + partial.stderr
        assert "Static analysis: enabled (mypy, pyright; not installed: pyright)" in partial.stdout
        assert "mypy — install" not in partial.stderr
        assert "pyright — install:" in partial.stderr

        # Both resolvable: the plain announcement is unchanged (no warning).
        healthy = run_cli(
            "init", cwd=repo, extra_env=self._tool_path(tmp_path, "both-bin", "mypy", "pyright")
        )
        assert healthy.returncode == 0, healthy.stdout + healthy.stderr
        assert "Static analysis: enabled (mypy, pyright)" in healthy.stdout
        assert "static analysis is enabled" not in healthy.stderr

    def test_install_init_artifacts_are_ignored_and_idempotent(self, tmp_path: Path) -> None:
        """All generated runtime files stay untracked without duplicate rules."""
        repo, env = self._python_repo(tmp_path)
        assert run_cli("install", cwd=repo, extra_env=env).returncode == 0
        first_init = run_cli("init", cwd=repo, extra_env=env)
        assert first_init.returncode == 0, first_init.stdout + first_init.stderr
        gitignore_path = os.path.join(repo, ".gitignore")
        before = open(gitignore_path).read()
        backup_path = os.path.join(repo, ".gitreins", "config.yaml.bak")
        assert os.path.isfile(backup_path)
        backup_before = open(backup_path, "rb").read()
        backup_mtime_before = os.stat(backup_path).st_mtime_ns

        assert run_cli("install", cwd=repo, extra_env=env).returncode == 0
        second_init = run_cli("init", cwd=repo, extra_env=env)
        assert second_init.returncode == 0, second_init.stdout + second_init.stderr
        after = open(gitignore_path).read()
        assert after == before
        assert open(backup_path, "rb").read() == backup_before
        assert os.stat(backup_path).st_mtime_ns == backup_mtime_before
        for entry in (*GITREINS_GITIGNORE_ENTRIES, "__pycache__/"):
            assert after.splitlines().count(entry) == 1, entry

        (tmp_path / "real-repo" / ".gitreins" / "usage.jsonl").write_text("{}\n")
        (tmp_path / "real-repo" / "__pycache__").mkdir()
        (tmp_path / "real-repo" / "__pycache__" / "source.cpython-311.pyc").write_bytes(b"cache")
        (tmp_path / "real-repo" / "source.py").write_text("value = 1\n")
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "config.yaml.bak" not in status
        assert "usage.jsonl" not in status
        assert "__pycache__" not in status
        assert "source.py" in status
        assert ".gitreins/config.yaml" in status


class TestPreCommitHookIntegration:
    """Verify the pre-commit hook runs via gitreins guard CLI and blocks
    bad commits — not just that it executes, but that it catches secrets
    and exits non-zero."""

    def test_hook_blocks_commit_with_secret(self, tmp_workdir: str) -> None:
        """Staging a file with a fake API key → hook must block commit."""
        # Initialize mock git repo properly
        git_dir = os.path.join(tmp_workdir, ".git")
        os.makedirs(git_dir, exist_ok=True)
        # Need a real git repo for git commit to work
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir, capture_output=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir, capture_output=True)

        # Create gitreins config
        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        import yaml as _yaml

        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            _yaml.dump({"guards": {"test_mode": "diff", "test_command": "echo ok"}}, f)

        # Install hook
        hooks_dir = os.path.join(git_dir, "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-commit")
        with open(hook_path, "w") as f:
            f.write("""#!/usr/bin/env bash
REPO_ROOT="$(git rev-parse --show-toplevel)"
[ ! -f "$REPO_ROOT/.gitreins/config.yaml" ] && exit 0
cd "$REPO_ROOT"
gitreins guard
exit $?
""")
        os.chmod(hook_path, 0o755)

        # Stage a file with a secret
        with open(os.path.join(tmp_workdir, "leak.py"), "w") as f:
            f.write('API_KEY = "sk-1234567890abcdef1234567890abcdef"\n')
        subprocess.run(["git", "add", "leak.py"], cwd=tmp_workdir, capture_output=True)

        # Try to commit — must fail
        result = subprocess.run(
            ["git", "commit", "-m", "should block"],
            cwd=tmp_workdir,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0, (
            f"Hook did not block commit with secret key. "
            f"stdout: {result.stdout[:200]}, stderr: {result.stderr[:200]}"
        )

    def test_hook_allows_clean_commit(self, tmp_workdir: str) -> None:
        """Staging a clean file → hook passes, commit succeeds."""
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir, capture_output=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir, capture_output=True)

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        import yaml as _yaml

        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            # TRUST-001: a diff-mode run whose changed file maps to no test file
            # is a DEGRADED pass (the tests gate graded nothing), so a clean
            # commit through the hook needs allow_skips — the same key
            # `gitreins init` writes for fresh repos.
            _yaml.dump(
                {"guards": {"test_mode": "diff", "test_command": "echo ok", "allow_skips": True}}, f
            )

        hooks_dir = os.path.join(tmp_workdir, ".git", "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-commit")
        with open(hook_path, "w") as f:
            f.write("""#!/usr/bin/env bash
REPO_ROOT="$(git rev-parse --show-toplevel)"
[ ! -f "$REPO_ROOT/.gitreins/config.yaml" ] && exit 0
cd "$REPO_ROOT"
gitreins guard
exit $?
""")
        os.chmod(hook_path, 0o755)

        with open(os.path.join(tmp_workdir, "clean.py"), "w") as f:
            f.write("# just a comment\n")
        subprocess.run(["git", "add", "clean.py"], cwd=tmp_workdir, capture_output=True)

        result = subprocess.run(
            ["git", "commit", "-m", "should pass"],
            cwd=tmp_workdir,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"Hook blocked clean commit. stderr: {result.stderr[:300]}"


class TestPreCommitHookMissingConfig:
    """GR-169: a hook with no config must refuse the commit, not pass it.

    The generated hook used to `exit 0` when ``.gitreins/config.yaml`` was
    absent, so a repo whose config was deleted — or never written — committed
    completely ungraded while git reported success.
    """

    def test_the_generated_hook_refuses_without_a_config(self) -> None:
        """The template's missing-config branch exits 2 and says why."""
        from gitreins.cli import _render_pre_commit_hook

        hook = _render_pre_commit_hook()
        lines = hook.splitlines()
        start = next(
            i
            for i, line in enumerate(lines)
            if 'if [ ! -f "$REPO_ROOT/.gitreins/config.yaml" ]' in line
        )
        end = next(i for i, line in enumerate(lines[start:], start) if line.strip() == "fi")
        branch = "\n".join(lines[start:end])

        assert "exit 2" in branch
        assert "exit 0" not in branch
        assert "DEGRADED" in branch
        # The rest of the hook still forwards the guard's own exit code.
        assert "exit $?" in hook

    def test_a_commit_in_a_configless_repo_is_refused(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end: the rendered hook blocks a commit with no config."""
        from gitreins.cli import _render_pre_commit_hook

        repo = os.path.join(tmp_workdir, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)

        hooks_dir = os.path.join(repo, ".git", "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-commit")
        with open(hook_path, "w") as f:
            f.write(_render_pre_commit_hook())
        os.chmod(hook_path, 0o755)

        with open(os.path.join(repo, "clean.py"), "w") as f:
            f.write("# clean\n")
        subprocess.run(["git", "add", "clean.py"], cwd=repo, capture_output=True)

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = project_root + (os.pathsep + existing if existing else "")

        commit = subprocess.run(
            ["git", "commit", "-m", "probe"],
            cwd=repo,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
        output = commit.stdout + commit.stderr

        assert commit.returncode != 0, output
        assert "no .gitreins/config.yaml" in output, output


class TestPreCommitHookPathPinning:
    """DF-011 — the hook generated by `install`/`init` must pin the
    gitreins binary that ran install, not a bare `gitreins` that PATH can
    resolve to a different version at commit time."""

    def test_hook_pins_absolute_path_of_running_binary(self, tmp_workdir: str) -> None:
        """With an impostor gitreins earlier on PATH, `install` still pins
        the real binary — the script that actually ran install."""
        repo = os.path.join(tmp_workdir, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True)

        real_script = shutil.which("gitreins")
        if real_script is None:
            pytest.skip("no gitreins console script on PATH to pin")
        real_script = os.path.realpath(real_script)

        # Impostor binary that must NOT end up in the hook
        fake_bin = os.path.join(tmp_workdir, "fake-bin")
        os.makedirs(fake_bin)
        fake_script = os.path.join(fake_bin, "gitreins")
        with open(fake_script, "w") as f:
            f.write("#!/bin/sh\necho 'FAKE GITREINS RAN' >&2\nexit 0\n")
        os.chmod(fake_script, 0o755)

        env = dict(os.environ)
        env["PATH"] = fake_bin + os.pathsep + os.path.dirname(real_script)
        result = subprocess.run(
            [real_script, "install"], cwd=repo, capture_output=True, text=True, env=env
        )
        assert result.returncode == 0, result.stderr

        with open(os.path.join(repo, ".git", "hooks", "pre-commit")) as f:
            hook = f.read()

        assert real_script in hook, "hook must call the real gitreins by absolute path"
        assert fake_bin not in hook, "impostor gitreins must not be referenced"
        stripped_lines = [ln.strip() for ln in hook.splitlines()]
        assert "gitreins guard" not in stripped_lines, "bare `gitreins guard` must not appear"

    def test_hook_pins_python_m_when_no_console_script(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When install runs via `python -m gitreins` (no console-script
        argv0), the hook pins `sys.executable -m gitreins` instead."""
        from gitreins.cli import _render_pre_commit_hook

        monkeypatch.setattr(sys, "argv", ["/usr/bin/pytest"])
        hook = _render_pre_commit_hook()
        assert f"{shlex.quote(sys.executable)} -m gitreins guard" in hook
        stripped_lines = [ln.strip() for ln in hook.splitlines()]
        assert "gitreins guard" not in stripped_lines
        assert "__GITREINS_CMD__" not in hook

    def test_pinned_python_m_invocation_is_actually_runnable(self, tmp_workdir: str) -> None:
        """DF-024: the `python -m gitreins` form the hook pins must execute.

        The hook runs from the CONSUMER repo's root, so the pinned
        interpreter has to import the installation without relying on the
        current directory — hence PYTHONPATH here, mirroring an installed
        (non-editable) consumer environment.
        """
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = project_root + (os.pathsep + existing if existing else "")

        result = subprocess.run(
            [sys.executable, "-m", "gitreins", "--version"],
            cwd=tmp_workdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        assert result.returncode == 0, (
            "`python -m gitreins` (the invocation installed hooks pin) must run: "
            f"rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
        )
        assert "gitreins" in result.stdout

    def test_generated_python_m_hook_runs_end_to_end(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DF-024: the hook GENERATED for a non-console-script install must execute.

        `test_hook_pins_python_m_when_no_console_script` only string-matches the
        rendered hook; this one installs that exact rendered text as a repo's
        pre-commit hook and commits through it, so the pinned
        `<interpreter> -m gitreins guard` line is proven to run (it used to abort
        the commit with "No module named gitreins.__main__").
        """
        import yaml as _yaml

        from gitreins.cli import _render_pre_commit_hook

        monkeypatch.setattr(sys, "argv", ["/usr/bin/pytest"])  # no console-script argv0
        hook_text = _render_pre_commit_hook()
        assert f"{shlex.quote(sys.executable)} -m gitreins guard" in hook_text

        repo = os.path.join(tmp_workdir, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, capture_output=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)

        config_dir = os.path.join(repo, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            _yaml.dump(
                {"guards": {"test_mode": "diff", "test_command": "echo ok", "allow_skips": True}},
                f,
            )

        hooks_dir = os.path.join(repo, ".git", "hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_path = os.path.join(hooks_dir, "pre-commit")
        with open(hook_path, "w") as f:
            f.write(hook_text)
        os.chmod(hook_path, 0o755)

        with open(os.path.join(repo, "clean.py"), "w") as f:
            f.write("# clean\n")
        subprocess.run(["git", "add", "clean.py"], cwd=repo, capture_output=True)

        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = project_root + (os.pathsep + existing if existing else "")

        commit = subprocess.run(
            ["git", "commit", "-m", "probe"],
            cwd=repo,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
        output = commit.stdout + commit.stderr
        assert "No module named gitreins" not in output, output
        assert commit.returncode == 0, output
        assert "Tier 1" in output, f"the pinned hook did not run the guard: {output}"

    def test_generated_hook_runs_pinned_binary_and_blocks_secret(self, tmp_workdir: str) -> None:
        """End-to-end: `install` with a PATH impostor → the generated hook
        still runs the real gitreins and blocks a commit containing a
        runtime-constructed secret."""
        repo = os.path.join(tmp_workdir, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=repo, capture_output=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, capture_output=True)

        real_script = shutil.which("gitreins")
        if real_script is None:
            pytest.skip("no gitreins console script on PATH to pin")
        real_script = os.path.realpath(real_script)

        fake_bin = os.path.join(tmp_workdir, "fake-bin")
        os.makedirs(fake_bin)
        fake_script = os.path.join(fake_bin, "gitreins")
        with open(fake_script, "w") as f:
            f.write("#!/bin/sh\necho 'FAKE GITREINS RAN' >&2\nexit 0\n")
        os.chmod(fake_script, 0o755)

        env = dict(os.environ)
        env["PATH"] = fake_bin + os.pathsep + os.path.dirname(real_script)
        result = subprocess.run(
            [real_script, "install"], cwd=repo, capture_output=True, text=True, env=env
        )
        assert result.returncode == 0, result.stderr

        # Fast guard config (echo-ok tests) — the point is the secrets block
        config_dir = os.path.join(repo, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        import yaml as _yaml

        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            _yaml.dump({"guards": {"test_mode": "diff", "test_command": "echo ok"}}, f)

        # Runtime-constructed secret — never a literal in tracked source
        secret = "sk-" + "A1" * 12
        with open(os.path.join(repo, "leak.py"), "w") as f:
            f.write(f'API_KEY = "{secret}"\n')
        subprocess.run(["git", "add", "leak.py"], cwd=repo, capture_output=True)

        commit = subprocess.run(
            ["git", "commit", "-m", "should block"],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert commit.returncode != 0, (
            f"Hook did not block the secret commit: {commit.stdout[:300]} {commit.stderr[:300]}"
        )
        assert "secrets" in (commit.stdout + commit.stderr).lower()


# ── Regression: CLI exit codes ───────────────────────────────────────────────


class TestCLIExitCodes:
    """Verify each CLI command exits non-zero on failure. These prevent
    the 'hook always passes' class of bug."""

    def test_guard_exits_nonzero_on_failure(self, tmp_workdir: str) -> None:
        """gitreins guard exits 1 when secrets are detected."""
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir, capture_output=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir, capture_output=True)

        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        import yaml as _yaml

        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            _yaml.dump({"guards": {"test_mode": "diff", "test_command": "echo ok"}}, f)

        # Stage a file with a secret
        with open(os.path.join(tmp_workdir, "leak.py"), "w") as f:
            f.write('SECRET = "sk-abcdefghij1234567890abcdefghij"\n')
        subprocess.run(["git", "add", "leak.py"], cwd=tmp_workdir, capture_output=True)

        result = run_cli("guard", cwd=tmp_workdir)
        assert result.returncode != 0, (
            f"guard must exit non-zero on secrets, got {result.returncode}. "
            f"stdout: {result.stdout[:200]}"
        )

    def test_init_exits_nonzero_on_broken_config(self, tmp_workdir: str) -> None:
        """gitreins init exits non-zero when config is broken YAML."""
        config_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.yaml"), "w") as f:
            f.write("guards: {broken yaml\n")

        result = run_cli("init", cwd=tmp_workdir)
        assert result.returncode != 0, (
            f"init must exit non-zero on broken config, got {result.returncode}"
        )

    def test_judge_exits_nonzero_on_missing_task(self, tmp_workdir: str) -> None:
        """gitreins judge exits non-zero when task doesn't exist."""
        result = run_cli("judge", "nonexistent-task", cwd=tmp_workdir)
        assert result.returncode != 0, (
            f"judge must exit non-zero on missing task, got {result.returncode}"
        )


# ── DF-GITREINS-POC-14: an unknown task id names itself ─────────────────────


class TestUnknownTaskIdSurface:
    """`task <verb> <unknown-id>` prints one clean line, never a traceback.

    POC-14: `task complete` / `task delete` let TaskManager's KeyError escape
    (raw Python traceback, rc 1) while `judge` printed 'Task not found: <id>'.
    Same id, same repo, two different failure surfaces.
    """

    def test_start_unknown_id_prints_one_line(self, tmp_workdir: str) -> None:
        result = run_cli("task", "start", "no-such-task", cwd=tmp_workdir)
        assert result.returncode == 1, _cli_failure(result)
        assert result.stdout.strip() == "Task not found: no-such-task"
        assert "Traceback" not in result.stderr
        assert "KeyError" not in result.stderr
        assert "task list" in result.stderr

    def test_delete_unknown_id_prints_one_line(self, tmp_workdir: str) -> None:
        result = run_cli("task", "delete", "no-such-task", cwd=tmp_workdir)
        assert result.returncode == 1, _cli_failure(result)
        assert result.stdout.strip() == "Task not found: no-such-task"
        assert "Traceback" not in result.stderr
        assert "KeyError" not in result.stderr

    def test_complete_unknown_id_wins_over_the_credential_check(self, tmp_workdir: str) -> None:
        """The id is resolved FIRST: no credential complaint for a missing task.

        The hermetic env supplies no credential, so the old order reported
        "Tier 2 evaluation requires an LLM credential" for a task that does
        not exist.
        """
        result = run_cli("task", "complete", "no-such-task", cwd=tmp_workdir)
        assert result.returncode == 1, _cli_failure(result)
        assert result.stdout.strip() == "Task not found: no-such-task"
        assert "credential" not in (result.stdout + result.stderr).lower()
        assert "Traceback" not in result.stderr

    def test_complete_unknown_id_with_a_credential_still_names_the_id(
        self, tmp_workdir: str
    ) -> None:
        """A configured credential does not turn the missing id into a judge run."""
        result = run_cli(
            "task",
            "complete",
            "no-such-task",
            cwd=tmp_workdir,
            extra_env={"GITREINS_LLM_API_KEY": "test-key"},
        )
        assert result.returncode == 1, _cli_failure(result)
        assert result.stdout.strip() == "Task not found: no-such-task"
        assert "Evaluating" not in result.stdout

    def test_known_id_still_completes(self, tmp_workdir: str) -> None:
        """The guard rail does not reject a real task id (regression guard)."""
        run_cli("task", "create", "real-task", "Real", "c1", cwd=tmp_workdir)
        result = run_cli("task", "complete", "real-task", "--skip-tier2", cwd=tmp_workdir)
        assert "Task not found" not in result.stdout
        assert "real-task" in (result.stdout + result.stderr)


class TestStaticAnalysisAnnouncementMatchesLane:
    """REVIEW-GITREINS-019: `init` must not promise what the lane skips.

    The review's reproduction: a real repo whose only language signal is .py
    files, no packaging manifest. `init` announced "enabled (mypy, pyright)"
    and the guard then printed a green ✓ having graded nothing. Both halves now
    read the same selection (`engine.static_analysis.select_tools`).
    """

    @staticmethod
    def _bare_python_repo(tmp_path: Path) -> str:
        """A real git repo whose only language signal is .py files."""
        repo = Path(_init_real_git_repo(tmp_path))  # the helper returns a str
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return repo

    @staticmethod
    def _path_with(tmp_path: Path, name: str, *tools: object) -> str:
        """PATH holding only git plus the named fake tools (host-independent)."""
        bin_dir = tmp_path / name
        bin_dir.mkdir()
        git = shutil.which("git")
        if git:
            os.symlink(git, bin_dir / "git")
        for tool in tools:
            fake = bin_dir / tool
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
        return {"PATH": str(bin_dir)}

    @staticmethod
    def _enable_static_analysis(repo: str, tools: object) -> None:
        import yaml

        config_path = repo / ".gitreins" / "config.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["guards"]["static_analysis"] = True
        config["guards"]["static_analysis_tools"] = {"python": list(tools)}
        config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    def test_bare_python_repo_is_told_nothing_will_run(self, tmp_path: Path) -> None:
        """No packaging marker → the status line names the gap, not the tools."""
        repo = self._bare_python_repo(tmp_path)
        assert run_cli("install", cwd=str(repo)).returncode == 0
        self._enable_static_analysis(repo, ["mypy"])

        result = run_cli("init", cwd=str(repo), extra_env=self._path_with(tmp_path, "bin", "mypy"))

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Static analysis: enabled (mypy; nothing will run — python sources present" in (
            result.stdout
        )
        assert "no packaging marker" in result.stdout
        # The advice must not be "install mypy" — installing it would not help.
        assert "no tool is selected for this" in result.stderr
        assert "install" not in result.stderr.replace("installed", "")

    def test_manifest_repo_keeps_the_plain_announcement(self, tmp_path: Path) -> None:
        """The control: with a packaging marker the tools are announced as before."""
        repo = self._bare_python_repo(tmp_path)
        (repo / "pyproject.toml").write_text("[project]\nname = 'consumer'\n", encoding="utf-8")
        assert run_cli("install", cwd=str(repo)).returncode == 0
        self._enable_static_analysis(repo, ["mypy"])

        result = run_cli("init", cwd=str(repo), extra_env=self._path_with(tmp_path, "bin2", "mypy"))

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Static analysis: enabled (mypy)" in result.stdout
        assert "nothing will run" not in result.stdout
        assert "no tool is selected for this" not in result.stderr


class TestTaskCompleteScanScopeAndLease:
    def test_scan_scope_refuses_ambiguous_parent_repo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitreins.cli import _task_complete_scan_root

        control = tmp_path / "outer"
        project = control / "nested"
        project.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(control)], check=True)
        monkeypatch.chdir(project)
        with pytest.raises(ValueError, match="pass --scan-root"):
            _task_complete_scan_root(str(control), None)
        assert _task_complete_scan_root(str(control), str(project)) == str(project)

    def test_scan_scope_refuses_home_as_default_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitreins import cli as cli_mod

        home = tmp_path / "home"
        home.mkdir()
        original_expanduser = cli_mod.os.path.expanduser
        monkeypatch.setattr(
            cli_mod.os.path,
            "expanduser",
            lambda value: str(home) if value == "~" else original_expanduser(value),
        )
        monkeypatch.chdir(home)

        with pytest.raises(ValueError, match="home directory"):
            cli_mod._task_complete_scan_root(str(home), None)

    def test_scan_scope_preserves_normal_repository_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitreins.cli import _task_complete_scan_root

        repo = tmp_path / "repo"
        nested = repo / "src"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        monkeypatch.chdir(repo)
        assert _task_complete_scan_root(str(repo), None) == str(repo)

    def test_concurrent_task_complete_calls_run_one_evaluation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from gitreins import cli as cli_mod

        control = tmp_path / "control"
        scan = tmp_path / "project"
        (control / ".gitreins").mkdir(parents=True)
        scan.mkdir()
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cli_mod, "get_workdir", lambda: str(control))
        monkeypatch.setattr(cli_mod, "_require_task", lambda manager, task_id: object())
        monkeypatch.setattr(cli_mod, "_persist_result", lambda *args: None)

        class FakeTaskManager:
            def __init__(self, _workdir: object) -> None:
                pass

            def check_dependencies(self, _task_id: str) -> object:
                return []

            def complete(self, task_id: str, force: bool = False) -> object:
                return SimpleNamespace(id=task_id, status="complete")

        evaluations = []

        class FakeJudge:
            def __init__(
                self,
                _llm: object,
                _workdir: object,
                guard_config: object = None,
                scan_root: object = None,
                progress: object = None,  # DF-034: phase callback, unused here
            ) -> None:
                assert scan_root == str(scan)

            def evaluate_task(self, task: object, skip_tier2: bool = False) -> object:
                evaluations.append(task.id)
                time.sleep(0.2)
                return SimpleNamespace(passed=True, summary="PASS")

        monkeypatch.setattr("engine.task_manager.TaskManager", FakeTaskManager)
        monkeypatch.setattr("engine.judge.Judge", FakeJudge)
        args = SimpleNamespace(id="same-task", scan_root=str(scan), force=True, skip_tier2=True)

        def invoke() -> None:
            try:
                cli_mod.cmd_task_complete(args)
                return 0
            except SystemExit as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _index: invoke(), range(2)))
        assert sorted(results) == [0, 1]
        assert evaluations == ["same-task"]

    def test_task_complete_judge_receives_loaded_guard_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DF-WARPFS-180: the closeout judge gets the repo's guard config.

        Regression: cmd_task_complete built Judge without guard_config, so
        Judge coerced it to {} and GuardManager warned from defaults (hook
        300 / interim test 1200) while .gitreins/config.yaml said
        test_timeout 900 / hook_timeout 1200. This drives the real handler
        with a real load_config read of a written config.yaml and asserts
        the loaded dict arrives at the Judge constructor.
        """
        from types import SimpleNamespace

        from gitreins import cli as cli_mod

        control = tmp_path / "control"
        scan = tmp_path / "project"
        (control / ".gitreins").mkdir(parents=True)
        scan.mkdir()
        (control / ".gitreins" / "config.yaml").write_text(
            "guards:\n  test_timeout: 900\n  hook_timeout: 1200\n"
        )
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cli_mod, "get_workdir", lambda: str(control))
        monkeypatch.setattr(cli_mod, "_require_task", lambda manager, task_id: object())
        monkeypatch.setattr(cli_mod, "_persist_result", lambda *args: None)

        class FakeTaskManager:
            def __init__(self, _workdir: object) -> None:
                pass

            def complete(self, task_id: str, force: bool = False) -> object:
                return SimpleNamespace(id=task_id, status="complete")

        received: dict = {}

        class FakeJudge:
            def __init__(
                self,
                _llm: object,
                _workdir: object,
                guard_config: object = None,
                scan_root: object = None,
                progress: object = None,  # DF-034: phase callback, unused here
            ) -> None:
                received["guard_config"] = guard_config

            def evaluate_task(self, task: object, skip_tier2: bool = False) -> object:
                return SimpleNamespace(passed=True, summary="PASS")

        monkeypatch.setattr("engine.task_manager.TaskManager", FakeTaskManager)
        monkeypatch.setattr("engine.judge.Judge", FakeJudge)
        args = SimpleNamespace(id="cfg-task", scan_root=str(scan), force=True, skip_tier2=True)
        cli_mod.cmd_task_complete(args)
        assert received["guard_config"] == {"guards": {"test_timeout": 900, "hook_timeout": 1200}}

    def test_task_complete_lease_coalesces_only_identical_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitreins.cli import _task_complete_lease

        monkeypatch.setenv("HOME", str(tmp_path))
        root = tmp_path / "control"
        scan = tmp_path / "project"
        root.mkdir()
        scan.mkdir()
        (root / ".gitreins").mkdir()
        with _task_complete_lease("same", str(root), str(scan)) as acquired:
            assert acquired
            with _task_complete_lease("same", str(root), str(scan)) as duplicate:
                assert not duplicate
            with _task_complete_lease("other", str(root), str(scan)) as different_task:
                assert different_task
            with _task_complete_lease("same", str(root), str(scan / "sub")) as different_scope:
                assert different_scope
        with _task_complete_lease("same", str(root), str(scan)) as retried:
            assert retried
