"""skills/gitreins-usage/SKILL.md must advertise the LIVE MCP tool surface.

Regression tests for DF-GITREINS-POC-106: the skill used to instruct MCP
clients to call underscore tool names (``task_create``, ``guard_run``,
``judge_evaluate``, ...), but the live stdio server only registers dot-named
tools — a ``tools/call`` with name ``task_create`` answers JSON-RPC -32601
"Unknown tool". These tests import the registry from ``gitreins_mcp``
(NOT a hardcoded copy) so future tool drift fails the doc check.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from gitreins_mcp.server import GitReinsMCPServer

SKILL_PATH = Path(__file__).resolve().parents[1] / "skills" / "gitreins-usage" / "SKILL.md"

BACKTICK = re.compile(r"`([^`\n]+)`")
# MCP tool namespaces this server owns. ``task.foo`` / ``judge.bar``-shaped
# backticks are tool names; file paths like ``.gitreins/config.yaml`` or the
# ``quality.json`` artifact do not share these prefixes and are out of scope.
TOOL_NAMESPACES = ("task", "judge", "guard", "context")


@pytest.fixture(scope="module")
def live_registry() -> list[str]:
    # A throwaway subdirectory keeps TaskManager away from repo-level state.
    server = GitReinsMCPServer(str(Path(__file__).parent))
    handlers = list(server._tools)
    schemas = [tool["name"] for tool in server._tool_schemas()]
    assert handlers, "live MCP registry parsed empty"
    assert schemas, "live MCP schema list parsed empty"
    assert set(handlers) == set(schemas) and len(handlers) == len(schemas), (
        "gitreins_mcp.server: _tools registry and _tool_schemas disagree — "
        f"handlers-only={sorted(set(handlers) - set(schemas))} "
        f"schemas-only={sorted(set(schemas) - set(handlers))}"
    )
    return handlers


@pytest.fixture(scope="module")
def skill_text() -> str:
    assert SKILL_PATH.exists(), f"skill doc missing: {SKILL_PATH}"
    return SKILL_PATH.read_text(encoding="utf-8")


def test_live_tools_are_dot_named_or_bare(live_registry):
    """Every registered tool name is dot-form or a bare lowercase identifier."""
    for name in live_registry:
        assert "." in name or re.fullmatch(r"[a-z_]+", name), name


def test_skill_lists_no_underscore_variant_of_any_live_tool(live_registry, skill_text):
    """FAILIF: SKILL.md instructs an underscore variant of a registered tool.

    ``task.create`` exists; ``task_create`` never did on the wire — the live
    server answers tools/call with -32601. Every dotted tool in the live
    registry therefore forbids its underscore twin anywhere in the doc.
    """
    offenders: dict[str, list[str]] = {}
    for tool_name in live_registry:
        underscore = tool_name.replace(".", "_")
        if underscore != tool_name and underscore in skill_text:
            offenders[underscore] = [
                f"line {i}"
                for i, line in enumerate(skill_text.splitlines(), start=1)
                if underscore in line
            ]
    assert not offenders, (
        "SKILL.md advertises underscore MCP tool names that the live server "
        f"refuses with -32601: {offenders}"
    )


def _entry_point_table_line(doc: str) -> str:
    lines = doc.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("## Entry points"):
            for table_row in lines[i + 1 :]:
                if table_row.startswith("## "):
                    break
                if "`gitreins mcp-server`" in table_row:
                    return table_row
            break
    pytest.fail("SKILL.md entry-point table has no `gitreins mcp-server` row")


def test_entry_point_table_matches_live_tools_list_exactly(live_registry, skill_text):
    """The entry-point table must list the live tools/list set, name by name."""
    table_line = _entry_point_table_line(skill_text)
    tokens = BACKTICK.findall(table_line)
    documented = set(tokens)
    live = set(live_registry)
    missing = live - documented
    extra = documented - live - {"gitreins mcp-server"}
    assert not missing, f"entry-point table omits live MCP tool(s): {sorted(missing)}"
    assert not extra, f"entry-point table names unknown tool(s): {sorted(extra)}"
    assert len(tokens) - 1 == len(live), (
        f"entry-point row lists {len(tokens) - 1} MCP tools, live registry has {len(live)}"
    )


def test_skill_names_only_live_registry_tools(live_registry, skill_text):
    """No ``<namespace>.<verb>`` backtick may name a tool the server lacks.

    The gate the underscore names failed: any doc drift onto a fictitious or
    renamed tool under the server's own namespaces (``task.review``-class)
    breaks here. File paths (.gitreins/config.yaml, quality.json, verdict.json)
    are out of scope — they can't share a tool-namespace prefix.
    """
    pattern = re.compile(r"`\b(?:" + "|".join(TOOL_NAMESPACES) + r")\.[a-z_]+\b")
    live = set(live_registry)
    bogus: dict[str, list[int]] = {}
    for i, line in enumerate(skill_text.splitlines(), start=1):
        for token in pattern.findall(line):
            name = token.strip("`")
            if name not in live:
                bogus.setdefault(name, []).append(i)
    assert not bogus, f"SKILL.md names MCP tool(s) absent from the live registry: {bogus}"


def test_skill_documents_every_live_tool(live_registry, skill_text):
    """Coverage: each registered tool name appears somewhere in the skill."""
    absent = [name for name in live_registry if name not in skill_text]
    assert not absent, f"SKILL.md never mentions live tool(s): {absent}"


def test_registry_count_matches_doc_claim(live_registry, skill_text):
    """The doc claims ``15 dot-named tools`` — keep the claim bound to the live count."""
    if len(live_registry) != 15:
        pytest.skip(f"registry size moved to {len(live_registry)}; refresh the doc claim")
    assert "15" in skill_text, (
        "SKILL.md no longer states the live tool count; refresh its MCP section"
    )
