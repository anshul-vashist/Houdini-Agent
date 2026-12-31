# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""The agent-level tools running inside a real AgentLoop, with a scripted model and scene."""

import json

import pytest

from houdinimind.agent import loop as loop_mod
from houdinimind.agent.llm_client import OllamaClient
from houdinimind.agent.loop import AgentLoop
from houdinimind.agent.tools import TOOL_FUNCTIONS


class Scene:
    """Just enough of a Houdini scene for the tools these tests call."""

    def __init__(self):
        self.nodes = {"/obj": {}}
        self.set_calls = []

    def create_node(self, parent_path, node_type, name=None, **_kw):
        path = f"{parent_path}/{name}"
        self.nodes[path] = {"tx": 0.0, "npts": 10}
        return {"status": "ok", "message": "created", "data": {"path": path}}

    def set_parm(self, node_path, parm_name, value):
        if node_path not in self.nodes:
            return {"status": "error", "message": "no such node", "data": None}
        self.nodes[node_path][parm_name] = value
        self.set_calls.append((parm_name, value))
        return {"status": "ok", "message": "set", "data": {"node_path": node_path}}

    def parms(self, node_path, **_kw):
        parms = self.nodes.get(node_path)
        if parms is None:
            return {"status": "error", "message": "no such node", "data": None}
        return {"status": "ok", "message": "", "data": {"parameters": dict(parms)}}

    def details(self, node_path, parm_name):
        expression = "ch('x')" if parm_name == "driven" else None
        ok = parm_name in self.nodes.get(node_path, {})
        return {
            "status": "ok" if ok else "error",
            "message": "",
            "data": {"expression": expression},
        }

    def analyze(self, node_path=None, **_kw):
        points = self.nodes["/obj/geo/scatter"]["npts"] * 2
        return {"status": "ok", "message": "", "data": {"point_count": points}}


@pytest.fixture
def scene(monkeypatch):
    scene = Scene()
    for name, fn in {
        "create_node": scene.create_node,
        "safe_set_parameter": scene.set_parm,
        "get_node_parameters": scene.parms,
        "get_parameter_details": scene.details,
        "analyze_geometry": scene.analyze,
    }.items():
        monkeypatch.setitem(TOOL_FUNCTIONS, name, fn)
    return scene


@pytest.fixture
def make_agent(tmp_path, scene, monkeypatch):
    def offline(*_args, **_kwargs):
        raise ConnectionError("tests never contact a model server")

    monkeypatch.setattr(OllamaClient, "_request_with_retry", offline)

    def build(**config):
        agent = AgentLoop(
            {
                "data_dir": str(tmp_path),
                "ollama_url": "http://127.0.0.1:9",
                "rag_enabled": False,
                "embed_tools_at_startup": False,
                "plan_enabled": False,
                "clarification_enabled": False,
                "vision_enabled": False,
                "semantic_scoring_enabled": False,
                **config,
            }
        )
        agent._existing_nodes = lambda paths: {p for p in paths if p in scene.nodes}
        agent._scene_key = lambda: "/shots/a.hip"
        return agent

    return build


def _call(name, /, **args):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": name, "function": {"name": name, "arguments": args}}],
    }


def _script_model(agent, replies):
    """Replace the model. Records (messages, tool names, task) for every loop request."""
    requests = []
    replies = iter(replies)

    def chat(messages, tools=None, task=None, **_kw):
        if not tools:
            return {"role": "assistant", "content": "{}"}
        names = [t["function"]["name"] for t in tools]
        requests.append(([dict(m) for m in messages], names, task))
        return next(replies, {"role": "assistant", "content": "Done."})

    agent.llm.chat = chat
    agent.llm.chat_simple = lambda *_a, **_k: "{}"
    return requests


