# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Agent-level tools.

Tools that act on the agent itself (its tool list, context, plan, skills, helpers
and review history) rather than on the Houdini scene. They need a live AgentLoop, so
they are bound to one here instead of living in the global TOOL_FUNCTIONS table.

Anything that touches the scene still goes through AgentLoop._execute_tool, so these
tools cannot be used to get around validation, policies or confirmation prompts.
"""

from __future__ import annotations

import glob
import json
import os
import re
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from ..rag.bm25 import BM25
from .iteration_ledger import VERDICTS, is_vague_question
from .request_modes import READ_ONLY_TOOLS
from .sub_agents import SubAgent
from .tool_models import ToolArgumentError, ToolValidator
from .tool_script import ToolScriptError, ToolScriptRunner
from .tools import TOOL_FUNCTIONS, TOOL_SCHEMAS


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}

AGENT_TOOL_SCHEMAS: dict[str, dict] = {
    s["function"]["name"]: s
    for s in (
        _schema(
            "find_tools",
            "Search the full Houdini tool library. You only see a subset of the tools; use this "
            "when none of them fits. Matches become callable from your next step.",
            {"query": {**_S, "description": "What you need to do, e.g. 'bake sim to disk'"}},
            ["query"],
        ),
        _schema(
            "recall_result",
            "Read a tool result that was cleared from context, by its handle (e.g. 'r7').",
            {
                "handle": _S,
                "query": {**_S, "description": "Return only lines containing this text"},
                "offset": _I,
            },
            ["handle"],
        ),
        _schema(
            "run_tool_script",
            "Run a short Python-syntax script that calls tools. Use it for loops, repeated parts, or "
            "reading many nodes: only what you print() comes back. Every tool is a function "
            "returning {'status','message','data'}. A failed call stops the script; "
            "attempt('tool_name', arg=...) returns the failure instead. No imports, no hou.\n"
            "Example:\n"
            "for i in range(4):\n"
            "    n = create_node(parent_path='/obj/geo1', node_type='box', name=f'leg{i}')\n"
            "    safe_set_parameter(node_path=f'/obj/geo1/leg{i}', parm_name='tx', value=i*0.5)\n"
            "print('4 legs created')",
            {"code": _S},
            ["code"],
        ),
        _schema(
            "update_plan",
            "Set the status of a plan step. Steps whose node you create or edit are ticked "
            "automatically; use this for other steps, or to skip one with a reason.",
            {
                "step_id": _S,
                "status": {**_S, "enum": ["in_progress", "done", "failed", "skipped"]},
                "evidence": {**_S, "description": "What proves it, or why it is skipped"},
            },
            ["step_id", "status", "evidence"],
        ),
        _schema(
            "load_skill",
            "Load the full procedure of a skill listed under [AVAILABLE SKILLS].",
            {"name": _S},
            ["name"],
        ),
        _schema(
            "delegate_tasks",
            "Give up to 4 independent read-only investigations to helpers that run in parallel in "
            "their own context and return short findings. They cannot edit the scene or see this "
            "conversation, so state everything they need.",
            {
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {**_S, "enum": ["explorer", "researcher", "debugger"]},
                            "goal": _S,
                        },
                        "required": ["role", "goal"],
                    },
                }
            },
            ["tasks"],
        ),
        _schema(
            "explore_variants",
            "Try 2-8 parameter sets, measure each with a read-only tool, restore the original values "
            "and return a ranking. For measurable goals only (point count, bounds, cook time); looks "
            "are the artist's call.",
            {
                "variants": {
                    "type": "array",
                    "description": "[{'label': 'dense', 'parameters': "
                    "{'/obj/geo1/scatter1/npts': 5000}}]",
                    "items": {"type": "object"},
                },
                "measure_tool": {**_S, "description": "Read-only tool, e.g. analyze_geometry"},
                "measure_args": {"type": "object"},
                "metric": {
                    **_S,
                    "description": "Dotted path to a number in the tool's data, e.g. 'point_count'",
                },
                "goal": {**_S, "enum": ["maximize", "minimize", "target"]},
                "target": {"type": "number"},
                "apply_best": {"type": "boolean", "description": "Keep the winner (default false)"},
            },
            ["variants", "measure_tool", "metric", "goal"],
        ),
        _schema(
            "request_review",
            "Hand a version of an effect to the artist for visual judgement. Use it after a sim, "
            "cache, flipbook or look change. Parameters you set this turn are recorded "
            "automatically. End your turn afterwards.",
            {
                "effect": {**_S, "description": "Stable name, reused for every version"},
                "summary": {**_S, "description": "What this version does or changes"},
                "outputs": {
                    "type": "array",
                    "items": _S,
                    "description": "Exact file paths to open, or the node to display",
                },
                "questions": {
                    "type": "array",
                    "items": _S,
                    "description": "1-4 specific things to check, e.g. 'Does the smoke lose volume "
                    "after frame 40?'",
                },
            },
            ["effect", "summary", "outputs", "questions"],
        ),
        _schema(
            "record_review",
            "Store the artist's verdict on an iteration awaiting review.",
            {
                "iteration_id": _I,
                "verdict": {**_S, "enum": list(VERDICTS)},
                "feedback": {**_S, "description": "The artist's words"},
            },
            ["iteration_id", "verdict", "feedback"],
        ),
        _schema(
            "iteration_history",
            "Show past versions of an effect in this scene: parameter changes and artist feedback.",
            {"effect": {**_S, "description": "Leave empty for all effects"}},
            [],
        ),
    )
}

# Agent tools that never change the scene. run_tool_script and explore_variants can.
AGENT_READ_TOOLS = frozenset(AGENT_TOOL_SCHEMAS) - {"run_tool_script", "explore_variants"}
_ADVICE_TOOLS = (
    "find_tools",
    "recall_result",
    "run_tool_script",
    "load_skill",
    "delegate_tasks",
    "iteration_history",
    "record_review",
)
_FAST_TOOLS = ("find_tools", "recall_result", "run_tool_script")

_HELPER_RULES = (
    "Work only on the assigned goal, using tools to check facts. You cannot edit the scene. "
    "Finish with at most 200 words: findings first, with exact node paths, parameter names and "
    "values. Say what you could not determine. Never present a guess as a finding."
)
_HELPER_ROLES: dict[str, tuple[str, str, frozenset[str]]] = {
    "explorer": (
        "explore",
        "You explore a Houdini scene and report how it is built.",
        frozenset(
            "get_scene_summary find_nodes get_node_parameters get_node_inputs get_bounding_box "
            "get_geometry_attributes analyze_geometry get_cook_dependency_order get_hip_info "
            "list_vdb_grids get_dop_objects".split()
        ),
    ),
    "researcher": (
        "research",
        "You look up Houdini nodes, parameters and techniques in the local knowledge base.",
        frozenset(
            "search_knowledge search_docs get_vex_snippet get_node_recipe explain_node_type "
            "suggest_workflow verify_node_type list_node_types resolve_build_hints".split()
        ),
    ),
    "debugger": (
        "debug",
        "You find the root cause of a problem in a Houdini network. Trace upstream from the "
        "symptom and name the first node that is wrong.",
        frozenset(
            "get_all_errors get_node_inputs get_node_parameters get_node_cook_info "
            "check_geometry_issues get_geometry_attributes get_error_fix deep_error_trace "
            "get_flip_diagnostic get_simulation_diagnostic get_sim_stats".split()
        ),
    ),
}


class _Helper(SubAgent):
    MAX_TOOL_ROUNDS = 6

    def __init__(self, role: str, llm_chat_fn, tool_executor):
        self.NAME, prompt, self.ALLOWED_TOOLS = _HELPER_ROLES[role]
        self.SYSTEM_PROMPT = f"{prompt} {_HELPER_RULES}"
        super().__init__(llm_chat_fn, TOOL_SCHEMAS, tool_executor)


def _ok(message: str, data: Any = None) -> dict:
    return {"status": "ok", "message": message, "data": data}


def _err(message: str, data: Any = None) -> dict:
    return {"status": "error", "message": message, "data": data}


def _dig(data: Any, path: str) -> Any:
    for key in str(path or "").split("."):
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, (list, tuple)) and key.lstrip("-").isdigit():
            index = int(key)
            data = data[index] if -len(data) <= index < len(data) else None
        else:
            return None
    return data


class AgentTools:
    def __init__(self, agent):
        self._agent = agent
        self._validator = ToolValidator(list(AGENT_TOOL_SCHEMAS.values()))
        self._index: BM25 | None = None
        self._index_names: list[str] = []

    # ── Registration ──────────────────────────────────────────────────
    @staticmethod
    def handles(name: str) -> bool:
        return name in AGENT_TOOL_SCHEMAS

    def schemas(self, request_mode: str, *, fast: bool = False) -> list[dict]:
        """The agent tools worth their tokens for this kind of turn."""
        agent = self._agent
        if fast:
            names = list(_FAST_TOOLS)
        elif request_mode in {"build", "debug"}:
            names = list(AGENT_TOOL_SCHEMAS)
        else:
            names = list(_ADVICE_TOOLS)
        hidden = set(agent.config.get("disabled_agent_tools") or [])
        if getattr(agent, "_plan_ledger", None) is None:
            hidden.add("update_plan")
        if not getattr(agent, "_turn_has_skills", False):
            hidden.add("load_skill")
        if getattr(agent, "iterations", None) is None:
            hidden |= {"request_review", "record_review", "iteration_history"}
        elif not agent.iterations.history(scene=agent._scene_key(), limit=1):
            hidden |= {"record_review", "iteration_history"}
        return [AGENT_TOOL_SCHEMAS[n] for n in names if n not in hidden]

    # ── Dispatch ──────────────────────────────────────────────────────
    def execute(self, name: str, args: dict, *, dry_run: bool = False) -> dict:
        try:
            args = self._validator.validate(name, args)
        except ToolArgumentError as exc:
            result = _err(f"Argument validation failed: {exc}")
            result["_correction_hint"] = self._validator.get_correction_prompt(exc)
            return result
        known = AGENT_TOOL_SCHEMAS[name]["function"]["parameters"]["properties"]
        kwargs = {k: v for k, v in args.items() if k in known and v is not None}
        try:
            if name in {"run_tool_script", "explore_variants"}:
                kwargs["dry_run"] = dry_run
            return getattr(self, f"_{name}")(**kwargs)
        except Exception as exc:
            self._agent.debug_logger.log_exception(
                context=f"agent tool {name}", exc=exc, stack_trace=traceback.format_exc()
            )
            return _err(f"{name} failed: {type(exc).__name__}: {exc}")

    def _allowed(self, name: str) -> bool:
        """Outside build/debug turns only read-only tools may be reached indirectly."""
        mode = getattr(self._agent, "_turn_request_mode", "build")
        return name in TOOL_FUNCTIONS and (mode in {"build", "debug"} or name in READ_ONLY_TOOLS)

    # ── Tool discovery / context ──────────────────────────────────────
    def _find_tools(self, query: str) -> dict:
        names = [s["function"]["name"] for s in TOOL_SCHEMAS]
        if self._index is None or names != self._index_names:
            self._index = BM25()
            self._index.index(
                [
                    f"{n.replace('_', ' ')} {n.replace('_', ' ')} "
                    f"{s['function'].get('description', '')}"
                    for n, s in zip(names, TOOL_SCHEMAS, strict=True)
                ]
            )
            self._index_names = names
        by_name = dict(zip(names, TOOL_SCHEMAS, strict=True))
        hits = [names[i] for i, _score in self._index.top_k(query, k=12, min_score=0.1)]
        if query.strip() in by_name:
            hits.insert(0, query.strip())
        found = [n for n in dict.fromkeys(hits) if self._allowed(n)][:5]
        if not found:
            return _ok("No matching tool. Rephrase, or use search_knowledge for how-to help.", [])
        self._agent._activate_tools([by_name[n] for n in found])
        return _ok(
            f"{len(found)} tools are now callable.",
            [
                {
                    "name": n,
                    "description": str(by_name[n]["function"].get("description", ""))[:160],
                    "args": list(by_name[n]["function"]["parameters"].get("properties", {})),
                }
                for n in found
            ],
        )

    def _recall_result(self, handle: str, query: str = "", offset: int = 0) -> dict:
        store = self._agent._context_engine.store
        entry = store.read(handle, query=query, offset=offset)
        if entry is None:
            return _err(f"No stored result '{handle}'. Available: {store.handles()[-10:]}")
        if query and not entry["content"]:
            return _ok(f"No line in {handle} contains '{query}'.", entry)
        return _ok(f"{entry['tool']} result {handle}", entry)

    def _load_skill(self, name: str) -> dict:
        library = self._agent.skill_library
        skill = library.get(name)
        if skill is None:
            similar = [s.name for s in library.search(name.replace("-", " "))]
            return _err(f"No skill named '{name}'. Similar: {similar or 'none'}")
        # Pinned so the procedure outlives history compaction for the whole build.
        self._agent._queue_pinned_context(f"[SKILL: {skill.name}]\n{skill.body[:9000]}")
        return _ok(f"Skill '{skill.name}' loaded; its procedure follows in context.")

    def _update_plan(self, step_id: str, status: str, evidence: str) -> dict:
        ledger = self._agent._plan_ledger
        if ledger is None:
            return _err("There is no plan this turn.")
        step = ledger.get(step_id)
        if step is None:
            return _err(f"No step '{step_id}'. Steps: {[s.step_id for s in ledger.steps]}")
        if status == "done" and step.node_path.startswith("/obj/"):
            if self._agent._node_exists(step.node_path) is False:
                return _err(
                    f"Step {step_id} is not done: {step.node_path} does not exist. Create it, or "
                    "mark the step skipped and say what replaces it."
                )
        ledger.set_status(step_id, status, evidence)
        return _ok(ledger.render())

    # ── Programmatic tool calling ─────────────────────────────────────
    def _run_tool_script(self, code: str, dry_run: bool = False) -> dict:
        agent = self._agent
        nested: list[dict] = []

        def call(name: str, args: dict) -> dict:
            result = agent._execute_tool(name, args, None, dry_run=dry_run)
            nested.append(agent._record_nested_call(name, args, result))
            return result

        params = {
            s["function"]["name"]: list(s["function"]["parameters"].get("properties", {}))
            for s in TOOL_SCHEMAS
            if self._allowed(s["function"]["name"])
        }
        runner = ToolScriptRunner(
            call,
            params,
            max_tool_calls=int(agent.config.get("tool_script_max_calls", 150)),
            max_seconds=float(agent.config.get("tool_script_max_seconds", 180.0)),
            is_cancelled=agent._cancel_event.is_set,
        )
        error = ""
        value: Any = None
        try:
            value = runner.run(code)["result"]
        except ToolScriptError as exc:
            error = str(exc)
        failed = [c for c in runner.calls if c["status"] in {"error", "cancelled"}]
        data: dict[str, Any] = {"output": runner.output[:6000], "tool_calls": len(runner.calls)}
        if value is not None:
            data["result"] = json.dumps(value, default=str)[:4000]
        if failed:
            data["failed_calls"] = [
                {k: c[k] for k in ("tool", "args", "message")} for c in failed[:5]
            ]
        if error:
            completed = len(runner.calls) - len(failed)
            data["already_applied"] = [
                f"{n['tool']} {n['target']}".strip() for n in nested if n["write"] and n["ok"]
            ][-30:]
            response = _err(
                f"Script stopped at {error}. {completed} earlier tool calls succeeded and are "
                "still applied; continue from there instead of re-running them.",
                data,
            )
        else:
            response = _ok(f"Script finished: {len(runner.calls)} tool calls.", data)
        response["_nested"] = nested
        return response

    # ── Parallel helpers ──────────────────────────────────────────────
    def _delegate_tasks(self, tasks: list) -> dict:
        agent = self._agent
        valid = [
            t
            for t in tasks
            if isinstance(t, dict) and t.get("role") in _HELPER_ROLES and str(t.get("goal") or "")
        ]
        if not valid or len(valid) != len(tasks) or len(valid) > 4:
            return _err(
                f"tasks must be 1-4 objects with role ({', '.join(_HELPER_ROLES)}) and goal."
            )

        def execute(name: str, args: dict) -> dict:
            if agent._cancel_event.is_set():
                raise RuntimeError("cancelled by user")
            return agent._execute_tool(name, args, None)

        def work(task: dict) -> dict:
            try:
                helper = _Helper(task["role"], agent.llm.chat, execute)
                text = helper.run(str(task["goal"])[:2000]).strip()
                state = {"finding": text[:3000]} if text else {"error": "returned nothing"}
            except Exception as exc:
                state = {"error": f"{type(exc).__name__}: {exc}"}
            return {"role": task["role"], "goal": str(task["goal"])[:160], **state}

        with ThreadPoolExecutor(max_workers=len(valid), thread_name_prefix="helper") as pool:
            reports = list(pool.map(work, valid))
        failures = sum("error" in r for r in reports)
        if failures == len(reports):
            return _err("Every helper failed.", reports)
        return _ok(f"{len(reports) - failures} of {len(reports)} helpers reported.", reports)

    # ── Measured parameter exploration ────────────────────────────────
    def _explore_variants(
        self,
        variants: list,
        measure_tool: str,
        metric: str,
        goal: str,
        measure_args: dict | None = None,
        target: float | None = None,
        apply_best: bool = False,
        dry_run: bool = False,
    ) -> dict:
        agent = self._agent
        if measure_tool not in READ_ONLY_TOOLS or measure_tool not in TOOL_FUNCTIONS:
            return _err(f"measure_tool must be a read-only scene tool, not '{measure_tool}'.")
        if goal == "target" and target is None:
            return _err("goal 'target' needs a target number.")
        if not 2 <= len(variants) <= 8 or not all(
            isinstance(v, dict) and isinstance(v.get("parameters"), dict) and v["parameters"]
            for v in variants
        ):
            return _err("Give 2-8 variants, each with a non-empty 'parameters' object.")

        baseline: dict[str, Any] = {}
        for path in dict.fromkeys(p for v in variants for p in v["parameters"]):
            value, problem = self._read_restorable(path)
            if problem:
                return _err(f"{path}: {problem} Nothing was changed.")
            baseline[path] = value
        if dry_run:
            return _ok("Dry run: variants are valid and restorable; none were applied.", baseline)

        def apply(values: dict[str, Any]) -> str:
            for path, value in values.items():
                node, _, parm = path.rpartition("/")
                args = {"node_path": node, "parm_name": parm, "value": value}
                result = agent._execute_tool("safe_set_parameter", args, None)
                if result.get("status") != "ok":
                    return f"{path}: {result.get('message', 'could not be set')}"
            return ""

        rows: list[dict] = []
        restore_error = ""
        try:
            for number, variant in enumerate(variants, 1):
                if agent._cancel_event.is_set():
                    break
                row: dict[str, Any] = {"label": str(variant.get("label") or f"variant {number}")}
                rows.append(row)
                # Start each variant from the baseline so they do not contaminate each other.
                problem = apply({**baseline, **variant["parameters"]})
                if problem:
                    row["error"] = problem
                    continue
                result = agent._execute_tool(measure_tool, dict(measure_args or {}), None)
                value = _dig(result.get("data"), metric)
                if result.get("status") != "ok":
                    row["error"] = str(result.get("message", ""))[:200]
                elif isinstance(value, bool) or not isinstance(value, (int, float)):
                    keys = list(result["data"])[:20] if isinstance(result.get("data"), dict) else []
                    row["error"] = f"'{metric}' is not a number in the result. Keys: {keys}"
                else:
                    row["value"] = value
        finally:
            restore_error = apply(baseline)
        if restore_error:
            return _err(
                f"ORIGINAL VALUES WERE NOT FULLY RESTORED ({restore_error}). Restore them now.",
                {"original_values": baseline, "results": rows},
            )

        def cost(row: dict) -> float:
            if goal == "target":
                return abs(row["value"] - float(target or 0.0))
            return row["value"] if goal == "minimize" else -row["value"]

        ranked = sorted((r for r in rows if "value" in r), key=cost)
        failed = [r for r in rows if "error" in r]
        if not ranked:
            return _err("No variant could be measured. Original values are restored.", failed)
        data = {"ranking": ranked, "failed": failed, "original_values": baseline}
        best = ranked[0]["label"]
        if not apply_best:
            return _ok(f"Best measured: '{best}'. Original values are restored.", data)

        winner = next(
            v for n, v in enumerate(variants, 1) if str(v.get("label") or f"variant {n}") == best
        )
        problem = apply(winner["parameters"])
        if problem:
            restore_error = apply(baseline)
            state = "NOT restored" if restore_error else "restored"
            return _err(f"Could not apply '{best}': {problem}. Original values {state}.", data)
        response = _ok(f"Applied best variant '{best}'.", data)
        response["_nested"] = [
            agent._record_nested_call(
                "safe_set_parameter",
                {"node_path": p.rpartition("/")[0], "parm_name": p.rpartition("/")[2], "value": v},
                {"status": "ok", "message": "applied by explore_variants"},
            )
            for p, v in winner["parameters"].items()
        ]
        return response

    def _read_restorable(self, path: str) -> tuple[Any, str]:
        """Read a parameter, refusing any that could not be put back exactly."""
        node, _, parm = str(path).rpartition("/")
        if not node.startswith("/") or not parm:
            return None, "use the full path /obj/…/node/parm."
        details = self._agent._execute_tool(
            "get_parameter_details", {"node_path": node, "parm_name": parm}, None
        )
        if details.get("status") != "ok":
            return None, f"{details.get('message')}. Vectors need one component, e.g. 'tx'."
        if (details.get("data") or {}).get("expression"):
            return None, "it is driven by an expression or keyframes, which this would destroy."
        read = self._agent._execute_tool("get_node_parameters", {"node_path": node}, None)
        value = _dig(read.get("data"), "parameters")
        value = value.get(parm) if isinstance(value, dict) else None
        if isinstance(value, dict) and "v" in value:
            return value["v"], "" if value["v"] is not None else "its value could not be read."
        if isinstance(value, bool) or isinstance(value, (int, float)):
            return value, ""
        return None, "only numeric, toggle and menu parameters can be explored."

    # ── Artist review loop ────────────────────────────────────────────
    def _request_review(self, effect: str, summary: str, outputs: list, questions: list) -> dict:
        agent = self._agent
        outputs = [str(o).strip() for o in outputs if str(o).strip()]
        questions = [str(q).strip() for q in questions if str(q).strip()]
        if not outputs:
            return _err("Say exactly what to open: a file path, or the node to display.")
        vague = [q for q in questions if is_vague_question(q)]
        if not questions or vague:
            return _err(
                "Ask specific questions about motion, scale, timing, volume or artifacts. "
                f"Too vague: {vague or 'no questions given'}"
            )
        missing = [o for o in outputs if self._output_missing(o)]
        if missing:
            return _err(f"These files do not exist yet: {missing}. Generate them, then ask.")
        parameters = {
            f"{c['args'].get('node_path')}/{c['args'].get('parm_name')}": c["args"].get("value")
            for c in agent._turn_write_trace
            if c["tool"] in {"safe_set_parameter", "set_parameter"}
        }
        item = agent.iterations.open_review(
            effect,
            summary,
            parameters=parameters,
            outputs=outputs,
            questions=questions[:4],
            scene=agent._scene_key(),
        )
        agent._awaiting_review = item
        handoff = "\n".join(
            [
                f"Human Action Required — {effect} v{item['version']}",
                *(f"- Open: {o}" for o in outputs),
                *(f"- Check: {q}" for q in questions[:4]),
            ]
        )
        return _ok(
            "Review recorded. Stop calling tools and end your turn with this hand-off:\n" + handoff,
            {"iteration_id": item["id"], "version": item["version"]},
        )

    def _output_missing(self, output: str) -> bool:
        """True only for something that is clearly a file path and is not on disk."""
        if not re.search(r"\.[A-Za-z0-9]{2,5}(?:\.[a-z]{2,4})?$", output) or not re.search(
            r"[\\/]", output
        ):
            return False
        pattern = re.sub(r"\$F\d?(?![A-Za-z_])|\$\{F\d?\}|%0?\d*d|#+", "ANYFRAME", output)
        path = glob.escape(self._agent._expand_path(pattern)).replace("ANYFRAME", "*")
        return not (glob.glob(path) if "*" in path or "[" in path else os.path.exists(path))

    def _record_review(self, iteration_id: int, verdict: str, feedback: str) -> dict:
        item = self._agent.iterations.record_verdict(iteration_id, verdict, feedback)
        if item is None:
            return _err(f"No iteration with id {iteration_id}.")
        return _ok(f"{item['effect']} v{item['version']} marked {verdict}.")

    def _iteration_history(self, effect: str = "") -> dict:
        scene = self._agent._scene_key()
        text = self._agent.iterations.render(effect, scene, limit=10)
        return _ok(text or "No iterations recorded for this scene.")
