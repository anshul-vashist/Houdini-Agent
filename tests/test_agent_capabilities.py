# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""Building blocks behind the agent-level tools: each is tested without an AgentLoop."""

import json
import sqlite3
import time

import pytest

from houdinimind.agent import _tokenizer
from houdinimind.agent.context_engine import DIGEST_TAG, ContextEngine
from houdinimind.agent.iteration_ledger import IterationLedger, is_vague_question
from houdinimind.agent.plan_ledger import PlanLedger, lint_plan
from houdinimind.agent.policy import PolicyDecision, ToolPolicy
from houdinimind.agent.skill_library import SkillLibrary, slugify
from houdinimind.agent.tool_script import ToolScriptError, ToolScriptRunner
from houdinimind.agent.workflow_state import WorkflowStateStore


# ── Tokenizer ─────────────────────────────────────────────────────────
def test_tokenizer_counts_without_a_downloadable_vocabulary(monkeypatch):
    class _Offline:
        def __getattr__(self, _name):
            def fail(*_args, **_kwargs):
                raise OSError("no network")

            return fail

    monkeypatch.setitem(__import__("sys").modules, "tiktoken", _Offline())
    monkeypatch.setattr(_tokenizer, "_tiktoken_encoder", None)
    monkeypatch.setattr(_tokenizer, "_tiktoken_failed", False)
    assert _tokenizer.count_tokens("create a box and scale it " * 40) > 100


def test_tool_call_arguments_are_counted():
    def message(code):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "write_vex_code", "arguments": {"code": code}}}],
        }

    short = _tokenizer.count_message_tokens(message("a"))
    assert _tokenizer.count_message_tokens(message("float x = noise(@P); " * 200)) > short + 500


# ── Context engine ────────────────────────────────────────────────────
def _turn(tool_rounds, result_chars=3000):
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "PLAN: build the table"},
        {"role": "user", "content": "build a table"},
    ]
    for i in range(tool_rounds):
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"c{i}", "function": {"name": f"tool_{i}", "arguments": {}}}],
            }
        )
        body = json.dumps(
            {"status": "ok", "message": f"m{i}", "data": f"needle{i} " + "x" * result_chars}
        )
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": body})
    return messages


def _assert_calls_paired(messages):
    answered = {m.get("tool_call_id") for m in messages if m["role"] == "tool"}
    called = {c["id"] for m in messages for c in m.get("tool_calls") or []}
    assert answered == called


def test_compaction_keeps_instructions_and_never_splits_a_call_from_its_result():
    engine = ContextEngine(max_messages=8)
    messages = _turn(20)
    engine.begin_turn(messages)
    out = engine.compact(messages, context_window=32768)
    contents = [m["content"] for m in out]
    assert "PLAN: build the table" in contents and "build a table" in contents
    assert any(c.startswith(DIGEST_TAG) and "tool_0" in c for c in contents)
    assert out[-1]["tool_call_id"] == "c19"
    _assert_calls_paired(out)


def test_repeated_compaction_has_one_digest_and_fits_the_budget():
    engine = ContextEngine(max_messages=10)
    messages = _turn(3, result_chars=9000)
    engine.begin_turn(messages)
    for i in range(3, 30):
        messages = engine.compact(messages, context_window=8000)
        messages += _turn(i + 1, result_chars=9000)[-2:]
    out = engine.compact(messages, context_window=8000)
    assert sum(m["content"].startswith(DIGEST_TAG) for m in out) == 1
    assert engine.last_stats["tokens"] < 8000
    _assert_calls_paired(out)


def test_cleared_result_can_be_read_back_in_full():
    engine = ContextEngine(keep_recent_results=2)
    messages = _turn(5)
    engine.begin_turn(messages)
    out = engine.compact(messages, context_window=100_000)
    stub = json.loads(out[4]["content"])
    assert stub["message"] == "m0" and "needle0" not in out[4]["content"]
    assert "needle0" in engine.store.read(stub["_cleared"])["content"]
    assert "needle4" in out[-1]["content"]
    assert engine.store.read("r999") is None


def test_pinned_skill_survives_compaction():
    engine = ContextEngine(max_messages=6)
    messages = _turn(2)
    engine.begin_turn(messages)
    skill = {"role": "system", "content": "[SKILL: pyro]"}
    messages.append(skill)
    engine.pin(skill)
    messages += _turn(12)[3:]
    assert skill in engine.compact(messages, context_window=32768)