# ── Tool discovery ────────────────────────────────────────────────────
def test_found_tools_are_callable_on_the_next_request(make_agent):
    agent = make_agent()
    requests = _script_model(agent, [_call("find_tools", query="explain a vdb grid list")])
    base = [{"role": "system", "content": "s"}, {"role": "user", "content": "build"}]
    small = [s for s in loop_mod.TOOL_SCHEMAS if s["function"]["name"] == "create_node"]
    agent._run_loop(base, tool_schemas=small, request_mode="build")
    assert "list_vdb_grids" not in requests[0][1]
    assert "list_vdb_grids" in requests[1][1]


def test_advice_turns_cannot_reach_write_tools(make_agent, scene):
    agent = make_agent()
    agent._turn_request_mode = "advice"
    found = agent._execute_tool("find_tools", {"query": "create_node"})
    assert "create_node" not in [t["name"] for t in found["data"]]
    result = agent._execute_tool("run_tool_script", {"code": "create_node('/obj', 'box', 'b')"})
    assert result["status"] == "error" and "/obj/b" not in scene.nodes


# ── Scripted calls ────────────────────────────────────────────────────
def test_scripted_edits_count_as_edits_in_the_loop(make_agent, scene):
    agent = make_agent()
    code = "for i in range(3):\n    create_node('/obj', 'geo', f'leg{i}')\nprint('ok')"
    requests = _script_model(agent, [_call("run_tool_script", code=code)])
    base = [{"role": "system", "content": "s"}, {"role": "user", "content": "build legs"}]
    agent._run_loop(base, request_mode="build")
    assert {"/obj/leg0", "/obj/leg1", "/obj/leg2"} <= set(scene.nodes)
    assert agent._last_turn_write_tools == ["create_node"] * 3
    reply = json.loads(next(m for m in requests[1][0] if m["role"] == "tool")["content"])
    assert reply["data"]["output"] == "ok" and "_nested" not in reply


def test_failed_script_reports_what_is_already_applied(make_agent):
    agent = make_agent()
    agent._turn_request_mode = "build"
    code = "create_node('/obj', 'geo', 'a')\nsafe_set_parameter('/obj/nope', 'tx', 1)"
    result = agent._execute_tool("run_tool_script", {"code": code})
    assert result["status"] == "error"
    assert result["data"]["already_applied"] == ["create_node a"]


def test_script_is_subject_to_policy_and_dry_run(make_agent, scene, tmp_path):
    rule = {"id": "lock", "tools": ["*"], "args": {"*": "/obj/HERO*"}, "action": "deny"}
    (tmp_path / "policies.json").write_text(json.dumps({"rules": [rule]}))
    agent = make_agent()
    agent._turn_request_mode = "build"
    result = agent._execute_tool(
        "run_tool_script", {"code": "create_node('/obj/HERO', 'box', 'x')"}
    )
    assert result["status"] == "error" and "policy" in result["message"]
    agent._execute_tool(
        "run_tool_script", {"code": "create_node('/obj', 'box', 'y')"}, dry_run=True
    )
    assert set(scene.nodes) == {"/obj"}


# ── Measured variants ─────────────────────────────────────────────────
def _variants(agent, **extra):
    args = {
        "variants": [
            {"label": "low", "parameters": {"/obj/geo/scatter/npts": 100}},
            {"label": "high", "parameters": {"/obj/geo/scatter/npts": 900}},
        ],
        "measure_tool": "analyze_geometry",
        "measure_args": {"node_path": "/obj/geo/scatter"},
        "metric": "point_count",
        "goal": "target",
        "target": 1700,
        **extra,
    }
    return agent._execute_tool("explore_variants", args)


def test_variants_are_ranked_and_the_scene_is_restored(make_agent, scene):
    agent = make_agent()
    scene.create_node("/obj/geo", "scatter", "scatter")
    result = _variants(agent)
    assert result["status"] == "ok", result
    assert [r["label"] for r in result["data"]["ranking"]] == ["high", "low"]
    assert scene.nodes["/obj/geo/scatter"]["npts"] == 10
    _variants(agent, apply_best=True)
    assert scene.nodes["/obj/geo/scatter"]["npts"] == 900


