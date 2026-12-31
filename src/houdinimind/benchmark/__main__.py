# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Benchmark command line. Runs in any Python; each prompt gets its own hython.

    python scripts/benchmark.py run --label new --repeat 3
    python scripts/benchmark.py run --label old --classic --repeat 3
    python scripts/benchmark.py compare data/evals/results/<old> data/evals/results/<new>
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

from .report import compare, render, solved

SRC_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(os.path.dirname(SRC_ROOT), "data")
RESULTS_DIR = os.path.join(DATA_DIR, "evals", "results")
SESSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session.py")

# The features added after v2.0.0 that can be switched off. Bug fixes stay in.
CLASSIC = {"agent_tools_enabled": False, "plan_ledger_enabled": False, "skills_enabled": False}

_HYTHON_PATTERNS = (
    "/Applications/Houdini/Houdini*/Frameworks/Houdini.framework/Versions/Current/Resources/bin/hython",
    "/opt/hfs*/bin/hython",
    "C:/Program Files/Side Effects Software/Houdini */bin/hython.exe",
)


def find_hython(explicit: str = "") -> str:
    if explicit:
        return explicit if os.path.isfile(explicit) else ""
    hfs = os.environ.get("HFS", "")
    for name in ("hython", "hython.exe"):
        if hfs and os.path.isfile(os.path.join(hfs, "bin", name)):
            return os.path.join(hfs, "bin", name)
    on_path = shutil.which("hython")
    if on_path:
        return on_path
    found = [p for pattern in _HYTHON_PATTERNS for p in glob.glob(pattern)]
    return max(found, key=lambda p: [int(n) for n in re.findall(r"\d+", p)], default="")


def load_config() -> dict:
    with open(os.path.join(DATA_DIR, "core_config.json"), encoding="utf-8") as f:
        config = json.load(f)
    if not os.path.isdir(str(config.get("data_dir") or "")):
        config["data_dir"] = DATA_DIR
    return config


def model_problem(config: dict) -> str:
    """Check the model server first, or every prompt would fail for the same reason."""
    if config.get("backend", "ollama") != "ollama":
        return ""
    url = str(config.get("ollama_url", "http://localhost:11434")).rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=10):
            return ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"Ollama does not answer at {url}: {exc}"


def make_workspace(data_dir: str) -> str:
    """Copy the agent's data so a benchmark never touches real memory or history."""
    workspace = tempfile.mkdtemp(prefix="houdinimind-benchmark-")
    shutil.copytree(
        data_dir,
        workspace,
        dirs_exist_ok=True,
        ignore=lambda folder, names: (
            {"db", "debug", "evals", "backups"} & set(names)
            if os.path.samefile(folder, data_dir)
            else set()
        ),
    )
    return workspace