# ── Tool scripts ──────────────────────────────────────────────────────
class _Tools:
    PARAMS = {"create_node": ["parent_path", "node_type", "name"], "get_info": ["node_path"]}

    def __init__(self):
        self.seen = []

    def __call__(self, name, args):
        self.seen.append((name, args))
        if args.get("name") == "bad":
            return {"status": "error", "message": "cannot create"}
        return {"status": "ok", "message": "", "data": {"path": f"/obj/{args.get('name')}"}}

    def run(self, code, **limits):
        self.runner = ToolScriptRunner(self, self.PARAMS, **limits)
        return self.runner.run(code)


def test_script_loops_over_tools_and_returns_only_what_it_prints():
    tools = _Tools()
    out = tools.run(
        "paths = []\n"
        "for i in range(4):\n"
        "    r = create_node('/obj', 'box', name=f'leg{i:02d}')\n"
        "    paths.append(r['data']['path'])\n"
        "big = [p for p in paths if p.endswith('3')]\n"
        "print(len(paths), big[0])\n"
        "result = {'n': len(paths)}\n"
    )
    assert out["output"] == "4 /obj/leg03" and out["result"] == {"n": 4}
    assert tools.seen[0] == (
        "create_node",
        {"parent_path": "/obj", "node_type": "box", "name": "leg00"},
    )


def test_script_stops_at_a_failed_call_unless_attempted():
    tools = _Tools()
    with pytest.raises(ToolScriptError, match=r"line 2.*cannot create"):
        tools.run("create_node(name='a')\ncreate_node(name='bad')\ncreate_node(name='c')")
    assert len(tools.seen) == 2
    out = tools.run("r = attempt('create_node', name='bad')\nprint(r['status'])")
    assert out["output"] == "error"


@pytest.mark.parametrize(
    "code",
    [
        "import os",
        "open('/etc/passwd')",
        "eval('1')",
        "__import__('os')",
        "().__class__",
        "x = 'a'.__class__",
        "print('{0.__class__}'.format(1))",
        "getattr(print, '__self__')",
        "f = lambda: 1",
        "def f():\n    pass",
        "create_node.__globals__",
        "print(*[1])",
        "delete_everything(node_path='/obj')",
        "attempt('delete_everything')",
        "create_node = 1",
        "with x:\n    pass",
        "math.__loader__",
    ],
)
def test_script_cannot_leave_the_sandbox(code):
    tools = _Tools()
    with pytest.raises(ToolScriptError):
        tools.run(code)
    assert tools.seen == []


@pytest.mark.parametrize(
    "code",
    [
        "while True:\n    pass",
        "x = 'a' * 10**9",
        "x = [0] * 10**9",
        "x = 9**64**64",
        "x = 2\nwhile True:\n    x = x * x",
        "x = 'a'\nwhile True:\n    x = x + x",
        "x = [1]\nwhile True:\n    x.extend(x)",
        "x = 'ab' * 9000\nx = x.replace('a', x).replace('b', x)",
        "x = 'ab' * 9000\nx = x.join(list(x))",
        "x = f'{1:>999999999}'",
        "x = f'{1:>{10**9}}'",
        "x = list(range(10**10))",
        "for i in range(500):\n    get_info(node_path='/obj')",
        "x = []\nx.append(x)\nprint(x == [x])\nwhile True:\n    pass",
    ],
)
def test_script_limits_stop_runaway_code_quickly(code):
    started = time.monotonic()
    with pytest.raises(ToolScriptError):
        _Tools().run(code, max_steps=20_000, max_tool_calls=50)
    assert time.monotonic() - started < 5


def test_script_honours_cancel():
    tools = _Tools()
    with pytest.raises(ToolScriptError, match="cancelled"):
        tools.run(
            "while True:\n    get_info(node_path='/obj')", is_cancelled=lambda: bool(tools.seen)
        )
    assert len(tools.seen) < 50


# ── Plan ledger ───────────────────────────────────────────────────────
PLAN = {
    "phases": [
        {
            "phase": "Execution",
            "steps": [
                {
                    "step": 1,
                    "action": "Make container",
                    "node_type": "geo",
                    "node_path": "/obj/table",
                },
                {
                    "step": 2,
                    "action": "Make top",
                    "node_type": "box",
                    "node_path": "/obj/table/top",
                    "parameters": {"sizex": 2, "sizey": 0.1},
                    "dependency": [1],
                },
            ],
        },
        {
            "phase": "Verification",
            "steps": [{"step": 3, "action": "Look at it", "dependency": [2]}],
        },
    ]
}