def test_variants_restore_after_a_failed_measurement(make_agent, scene):
    agent = make_agent()
    scene.create_node("/obj/geo", "scatter", "scatter")
    result = _variants(agent, metric="no_such_number")
    assert result["status"] == "error"
    assert scene.nodes["/obj/geo/scatter"]["npts"] == 10


def test_variants_refuse_what_they_could_not_restore(make_agent, scene):
    agent = make_agent()
    scene.create_node("/obj/geo", "scatter", "scatter")
    scene.nodes["/obj/geo/scatter"]["driven"] = 1.0
    variants = [{"parameters": {"/obj/geo/scatter/driven": v}} for v in (1, 2)]
    result = _variants(agent, variants=variants)
    assert "expression" in result["message"] and scene.set_calls == []
    assert _variants(agent, measure_tool="delete_node")["status"] == "error"


# ── Reviews ───────────────────────────────────────────────────────────
def test_review_needs_real_files_and_specific_questions(make_agent, tmp_path):
    agent = make_agent()
    frames = str(tmp_path / "smoke.$F4.png")
    args = {
        "effect": "smoke",
        "summary": "first pass",
        "outputs": [frames],
        "questions": ["Does the smoke lose volume after frame 40?"],
    }
    assert "do not exist" in agent._execute_tool("request_review", args)["message"]
    (tmp_path / "smoke.0001.png").write_text("x")
    vague = agent._execute_tool("request_review", {**args, "questions": ["Does it look good?"]})
    assert "Too vague" in vague["message"]
    result = agent._execute_tool("request_review", args)
    assert result["status"] == "ok" and frames in result["message"]
    assert agent._awaiting_review["version"] == 1
    note = agent.on_user_feedback(True)
    assert "smoke v1 marked approved" in note


def test_accepting_another_build_leaves_an_open_review_alone(make_agent):
    agent = make_agent()
    agent.iterations.open_review("smoke", "v1", scene="/shots/a.hip")
    agent.on_user_feedback(True)
    assert agent.iterations.pending("/shots/a.hip") is not None


def test_accepting_a_build_teaches_a_skill(make_agent):
    agent = make_agent()
    code = "for i in range(5):\n    create_node('/obj', 'geo', f'step{i}')"
    _script_model(agent, [_call("run_tool_script", code=code)])
    agent.chat("build a spiral staircase with 5 steps")
    assert "Learned skill" in agent.on_user_feedback(True)
    assert "spiral-staircase" in agent.skill_library.render_index("another spiral staircase")
    assert agent.on_user_feedback(True) == ""


# ── Helpers ───────────────────────────────────────────────────────────
def test_helpers_run_read_only_and_report(make_agent, scene):
    agent = make_agent()

    def chat(messages, tools=None, **_kw):
        names = [t["function"]["name"] for t in tools or []]
        assert "create_node" not in names
        if any(m["role"] == "tool" for m in messages):
            return {"role": "assistant", "content": "tx is 0"}
        return _call("get_node_parameters", node_path="/obj")

    agent.llm.chat = chat
    tasks = [{"role": "explorer", "goal": "read /obj"}, {"role": "debugger", "goal": "find it"}]
    result = agent._execute_tool("delegate_tasks", {"tasks": tasks})
    assert result["status"] == "ok"
    assert [r["finding"] for r in result["data"]] == ["tx is 0", "tx is 0"]
    bad = agent._execute_tool("delegate_tasks", {"tasks": [{"role": "builder", "goal": "x"}]})
    assert bad["status"] == "error"


# ── Whole turns ───────────────────────────────────────────────────────
PLAN = {
    "mission": "legs",
    "phases": [
        {
            "phase": "Execution",
            "steps": [
                {"step": 1, "action": "leg A", "node_type": "geo", "node_path": "/obj/a"},
                {"step": 2, "action": "leg B", "node_type": "geo", "node_path": "/obj/b"},
            ],
        }
    ],
}