def _stop(process: subprocess.Popen) -> None:
    """End our own hython and whatever it started."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, check=False
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def run_case(
    hython: str,
    case: dict,
    config: dict,
    folder: str,
    timeout_s: float,
    allow_code: bool = False,
) -> dict:
    os.makedirs(folder)
    # Each prompt starts without memory of the one before.
    for name in ("db", "debug"):
        shutil.rmtree(os.path.join(config["data_dir"], name), ignore_errors=True)
        os.makedirs(os.path.join(config["data_dir"], name))
    job = os.path.join(config["data_dir"], "job.json")  # may hold an API key: not in results
    with open(job, "w", encoding="utf-8") as f:
        json.dump({"case": case, "config": config, "folder": folder, "allow_code": allow_code}, f)

    paths = [SRC_ROOT, os.environ.get("PYTHONPATH", "")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in paths if p)}
    env["PYTHONIOENCODING"] = "utf-8"
    timed_out = False
    with open(os.path.join(folder, "houdini.log"), "w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [hython, SESSION, job],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=os.name != "nt",
        )
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop(process)
        except BaseException:
            _stop(process)
            raise

    try:
        with open(os.path.join(folder, "result.json"), encoding="utf-8") as f:
            result = json.load(f)
    except (OSError, ValueError):
        result = {"id": case["id"], "status": "not started", "checks": []}
    if timed_out:
        result["error"] = f"Stopped after {timeout_s / 60:.0f} minutes while: {result['status']}"
        result["status"] = "timeout"
    elif result["status"] not in {"finished", "crashed", "no_model"}:
        result["error"] = f"hython ended while: {result['status']}. See houdini.log"
        result["status"] = "houdini_failed"
    if not result["checks"]:
        # Never measured, so not passed: a run must not score better by dying early.
        result["checks"] = [
            {"check": c["check"], "outcome": "error", "measured": "not reached"}
            for c in case["checks"]
        ]
    log_path = result.pop("session_log", "")
    if log_path and os.path.isfile(log_path):
        shutil.copy(log_path, os.path.join(folder, "session.md"))
    result["folder"] = folder.replace("\\", "/")
    result["look_for"] = case["look_for"]
    return result


def parse_setting(text: str) -> tuple[str, Any]:
    key, sep, value = text.partition("=")
    if not sep or not key.strip():
        raise argparse.ArgumentTypeError(f"expected key=value, got '{text}'")
    try:
        return key.strip(), json.loads(value)
    except ValueError:
        return key.strip(), value


def command_run(args: argparse.Namespace) -> int:
    with open(args.suite, encoding="utf-8") as f:
        suite = json.load(f)
    cases = suite["cases"]
    if args.only:
        unknown = set(args.only) - {c["id"] for c in cases}
        if unknown:
            print(f"Unknown prompts: {', '.join(sorted(unknown))}")
            print(f"Available: {', '.join(c['id'] for c in cases)}")
            return 2
        cases = [c for c in cases if c["id"] in args.only]

    hython = find_hython(args.hython)
    if not hython:
        print("hython was not found. Pass --hython with its full path (Houdini's bin folder).")
        return 2
    config = load_config()
    overrides = {**(CLASSIC if args.classic else {}), **dict(args.set or [])}
    if args.model:
        overrides["model"] = args.model
    config.update({**suite.get("config", {}), **overrides})
    problem = model_problem(config)
    if problem:
        print(problem)
        return 2

    label = re.sub(r"[^A-Za-z0-9._-]+", "-", args.label).strip("-.") or "run"
    out = os.path.join(args.out, f"{time.strftime('%Y%m%d-%H%M%S')}-{label}")
    os.makedirs(out)
    run: dict[str, Any] = {
        "label": label,
        "suite": suite["name"],
        "started": time.strftime("%Y-%m-%d %H:%M"),
        "model": config.get("model"),
        "overrides": {k: v for k, v in overrides.items() if "key" not in k.lower()},
        "allow_code": args.allow_code,
        "results": [],
    }
    print(
        f"{len(cases) * args.repeat} runs with {hython}\nAgent data: {config['data_dir']} (a copy is used)\nResults: {out}"
    )
    workspace = make_workspace(config["data_dir"])
    config["data_dir"] = workspace
    status = 0
    try:
        for number in range(1, args.repeat + 1):
            for case in cases:
                print(f"  {case['id']} ({number}/{args.repeat}) … ", end="", flush=True)
                folder = os.path.join(out, f"{case['id']}-{number}")
                result = run_case(
                    hython, case, config, folder, args.timeout_min * 60, args.allow_code
                )
                run["results"].append(result)
                _save(run, out)
                passed = sum(c["outcome"] == "passed" for c in result["checks"])
                state = "solved" if solved(result) else result["status"]
                print(f"{state}, {passed}/{len(result['checks'])} checks")
                if result["status"] in {"no_model", "houdini_failed"}:
                    # The next prompt would fail the same way.
                    print(f"Stopping: {result.get('error') or 'the model never answered'}")
                    print(f"Log: {os.path.join(folder, 'houdini.log')}")
                    return 1
    except KeyboardInterrupt:
        print("\nStopped. Finished runs are kept.")
        status = 130
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    print(f"\nReport: {os.path.join(out, 'report.md')}")
    return status


def _save(run: dict, out: str) -> None:
    with open(os.path.join(out, "report.json"), "w", encoding="utf-8") as f:
        json.dump(run, f, indent=2)
    with open(os.path.join(out, "report.md"), "w", encoding="utf-8") as f:
        f.write(render(run))


def command_compare(args: argparse.Namespace) -> int:
    runs = []
    for path in (args.before, args.after):
        file = os.path.join(path, "report.json") if os.path.isdir(path) else path
        try:
            with open(file, encoding="utf-8") as f:
                runs.append(json.load(f))
        except (OSError, ValueError) as exc:
            print(f"Cannot read {file}: {exc}")
            return 2
    print(compare(*runs))
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(prog="benchmark", description="Score the HoudiniMind agent.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the prompts and write a report")
    run.add_argument("--label", default="run", help="name of this run")
    run.add_argument("--only", nargs="+", metavar="ID", help="run only these prompts")
    run.add_argument("--repeat", type=int, default=1, help="runs per prompt (default 1)")
    run.add_argument("--model", default="", help="model to use instead of the configured one")
    run.add_argument("--classic", action="store_true", help="switch the new agent features off")
    run.add_argument("--set", action="append", type=parse_setting, metavar="KEY=VALUE")
    run.add_argument(
        "--allow-code",
        action="store_true",
        help="let the agent run Python and HScript on this computer without asking",
    )
    run.add_argument("--timeout-min", type=float, default=15.0, help="limit per run (default 15)")
    run.add_argument("--hython", default="", help="path to hython if it is not found")
    run.add_argument("--suite", default=os.path.join(DATA_DIR, "evals", "agent_benchmark.json"))
    run.add_argument("--out", default=RESULTS_DIR)
    run.set_defaults(handler=command_run)
    comparison = commands.add_parser("compare", help="compare two finished runs")
    comparison.add_argument("before")
    comparison.add_argument("after")
    comparison.set_defaults(handler=command_compare)
    args = parser.parse_args(argv)
    if getattr(args, "repeat", 1) < 1:
        parser.error("--repeat must be at least 1")
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