def _create(ledger, parent, name, **extra):
    args = {"parent_path": parent, "name": name, **extra}
    return ledger.observe_tool("create_node", args, {"status": "ok"}, is_write=True)


def test_ledger_ticks_a_step_only_when_its_parameters_are_set():
    ledger = PlanLedger.from_plan(PLAN)
    assert _create(ledger, "/obj", "table") == ["1"]
    assert _create(ledger, "/obj/table", "top") == []
    assert ledger.get(2).status == "in_progress" and "sizex" in ledger.render()
    for parm in ("sizex", "sizey"):
        ledger.observe_tool(
            "safe_set_parameter",
            {"node_path": "/obj/table/top", "parm_name": parm, "value": 1},
            {"status": "ok"},
            is_write=True,
        )
    assert ledger.get(2).status == "done"
    assert ledger.next_step().step_id == "3"


def test_ledger_records_failure_and_reopens_missing_nodes_after_reload():
    ledger = PlanLedger.from_plan(PLAN)
    _create(ledger, "/obj", "table")
    ledger.observe_tool(
        "create_node",
        {"parent_path": "/obj/table", "name": "top"},
        {"status": "error", "message": "locked"},
        is_write=True,
    )
    assert "locked" in ledger.render()
    restored = PlanLedger.from_rows(json.loads(json.dumps(ledger.to_rows())))
    restored.reconcile(set())
    assert restored.progress() == (0, 3)
    assert PlanLedger.from_plan({"phases": []}) is None


def test_plan_lint_flags_unknown_types_and_missing_containers():
    plan = {
        "phases": [
            {
                "phase": "Execution",
                "steps": [
                    {"step": 1, "action": "a", "node_type": "boxx", "node_path": "/obj/geo/b"},
                    {
                        "step": 2,
                        "action": "b",
                        "node_type": "copytopoints",
                        "node_path": "/obj/geo/c",
                    },
                    {"step": 3, "action": "c", "node_type": "scatter::2.0", "dependency": [9]},
                ],
            }
        ]
    }

    def problems(existing):
        return lint_plan(
            PlanLedger.from_plan(plan),
            known_types=["box", "copytopoints::2.0", "scatter"],
            suggest=lambda _n: ["box"],
            existing=lambda _p: existing,
        )

    found = problems(set())
    assert len(found) == 3
    assert "'boxx'" in found[0] and "box" in found[0]
    assert "step 3" in found[1] and "/obj/geo does not exist" in found[2]
    assert len(problems(None)) == 2  # no scene to ask: make no claim about it


# ── Resume state ──────────────────────────────────────────────────────
def test_only_the_newest_unfinished_plan_is_resumable(tmp_path):
    store = WorkflowStateStore(str(tmp_path / "w.db"))
    rows = PlanLedger.from_plan(PLAN).to_rows()
    old = store.start_run(user_goal="old build", request_mode="build", scene="/a.hip")
    store.save_plan_steps(old, rows)
    assert store.latest_resumable_run()["scene"] == "/a.hip"
    new = store.start_run(user_goal="new build", request_mode="build")
    store.save_plan_steps(new, [{**r, "status": "done"} for r in rows])
    assert store.latest_resumable_run() is None
    store.save_plan_steps(new, rows)
    assert store.latest_resumable_run()["user_goal"] == "new build"
    assert store.latest_resumable_run(max_age_s=-1) is None


def test_existing_workflow_database_is_upgraded(tmp_path):
    path = str(tmp_path / "w.db")
    WorkflowStateStore(path)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE workflow_plan_steps")
    store = WorkflowStateStore(path)
    run = store.start_run(user_goal="goal", request_mode="build")
    store.save_plan_steps(run, [{"step_id": "1", "status": "pending"}])
    assert store.latest_resumable_run()["run_id"] == run


# ── Skills ────────────────────────────────────────────────────────────
def test_shipped_skills_load_and_name_only_real_nodes_and_parameters():
    library = SkillLibrary("data")
    assert library.errors == {}
    with open("data/schema/houdini_full_schema.json", encoding="utf-8") as f:
        sops = json.load(f)["Sop"]
    shipped = [s for s in library.all() if s.source == "builtin"]
    assert len(shipped) >= 7
    for skill in shipped:
        nodes = [n.strip() for n in skill.meta.get("nodes", "").split(",") if n.strip()]
        parms = [p.strip() for p in skill.meta.get("parms", "").split(",") if p.strip()]
        assert [n for n in nodes if n not in sops] == [], skill.name
        for parm in parms:
            node, name = parm.rsplit(".", 1)
            assert name in sops[node]["parameters"], f"{skill.name}: {parm}"


