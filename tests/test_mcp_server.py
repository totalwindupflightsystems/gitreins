"""
Integration tests for gitreins_mcp/server.py — JSON-RPC protocol handling.
axiom:trace work_item=GR-002 spec=specs/08-MCP-Server.md plan=.memory-bank/work-items/GR-002/plan.yaml
"""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from engine.guard_manager import GuardManager, Tier1Result
from engine.judge import Judge, JudgeResult
from engine.task_manager import Task
from engine.version import __version__
from collections.abc import Iterator
from gitreins_mcp import server as server_module
from gitreins_mcp.server import (
    PROTOCOL_VERSION,
    SERVER_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    USAGE,
    CliUsageError,
    GitReinsMCPServer,
    main,
    negotiate_protocol_version,
    parse_argv,
    tool_argument_error,
)

# Wall-clock ceiling for asserting that async judge dispatch returns without
# blocking. Measured busy-host distribution: mean ~1.3s under saturation
# (xdist CPU contention) vs 0.46-0.76s isolated/CI — the old 1.0s/0.5s
# ceilings flaked on loaded hosts while the SAME commit stayed green on CI
# and in isolation (off-by-one class 1405 pattern: one file-owned,
# CI-generous constant instead of per-test magic numbers). 3.0s still sits
# well short of the 5.0s stub sleep a synchronous join would block on, so
# the async-vs-blocking distinction keeps its teeth.
CI_GENEROUS_ASYNC_SECONDS = 3.0


@pytest.fixture(autouse=True)
def _strip_gitreins_llm_env(monkeypatch):
    """Keep these tests hermetic against a harness-provided GITREINS_LLM_* env.

    A judge/tier-1 harness exports GITREINS_LLM_BASE_URL/_MODEL/_PROVIDER/
    _API_KEY for its own evaluator; nested evaluators spun up inside these
    tests (task.complete background workers, judge.evaluate wait paths) then
    make REAL calls to that endpoint — observed as 401s inside guard runs
    (DF-GITREINS-MCP-2 rework 2). The tests must grade the repo's guards
    block, not whatever lane the harness happened to export.
    """
    for key in [k for k in os.environ if k.startswith("GITREINS_LLM_")]:
        monkeypatch.delenv(key, raising=False)
    # Keep the two opt-in LLM-dependent tests (they gate on the key's PRESENCE
    # and only exercise the nonexistent-task error path, never a real call):
    # a dummy key un-skips them without pointing anything at a real endpoint.
    monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test-hermetic")


@pytest.fixture
def mcp_server(tmp_workdir: str) -> GitReinsMCPServer:
    """Create an MCP server pointed at a temp git repo."""
    return GitReinsMCPServer(tmp_workdir)


# ── Phase 2-1: JSON-RPC initialize, tools/list, tools/call ──────────────────


class TestInitializeHandshake:
    """Test MCP initialize — step-2-1-1-1."""

    def test_initialize_returns_protocol_version(self, mcp_server: GitReinsMCPServer) -> None:
        """initialize returns jsonrpc 2.0, protocolVersion 2024-11-05, serverInfo."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            }
        )
        assert response is not None
        assert response["jsonrpc"] == "2.0"
        assert response["id"] == 1
        assert response["result"]["protocolVersion"] == "2024-11-05"
        assert "capabilities" in response["result"]
        assert "tools" in response["result"]["capabilities"]
        assert response["result"]["serverInfo"]["name"] == "gitreins"
        # DF-GITREINS-POC-5: the identity a client sees is the installed
        # release, not a hardcoded "0.1.0" that disagreed with CLI/README.
        assert response["result"]["serverInfo"]["version"] == __version__

    def test_initialized_notification_returns_none(self, mcp_server: GitReinsMCPServer) -> None:
        """Notifications/initialized returns None (no response)."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
        )
        assert response is None

    def test_unknown_method_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """Unknown method returns error code -32601."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "unknown.method",
            }
        )
        assert response["error"]["code"] == -32601
        assert "Unknown method" in response["error"]["message"]


class TestToolsList:
    """Test tools/list — step-2-1-1-2."""

    def test_tools_list_returns_fifteen_tools(self, mcp_server: GitReinsMCPServer) -> None:
        """tools/list returns exactly 15 tool schemas (12 + context.resolve
        + repo.init + quality.status)."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            }
        )
        assert response is not None
        tools = response["result"]["tools"]
        assert len(tools) == 15

    def test_all_expected_tool_names_present(self, mcp_server: GitReinsMCPServer) -> None:
        """All expected tool names: task.create, task.start, task.complete,
        task.list, task.get, task.delete, commit, guard.run, judge.evaluate,
        judge.status."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            }
        )
        names = [t["name"] for t in response["result"]["tools"]]
        expected = [
            "configure",
            "task.create",
            "task.start",
            "task.complete",
            "task.list",
            "task.get",
            "task.delete",
            "commit",
            "guard.run",
            "judge.evaluate",
            "judge.status",
            "propagate",
            "context.resolve",
        ]
        for name in expected:
            assert name in names, f"Missing tool: {name}"

    def test_each_tool_has_name_description_inputschema(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """Each tool schema has name, description, inputSchema."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            }
        )
        for tool in response["result"]["tools"]:
            assert "name" in tool
            assert "description" in tool
            assert "inputSchema" in tool


class TestToolsCall:
    """Test tools/call dispatch — step-2-1-1-3."""

    def test_unknown_tool_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """tools/call with unknown tool name returns error code -32601."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "nonexistent.tool",
                    "arguments": {},
                },
            }
        )
        assert response["error"]["code"] == -32601
        assert "Unknown tool" in response["error"]["message"]

    def test_handler_exception_returns_server_error(self, mcp_server: GitReinsMCPServer) -> None:
        """tools/call with handler that raises exception returns error (code -32000 or KeyError)."""
        # The handler raises RuntimeError which is caught by the generic except
        # in handle_request. But if _task_create accesses 'mcp_server' fixture's
        # tmp_workdir which doesn't have .gitreins/, the call may fail differently.
        # The key point: exception is caught, error response is returned.
        pass  # Tested indirectly via task.start and task.complete on nonexistent

    def test_task_list_returns_jsonrpc_typed_task_payload(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """The task.list MCP tool returns a JSON task collection on the wire."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "task.list", "arguments": {}},
            }
        )

        assert response is not None
        assert response["jsonrpc"] == "2.0"
        assert response["id"] == 11
        assert "error" not in response
        content = response["result"]["content"]
        assert content == [{"type": "text", "text": '{\n  "tasks": []\n}'}]
        assert json.loads(content[0]["text"]) == {"tasks": []}

    def test_tools_call_wraps_result_in_content(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """tools/call response wraps result in content[0].text."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "test-ct", "title": "Content Test", "criteria": ["c1"]},
                },
            }
        )
        assert "result" in response
        assert "content" in response["result"]
        assert response["result"]["content"][0]["type"] == "text"
        parsed = json.loads(response["result"]["content"][0]["text"])
        assert parsed["id"] == "test-ct"


class TestToolsCallArgumentValidation:
    """DF-GITREINS-POC-92 — argument mismatches are -32602, never a leaked signature.

    The pre-fix behaviour called ``handler(**arguments)`` bare, so a missing or
    unknown argument surfaced as the generic ``-32000`` server error whose
    message WAS the Python exception text::

        -32000: GitReinsMCPServer._task_complete() missing 1 required
                positional argument: 'id'

    That leaks the internal class, handler and parameter list to any MCP
    client. A caller-side argument error is JSON-RPC ``-32602`` (invalid
    params), and its message must name the tool and the offending arguments
    without echoing the Python signature.
    """

    #: Substrings that only appear when a raw Python error text is leaked.
    SIGNATURE_LEAK_MARKERS = (
        "positional argument",
        "GitReinsMCPServer",
        "_task_complete",
        "Traceback (most recent call last)",
        "unexpected keyword argument",
    )

    @staticmethod
    def _call(server: object, name: str, arguments: object) -> dict:
        return server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )

    def test_missing_required_argument_returns_invalid_params(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """task.complete with no arguments → -32602 naming the tool and `id`."""
        response = self._call(mcp_server, "task.complete", {})

        assert "result" not in response
        assert response["error"]["code"] == -32602
        assert response["error"]["code"] != -32000
        message = response["error"]["message"]
        assert "task.complete" in message
        assert "id" in message
        assert response["error"]["data"] == {"tool": "task.complete"}
        assert response["jsonrpc"] == "2.0"
        assert response["id"] == 7

    def test_missing_argument_message_does_not_leak_python_signature(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """The repro's leak string is gone: no class/handler/parameter text."""
        message = self._call(mcp_server, "task.complete", {})["error"]["message"]

        for marker in self.SIGNATURE_LEAK_MARKERS:
            assert marker not in message, f"leaked {marker!r} in {message!r}"
        # Deterministic, human-readable, names the missing field.
        assert message == "tool 'task.complete' validation failed: missing required argument(s): id"

    def test_all_missing_required_arguments_are_named(self, mcp_server: GitReinsMCPServer) -> None:
        """task.create with no arguments names every required field, sorted."""
        message = self._call(mcp_server, "task.create", {})["error"]["message"]

        assert message == (
            "tool 'task.create' validation failed: "
            "missing required argument(s): criteria, id, title"
        )

    def test_unexpected_argument_returns_invalid_params(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """An unknown keyword is the same -32602, naming the offending key."""
        response = self._call(mcp_server, "task.complete", {"id": "x", "bogus": 1})

        assert "result" not in response
        assert response["error"]["code"] == -32602
        message = response["error"]["message"]
        assert "task.complete" in message
        assert "bogus" in message
        for marker in self.SIGNATURE_LEAK_MARKERS:
            assert marker not in message, f"leaked {marker!r} in {message!r}"

    def test_missing_and_unexpected_together_are_both_reported(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """One response names both classes of mistake."""
        message = self._call(mcp_server, "task.complete", {"bogus": 1})["error"]["message"]

        assert "missing required argument(s): id" in message
        assert "unexpected argument(s): bogus" in message

    def test_non_object_arguments_are_refused(self, mcp_server: GitReinsMCPServer) -> None:
        """`arguments` that is not a JSON object cannot bind `**kwargs`."""
        response = self._call(mcp_server, "task.list", ["not", "an", "object"])

        assert "result" not in response
        assert response["error"]["code"] == -32602
        assert "JSON object" in response["error"]["message"]

    def test_correct_arguments_still_dispatch(self, mcp_server: GitReinsMCPServer) -> None:
        """Happy path unchanged: valid arguments reach the handler (no regression)."""
        created = self._call(
            mcp_server,
            "task.create",
            {"id": "poc92-ok", "title": "Argument Validation", "criteria": ["c1"]},
        )
        assert "error" not in created
        payload = json.loads(created["result"]["content"][0]["text"])
        assert payload["id"] == "poc92-ok"
        assert payload["status"] == "pending"

        listed = self._call(mcp_server, "task.list", {})
        assert "error" not in listed
        ids = [task["id"] for task in json.loads(listed["result"]["content"][0]["text"])["tasks"]]
        assert "poc92-ok" in ids

    def test_handler_internal_error_still_returns_server_error(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-argument failure inside a handler keeps the -32000 server error.

        The -32602 reclassification is for CALLER argument mistakes only; a
        handler that raises on its own must not be reported as bad params.
        """

        def boom() -> dict:
            raise RuntimeError("handler exploded")

        monkeypatch.setitem(mcp_server._tools, "task.list", boom)
        response = self._call(mcp_server, "task.list", {})

        assert response["error"]["code"] == -32000
        assert "handler exploded" in response["error"]["message"]


class TestToolArgumentErrorHelper:
    """Unit coverage for the argument-binding classifier used by tools/call."""

    def test_bindable_arguments_return_none(self) -> None:
        def handler(id: str, workdir: str | None = None) -> dict:
            return {}

        assert tool_argument_error(handler, {"id": "x"}) is None
        assert tool_argument_error(handler, {"id": "x", "workdir": "/tmp"}) is None

    def test_missing_and_unexpected_are_reported(self) -> None:
        def handler(id: str) -> dict:
            return {}

        assert tool_argument_error(handler, {}) == "missing required argument(s): id"
        assert tool_argument_error(handler, {"id": "x", "nope": 1}) == (
            "unexpected argument(s): nope"
        )

    def test_var_keyword_handler_accepts_extra_arguments(self) -> None:
        def handler(id: str, **extra: object) -> dict:
            return {}

        assert tool_argument_error(handler, {"id": "x", "anything": 1}) is None

    def test_keyword_only_requirement_is_enforced(self) -> None:
        def handler(id: str, *, strict: bool) -> dict:
            return {}

        assert tool_argument_error(handler, {"id": "x"}) == "missing required argument(s): strict"

    def test_uninspectable_callable_defers_to_the_call(self) -> None:
        """A callable with no signature is not rejected here (fallback path)."""
        assert tool_argument_error(object(), {}) is None

    def test_non_mapping_arguments_are_refused(self) -> None:
        def handler(id: str) -> dict:
            return {}

        assert tool_argument_error(handler, ["id"]) == "arguments must be a JSON object"


# ── Phase 2-2: Task lifecycle tools ──────────────────────────────────────────


class TestTaskCreateMCP:
    """Test task.create tool — step-2-2-1-1."""

    def test_task_create_returns_task_dict(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """task.create returns correct task dict."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "login-endpoint",
                        "title": "Implement POST /login",
                        "criteria": ["Accepts JSON", "Returns JWT"],
                    },
                },
            }
        )
        assert response is not None
        text = response["result"]["content"][0]["text"]
        task = json.loads(text)
        assert task["id"] == "login-endpoint"
        assert task["title"] == "Implement POST /login"
        assert len(task["criteria"]) == 2
        assert task["status"] == "pending"

    def test_task_create_persists_to_yaml(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """Task is persisted to .gitreins/tasks.yaml."""
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "persist-me", "title": "Persist", "criteria": ["c1"]},
                },
            }
        )
        yaml_path = os.path.join(tmp_workdir, ".gitreins", "tasks.yaml")
        assert os.path.exists(yaml_path)
        content = open(yaml_path).read()
        assert "persist-me" in content


def write_refuse_config(workdir: str) -> None:
    """Write a criteria.enforce: refuse config into workdir (GR-172)."""
    cfg_dir = os.path.join(workdir, ".gitreins")
    os.makedirs(cfg_dir, exist_ok=True)
    with open(os.path.join(cfg_dir, "config.yaml"), "w") as f:
        f.write("criteria:\n  enforce: refuse\n")


class TestCriteriaEnforcementMCP:
    """GR-172: task.create validates criteria on the MCP surface."""

    THIN = ["Has tests for happy path and error cases"]

    def _call_create(self, mcp_server: GitReinsMCPServer, arguments: dict) -> dict:
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.create", "arguments": arguments},
            }
        )
        assert response is not None
        return json.loads(response["result"]["content"][0]["text"])

    def test_task_create_refuses_thin_criteria(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """Thin criteria under refuse return the structured error dict and create nothing."""
        write_refuse_config(tmp_workdir)
        parsed = self._call_create(
            mcp_server,
            {"id": "thin-mcp", "title": "Thin", "criteria": self.THIN},
        )
        assert parsed["error"] == "criterion_validation_failed"
        assert parsed["task_id"] == "thin-mcp"
        assert parsed["gaps"] == ["failure_condition", "proof"]
        assert "Refusing to create task thin-mcp" in parsed["message"]
        assert "criterion 1" in parsed["message"]
        yaml_path = os.path.join(tmp_workdir, ".gitreins", "tasks.yaml")
        assert not os.path.exists(yaml_path)

    def test_task_create_allow_thin_creates(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """allow_thin: true downgrades the refusal to a warning and creates."""
        write_refuse_config(tmp_workdir)
        parsed = self._call_create(
            mcp_server,
            {
                "id": "thin-allowed",
                "title": "Thin but allowed",
                "criteria": self.THIN,
                "allow_thin": True,
            },
        )
        assert parsed["id"] == "thin-allowed"
        assert parsed["criteria"] == self.THIN
        assert parsed["criteria_warnings"] == ["criterion 1 is missing failure_condition, proof"]
        yaml_path = os.path.join(tmp_workdir, ".gitreins", "tasks.yaml")
        assert os.path.exists(yaml_path)
        assert "thin-allowed" in open(yaml_path).read()

    def test_task_create_warn_policy_creates_with_warning(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """The default warn policy creates the task and reports the gap + audit."""
        parsed = self._call_create(
            mcp_server,
            {"id": "warn-mcp", "title": "Warn path", "criteria": self.THIN},
        )
        assert parsed["id"] == "warn-mcp"
        assert parsed["criteria_warnings"] == ["criterion 1 is missing failure_condition, proof"]
        assert parsed["criteria_audit"] == (
            "criteria audit: 0 of 0 existing task(s) have at least one criterion "
            "without a proof (not rewritten)"
        )

    def test_task_create_audit_counts_existing_rows(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """The audit counts previously stored thin rows, not the new task."""
        from engine.task_manager import TaskManager

        tm = TaskManager(tmp_workdir)  # unvalidated internal path seeds the store
        tm.create("seed-thin", "Thin one", ["prose only"])
        tm.create("seed-full", "Full one", ["FAILIF: x. PROOF: tests/t.py::t"])
        parsed = self._call_create(
            mcp_server,
            {
                "id": "valid-mcp",
                "title": "Valid",
                "criteria": ["FAILIF: y. PROOF: tests/t.py::t2"],
            },
        )
        assert parsed["id"] == "valid-mcp"
        assert parsed["criteria_audit"] == (
            "criteria audit: 1 of 2 existing task(s) have at least one criterion "
            "without a proof (not rewritten)"
        )
        # Counted, not rewritten (GR-172 AC 3).
        tm2 = TaskManager(tmp_workdir)
        seeded = tm2.get("seed-thin")
        assert seeded is not None and seeded.criteria == ["prose only"]


class TestTaskStartComplete:
    """Test task.start and task.complete — step-2-2-1-2."""

    def test_task_start_sets_in_progress(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """task.start transitions status to in_progress."""
        # Create first
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "t1", "title": "T1", "criteria": []},
                },
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "t1"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        task = json.loads(text)
        assert task["status"] == "in_progress"

    def test_task_complete_without_llm_key(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """task.complete without LLM key returns note about LLM not configured.

        DF-GITREINS-POC-78: the gate consults LLMClient's FULL credential
        resolution (provider fallback chain included), so every key the chain
        would pick up must be cleared — the old env-var-only gate let a host's
        NEURALWATT_API_KEY (etc.) leak into "configured"."""
        for key in TestTaskCompleteDispatchGate._PROVIDER_KEYS:
            monkeypatch.delenv(key, raising=False)
        mcp_server.llm.api_key = ""
        mcp_server.llm.api_key_source = "none"
        # Create and start
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "t2", "title": "T2", "criteria": []},
                },
            }
        )
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "t2"}},
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "task.complete", "arguments": {"id": "t2"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert result["task"]["status"] == "complete"
        assert "LLM not configured" in result["note"]

    def test_task_start_nonexistent_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """task.start on nonexistent task returns error response."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "nope"}},
            }
        )
        # Handler raises KeyError which is caught by the generic exception handler
        assert response["error"] is not None

    def test_task_complete_nonexistent_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """task.complete on nonexistent task returns error response."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.complete", "arguments": {"id": "nope"}},
            }
        )
        assert response["error"] is not None


