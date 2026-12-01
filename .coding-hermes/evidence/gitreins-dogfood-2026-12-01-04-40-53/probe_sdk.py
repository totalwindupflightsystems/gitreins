#!/usr/bin/env python3
"""Dogfood official-SDK MCP client probe for the gitreins MCP surface.

Uses the official `mcp` python SDK (stdio transport + ClientSession, the same
class a real integrator would reach for) against the scratch HEAD copy of
gitreins_mcp/server.py. Records booleans, tool census, one real workflow call
and latencies. Usage: probe_sdk.py <scratch-root> <evidence-dir> <python-bin>
"""

import asyncio
import json
import os
import sys
import time

ROOT = sys.argv[1]
EVID = sys.argv[2]

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

env = dict(os.environ)
env["PYTHONPATH"] = ROOT
env.pop("GITREINS_LLM_API_KEY", None)

params = StdioServerParameters(
    command=sys.argv[3],
    args=[os.path.join(ROOT, "gitreins_mcp", "server.py"), "--workdir", ROOT],
    env=env,
    cwd=ROOT,
)

results = {"timings_ms": {}, "checks": {}}


async def main():
    t0 = time.perf_counter()
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            si = getattr(init, "server_info", None)
            results["server_info"] = {"name": si.name, "version": si.version} if si else None
            results["negotiated_protocol"] = str(init.protocol_version)
            results["timings_ms"]["initialize"] = round((time.perf_counter() - t0) * 1000, 2)
            listing = await session.list_tools()
            tools_row = listing.tools if hasattr(listing, "tools") else listing[0]
            names = [t.name for t in tools_row]
            results["live_tool_names"] = names
            results["live_tool_count"] = len(names)

            # ping straight through the official SDK (base-protocol MUST per spec)
            try:
                t1 = time.perf_counter()
                await session.send_ping()
                results["checks"]["sdk_ping_ok"] = True
                results["timings_ms"]["sdk_ping"] = round((time.perf_counter() - t1) * 1000, 2)
            except Exception as exc:  # noqa: BLE001
                results["checks"]["sdk_ping_ok"] = False
                results["checks"]["sdk_ping_error"] = f"{type(exc).__name__}: {exc}"

            crit = [
                "A scratch marker file exists with the agreed content. "
                "FAILIF: /tmp/dogfood-gitreins-044053/evidence does not exist. "
                "PROOF: test -d /tmp/dogfood-gitreins-044053/evidence",
            ]
            t2 = time.perf_counter()
            created = await session.call_tool(
                "task.create",
                {"id": "dogfood-sdk-1", "title": "Dogfood SDK task", "criteria": crit},
            )
            results["timings_ms"]["task.create"] = round((time.perf_counter() - t2) * 1000, 2)
            results["task_create_text"] = " ".join(
                c.text for c in created.content if hasattr(c, "text")
            )[:300]
            results["checks"]["task_create_ok"] = not created.is_error

            t3 = time.perf_counter()
            started = await session.call_tool("task.start", {"id": "dogfood-sdk-1"})
            results["timings_ms"]["task.start"] = round((time.perf_counter() - t3) * 1000, 2)
            results["task_start_text"] = " ".join(
                c.text for c in started.content if hasattr(c, "text")
            )[:200]

            listed = await session.call_tool("task.list", {})
            lst = " ".join(c.text for c in listed.content if hasattr(c, "text"))
            results["checks"]["task_list_contains"] = "dogfood-sdk-1" in lst

            # negative call through the SDK (SDK surfaces -32602 as MCPError)
            try:
                neg = await session.call_tool("task.start", {})
                results["neg_sdk_call"] = {
                    "isError": bool(neg.is_error),
                    "raised": None,
                    "text": " ".join(c.text for c in neg.content if hasattr(c, "text"))[:250],
                }
            except Exception as exc:  # noqa: BLE001
                results["neg_sdk_call"] = {
                    "isError": None,
                    "raised": f"{type(exc).__module__}.{type(exc).__name__}: {exc}",
                }


asyncio.run(main())
out = os.path.join(EVID, "mcp-sdk-probe.json")
with open(out, "w") as fh:
    json.dump(results, fh, indent=2)
print(json.dumps(results, indent=2))
