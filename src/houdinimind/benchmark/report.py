# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""HoudiniMind — Benchmark totals, report text and comparison of two runs."""

from __future__ import annotations

from statistics import median
from typing import Any

SCORED = {"finished", "crashed", "timeout"}


def solved(result: dict) -> bool:
    """Every check measured and passed, in a turn that reached its end."""
    checks = result.get("checks") or []
    return (
        result.get("status") == "finished"
        and bool(checks)
        and all(c["outcome"] == "passed" for c in checks)
    )


def _median(results: list[dict], key: str) -> float | None:
    values = [r[key] for r in results if isinstance(r.get(key), (int, float))]
    return median(values) if values else None


def summarize(results: list[dict]) -> dict[str, Any]:
    """Totals over all scored results. Runs without a model reply are left out."""
    scored = [r for r in results if r.get("status") in SCORED]
    checks = [c for r in scored for c in r.get("checks") or []]
    return {
        "runs": len(scored),
        "not_scored": len(results) - len(scored),
        "solved": sum(solved(r) for r in scored),
        "checks_passed": sum(c["outcome"] == "passed" for c in checks),
        "checks_total": len(checks),
        "checks_not_measured": sum(c["outcome"] == "error" for c in checks),
        "stopped_early": sum(bool(r.get("stopped_early")) for r in scored),
        "timeouts": sum(r.get("status") == "timeout" for r in scored),
        "plan_done": sum(r.get("plan_done") or 0 for r in scored),
        "plan_total": sum(r.get("plan_total") or 0 for r in scored),
        "tool_errors": sum(r.get("tool_errors") or 0 for r in scored),
        "tool_calls": sum(r.get("tool_calls") or 0 for r in scored),
        "median_seconds": _median(scored, "seconds"),
        "median_tokens_in": _median(scored, "tokens_in"),
        "median_tokens_out": _median(scored, "tokens_out"),
    }


def _show(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.1f}"
    return f"{int(value):,}"


def render(run: dict) -> str:
    total = summarize(run["results"])
    lines = [
        f"# Benchmark: {run['label']}",
        "",
        f"{run['suite']} · {run['started']} · model {run.get('model') or 'unknown'}",
        "",
        f"**Solved {total['solved']} of {total['runs']}** · "
        f"checks {total['checks_passed']}/{total['checks_total']} · "
        f"plan steps {total['plan_done']}/{total['plan_total']} · "
        f"tool errors {total['tool_errors']}/{total['tool_calls']} · "
        f"median {_show(total['median_seconds'])} s and {_show(total['median_tokens_in'])} "
        "input tokens",
        "",
    ]
    if run.get("overrides"):
        lines += [f"Settings changed: `{run['overrides']}`", ""]
    if total["not_scored"]:
        lines += [f"{total['not_scored']} runs are not scored: the model or Houdini failed.", ""]
    if total["checks_not_measured"]:
        lines += [
            f"{total['checks_not_measured']} checks could not be measured and count as not passed.",
            "",
        ]
    lines += [
        "| Prompt | Result | Checks | Plan | Tool errors | Seconds | Input tokens |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in run["results"]:
        checks = r.get("checks") or []
        passed = sum(c["outcome"] == "passed" for c in checks)
        state = (
            "solved" if solved(r) else ("incomplete" if r["status"] == "finished" else r["status"])
        )
        lines.append(
            f"| {r['id']} | {state} | {passed}/{len(checks)} | "
            f"{_show(r.get('plan_done'))}/{_show(r.get('plan_total'))} | "
            f"{_show(r.get('tool_errors'))} | {_show(r.get('seconds'))} | "
            f"{_show(r.get('tokens_in'))} |"
        )
    problems = []
    for r in run["results"]:
        missed = [c for c in r.get("checks") or [] if c["outcome"] != "passed"]
        if missed or r.get("error"):
            problems.append(f"- **{r['id']}**")
            problems += [f"  - {c['check']} {c['outcome']}: {c['measured']}" for c in missed]
            if r.get("error"):
                problems.append(f"  - {r['error'].strip().splitlines()[-1][:200]}")
    if problems:
        lines += ["", "## What went wrong", "", *problems]
    lines += [
        "",
        "## Human Action Required",
        "",
        "The checks measure size, counts, wiring and errors. They cannot judge the look. "
        "Open these scenes and answer:",
        "",
    ]
    lines += [
        f"- `{r['folder']}/{r['scene']}`: {r['look_for']}" for r in run["results"] if r.get("scene")
    ]
    return "\n".join(lines) + "\n"


def compare(before: dict, after: dict) -> str:
    a, b = summarize(before["results"]), summarize(after["results"])
    lines = [f"# {before['label']} → {after['label']}", ""]
    if before["suite"] != after["suite"]:
        lines += ["**The two runs used different suites, so they are not comparable.**", ""]
    if before.get("allow_code") != after.get("allow_code"):
        lines += ["Only one of the runs allowed the agent to run code.", ""]
    if before.get("model") != after.get("model"):
        lines += [f"Different models: {before.get('model')} and {after.get('model')}.", ""]
    lines += [f"| | {before['label']} | {after['label']} |", "|---|---|---|"]
    for title, x, y in (
        ("Solved", f"{a['solved']}/{a['runs']}", f"{b['solved']}/{b['runs']}"),
        (
            "Checks passed",
            f"{a['checks_passed']}/{a['checks_total']}",
            f"{b['checks_passed']}/{b['checks_total']}",
        ),
        (
            "Tool errors",
            f"{a['tool_errors']}/{a['tool_calls']}",
            f"{b['tool_errors']}/{b['tool_calls']}",
        ),
        ("Stopped early", a["stopped_early"], b["stopped_early"]),
        ("Median seconds", _show(a["median_seconds"]), _show(b["median_seconds"])),
        ("Median input tokens", _show(a["median_tokens_in"]), _show(b["median_tokens_in"])),
        ("Median output tokens", _show(a["median_tokens_out"]), _show(b["median_tokens_out"])),
    ):
        lines.append(f"| {title} | {x} | {y} |")

    def rates(run: dict) -> dict[str, tuple[int, int]]:
        table: dict[str, tuple[int, int]] = {}
        for r in run["results"]:
            if r.get("status") in SCORED:
                wins, runs = table.get(r["id"], (0, 0))
                table[r["id"]] = (wins + solved(r), runs + 1)
        return table

    old, new = rates(before), rates(after)
    changed = [
        f"- {case}: {old[case][0]}/{old[case][1]} → {new[case][0]}/{new[case][1]}"
        for case in old
        if case in new and old[case][0] / old[case][1] != new[case][0] / new[case][1]
    ]
    lines += ["", "Prompts whose solved rate changed:", *(changed or ["- none"])]
    uneven = set(old) ^ set(new)
    if uneven:
        lines += ["", f"Only in one run, so the totals above differ: {', '.join(sorted(uneven))}."]
    fewest = min((runs for _wins, runs in [*old.values(), *new.values()]), default=0)
    if fewest < 3:
        lines += [
            "",
            f"Some prompts ran only {fewest} time(s). Model output varies from run to run, so small "
            "differences may be chance. Use --repeat 3 or more before drawing conclusions.",
        ]
    return "\n".join(lines) + "\n"
