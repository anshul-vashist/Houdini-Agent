# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""MCP bridge talking to a real (Houdini-less) MCP server over TCP, and over stdio."""

import asyncio
import json
import os
import sys

import pytest

import houdinimind.agent.mcp_bridge as bridge
import houdinimind.agent.mcp_houdini_server as server_mod
from houdinimind.agent.tools import TOOL_FUNCTIONS, TOOL_SCHEMAS


@pytest.fixture
def houdini(monkeypatch, tmp_path):
    nodes = []

    def create_node(parent_path, node_type, name="default"):
        if name == "bad":
            return {"status": "error", "message": "cannot create", "data": None}
        nodes.append(f"{parent_path}/{name}")
        return {"status": "ok", "message": "made", "data": {"path": nodes[-1], "raw": {1}}}

    monkeypatch.setitem(TOOL_FUNCTIONS, "create_node", create_node)
    monkeypatch.setattr(server_mod, "websockets", None)
    monkeypatch.setattr(server_mod, "HOU_AVAILABLE", False)
    monkeypatch.setattr(server_mod, "_data_dir", lambda: str(tmp_path))
    server = server_mod.MCPHoudiniServer(host="127.0.0.1", port=0)
    server.start()
    monkeypatch.setattr(bridge, "HOUDINI_HOST", "127.0.0.1")
    monkeypatch.setattr(bridge, "HOUDINI_PORT", server.server_socket.getsockname()[1])
    yield nodes
    server.stop()


def test_structured_result_and_tool_defaults_survive_the_bridge(houdini):
    args = {"parent_path": "/obj", "node_type": "geo", "name": None}
    result = bridge.call_tool_structured("create_node", args)
    assert result["status"] == "ok"
    assert result["data"]["path"] == "/obj/default"  # None means "use the tool's default"


def test_bridge_script_runs_tools_and_reports_failures(houdini):
    code = "for i in range(3):\n    create_node('/obj', 'geo', f'n{i}')\nprint('done')"
    assert json.loads(bridge._run_script(code))["output"] == "done"
    assert houdini == ["/obj/n0", "/obj/n1", "/obj/n2"]
    failed = json.loads(bridge._run_script("create_node('/obj', 'geo', 'bad')"))
    assert failed["status"] == "error" and "cannot create" in failed["message"]


def test_studio_policy_applies_to_remote_clients(houdini, tmp_path):
    rule = {"id": "lock", "tools": ["*"], "args": {"*": "/obj/HERO*"}, "action": "deny"}
    (tmp_path / "policies.json").write_text(json.dumps({"rules": [rule]}))
    args = {"parent_path": "/obj/HERO", "node_type": "box"}
    result = bridge.call_tool_structured("create_node", args)
    assert result["status"] == "error" and houdini == []


def test_annotations_mark_reads_and_destructive_tools():
    def hints(name):
        dump = bridge.tool_annotations(name).model_dump(by_alias=True)
        return dump["readOnlyHint"], dump["destructiveHint"]

    assert hints("get_scene_summary")[0] is True
    assert hints("create_node") == (False, False)
    assert hints("delete_node") == (False, True)


def test_system_prompt_and_skills_are_served():
    assert "System Prompt" in bridge.get_system_prompt()
    assert "pyro-smoke-fire" in bridge.houdini_skill()
    assert "pyrosolver" in bridge.houdini_skill("pyro-smoke-fire")


@pytest.mark.parametrize("mode", ["full", "compact"])
def test_bridge_process_speaks_mcp_over_stdio(mode):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "HOUDINIMIND_MCP_MODE": mode, "HOUDINI_PORT": "1"}
    params = StdioServerParameters(command=sys.executable, args=[bridge.__file__], env=env)

    async def session():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = {t.name for t in (await client.list_tools()).tools}
            ping = await client.call_tool("houdini_ping", {})
            return tools, ping.content[0].text

    tools, ping = asyncio.run(asyncio.wait_for(session(), 50))
    every_tool = {s["function"]["name"] for s in TOOL_SCHEMAS}
    assert "run_tool_script" in tools and "not reachable" in ping
    if mode == "full":
        assert every_tool <= tools
    else:
        assert {"find_tools", "call_tool"} <= tools and not every_tool & tools
