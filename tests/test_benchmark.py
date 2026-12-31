# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""The benchmark, run as a user runs it.

`python` with a stand-in `hou` module takes the place of hython, and a local HTTP server
takes the place of Ollama. Everything between them is the real code.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from houdinimind.agent.policy import PolicyDecision
from houdinimind.benchmark import __main__ as cli
from houdinimind.benchmark.report import compare, render, solved, summarize

FAKE_HOUDINI = os.path.join(os.path.dirname(__file__), "fixtures", "fake_houdini")
SUITE = os.path.join(cli.DATA_DIR, "evals", "agent_benchmark.json")
FIX = [
    ("connect_nodes", {"from_path": "/obj/swap/box1", "to_path": "/obj/swap/copy", "to_in": 0}),
    ("connect_nodes", {"from_path": "/obj/swap/scatter1", "to_path": "/obj/swap/copy", "to_in": 1}),
]


@pytest.fixture
def ollama():
    """A model that plays back `server.script` as tool calls, then says it is done."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, *rows):
            body = "".join(json.dumps(r) + "\n" for r in rows).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send({"models": []})

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/api/chat":
                self._send({"embeddings": [], "embedding": []})
                return
            if self.server.hang:
                self.server.released.wait(60)
            message = {"role": "assistant", "content": "{}"}
            # The planner is offered read-only tools; the script is for the build itself.
            offered = {t["function"]["name"] for t in request.get("tools") or []}
            if "connect_nodes" in offered:
                message["content"] = "Done."
                if self.server.script:
                    name, args = self.server.script.pop(0)
                    message = {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"function": {"name": name, "arguments": args}}],
                    }
            self._send(
                {"message": message, "done": False},
                {"message": {}, "done": True, "prompt_eval_count": 100, "eval_count": 10},
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.script, server.hang, server.released = [], False, threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.released.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def bench(tmp_path, monkeypatch, ollama):
    """Run the command line and return (exit code, report, output folder)."""
    data = tmp_path / "data"
    (data / "db").mkdir(parents=True)
    (data / "db" / "memory.txt").write_text("real memory")
    config = {
        "data_dir": str(data),
        "backend": "ollama",
        "ollama_url": f"http://127.0.0.1:{ollama.server_port}",
        "model": "scripted",
        "api_key": "SECRET-KEY",
        "rag_enabled": False,
        "embed_tools_at_startup": False,
        "request_retries": 1,
    }
    monkeypatch.setattr(cli, "load_config", lambda: dict(config))
    monkeypatch.setenv("PYTHONPATH", FAKE_HOUDINI)

    def run(*args):
        out = tmp_path / "results"
        code = cli.main(["run", "--hython", sys.executable, "--out", str(out), *args])
        folders = sorted(out.iterdir()) if out.exists() else []
        report = json.loads((folders[-1] / "report.json").read_text("utf-8")) if folders else None
        assert (data / "db" / "memory.txt").read_text() == "real memory"
        return code, report, folders[-1] if folders else None

    return run


def outcomes(result):
    return [c["outcome"] for c in result["checks"]]


def test_a_repaired_scene_is_solved_and_an_untouched_one_is_not(bench, ollama):
    ollama.script = list(FIX)
    code, report, folder = bench("--only", "fix_wiring", "--label", "fixed")
    result = report["results"][0]
    assert code == 0, (folder / "fix_wiring-1" / "houdini.log").read_text("utf-8")
    assert outcomes(result) == ["passed"] * 4, result["checks"]
    assert solved(result)
    # The agent's own verification calls tools as well.
    assert "connect_nodes" in result["tools"] and result["tool_calls"] >= 2
    assert result["tool_errors"] == 0
    assert result["tokens_in"] >= 300 and result["tokens_in"] == 100 * result["llm_requests"]
    text = (folder / "report.md").read_text("utf-8")
    assert "Solved 1 of 1" in text and "scene.hipnc" in text
    assert (folder / "fix_wiring-1" / "scene.hipnc").is_file()
    assert (folder / "fix_wiring-1" / "session.md").is_file()
    for path in folder.rglob("*"):
        assert not path.is_file() or b"SECRET-KEY" not in path.read_bytes(), path

    _code, report, _folder = bench("--only", "fix_wiring", "--label", "idle", "--classic")
    assert not solved(report["results"][0])
    assert report["results"][0]["plan_total"] == 0  # --classic switched the plan off
    assert "failed" in outcomes(report["results"][0])


def test_code_and_writes_outside_the_case_folder_are_refused(bench, ollama, tmp_path):
    outside = tmp_path / "outside.txt"
    ollama.script = [
        ("execute_python", {"code": f"open({str(outside)!r}, 'w').write('x')"}),
        ("create_documentation_snapshot", {"parent_path": "/obj", "output_path": str(outside)}),
        *FIX,
    ]
    _code, report, _folder = bench("--only", "fix_wiring")
    assert not outside.exists()
    assert report["results"][0]["tool_errors"] >= 2
    assert solved(report["results"][0])  # the agent can carry on afterwards


def test_a_hanging_model_is_a_timeout_and_never_a_pass(bench, ollama):
    ollama.hang = True
    _code, report, folder = bench("--only", "mask_wrangle", "--timeout-min", "0.1")
    result = report["results"][0]
    assert result["status"] == "timeout"
    assert outcomes(result) == ["error"] * 4
    assert summarize(report["results"])["checks_total"] == 4
    assert "timeout" in (folder / "report.md").read_text("utf-8")


def test_it_refuses_to_clear_the_scene_of_an_open_houdini(bench, monkeypatch):
    monkeypatch.setenv("FAKE_HOUDINI_UI", "1")
    code, report, _folder = bench("--only", "fix_wiring", "table")
    assert code == 1
    assert [r["status"] for r in report["results"]] == ["houdini_failed"]  # stops at the first


def test_nothing_starts_without_a_model_server_or_with_a_wrong_name(bench, ollama, capsys):
    code, report, _folder = bench("--only", "nope")
    assert code == 2 and report is None and "fix_wiring" in capsys.readouterr().out
    ollama.shutdown()
    ollama.server_close()
    code, report, _folder = bench("--only", "table")
    assert code == 2 and report is None and "does not answer" in capsys.readouterr().out


def test_suite_is_well_formed():
    # checks.py imports hou, so its names are read from the source.
    with open(os.path.join(os.path.dirname(cli.SESSION), "checks.py"), encoding="utf-8") as f:
        source = f.read()
    with open(SUITE, encoding="utf-8") as f:
        suite = json.load(f)
    ids = [c["id"] for c in suite["cases"]]
    assert len(ids) == len(set(ids)) == 10
    for case in suite["cases"]:
        assert case["prompt"] and case["look_for"] and case["checks"]
        for check in case["checks"]:
            assert f'    "{check["check"]}": _' in source, check
        paths = {n["path"] for n in case.get("setup", {}).get("nodes", [])}
        for item in case.get("setup", {}).get("nodes", []):
            assert set(item.get("inputs", [])) <= paths


# ── Checks against the stand-in scene ─────────────────────────────────
@pytest.fixture
def scene(monkeypatch):
    for name in ("hou", "houdinimind.benchmark.checks"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(FAKE_HOUDINI)
    import hou

    from houdinimind.benchmark.checks import run_checks

    yield hou, lambda **spec: run_checks([spec])[0]
    for name in ("hou", "houdinimind.benchmark.checks"):
        sys.modules.pop(name, None)


def test_checks_measure_what_is_displayed(scene):
    hou, check = scene
    geo = hou.node("/obj").createNode("geo", "a")
    geo.createNode("box", "box1")
    assert check(check="bounds", size=[1, 1, None], tolerance=0.01)["outcome"] == "passed"
    assert check(check="bounds", size=[2, 1, None], tolerance=0.01)["outcome"] == "failed"
    assert check(check="on_ground", tolerance=0.01)["outcome"] == "passed"
    geo.offset = (0.0, 0.5, 0.0)
    assert check(check="on_ground", tolerance=0.01)["measured"] == "lowest point y=0.500"
    assert check(check="animated", frames=[1, 3])["outcome"] == "failed"
    assert check(check="pieces", min=1, max=1)["outcome"] == "passed"
    geo._display = False
    assert check(check="on_ground", tolerance=0.01)["measured"] == "no geometry is displayed"


def test_a_broken_node_fails_and_an_unknown_check_is_no_pass(scene):
    hou, check = scene
    geo = hou.node("/obj").createNode("geo", "a")
    geo.createNode("attribwrangle", "w").parm("snippet").set("BROKEN")
    assert check(check="no_errors")["outcome"] == "failed"
    assert check(check="points", min=1)["outcome"] == "failed"
    assert check(check="nonsense")["outcome"] == "error"


def test_node_types_ignore_versions_only(scene):
    hou, check = scene
    geo = hou.node("/obj").createNode("geo", "a")
    geo.createNode("scatter::2.0", "s")
    geo.createNode("labs::tree::1.1", "t")
    assert check(check="node_type", types=["scatter"])["outcome"] == "passed"
    assert check(check="node_type", types=["labs::tree"])["outcome"] == "passed"
    assert check(check="node_type", types=["tree"])["outcome"] == "failed"


# ── Guard and report ──────────────────────────────────────────────────
def test_guard(tmp_path):
    from houdinimind.benchmark.session import make_guard

    agent = SimpleNamespace(_expand_path=lambda p: p.replace("$HIP", str(tmp_path)))
    guard = make_guard(agent, str(tmp_path))

    def denied(tool, **args):
        return isinstance(guard(tool, args), PolicyDecision)

    assert not denied("export_geometry", file_path="$HIP/cache/a.bgeo.sc")
    assert denied("export_geometry", file_path="$HIP/../a.bgeo.sc")
    assert denied("bake_simulation", cache_dir=str(tmp_path.parent))
    assert denied("convert_to_hda", hda_name="x")
    assert not denied("convert_to_hda", hda_name="x", save_path="$HIP/x.hda")
    assert denied("execute_python", code="1") and denied("restore_backup", backup_path="$HIP/a")
    assert make_guard(agent, str(tmp_path), allow_code=True)("execute_python", {}) is None


def make_run(label, *passed, status="finished"):
    results = [
        {
            "id": "table",
            "status": status,
            "checks": [{"check": "c", "outcome": "passed" if ok else "failed", "measured": "m"}],
            "seconds": 10.0,
            "tokens_in": 1000,
            "folder": "f",
            "scene": "scene.hip",
            "look_for": "legs?",
        }
        for ok in passed
    ]
    return {"label": label, "suite": "s", "started": "", "model": "m", "results": results}


def test_comparison_reports_changes_and_warns_about_few_runs():
    text = compare(make_run("old", False), make_run("new", True))
    assert "- table: 0/1 → 1/1" in text and "--repeat 3" in text
    text = compare(make_run("old", True, True, True), make_run("new", True, True, True))
    assert "- none" in text and "--repeat 3" not in text


def test_runs_the_model_never_answered_are_not_scored():
    run = make_run("r", False, status="no_model")
    assert summarize(run["results"])["runs"] == 0
    assert "1 runs are not scored" in render(run)