def test_skill_search_matches_the_request():
    library = SkillLibrary("data")
    assert library.search("make a campfire")[0].name == "pyro-smoke-fire"
    assert library.search("shatter a glass window")[0].name == "rbd-destruction"
    assert library.render_index("hello") == ""


def test_accepted_build_becomes_a_skill_that_can_be_forgotten(tmp_path):
    library = SkillLibrary(str(tmp_path))
    calls = [{"tool": "create_node", "args": {"name": f"n{i}"}} for i in range(5)]
    assert library.learn("build a spiral staircase", calls[:2]) is None
    skill = library.learn("build a spiral staircase", calls, verification="PASS")
    assert skill.source == "learned" and '"n4"' in skill.body
    assert "approved by this artist" in SkillLibrary(str(tmp_path)).render_index("spiral staircase")
    assert library.forget(skill.name) and library.get(skill.name) is None
    assert not library.forget("pyro-smoke-fire") and library.get("pyro-smoke-fire")


def test_skill_names_cannot_escape_the_folder():
    assert slugify("../../etc/passwd") == "etc-passwd"
    assert slugify("///") == ""


# ── Iterations ────────────────────────────────────────────────────────
def test_iteration_history_shows_changes_and_feedback_per_scene(tmp_path):
    ledger = IterationLedger(str(tmp_path / "db" / "i.db"))
    first = ledger.open_review("Smoke", "base", parameters={"/p/buoyancy": 1.0}, scene="a")
    ledger.record_verdict(first["id"], "revise", "rises too slowly")
    second = ledger.open_review("smoke ", "faster", parameters={"/p/buoyancy": 2.0}, scene="a")
    assert second["version"] == 2
    text = ledger.render_pending("a")
    assert "1.0 → 2.0" in text and "rises too slowly" in text
    assert ledger.render_pending("b") == ""
    with pytest.raises(ValueError):
        ledger.record_verdict(second["id"], "great")


@pytest.mark.parametrize(
    ("question", "vague"),
    [
        ("Does it look good?", True),
        ("Any feedback?", True),
        ("What do you think?", True),
        ("Does the smoke lose volume after frame 40?", False),
        ("Is there jitter where the cloth rests on the sphere?", False),
    ],
)
def test_vague_review_questions_are_recognised(question, vague):
    assert is_vague_question(question) is vague


# ── Policies ──────────────────────────────────────────────────────────
def _policy(tmp_path, content):
    path = tmp_path / "policies.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return ToolPolicy(str(path))


def test_policy_rules_match_paths_anywhere_in_the_arguments(tmp_path):
    rule = {"id": "hero", "tools": ["*"], "args": {"*": "/obj/HERO*"}, "action": "deny"}
    policy = _policy(tmp_path, {"rules": [rule]})
    assert policy.evaluate("delete_node", {"node_path": "/obj/HERO/x"}).action == "deny"
    nested = {"nodes_and_parms": [{"node_path": "/obj/HERO_geo"}]}
    assert policy.evaluate("batch_set_parameters", nested).action == "deny"
    assert policy.evaluate("delete_node", {"node_path": "/obj/other"}).action == "allow"
    assert policy.evaluate("get_info", {"node_path": "/obj/HERO"}, is_read=True).action == "allow"


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", '{"rules": [{"tools": ["*"], "action": "dney"}]}', '{"rules": ["x"]}'],
)
def test_broken_policy_file_asks_instead_of_allowing(tmp_path, content):
    policy = _policy(tmp_path, content)
    assert policy.errors
    assert policy.evaluate("create_node", {}).action == "confirm"


def test_overwriting_an_existing_cache_needs_confirmation(tmp_path):
    policy = ToolPolicy("")
    target = tmp_path / "v1.bgeo.sc"
    args = {"file_path": str(target)}
    assert policy.evaluate("export_geometry", args).action == "allow"
    target.write_text("cache")
    decision = policy.evaluate("export_geometry", args)
    assert decision.action == "confirm" and "v1.bgeo.sc" in decision.message


def test_strictest_decision_wins_and_a_crashing_hook_blocks():
    policy = ToolPolicy("")
    policy.add_pre_hook(lambda *_a: PolicyDecision("warn", "w"))
    assert policy.evaluate("t", {}).action == "warn"
    policy.add_pre_hook(lambda *_a: 1 / 0)
    assert policy.evaluate("t", {}).action == "deny"
