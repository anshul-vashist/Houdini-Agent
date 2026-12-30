# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""Run the agent as it runs inside Houdini: a worker thread, with `hou` on the main thread.

A separate process is used because the package decides at import time whether Houdini is
present. Every fake `hou` call fails if it does not happen on the main thread.
"""

import json
import os
import subprocess
import sys

SCRIPT = r"""
import json, os, queue, sys, tempfile, threading, time, types

main = threading.main_thread()
off_thread = []

def on_main(fn):
    def call(*args, **kwargs):
        if threading.current_thread() is not main:
            off_thread.append(fn.__name__)
        return fn(*args, **kwargs)
    return call

nodes = {"/obj"}
data_dir = tempfile.mkdtemp()
from unittest.mock import MagicMock
hou = MagicMock()
hou.node = on_main(lambda path: MagicMock() if path in nodes else None)
hou.hipFile.path = on_main(lambda: "/shots/a.hip")
hou.text.expandString = on_main(lambda text: text.replace("$HIP", data_dir))
sys.modules["hou"] = hou

jobs = queue.Queue()
def in_main_with_result(fn, *args, **kwargs):
    done, box = threading.Event(), {}
    def job():
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:
            box["error"] = exc
        done.set()
    jobs.put(job)
    done.wait()
    if "error" in box:
        raise box["error"]
    return box.get("value")
hdefereval = types.ModuleType("hdefereval")
hdefereval.executeInMainThreadWithResult = in_main_with_result
hdefereval.executeDeferred = lambda fn, *a, **k: jobs.put(lambda: fn(*a, **k))
sys.modules["hdefereval"] = hdefereval

from houdinimind.agent import loop as loop_mod, mcp_houdini_server as server_mod
from houdinimind.agent.llm_client import OllamaClient
from houdinimind.agent.tools import TOOL_FUNCTIONS
assert loop_mod.HOU_AVAILABLE and server_mod.HOU_AVAILABLE

@on_main
def create_node(parent_path, node_type, name=None, **_kw):
    nodes.add(f"{parent_path}/{name}")
    return {"status": "ok", "message": "made", "data": {"path": f"{parent_path}/{name}"}}
@on_main
def create_documentation_snapshot(parent_path=None, output_path=None):
    return {"status": "ok", "message": "written", "data": {}}
@on_main
def get_node_parameters(node_path, **_kw):
    return {"status": "ok", "message": "", "data": {"parameters": {"tx": 0}}}
TOOL_FUNCTIONS.update(create_node=create_node, get_node_parameters=get_node_parameters,
                      create_documentation_snapshot=create_documentation_snapshot)

def offline(*_a, **_k):
    raise ConnectionError("offline")
OllamaClient._request_with_retry = offline

agent = loop_mod.AgentLoop({
    "data_dir": data_dir, "ollama_url": "http://127.0.0.1:9", "rag_enabled": False,
    "embed_tools_at_startup": False, "clarification_enabled": False, "vision_enabled": False,
    "semantic_scoring_enabled": False,
})
agent._capture_scene_snapshot = lambda *a, **k: {}
agent._generate_plan = lambda *a, **k: {"phases": [{"phase": "Execution", "steps": [
    {"step": i, "action": f"leg {i}", "node_type": "geo", "node_path": f"/obj/leg{i}"}
    for i in range(3)]}]}

def call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": name, "function": {"name": name, "arguments": args}}]}
replies = iter([
    call("run_tool_script", code="for i in range(3):\n    create_node('/obj', 'geo', f'leg{i}')"),
    call("delegate_tasks", tasks=[{"role": "explorer", "goal": "a"}, {"role": "debugger", "goal": "b"}]),
])
def chat(messages, tools=None, **_k):
    if not tools:
        return {"role": "assistant", "content": "{}"}
    names = {t["function"]["name"] for t in tools}
    if "delegate_tasks" not in names:  # a helper
        if any(m["role"] == "tool" for m in messages):
            return {"role": "assistant", "content": "tx is 0"}
        return call("get_node_parameters", node_path="/obj")
    return next(replies, {"role": "assistant", "content": "Done."})
agent.llm.chat = chat

report = {}
def work():
    try:
        agent.chat("build a table with three legs, clean topology and good proportions")
        report["progress"] = agent._plan_ledger.progress()
        report["writes"] = agent._last_turn_write_tools
        open(os.path.join(data_dir, "notes.md"), "w").write("approved")
        args = {"parent_path": "/obj", "output_path": "$HIP/notes.md"}
        report["policy"] = agent.tool_policy.evaluate("create_documentation_snapshot", args).action
        server_mod._data_dir = lambda: data_dir
        server = server_mod.MCPHoudiniServer(port=0)
        server.allow_dangerous = False
        report["mcp"] = server._execute_tool_payload("create_documentation_snapshot", args)["error"]["code"]
        made = server._execute_tool_payload(
            "create_node", {"parent_path": "/obj", "node_type": "geo", "name": "mcp"})
        report["mcp_ok"] = made["result"]["structuredContent"]["status"]
    except BaseException as exc:
        import traceback
        report["error"] = traceback.format_exc()

worker = threading.Thread(target=work, daemon=True)
worker.start()
deadline = time.monotonic() + 40
while worker.is_alive() and time.monotonic() < deadline:
    try:
        jobs.get(timeout=0.02)()
    except queue.Empty:
        pass
report["finished"] = not worker.is_alive()
report["off_thread"] = off_thread
report["nodes"] = sorted(nodes)
print("REPORT" + json.dumps(report), flush=True)
os._exit(0)
"""


def test_a_turn_inside_houdini_keeps_hou_on_the_main_thread(tmp_path):
    script = tmp_path / "session.py"
    script.write_text(SCRIPT, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": "src", "PYTHONIOENCODING": "utf-8"}
    run = subprocess.run(
        [sys.executable, str(script)], capture_output=True, env=env, timeout=60, encoding="utf-8"
    )
    lines = [line for line in run.stdout.splitlines() if line.startswith("REPORT")]
    assert lines, run.stderr[-3000:]
    report = json.loads(lines[0][len("REPORT") :])
    assert "error" not in report, report["error"]
    assert report["finished"], "deadlock between the agent and Houdini's main thread"
    assert report["off_thread"] == []
    assert report["progress"] == [3, 3]
    assert report["writes"] == ["create_node"] * 3
    assert report["policy"] == "confirm"
    assert report["mcp"] == -32003 and report["mcp_ok"] == "ok"
    assert "/obj/mcp" in report["nodes"]
