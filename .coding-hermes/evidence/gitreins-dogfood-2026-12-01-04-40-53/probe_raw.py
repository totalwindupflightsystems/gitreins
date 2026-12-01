#!/usr/bin/env python3
"""Dogfood raw-NDJSON MCP transcript probe for the gitreins MCP surface.

Spawns gitreins_mcp/server.py from the scratch HEAD copy over stdio, sends
initialize / initialized / tools/list / task workflow / negative calls / ping,
captures exact response frames + per-call latencies, and checks the tool
names against the names the repo's usage skill (skills/gitreins-usage/SKILL.md)
advertises. Pure read-only against the target repo; writes results JSON.
Usage: probe_raw.py <scratch-root> <evidence-dir> <python-bin>
"""

import json
import os
import subprocess
import sys
import threading
import time

ROOT = sys.argv[1]
EVID = sys.argv[2]
PYBIN = sys.argv[3]
SERVER = os.path.join(ROOT, "gitreins_mcp", "server.py")

# Names advertised by skills/gitreins-usage/SKILL.md entry-points table
# (v1.21.0, post DF-GITREINS-POC-106 "live dot-named MCP tools").
ADVERTISED = [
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
    "quality.status",
    "propagate",
    "context.resolve",
    "repo.init",
]

env = dict(os.environ)
env["PYTHONPATH"] = ROOT
env.pop("GITREINS_LLM_API_KEY", None)  # no LLM on this walk
env.pop("GITREINS_LLM_BASE_URL", None)

results = {"frames": [], "timings_ms": {}, "checks": {}, "startup_ack": None}
checks = results["checks"]
t_boot0 = time.perf_counter()

proc = subprocess.Popen(
    [PYBIN, SERVER, "--workdir", ROOT],
    cwd=ROOT,
    env=env,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    bufsize=1,
)

ack_holder = {}


def pump_stderr():
    for line in proc.stderr:
        line = line.rstrip("\n")
        if "MCP server" in line and "stdio" in line and ack_holder.get("ack") is None:
            ack_holder["ack"] = (line, time.perf_counter())


th = threading.Thread(target=pump_stderr, daemon=True)
th.start()

_next_id = 100


def send(method, params, label, expect=True, timeout=30.0):
    """Send one JSON-RPC request, read one response, record latency+frames."""
    global _next_id
    _next_id += 1
    rid = _next_id
    req = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    t0 = time.perf_counter()
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    if not expect:
        results["frames"].append({"label": label, "request": req, "response": None})
        return None
    while time.perf_counter() - t0 < timeout:
        line = proc.stdout.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            resp = json.loads(line)
        except json.JSONDecodeError:
            results["frames"].append({"label": label, "request": req, "nonjson_line": line})
            continue
        dt = round((time.perf_counter() - t0) * 1000, 2)
        results["frames"].append({"label": label, "request": req, "response": resp, "ms": dt})
        results["timings_ms"][label] = dt
        if resp.get("id") == rid:
            return resp
    raise TimeoutError(f"no response for {label} within {timeout}s")


def notify(method, params, label):
    req = {"jsonrpc": "2.0", "method": method, "params": params}
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    results["frames"].append({"label": label, "request": req, "response": None})


failures = []

