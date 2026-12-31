# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — One benchmark prompt, inside hython.

Started by __main__.py, never by hand: it clears the scene it runs in. The agent runs on
a worker thread and `hou` stays on the main thread, as in the panel. hython has no event
loop, so this file supplies the `hdefereval` queue the agent dispatches through.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import time
import traceback
import types
from collections.abc import Callable
from typing import Any

# Arguments naming a file or folder a tool writes to.
_PATH_ARGS = ("file_path", "cache_dir", "output_path", "save_path")
# Tools that would replace the scene under test or start work outside this process.
_BLOCKED_TOOLS = {"restore_backup", "submit_render", "submit_pdg_cook"}
# Without a save path these write into the artist's own asset library.
_HDA_TOOLS = {"convert_to_hda", "convert_network_to_hda", "create_hda_with_parameters"}
# Arbitrary code. The panel asks the artist first; here nobody can answer.
_CODE_TOOLS = {"execute_python", "eval_hscript", "write_python_script"}


class MainThreadQueue:
    """Runs jobs from other threads on the main thread, in order."""

    def __init__(self) -> None:
        self._jobs: queue.Queue[Callable[[], None]] = queue.Queue()

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if threading.current_thread() is threading.main_thread():
            return fn(*args, **kwargs)
        done = threading.Event()
        box: dict[str, Any] = {}

        def job() -> None:
            try:
                box["value"] = fn(*args, **kwargs)
            except BaseException as exc:
                box["error"] = exc
            done.set()

        self._jobs.put(job)
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def defer(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        self._jobs.put(lambda: fn(*args, **kwargs))

    def run_until_finished(self, thread: threading.Thread) -> None:
        while thread.is_alive() or not self._jobs.empty():
            try:
                job = self._jobs.get(timeout=0.02)
            except queue.Empty:
                continue
            try:
                job()
            except Exception:
                traceback.print_exc()

    def install(self) -> None:
        module = types.ModuleType("hdefereval")
        module.executeInMainThreadWithResult = self.call  # type: ignore[attr-defined]
        module.executeInMainThread = self.call  # type: ignore[attr-defined]
        module.executeDeferred = self.defer  # type: ignore[attr-defined]
        sys.modules["hdefereval"] = module


def build_scene(hou: Any, setup: dict) -> None:
    """Create the nodes a "fix this" prompt starts from."""
    for item in setup.get("nodes", []):
        parent, name = item["path"].rsplit("/", 1)
        node = hou.node(parent).createNode(item["type"], name)
        for parm, value in item.get("parms", {}).items():
            node.parm(parm).set(value)
        for index, source in enumerate(item.get("inputs", [])):
            node.setInput(index, hou.node(source))
    for path in setup.get("display", []):
        hou.node(path).setDisplayFlag(True)
        hou.node(path).setRenderFlag(True)


def make_guard(agent: Any, folder: str, allow_code: bool = False) -> Callable[[str, dict], Any]:
    """Nobody is there to confirm, so writes outside the case folder are refused."""
    from houdinimind.agent.policy import PolicyDecision

    root = os.path.realpath(folder)

    def guard(tool: str, args: dict) -> Any:
        if tool in _BLOCKED_TOOLS:
            return PolicyDecision("deny", f"{tool} is not available here.", "benchmark")
        if tool in _CODE_TOOLS and not allow_code:
            message = f"{tool} is not available here. Use the node, parameter and VEX tools."
            return PolicyDecision("deny", message, "benchmark")
        if tool in _HDA_TOOLS and not args.get("save_path"):
            return PolicyDecision("deny", "Pass a save_path below $HIP.", "benchmark")
        if tool == "load_geometry":
            return None  # only reads
        for name in _PATH_ARGS:
            value = args.get(name)
            if not isinstance(value, str) or not value.strip():
                continue
            target = os.path.realpath(os.path.join(root, agent._expand_path(value)))
            if os.path.commonpath([root, target]) != root:
                return PolicyDecision("deny", "Write files below $HIP only.", "benchmark")
        return None

    return guard


def _write(path: str, data: dict) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp, path)


def run(case: dict, config: dict, folder: str, allow_code: bool = False) -> dict:
    main_queue = MainThreadQueue()
    main_queue.install()  # before houdinimind is imported: it looks for hdefereval

    import hou

    if hou.isUIAvailable():
        raise SystemExit("Refusing to run: this would clear the scene open in this Houdini.")

    result_path = os.path.join(folder, "result.json")
    result: dict[str, Any] = {"id": case["id"], "status": "starting", "checks": []}
    _write(result_path, result)

    scene_path = os.path.join(folder, "scene.hip").replace("\\", "/")
    hou.hipFile.clear(suppress_save_prompt=True)
    hou.hipFile.setName(scene_path)
    build_scene(hou, case.get("setup") or {})

    from houdinimind.agent.loop import AgentLoop
    from houdinimind.benchmark.checks import run_checks

    calls: list[tuple[str, str]] = []
    agent = AgentLoop(
        config=config,
        on_tool_call=lambda name, _args, res: calls.append((name, str(res.get("status")))),
    )
    agent.tool_policy.add_pre_hook(make_guard(agent, folder, allow_code))
    outcome: dict[str, Any] = {}

    def turn() -> None:
        try:
            agent._ensure_rag_loaded()  # index loading is not the agent's thinking time
            started = time.monotonic()
            outcome["started"] = started
            outcome["reply"] = agent.chat(case["prompt"]) or ""
            outcome["seconds"] = round(time.monotonic() - started, 1)
        except BaseException:
            outcome["error"] = traceback.format_exc()

    result["status"] = "agent running"
    _write(result_path, result)
    worker = threading.Thread(target=turn, name="agent-turn", daemon=True)
    worker.start()
    main_queue.run_until_finished(worker)

    ledger = getattr(agent, "_plan_ledger", None)
    done, total = ledger.progress() if ledger is not None else (0, 0)
    reply = str(outcome.get("reply", ""))
    usage = dict(agent.llm.usage_totals)
    result.update(
        {
            "status": "checking",
            "seconds": outcome.get("seconds"),
            "reply": reply[:4000],
            "stopped_early": reply.startswith(("⏹", "⏸")),
            "plan_done": done,
            "plan_total": total,
            "tool_calls": len(calls),
            "tool_errors": sum(status == "error" for _name, status in calls),
            "tools": sorted({name for name, _status in calls}),
            "llm_requests": usage["requests"],
            "tokens_in": usage["tokens_in"],
            "tokens_out": usage["tokens_out"],
            "model": agent.llm.model,
            "session_log": agent.debug_logger.get_session_path(),
        }
    )
    if outcome.get("error"):
        result["error"] = outcome["error"][-3000:]
    hou.hipFile.save(scene_path)
    # Non-commercial licences save under another extension (.hipnc, .hiplc).
    result["scene"] = os.path.basename(hou.hipFile.path())
    _write(result_path, result)

    result["checks"] = run_checks(case["checks"])
    if usage["requests"] == 0:
        result["status"] = "no_model"
    elif outcome.get("error"):
        result["status"] = "crashed"
    else:
        result["status"] = "finished"
    _write(result_path, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("job", help="JSON file with case, config and folder")
    with open(parser.parse_args().job, encoding="utf-8") as f:
        job = json.load(f)
    code = 0
    try:
        run(job["case"], job["config"], job["folder"], bool(job.get("allow_code")))
    except BaseException:
        traceback.print_exc()
        code = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # the agent's idle thread pools would keep hython alive


if __name__ == "__main__":
    main()