def test_interrupted_build_is_resumed_by_continue(make_agent, scene):
    agent = make_agent(plan_enabled=True)
    agent._generate_plan = lambda *_a, **_k: PLAN
    _script_model(agent, [])

    def stop_after_first(messages, tools=None, **_kw):
        if not tools:
            return {"role": "assistant", "content": "{}"}
        agent.cancel()
        return _call("create_node", parent_path="/obj", node_type="geo", name="a")

    agent.llm.chat = stop_after_first
    agent._run_loop = lambda *_a, **_k: (
        agent._execute_tool(
            "create_node", {"parent_path": "/obj", "node_type": "geo", "name": "a"}
        ),
        agent._observe_tool_outcome(
            "create_node", {"parent_path": "/obj", "name": "a"}, {"status": "ok"}, True
        ),
        "⏹ Stopped.",
    )[-1]
    agent.chat("build a table with two legs, clean topology and good proportions")
    assert agent.workflow_state.latest_resumable_run() is not None

    fresh = make_agent(plan_enabled=True)  # a new Houdini session
    fresh._generate_plan = lambda *_a, **_k: pytest.fail("a resumed build must not be re-planned")
    requests = _script_model(
        fresh, [_call("create_node", parent_path="/obj", node_type="geo", name="b")]
    )
    fresh.chat("continue")
    text = "\n".join(str(m["content"]) for m in requests[0][0])
    assert "[RESUMED BUILD]" in text and "two legs" in text
    assert "✔ 1." in text and "NEXT: step 2" in text
    assert "/obj/b" in scene.nodes
    assert fresh._plan_ledger.progress() == (2, 2)
    assert fresh.workflow_state.latest_resumable_run() is None


def test_continue_in_another_scene_does_not_resume(make_agent):
    agent = make_agent()
    run = agent.workflow_state.start_run(user_goal="g", request_mode="build", scene="/other.hip")
    agent.workflow_state.save_plan_steps(run, [{"step_id": "1", "status": "pending"}])
    assert agent._find_resumable_run("continue") is None
    agent._scene_key = lambda: "/other.hip"
    assert agent._find_resumable_run("Continue the build.")["run_id"] == run
    assert agent._find_resumable_run("continue the curve to the left") is None


def test_live_scene_state_and_skills_reach_the_model(make_agent):
    agent = make_agent()
    agent.world_model.to_prompt_context = lambda: "[WORLD] /obj/existing_geo"
    requests = _script_model(agent, [])
    agent.chat("simulate thick smoke rising from a burning campfire with embers")
    text = "\n".join(str(m["content"]) for m in requests[0][0])
    assert "[WORLD] /obj/existing_geo" in text
    assert "pyro-smoke-fire" in text and "load_skill" in requests[0][1]


def test_loaded_skill_follows_the_tool_result(make_agent):
    agent = make_agent()
    requests = _script_model(agent, [_call("load_skill", name="pyro-smoke-fire")])
    agent.chat("simulate thick smoke rising from a burning campfire with embers")
    messages = requests[1][0]
    index = next(i for i, m in enumerate(messages) if m["role"] == "tool")
    assert messages[index + 1]["content"].startswith("[SKILL: pyro-smoke-fire]")


def test_repeated_failures_use_the_escalation_model_only_if_configured(make_agent):
    failing = [
        _call("safe_set_parameter", node_path=f"/no/{i}", parm_name="x", value=i) for i in range(3)
    ]
    base = [{"role": "system", "content": "s"}, {"role": "user", "content": "build"}]
    for routing, expected in (({}, False), ({"escalation": "big-model"}, True)):
        agent = make_agent(model_routing=routing)
        requests = _script_model(agent, list(failing))
        agent._run_loop(base, request_mode="build")
        assert any(task == "escalation" for *_x, task in requests) is expected
    assert agent.llm._get_model_for("escalation") == "big-model"


def test_agent_tools_can_be_switched_off(make_agent):
    agent = make_agent(agent_tools_enabled=False)
    requests = _script_model(agent, [])
    agent.chat("simulate thick smoke rising from a burning campfire with embers")
    assert "find_tools" not in requests[0][1]
    assert agent._execute_tool("find_tools", {"query": "x"})["status"] == "error"