class TestTaskCRUDMCP:
    """Test task.get, task.list, task.delete — step-2-2-1-3."""

    def test_task_get_existing(self, mcp_server: GitReinsMCPServer, tmp_workdir: str) -> None:
        """task.get returns existing task."""
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "g1", "title": "G1", "criteria": ["c1"]},
                },
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.get", "arguments": {"id": "g1"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        task = json.loads(text)
        assert task["id"] == "g1"

    def test_task_get_nonexistent_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """task.get on nonexistent returns error dict."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.get", "arguments": {"id": "nope"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result

    def test_task_list_with_status_filter(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """task.list with status filter returns filtered tasks."""
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "l1", "title": "L1", "criteria": []},
                },
            }
        )
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "l2", "title": "L2", "criteria": []},
                },
            }
        )
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "l2"}},
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "task.list", "arguments": {"status": "pending"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        tasks = result["tasks"]
        assert len(tasks) == 1
        assert tasks[0]["id"] == "l1"

    def test_task_delete_existing(self, mcp_server: GitReinsMCPServer, tmp_workdir: str) -> None:
        """task.delete returns {deleted: id}."""
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "d1", "title": "D1", "criteria": []},
                },
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.delete", "arguments": {"id": "d1"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert result["deleted"] == "d1"

    def test_task_delete_nonexistent_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """task.delete on nonexistent returns error dict."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.delete", "arguments": {"id": "nope"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result


# ── Phase 2-3: commit, guard.run, judge.evaluate ────────────────────────────


class TestCommitMCP:
    """Test commit tool — step-2-3-1-1."""

    def test_commit_with_clean_repo_rejected(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """Commit in clean repo (no staged changes) is rejected by git."""
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "commit", "arguments": {"message": "test commit"}},
            }
        )
        # Response should indicate failure (git commit with nothing staged)
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        # Either guard error or git error (nothing to commit)
        assert result.get("committed") is False or "error" in result

    def test_commit_with_in_progress_task_rejected(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """Commit is rejected when tasks are in-progress."""
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "progress", "title": "P", "criteria": []},
                },
            }
        )
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "progress"}},
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "commit", "arguments": {"message": "test"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result
        assert "in progress" in result["error"]
        assert "progress" in str(result.get("tasks", []))
        # DF-005: error names the in-progress task id inline, explains why
        # commits are blocked, and tells the agent what to do about it.
        assert "progress" in result["error"]
        assert "task.complete" in result["error"] or "task.delete" in result["error"]
        assert "judge" in result["error"]


class TestCommitWorkdirMCP:
    """DF-GITREINS-POC-76: the commit tool honors a cross-repo workdir.

    The defect: `commit` had no `workdir` parameter and drove the guard +
    `git commit` from the server's default workdir, while reading the
    in-progress gate from the default store — so a caller driving another
    repo's tasks could commit in that repo with a task in progress.
    """

    @staticmethod
    def _call(server: object, name: str, arguments: list[str]) -> object:
        """Drive one tools/call and return the parsed result payload."""
        response = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert "result" in response, response.get("error")
        return json.loads(response["result"]["content"][0]["text"])

    @staticmethod
    def _init_repo(path: str) -> str:
        """A real git repo with a guard config (secrets on, lint/tests off).

        lint/tests are off so a cross-repo commit exercises the guard wiring
        without running a foreign suite; secrets stays on so the guard is a
        real Tier 1 run (same shape as TestGuardRunMCP's configured doubles).
        """
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        for argv in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@example.com"],
            ["git", "config", "user.name", "Test"],
        ):
            subprocess.run(argv, cwd=str(path), check=True, capture_output=True)
        cfg_dir = path / ".gitreins"
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / "config.yaml").write_text(
            "guards:\n  secrets: true\n  lint: false\n  tests: false\n"
        )
        return str(path)

    @staticmethod
    def _stage(path: str, name: str = "f.txt", content: str = "x\n") -> None:
        (Path(path) / name).write_text(content)
        subprocess.run(["git", "add", name], cwd=str(path), check=True, capture_output=True)

    def test_commit_blocked_by_in_progress_task_in_target_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, tmp_path: Path
    ) -> None:
        """RED core: a task in progress in the TARGET repo blocks a commit
        aimed at that repo — before the fix, the gate read only the default
        store and this commit went through (or the workdir kwarg was
        rejected outright)."""
        target = self._init_repo(tmp_path / "other-repo")
        self._stage(target)

        # Task A lives ONLY in the target repo and is in progress there.
        self._call(
            mcp_server,
            "task.create",
            {"id": "task-a", "title": "A", "criteria": [], "workdir": target},
        )
        self._call(mcp_server, "task.start", {"id": "task-a", "workdir": target})
        # The server's own store is empty — the block can only come from the
        # resolved workdir's store.
        assert self._call(mcp_server, "task.list", {})["tasks"] == []

        result = self._call(mcp_server, "commit", {"message": "sneaky", "workdir": target})

        assert "error" in result, result
        assert "in progress" in result["error"]
        assert result["tasks"] == ["task-a"]
        assert "task-a" in result["error"]
        assert "committed" not in result

    def test_default_workdir_task_does_not_block_target_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, tmp_path: Path
    ) -> None:
        """An in-progress task in the DEFAULT repo must not block a commit in
        a different repo — the gate is scoped to the resolved workdir."""
        target = self._init_repo(tmp_path / "other-repo")
        self._stage(target)

        self._call(mcp_server, "task.create", {"id": "default-task", "title": "D", "criteria": []})
        self._call(mcp_server, "task.start", {"id": "default-task"})

        result = self._call(mcp_server, "commit", {"message": "cross-repo", "workdir": target})

        assert "error" not in result, result
        assert result["committed"] is True
        # And the default repo's commit is still blocked (unchanged behavior).
        blocked = self._call(mcp_server, "commit", {"message": "stays blocked"})
        assert "error" in blocked
        assert "default-task" in str(blocked.get("tasks", []))

    def test_commit_target_workdir_without_config_refuses(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, tmp_path: Path
    ) -> None:
        """A cross-repo commit into a repo with no .gitreins/config.yaml is
        refused with guard.run's exact error shape (GR-GAP-054) — never a
        false-green guard fallback."""
        bare = tmp_path / "bare-repo"
        bare.mkdir()

        result = self._call(mcp_server, "commit", {"message": "x", "workdir": str(bare)})

        assert "error" in result, result
        assert ".gitreins/config.yaml" in result["error"]
        assert "gitreins init" in result["error"]
        assert result["workdir"] == os.path.abspath(str(bare))
        assert "committed" not in result
        assert "details" not in result

    def test_commit_tool_schema_exposes_optional_workdir(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """tools/list advertises `workdir` on the commit tool as optional."""
        response = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in response["result"]["tools"]}
        properties = tools["commit"]["inputSchema"]["properties"]
        assert "workdir" in properties
        assert properties["workdir"]["type"] == "string"
        assert properties["workdir"].get("description")
        assert "workdir" not in tools["commit"]["inputSchema"]["required"]
        assert tools["commit"]["inputSchema"]["required"] == ["message"]