try:
    # wait for stderr ack, or just proceed — first request response signals ready
    t0 = time.perf_counter()
    while ack_holder.get("ack") is None and time.perf_counter() - t0 < 30:
        time.sleep(0.02)
    if ack_holder.get("ack"):
        ack_line, ack_t = ack_holder["ack"]
        results["startup_ack"] = ack_line
        results["timings_ms"]["boot_to_ack"] = round((ack_t - t_boot0) * 1000, 2)
    else:
        failures.append("no startup ack line on stderr within 30s")

    resp = send(
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "dogfood-raw-probe", "version": "1.0"},
        },
        "initialize",
    )
    results["server_info"] = (resp or {}).get("result", {}).get("serverInfo")
    results["negotiated_protocol"] = (resp or {}).get("result", {}).get("protocolVersion")
    checks["server_info_present"] = bool(results["server_info"])

    notify("notifications/initialized", {}, "notifications-initialized")

    resp = send("tools/list", {}, "tools.list")
    tools = (resp or {}).get("result", {}).get("tools", [])
    live_names = [t["name"] for t in tools]
    results["live_tool_names"] = live_names
    results["live_tool_count"] = len(live_names)
    missing = [n for n in ADVERTISED if n not in live_names]
    unknown = [n for n in live_names if n not in ADVERTISED]
    checks["advertised_missing"] = missing
    checks["not_advertised_live"] = unknown
    checks["advertised_names_all_live"] = not missing

    # Real workflow with documented, verifiable criteria
    crit = [
        "A scratch marker file exists with the agreed content. "
        "FAILIF: /tmp/dogfood-gitreins-044053/evidence does not exist. "
        "PROOF: test -d /tmp/dogfood-gitreins-044053/evidence",
    ]
    resp = send(
        "tools/call",
        {
            "name": "task.create",
            "arguments": {"id": "dogfood-trace-1", "title": "Dogfood trace task", "criteria": crit},
        },
        "task.create",
    )
    body = (resp or {}).get("result", {})
    content_text = " ".join(
        c.get("text", "") for c in body.get("content", []) if isinstance(c, dict)
    )
    results["task_create_text"] = content_text[:400]
    checks["task_create_ok"] = not body.get("isError") and content_text != ""

    resp = send(
        "tools/call", {"name": "task.start", "arguments": {"id": "dogfood-trace-1"}}, "task.start"
    )
    body = (resp or {}).get("result", {})
    results["task_start_text"] = " ".join(
        c.get("text", "") for c in body.get("content", []) if isinstance(c, dict)
    )[:300]

    resp = send("tools/call", {"name": "task.list", "arguments": {}}, "task.list")
    body = (resp or {}).get("result", {})
    lst = " ".join(c.get("text", "") for c in body.get("content", []) if isinstance(c, dict))
    results["task_list_text"] = lst[:500]
    checks["task_list_contains"] = "dogfood-trace-1" in lst

    resp = send(
        "tools/call", {"name": "task.get", "arguments": {"id": "dogfood-trace-1"}}, "task.get"
    )
    body = (resp or {}).get("result", {})
    get = " ".join(c.get("text", "") for c in body.get("content", []) if isinstance(c, dict))
    results["task_get_text"] = get[:600]
    checks["task_get_in_progress"] = "in_progress" in get

    # Negative: missing required argument (docs/mcp-api.md:546 expects -32602)
    resp = send(
        "tools/call",
        {"name": "task.create", "arguments": {"id": "dogfood-neg-1"}},
        "neg.task.create.missing-args",
    )
    err = (resp or {}).get("error") or {}
    results["neg_missing_args"] = {
        "code": err.get("code"),
        "message": err.get("message"),
        "data": err.get("data"),
        "result": (resp or {}).get("result"),
    }
    checks["neg_missing_args_code"] = err.get("code")

    # Negative: unknown tool (docs expect -32601)
    resp = send("tools/call", {"name": "task.does_not_exist", "arguments": {}}, "neg.unknown.tool")
    err = (resp or {}).get("error") or {}
    results["neg_unknown_tool"] = {"code": err.get("code"), "message": err.get("message")}
    checks["neg_unknown_tool_code"] = err.get("code")

    # Base protocol: ping
    try:
        resp = send("ping", {}, "ping", timeout=10)
        checks["ping_answered"] = (resp or {}).get("result") is not None
        results["ping_result"] = (resp or {}).get("result")
    except TimeoutError as exc:
        checks["ping_answered"] = False
        results["ping_result"] = str(exc)

    # Unknown method (server-level, not tools/call)
    resp = send("some/unknown/method", {}, "neg.unknown.method")
    err = (resp or {}).get("error") or {}
    results["neg_unknown_method_code"] = err.get("code")

finally:
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

results["failures"] = failures
out = os.path.join(EVID, "mcp-raw-probe.json")
with open(out, "w") as fh:
    json.dump(results, fh, indent=2)
print(
    json.dumps(
        {
            "live_tool_count": results.get("live_tool_count"),
            "boots": results["timings_ms"].get("boot_to_ack"),
            "advertised_missing": checks.get("advertised_missing"),
            "not_advertised_live": checks.get("not_advertised_live"),
            "task_create_ok": checks.get("task_create_ok"),
            "task_list_contains": checks.get("task_list_contains"),
            "task_get_in_progress": checks.get("task_get_in_progress"),
            "neg_missing_args_code": checks.get("neg_missing_args_code"),
            "neg_unknown_tool_code": checks.get("neg_unknown_tool_code"),
            "ping_answered": checks.get("ping_answered"),
            "neg_unknown_method_code": results.get("neg_unknown_method_code"),
            "server_info": results.get("server_info"),
            "timings": results["timings_ms"],
            "failures": failures,
        },
        indent=2,
    )
)
