"""
Unit tests for engine/evaluator.py — agentic LLM loop with tools and dedup.
axiom:trace work_item=GR-001 spec=specs/03-Agentic-Evaluator.md plan=.memory-bank/work-items/GR-001/plan.yaml
"""

import json
import os
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from engine import command_hygiene
from engine.evaluator import (
    DEFAULT_COMMAND_TIMEOUT,
    AgenticEvaluator,
    Verdict,
    VerdictItem,
    _is_transport_failure,
)
from engine.llm import LLMResponse, ToolCall
from engine.llm import LLMClient


# ── Phase 1-4-1: AgenticEvaluator tools, dedup, verdict parsing ──────────────


def test_run_command_error_without_exit_code_has_explicit_sentinel(
    evaluator: AgenticEvaluator,
) -> None:
    with patch.object(command_hygiene, "run_bounded", return_value={"error": "spawn failed"}):
        result = evaluator._tool_run_command("printf test")
    assert result == {"cmd": "printf test", "error": "spawn failed", "exit_code": -1}


class TestReadFile:
    """Test _tool_read_file — path safety, error handling — step-1-4-1-1."""

    def test_read_existing_file(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """read_file of existing file returns content."""
        path = os.path.join(tmp_workdir, "hello.txt")
        with open(path, "w") as f:
            f.write("hello world\n")
        result = evaluator._tool_read_file("hello.txt")
        assert "content" in result
        assert result["path"] == "hello.txt"
        assert result["total_lines"] == 1

    def test_read_nonexistent_file(self, evaluator: AgenticEvaluator) -> None:
        """read_file of nonexistent file returns error: File not found."""
        result = evaluator._tool_read_file("nonexistent.txt")
        assert "error" in result
        assert "File not found" in result["error"]

    def test_read_path_traversal_outside_workdir(self, evaluator: AgenticEvaluator) -> None:
        """read_file with path containing '../' outside workdir returns error."""
        result = evaluator._tool_read_file("../etc/passwd")
        assert "error" in result
        assert "Path outside working tree" in result["error"]

    def test_read_directory_returns_error(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """read_file of a directory returns error: Path is a directory."""
        subdir = os.path.join(tmp_workdir, "subdir")
        os.makedirs(subdir)
        result = evaluator._tool_read_file("subdir")
        assert "error" in result
        assert "Path is a directory" in result["error"]

    def test_read_file_with_offset(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """read_file with offset reads from given line."""
        path = os.path.join(tmp_workdir, "multiline.txt")
        with open(path, "w") as f:
            f.write("line1\nline2\nline3\nline4\n")
        result = evaluator._tool_read_file("multiline.txt", offset=2, limit=2)
        assert result["total_lines"] == 4
        content = result["content"]
        assert "line2" in content
        assert "line3" in content
        # line1 should not be present
        assert "line1" not in content

    def test_read_file_offset_exceeds_length(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """read_file with offset exceeding file length returns error."""
        path = os.path.join(tmp_workdir, "short.txt")
        with open(path, "w") as f:
            f.write("one\n")
        result = evaluator._tool_read_file("short.txt", offset=10)
        assert "error" in result

    def test_read_file_byte_mode(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """Byte mode reads raw bytes from the file."""
        path = os.path.join(tmp_workdir, "data.txt")
        with open(path, "wb") as f:
            f.write(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        result = evaluator._tool_read_file("data.txt", mode="bytes", byte_offset=5, byte_limit=5)
        assert result["mode"] == "bytes"
        assert result["shown_bytes"] == 5
        assert result["byte_offset_start"] == 5
        assert result["content"] == "FGHIJ"
        assert result["total_bytes"] == 26
        assert result["has_more"] is True

    def test_read_file_byte_mode_full_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Byte mode without byte_limit reads to end of file."""
        path = os.path.join(tmp_workdir, "data.txt")
        with open(path, "wb") as f:
            f.write(b"HELLO WORLD")
        result = evaluator._tool_read_file("data.txt", mode="bytes")
        assert result["mode"] == "bytes"
        assert result["shown_bytes"] == 11
        assert result["content"] == "HELLO WORLD"
        assert result["total_bytes"] == 11
        assert result["has_more"] is False

    def test_read_file_byte_offset_exceeds_size(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Byte offset exceeding file size returns error."""
        path = os.path.join(tmp_workdir, "small.txt")
        with open(path, "wb") as f:
            f.write(b"xy")
        result = evaluator._tool_read_file("small.txt", mode="bytes", byte_offset=100)
        assert "error" in result
        assert "exceeds file size" in result["error"]
        assert result["total_bytes"] == 2

    def test_read_file_default_mode_is_lines(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Default mode is 'lines' — offset/limit still work as before."""
        path = os.path.join(tmp_workdir, "lines.txt")
        with open(path, "w") as f:
            f.write("line1\nline2\nline3\nline4\nline5\n")
        result = evaluator._tool_read_file("lines.txt", offset=2, limit=2)
        assert result["mode"] == "lines"
        assert result["content"] == "line2\nline3\n"
        assert result["total_lines"] == 5
        assert result["shown_lines"] == 2

    def test_read_file_byte_mode_binary_escaping(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Byte mode with binary content uses replacement chars, doesn't crash."""
        path = os.path.join(tmp_workdir, "binary.bin")
        with open(path, "wb") as f:
            f.write(bytes(range(256)))
        result = evaluator._tool_read_file("binary.bin", mode="bytes", byte_offset=0, byte_limit=10)
        assert result["mode"] == "bytes"
        assert result["shown_bytes"] == 10
        assert result["total_bytes"] == 256
        # Content decodes with replacement chars for non-UTF-8 bytes
        assert "content" in result


class TestRunCommand:
    """Test _tool_run_command — execution, output, timeout — step-1-4-1-2."""

    def test_run_echo_hello(self, evaluator: AgenticEvaluator) -> None:
        """run_command('echo hello') → exit_code=0, output contains 'hello'."""
        result = evaluator._tool_run_command("echo hello")
        assert result["exit_code"] == 0
        assert "hello" in result["output"]
        assert result["cmd"] == "echo hello"

    def test_run_false_command(self, evaluator: AgenticEvaluator) -> None:
        """run_command('false') → exit_code=1, output captured."""
        result = evaluator._tool_run_command("false")
        assert result["exit_code"] == 1

    def test_run_command_timeout(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """run_command with short timeout → timeout error in <5s."""
        fast_eval = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, command_timeout=2)
        result = fast_eval._tool_run_command("sleep 5")
        assert "error" in result
        assert "timed out" in result["error"]

    def test_output_truncated_at_4000(self, evaluator: AgenticEvaluator) -> None:
        """Output is bounded at 4000 chars and the truncation is REPORTED.

        QA-GITREINS-POC-11: the marker moved from the old head-only suffix
        (``"... [truncated, exit_code=N]"``) to the shared head+tail bounder's
        ``… [N chars omitted — M line(s)] …`` (``engine.evidence_bounds``), the
        same bound every other evidence surface applies. The two properties the
        old assertions pinned are kept — the cap holds AND the bound announces
        itself — and the tail, which the head-only slice dropped, is now pinned
        too (the judge reads this output, so a summary written last must
        survive).
        """
        # > 4000 chars of output, with a marker as the LAST line.
        result = evaluator._tool_run_command("python3 -c 'print(\"x\" * 5000)' ; echo TAIL-KEEPME")
        output = result["output"]
        assert len(output) <= 4100  # the 4000-char cap + its omission marker
        assert "chars omitted" in output, output[:200]
        assert "TAIL-KEEPME" in output, "the tail of the output must survive the bound"


class TestResolveCommandTimeout:
    """DF-INTCI-027: the run_command bound resolves explicit arg > config > default.

    Previously the 30 s bound was hardcoded per-constructor argument, so a repo
    whose gate suite needs longer could not raise it without a code change and
    every slow tier-2 judge tool call was group-killed at 30 s. The bound now
    resolves: explicit ``command_timeout`` arg, then ``evaluator.command_timeout``
    from .gitreins/config.yaml, then the 30 s fleet default. Invalid config
    values warn and fall back — they never crash the evaluator.
    """

    def test_explicit_arg_wins(self, llm_client: LLMClient, tmp_workdir: str) -> None:
        """An explicit command_timeout argument overrides config and default."""
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, command_timeout=7)
        assert ev.command_timeout == 7.0

    def test_config_value_used(self, llm_client: LLMClient, tmp_workdir: str) -> None:
        """evaluator.command_timeout in .gitreins/config.yaml is honored."""
        os.makedirs(os.path.join(tmp_workdir, ".gitreins"), exist_ok=True)
        with open(os.path.join(tmp_workdir, ".gitreins", "config.yaml"), "w") as f:
            f.write("evaluator:\n  command_timeout: 120\n")
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, config_root=tmp_workdir)
        assert ev.command_timeout == 120.0

    def test_default_without_config(self, llm_client: LLMClient, tmp_workdir: str) -> None:
        """No explicit arg and no config key → the 30 s fleet default."""
        os.makedirs(tmp_workdir, exist_ok=True)
        ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, config_root=tmp_workdir)
        assert ev.command_timeout == DEFAULT_COMMAND_TIMEOUT

    def test_invalid_string_falls_back(
        self, llm_client: LLMClient, tmp_workdir: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A non-numeric config value warns and falls back to the default."""
        os.makedirs(os.path.join(tmp_workdir, ".gitreins"), exist_ok=True)
        with open(os.path.join(tmp_workdir, ".gitreins", "config.yaml"), "w") as f:
            f.write("evaluator:\n  command_timeout: forever\n")
        with caplog.at_level("WARNING"):
            ev = AgenticEvaluator(
                llm_client, tmp_workdir, max_iterations=5, config_root=tmp_workdir
            )
        assert ev.command_timeout == DEFAULT_COMMAND_TIMEOUT
        assert "not a number of seconds" in caplog.text

    def test_nonpositive_falls_back(
        self, llm_client: LLMClient, tmp_workdir: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A zero/negative config value warns and falls back to the default."""
        os.makedirs(os.path.join(tmp_workdir, ".gitreins"), exist_ok=True)
        with open(os.path.join(tmp_workdir, ".gitreins", "config.yaml"), "w") as f:
            f.write("evaluator:\n  command_timeout: 0\n")
        with caplog.at_level("WARNING"):
            ev = AgenticEvaluator(
                llm_client, tmp_workdir, max_iterations=5, config_root=tmp_workdir
            )
        assert ev.command_timeout == DEFAULT_COMMAND_TIMEOUT
        assert "must be positive" in caplog.text

    def test_bool_rejected(self, llm_client: LLMClient, tmp_workdir: str) -> None:
        """A bool explicit arg raises TypeError — bools are not seconds."""
        with pytest.raises(TypeError):
            AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, command_timeout=True)

    @pytest.mark.parametrize("bad", [0, -5])
    def test_nonpositive_explicit_arg_falls_back(
        self, llm_client: LLMClient, tmp_workdir: str, caplog: pytest.LogCaptureFixture, bad: int
    ) -> None:
        """A zero/negative explicit arg warns and falls back, like the config path (GR-243)."""
        with caplog.at_level("WARNING"):
            ev = AgenticEvaluator(llm_client, tmp_workdir, max_iterations=5, command_timeout=bad)
        assert ev.command_timeout == DEFAULT_COMMAND_TIMEOUT
        assert "must be positive" in caplog.text


class TestLastCommandPgidReap:
    """DF-CRIER-258: the evaluator remembers the last run_command's process
    group and evaluate() reaps it on the way out — belt-and-braces for the
    DF-CRIER-254 shape, where a judge hit its time cap while its spawned
    evidence command kept running for 33+ minutes.

    run_bounded already reaps the group on every return; the finally in
    evaluate() exists for terminations that land between or after tool
    calls. kill_group is a validated no-op on a dead group, so on the
    happy path the reap costs one /proc scan.
    """

    def test_run_command_records_pgid(self, evaluator: AgenticEvaluator) -> None:
        """A successful run_command stores the group leader's pid."""
        result = evaluator._tool_run_command("echo hello")
        assert result["exit_code"] == 0
        assert isinstance(evaluator._last_command_pgid, int)
        assert not isinstance(evaluator._last_command_pgid, bool)
        assert evaluator._last_command_pgid > 1

    def test_refused_command_records_no_pgid(self, evaluator: AgenticEvaluator) -> None:
        """A refused busy-wait never ran — no pgid is recorded."""
        result = evaluator._tool_run_command("while :; do :; done")
        assert result.get("refused") is True
        assert evaluator._last_command_pgid is None

    def test_evaluate_finally_kills_a_live_group(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """The hook, exercised through evaluate()'s real finally: a live
        process group recorded before the LLM 'call' is gone after
        evaluate() returns (here via an LLM exception — the cap-exceeded
        and normal paths traverse the same finally)."""
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        evaluator._last_command_pgid = os.getpgid(proc.pid)
        try:
            with patch.object(llm_client, "chat", side_effect=RuntimeError("LLM crashed")):
                verdict = evaluator.evaluate({"id": "err", "title": "x", "criteria": []})
            assert verdict.verdict == "INCOMPLETE"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and command_hygiene.pids_in_group(proc.pid):
                time.sleep(0.05)
            assert command_hygiene.pids_in_group(proc.pid) == [], (
                f"process group {proc.pid} survived evaluate()'s exit reap"
            )
        finally:
            # If the hook under test failed, do not leak the sleep.
            command_hygiene.kill_group(os.getpgid(proc.pid))
        # The finally clears the recorded pgid either way.
        assert evaluator._last_command_pgid is None

    def test_evaluate_finally_is_noop_without_a_recorded_group(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """No run_command this eval → the finally kills nothing and clears
        nothing (no recorded pgid)."""
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"done"}'
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=verdict_json)):
            verdict = evaluator.evaluate({"id": "t1", "title": "x", "criteria": []})
        assert verdict.verdict == "COMPLETE"
        assert evaluator._last_command_pgid is None


class TestSearchPattern:
    """Test _tool_search_pattern — regex matching, dir skipping, result capping — step-1-4-1-3."""

    def test_search_finds_todo(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """search_pattern finds TODO comments in working files."""
        path = os.path.join(tmp_workdir, "code.py")
        with open(path, "w") as f:
            f.write("# TODO: fix this\nprint('hello')\n# TODO: also this\n")
        result = evaluator._tool_search_pattern("TODO")
        assert result["count"] >= 2

    def test_search_with_file_glob(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """search_pattern with file_glob='*.py' only searches Python files."""
        py_path = os.path.join(tmp_workdir, "code.py")
        txt_path = os.path.join(tmp_workdir, "notes.txt")
        with open(py_path, "w") as f:
            f.write("# TODO in py\n")
        with open(txt_path, "w") as f:
            f.write("TODO in txt\n")
        result = evaluator._tool_search_pattern("TODO", file_glob="*.py")
        assert result["count"] == 1
        assert all("code.py" in m for m in result["matches"])

    def test_invalid_regex_returns_error(self, evaluator: AgenticEvaluator) -> None:
        """Invalid regex pattern returns error."""
        result = evaluator._tool_search_pattern("[invalid(regex")
        assert "error" in result
        assert "Invalid regex" in result["error"]

    def test_search_skips_dot_dirs(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """search_pattern does not descend into .git/ or __pycache__/."""
        # Create files in skipped dirs
        cache_dir = os.path.join(tmp_workdir, "__pycache__")
        os.makedirs(cache_dir)
        with open(os.path.join(cache_dir, "cache.py"), "w") as f:
            f.write("SECRET in cache\n")
        result = evaluator._tool_search_pattern("SECRET")
        # Should not match the cache file
        matches = result["matches"]
        cache_matches = [m for m in matches if "__pycache__" in m]
        assert len(cache_matches) == 0


class TestSandbox:
    """Test sandbox_write/sandbox_read — in-memory dict — step-1-4-1-4."""

    def test_sandbox_write_read(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_write then sandbox_read returns content."""
        evaluator._tool_sandbox_write("key1", "value1")
        result = evaluator._tool_sandbox_read("key1")
        assert result["content"] == "value1"
        assert result["key"] == "key1"

    def test_sandbox_write_returns_written_count(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_write returns written count."""
        result = evaluator._tool_sandbox_write("key2", "hello")
        assert result["written"] == 5

    def test_sandbox_read_nonexistent(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_read of nonexistent key returns error."""
        result = evaluator._tool_sandbox_read("nonexistent")
        assert "error" in result
        assert "Key not found" in result["error"]


class TestToolArgumentValidation:
    """TRBL-138: a model call that omits a schema-required argument fails THE
    TOOL CALL with a typed error, never a Python TypeError out of the dispatch.

    The tool schemas declare ``required`` but nothing between the provider and
    the dispatch enforces it: the OpenAI/DeepSeek path in engine/llm.py
    silently degrades tool-call arguments to ``{}`` when the arguments JSON
    fails to parse, and the Anthropic path carries whatever the model put in
    the tool_use block. The pre-fix behavior dispatched ``**tc.arguments``
    straight into ``_tool_sandbox_write(key, content)``, producing
    ``ERROR: Tool sandbox_write failed ... TypeError`` and returning the
    method's internal signature as an error string the model could not act on.
    """

    def test_write_missing_key_fails_tool_call_not_the_run(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """sandbox_write without 'key' returns a typed, correctable error."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"content": "x"})
        result = evaluator._execute_tool(tc)
        assert "error" in result
        assert "sandbox_write" in result["error"]
        assert "'key'" in result["error"] or "key" in result["error"]
        # The typed error names the tool's accepted parameters so the model
        # can correct the call in one retry.
        assert "content" in result["error"]
        # And it is NOT a leaked Python signature error.
        assert "_tool_sandbox_write()" not in result["error"]
        assert "missing 1 required positional argument" not in result["error"]

    def test_write_missing_content_fails_tool_call(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_write with a key but no 'content' returns a typed error."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"key": "verified_0"})
        result = evaluator._execute_tool(tc)
        assert "error" in result
        assert "content" in result["error"]
        # A failed write must not leave keyless state in the sandbox.
        assert "verified_0" not in evaluator._sandbox

    def test_write_non_string_key_fails_tool_call(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_write with a null key fails the tool call with a typed error."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"key": None, "content": "x"})
        result = evaluator._execute_tool(tc)
        assert "error" in result
        assert "sandbox_write requires 'key'" in result["error"]
        assert None not in evaluator._sandbox

    def test_write_extra_argument_is_tolerated(self, evaluator: AgenticEvaluator) -> None:
        """Stray unknown keys in the payload are dropped, not fatal."""
        tc = ToolCall(
            id="1",
            name="sandbox_write",
            arguments={"key": "k", "content": "v", "note": "model padding"},
        )
        result = evaluator._execute_tool(tc)
        assert result == {"key": "k", "written": 1}
        assert evaluator._tool_sandbox_read("k")["content"] == "v"

    def test_write_non_string_content_is_coerced(self, evaluator: AgenticEvaluator) -> None:
        """A model grading with a numeric detail keeps its evidence."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"key": "verified_0", "content": 1})
        result = evaluator._execute_tool(tc)
        assert "error" not in result
        assert evaluator._tool_sandbox_read("verified_0")["content"] == "1"

    def test_dedup_wrapper_missing_key_returns_typed_error(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """The real dispatch entry (_execute_tool_with_dedup) stays typed."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"content": "x"})
        result, was_dup = evaluator._execute_tool_with_dedup(tc)
        assert "error" in result
        assert was_dup is False

    def test_sibling_tools_missing_required_arg_fail_typed(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """The fix covers the whole class, not just sandbox_write:
        read_file(path), search_pattern(regex) and sandbox_read(key) all take
        required parameters and all now fail as typed tool errors."""
        for name in ("read_file", "search_pattern", "sandbox_read", "get_task_item"):
            tc = ToolCall(id="1", name=name, arguments={})
            result = evaluator._execute_tool(tc)
            assert "error" in result, f"{name} did not fail with an error"
            assert f"Invalid arguments for tool '{name}'" in result["error"]
            assert "_tool_" not in result["error"]

    def test_malformed_non_dict_arguments_fail_typed(self, evaluator: AgenticEvaluator) -> None:
        """A non-dict arguments payload degrades like the LLM client's
        failed-JSON path and then fails the tool call, not the dispatch."""
        tc = ToolCall(id="1", name="sandbox_write", arguments=[("content", "x")])  # type: ignore[arg-type]
        result, was_dup = evaluator._execute_tool_with_dedup(tc)
        assert "error" in result
        assert "sandbox_write" in result["error"]
        assert was_dup is False

    def test_valid_call_still_writes(self, evaluator: AgenticEvaluator) -> None:
        """Well-formed calls are unchanged by the validation layer."""
        tc = ToolCall(id="1", name="sandbox_write", arguments={"key": "k1", "content": "v1"})
        result, was_dup = evaluator._execute_tool_with_dedup(tc)
        assert result == {"key": "k1", "written": 2}
        assert was_dup is False

    def test_unknown_tool_still_reports_unknown(self, evaluator: AgenticEvaluator) -> None:
        """Unknown tool names keep their existing error."""
        tc = ToolCall(id="1", name="does_not_exist", arguments={})
        result = evaluator._execute_tool(tc)
        assert result == {"error": "Unknown tool: does_not_exist"}

    def test_evaluate_clears_sandbox(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """evaluate() clears sandbox at start of each call."""
        evaluator._tool_sandbox_write("persist", "data")
        # Mock LLM to immediately return verdict
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"done"}'
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=verdict_json)):
            evaluator.evaluate({"id": "t1", "title": "x", "criteria": []})
        # Sandbox should be cleared
        result = evaluator._tool_sandbox_read("persist")
        assert "error" in result


class TestDeduplication:
    """Test dedup tracking — step-1-4-1-5."""

    def test_repeated_read_file_is_duplicate(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Reading the same file twice marks second call as duplicate."""
        path = os.path.join(tmp_workdir, "dup_test.txt")
        with open(path, "w") as f:
            f.write("content")
        tc = ToolCall(id="c1", name="read_file", arguments={"path": "dup_test.txt"})
        result1, was_dup1 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup1 is False
        result2, was_dup2 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup2 is True
        # was_dup flag is set — _dedup_warning is added by evaluate() loop, not here
        assert "path" in result2
        assert result2["path"] == "dup_test.txt"

    def test_repeated_run_command_is_duplicate(self, evaluator: AgenticEvaluator) -> None:
        """Running the same command twice marks second as duplicate."""
        tc = ToolCall(id="c2", name="run_command", arguments={"cmd": "echo test"})
        _, was_dup1 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup1 is False
        _, was_dup2 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup2 is True

    def test_repeated_search_pattern_is_duplicate(self, evaluator: AgenticEvaluator) -> None:
        """Searching the same regex twice marks second as duplicate."""
        tc = ToolCall(id="c3", name="search_pattern", arguments={"regex": r"def test_"})
        _, was_dup1 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup1 is False
        _, was_dup2 = evaluator._execute_tool_with_dedup(tc)
        assert was_dup2 is True

    def test_different_files_not_flagged(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Different files are not flagged as duplicates."""
        path1 = os.path.join(tmp_workdir, "a.txt")
        path2 = os.path.join(tmp_workdir, "b.txt")
        with open(path1, "w") as f:
            f.write("a")
        with open(path2, "w") as f:
            f.write("b")
        tc1 = ToolCall(id="c1", name="read_file", arguments={"path": "a.txt"})
        tc2 = ToolCall(id="c2", name="read_file", arguments={"path": "b.txt"})
        _, was_dup1 = evaluator._execute_tool_with_dedup(tc1)
        _, was_dup2 = evaluator._execute_tool_with_dedup(tc2)
        assert was_dup1 is False
        assert was_dup2 is False


class TestVerdictParsing:
    """Test _parse_verdict — JSON parse, markdown fence, INCOMPLETE fallback.

    step-1-4-1-6 (GR-168: the fallback may only ever produce INCOMPLETE).
    """

    def test_valid_json_verdict(self, evaluator: AgenticEvaluator) -> None:
        """Valid JSON verdict parses correctly."""
        content = '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"ok"}],"summary":"all good"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "COMPLETE"
        assert len(verdict.items) == 1
        assert verdict.items[0].criterion == "c1"
        assert verdict.items[0].status == "PASS"
        assert verdict.items[0].detail == "ok"
        assert verdict.summary == "all good"

    def test_json_in_markdown_fences(self, evaluator: AgenticEvaluator) -> None:
        """JSON wrapped in ```json``` fences is stripped and parsed."""
        content = '```json\n{"verdict":"INCOMPLETE","items":[{"criterion":"c1","status":"FAIL","detail":"missing"}],"summary":"nope"}\n```'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"
        assert len(verdict.items) == 1

    def test_json_with_extra_text(self, evaluator: AgenticEvaluator) -> None:
        """JSON with text before/after is extracted and parsed."""
        content = 'Here is my verdict:\n{"verdict":"COMPLETE","items":[],"summary":"done"}\nHope this helps!'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "COMPLETE"

    def test_invalid_status_defaults_to_fail(self, evaluator: AgenticEvaluator) -> None:
        """Invalid status ('MAYBE') defaults to FAIL."""
        content = '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"MAYBE","detail":"x"}],"summary":"x"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.items[0].status == "FAIL"

    def test_invalid_verdict_defaults_to_incomplete(self, evaluator: AgenticEvaluator) -> None:
        """Invalid verdict ('ALMOST') defaults to INCOMPLETE."""
        content = '{"verdict":"ALMOST","items":[],"summary":"almost done"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"

    def test_missing_items_cannot_mint_complete(self, evaluator: AgenticEvaluator) -> None:
        """GR-168: a reply missing 'items' is unparseable, never COMPLETE.

        The old keyword path read the WORD "complete" out of the response and
        returned COMPLETE with no items — which the gate then passed.
        """
        content = '{"verdict":"COMPLETE","summary":"all criteria pass"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"
        assert verdict.items == []
        assert "Missing required fields" in verdict.summary

    def test_prose_containing_complete_is_incomplete(self, evaluator: AgenticEvaluator) -> None:
        """GR-168 AC3: prose with the word 'complete' yields INCOMPLETE."""
        content = "I have verified all criteria, everything passes and is complete."
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"
        assert verdict.items == []

    def test_prose_claiming_all_criteria_pass_is_incomplete(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """GR-168: 'all criteria pass' in prose is a claim, not a verdict."""
        content = "After reviewing, all criteria pass."
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"

    @pytest.mark.parametrize(
        "content",
        [
            "complete",
            "COMPLETE",
            'verdict": "complete"',
            "All criteria pass — the work is complete.",
            '{"verdict": "COMPLETE"}',
            '{"verdict": "COMPLETE", "items": [}',
            "```json\n{not json at all\n```",
            "The implementation is complete and every criterion has passed.",
        ],
    )
    def test_unparseable_output_never_completes(
        self, evaluator: AgenticEvaluator, content: str
    ) -> None:
        """GR-168 AC1: for EVERY unparseable input, the answer is INCOMPLETE."""
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE", f"{content!r} minted {verdict.verdict}"
        assert verdict.items == []

    def test_empty_response_is_incomplete(self, evaluator: AgenticEvaluator) -> None:
        """Empty response → INCOMPLETE with error summary."""
        verdict = evaluator._parse_verdict("")
        assert verdict.verdict == "INCOMPLETE"
        assert "auto-parsed" in verdict.summary

    # ── GR-GAP-059: trailing data after the verdict object ──────────────
    # Regression cover for the greedy find("{")..rfind("}") slice, which
    # turned any "}" after the first complete object into a json.loads
    # "Extra data" error and degraded the verdict to INCOMPLETE with an
    # EMPTY item list (tick 306, verdict 91176df2).

    @staticmethod
    def _verdict_json(verdict: str = "COMPLETE") -> str:
        """A valid verdict object with three items."""
        return json.dumps(
            {
                "verdict": verdict,
                "items": [
                    {"criterion": "c1", "status": "PASS", "detail": "d1"},
                    {"criterion": "c2", "status": "PASS", "detail": "d2"},
                    {"criterion": "c3", "status": "PASS", "detail": "d3"},
                ],
                "summary": "all three pass",
            }
        )

    def test_trailing_junk_with_brace_keeps_verdict_and_items(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """AC1: trailing junk containing '}' no longer poisons the parse."""
        content = self._verdict_json("COMPLETE") + "\nNote: the } above closes the object.\n"
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "COMPLETE"
        assert len(verdict.items) == 3
        assert [i.criterion for i in verdict.items] == ["c1", "c2", "c3"]
        assert all(i.status == "PASS" for i in verdict.items)
        assert verdict.summary == "all three pass"

    def test_two_concatenated_verdict_objects_takes_first(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """AC2: two concatenated objects → the FIRST object's verdict and items."""
        first = self._verdict_json("COMPLETE")
        second = json.dumps(
            {
                "verdict": "INCOMPLETE",
                "items": [{"criterion": "other", "status": "FAIL", "detail": "second object"}],
                "summary": "second",
            }
        )
        verdict = evaluator._parse_verdict(f"{first}\n{second}")
        assert verdict.verdict == "COMPLETE"
        assert len(verdict.items) == 3
        assert [i.criterion for i in verdict.items] == ["c1", "c2", "c3"]
        assert verdict.summary == "all three pass"

    def test_trailing_prose_only_after_json(self, evaluator: AgenticEvaluator) -> None:
        """Trailing prose with no brace at all still parses the object."""
        content = self._verdict_json("INCOMPLETE") + "\nLet me know if that helps!"
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"
        assert len(verdict.items) == 3

    def test_no_json_object_records_parse_reason(self, evaluator: AgenticEvaluator) -> None:
        """AC3: no JSON object at all → keyword verdict + parse reason in summary."""
        verdict = evaluator._parse_verdict("After reviewing, all criteria pass.")
        # GR-168: unparseable output is INCOMPLETE — there is no COMPLETE fallback.
        assert verdict.verdict == "INCOMPLETE"
        assert "auto-parsed" in verdict.summary
        assert "no JSON object found" in verdict.summary

    def test_malformed_json_records_parse_error(self, evaluator: AgenticEvaluator) -> None:
        """A malformed object → keyword verdict + the JSON error in summary."""
        verdict = evaluator._parse_verdict('{"verdict": "COMPLETE", "items": [}')
        assert verdict.verdict == "INCOMPLETE"  # GR-168: no COMPLETE fallback
        assert "auto-parsed" in verdict.summary
        assert "JSON parse failed" in verdict.summary

    def test_missing_items_records_parse_reason(self, evaluator: AgenticEvaluator) -> None:
        """A valid object missing 'items' → keyword fallback names the reason."""
        verdict = evaluator._parse_verdict('{"verdict":"COMPLETE","summary":"all criteria pass"}')
        assert verdict.verdict == "INCOMPLETE"
        assert "Missing required fields" in verdict.summary


class TestMaxIterationsAndErrors:
    """Test max_iterations cap and error handling — step-1-4-1-7."""

    def test_max_iterations_reached_returns_incomplete(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """Evaluator stops at max_iterations and returns INCOMPLETE with actionable error."""
        # Always return tool calls (never a verdict) — exhausts the cap
        calls = []
        for i in range(10):
            tc = ToolCall(id=f"tc{i}", name="read_file", arguments={"path": f"f{i}.txt"})
            calls.append(LLMResponse(content="working", tool_calls=[tc]))
        mock_chat = MagicMock(side_effect=calls)
        with patch.object(llm_client, "chat", mock_chat):
            from engine.evaluator import AgenticEvaluator

            fast_eval = AgenticEvaluator(llm_client, evaluator.workdir, max_iterations=2)
            verdict = fast_eval.evaluate({"id": "loop", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "INCOMPLETE"
        assert "Cap exceeded" in verdict.summary
        assert "Increase max_iterations" in verdict.summary

    def test_max_iterations_error_message_actionable(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """Error message on cap tells user exactly how to fix it."""
        calls = [
            LLMResponse(
                content="working",
                tool_calls=[ToolCall(id="t0", name="read_file", arguments={"path": "x.txt"})],
            )
            for _ in range(5)
        ]
        mock_chat = MagicMock(side_effect=calls)
        with patch.object(llm_client, "chat", mock_chat):
            from engine.evaluator import AgenticEvaluator

            fast_eval = AgenticEvaluator(llm_client, evaluator.workdir, max_iterations=1)
            verdict = fast_eval.evaluate({"id": "t", "title": "x", "criteria": ["c1"]})
        assert "max_iterations" in verdict.summary
        assert "split criteria" in verdict.summary
        assert str(fast_eval.max_iterations) in verdict.summary

    def test_default_max_iterations_is_100(self, llm_client: LLMClient, tmp_workdir: str) -> None:
        """Default max_iterations is 100 (was 15 — too low for complex criteria)."""
        evaluator = AgenticEvaluator(llm_client, tmp_workdir)
        assert evaluator.max_iterations == 100

    def test_llm_exception_returns_incomplete(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """LLM exception → INCOMPLETE with error summary."""
        with patch.object(llm_client, "chat", side_effect=RuntimeError("LLM crashed")):
            verdict = evaluator.evaluate({"id": "err", "title": "x", "criteria": []})
        assert verdict.verdict == "INCOMPLETE"
        assert "LLM call failed" in verdict.summary or "LLM crashed" in verdict.summary

    def test_custom_max_iterations(self, evaluator: AgenticEvaluator) -> None:
        """Evaluator respects custom max_iterations."""
        assert evaluator.max_iterations == 5
        custom = AgenticEvaluator(evaluator.llm, evaluator.workdir, max_iterations=20)
        assert custom.max_iterations == 20


class TestEvaluatorTools:
    """Test additional tool implementations."""

    def test_unknown_tool_returns_error(self, evaluator: AgenticEvaluator) -> None:
        """Unknown tool name returns error."""
        tc = ToolCall(id="x", name="nonexistent_tool", arguments={})
        result = evaluator._execute_tool(tc)
        assert "error" in result
        assert "Unknown tool" in result["error"]

    def test_read_diff_basic(self, evaluator: AgenticEvaluator) -> None:
        """read_diff tool returns staged/unstaged info."""
        result = evaluator._tool_read_diff()
        assert "staged" in result
        assert "unstaged" in result

    def test_get_task_item_found(self, evaluator: AgenticEvaluator) -> None:
        """get_task_item returns the task dict when found."""
        task = {"id": "t1", "title": "Test", "criteria": ["c1"]}
        evaluator._task_index["t1"] = task
        result = evaluator._tool_get_task_item("t1")
        assert result["id"] == "t1"

    def test_get_task_item_not_found(self, evaluator: AgenticEvaluator) -> None:
        """get_task_item returns error when task not found."""
        result = evaluator._tool_get_task_item("nonexistent")
        assert "error" in result
        assert "Task not found" in result["error"]


class TestEvaluatorEvaluate:
    """Test the full evaluate loop."""

    def test_evaluate_with_empty_criteria_returns_complete(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """Task with no criteria — LLM should return COMPLETE immediately."""
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"no criteria to check"}'
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=verdict_json)):
            verdict = evaluator.evaluate({"id": "empty", "title": "x", "criteria": []})
        assert verdict.verdict == "COMPLETE"

    def test_verdict_item_dataclass(self) -> None:
        """VerdictItem and Verdict dataclasses work correctly."""
        item = VerdictItem(criterion="c1", status="PASS", detail="verified")
        assert item.criterion == "c1"
        assert item.status == "PASS"
        verdict = Verdict(verdict="COMPLETE", items=[item], summary="done")
        assert verdict.verdict == "COMPLETE"
        assert len(verdict.items) == 1


class TestExtendedEvaluator:
    """Extended edge case coverage for AgenticEvaluator."""

    def test_search_truncated_at_200(self, evaluator: AgenticEvaluator, tmp_workdir: str) -> None:
        """search_pattern truncates results at 200 matches."""
        path = os.path.join(tmp_workdir, "big.py")
        with open(path, "w") as f:
            for _ in range(300):
                f.write("MATCH_ME\n")
        result = evaluator._tool_search_pattern("MATCH_ME")
        # rg/grep paths cap at 200; Python path adds truncation marker
        assert len(result["matches"]) >= 200
        assert len(result["matches"]) <= 201

    def test_sandbox_read_truncated_at_4000(self, evaluator: AgenticEvaluator) -> None:
        """sandbox_read truncates content at 4000 chars."""
        evaluator._sandbox["big"] = "x" * 5000
        result = evaluator._tool_sandbox_read("big")
        assert len(result["content"]) <= 4100

    def test_read_file_truncation_large_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """read_file truncates very large files (>12000 chars) to first 400 lines."""
        path = os.path.join(tmp_workdir, "huge.py")
        with open(path, "w") as f:
            for i in range(1000):
                f.write(f"line {i}: xyz\n")
        result = evaluator._tool_read_file("huge.py")
        assert result["total_lines"] == 1000
        assert result["total_chars"] > 12000
        content = result["content"]
        assert "... [showing first 400" in content

    def test_execute_tool_wraps_exception(self, evaluator: AgenticEvaluator) -> None:
        """_execute_tool wraps exceptions in error dict."""
        tc = ToolCall(id="x", name="read_file", arguments={})
        result = evaluator._execute_tool(tc)
        assert "error" in result

    def test_dedup_warning_in_evaluate_loop(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """_dedup_warning is added to tool result in evaluate() loop."""
        path = os.path.join(tmp_workdir, "dedup_loop.txt")
        with open(path, "w") as f:
            f.write("content")

        # LLM returns same tool call twice, then a verdict
        tc1 = ToolCall(id="tc1", name="read_file", arguments={"path": "dedup_loop.txt"})
        tc2 = ToolCall(id="tc2", name="read_file", arguments={"path": "dedup_loop.txt"})
        verdict_json = '{"verdict":"COMPLETE","items":[],"summary":"done"}'
        mock = MagicMock()
        mock.side_effect = [
            LLMResponse(content="checking", tool_calls=[tc1]),
            LLMResponse(content="checking again", tool_calls=[tc2]),
            LLMResponse(content=verdict_json),
        ]
        with patch.object(llm_client, "chat", mock):
            evaluator.max_iterations = 5
            verdict = evaluator.evaluate({"id": "dt", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "COMPLETE"

    def test_evaluate_with_tool_calls_then_verdict(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """evaluate() handles tool calls followed by a verdict."""
        path = os.path.join(tmp_workdir, "eval_me.py")
        with open(path, "w") as f:
            f.write("def foo(): pass\n")
        tc = ToolCall(id="tc1", name="read_file", arguments={"path": "eval_me.py"})
        verdict_json = '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"verified"}],"summary":"pass"}'
        mock = MagicMock()
        mock.side_effect = [
            LLMResponse(content="reading", tool_calls=[tc]),
            LLMResponse(content=verdict_json),
        ]
        with patch.object(llm_client, "chat", mock):
            evaluator.max_iterations = 5
            verdict = evaluator.evaluate({"id": "et", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "COMPLETE"
        assert len(verdict.items) == 1

    def test_verdict_keyword_complete_detected(self, evaluator: AgenticEvaluator) -> None:
        """Content with 'complete' keyword and PASS items yields COMPLETE."""
        content = '{"verdict":"COMPLETE","items":[{"criterion":"c1","status":"PASS","detail":"ok"}],"summary":"all pass"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "COMPLETE"

    def test_verdict_missing_items_is_not_complete(self, evaluator: AgenticEvaluator) -> None:
        """GR-168: "The task is complete." in prose is not a verdict."""
        content = "The task is complete. All criteria pass."
        verdict = evaluator._parse_verdict(content)
        assert verdict.verdict == "INCOMPLETE"

    def test_search_all_files_with_glob(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """search_pattern with file_glob='*' searches all file types."""
        py_path = os.path.join(tmp_workdir, "a.py")
        txt_path = os.path.join(tmp_workdir, "b.txt")
        with open(py_path, "w") as f:
            f.write("MATCH_ME\n")
        with open(txt_path, "w") as f:
            f.write("MATCH_ME\n")
        result = evaluator._tool_search_pattern("MATCH_ME", file_glob="*")
        assert result["count"] >= 2

    def test_read_file_truncation_large_file_with_offset(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """read_file with explicit offset/limit does NOT auto-truncate."""
        path = os.path.join(tmp_workdir, "huge2.py")
        with open(path, "w") as f:
            for i in range(500):
                f.write(f"line {i}\n")
        result = evaluator._tool_read_file("huge2.py", offset=400, limit=50)
        assert result["total_lines"] == 500
        content = result["content"]
        assert "line 400" in content
        assert "... [showing first" not in content

    def test_evaluate_empty_response_no_tool_calls(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """evaluate() returns INCOMPLETE when LLM returns empty content with no tool calls."""
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=None)):
            verdict = evaluator.evaluate({"id": "empty", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "INCOMPLETE"
        assert "empty response" in verdict.summary.lower()

    def test_evaluate_tool_exception_returns_error(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """evaluate() returns INCOMPLETE when a tool call raises an exception."""
        tc = ToolCall(id="bad", name="read_file", arguments={"path": "/nonexistent"})
        with patch.object(
            llm_client,
            "chat",
            side_effect=[
                LLMResponse(content="checking", tool_calls=[tc]),
                LLMResponse(content='{"verdict":"INCOMPLETE","items":[],"summary":"error"}'),
            ],
        ):
            verdict = evaluator.evaluate({"id": "err", "title": "x", "criteria": ["c1"]})
        assert verdict.verdict == "INCOMPLETE"

    def test_verdict_status_fail_default(self, evaluator: AgenticEvaluator) -> None:
        """Missing status in verdict item defaults to FAIL."""
        content = '{"verdict":"COMPLETE","items":[{"criterion":"c1","detail":"x"}],"summary":"s"}'
        verdict = evaluator._parse_verdict(content)
        assert verdict.items[0].status == "FAIL"

    def test_verdict_has_more_field_read_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """read_file returns has_more=True when file is large."""
        path = os.path.join(tmp_workdir, "bigfile.py")
        with open(path, "w") as f:
            for i in range(500):
                f.write(f"line {i}: {'x' * 100}\n")
        result = evaluator._tool_read_file("bigfile.py")
        assert "has_more" in result


# ── v0.7.5: Compaction checkpoint + resume loop ──────────────────────


class TestCompaction:
    """Tests for context compaction: checkpoint, resume, sandbox survival."""

    def test_build_compacted_prompt_extracts_verified_from_sandbox(
        self, evaluator: AgenticEvaluator
    ) -> None:
        """_build_compacted_prompt reads verified_N keys from sandbox."""
        evaluator._sandbox["verified_0"] = "PASS: tests/test_auth.py:45"
        evaluator._sandbox["verified_2"] = "FAIL: missing handler"

        task = {"id": "t1", "title": "Test", "criteria": ["c0", "c1", "c2"]}
        prompt = evaluator._build_compacted_prompt(task, "", 3)

        assert "Already verified (2/3)" in prompt
        assert "c0" in prompt
        assert "tests/test_auth.py:45" in prompt
        assert "c2" in prompt  # criteria text
        assert "Still to verify (1/3)" in prompt
        assert "c1" in prompt  # remaining

    def test_build_compacted_prompt_all_verified(self, evaluator: AgenticEvaluator) -> None:
        """All criteria verified → no 'still to verify' section."""
        evaluator._sandbox["verified_0"] = "PASS"
        evaluator._sandbox["verified_1"] = "PASS"
        task = {"id": "t1", "title": "Test", "criteria": ["c0", "c1"]}
        prompt = evaluator._build_compacted_prompt(task, "", 2)
        assert "Already verified (2/2)" in prompt
        assert "Still to verify" not in prompt

    def test_build_compacted_prompt_none_verified(self, evaluator: AgenticEvaluator) -> None:
        """No sandbox keys → all criteria listed as remaining."""
        task = {"id": "t1", "title": "Test", "criteria": ["c0", "c1", "c2"]}
        prompt = evaluator._build_compacted_prompt(task, "", 3)
        assert "Already verified" not in prompt
        assert "Still to verify (3/3)" in prompt

    def test_compact_context_rebuilds_clean_messages(self, evaluator: AgenticEvaluator) -> None:
        """_compact_context returns fresh messages with only system + compacted prompt."""
        evaluator._sandbox["verified_0"] = "PASS"
        task = {"id": "t1", "title": "Test", "criteria": ["c0", "c1"]}
        old_messages = [{"role": "system", "content": "old"}, {"role": "user", "content": "old"}]
        new_msgs, count = evaluator._compact_context(old_messages, task, "", 2, 1)
        assert count == 2  # was compaction #1, now #2
        assert len(new_msgs) == 2
        assert new_msgs[0]["role"] == "system"
        assert "EVALUATION PROGRESS" in new_msgs[1]["content"]
        assert "c0" in new_msgs[1]["content"]

    def test_compact_context_increments_count(self, evaluator: AgenticEvaluator) -> None:
        """Each compaction increments the counter."""
        task = {"id": "t1", "title": "Test", "criteria": ["c0"]}
        _, count1 = evaluator._compact_context([], task, "", 1, 0)
        _, count2 = evaluator._compact_context([], task, "", 1, 3)
        assert count1 == 1
        assert count2 == 4

    def test_compaction_triggered_on_http_400(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """HTTP 400 with 'context' keyword triggers compaction, not immediate failure."""
        import requests

        # Build a fake HTTPError with status 400
        fake_response = MagicMock()
        fake_response.status_code = 400
        http_err = requests.HTTPError("context length exceeded", response=fake_response)

        # First call: HTTP 400 → compact
        # Second call: verdict (after compaction, fresh context)
        evaluator._sandbox["verified_0"] = "PASS"
        with patch.object(
            llm_client,
            "chat",
            side_effect=[
                http_err,
                LLMResponse(
                    content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"x"}],"summary":"ok"}'
                ),
            ],
        ):
            verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"

    def test_compaction_not_triggered_on_other_error(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """Non-context errors (like ValueError) return INCOMPLETE immediately."""
        with patch.object(llm_client, "chat", side_effect=ValueError("some other error")):
            verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "INCOMPLETE"
        assert "other error" in verdict.summary.lower()

    def test_transport_failure_does_not_trigger_compaction(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """A refused socket is not a context-window error (DF-GITREINS-POC-14).

        LLMClient now embeds the underlying cause in its message, and requests'
        wording for an unreachable provider is "Max retries exceeded with url:
        …" — which matched the "exceeded" keyword, so a provider outage ran
        every compaction round before writing the INCOMPLETE verdict.
        """
        import requests

        transport = RuntimeError(
            "LLM request failed after 3 attempts (provider=openai model=m "
            "url=http://127.0.0.1:9/v1/chat/completions key=<GITREINS_LLM_API_KEY>) "
            "— last error: Max retries exceeded with url: /v1/chat/completions"
        )
        transport.__cause__ = requests.ConnectionError("Connection refused")

        with patch.object(llm_client, "chat", side_effect=transport):
            with patch.object(evaluator, "_compact_context") as compact:
                verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})

        assert compact.call_count == 0, "a transport failure must not compact context"
        assert verdict.verdict == "INCOMPLETE"
        assert "Max retries exceeded" in verdict.summary  # the real cause survives

    def test_context_keyword_still_compacts_without_a_transport_cause(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """The keyword path is preserved for errors that reached the provider."""
        err = RuntimeError("provider returned no choices: maximum context length exceeded")
        evaluator._sandbox["verified_0"] = "PASS"
        with patch.object(
            llm_client,
            "chat",
            side_effect=[
                err,
                LLMResponse(
                    content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"x"}],"summary":"ok"}'
                ),
            ],
        ):
            verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"


class TestTransportFailureClassification:
    """_is_transport_failure distinguishes "never reached the provider" (POC-14)."""

    def test_connection_error_is_transport(self) -> None:
        import requests

        assert _is_transport_failure(requests.ConnectionError("refused")) is True

    def test_timeout_is_transport(self) -> None:
        import requests

        assert _is_transport_failure(requests.Timeout("timed out")) is True

    def test_http_error_is_not_transport(self) -> None:
        """The provider answered — a 4xx body is where context errors live."""
        import requests

        assert _is_transport_failure(requests.HTTPError("400 context length exceeded")) is False

    def test_wrapped_cause_is_walked(self) -> None:
        import requests

        wrapper = RuntimeError("LLM request failed after 3 attempts")
        wrapper.__cause__ = requests.ConnectionError("refused")
        assert _is_transport_failure(wrapper) is True

    def test_plain_error_is_not_transport(self) -> None:
        assert _is_transport_failure(ValueError("some other error")) is False

    def test_self_referential_chain_terminates(self) -> None:
        """A cycle in __context__ must not hang the classifier."""
        err = RuntimeError("loop")
        err.__context__ = err
        assert _is_transport_failure(err) is False

    def test_proactive_compaction_at_90pct_threshold(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> object:
        """When cumulative prompt tokens exceed 90% of limit, compaction triggers by default."""
        evaluator.eval_cap.max_input_tokens = 1000  # 1000 token limit

        call_count = [0]

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            call_count[0] += 1
            if call_count[0] <= 2:
                # Build up context: 950 prompt tokens > 900 (90% of 1000)
                tc = ToolCall(
                    id=f"tc{call_count[0]}",
                    name="read_file",
                    arguments={"path": f"f{call_count[0]}.py"},
                )
                return LLMResponse(
                    content="checking",
                    tool_calls=[tc],
                    usage=MagicMock(
                        prompt_tokens=950,
                        completion_tokens=10,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        total_tokens=910,
                    ),
                )
            else:
                # After compaction: deliver verdict
                return LLMResponse(
                    content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"ok"}],"summary":"done"}',
                )

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            with patch.object(
                evaluator, "_tool_read_file", return_value={"content": "test", "total_lines": 1}
            ):
                verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"

    def test_max_compactions_limit(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> None:
        """After MAX_COMPACTIONS (3), HTTP 400 returns INCOMPLETE."""
        import requests

        fake_response = MagicMock()
        fake_response.status_code = 400
        http_err = requests.HTTPError("context length exceeded", response=fake_response)

        with patch.object(llm_client, "chat", side_effect=http_err):
            verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "INCOMPLETE"
        # Should have failed after 3 compaction attempts
        assert "LLM call failed" in verdict.summary

    def test_compaction_threshold_config_override(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> object:
        """When config sets compaction_threshold to 0.50, compaction triggers at 50%."""
        import yaml

        cdir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "config.yaml"), "w") as f:
            yaml.dump({"evaluator": {"compaction_threshold": 0.50}}, f)

        evaluator.eval_cap.max_input_tokens = 1000  # 1000 token limit

        call_count = [0]

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            call_count[0] += 1
            if call_count[0] <= 2:
                # 600 prompt tokens > 500 (50% of 1000) — should trigger compaction
                tc = ToolCall(
                    id=f"tc{call_count[0]}",
                    name="read_file",
                    arguments={"path": f"f{call_count[0]}.py"},
                )
                return LLMResponse(
                    content="checking",
                    tool_calls=[tc],
                    usage=MagicMock(
                        prompt_tokens=600,
                        completion_tokens=10,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        total_tokens=610,
                    ),
                )
            else:
                return LLMResponse(
                    content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"ok"}],"summary":"done"}',
                )

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            with patch.object(
                evaluator, "_tool_read_file", return_value={"content": "test", "total_lines": 1}
            ):
                verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"

    def test_compaction_threshold_not_triggered_below(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> object:
        """When prompt tokens are below the configured threshold, no compaction occurs."""
        import yaml

        cdir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "config.yaml"), "w") as f:
            yaml.dump({"evaluator": {"compaction_threshold": 0.50}}, f)

        evaluator.eval_cap.max_input_tokens = 10000  # large limit

        call_count = [0]

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            call_count[0] += 1
            if call_count[0] <= 2:
                # 400 prompt tokens < 5000 (50% of 10000) — should NOT trigger compaction
                tc = ToolCall(
                    id=f"tc{call_count[0]}",
                    name="read_file",
                    arguments={"path": f"f{call_count[0]}.py"},
                )
                return LLMResponse(
                    content="checking",
                    tool_calls=[tc],
                    usage=MagicMock(
                        prompt_tokens=400,
                        completion_tokens=10,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        total_tokens=410,
                    ),
                )
            else:
                return LLMResponse(
                    content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"ok"}],"summary":"done"}',
                )

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            with patch.object(
                evaluator, "_tool_read_file", return_value={"content": "test", "total_lines": 1}
            ):
                verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"
        # Should have completed without compaction — all 3 calls direct
        assert call_count[0] == 3

    def test_compaction_fires_on_cumulative_consumption_not_prompt_size(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """GR-GAP-062: the proactive valve must meter the same quantity the hard
        cap enforces — cumulative input tokens consumed since the last
        compaction — NOT the largest single prompt. With a 100k budget, a 5%
        threshold (5000) and 1000-token prompts, the old per-call comparison
        could never fire; cumulative consumption crosses 5000 on the 6th call.
        """
        import yaml

        cdir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "config.yaml"), "w") as f:
            yaml.dump({"evaluator": {"compaction_threshold": 0.05}}, f)

        evaluator.eval_cap.max_input_tokens = 100_000
        evaluator.eval_cap.max_iterations = -1  # long call sequence; iterations unbounded
        threshold = int(100_000 * 0.05)

        call_count = [0]
        max_single_prompt = [0]
        first_firing = {}  # cumulative_input_tokens observed at the first compaction

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            call_count[0] += 1
            if call_count[0] <= 20:
                tc = ToolCall(
                    id=f"tc{call_count[0]}",
                    name="read_file",
                    arguments={"path": f"f{call_count[0]}.py"},
                )
                max_single_prompt[0] = max(max_single_prompt[0], 1000)
                return LLMResponse(
                    content="checking",
                    tool_calls=[tc],
                    usage=MagicMock(
                        prompt_tokens=1000,
                        completion_tokens=10,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        total_tokens=1010,
                    ),
                )
            return LLMResponse(
                content='{"verdict":"COMPLETE","items":[{"criterion":"c0","status":"PASS","detail":"ok"}],"summary":"done"}',
            )

        real_compact = evaluator._compact_context

        def spy_compact(*args: object, **kwargs: object) -> object:
            if not first_firing:
                first_firing["budget_used"] = evaluator.eval_cap.cumulative_input_tokens
            return real_compact(*args, **kwargs)

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            with patch.object(
                evaluator, "_tool_read_file", return_value={"content": "test", "total_lines": 1}
            ):
                with patch.object(evaluator, "_compact_context", side_effect=spy_compact) as spy:
                    verdict = evaluator.evaluate({"id": "t1", "title": "Test", "criteria": ["c0"]})

        assert spy.call_count >= 1
        # The decisive asymmetry the old code cannot satisfy: at the first
        # firing the LARGEST SINGLE PROMPT (1000) was far below the threshold
        # while CUMULATIVE consumption had crossed it.
        assert max_single_prompt[0] < threshold
        assert first_firing["budget_used"] > threshold
        # The run must not die on the hard cap.
        assert verdict.verdict == "COMPLETE"
        assert "Cap exceeded" not in verdict.summary

    def test_code_context_budget_config_override(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> object:
        """When config sets code_context_budget to 0.20, code context is capped at 20%."""
        import yaml

        cdir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "config.yaml"), "w") as f:
            yaml.dump({"evaluator": {"code_context_budget": 0.20}}, f)

        evaluator.eval_cap.max_input_tokens = 1000  # budget = 200 tokens

        # Build a very large code context — ~3000 chars (~1000 tokens)
        large_ctx = "x" * 3000

        with patch.object(evaluator, "_build_code_context", return_value=large_ctx):
            captured_prompt = []

            def capture_chat(
                messages: list,
                tools: object = None,
                max_tokens: int = None,
                temperature: float = 0.1,
            ) -> object:
                captured_prompt.append(messages[1]["content"] if len(messages) > 1 else "")
                return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

            with patch.object(llm_client, "chat", capture_chat):
                evaluator.evaluate({"id": "t", "title": "ct", "criteria": ["x"]})

        assert captured_prompt, "chat() was never called"
        assert "[code context truncated" in captured_prompt[0], (
            f"Expected code context truncation at 20% of 1000=200 tokens (~600 chars), "
            f"but got no truncation. Prompt length: {len(captured_prompt[0])} chars"
        )

    def test_code_context_budget_default_70pct(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> object:
        """Without config override, code context budget defaults to 70%."""
        evaluator.eval_cap.max_input_tokens = 1000  # budget = 300 tokens

        large_ctx = "x" * 3000  # ~1000 tokens

        with patch.object(evaluator, "_build_code_context", return_value=large_ctx):
            captured_prompt = []

            def capture_chat(
                messages: list,
                tools: object = None,
                max_tokens: int = None,
                temperature: float = 0.1,
            ) -> object:
                captured_prompt.append(messages[1]["content"] if len(messages) > 1 else "")
                return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

            with patch.object(llm_client, "chat", capture_chat):
                evaluator.evaluate({"id": "t", "title": "ct", "criteria": ["x"]})

        assert captured_prompt, "chat() was never called"
        assert "[code context truncated" in captured_prompt[0], (
            f"Expected code context truncation at 70% of 1000=700 tokens (~2100 chars), "
            f"but got no truncation. Prompt length: {len(captured_prompt[0])} chars"
        )

    def test_estimate_context_uses_llm_tokens(self, evaluator: AgenticEvaluator) -> None:
        """_estimate_context_tokens uses cumulative_prompt_tok when provided."""
        messages = [{"role": "user", "content": "hello world" * 100}]
        est = evaluator._estimate_context_tokens(messages, cumulative_prompt_tok=5000)
        assert est == 5000

    def test_estimate_context_falls_back_to_chars(self, evaluator: AgenticEvaluator) -> None:
        """_estimate_context_tokens falls back to char/3.5 heuristic."""
        messages = [{"role": "user", "content": "hello world" * 100}]
        est = evaluator._estimate_context_tokens(messages, cumulative_prompt_tok=0)
        assert est > 100  # Rough estimate should be reasonable


# ── v0.7.4: Code context pre-loading ─────────────────────────────────


class TestCodeContextPreloading:
    """Tests for _build_code_context: full mode vs diff mode."""

    def test_diff_mode_returns_git_diff(
        self,
        evaluator: AgenticEvaluator,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """In diff mode, _build_code_context returns git diff hunks."""
        import subprocess

        # INT-CI-22: monkeypatch, never a bare os.chdir — the bare form leaks
        # the tmp workdir as the worker's CWD for every later test on the
        # same xdist worker, and downstream CWD-relative assertions then
        # graded fixtures instead of this repo (two CI reds).
        monkeypatch.chdir(tmp_workdir)
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir)

        # Create and commit a file, then modify it
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        subprocess.run(["git", "add", "main.py"], cwd=tmp_workdir)
        subprocess.run(
            ["git", "commit", "-m", "initial", "--no-verify"],
            cwd=tmp_workdir,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@t.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@t.com",
            },
        )

        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello world')\n")

        config = {"guards": {"test_mode": "diff"}}
        ctx = evaluator._build_code_context(config)
        assert "CHANGED CODE (DIFF)" in ctx
        assert "main.py" in ctx  # Should reference the file

    def test_full_mode_returns_file_contents(
        self,
        evaluator: AgenticEvaluator,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """In full mode, _build_code_context returns full changed file content."""
        import subprocess

        # INT-CI-22: same xdist CWD-leak rule as the diff-mode test above.
        monkeypatch.chdir(tmp_workdir)
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir)

        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("def foo():\n    return 42\n")
        subprocess.run(["git", "add", "main.py"], cwd=tmp_workdir)
        subprocess.run(
            ["git", "commit", "-m", "initial", "--no-verify"],
            cwd=tmp_workdir,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@t.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@t.com",
            },
        )

        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("def foo():\n    return 99\n")

        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)
        assert "CHANGED FILES (FULL)" in ctx
        assert "def foo():" in ctx
        assert "return 99" in ctx
        assert "main.py" in ctx

    def test_no_changes_returns_empty(
        self,
        evaluator: AgenticEvaluator,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When nothing changed, _build_code_context returns empty string."""
        import subprocess

        # INT-CI-22: same xdist CWD-leak rule as the diff-mode test above.
        monkeypatch.chdir(tmp_workdir)
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)
        assert ctx == ""

    def test_committed_change_visible_when_tree_clean(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """GR-GAP-046: a judge run after a COMMITTED change sees the commit.

        ``git diff HEAD`` is empty on a clean tree, so the context falls
        back to a last-commit anchor (hash + subject + stat) instead of
        an empty diff that would make the judge confabulate stale state.
        """
        import subprocess

        self._init_repo_with_commit(tmp_workdir, {"main.py": "def foo():\n    return 42\n"})
        self._write(tmp_workdir, "main.py", "def foo():\n    return 99\n")
        subprocess.run(["git", "add", "-A"], cwd=tmp_workdir)
        subprocess.run(
            ["git", "commit", "-m", "fix: return 99", "--no-verify"],
            cwd=tmp_workdir,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@t.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@t.com",
            },
        )
        # The working tree is genuinely clean now.
        clean = subprocess.run(
            ["git", "status", "--porcelain"], cwd=tmp_workdir, capture_output=True, text=True
        )
        assert clean.stdout.strip() == ""

        config = {"guards": {"test_mode": "diff"}}
        ctx = evaluator._build_code_context(config)

        assert "LAST COMMIT" in ctx
        assert "fix: return 99" in ctx
        assert "main.py" in ctx  # the commit's stat names the changed file
        assert "(no changes detected)" not in ctx
        assert "CHANGED CODE (DIFF)" not in ctx  # no fabricated diff

    def test_committed_change_visible_full_mode(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """GR-GAP-046: full mode also anchors on the last commit when the
        working tree is clean (no empty CHANGED FILES section)."""
        import subprocess

        self._init_repo_with_commit(tmp_workdir, {"main.py": "def foo():\n    return 42\n"})
        self._write(tmp_workdir, "main.py", "def foo():\n    return 99\n")
        subprocess.run(["git", "add", "-A"], cwd=tmp_workdir)
        subprocess.run(
            ["git", "commit", "-m", "fix: return 99", "--no-verify"],
            cwd=tmp_workdir,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@t.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@t.com",
            },
        )

        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)

        assert "LAST COMMIT" in ctx
        assert "fix: return 99" in ctx
        assert "main.py" in ctx
        assert "CHANGED FILES (FULL)" not in ctx  # no working-tree files to show

    def _init_repo_with_commit(self, tmp_workdir: str, files: dict[str, str]) -> None:
        """Helper: git init + commit the given {path: content} files."""
        import subprocess

        # INT-CI-22: no chdir here. The historical bare os.chdir(tmp_workdir)
        # was never restored — under pytest-xdist it left the tmp workdir as
        # the worker's CWD for every later test, and CWD-relative code
        # downstream then graded fixture dirs instead of this repo (CI runs
        # 40311814400 and 40333037944). Nothing in this helper or in
        # _build_code_context reads the CWD: every git call passes
        # cwd=tmp_workdir explicitly.
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_workdir)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_workdir)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@t.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@t.com",
        }
        for path, content in files.items():
            full = os.path.join(tmp_workdir, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(content)
        subprocess.run(["git", "add", "-A"], cwd=tmp_workdir)
        subprocess.run(
            ["git", "commit", "-m", "initial", "--no-verify"],
            cwd=tmp_workdir,
            env=env,
        )

    def _write(self, tmp_workdir: str, path: str, content: str) -> None:
        full = os.path.join(tmp_workdir, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(content)

    def test_data_files_excluded_from_context(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Regression (JUDGE-CONTEXT-001): tracked board JSONL files must not
        appear in the judge code context — neither as full-file sections nor
        as diff hunks."""
        self._init_repo_with_commit(
            tmp_workdir,
            {
                "main.py": "def foo():\n    return 42\n",
                ".coding-hermes/board/events.jsonl": '{"event": "init", "pad": "'
                + "x" * 2000
                + '"}\n',
            },
        )
        # Modify both files (unstaged) — the board file changes every tick
        self._write(tmp_workdir, "main.py", "def foo():\n    return 99\n")
        self._write(
            tmp_workdir,
            ".coding-hermes/board/events.jsonl",
            '{"event": "tick-SECRET-marker", "pad": "' + "y" * 2000 + '"}\n',
        )

        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)

        # Code file present
        assert "CHANGED FILES (FULL)" in ctx
        assert "main.py" in ctx
        assert "return 99" in ctx
        # Board data file absent — path and content must not leak anywhere
        assert "events.jsonl" not in ctx
        assert ".coding-hermes" not in ctx
        assert "tick-SECRET-marker" not in ctx

    def test_data_files_excluded_in_diff_mode(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Diff mode also drops data-file hunks (JUDGE-CONTEXT-001)."""
        self._init_repo_with_commit(
            tmp_workdir,
            {
                "main.py": "print('a')\n",
                "tasks.jsonl": '{"task": "one", "pad": "' + "z" * 1500 + '"}\n',
            },
        )
        self._write(tmp_workdir, "main.py", "print('b')\n")
        self._write(
            tmp_workdir,
            "tasks.jsonl",
            '{"task": "two-SECRET-marker", "pad": "' + "z" * 1500 + '"}\n',
        )

        config = {"guards": {"test_mode": "diff"}}
        ctx = evaluator._build_code_context(config)

        assert "CHANGED CODE (DIFF)" in ctx
        assert "main.py" in ctx
        assert "tasks.jsonl" not in ctx
        assert "two-SECRET-marker" not in ctx

    def test_long_line_data_file_gets_preview_only(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """Files with >500 chars/line average are capped to a 5-line preview
        in FULL mode (JUDGE-CONTEXT-001)."""
        lines = [f"line-{i}-" + "x" * 1000 for i in range(10)]
        self._init_repo_with_commit(tmp_workdir, {"metrics.txt": "\n".join(lines[:5]) + "\n"})
        self._write(tmp_workdir, "metrics.txt", "\n".join(lines) + "\n")

        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)

        assert "metrics.txt" in ctx
        assert "data-like" in ctx  # preview marker, not full inclusion
        assert "5-line preview" in ctx
        # The full-file section holds only the first 5 lines (the trailing
        # diff summary may still show the other added lines — that's the
        # compact hunk view, not the file content).
        section = ctx.split("### metrics.txt")[1].split("```")[1]
        assert "line-0-" in section
        assert "line-4-" in section
        assert "line-5-" not in section
        assert "line-9-" not in section

    def test_normal_code_file_not_previewed(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """A normal code file (short lines) is NOT subject to the data-file
        preview cap even when it exceeds 200 lines."""
        body = "\n".join(f"# comment {i}" for i in range(250)) + "\n"
        self._init_repo_with_commit(tmp_workdir, {"big.py": "# v1\n"})
        self._write(tmp_workdir, "big.py", body)

        config = {"guards": {"test_mode": "full"}}
        ctx = evaluator._build_code_context(config)

        assert "data-like" not in ctx
        assert "truncated at 200 lines" in ctx  # normal 200-line cap applies

    def test_max_output_tokens_passed_to_llm(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> object:
        """Per-request max_tokens is always capped at 16384 — session budget is separate."""
        from engine.eval_cap import EvalCap

        evaluator.eval_cap = EvalCap(
            max_iterations=10,
            max_output_tokens=50_000,
        )

        captured_tokens = []

        def capture_chat(
            messages: list, max_tokens: int = 131072, tools: object = None, temperature: float = 0.1
        ) -> object:
            captured_tokens.append(max_tokens)
            return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

        with patch.object(llm_client, "chat", capture_chat):
            evaluator.evaluate({"id": "t", "title": "token test", "criteria": ["x"]})

        assert captured_tokens, "chat() was never called"
        # Per-request max_tokens is always 16384 regardless of session budget
        assert captured_tokens[0] == 16384, (
            f"Expected per-request max_tokens=16384 (session budget is 50000), got {captured_tokens[0]}"
        )

    def test_max_tokens_fallback_when_nothing_configured(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> object:
        """When nothing set (unlimited), falls back to 16384 — not a stale default."""
        from engine.eval_cap import EvalCap

        evaluator.eval_cap = EvalCap(
            max_iterations=10,
            max_output_tokens=-1,  # unlimited — nothing configured
        )

        captured = []

        def capture_chat(
            messages: list, max_tokens: int, tools: object = None, temperature: float = 0.1
        ) -> object:
            captured.append(max_tokens)
            return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

        with patch.object(llm_client, "chat", capture_chat):
            evaluator.evaluate({"id": "t", "title": "unlimited", "criteria": ["x"]})

        assert captured, "chat() was never called"
        assert captured[0] == 16384, (
            f"Expected fallback max_tokens=16384 when unlimited, got {captured[0]}"
        )

    def test_max_tokens_value_set_not_corrupted(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient
    ) -> object:
        """Session budget tracked via EvalCap, per-request max_tokens always 16384."""
        from engine.eval_cap import EvalCap

        evaluator.eval_cap = EvalCap(
            max_iterations=10,
            max_output_tokens=75_000,
        )

        captured = []

        def capture_chat(
            messages: list, max_tokens: int, tools: object = None, temperature: float = 0.1
        ) -> object:
            captured.append(max_tokens)
            return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

        with patch.object(llm_client, "chat", capture_chat):
            evaluator.evaluate({"id": "t", "title": "uncorrupted", "criteria": ["x"]})

        assert captured, "chat() was never called"
        # Per-request is always 16384 — session budget of 75000 enforced via EvalCap
        assert captured[0] == 16384, (
            f"Per-request max_tokens should be 16384 (session budget 75000), got {captured[0]}"
        )
        # Verify session budget is correctly stored
        assert evaluator.eval_cap.max_output_tokens == 75_000

    # ── File scope tests ──────────────────────────────────────────

    def test_file_scope_changed_rejects_outside_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """In 'changed' scope, read_file on non-allowed file returns error."""
        evaluator._allowed_files = {"src/main.py", "tests/test_main.py", "pyproject.toml"}

        result = evaluator._tool_read_file("other/unrelated.py")
        assert "error" in result
        assert "File not in scope" in result["error"]
        assert "unrelated.py" in result["error"]

    def test_file_scope_changed_allows_allowed_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """In 'changed' scope, read_file on allowed file succeeds."""
        import os

        os.makedirs(os.path.join(tmp_workdir, "src"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "src", "main.py"), "w") as f:
            f.write("def hello(): pass\n")

        evaluator._allowed_files = {"src/main.py", "tests/test_main.py"}

        result = evaluator._tool_read_file("src/main.py")
        assert "content" in result
        assert "hello" in result["content"]

    def test_file_scope_full_allows_any_file(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """In 'full' scope (None), read_file on any file succeeds."""
        import os

        os.makedirs(os.path.join(tmp_workdir, "anywhere"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "anywhere", "deep.py"), "w") as f:
            f.write("x=1\n")

        evaluator._allowed_files = None  # full scope

        result = evaluator._tool_read_file("anywhere/deep.py")
        assert "content" in result
        assert "x=1" in result["content"]

    def test_search_pattern_respects_file_scope(
        self, evaluator: AgenticEvaluator, tmp_workdir: str
    ) -> None:
        """In 'changed' scope, search_pattern only finds results in allowed files."""
        import os

        os.makedirs(os.path.join(tmp_workdir, "src"), exist_ok=True)
        os.makedirs(os.path.join(tmp_workdir, "vendor"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "src", "main.py"), "w") as f:
            f.write("TODO: implement\n")
        with open(os.path.join(tmp_workdir, "vendor", "lib.py"), "w") as f:
            f.write("TODO: fix this\n")

        evaluator._allowed_files = {"src/main.py", "Makefile"}

        result = evaluator._tool_search_pattern("TODO")
        assert result["count"] == 1, (
            f"Expected 1 match in allowed files, got {result['count']}: {result['matches']}"
        )
        assert "src/main.py" in str(result["matches"])
        assert "vendor/lib.py" not in str(result["matches"])

    def test_file_scope_integration_with_evaluate(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> object:
        """End-to-end: evaluator with 'changed' scope works correctly."""
        import os
        import yaml
        import subprocess
        from engine.llm import LLMResponse, ToolCall

        cdir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "config.yaml"), "w") as f:
            yaml.dump({"evaluator": {"file_scope": "changed"}}, f)

        os.makedirs(os.path.join(tmp_workdir, "src"), exist_ok=True)
        with open(os.path.join(tmp_workdir, "src", "main.py"), "w") as f:
            f.write("print('ok')\n")
        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_workdir, capture_output=True)
        with open(os.path.join(tmp_workdir, "src", "main.py"), "a") as f:
            f.write("# change\n")

        captured = []

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            captured.append(len(messages))
            if len(captured) == 1:
                return LLMResponse(
                    content="checking",
                    tool_calls=[
                        ToolCall(
                            id="tc1", name="read_file", arguments={"path": "nonexistent_outside.py"}
                        )
                    ],
                )
            return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            verdict = evaluator.evaluate({"id": "t", "title": "scope test", "criteria": ["c0"]})
        assert verdict.verdict == "COMPLETE"

    def test_file_scope_default_is_full(
        self, evaluator: AgenticEvaluator, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """GR-170: without config override, file_scope defaults to 'full'.

        The old default was 'changed' — the judge could verify the diff but
        could not follow a symbol to its entrypoint. Repo-wide is now the
        default; 'changed' remains an explicit opt-out (covered in
        tests/test_judge_repo_read.py).
        """
        cfg = os.path.join(tmp_workdir, ".gitreins", "config.yaml")
        if os.path.exists(cfg):
            os.remove(cfg)

        subprocess.run(["git", "init"], cwd=tmp_workdir, capture_output=True)
        subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "init"], cwd=tmp_workdir, capture_output=True
        )

        def fake_chat(messages: list, tools: object = None, max_tokens: int = None) -> object:
            return LLMResponse(content='{"verdict":"COMPLETE","items":[],"summary":"ok"}')

        with patch.object(llm_client, "chat", side_effect=fake_chat):
            evaluator.evaluate({"id": "t", "title": "default scope", "criteria": ["c0"]})

        assert evaluator._allowed_files is None, (
            "config-less default must be full scope (None = no restriction)"
        )
        # The scope computation itself still works — it is just not the default.
        allowed = evaluator._compute_allowed_files()
        assert "src/main.py" not in allowed, "No changed files should be in scope for a clean repo"


class TestDataFileHelpers:
    """Unit tests for the DATA_FILE_PATTERNS matcher and diff filter
    (JUDGE-CONTEXT-001)."""

    @pytest.mark.parametrize(
        "path",
        [
            ".coding-hermes/board/events.jsonl",
            ".coding-hermes/tasks.md",
            "events.jsonl",
            "board/tasks.json",
            "data.parquet",
            "state.db",
            "db.sqlite",
            "backup.bak",
            "server.log",
            "bin/tool",
            "sub/bin/tool",
            "img.png",
            "photo.jpg",
            "photo.jpeg",
            "doc.pdf",
            ".git/index",
        ],
    )
    def test_data_paths_match(self, path: str) -> None:
        from engine.evaluator import _is_data_file_path

        assert _is_data_file_path(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "engine/evaluator.py",
            "main.go",
            "src/index.ts",
            "schema.sql",
            "README.md",
            "binary_search.py",  # 'bin' substring is not 'bin/' dir
            "data.jsonnet",  # suffix must match exactly
        ],
    )
    def test_code_paths_do_not_match(self, path: str) -> None:
        from engine.evaluator import _is_data_file_path

        assert _is_data_file_path(path) is False

    def test_filter_diff_text_drops_data_sections(self) -> None:
        from engine.evaluator import _filter_diff_text

        diff = (
            "diff --git a/main.py b/main.py\n"
            "index 111..222 100644\n"
            "--- a/main.py\n"
            "+++ b/main.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/.coding-hermes/board/events.jsonl b/.coding-hermes/board/events.jsonl\n"
            "index 333..444 100644\n"
            "--- a/.coding-hermes/board/events.jsonl\n"
            "+++ b/.coding-hermes/board/events.jsonl\n"
            "@@ -1 +1 @@\n"
            '-{"event": "SECRET", "pad": "xxxx"}\n'
            '+{"event": "SECRET2", "pad": "yyyy"}\n'
        )
        out = _filter_diff_text(diff)
        assert "main.py" in out
        assert "+new" in out
        assert "events.jsonl" not in out
        assert "SECRET" not in out

    def test_filter_diff_text_empty(self) -> None:
        from engine.evaluator import _filter_diff_text

        assert _filter_diff_text("") == ""


# ── TRBL-135 (AC1): judge a merge commit by its first-parent diff ────────────


def _git_run(tmp_workdir: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@t.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@t.com",
    }
    return subprocess.run(
        ["git", *args],
        cwd=tmp_workdir,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def _init_repo_and_merge(tmp_workdir: str) -> None:
    """A repo whose HEAD is a merge: base → main edit → merge of feature edit.

    The merge's own change set only exists in its first-parent diff
    (`git diff --first-parent HEAD~1 HEAD`) — `git show <merge>` prints no
    patch and the working tree is clean after the merge.
    """
    subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, check=True)
    _git_run(tmp_workdir, "config", "user.email", "test@test.com")
    _git_run(tmp_workdir, "config", "user.name", "Test")
    with open(os.path.join(tmp_workdir, "base.py"), "w") as f:
        f.write("VALUE = 1\n")
    _git_run(tmp_workdir, "add", "base.py")
    _git_run(tmp_workdir, "commit", "-q", "-m", "initial", "--no-verify")
    _git_run(tmp_workdir, "checkout", "-q", "-b", "feature")
    with open(os.path.join(tmp_workdir, "feature.py"), "w") as f:
        f.write("FEATURE_MARKER_LINE = 'wired from the worker'\n")
    _git_run(tmp_workdir, "add", "feature.py")
    _git_run(tmp_workdir, "commit", "-q", "-m", "feature", "--no-verify")
    _git_run(tmp_workdir, "checkout", "-q", "-")
    with open(os.path.join(tmp_workdir, "base.py"), "w") as f:
        f.write("VALUE = 2\n")
    _git_run(tmp_workdir, "add", "base.py")
    _git_run(tmp_workdir, "commit", "-q", "-m", "main moves on", "--no-verify")
    _git_run(tmp_workdir, "merge", "-q", "--no-ff", "--no-edit", "feature", "-m", "merge feature")


class TestMergeCommitContext:
    """_build_code_context sees a merge commit's own change set."""

    config = {"guards": {"test_mode": "diff"}}

    def test_merge_commit_prompt_carries_the_first_parent_diff(
        self,
        evaluator: AgenticEvaluator,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A merge commit's first-parent diff is IN the prompt, not empty.

        Measured pathology: merge commit fd1b52f graded with a 1146-byte
        prompt (empty `git show <merge>` diff), spending 166 iterations /
        249,160 tokens verifying wiring the prompt never contained.
        """
        monkeypatch.chdir(tmp_workdir)
        _init_repo_and_merge(tmp_workdir)

        ctx = evaluator._build_code_context(self.config)
        assert "diff --git" in ctx
        # The feature worker's change — invisible to `git show <merge>` —
        # is now IN the prompt.
        assert "FEATURE_MARKER_LINE" in ctx
        assert evaluator.context_stats["diff_source"] == "first-parent-merge"
        assert evaluator.context_stats["diff_bytes"] > 0

    def test_non_merge_commit_keeps_the_historical_working_tree_source(
        self,
        evaluator: AgenticEvaluator,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A normal checkout records diff_source=working-tree, unchanged."""
        monkeypatch.chdir(tmp_workdir)
        subprocess.run(["git", "init", "-q"], cwd=tmp_workdir, check=True)
        _git_run(tmp_workdir, "config", "user.email", "test@test.com")
        _git_run(tmp_workdir, "config", "user.name", "Test")
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello')\n")
        _git_run(tmp_workdir, "add", "main.py")
        _git_run(tmp_workdir, "commit", "-q", "-m", "initial", "--no-verify")
        with open(os.path.join(tmp_workdir, "main.py"), "w") as f:
            f.write("print('hello world')\n")

        ctx = evaluator._build_code_context(self.config)
        assert "diff --git" in ctx
        assert evaluator.context_stats["diff_source"] == "working-tree"

    def test_non_repo_directory_records_empty_diff(
        self,
        evaluator: AgenticEvaluator,
    ) -> None:
        """No git at all → stats recorded as empty, never an exception."""
        ctx = evaluator._build_code_context(self.config)
        assert ctx == ""
        assert evaluator.context_stats["diff_bytes"] == 0
        assert evaluator.context_stats["diff_source"] == "working-tree"

    def test_full_evaluate_records_prompt_bytes(
        self,
        llm_client: LLMClient,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end: the verdict carries prompt_bytes + the merge census."""
        monkeypatch.chdir(tmp_workdir)
        _init_repo_and_merge(tmp_workdir)
        # The judge's own eval cap reads this tmp repo's (absent) config —
        # give the loop an explicit cap so an ambient cap config cannot
        # trip this test for the wrong reason.
        from engine.eval_cap import EvalCap

        evaluator = AgenticEvaluator(
            llm_client, tmp_workdir, eval_cap=EvalCap(max_iterations=5, max_seconds=-1.0)
        )
        verdict_json = (
            '{"verdict":"COMPLETE","items":[{"criterion":"c","status":"PASS","detail":"e"}]}'
        )
        with patch.object(llm_client, "chat", return_value=LLMResponse(content=verdict_json)):
            verdict = evaluator.evaluate({"id": "t", "title": "T", "criteria": ["c"]})
        assert verdict.verdict == "COMPLETE"
        assert verdict.context_stats is not None
        assert verdict.context_stats["diff_source"] == "first-parent-merge"
        assert verdict.context_stats["diff_bytes"] > 0
        assert verdict.context_stats["prompt_bytes"] > len(
            "diff --git"
        )  # a real prompt was measured


class TestWallClockTimeoutVerdict:
    """A tripped wall clock is a first-class outcome, not a bare INCOMPLETE."""

    def test_time_cap_trip_yields_timeout_outcome_before_any_llm_call(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """The ceiling trips → verdict.outcome='timeout', no LLM call burned."""
        import time as _time

        from engine.eval_cap import EvalCap

        evaluator = AgenticEvaluator(
            llm_client, tmp_workdir, eval_cap=EvalCap(max_iterations=-1.0, max_seconds=300.0)
        )
        # Backdate the wall clock's start so the very first check() trips.
        with patch.object(
            evaluator.eval_cap,
            "start",
            lambda: setattr(evaluator.eval_cap, "start_time", _time.time() - 400),
        ):
            with patch.object(llm_client, "chat") as chat_mock:
                verdict = evaluator.evaluate({"id": "t", "title": "T", "criteria": ["c"]})
        assert verdict.outcome == "timeout"
        assert verdict.verdict == "INCOMPLETE"
        assert "Time cap" in verdict.summary
        # The ceiling ended the run BEFORE the judge asked the LLM anything —
        # the pathology's "verify wiring the prompt never contained" burn
        # cannot start.
        chat_mock.assert_not_called()
        # The census still answers the audit even on the timeout exit.
        assert verdict.context_stats is not None
        assert verdict.context_stats["prompt_bytes"] > 0

    def test_non_time_cap_keeps_outcome_absent(
        self, llm_client: LLMClient, tmp_workdir: str
    ) -> None:
        """An iteration-cap run is INCOMPLETE but NOT a timeout."""
        from engine.eval_cap import EvalCap

        evaluator = AgenticEvaluator(
            llm_client, tmp_workdir, eval_cap=EvalCap(max_iterations=1.0, max_seconds=-1.0)
        )
        evaluator.eval_cap.start()
        assert evaluator.eval_cap.record_llm_call(prompt_tokens=1, completion_tokens=1) is None
        trip = evaluator.eval_cap.record_llm_call(prompt_tokens=1, completion_tokens=1)
        assert trip is not None
        assert evaluator.eval_cap.trip_kind == "iterations"
        verdict = evaluator._cap_verdict(["c"], trip)
        assert verdict.outcome is None
        assert verdict.verdict == "INCOMPLETE"