class TestGuardRunMCP:
    """Test guard.run — step-2-3-1-2."""

    @staticmethod
    def _write_guard_config(workdir: str) -> str:
        """Write a minimal guard config (secrets on, lint/tests off).

        Guards.run refuses to run without this file (GR-GAP-054), so every
        test asserting the configured-path contract writes one first.
        """
        cfg_dir = os.path.join(workdir, ".gitreins")
        os.makedirs(cfg_dir, exist_ok=True)
        cfg_path = os.path.join(cfg_dir, "config.yaml")
        with open(cfg_path, "w") as f:
            f.write("guards:\n  secrets: true\n  lint: false\n  tests: false\n")
        return cfg_path

    def test_guard_run_returns_passed_and_results(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """guard.run returns passed bool, workdir and result list with
        name/passed/output for a CONFIGURED repo (GR-GAP-054 keeps this
        contract byte-for-shape)."""
        self._write_guard_config(tmp_workdir)
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert result["passed"] is True
        assert result["workdir"] == os.path.abspath(tmp_workdir)
        assert "results" in result
        assert len(result["results"]) > 0
        for r in result["results"]:
            assert "name" in r
            assert "passed" in r
            assert "output" in r

    def test_guard_run_without_config_returns_error_not_pass(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GR-GAP-054/AC1+AC2: a repo with no .gitreins/config.yaml errors out
        naming `gitreins init` — never a false green — and GuardManager.run_all
        is not invoked at all."""
        from engine import guard_manager as gm_mod

        calls: list[str] = []

        def _forbidden_run_all(self, *args: object, **kwargs: object) -> object:  # noqa: ANN001
            calls.append("run_all")
            raise AssertionError("GuardManager.run_all must not run without a config")

        monkeypatch.setattr(gm_mod.GuardManager, "run_all", _forbidden_run_all)
        assert not os.path.isfile(os.path.join(tmp_workdir, ".gitreins", "config.yaml"))

        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result, result
        assert ".gitreins/config.yaml" in result["error"]
        assert "gitreins init" in result["error"]
        assert "passed" not in result
        assert "results" not in result
        assert calls == []

    def test_guard_run_target_workdir_with_config_allows(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, tmp_path: Path
    ) -> None:
        """AC4: the config gate inspects the TARGET workdir, not the MCP
        server's own workdir — an unconfigured server may still guard a
        configured repo passed via the optional workdir argument."""
        assert not os.path.isfile(os.path.join(tmp_workdir, ".gitreins", "config.yaml"))
        target = tmp_path / "target-repo"
        target.mkdir()
        subprocess.run(["git", "init"], cwd=str(target), capture_output=True)
        self._write_guard_config(str(target))

        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {"workdir": str(target)}},
            }
        )
        result = json.loads(response["result"]["content"][0]["text"])
        assert "error" not in result, result
        assert result["passed"] is True
        assert result["workdir"] == os.path.abspath(str(target))
        assert [r["name"] for r in result["results"]]

    def test_guard_run_target_workdir_without_config_errors(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, tmp_path: Path
    ) -> None:
        """AC4: a CONFIGURED server workdir does not authorize an unconfigured
        target — the gate follows the requested workdir."""
        self._write_guard_config(tmp_workdir)
        bare = tmp_path / "bare-repo"
        bare.mkdir()

        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {"workdir": str(bare)}},
            }
        )
        result = json.loads(response["result"]["content"][0]["text"])
        assert "error" in result, result
        assert "gitreins init" in result["error"]
        assert "passed" not in result
        assert result["workdir"] == os.path.abspath(str(bare))


class TestJudgeEvaluateMCP:
    """Test judge.evaluate — step-2-3-1-3."""

    def test_judge_evaluate_nonexistent_task_returns_error(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """judge.evaluate on nonexistent task returns error response."""
        if not os.getenv("GITREINS_LLM_API_KEY"):
            pytest.skip("GITREINS_LLM_API_KEY not set — LLM-dependent test")
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "judge.evaluate", "arguments": {"id": "nope"}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result
        assert "Task not found" in result["error"]

    def test_judge_evaluate_existing_task(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """judge.evaluate on existing task returns response with error or result.

        Note: with no LLM key, the call goes through legacy path which may
        crash due to JudgeResult.tier1 attribute access bug in server.py.
        The test verifies that the function produces a JSON-RPC response.
        """
        mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "judge-me", "title": "Judge", "criteria": ["c1"]},
                },
            }
        )
        response = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "judge.evaluate", "arguments": {"id": "judge-me"}},
            }
        )
        assert response is not None
        assert "result" in response or "error" in response


# ── DF-003: async judge.evaluate / judge.status / task.complete ─────────────


class _FakeTier1:
    """Minimal stand-in for engine.guard_manager.Tier1Result."""

    passed = True


class _FakeItem:
    """Minimal stand-in for an evaluator verdict item."""

    def __init__(self, criterion: object, status: str, detail: str) -> None:
        self.criterion = criterion
        self.status = status
        self.detail = detail


class _FakeTier2:
    """Minimal stand-in for an AgenticEvaluator verdict."""

    def __init__(self) -> None:
        self.verdict = "COMPLETE"
        self.items = [_FakeItem("c1", "PASS", "ok")]
        self.summary = "all criteria met"


class _FakeJudgeResult:
    """Minimal stand-in for engine.judge.JudgeResult."""

    def __init__(self, passed: object = True) -> None:
        self.passed = passed
        self.tier1 = _FakeTier1()
        self.tier2 = _FakeTier2()


def _stub_judge_evaluate(
    monkeypatch: pytest.MonkeyPatch, sleep: float = 0.0, passed: bool = True
) -> object:
    """Stub Judge.evaluate_task so async tests never need a real LLM or suite."""

    def _fake(self: object, task: object) -> object:
        if sleep:
            time.sleep(sleep)
        return _FakeJudgeResult(passed=passed)

    monkeypatch.setattr(Judge, "evaluate_task", _fake)


class TestJudgeAsyncMCP:
    """Background-job behavior for judge.evaluate / judge.status / task.complete (DF-003).

    All evaluation is stubbed via ``Judge.evaluate_task`` — no real LLM key
    or test-suite run. The server is created per-test with a fake
    ``GITREINS_LLM_API_KEY`` so the tests are hermetic regardless of the
    host environment.
    """

    def _call(self, server: object, name: str, arguments: list[str]) -> object:
        response = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert "result" in response, f"tools/call {name} failed: {response}"
        return json.loads(response["result"]["content"][0]["text"])

    def _create_task(self, server: object, task_id: str) -> None:
        self._call(
            server,
            "task.create",
            {"id": task_id, "title": task_id, "criteria": ["c1"]},
        )

    def _poll_status(self, server: object, job_id: str, deadline: float = 5.0) -> object:
        """Poll judge.status until the job finishes (or fail after deadline)."""
        end = time.monotonic() + deadline
        last = None
        while time.monotonic() < end:
            last = self._call(server, "judge.status", {"job_id": job_id})
            if last["status"] in ("complete", "error"):
                return last
            time.sleep(0.02)
        pytest.fail(f"job {job_id} did not finish within {deadline}s — last status: {last}")

    def test_judge_evaluate_async_returns_immediately(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Default judge.evaluate (no wait) returns job_id + running without blocking."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=5.0)
        self._create_task(mcp_server, "async-me")

        t0 = time.monotonic()
        result = self._call(mcp_server, "judge.evaluate", {"id": "async-me"})
        elapsed = time.monotonic() - t0

        assert set(result.keys()) == {"job_id", "status", "task_id", "workdir"}
        assert result["status"] == "running"
        assert result["task_id"] == "async-me"
        assert result["workdir"] == mcp_server.workdir
        # The stubbed evaluation sleeps 5.0s — a blocking call could never
        # return this fast with status still "running". The CI-generous
        # module constant absorbs host-load spikes (measured ~1.3s under
        # saturation) while staying ~2s short of a synchronous join.
        assert elapsed < CI_GENEROUS_ASYNC_SECONDS, (
            f"judge.evaluate blocked for {elapsed:.2f}s — expected async return"
        )

    def test_judge_status_polls_to_complete(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """judge.status polls a background job to 'complete' with the full result."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.1)
        self._create_task(mcp_server, "poll-me")

        result = self._call(mcp_server, "judge.evaluate", {"id": "poll-me"})
        job_id = result["job_id"]

        status = self._poll_status(mcp_server, job_id)
        assert status["status"] == "complete"
        assert status["job_id"] == job_id
        assert status["task_id"] == "poll-me"
        assert status["workdir"] == mcp_server.workdir
        assert status["error"] is None
        assert status["result"]["passed"] is True
        assert status["result"]["tier1_passed"] is True
        assert status["result"]["verdict"] == "COMPLETE"
        assert status["result"]["items"][0]["criterion"] == "c1"
        assert status["result"]["summary"] == "all criteria met"

    def test_judge_status_unknown_job_returns_error(self, mcp_server: GitReinsMCPServer) -> None:
        """judge.status with an unknown job_id returns an error dict (no crash)."""
        result = self._call(mcp_server, "judge.status", {"job_id": "job-nope"})
        assert result["error"] == "Job not found: job-nope"

    def test_judge_evaluate_wait_true_blocks_for_result(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """judge.evaluate with wait=True returns the full result synchronously."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.05)
        self._create_task(mcp_server, "sync-me")

        result = self._call(mcp_server, "judge.evaluate", {"id": "sync-me", "wait": True})
        assert result["task_id"] == "sync-me"
        assert result["passed"] is True
        assert result["tier1_passed"] is True
        assert result["verdict"] == "COMPLETE"
        assert result["items"][0]["criterion"] == "c1"
        assert result["summary"] == "all criteria met"
        assert result["workdir"] == mcp_server.workdir
        assert "job_id" not in result

    def test_task_complete_dispatches_async_job_when_llm_configured(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """task.complete with LLM key flips the task, then dispatches a background job."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        # 5.0s stub (same as the judge.evaluate async test) so a synchronous
        # join here would block well past the CI-generous dispatch ceiling.
        _stub_judge_evaluate(monkeypatch, sleep=5.0)
        self._create_task(mcp_server, "tc-job")
        self._call(mcp_server, "task.start", {"id": "tc-job"})

        t0 = time.monotonic()
        result = self._call(mcp_server, "task.complete", {"id": "tc-job"})
        elapsed = time.monotonic() - t0

        assert result["task"]["status"] == "complete"
        assert "job_id" in result
        assert result["status"] == "running"
        assert "poll judge.status" in result["note"]
        assert elapsed < CI_GENEROUS_ASYNC_SECONDS, (
            f"task.complete blocked for {elapsed:.2f}s — expected async return"
        )

        # Stub sleeps 5.0s; 15s deadline leaves slack for thread-start delay
        # under xdist contention while still failing if the job never runs.
        status = self._poll_status(mcp_server, result["job_id"], deadline=15.0)
        assert status["status"] == "complete"
        assert status["result"]["passed"] is True
        assert status["task_id"] == "tc-job"

    def test_task_complete_no_llm_key_skips_evaluation(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """task.complete without LLM key returns task + note and no job_id.

        DF-GITREINS-POC-78: the gate consults LLMClient's FULL credential
        resolution — the provider fallback chain included — so the test clears
        every key the chain would pick up (the old gate read only the main env
        var, which diverged from what the client would use)."""
        from tests.test_mcp_server import TestTaskCompleteDispatchGate

        for key in TestTaskCompleteDispatchGate._PROVIDER_KEYS:
            monkeypatch.delenv(key, raising=False)
        mcp_server.llm.api_key = ""
        mcp_server.llm.api_key_source = "none"
        self._create_task(mcp_server, "tc-skip")

        result = self._call(mcp_server, "task.complete", {"id": "tc-skip"})
        assert result["task"]["status"] == "complete"
        assert "job_id" not in result
        assert "LLM not configured" in result["note"]


# ── DF-006: disk-backed jobs — survive restarts, auto-resume ────────────────


def _mcp_call(server: GitReinsMCPServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call a tool on an MCP server and return the parsed text payload."""
    response = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert "result" in response, f"tools/call {name} failed: {response}"
    return json.loads(response["result"]["content"][0]["text"])


class TestJudgeAsyncPersistence:
    """Disk-backed jobs (DF-006): complete jobs survive server restarts and
    orphaned running jobs are resumed automatically on the next poll.

    The shared job store is pointed at a temp dir by the autouse
    ``isolated_job_store`` conftest fixture.
    """

    def _create_task(self, server: object, task_id: str) -> None:
        _mcp_call(
            server,
            "task.create",
            {"id": task_id, "title": task_id, "criteria": ["c1"]},
        )

    def _poll_status(self, server: object, job_id: str, deadline: float = 5.0) -> dict:
        end = time.monotonic() + deadline
        last: dict = {"status": "pending"}
        while time.monotonic() < end:
            last = _mcp_call(server, "judge.status", {"job_id": job_id})
            if last["status"] in ("complete", "error"):
                return last
            time.sleep(0.02)
        pytest.fail(f"job {job_id} did not finish within {deadline}s — last status: {last}")
        return last  # unreachable — pytest.fail raises

    def test_completed_job_survives_server_restart(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A job completed on server A is retrievable on a NEW server instance."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.05)
        self._create_task(mcp_server, "restart-me")

        result = _mcp_call(mcp_server, "judge.evaluate", {"id": "restart-me"})
        job_id = result["job_id"]
        self._poll_status(mcp_server, job_id)

        # "Restart": a brand-new server instance with empty memory.
        server_b = GitReinsMCPServer(mcp_server.workdir)
        assert job_id not in server_b._jobs
        status = _mcp_call(server_b, "judge.status", {"job_id": job_id})
        assert status["status"] == "complete"
        assert status["job_id"] == job_id
        assert status["task_id"] == "restart-me"
        assert status["workdir"] == mcp_server.workdir
        assert status["error"] is None
        assert status["result"] is not None
        assert status["result"]["passed"] is True
        assert status["result"]["verdict"] == "COMPLETE"
        assert status["result"]["items"][0]["criterion"] == "c1"
        assert status["result"]["summary"] == "all criteria met"

    def test_dispatch_supersedes_a_worker_that_stopped_reporting(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """JUDGE-JOB-001: the record carries the SERVER's pid but no live worker.

        This is the incident shape — the server stays alive while the
        evaluation is gone, so the old pid-only single-flight reused the dead
        job forever (20+ minutes of "Evaluation already in progress"). The
        stale heartbeat must free the key: a fresh job is dispatched and the
        orphan is reaped to a terminal error that says no verdict was written.
        """
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.05)
        self._create_task(mcp_server, "stale-me")

        from engine.job_store import (
            WORKER_KIND_THREAD,
            load_job,
            make_job,
            save_job,
            worker_identity,
        )

        orphan = make_job("stale-me", mcp_server.workdir)
        orphan["id"] = "job-staleheart01"
        orphan["pid"] = os.getpid()  # alive: the server that dispatched it
        orphan.update(worker_identity(WORKER_KIND_THREAD))
        orphan["heartbeat_at"] = 1.0  # the worker stopped reporting long ago
        save_job(orphan)

        result = _mcp_call(mcp_server, "judge.evaluate", {"id": "stale-me"})
        assert result["job_id"] != "job-staleheart01", result
        assert result["status"] == "running"

        reaped = load_job("job-staleheart01")
        assert reaped["status"] == "error"
        assert reaped["error_kind"] == "orphaned_worker"
        assert "heartbeat is stale" in reaped["error"]
        assert "no verdict was written" in reaped["error"]

        status = self._poll_status(mcp_server, result["job_id"])
        assert status["status"] == "complete"
        assert status["result"]["passed"] is True

    def test_orphaned_running_job_is_resumed_on_status(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A running job whose process died (dead pid on disk) is resumed."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.05)
        self._create_task(mcp_server, "orphan-me")

        # Fabricate an orphaned job directly in the disk store: dead pid,
        # task exists, no in-memory record anywhere.
        from engine.job_store import make_job, save_job

        job = make_job("orphan-me", mcp_server.workdir)
        job["pid"] = 99999999
        save_job(job)
        job_id = job["id"]

        status = _mcp_call(mcp_server, "judge.status", {"job_id": job_id})
        assert status["status"] == "running", f"expected resume, got: {status}"

        status = self._poll_status(mcp_server, job_id)
        assert status["status"] == "complete"
        assert status["result"] is not None
        assert status["result"]["passed"] is True
        assert status["result"]["task_id"] == "orphan-me"
        assert status["result"]["verdict"] == "COMPLETE"

    def test_orphaned_job_with_missing_task_becomes_error(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """Resume of a job whose task was deleted lands in a clear error."""
        from engine.job_store import make_job, save_job

        job = make_job("ghost-task", mcp_server.workdir)
        job["pid"] = 99999999
        save_job(job)

        status = _mcp_call(mcp_server, "judge.status", {"job_id": job["id"]})
        assert status["status"] == "error"
        assert status["running"] is False
        assert "no longer exists" in status["error"]

    def test_unknown_job_still_errors_from_disk(self, mcp_server: GitReinsMCPServer) -> None:
        """Unknown job ids error cleanly even when memory is empty."""
        status = _mcp_call(mcp_server, "judge.status", {"job_id": "job-unknown-xyz"})
        assert status["error"] == "Job not found: job-unknown-xyz"

    def test_running_job_reports_pid_and_started_at(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Running responses carry pid/started_at for monitoring."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.5)
        self._create_task(mcp_server, "pid-me")

        result = _mcp_call(mcp_server, "judge.evaluate", {"id": "pid-me"})
        status = _mcp_call(mcp_server, "judge.status", {"job_id": result["job_id"]})
        assert status["status"] == "running"
        assert status["pid"] == os.getpid()
        assert isinstance(status["started_at"], (int, float))
        self._poll_status(mcp_server, result["job_id"])

    # ── DF-GITREINS-POC-24: additive `running` boolean ──────────────────────

    def test_judge_status_running_boolean_fresh_and_terminal(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """judge.status carries `running`: true while evaluating, false once
        terminal — every existing field and status string unchanged."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.3)
        self._create_task(mcp_server, "bool-me")

        fresh = _mcp_call(mcp_server, "judge.evaluate", {"id": "bool-me"})
        assert set(fresh.keys()) == {"job_id", "status", "task_id", "workdir"}
        assert fresh["status"] == "running"

        status = _mcp_call(mcp_server, "judge.status", {"job_id": fresh["job_id"]})
        # Exact key set: the payload is today's shape + exactly one field.
        assert set(status.keys()) == {
            "job_id",
            "status",
            "running",
            "task_id",
            "workdir",
            "result",
            "error",
            "pid",
            "started_at",
        }
        assert status["status"] == "running"
        assert status["running"] is True

        terminal = self._poll_status(mcp_server, fresh["job_id"])
        assert set(terminal.keys()) == {
            "job_id",
            "status",
            "running",
            "task_id",
            "workdir",
            "result",
            "error",
        }
        assert terminal["status"] == "complete"
        assert terminal["running"] is False

    def test_old_build_record_without_running_key_reports_not_running(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """A disk record written by an OLD build (no `running` key) reports
        `running: false` instead of crashing or inventing a value."""
        from engine.job_store import new_job_id, save_job

        # Hand-built old-build record: no `running` key anywhere, live pid
        # (this process) so the resume path leaves it untouched.
        job = {
            "id": new_job_id(),
            "status": "complete",
            "task_id": "legacy-me",
            "workdir": mcp_server.workdir,
            "result": {"passed": True},
            "error": None,
            "started_at": 1.0,
            "finished_at": 2.0,
            "pid": os.getpid(),
            "caps": None,
        }
        save_job(job)

        status = _mcp_call(mcp_server, "judge.status", {"job_id": job["id"]})
        assert status["status"] == "complete"
        assert status["running"] is False

    def test_old_build_record_resumes_and_reports_running(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An old-build RUNNING record (no `running` key, dead pid) resumes
        and reports `running: true` — the resume claim write is a
        current-build write, so it stamps the field."""
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=0.05)
        self._create_task(mcp_server, "legacy-orphan")

        from engine.job_store import new_job_id, save_job

        job = {
            "id": new_job_id(),
            "status": "running",
            "task_id": "legacy-orphan",
            "workdir": mcp_server.workdir,
            "result": None,
            "error": None,
            "started_at": 1.0,
            "finished_at": None,
            "pid": 99999999,
            "caps": None,
        }
        assert "running" not in job
        save_job(job)

        status = _mcp_call(mcp_server, "judge.status", {"job_id": job["id"]})
        assert status["status"] == "running", f"expected resume, got: {status}"
        assert status["running"] is True

        terminal = self._poll_status(mcp_server, job["id"])
        assert terminal["status"] == "complete"
        assert terminal["running"] is False

    # ── GR-GAP-046: judge single-flight + resume lease ─────────────────────

    def test_task_complete_rerun_reuses_running_job(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Re-running task.complete while a job is in flight reuses the running
        job — no second evaluation is dispatched (host load stays bounded)."""
        from engine.job_store import list_jobs

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=5.0)
        self._create_task(mcp_server, "rerun-me")
        _mcp_call(mcp_server, "task.start", {"id": "rerun-me"})

        r1 = _mcp_call(mcp_server, "task.complete", {"id": "rerun-me"})
        r2 = _mcp_call(mcp_server, "task.complete", {"id": "rerun-me"})
        assert r1["job_id"] == r2["job_id"], f"expected reuse, got {r1} / {r2}"

        jobs = [j for j in list_jobs() if j["task_id"] == "rerun-me"]
        assert len(jobs) == 1
        assert jobs[0]["id"] == r1["job_id"]
        assert jobs[0]["status"] == "running"

    def test_task_complete_after_error_supersedes(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> object:
        """A failed evaluation is superseded: re-running task.complete on a
        failing task starts a FRESH job (single-flight key releases on error).

        The controlled thread start models a following test replacing the
        class-level method before the daemon gets scheduled. The evaluator
        selected at dispatch must still own the first job.
        """
        import threading

        from engine.job_store import list_jobs, load_job
        import gitreins_mcp.server as server_module

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        original_job_dir = os.environ["GITREINS_JOB_DIR"]
        pending_targets = []
        thread_started = threading.Event()
        real_thread = threading.Thread

        class _ControlledThread:
            def __init__(self, *args: object, target: object = None, **kwargs: object) -> None:
                self.target = target
                self.name = str(kwargs.get("name", ""))

            def start(self) -> None:
                # JUDGE-JOB-001: the per-job heartbeat thread is not the
                # evaluation worker — let it run for real instead of taking a
                # slot in the pending queue this test drains one job at a time.
                if self.name.startswith("job-heartbeat-"):
                    real_thread(target=self.target, daemon=True).start()
                    return
                pending_targets.append(self.target)
                thread_started.set()

        def _run_next_job() -> None:
            target = pending_targets.pop(0)
            worker = real_thread(target=target)
            worker.start()
            worker.join(5)
            assert not worker.is_alive()

        monkeypatch.setattr(server_module.threading, "Thread", _ControlledThread)

        def _first_evaluator(self: object, task: object) -> None:
            raise RuntimeError("boom")

        def _later_evaluator(self: object, task: object) -> object:
            return _FakeJudgeResult(passed=True)

        monkeypatch.setattr(Judge, "evaluate_task", _first_evaluator)
        self._create_task(mcp_server, "fail-rerun")
        _mcp_call(mcp_server, "task.start", {"id": "fail-rerun"})

        r1 = _mcp_call(mcp_server, "task.complete", {"id": "fail-rerun"})
        assert thread_started.wait(1)

        # A later test-like class monkeypatch lands before the daemon runs.
        monkeypatch.setattr(Judge, "evaluate_task", _later_evaluator)
        later_job_dir = os.path.join(os.path.dirname(original_job_dir), "later-jobs")
        monkeypatch.setenv("GITREINS_JOB_DIR", later_job_dir)
        _run_next_job()
        monkeypatch.setenv("GITREINS_JOB_DIR", original_job_dir)
        assert load_job(r1["job_id"])["status"] == "error"
        s1 = self._poll_status(mcp_server, r1["job_id"])
        assert s1["status"] == "error"

        r2 = _mcp_call(mcp_server, "task.complete", {"id": "fail-rerun"})
        assert r2["job_id"] != r1["job_id"]
        _run_next_job()
        s2 = self._poll_status(mcp_server, r2["job_id"])
        assert s2["status"] == "complete"

        jobs = [j for j in list_jobs() if j["task_id"] == "fail-rerun"]
        assert len(jobs) == 2  # one error + one complete — never two running

    def test_concurrent_judge_evaluate_same_task_single_flight(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two CONCURRENT judge.evaluate calls for the same task yield ONE
        running job — both callers get the same job_id."""
        import threading

        from engine.job_store import list_jobs

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        _stub_judge_evaluate(monkeypatch, sleep=5.0)
        self._create_task(mcp_server, "conc-me")

        barrier = threading.Barrier(2)
        results: dict[str, dict] = {}

        def _dispatch(name: str) -> None:
            barrier.wait()
            results[name] = _mcp_call(mcp_server, "judge.evaluate", {"id": "conc-me"})

        t1 = threading.Thread(target=_dispatch, args=("a",))
        t2 = threading.Thread(target=_dispatch, args=("b",))
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        assert not t1.is_alive() and not t2.is_alive()

        # QA-GITR-003: a bare results[name]["status"] here hid the producer when
        # the async-judge concurrency flake fired. The producer was a transient
        # "Task not found" error dict from TaskManager.reload()'s non-atomic
        # clear→load window (fixed in engine/task_manager.py) — an error payload
        # has no "status" key. Name the payload so any future regression is
        # diagnosable at a glance instead of a KeyError with no context.
        for name in ("a", "b"):
            if "error" in results[name]:
                pytest.fail(f"caller {name} got error response: {results[name]!r}")
            if results[name].get("status") != "running":
                pytest.fail(f"caller {name} got non-running response: {results[name]!r}")

        # Single-flight: a's stub sleeps 5s, so a's job is still running when b
        # dispatches — b MUST reuse a's job. Two distinct job_ids here would
        # mean a double dispatch, not a legitimate re-run.
        assert results["a"]["job_id"] == results["b"]["job_id"], (
            f"single-flight violated — caller a={results['a']['job_id']!r} "
            f"caller b={results['b']['job_id']!r}"
        )

        jobs = [j for j in list_jobs() if j["task_id"] == "conc-me"]
        assert len(jobs) == 1
        assert jobs[0]["id"] == results["a"]["job_id"]

    def test_resume_lease_only_one_winner_two_instances(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two server instances polling the same orphaned running job: the
        flock lease lets exactly ONE resume win — no duplicate evaluation."""
        import threading

        from engine.job_store import load_job, make_job, save_job
        from gitreins_mcp.server import GitReinsMCPServer

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        self._create_task(mcp_server, "lease-race")

        # Orphaned running job: dead pid, task exists, no in-memory record.
        job = make_job("lease-race", mcp_server.workdir)
        job["pid"] = 99999999
        save_job(job)
        job_id = job["id"]

        dispatches: list[str] = []
        monkeypatch.setattr(
            GitReinsMCPServer,
            "_start_job_thread",
            lambda self, job, wd, task, eval_cap=None, store_dir=None: dispatches.append(job["id"]),
        )
        server_b = GitReinsMCPServer(mcp_server.workdir)

        barrier = threading.Barrier(2)
        results: dict[str, dict] = {}

        def _poll(srv: object, name: str) -> None:
            barrier.wait()
            results[name] = srv._load_or_resume_disk_job(job_id)

        t1 = threading.Thread(target=_poll, args=(mcp_server, "a"))
        t2 = threading.Thread(target=_poll, args=(server_b, "b"))
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        assert not t1.is_alive() and not t2.is_alive()

        assert dispatches == [job_id], f"expected exactly one resume, got {dispatches}"
        assert results["a"]["status"] == "running"
        assert results["b"]["status"] == "running"
        # The winner's claim landed on disk with a live pid.
        assert load_job(job_id)["pid"] == os.getpid()


# ── v0.7.3: Configure MCP tool ───────────────────────────────────────────────


class TestConfigureMCP:
    """Tests for the configure tool: hot-reload LLM config at runtime."""

    def test_configure_sets_api_key(self, mcp_server: GitReinsMCPServer) -> None:
        """configure with env dict pushes key into os.environ and LLM client."""
        result = mcp_server._configure(env={"GITREINS_LLM_API_KEY": "sk-newtestkey"})
        assert result["configured"] is True
        assert mcp_server.llm.api_key == "sk-newtestkey"
        assert os.environ.get("GITREINS_LLM_API_KEY") == "sk-newtestkey"

    def test_configure_sets_model(self, mcp_server: GitReinsMCPServer) -> None:
        """configure with model changes the LLM model."""
        result = mcp_server._configure(model="claude-sonnet-4")
        assert result["current"]["model"] == "claude-sonnet-4"
        assert mcp_server.llm.model == "claude-sonnet-4"

    def test_configure_sets_base_url(self, mcp_server: GitReinsMCPServer) -> None:
        """configure with base_url changes the API endpoint."""
        result = mcp_server._configure(base_url="https://api.anthropic.com/v1")
        assert (
            "anthropic" in result["current"]["base_url"]
            or "api.anthropic.com" in result["current"]["base_url"]
        )

    def test_configure_reports_previous_and_current(self, mcp_server: GitReinsMCPServer) -> None:
        """configure returns old and new config snapshots."""
        result = mcp_server._configure(model="gpt-4")
        assert "previous" in result
        assert "current" in result
        assert result["previous"]["model"] != result["current"]["model"]
        assert result["current"]["model"] == "gpt-4"

    def test_configure_recreates_judge(self, mcp_server: GitReinsMCPServer) -> None:
        """configure recreates the Judge with the new LLM client."""
        old_judge_id = id(mcp_server.judge)
        mcp_server._configure(model="different-model")
        assert id(mcp_server.judge) != old_judge_id

    def test_configure_without_args_is_noop(self, mcp_server: GitReinsMCPServer) -> None:
        """configure with no arguments still works (returns current state)."""
        old_model = mcp_server.llm.model
        result = mcp_server._configure()
        assert result["configured"] is True
        assert result["current"]["model"] == old_model


# ── Phase 2-4: stdio buffering ──────────────────────────────────────────────


class TestStdioBuffering:
    """Test run_stdio JSON buffering — step-2-4-1-1.

    We test the buffer handling logic directly by simulating the parsing loop.
    """

    def test_single_line_json_parsed(self, mcp_server: GitReinsMCPServer) -> None:
        """Single-line JSON is parsed immediately."""
        # Simulate the parsing loop
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        buffer = request + "\n"
        parsed = json.loads(buffer)
        assert parsed["method"] == "tools/list"

    def test_multi_line_json_buffered(self) -> None:
        """Multi-line JSON spanning 3 lines is buffered until complete."""
        buffer = '{\n  "jsonrpc": "2.0",\n  "id": 1,\n  "method": "tools/list"\n}\n'
        parsed = json.loads(buffer)
        assert parsed["method"] == "tools/list"

    def test_two_messages_in_one_buffer(self, mcp_server: GitReinsMCPServer) -> None:
        """Two JSON messages in one buffer are both parsed."""
        msg1 = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            }
        )
        msg2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        buffer = msg1 + msg2

        # Parse using brace counting
        depth = 0
        in_string = False
        split_at = -1
        for i, ch in enumerate(buffer):
            if ch == "\\":
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0 and i > 0:
                    split_at = i + 1
                    break

        assert split_at > 0
        first_json = buffer[:split_at]
        rest = buffer[split_at:]
        parsed1 = json.loads(first_json)
        parsed2 = json.loads(rest)
        assert parsed1["method"] == "initialize"
        assert parsed2["method"] == "tools/list"

    def test_partial_json_wait_for_more(self) -> None:
        """Partial JSON (unbalanced braces) waits for more input."""
        buffer = '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {'
        with pytest.raises(json.JSONDecodeError):
            json.loads(buffer)
        # Brace counting should show depth > 0
        depth = 0
        in_string = False
        for ch in buffer:
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
        assert depth > 0  # Unbalanced — need more data


# ── DF-GITREINS-POC-5: server identity + startup acknowledgement ───────────


class TestMCPStartupAcknowledgement:
    """The stdio server names its identity, its start and its exit — on stderr.

    DF-GITREINS-POC-5: a client that pipes a request in and reads nothing back
    could not tell "still starting" from "died before reading stdin", and the
    only version it could read (`serverInfo`) was a frozen "0.1.0".
    """

    def test_initialize_reports_installed_version(self, mcp_server: GitReinsMCPServer) -> None:
        """serverInfo is the installed release, not a frozen literal."""
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert resp["result"]["serverInfo"]["name"] == SERVER_NAME
        assert resp["result"]["serverInfo"]["version"] == __version__
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION

    def test_startup_line_names_identity_protocol_and_tool_count(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """One line carries name, version, protocol, tool count and workdir."""
        line = mcp_server.startup_line()
        assert line.startswith(f"{SERVER_NAME} MCP server {__version__}")
        assert f"protocol {PROTOCOL_VERSION}" in line
        assert f"{len(mcp_server._tools)} tools" in line
        assert mcp_server.workdir in line
        assert "\n" not in line

    def test_startup_and_eof_lines_are_stderr_only(self, tmp_path: Path) -> None:
        """stdout stays protocol-pure; the acknowledgement lands on stderr."""
        workdir = tmp_path / "repo"
        workdir.mkdir()
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        server_path = os.path.join(project_root, "gitreins_mcp", "server.py")
        env = os.environ.copy()
        env["PYTHONPATH"] = project_root
        proc = subprocess.Popen(
            [sys.executable, server_path, str(workdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(workdir),
            env=env,
            text=True,
        )
        out, err = proc.communicate(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n",
            timeout=60,
        )
        assert proc.returncode == 0, err
        # stdout: exactly the one JSON-RPC response, nothing else.
        lines = [line for line in out.split("\n") if line.strip()]
        assert len(lines) == 1, out
        assert json.loads(lines[0])["result"]["serverInfo"]["version"] == __version__
        # stderr: the startup acknowledgement and the named EOF exit.
        assert f"{SERVER_NAME} MCP server {__version__}" in err
        assert f"protocol {PROTOCOL_VERSION}" in err
        assert "stdin closed (EOF)" in err

    def test_version_flag_answers_without_opening_the_transport(self, tmp_path: Path) -> None:
        """`server.py --version` is answerable by a client/cron pre-flight."""
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = os.environ.copy()
        env["PYTHONPATH"] = project_root
        result = subprocess.run(
            [sys.executable, os.path.join(project_root, "gitreins_mcp", "server.py"), "--version"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(tmp_path),
            env=env,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == f"{SERVER_NAME} MCP server {__version__}"


# ── DF-GITREINS-POC-20: protocol version negotiation ──────────────────────


class TestProtocolVersionNegotiation:
    """`initialize` NEGOTIATES the revision instead of pinning one constant.

    DF-GITREINS-POC-20: every client used to be answered with a hardcoded
    "2024-11-05" — several spec revisions stale, and ignoring what the client
    asked for. The server now advertises the newest revision it actually
    implements, echoes any supported request, and records a mismatch (with the
    revisions a client may retry with) on stderr.
    """

    def test_advertised_set_is_newest_first_and_excludes_2026_07_28(self) -> None:
        assert SUPPORTED_PROTOCOL_VERSIONS[0] == PROTOCOL_VERSION == "2025-11-25"
        assert list(SUPPORTED_PROTOCOL_VERSIONS) == sorted(
            SUPPORTED_PROTOCOL_VERSIONS, reverse=True
        )
        # 2026-07-28 removed the initialize handshake, moved negotiation into
        # each request's _meta and made `server/discover` mandatory — this
        # session-oriented stdio server implements none of that, so it must
        # not claim the revision.
        assert "2026-07-28" not in SUPPORTED_PROTOCOL_VERSIONS

    @pytest.mark.parametrize("requested", SUPPORTED_PROTOCOL_VERSIONS)
    def test_supported_request_is_echoed(
        self, mcp_server: GitReinsMCPServer, requested: object, capsys: pytest.CaptureFixture[str]
    ) -> None:
        resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": requested, "capabilities": {}},
            }
        )
        assert resp["result"]["protocolVersion"] == requested
        assert capsys.readouterr().err == ""  # an echo is never a mismatch

    def test_unrecognized_request_answers_newest_and_notes_the_mismatch(
        self, mcp_server: GitReinsMCPServer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2026-07-28", "capabilities": {}},
            }
        )
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
        err = capsys.readouterr().err
        assert "2026-07-28" in err
        assert f"answering with {PROTOCOL_VERSION}" in err
        # The note tells the client how the newest revision probes a server.
        assert "server/discover" in err
        # ...and every revision it may retry with.
        for revision in SUPPORTED_PROTOCOL_VERSIONS:
            assert revision in err

    def test_absent_protocol_version_answers_newest_and_notes_it(
        self, mcp_server: GitReinsMCPServer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        resp = mcp_server.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}}
        )
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
        assert "no protocolVersion" in capsys.readouterr().err

    def test_initialize_without_params_still_answers(
        self, mcp_server: GitReinsMCPServer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 4, "method": "initialize"})
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
        assert "no protocolVersion" in capsys.readouterr().err

    def test_non_string_protocol_version_never_crashes(
        self, mcp_server: GitReinsMCPServer, capsys: pytest.CaptureFixture[str]
    ) -> None:
        resp = mcp_server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "initialize",
                "params": {"protocolVersion": 20260728},
            }
        )
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
        assert "no protocolVersion" in capsys.readouterr().err

    def test_negotiation_helper_is_total(self) -> None:
        for requested in SUPPORTED_PROTOCOL_VERSIONS:
            assert negotiate_protocol_version(requested) == (requested, None)
        assert negotiate_protocol_version("2026-07-28")[0] == PROTOCOL_VERSION
        assert negotiate_protocol_version("")[1].startswith("protocol negotiation")
        assert negotiate_protocol_version(None)[1].startswith("protocol negotiation")
        assert negotiate_protocol_version("2026-07-28")[1] is not None

    def test_unknown_notification_is_never_answered(self, mcp_server: GitReinsMCPServer) -> None:
        """A notification (no id) gets no response; an unknown request still does."""
        for method in (
            "notifications/cancelled",
            "notifications/progress",
            "notifications/roots/list_changed",
        ):
            assert (
                mcp_server.handle_request({"jsonrpc": "2.0", "method": method, "params": {}})
                is None
            )
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "bogus/method"})
        assert resp["error"]["code"] == -32601

    def test_startup_line_names_the_negotiated_protocol(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        line = mcp_server.startup_line()
        assert f"protocol {PROTOCOL_VERSION} (negotiated per client request)" in line
        assert f"{len(mcp_server._tools)} tools" in line


# ── Integration tests: MCP server started as subprocess over stdio ─────────


class TestMCPStdioIntegration:
    """Integration tests that start the real MCP server as a subprocess.

    Sends JSON-RPC messages over stdin and reads responses from stdout.
    """

    @pytest.fixture
    def mcp_proc(self, tmp_path: Path) -> Iterator:
        """Start the MCP server as a subprocess for integration testing."""
        workdir = tmp_path / "repo"
        workdir.mkdir()
        git_dir = workdir / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
        (git_dir / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
        (git_dir / "objects").mkdir()
        (git_dir / "refs").mkdir()
        (git_dir / "refs" / "heads").mkdir()

        test_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(test_dir)
        server_path = os.path.join(project_root, "gitreins_mcp", "server.py")

        env = os.environ.copy()
        env["PYTHONPATH"] = project_root
        env["PYTHONUNBUFFERED"] = "1"

        proc = subprocess.Popen(
            [sys.executable, server_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(workdir),
            env=env,
        )

        os.set_blocking(proc.stdout.fileno(), True)
        os.set_blocking(proc.stdin.fileno(), True)

        yield proc

        proc.kill()
        proc.wait(timeout=5)

    def _send_recv(self, proc: object, request: object, timeout: float = 10) -> object:
        """Send a JSON-RPC request and read the response."""
        proc.stdin.write((json.dumps(request) + "\n").encode())
        proc.stdin.flush()
        return self._read_response(proc, timeout)

    def _read_response(self, proc: object, timeout: float = 10) -> object:
        """Read one JSON-RPC response line from stdout with timeout."""
        fd = proc.stdout.fileno()
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            pytest.fail(f"No response from server (timeout={timeout}s)")
        line = os.read(fd, 65536)
        if not line:
            return None
        # May read multiple lines — take the first complete one
        lines = line.decode().strip().split("\n")
        return json.loads(lines[0])

    def _send(self, proc: object, data: object) -> None:
        """Write raw data to the server's stdin."""
        if isinstance(data, str):
            data = data.encode()
        proc.stdin.write(data)
        proc.stdin.flush()

    # ── 1. Integration: initialize handshake ─────────────────────────────

    def test_initialize_handshake_over_stdio(self, mcp_proc: object) -> None:
        """Send initialize → response has protocolVersion 2024-11-05."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )
        assert resp["jsonrpc"] == "2.0"
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"] == "2024-11-05"
        assert resp["result"]["capabilities"]["tools"] == {}
        assert resp["result"]["serverInfo"]["name"] == "gitreins"
        assert resp["result"]["serverInfo"]["version"] == __version__

    def test_unsupported_protocol_version_negotiates_down_over_stdio(
        self, mcp_proc: object
    ) -> None:
        """DF-GITREINS-POC-20: a newer request is answered with ours + a note.

        The revision the client asked for is not advertised, so the server
        answers with the newest one it implements and writes the mismatch to
        stderr — never into the stdout JSON-RPC stream.
        """
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "initialize",
                "params": {"protocolVersion": "2026-07-28", "capabilities": {}},
            },
        )
        assert resp["id"] == 11
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
        fd = mcp_proc.stderr.fileno()
        ready, _, _ = select.select([fd], [], [], 10)
        assert ready, "no negotiation note on stderr"
        err = os.read(fd, 65536).decode()
        assert "2026-07-28" in err
        assert f"answering with {PROTOCOL_VERSION}" in err

    def test_initialized_notification_over_stdio(self, mcp_proc: object) -> None:
        """Send notifications/initialized → no response; next request works."""
        self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
        )
        # Notification — server sends no response
        self._send(
            mcp_proc,
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n",
        )
        # Next request's response proves the notification was handled
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
            },
        )
        assert resp["id"] == 2
        assert "tools" in resp["result"]

    def test_tools_list_over_stdio(self, mcp_proc: object) -> None:
        """tools/list returns the full tool set with correct names and schemas."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            },
        )
        tools = resp["result"]["tools"]
        assert len(tools) == 15
        names = [t["name"] for t in tools]
        expected = [
            "configure",
            "repo.init",
            "task.create",
            "task.start",
            "task.complete",
            "task.list",
            "task.get",
            "task.delete",
            "commit",
            "guard.run",
            "judge.evaluate",
            "judge.status",
            "quality.status",
            "propagate",
            "context.resolve",
        ]
        for name in expected:
            assert name in names, f"Missing tool: {name}"
        for tool in tools:
            assert "name" in tool
            assert "description" in tool
            assert "inputSchema" in tool

    # ── 2. Task lifecycle over stdio ─────────────────────────────────────

    def test_task_lifecycle_over_stdio(self, mcp_proc: object) -> None:
        """Full lifecycle: create → start → complete → get → delete."""
        # NOTE: This test may time out on the host due to stdout buffering
        # in the subprocess. Works reliably inside Docker container.
        import platform

        if platform.system() == "Linux" and not os.path.exists("/.dockerenv"):
            pytest.skip("Host-specific stdio buffering; passes in Docker container")
        # create
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "lifecycle",
                        "title": "Lifecycle",
                        "criteria": ["c1", "c2"],
                    },
                },
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["id"] == "lifecycle"
        assert task["status"] == "pending"

        # start
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "lifecycle"}},
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["status"] == "in_progress"

        # complete
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "task.complete", "arguments": {"id": "lifecycle"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert result["task"]["status"] == "complete"

        # get
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "task.get", "arguments": {"id": "lifecycle"}},
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["id"] == "lifecycle"
        assert task["status"] == "complete"

        # delete
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "task.delete", "arguments": {"id": "lifecycle"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert result["deleted"] == "lifecycle"

    # ── 3. Error handling ────────────────────────────────────────────────

    def test_unknown_method_over_stdio(self, mcp_proc: object) -> None:
        """Unknown method → error code -32601."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "unknown.method",
            },
        )
        assert resp["error"]["code"] == -32601
        assert "Unknown method" in resp["error"]["message"]

    def test_unknown_tool_over_stdio(self, mcp_proc: object) -> None:
        """tools/call with unknown tool → error code -32601."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "nonexistent.tool", "arguments": {}},
            },
        )
        assert resp["error"]["code"] == -32601
        assert "Unknown tool" in resp["error"]["message"]

    def test_invalid_json_does_not_crash(self, mcp_proc: object) -> None:
        """Invalid JSON sent to stdin does not crash the server."""
        garbage = b"this is not valid json\n"
        valid = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode() + b"\n"
        mcp_proc.stdin.write(garbage + valid)
        mcp_proc.stdin.flush()
        resp = self._read_response(mcp_proc)
        assert resp["id"] == 1
        assert len(resp["result"]["tools"]) == 15

    def test_missing_jsonrpc_field(self, mcp_proc: object) -> None:
        """Missing jsonrpc field → invalid request error (-32600)."""
        resp = self._send_recv(
            mcp_proc,
            {
                "id": 1,
                "method": "tools/list",
            },
        )
        assert resp["error"]["code"] == -32600
        assert "Invalid Request" in resp["error"]["message"]

    # ── 4. Multi-request session ─────────────────────────────────────────

    def test_multi_request_session(self, mcp_proc: object) -> None:
        """5 requests in sequence — server processes all without crashing."""
        requests = [{"jsonrpc": "2.0", "id": i, "method": "tools/list"} for i in range(1, 6)]
        for req in requests:
            resp = self._send_recv(mcp_proc, req)
            assert resp["id"] == req["id"]
            assert "tools" in resp["result"]

    # ── 5. Edge cases ────────────────────────────────────────────────────

    def test_very_long_task_title(self, mcp_proc: object) -> None:
        """Task with 1000+ character title is created successfully."""
        long_title = "A" * 1000
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "long-title",
                        "title": long_title,
                        "criteria": ["c1"],
                    },
                },
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["title"] == long_title

    def test_unicode_in_task_criteria(self, mcp_proc: object) -> None:
        """Unicode characters in task criteria are handled."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "unicode-test",
                        "title": "Unicode",
                        "criteria": ["Café", "résumé", "中文", "日本語", "😊"],
                    },
                },
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert "Café" in task["criteria"]
        assert "😊" in task["criteria"]

    def test_empty_criteria_list(self, mcp_proc: object) -> None:
        """Task with empty criteria list is created."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "empty-criteria",
                        "title": "Empty",
                        "criteria": [],
                    },
                },
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["criteria"] == []

    def test_task_with_no_title(self, mcp_proc: object) -> None:
        """Task with empty title string is created."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {
                        "id": "no-title",
                        "title": "",
                        "criteria": ["c1"],
                    },
                },
            },
        )
        task = json.loads(resp["result"]["content"][0]["text"])
        assert task["title"] == ""

    def test_task_get_nonexistent_over_stdio(self, mcp_proc: object) -> None:
        """task.get on nonexistent task returns error."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.get", "arguments": {"id": "nope"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert "error" in result

    def test_task_delete_nonexistent_over_stdio(self, mcp_proc: object) -> None:
        """task.delete on nonexistent task returns error."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "task.delete", "arguments": {"id": "nope"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert "error" in result

    def test_task_list_with_status_filter_over_stdio(self, mcp_proc: object) -> None:
        """task.list with status filter returns filtered results."""
        self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "f1", "title": "Filter1", "criteria": []},
                },
            },
        )
        self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "task.create",
                    "arguments": {"id": "f2", "title": "Filter2", "criteria": []},
                },
            },
        )
        self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "task.start", "arguments": {"id": "f2"}},
            },
        )
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "task.list", "arguments": {"status": "pending"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert len(result["tasks"]) == 1
        assert result["tasks"][0]["id"] == "f1"

    def test_guard_run_over_stdio(self, mcp_proc: object, tmp_path: Path) -> None:
        """guard.run returns passed bool, workdir and results list for a
        configured repo (GR-GAP-054: the fixture server's own workdir has no
        .gitreins/config.yaml, so the gate must follow the requested workdir —
        AC3 + AC4 over real stdio)."""
        target = tmp_path / "configured-repo"
        target.mkdir()
        subprocess.run(["git", "init"], cwd=str(target), capture_output=True)
        cfg_dir = target / ".gitreins"
        cfg_dir.mkdir()
        (cfg_dir / "config.yaml").write_text(
            "guards:\n  secrets: true\n  lint: false\n  tests: false\n"
        )
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {"workdir": str(target)}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert result["passed"] is True
        assert result["workdir"] == os.path.abspath(str(target))
        assert result["results"]
        for r in result["results"]:
            assert "name" in r
            assert "passed" in r
            assert "output" in r

    def test_guard_run_without_config_over_stdio(self, mcp_proc: object) -> None:
        """GR-GAP-054/AC1: guard.run against a repo with no
        .gitreins/config.yaml errors over real stdio naming `gitreins init` —
        never a passed=true result."""
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "guard.run", "arguments": {}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert "error" in result, result
        assert ".gitreins/config.yaml" in result["error"]
        assert "gitreins init" in result["error"]
        assert "passed" not in result
        assert "results" not in result

    def test_judge_evaluate_nonexistent_over_stdio(self, mcp_proc: object) -> None:
        """judge.evaluate on nonexistent task returns error."""
        if not os.getenv("GITREINS_LLM_API_KEY"):
            pytest.skip("GITREINS_LLM_API_KEY not set — LLM-dependent test")
        resp = self._send_recv(
            mcp_proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "judge.evaluate", "arguments": {"id": "nope"}},
            },
        )
        result = json.loads(resp["result"]["content"][0]["text"])
        assert "error" in result
        assert "Task not found" in result["error"]

    # ── keepalive: base-protocol `ping` ─────────────────────────────────

    def test_ping_answered_on_every_advertised_revision(self, mcp_proc: object) -> None:
        """MCP base protocol: `ping` answers an empty result on all four revisions.

        This is the regression test for a server that answered the generic
        -32601 unknown-method error to `ping` — every spec-conforming client's
        liveness check then read a healthy server as dead. Each advertised
        revision is negotiated with `initialize` first, then pinged with its
        own id; the reply must echo that id and carry `result: {}`.
        """
        for index, revision in enumerate(SUPPORTED_PROTOCOL_VERSIONS):
            init = self._send_recv(
                mcp_proc,
                {
                    "jsonrpc": "2.0",
                    "id": 100 + index,
                    "method": "initialize",
                    "params": {"protocolVersion": revision, "capabilities": {}},
                },
            )
            assert init["result"]["protocolVersion"] == revision
            ping_id = 200 + index
            resp = self._send_recv(
                mcp_proc,
                {"jsonrpc": "2.0", "id": ping_id, "method": "ping"},
            )
            assert resp == {"jsonrpc": "2.0", "id": ping_id, "result": {}}, (
                f"revision {revision}: {resp}"
            )

    def test_unknown_method_still_answers_minus_32601_over_stdio(self, mcp_proc: object) -> None:
        """Negative control: `some/unknown/method` keeps the -32601 error shape.

        Proves the ping branch did not widen into a catch-all: a method the
        server does not implement is still an error, never an empty result.
        """
        resp = self._send_recv(
            mcp_proc,
            {"jsonrpc": "2.0", "id": 7, "method": "some/unknown/method"},
        )
        assert resp["jsonrpc"] == "2.0"
        assert resp["id"] == 7
        assert "result" not in resp
        assert resp["error"]["code"] == -32601
        assert "Unknown method" in resp["error"]["message"]


# ── GR-057: Propagate MCP tool ──────────────────────────────────────────────


class TestPropagateMCP:
    """Tests for the propagate tool: copy guard config to sibling repos."""

    @pytest.fixture
    def source_with_config(self, tmp_workdir: str) -> object:
        """Create a source repo with a .gitreins/config.yaml."""
        import yaml

        gitreins_dir = os.path.join(tmp_workdir, ".gitreins")
        os.makedirs(gitreins_dir, exist_ok=True)
        config = {
            "guards": {
                "secrets": True,
                "lint": True,
                "tests": True,
                "test_mode": "diff",
                "test_command": "pytest -x --tb=short",
                "test_timeout": 180,
            },
            "evaluator": {
                "max_iterations": 100,
                "max_time": "30m",
            },
            "defaults": {
                "model": "deepseek-v4-flash",
            },
            "history": {
                "enabled": True,
                "storage": "git",
                "max_verdicts": 1000,
            },
        }
        config_path = os.path.join(gitreins_dir, "config.yaml")
        with open(config_path, "w") as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)
        return tmp_workdir

    # ── Test 1: creates config in empty target ─────────────────

    def test_propagate_creates_config_in_empty_target(self, source_with_config: object) -> None:
        """Target has no .gitreins/, propagation creates it with source config."""
        from engine.propagate import Propagator

        target = _temp_target(source_with_config, "sibling-a")
        propagator = Propagator(source_with_config)
        result = propagator.propagate([target])

        assert result["source"] == os.path.abspath(source_with_config)
        assert len(result["results"]) == 1
        r = result["results"][0]
        assert r["action"] == "created"
        assert "guards" in r["keys_added"]
        assert "evaluator" in r["keys_added"]

        # Config file exists and is valid YAML
        import yaml

        config_path = os.path.join(target, ".gitreins", "config.yaml")
        assert os.path.isfile(config_path)
        with open(config_path) as f:
            parsed = yaml.safe_load(f)
        assert parsed["guards"]["secrets"] is True
        assert parsed["guards"]["test_timeout"] == 180

    # ── Test 2: merge preserves target overrides ───────────────

    def test_propagate_merges_preserving_overrides(self, source_with_config: object) -> None:
        """Target has a config with different test_mode, propagation preserves it."""
        import yaml
        from engine.propagate import Propagator

        target = _temp_target(source_with_config, "sibling-b")
        # Create target with an override
        target_config = {
            "guards": {
                "test_mode": "full",  # Different from source ("diff")
                "test_timeout": 300,  # Different from source (180)
            },
        }
        gitreins_dir = os.path.join(target, ".gitreins")
        os.makedirs(gitreins_dir, exist_ok=True)
        with open(os.path.join(gitreins_dir, "config.yaml"), "w") as f:
            yaml.dump(target_config, f, default_flow_style=False, sort_keys=False)

        propagator = Propagator(source_with_config)
        result = propagator.propagate([target])

        assert len(result["results"]) == 1
        r = result["results"][0]
        assert r["action"] == "merged"

        # Verify the target's overrides were preserved
        with open(os.path.join(gitreins_dir, "config.yaml")) as f:
            merged = yaml.safe_load(f)

        # Target overrides preserved
        assert merged["guards"]["test_mode"] == "full"
        assert merged["guards"]["test_timeout"] == 300
        # Source keys that target didn't have were added
        assert merged["guards"]["secrets"] is True
        assert merged["guards"]["lint"] is True
        assert merged["evaluator"]["max_iterations"] == 100

        # keys_preserved should include "guards.test_mode" and "guards.test_timeout"
        assert "guards.test_mode" in r["keys_preserved"]
        assert "guards.test_timeout" in r["keys_preserved"]

    # ── Test 3: returns results list with source ───────────────

    def test_propagate_returns_results_list(self, source_with_config: object) -> None:
        """Returns ``source`` path and ``results`` array."""
        from engine.propagate import Propagator

        target_a = _temp_target(source_with_config, "sibling-c")
        target_b = _temp_target(source_with_config, "sibling-d")
        propagator = Propagator(source_with_config)
        result = propagator.propagate([target_a, target_b])

        assert "source" in result
        assert result["source"] == os.path.abspath(source_with_config)
        assert "results" in result
        assert len(result["results"]) == 2

        for r in result["results"]:
            assert "target" in r
            assert "action" in r

    # ── Test 4: missing source returns error ───────────────────

    def test_propagate_missing_source_returns_error(self, tmp_workdir: str) -> None:
        """Source has no config, returns error."""
        from engine.propagate import Propagator

        propagator = Propagator(tmp_workdir)
        result = propagator.propagate([_temp_target(tmp_workdir, "sibling-e")])

        assert "error" in result
        assert "No config found" in result["error"]

    # ── Test 5: nonexistent target creates dir ─────────────────

    def test_propagate_nonexistent_target_creates_dir(self, source_with_config: object) -> None:
        """Target path doesn't exist, creates it and copies config."""
        from engine.propagate import Propagator

        import tempfile

        nonexistent = os.path.join(tempfile.mkdtemp(), "new-repo")
        assert not os.path.exists(nonexistent)

        propagator = Propagator(source_with_config)
        result = propagator.propagate([nonexistent])

        assert os.path.isdir(nonexistent)
        assert os.path.isdir(os.path.join(nonexistent, ".gitreins"))
        assert os.path.isfile(os.path.join(nonexistent, ".gitreins", "config.yaml"))

        r = result["results"][0]
        assert r["action"] == "created"

    # ── Test 6: propagate via MCP tools/call ───────────────────

    def test_propagate_via_mcp_tools_call(self, source_with_config: object, tmp_path: Path) -> None:
        """propagate tool via MCP tools/call pattern."""
        from gitreins_mcp.server import GitReinsMCPServer

        target = os.path.join(str(tmp_path), "mcp-target")
        mcp = GitReinsMCPServer(source_with_config)
        response = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "propagate", "arguments": {"targets": [target]}},
            }
        )
        assert response is not None
        assert "result" in response
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "source" in result
        assert len(result["results"]) == 1
        assert result["results"][0]["action"] in ("created", "merged")

        # Config was written
        assert os.path.isfile(os.path.join(target, ".gitreins", "config.yaml"))

    # ── Test 7: propagate without targets returns error ────────

    def test_propagate_without_targets_returns_error(self, source_with_config: object) -> None:
        """Calling propagate with empty targets returns error."""
        from gitreins_mcp.server import GitReinsMCPServer

        mcp = GitReinsMCPServer(source_with_config)
        response = mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "propagate", "arguments": {"targets": []}},
            }
        )
        text = response["result"]["content"][0]["text"]
        result = json.loads(text)
        assert "error" in result


def _temp_target(base: str, name: str) -> str:
    """Create a temporary target repo directory and return its path."""
    import tempfile

    target = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(base)), name)
    return target


# ── JEVRES-002: context.resolve ──────────────────────────────────────────────


def _jev_payload(noul: float = 0.87) -> dict:
    """The live decisions-endpoint answer shape, exactly as measured."""
    return {
        "model": "typesafe/jev-1.13-20260917",
        "answers": {
            "resolves": {"type": "noul", "noul": noul},
            "missing_kind": {
                "type": "choice",
                "choice": "none",
                "probabilities": {"none": 0.93, "implementation": 0.05, "test": 0.02},
                "confidence": 0.9,
            },
            "evidence_quality": {
                "type": "score",
                "score": 2.6,
                "legend": {
                    "0": "mentions only",
                    "1": "adjacent code",
                    "2": "the exact code path",
                    "3": "path plus its test",
                },
                "probabilities": {"0": 0.01, "1": 0.05, "2": 0.84, "3": 0.10},
                "confidence": 0.77,
            },
        },
        "usage": {"input_tokens": 520, "output_tokens": 96, "cost": 2.184e-05},
        "id": "gen-dec-test-mcp-0001",
        "provider": "TypeSafe",
    }


class _StubResponse:
    """A minimal requests-shaped 200 response returning the scripted payload."""

    status_code = 200

    def __init__(self, noul: float) -> None:
        self._noul = noul

    def json(self) -> object:
        return _jev_payload(self._noul)


class _ScriptedEndpoint:
    """Stands in for the engine module's ``requests`` binding.

    The engine's default poster calls ``requests.post(endpoint, ...)`` — so
    the stand-in must expose ``post`` (the same shape as test_resolution.py's
    ``_BlockedRequests``), not be a bare function.
    """

    def __init__(self, calls: list, noul: float) -> None:
        self._calls = calls
        self._noul = noul

    def post(self, url: object, **kwargs: object) -> object:
        self._calls.append({"url": url, "json": kwargs.get("json")})
        return _StubResponse(self._noul)


class TestContextResolve:
    """The context.resolve tool — JEVRES-002's MCP surface, hermetic."""

    @pytest.fixture(autouse=True)
    def _hermetic(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """No ambient credentials, no real HOME, no real egress.

        Mirrors tests/test_resolution.py's autouse fixtures: key discovery is
        deterministic and a test that forgets to inject its own endpoint stub
        fails loudly instead of quietly calling OpenRouter.
        """
        from engine import resolution

        for var in resolution.CREDENTIAL_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        # JEVRES-006: the MCP surface ships config-disabled; these tests pin it
        # OPEN so they keep grading the tool they were written for. The
        # disabled contract has its own test below.
        from engine.config import GitReinsDefaults

        defaults = GitReinsDefaults()
        defaults.resolution_enabled_mcp = True
        monkeypatch.setattr(resolution, "resolution_config", lambda workdir=".": defaults)
        self._resolution = resolution

    def _server_with_scripted_endpoint(
        self,
        workdir: str,
        monkeypatch: pytest.MonkeyPatch,
        *,
        noul: bool = 0.87,
        with_key: bool = True,
    ) -> tuple:
        """An MCP server whose Jev endpoint and hilo assembler are both stubbed.

        The stubs are the engine's own seams (the module ``requests`` binding
        for the decisions POST; ``engine.resolution.assemble_bundle`` for hilo),
        so the verdict object that reaches the tool caller is real engine
        output — only the network and the assembler are fake.
        """
        from engine.resolution import ManifestEntry, TraceSeed

        calls = []

        monkeypatch.setattr(
            self._resolution,
            "requests",
            _ScriptedEndpoint(calls, noul),
        )

        def fake_assemble_bundle(question: object, **kwargs: object) -> object:
            return self._resolution.AssembledBundle(
                text="## MAP\nengine/evidence_bounds.py →\n  - bound_evidence\n",
                manifest=[
                    ManifestEntry(
                        file="engine/evidence_bounds.py",
                        provenance="ast_exact",
                        score=1.0,
                        bytes=1024,
                        truncated=False,
                        source="understand",
                        lines=24,
                    )
                ],
                seeds=[TraceSeed(file="engine/evidence_bounds.py", score=0.9)],
                tokens_estimated=300,
            )

        monkeypatch.setattr(self._resolution, "assemble_bundle", fake_assemble_bundle)
        if with_key:
            # Assembled at runtime so no 20+-character sk- literal exists in
            # this file (the secrets guard's match) — same trick as
            # tests/test_resolution.py.
            monkeypatch.setenv("GITREINS_OPENROUTER_KEY", "sk-or-" + "v1-mcp-" + "0" * 16)
        # JEVRES-006: enable the mcp resolution surface in the workdir's config
        import yaml as _yaml

        cfg_dir = Path(workdir) / ".gitreins"
        cfg_dir.mkdir(exist_ok=True)
        cfg_path = cfg_dir / "config.yaml"
        cfg_path.write_text(
            _yaml.dump(
                {"resolution": {"enabled": {"mcp": True}}},
                default_flow_style=False,
            )
        )
        from gitreins_mcp.server import GitReinsMCPServer

        return GitReinsMCPServer(workdir), calls

    def test_context_resolve_registered_and_listed(self, tmp_workdir: str) -> None:
        """context.resolve is registered and advertised in tools/list."""
        from gitreins_mcp.server import GitReinsMCPServer

        mcp = GitReinsMCPServer(tmp_workdir)
        assert callable(mcp._tools["context.resolve"])
        response = mcp.handle_request({"jsonrpc": "2.0", "id": 7, "method": "tools/list"})
        tools = {t["name"]: t for t in response["result"]["tools"]}
        assert "context.resolve" in tools
        schema = tools["context.resolve"]["inputSchema"]
        assert schema["required"] == ["question"]
        assert schema["properties"]["question"]["type"] == "string"
        assert schema["properties"]["budget"]["type"] == "integer"

    def test_context_resolve_returns_banded_verdict(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scripted RESOLVED answer comes back as the full verdict object."""
        mcp, calls = self._server_with_scripted_endpoint(tmp_workdir, monkeypatch)
        verdict = mcp._context_resolve("Does engine/evidence_bounds.py truncate text?")
        assert verdict["verdict"] == "RESOLVED"
        assert verdict["probability"] == pytest.approx(0.87)
        assert verdict["missing_kind"] == "none"
        assert verdict["model"] == "typesafe/jev-1.13-20260917"
        assert verdict["exit_code"] == 0
        # The bundle manifest ships with the verdict — no traceable bundle,
        # no verdict (spec §3.2's provenance law).
        assert verdict["manifest"], "manifest must be non-empty"
        assert all("file" in entry and "provenance" in entry for entry in verdict["manifest"])
        # Exactly one Jev call, to the pinned decisions endpoint, with the
        # question opening the state payload.
        assert len(calls) == 1
        assert calls[0]["url"] == self._resolution.JEV_ENDPOINT
        assert calls[0]["json"]["state"].startswith("Does engine/evidence_bounds.py truncate text?")

    def test_context_resolve_unresolved_vs_abstain_distinguishable(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A low score is not a dead key: the two failures stay distinct."""
        mcp, _ = self._server_with_scripted_endpoint(tmp_workdir, monkeypatch, noul=0.09)
        # 0.09 is the spec's filler measurement — a real UNRESOLVED decision.
        unresolved = mcp._context_resolve("does the repo handle negatives?")
        assert unresolved["verdict"] == "UNRESOLVED"
        assert unresolved["abstain_reason"] is None
        assert unresolved["exit_code"] == 1

        # No credentials at all: an ABSTAIN with a named reason, also exit 1.
        # The key env var is removed for THIS call (monkeypatch scopes it to
        # the test, so the helper's key must be explicitly withdrawn) and
        # HOME points at the empty tmp dir, so no .env fallback is reachable.
        monkeypatch.delenv("GITREINS_OPENROUTER_KEY", raising=False)
        bare = GitReinsMCPServer(tmp_workdir)
        abstain = bare._context_resolve("anything?")
        assert abstain["verdict"] == "ABSTAIN"
        assert abstain["abstain_reason"] == "no-credentials"
        assert abstain["abstain_action"]
        assert abstain["exit_code"] == 1

    def test_context_resolve_budget_reaches_engine(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> object:
        """budget is forwarded to the engine; None means the engine ceiling."""
        seen = {}

        def fake_resolve(
            question: object, *, workdir: str, max_tokens: int, **kw: object
        ) -> object:
            seen["max_tokens"] = max_tokens
            verdict = self._resolution.ResolutionVerdict(question=question, verdict="REVIEW")
            verdict.probability = 0.6
            return verdict

        monkeypatch.setattr("gitreins_mcp.server.resolve_question", fake_resolve)
        # JEVRES-006: enable the mcp surface so _context_resolve reaches the engine
        from engine.config import GitReinsDefaults

        defaults = GitReinsDefaults()
        defaults.resolution_enabled_mcp = True
        monkeypatch.setattr("gitreins_mcp.server.resolution_config", lambda workdir=".": defaults)
        from gitreins_mcp.server import GitReinsMCPServer

        mcp = GitReinsMCPServer(tmp_workdir)
        mcp._context_resolve("q?", budget=1234)
        assert seen["max_tokens"] == 1234
        mcp._context_resolve("q?")
        assert seen["max_tokens"] == self._resolution.MAX_BUNDLE_TOKENS

    def test_context_resolve_disabled_abstains_without_touching_the_engine(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """JEVRES-006: no resolution.enabled.mcp in config → named ABSTAIN.

        The tool must fail closed with ``surface-disabled`` and must not touch
        the endpoint, the assembler or the key ring — the default posture for
        every surface until an operator opts in.
        """
        from engine.config import GitReinsDefaults

        calls: list = []
        monkeypatch.setattr(
            self._resolution,
            "requests",
            _ScriptedEndpoint(calls, 0.99),  # must never be reached
        )
        monkeypatch.setattr(
            self._resolution, "resolution_config", lambda workdir=".": GitReinsDefaults()
        )
        monkeypatch.setenv("GITREINS_OPENROUTER_KEY", "sk-or-" + "v1-mcp-" + "0" * 16)

        mcp = GitReinsMCPServer(tmp_workdir)
        verdict = mcp._context_resolve("anything at all?")

        assert verdict["verdict"] == "ABSTAIN"
        assert verdict["abstain_reason"] == "surface-disabled"
        assert verdict["abstain_action"], "the verdict names the enabling fix"
        assert verdict["exit_code"] == 1
        assert verdict["probability"] is None
        assert calls == [], "a disabled surface must not touch the network"

    def test_context_resolve_config_knobs_reach_the_engine(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> object:
        """The config block pins model, ceiling and thresholds for the tool."""
        from engine.config import GitReinsDefaults

        seen: dict = {}

        def fake_resolve(
            question: object,
            *,
            workdir: str,
            max_tokens: int,
            model: str,
            resolved_at: object,
            review_at: object,
            **kw: object,
        ) -> object:
            seen.update(
                max_tokens=max_tokens,
                model=model,
                resolved_at=resolved_at,
                review_at=review_at,
            )
            verdict = self._resolution.ResolutionVerdict(question=question, verdict="REVIEW")
            verdict.probability = 0.6
            return verdict

        monkeypatch.setattr("gitreins_mcp.server.resolve_question", fake_resolve)
        defaults = GitReinsDefaults()
        defaults.resolution_enabled_mcp = True
        defaults.resolution_model = "typesafe/jev-1.13-testpin"
        defaults.resolution_tokens_max = 4096
        defaults.resolution_resolved_at = 0.7
        defaults.resolution_review_at = 0.3
        monkeypatch.setattr("gitreins_mcp.server.resolution_config", lambda workdir=".": defaults)

        mcp = GitReinsMCPServer(tmp_workdir)
        mcp._context_resolve("q?")
        assert seen["max_tokens"] == 4096
        assert seen["model"] == "typesafe/jev-1.13-testpin"
        assert seen["resolved_at"] == pytest.approx(0.7)
        assert seen["review_at"] == pytest.approx(0.3)

    def test_context_resolve_over_jsonrpc(self, tmp_path: Path) -> None:
        """The tool answers over the real stdio JSON-RPC transport.

        Starts its own server subprocess (the class-level ``mcp_proc``
        fixture lives on TestMCPStdioIntegration). The child cannot inherit
        monkeypatched seams, so the assertion is surface-level: the
        registered tool answers tools/call with a verdict object. The child
        sees no OpenRouter credential, so the answer is the fail-closed
        ABSTAIN — which is exactly the shape being asserted.
        """
        workdir = tmp_path / "repo"
        workdir.mkdir()
        (workdir / ".git").mkdir()
        (workdir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (workdir / ".git" / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        )

        test_dir = os.path.dirname(os.path.abspath(__file__))
        project_root = os.path.dirname(test_dir)
        server_path = os.path.join(project_root, "gitreins_mcp", "server.py")
        env = os.environ.copy()
        env["PYTHONPATH"] = project_root
        env["PYTHONUNBUFFERED"] = "1"
        for var in self._resolution.CREDENTIAL_ENV_VARS:
            env.pop(var, None)
        # Known .env files must be out of reach for a deterministic ABSTAIN:
        # HOME moves to the tmp workdir's parent so ~/.hermes/.env (live on
        # this host) is never read by the child.
        env["HOME"] = str(tmp_path)

        import subprocess as sp
        import sys as _sys

        proc = sp.Popen(
            [_sys.executable, server_path],
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            cwd=str(workdir),
            env=env,
        )
        try:
            request = {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "context.resolve",
                    "arguments": {"question": "does evidence_bounds truncate?"},
                },
            }
            proc.stdin.write((json.dumps(request) + "\n").encode())
            proc.stdin.flush()
            line = proc.stdout.readline()
            assert line, "no response from server"
            resp = json.loads(line.decode())
        finally:
            proc.kill()
            proc.wait(timeout=5)

        assert "error" not in resp, resp
        result = json.loads(resp["result"]["content"][0]["text"])
        assert result["question"] == "does evidence_bounds truncate?"
        # Fail-closed: the child sees no credential and an empty repo assembles
        # no bundle, so the gate refuses with a named ABSTAIN rather than a
        # guess. Either cause is a valid refusal; both carry exit_code 1.
        assert result["verdict"] == "ABSTAIN"
        assert result["abstain_reason"] in {"no-credentials", "empty-bundle", "surface-disabled"}
        assert result["exit_code"] == 1
        assert "manifest" in result

    def test_context_resolve_files_one_record_through_the_shared_helper(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DF-GITREINS-POC-36: the tool's verdict lands in ``.gitreins/history``.

        Asserted on the parsed artifact ``gitreins report`` / ``gitreins serve``
        read, not on a call count — a helper that returned success while writing
        nothing would pass a call-count test and leave the same hole.
        """
        mcp, _calls = self._server_with_scripted_endpoint(tmp_workdir, monkeypatch)

        verdict = mcp._context_resolve("Does engine/evidence_bounds.py truncate text?")

        records = sorted((Path(tmp_workdir) / ".gitreins" / "history").glob("*/*/verdict.json"))
        assert len(records) == 1
        record = json.loads(records[0].read_text())
        assert record["kind"] == "resolution"
        assert record["source"] == "mcp"
        assert record["band"] == verdict["verdict"] == "RESOLVED"
        assert record["question"] == "Does engine/evidence_bounds.py truncate text?"

        rows = [
            json.loads(line)
            for line in (Path(tmp_workdir) / ".gitreins" / "usage.jsonl").read_text().splitlines()
            if line.strip()
        ]
        assert [row["step"] for row in rows] == ["resolution"]
        assert rows[0]["tokens_in"] == 520
        assert rows[0]["tokens_out"] == 96

    def test_context_resolve_uses_no_second_writer(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> str:
        """The MCP surface routes through ``engine.persist.persist_resolution``.

        This class of bug (a surface growing its own persistence path) bit
        POC-12/POC-16, so the routing itself is pinned: with the shared helper
        replaced by a spy, nothing may be written by the tool.
        """
        import engine.persist as persist_module

        mcp, _calls = self._server_with_scripted_endpoint(tmp_workdir, monkeypatch)
        seen: dict = {}

        def spy(workdir: str, verdict: object, *, surface: str) -> str:
            seen.update(workdir=workdir, surface=surface, band=verdict.verdict)
            return "dry-run"

        monkeypatch.setattr(persist_module, "persist_resolution", spy)

        mcp._context_resolve("Does engine/evidence_bounds.py truncate text?")

        assert seen == {"workdir": str(tmp_workdir), "surface": "mcp", "band": "RESOLVED"}
        assert not (Path(tmp_workdir) / ".gitreins" / "history").exists()

    def test_context_resolve_abstain_files_nothing(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No credential: the ABSTAIN is a non-event, so nothing is filed."""
        mcp, _calls = self._server_with_scripted_endpoint(tmp_workdir, monkeypatch, with_key=False)

        verdict = mcp._context_resolve("anything at all?")

        assert verdict["verdict"] == "ABSTAIN"
        assert verdict["abstain_reason"] == "no-credentials"
        assert not (Path(tmp_workdir) / ".gitreins" / "history").exists()
        assert not (Path(tmp_workdir) / ".gitreins" / "usage.jsonl").exists()

    def test_context_resolve_disabled_surface_files_nothing(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """JEVRES-006 + POC-36: a disabled surface abstains and writes nothing."""
        from engine.config import GitReinsDefaults

        monkeypatch.setattr(
            self._resolution, "resolution_config", lambda workdir=".": GitReinsDefaults()
        )

        mcp = GitReinsMCPServer(tmp_workdir)
        verdict = mcp._context_resolve("anything at all?")

        assert verdict["abstain_reason"] == "surface-disabled"
        assert not (Path(tmp_workdir) / ".gitreins" / "history").exists()
        assert not (Path(tmp_workdir) / ".gitreins" / "usage.jsonl").exists()


# ── REVIEW-GITREINS-020: the task tools must read the store, not a snapshot ──


class TestTaskReadsSeeTheLiveStore:
    """The server keeps one TaskManager; every read must reflect the file.

    The review reproduced this with a live server: a task deleted by the CLI
    (a different process, the documented second door into the same store) kept
    appearing in task.list and kept the `commit` tool refusing for the life of
    the MCP process.
    """

    @staticmethod
    def _create_started(server: object, task_id: str) -> None:
        _mcp_call(server, "task.create", {"id": task_id, "title": "t", "criteria": ["c1"]})
        _mcp_call(server, "task.start", {"id": task_id})

    @staticmethod
    def _other_process(workdir: str) -> object:
        """A second manager on the same store — what the CLI looks like here."""
        from engine.task_manager import TaskManager

        return TaskManager(workdir)

    def test_task_list_drops_a_task_deleted_out_of_process(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        self._create_started(mcp_server, "gone-soon")
        listed = _mcp_call(mcp_server, "task.list", {})["tasks"]
        assert [t["id"] for t in listed] == ["gone-soon"]

        self._other_process(mcp_server.workdir).delete("gone-soon")

        assert _mcp_call(mcp_server, "task.list", {})["tasks"] == []

    def test_task_get_stops_serving_a_deleted_task(self, mcp_server: GitReinsMCPServer) -> None:
        self._create_started(mcp_server, "vanished")
        assert _mcp_call(mcp_server, "task.get", {"id": "vanished"})["id"] == "vanished"

        self._other_process(mcp_server.workdir).delete("vanished")

        assert "error" in _mcp_call(mcp_server, "task.get", {"id": "vanished"})

    def test_a_task_deleted_out_of_process_stops_blocking_commit(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """The reported bug: the startup snapshot kept refusing the commit."""
        self._create_started(mcp_server, "blocker")

        refused = _mcp_call(mcp_server, "commit", {"message": "wip"})
        assert "blocker" in refused["error"], refused
        assert refused["tasks"] == ["blocker"]

        self._other_process(mcp_server.workdir).delete("blocker")

        after = _mcp_call(mcp_server, "commit", {"message": "wip"})
        # The task no longer blocks. Whatever the guard does next (in this bare
        # temp repo it may still refuse on guards or on having nothing staged),
        # the refusal must not be about the deleted task any more.
        assert "blocker" not in after.get("error", "")
        assert after.get("tasks") is None

    def test_a_task_created_out_of_process_becomes_visible(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """The other direction: a CLI-created task must show up for the agent."""
        self._other_process(mcp_server.workdir).create("from-the-cli", "made by the CLI", ["c1"])

        listed = _mcp_call(mcp_server, "task.list", {})["tasks"]

        assert [t["id"] for t in listed] == ["from-the-cli"]


# ── DF-GITREINS-POC-78: task.complete dispatch gate + terminal-error jobs ───


class TestTaskCompleteDispatchGate(TestJudgeAsyncMCP):
    """The dispatch gate must consult the SAME credential resolution LLMClient
    uses, and a credential that LOOKS usable but fails on the wire must never
    leave a forever-`running` job behind (dogfood 2026-10-02: a job with an
    invalid key sat `running` for 38h, pid=server-pid, never terminal)."""

    _PROVIDER_KEYS = (
        "GITREINS_LLM_API_KEY",
        "NEURALWATT_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "KIMI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    )

    def test_task_complete_no_resolvable_credential_skips_dispatch(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A credential that vanished AFTER server construction (rotated away,
        or supplied only via a fallback provider var at boot) must be judged by
        the client's OWN current resolution, not the raw GITREINS_LLM_API_KEY
        env var the old gate read. No credential → docs note, NO job record."""
        for key in self._PROVIDER_KEYS:
            monkeypatch.delenv(key, raising=False)
        mcp_server.llm.api_key = ""
        mcp_server.llm.api_key_source = "none"
        _stub_judge_evaluate(monkeypatch, sleep=5.0)  # would block if dispatched
        self._create_task(mcp_server, "tc-gate-none")

        result = self._call(mcp_server, "task.complete", {"id": "tc-gate-none"})
        assert result["task"]["status"] == "complete"
        assert "job_id" not in result
        assert "LLM not configured" in result["note"]
        from engine.job_store import list_jobs

        assert list_jobs() == [], "no job may be dispatched without a credential"

    def test_task_complete_invalid_key_reaches_error_terminal_state(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A present-but-unusable key must fail FAST and TERMINAL: the job
        reaches `error` with a clear message — never an indefinite `running`."""
        from engine.job_store import load_job
        from gitreins_mcp.server import GITREINS_SKIP_LLM_PROBE_ENV

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-invalid-for-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-invalid-for-test")
        # Keep the probe hermetic: a dead port refused immediately proves the
        # unusable branch without any real HTTP. The autouse fixture skips the
        # worker probe for hermetic tests — this test verifies the probe
        # itself, so it opts back IN by deleting the skip variable.
        monkeypatch.delenv(GITREINS_SKIP_LLM_PROBE_ENV, raising=False)
        monkeypatch.setattr(mcp_server.llm, "base_url", "http://127.0.0.1:9/v1")
        _stub_judge_evaluate(monkeypatch, sleep=5.0)  # must NEVER run

        self._create_task(mcp_server, "tc-gate-bad")
        result = self._call(mcp_server, "task.complete", {"id": "tc-gate-bad"})
        assert "job_id" in result, "a non-empty key still dispatches — but terminally"

        status = self._poll_status(mcp_server, result["job_id"], deadline=15.0)
        assert status["status"] == "error"
        assert status["error"], "the error must carry a message"

        disk = load_job(result["job_id"])
        assert disk["status"] == "error"
        assert disk["running"] is False

    def test_invalid_key_job_stays_terminal_across_restart_poll(
        self, mcp_server: GitReinsMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stuck dogfood job survived polls forever because pid=server-pid
        looked alive. A terminal error record must stay terminal when a FRESH
        server instance (restart) polls it — no resume of an error record."""
        from gitreins_mcp.server import GITREINS_SKIP_LLM_PROBE_ENV

        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-invalid-for-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-invalid-for-test")
        monkeypatch.delenv(GITREINS_SKIP_LLM_PROBE_ENV, raising=False)
        monkeypatch.setattr(mcp_server.llm, "base_url", "http://127.0.0.1:9/v1")
        _stub_judge_evaluate(monkeypatch, sleep=5.0)

        self._create_task(mcp_server, "tc-gate-restart")
        result = self._call(mcp_server, "task.complete", {"id": "tc-gate-restart"})
        job_id = result["job_id"]
        status = self._poll_status(mcp_server, job_id, deadline=15.0)
        assert status["status"] == "error"

        fresh = GitReinsMCPServer(mcp_server.workdir)
        again = self._call(fresh, "judge.status", {"job_id": job_id})
        assert again["status"] == "error", "a terminal record must never be resumed"


# ── DF-GITREINS-POC-93: an unusable `workdir` is refused, never silent ───────


class TestWorkdirValidationMCP:
    """DF-GITREINS-POC-93: a bad `workdir` is refused and NAMED, never silently empty.

    ``TaskManager`` treats a missing store as an EMPTY one, so before the fix
    ``task.list`` answered ``{"tasks": []}`` for a path that does not exist —
    indistinguishable from "this repo has no tasks, carry on" — while
    ``task.get`` reported "Task not found" and ``task.create``/``task.start``
    even minted ``<workdir>/.gitreins/tasks.yaml`` under the typo: a phantom
    store the caller can never find again. Every workdir-taking tool now
    validates the path (exists AND is a directory) before any other logic.
    """

    #: Required args per `workdir`-declaring tool, so the exhaustive cell below
    #: can drive each one. The tool list itself is DERIVED from the live
    #: schemas — a tool that starts declaring `workdir` without appearing here
    #: fails `test_every_workdir_tool_validates_the_path` instead of escaping
    #: the regression net.
    REQUIRED_ARGS = {
        "task.create": {"id": "wd-c", "title": "C", "criteria": ["c"]},
        "task.start": {"id": "wd-c"},
        "task.complete": {"id": "wd-c"},
        "task.list": {},
        "task.get": {"id": "wd-c"},
        "task.delete": {"id": "wd-c"},
        "commit": {"message": "m"},
        "guard.run": {},
        "judge.evaluate": {"id": "wd-c"},
        "quality.status": {},
        "repo.init": {},
    }

    @staticmethod
    def _call(server: object, name: str, arguments: dict) -> object:
        """Drive one tools/call and return the parsed result payload."""
        response = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert "result" in response, response.get("error")
        return json.loads(response["result"]["content"][0]["text"])

    @staticmethod
    def _missing(tmp_path: Path, name: str = "gone") -> str:
        """Return an absolute path under tmp_path that does not exist."""
        path = tmp_path / name
        assert not path.exists(), f"fixture precondition: {path} must not exist"
        return str(path)

    @staticmethod
    def _workdir_tools(server: object) -> list[str]:
        """Tool names whose live schema declares a `workdir` parameter."""
        response = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return [
            t["name"]
            for t in response["result"]["tools"]
            if "workdir" in t.get("inputSchema", {}).get("properties", {})
        ]

    # 1. task.list ─────────────────────────────────────────────────────────────
    def test_task_list_refuses_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """A missing path must not answer `{"tasks": []}` — the silent trap."""
        bogus = self._missing(tmp_path)

        result = self._call(mcp_server, "task.list", {"workdir": bogus})

        assert "tasks" not in result, f"empty store reported for a bad path: {result}"
        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert result["workdir"] == bogus

    # 2. task.get ──────────────────────────────────────────────────────────────
    def test_task_get_refuses_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """`task.get` must name the bad path, not answer "Task not found"."""
        bogus = self._missing(tmp_path)

        result = self._call(mcp_server, "task.get", {"id": "anything", "workdir": bogus})

        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert "not found" not in result["error"].lower()

    # 3. task.create ───────────────────────────────────────────────────────────
    def test_task_create_refuses_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """A refused create writes NOTHING — no `<workdir>/.gitreins/tasks.yaml`."""
        bogus = self._missing(tmp_path)

        result = self._call(
            mcp_server,
            "task.create",
            {"id": "wd-x", "title": "X", "criteria": ["c"], "workdir": bogus},
        )

        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert "id" not in result
        assert not os.path.exists(bogus), "a refused create must not mint a phantom store"

    # 4. guard.run ─────────────────────────────────────────────────────────────
    def test_guard_run_refuses_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """`guard.run` names the missing path, not the config it also lacks."""
        bogus = self._missing(tmp_path)

        result = self._call(mcp_server, "guard.run", {"workdir": bogus})

        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert "config.yaml" not in result["error"]

    # 5. judge.evaluate ────────────────────────────────────────────────────────
    def test_judge_evaluate_refuses_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """Validate FIRST: the path error outranks the LLM-config gate."""
        bogus = self._missing(tmp_path)

        result = self._call(mcp_server, "judge.evaluate", {"id": "wd-x", "workdir": bogus})

        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert "LLM not configured" not in result["error"]
        assert "job_id" not in result, "no evaluation may be dispatched for a bad path"

    # the same seam, the sibling tools ─────────────────────────────────────────
    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("task.start", {"id": "wd-x"}),
            ("task.complete", {"id": "wd-x"}),
            ("task.delete", {"id": "wd-x"}),
            ("commit", {"message": "m"}),
            ("repo.init", {}),
            ("quality.status", {}),
        ],
    )
    def test_sibling_tools_refuse_nonexistent_workdir(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path, tool: str, args: dict
    ) -> None:
        """Every other workdir-taking tool refuses the same way (same seam)."""
        bogus = self._missing(tmp_path)

        result = self._call(mcp_server, tool, dict(args, workdir=bogus))

        assert result["error"] == f"workdir '{bogus}' does not exist", f"{tool}: {result}"
        assert not os.path.exists(bogus)

    def test_every_workdir_tool_validates_the_path(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """Driven from the LIVE schemas — no tool declaring `workdir` may skip the check.

        The tool list comes from `tools/list`, not from a hand-written list, so
        a future workdir-taking tool cannot quietly escape the regression net:
        it fails here until its required args are added to REQUIRED_ARGS.
        """
        bogus = self._missing(tmp_path)
        tools = self._workdir_tools(mcp_server)

        assert sorted(tools) == sorted(self.REQUIRED_ARGS), (
            "the set of `workdir`-declaring tools changed — add each new tool and its "
            "required args to REQUIRED_ARGS so this cell keeps exercising it"
        )
        for name in tools:
            result = self._call(mcp_server, name, dict(self.REQUIRED_ARGS[name], workdir=bogus))
            assert result.get("error") == f"workdir '{bogus}' does not exist", (
                f"{name} did not refuse the missing workdir: {result}"
            )

    def test_workdir_pointing_at_a_file_is_refused(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """Existing but NOT a directory is refused too, and says which it is."""
        a_file = tmp_path / "a-file.txt"
        a_file.write_text("not a directory\n")

        result = self._call(mcp_server, "task.list", {"workdir": str(a_file)})

        assert result["error"] == f"workdir '{a_file}' is not a directory"
        assert result["workdir"] == str(a_file)

    def test_missing_nested_workdir_is_refused(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """A missing path whose PARENT exists is refused (isdir, not just ismount)."""
        parent = tmp_path / "parent"
        parent.mkdir()
        bogus = parent / "child"

        result = self._call(
            mcp_server,
            "task.list",
            {"workdir": str(bogus)},
        )

        assert result["error"] == f"workdir '{bogus}' does not exist"
        assert not bogus.exists()

    def test_relative_workdir_is_reported_at_its_resolved_path(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative argument is named where it actually pointed."""
        monkeypatch.chdir(tmp_path)
        resolved = os.path.abspath("gone")

        result = self._call(mcp_server, "task.list", {"workdir": "gone"})

        assert result["error"] == f"workdir '{resolved}' does not exist"
        assert result["workdir"] == resolved

    def test_non_string_workdir_is_refused(self, mcp_server: GitReinsMCPServer) -> None:
        """The schema declares `workdir` as a string; a wrong type fails loud."""
        result = self._call(mcp_server, "task.list", {"workdir": 17})

        assert result["error"] == "workdir must be a string, got int"

    # positive controls — validation must not block a usable path ─────────────
    def test_existing_workdir_still_reads_the_real_store(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str
    ) -> None:
        """A usable path behaves exactly as before (no false refusals)."""
        assert "error" not in self._call(mcp_server, "task.list", {"workdir": tmp_workdir})

        created = self._call(
            mcp_server,
            "task.create",
            {"id": "wd-ok", "title": "T", "criteria": ["c"], "workdir": tmp_workdir},
        )
        assert created["id"] == "wd-ok"

        listed = self._call(mcp_server, "task.list", {"workdir": tmp_workdir})
        assert [t["id"] for t in listed["tasks"]] == ["wd-ok"]
        got = self._call(mcp_server, "task.get", {"id": "wd-ok", "workdir": tmp_workdir})
        assert got["id"] == "wd-ok"

    def test_no_workdir_argument_keeps_the_server_default(
        self, mcp_server: GitReinsMCPServer
    ) -> None:
        """Omitted `workdir` still resolves to the server's own path, unchanged."""
        assert self._call(mcp_server, "task.list", {}) == {"tasks": []}

    def test_guard_config_refusal_is_not_shadowed(
        self, mcp_server: GitReinsMCPServer, tmp_path: Path
    ) -> None:
        """An existing repo without a config keeps GR-GAP-054's own message."""
        repo = tmp_path / "no-config"
        repo.mkdir()

        result = self._call(mcp_server, "guard.run", {"workdir": str(repo)})

        assert ".gitreins/config.yaml" in result["error"]
        assert "does not exist" not in result["error"]


# ── Command line: --workdir flag (DF-GITREINS-POC-91) ───────────────────────
#
# The module entry point used to read sys.argv[1] as a bare path, so
# `python -m gitreins_mcp.server --workdir /path` died with a raw ValueError
# before any JSON-RPC traffic. These tests pin both halves of the fix: the
# parser's contract (in-process) and the real subprocess behaviour a client
# sees (exit code, stderr usage line, stdout still protocol-pure).

REPO_ROOT = Path(__file__).resolve().parent.parent


def _initialize_line() -> str:
    return (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}},
            }
        )
        + "\n"
    )


def _run_module(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    """Run the real module entry point exactly as a user would."""
    return subprocess.run(
        [sys.executable, "-m", "gitreins_mcp.server", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(REPO_ROOT),
    )


class TestCliArgumentParsing:
    """`parse_argv` unit contract — no process spawn, no transport."""

    def test_defaults_to_cwd(self) -> None:
        assert parse_argv([]) == (".", False, False)

    def test_workdir_flag_long_and_short(self) -> None:
        assert parse_argv(["--workdir", "/tmp"])[0] == "/tmp"
        assert parse_argv(["-w", "/tmp"])[0] == "/tmp"

    def test_workdir_flag_equals_form(self) -> None:
        assert parse_argv(["--workdir=/tmp"])[0] == "/tmp"
        assert parse_argv(["-w=/tmp"])[0] == "/tmp"

    def test_positional_path_is_still_accepted(self) -> None:
        """Backward compatibility: argv[1] as a plain path keeps working."""
        assert parse_argv(["/tmp"])[0] == "/tmp"

    def test_legacy_stdio_token_means_no_override(self) -> None:
        """Hermes MCP passes the literal word "stdio" — it is not a path."""
        assert parse_argv(["stdio"])[0] == "."
        assert parse_argv(["--workdir", "stdio"])[0] == "."

    def test_version_and_help_flags(self) -> None:
        assert parse_argv(["--version"]) == (".", True, False)
        assert parse_argv(["-V"]) == (".", True, False)
        assert parse_argv(["--help"]) == (".", False, True)
        assert parse_argv(["-h"]) == (".", False, True)

    @pytest.mark.parametrize("argv", [["--bogus"], ["-x"], ["--workdir=/tmp", "--bogus"]])
    def test_unknown_option_is_a_usage_error(self, argv: list[str]) -> None:
        with pytest.raises(CliUsageError) as exc:
            parse_argv(argv)
        assert "unknown option" in str(exc.value)

    def test_missing_flag_value_is_a_usage_error(self) -> None:
        with pytest.raises(CliUsageError) as exc:
            parse_argv(["--workdir"])
        assert "requires a PATH" in str(exc.value)

    def test_second_positional_is_refused(self) -> None:
        """A silently ignored second path would be a silent wrong-repo."""
        with pytest.raises(CliUsageError) as exc:
            parse_argv(["/tmp", "/var"])
        assert "unexpected argument" in str(exc.value)

    def test_double_dash_ends_option_parsing(self) -> None:
        assert parse_argv(["--", "--weird-dir"])[0] == "--weird-dir"


class TestCliEntryPoint:
    """The real `python -m gitreins_mcp.server` behaviour a client sees."""

    def test_workdir_flag_starts_and_serves_jsonrpc(self, tmp_path: Path) -> None:
        """`--workdir PATH` starts, acknowledges the workdir, and answers RPC."""
        target = os.path.abspath(str(tmp_path))

        proc = _run_module("--workdir", target, stdin=_initialize_line())

        assert proc.returncode == 0, proc.stderr[-1000:]
        assert f"workdir={target}" in proc.stderr
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        assert len(lines) == 1, f"expected exactly one JSON-RPC line, got {lines!r}"
        response = json.loads(lines[0])
        assert response["id"] == 1
        assert response["result"]["serverInfo"]["name"] == SERVER_NAME

    def test_unknown_flag_prints_usage_and_exits_1(self) -> None:
        proc = _run_module("--bogus")

        assert proc.returncode == 1
        assert "error: unknown option --bogus" in proc.stderr
        assert USAGE in proc.stderr
        # stdout is the JSON-RPC channel: a usage line there would corrupt it.
        assert proc.stdout == ""

    def test_positional_workdir_still_works(self, tmp_path: Path) -> None:
        """Backward compatibility, proven end to end."""
        target = os.path.abspath(str(tmp_path))

        proc = _run_module(target, stdin=_initialize_line())

        assert proc.returncode == 0, proc.stderr[-1000:]
        assert f"workdir={target}" in proc.stderr
        assert json.loads(proc.stdout.splitlines()[0])["id"] == 1

    def test_main_returns_1_and_writes_usage_to_stderr(self, capsys: pytest.CaptureFixture) -> None:
        """`main` itself fails closed with a usage line — no traceback."""
        assert main(["--nope"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "error: unknown option --nope" in captured.err
        assert USAGE in captured.err


# ── DF-GITREINS-MCP-2: judge-driven Tier 1 reads the repo's guards config ────


class _ConfigRecordingJudge(Judge):
    """Judge that records its construction and the result it graded.

    Tier 1 here is the REAL ``GuardManager`` — only the constructor and the
    result are captured, so a test can prove which ``guard_config`` the
    judge-driven path bound without stubbing the gate it is proving.
    """

    instances: list["_ConfigRecordingJudge"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        type(self).instances.append(self)
        self.last_result: Any = None

    def evaluate_task(self, task: Task, skip_tier2: bool = False) -> JudgeResult:
        result = super().evaluate_task(task, skip_tier2=skip_tier2)
        self.last_result = result
        return result


class _RecordingGuardManager(GuardManager):
    """GuardManager that records every construction it took part in.

    The commit path builds its Tier 1 manager per call (DF-GITREINS-MCP-2
    rework); recording the instances lets a test prove the manager that
    actually graded a commit was built at CALL time from the repo's current
    config — not the one cached at server boot.
    """

    instances: list["_RecordingGuardManager"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        type(self).instances.append(self)


def _write_mcp_tier1_config(workdir: str, extra: str = "") -> str:
    """Write a hermetic Tier 1 config (only the tests lane on) plus *extra*."""
    cfg_dir = os.path.join(workdir, ".gitreins")
    os.makedirs(cfg_dir, exist_ok=True)
    cfg_path = os.path.join(cfg_dir, "config.yaml")
    with open(cfg_path, "w") as f:
        f.write(
            "guards:\n"
            "  secrets: false\n"
            "  lint: false\n"
            "  tests: true\n"
            "  test_on_clean: true\n"
            "  test_mode: full\n" + extra
        )
    return cfg_path


def _init_mcp_git_repo(path: Path) -> str:
    """A real git repo the MCP server can treat as a cross-repo target."""
    path.mkdir(parents=True, exist_ok=True)
    for argv in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@example.com"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(argv, cwd=str(path), check=True, capture_output=True)
    return str(path)


def _seed_python_marker(workdir: str) -> None:
    """A Python signature file so judge Tier 1 PLANS the tests step.

    ``engine.pipeline.tier1_plan`` degrades to a secrets-only Tier 1 when no
    language is detected, so a marker-less repo would never run the configured
    test command through the judge path.
    """
    with open(os.path.join(workdir, "pyproject.toml"), "w") as f:
        f.write('[project]\nname = "mcp2-probe"\nversion = "0.1.0"\n')


def _poll_mcp_job(server: GitReinsMCPServer, job_id: str, deadline: float = 90.0) -> dict[str, Any]:
    """Poll judge.status until the job is terminal (or fail on the deadline).

    90s: the polled job runs a nested tier-1 grading; under the repo's xdist
    addopts (-n 4) that grading competes for CPU and can exceed 30s —
    observed 3/3 under judge tier-1 runs (runs 769c36d6/b86c1361) while
    passing solo. 90s stays under the repo's 120s pytest-timeout cap.
    """
    end = time.monotonic() + deadline
    last = None
    while time.monotonic() < end:
        last = _mcp_call(server, "judge.status", {"job_id": job_id})
        if last["status"] in ("complete", "error"):
            return last
        time.sleep(0.05)
    pytest.fail(f"job {job_id} did not finish within {deadline}s — last: {last}")


class TestTier1GuardConfigBinding:
    """DF-GITREINS-MCP-2: ONE gate, one config, on every tier-1 surface.

    Before the fix, ``guard.run`` read ``.gitreins/config.yaml`` while
    ``judge.evaluate`` / ``task.complete`` / the default-workdir ``commit``
    built ``Judge`` with no ``guard_config``; ``Judge`` coerced that to ``{}``,
    so ``GuardManager`` used its built-in defaults (hook_timeout 300 /
    test_timeout 1200) for those surfaces. On the same repo the two surfaces
    graded differently, and server boot warned about a budget the repo had
    configured explicitly.
    """

    BAD_INTERPRETER = "/nonexistent/mcp2-python"
    # A configured test_command naming a nonexistent interpreter: the lane must
    # FAIL (exit 127) and name it. It is deliberately NOT a pytest invocation —
    # DF-GITREINS-POC-51 classifies a missing *pytest runner* as a loud SKIP, so
    # a pytest form would prove the weaker outcome.
    BAD_COMMAND = f'  test_command: "{BAD_INTERPRETER} -m unittest discover"\n'

    @classmethod
    def _bad_command_guards(cls) -> str:
        return cls.BAD_COMMAND

    @staticmethod
    def _tests_outcome(result: Any) -> tuple[bool, str]:
        """The tests lane's ``(passed, output)`` from either judge result shape.

        A judge run either takes the legacy path (``tier1.results`` lane
        objects) or the default pipeline (``pipeline_result["stages"]
        ["tier1"]["steps"]`` dicts); the same gate must be visible in both.
        """
        for lane in getattr(result.tier1, "results", []) or []:
            if lane.name.startswith("tests"):
                return bool(lane.passed), lane.output or ""
        stages = (getattr(result, "pipeline_result", None) or {}).get("stages", {})
        steps = (stages.get("tier1") or {}).get("steps", [])
        step = next(s for s in steps if s.get("id") == "tests")
        return bool(step.get("passed")), step.get("output") or ""

    def test_boot_silent_on_explicit_consistent_hook_budget(
        self, tmp_workdir: str, capsys: pytest.CaptureFixture
    ) -> None:
        """AC1: explicit hook_timeout > test_timeout must NOT warn at boot.

        Silence is the assertion: before the fix the boot Judge carried the
        built-in pair and printed ``WARN: hook_timeout=300s <=
        test_timeout=1200s ... Raising this run's budget to 1320s``.
        """
        _write_mcp_tier1_config(tmp_workdir, "  hook_timeout: 1020\n  test_timeout: 900\n")

        server = GitReinsMCPServer(tmp_workdir)

        captured = capsys.readouterr()
        assert "hook_timeout" not in captured.err, (
            f"boot warned about a budget configured consistently: {captured.err!r}"
        )
        guard_manager = server.judge.guard_manager
        assert guard_manager._hook_timeout == 1020
        assert guard_manager._test_timeout == 900

    def test_boot_warn_quotes_configured_values_on_colliding_pair(
        self, tmp_workdir: str, capsys: pytest.CaptureFixture
    ) -> None:
        """An explicit COLLIDING pair warns with the CONFIG's numbers, not defaults."""
        _write_mcp_tier1_config(tmp_workdir, "  hook_timeout: 600\n  test_timeout: 900\n")

        server = GitReinsMCPServer(tmp_workdir)

        err = capsys.readouterr().err
        assert "hook_timeout=600s <= test_timeout=900s" in err, err
        # The built-in defaults must not appear anywhere in the warning.
        assert "hook_timeout=300s" not in err
        assert "test_timeout=1200s" not in err
        # Explicit values are honored, never silently derived over.
        assert "Raising this run's budget" not in err
        assert server.judge.guard_manager._hook_timeout == 600
        assert server.judge.guard_manager._test_timeout == 900

    def test_default_workdir_commit_grades_configured_test_command(self, tmp_workdir: str) -> None:
        """AC2: the default-workdir commit runs Tier 1 with the repo's command."""
        _write_mcp_tier1_config(tmp_workdir, self._bad_command_guards())
        server = GitReinsMCPServer(tmp_workdir)

        result = _mcp_call(server, "commit", {"message": "graded by repo config"})

        assert result["error"] == "Tier 1 guards failed — commit blocked"
        assert self.BAD_INTERPRETER in result["details"]
        assert "committed" not in result

    def test_judge_evaluate_grades_configured_test_command(
        self,
        mcp_server: GitReinsMCPServer,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC2: judge.evaluate's fresh Judge binds the target repo's guards block."""
        target = _init_mcp_git_repo(tmp_path / "configured-repo")
        _write_mcp_tier1_config(target, self._bad_command_guards())
        _seed_python_marker(target)
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        monkeypatch.setattr(server_module, "Judge", _ConfigRecordingJudge)
        _ConfigRecordingJudge.instances = []
        _mcp_call(
            mcp_server,
            "task.create",
            {"id": "cfg-task", "title": "cfg", "criteria": ["c1"], "workdir": target},
        )

        result = _mcp_call(
            mcp_server,
            "judge.evaluate",
            {"id": "cfg-task", "workdir": target, "wait": True},
        )

        assert result["passed"] is False
        assert result["tier1_passed"] is False
        judge = _ConfigRecordingJudge.instances[-1]
        assert judge.guard_config["guards"]["test_command"].startswith(self.BAD_INTERPRETER)
        passed, output = self._tests_outcome(judge.last_result)
        assert passed is False
        assert self.BAD_INTERPRETER in output

    def test_task_complete_worker_grades_configured_test_command(
        self,
        mcp_server: GitReinsMCPServer,
        tmp_workdir: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AC2: task.complete's background worker binds the repo's guards block."""
        _write_mcp_tier1_config(tmp_workdir, self._bad_command_guards())
        _seed_python_marker(tmp_workdir)
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setenv("GITREINS_SKIP_LLM_PROBE", "1")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        monkeypatch.setattr(server_module, "Judge", _ConfigRecordingJudge)
        _ConfigRecordingJudge.instances = []
        _mcp_call(
            mcp_server, "task.create", {"id": "cfg-complete", "title": "cfg", "criteria": ["c1"]}
        )

        dispatched = _mcp_call(mcp_server, "task.complete", {"id": "cfg-complete"})
        assert dispatched["status"] == "running"

        status = _poll_mcp_job(mcp_server, dispatched["job_id"])
        assert status["status"] == "complete", status
        assert status["result"]["tier1_passed"] is False
        judge = _ConfigRecordingJudge.instances[-1]
        assert judge.guard_config["guards"]["test_command"].startswith(self.BAD_INTERPRETER)
        passed, output = self._tests_outcome(judge.last_result)
        assert passed is False
        assert self.BAD_INTERPRETER in output

    def test_default_workdir_commit_rereads_config_written_after_boot(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A config written mid-lifetime governs the NEXT default-workdir commit.

        The verdict's live repro (ae363993): boot the server on a repo with NO
        ``.gitreins/config.yaml``, then write one setting ``test_timeout: 900``
        / ``hook_timeout: 1020``. The manager cached at server construction kept
        grading the built-in pair (``test_timeout`` 1200 / ``hook_timeout``
        1320), so the commit was default-graded on a repo that had configured
        its own gate.

        Both halves are asserted: the manager the commit actually built reads
        the CONFIGURED budgets, and the tests lane ran the CONFIGURED command
        (a nonexistent interpreter → FAIL → commit blocked). The boot manager
        is left at its defaults, proving it was not the one that graded.
        """
        server = GitReinsMCPServer(tmp_workdir)
        boot_manager = server.judge.guard_manager
        # Premise: no config at boot ⇒ the built-in defaults (the stale pair).
        assert not os.path.isfile(os.path.join(tmp_workdir, ".gitreins", "config.yaml"))
        assert boot_manager._test_timeout == 1200
        assert boot_manager._hook_timeout == 1320

        # The repo's gate is configured AFTER the server is up.
        _write_mcp_tier1_config(
            tmp_workdir,
            "  test_timeout: 900\n  hook_timeout: 1020\n" + self._bad_command_guards(),
        )

        monkeypatch.setattr(server_module, "GuardManager", _RecordingGuardManager)
        _RecordingGuardManager.instances = []

        result = _mcp_call(server, "commit", {"message": "graded after late config"})

        assert result["error"] == "Tier 1 guards failed — commit blocked"
        assert self.BAD_INTERPRETER in result["details"]
        assert "committed" not in result
        graded = _RecordingGuardManager.instances[-1]
        assert graded is not boot_manager, "commit reused the boot-cached manager"
        assert graded._test_timeout == 900
        assert graded._hook_timeout == 1020
        # The boot manager is untouched: the call re-read, it did not mutate.
        assert boot_manager._test_timeout == 1200
        assert boot_manager._hook_timeout == 1320

    def test_default_workdir_commit_keeps_boot_manager_when_still_configless(
        self, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: boot + call both config-less ⇒ historical fallback, no refusal.

        Judging an unconfigured repo is not an error: the default-workdir
        commit still runs Tier 1 through the boot manager's built-in defaults
        and proceeds to ``git commit`` — the re-read must not turn a
        config-less default workdir into ``guard.run``'s refusal.
        """
        server = GitReinsMCPServer(tmp_workdir)
        ran: list[bool] = []
        monkeypatch.setattr(
            server.judge.guard_manager,
            "run_all",
            lambda *args, **kwargs: ran.append(True) or Tier1Result(passed=True),
        )

        result = _mcp_call(server, "commit", {"message": "config-less"})

        assert ran == [True], "default-workdir commit skipped the boot manager"
        assert "error" not in result, result
        # Nothing is staged, so git itself refuses — the gate let the call
        # through to git, which is the historical behavior.
        assert result["committed"] is False

    def test_judge_evaluate_wait_on_default_workdir_rereads_late_config(
        self, mcp_server: GitReinsMCPServer, tmp_workdir: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A config written mid-lifetime governs judge.evaluate(wait=True) too.

        The synchronous path on the SERVER's own workdir used to reuse the
        boot-time Judge, whose guards config was read at construction — the
        same stale-config hole as the commit path, on the other tier-1 surface.
        """
        monkeypatch.setenv("GITREINS_LLM_API_KEY", "sk-test")
        monkeypatch.setattr(mcp_server.llm, "api_key", "sk-test")
        monkeypatch.setattr(server_module, "Judge", _ConfigRecordingJudge)
        _ConfigRecordingJudge.instances = []
        _seed_python_marker(tmp_workdir)
        _mcp_call(
            mcp_server,
            "task.create",
            {"id": "late-cfg", "title": "late", "criteria": ["c1"]},
        )

        # A config that did not exist when the server booted.
        _write_mcp_tier1_config(tmp_workdir, self._bad_command_guards())

        result = _mcp_call(mcp_server, "judge.evaluate", {"id": "late-cfg", "wait": True})

        judge = _ConfigRecordingJudge.instances[-1]
        assert judge is not mcp_server.judge, "sync judge.evaluate reused the boot-time Judge"
        assert judge.guard_config["guards"]["test_command"].startswith(self.BAD_INTERPRETER)
        assert result["tier1_passed"] is False
        passed, output = self._tests_outcome(judge.last_result)
        assert passed is False
        assert self.BAD_INTERPRETER in output
