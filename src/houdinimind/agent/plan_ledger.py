# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Plan ledger.

Turns the planner's JSON into a checklist with real state. Steps are ticked off by
evidence (a tool result that touched the step's node) rather than by the model
saying so, the open steps are shown to the model every round, and the ledger is
persisted so an interrupted build can be resumed in a later turn or session.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

LEDGER_TAG = "[PLAN STATUS]"
STATUSES = ("pending", "in_progress", "done", "failed", "skipped")
_CLOSED = {"done", "skipped"}
_COMPONENTS = frozenset("xyzwrgbuv1234")
_MARKS = {"pending": "☐", "in_progress": "▶", "done": "✔", "failed": "✘", "skipped": "–"}


@dataclass
class LedgerStep:
    step_id: str
    phase: str
    action: str
    node_type: str = ""
    node_name: str = ""
    node_path: str = ""
    validation: str = ""
    depends_on: list[str] = field(default_factory=list)
    planned_parms: list[str] = field(default_factory=list)
    unset_parms: list[str] = field(default_factory=list)
    status: str = "pending"
    evidence: str = ""


def _clean(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in {"none", "n/a", "-"} else text


def collect_paths(value: Any, _depth: int = 0) -> set[str]:
    """Node paths mentioned in a tool result's structured data."""
    found: set[str] = set()
    if _depth > 5:
        return found
    if isinstance(value, str):
        text = value.strip().rstrip("/")
        if text.startswith("/") and " " not in text and len(text) < 400:
            found.add(text)
    elif isinstance(value, dict):
        for item in list(value.values())[:200]:
            found |= collect_paths(item, _depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in list(value)[:200]:
            found |= collect_paths(item, _depth + 1)
    return found


def _parm_names(args: dict) -> set[str]:
    """Parameter names a write call sets, from any of the setter tools' shapes."""
    names = {str(args["parm_name"])} if args.get("parm_name") else set()
    for key in ("parms", "parameters", "params"):
        if isinstance(args.get(key), dict):
            names |= {str(name) for name in args[key]}
    for item in args.get("nodes_and_parms") or []:
        if isinstance(item, dict):
            names |= _parm_names(item)
    return names


def _covers(set_name: str, planned: str) -> bool:
    """'size' sets 'sizex', and setting 'sizex' counts towards a planned 'size'."""
    if set_name == planned:
        return True
    longer, shorter = sorted((set_name, planned), key=len, reverse=True)
    return longer[:-1] == shorter and longer[-1:] in _COMPONENTS


class PlanLedger:
    def __init__(self, steps: list[LedgerStep], on_change: Callable[[], None] | None = None):
        self.steps = steps
        self._on_change = on_change
        self._lock = threading.RLock()

    # ── Construction / persistence ────────────────────────────────────
    @classmethod
    def from_plan(
        cls, plan: dict | None, on_change: Callable[[], None] | None = None
    ) -> PlanLedger | None:
        steps: list[LedgerStep] = []
        for phase in (plan or {}).get("phases") or []:
            if not isinstance(phase, dict):
                continue
            for raw in phase.get("steps") or []:
                if not isinstance(raw, dict) or not _clean(raw.get("action")):
                    continue
                deps = raw.get("dependency") or []
                deps = deps if isinstance(deps, list) else [deps]
                raw_parms = raw.get("parameters")
                parms = list(map(str, raw_parms))[:30] if isinstance(raw_parms, dict) else []
                steps.append(
                    LedgerStep(
                        step_id=str(raw.get("step") or len(steps) + 1),
                        phase=str(phase.get("phase") or "Execution"),
                        action=_clean(raw.get("action")),
                        node_type=_clean(raw.get("node_type")),
                        node_name=_clean(raw.get("node_name")),
                        node_path=_clean(raw.get("node_path")).rstrip("/"),
                        validation=_clean(raw.get("validation")),
                        depends_on=[str(d) for d in deps if str(d) not in {"", "0"}],
                        planned_parms=parms,
                        unset_parms=list(parms),
                    )
                )
        return cls(steps, on_change) if steps else None

    @classmethod
    def from_rows(
        cls, rows: list[dict], on_change: Callable[[], None] | None = None
    ) -> PlanLedger | None:
        names = LedgerStep.__dataclass_fields__
        steps = [LedgerStep(**{k: v for k, v in row.items() if k in names}) for row in rows]
        return cls(steps, on_change) if steps else None

    def to_rows(self) -> list[dict]:
        with self._lock:
            return [asdict(step) for step in self.steps]

    # ── Queries ───────────────────────────────────────────────────────
    def get(self, step_id: Any) -> LedgerStep | None:
        wanted = str(step_id).strip()
        return next((s for s in self.steps if s.step_id == wanted), None)

    def open_steps(self) -> list[LedgerStep]:
        return [s for s in self.steps if s.status not in _CLOSED]

    def next_step(self) -> LedgerStep | None:
        closed = {s.step_id for s in self.steps if s.status in _CLOSED}
        known = {s.step_id for s in self.steps}
        open_steps = self.open_steps()
        for step in open_steps:
            if all(d in closed or d not in known for d in step.depends_on):
                return step
        return open_steps[0] if open_steps else None

    def progress(self) -> tuple[int, int]:
        return len(self.steps) - len(self.open_steps()), len(self.steps)

    # ── Updates ───────────────────────────────────────────────────────
    def set_status(self, step_id: Any, status: str, evidence: str = "") -> LedgerStep | None:
        if status not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        with self._lock:
            step = self.get(step_id)
            if step is None:
                return None
            step.status = status
            step.evidence = str(evidence or "")[:300]
        self._changed()
        return step

    def observe_tool(self, tool: str, args: dict, result: dict, *, is_write: bool) -> list[str]:
        """Update steps from a tool result. Returns ids of the steps it completed."""
        status = result.get("status")
        if status not in {"ok", "error"}:
            return []
        touched = collect_paths(args) | collect_paths(result.get("data"))
        # create_node names its result by parent + name; the reply may omit the path.
        parent, name = str(args.get("parent_path") or "").rstrip("/"), str(args.get("name") or "")
        if parent and name:
            touched.add(f"{parent}/{name}")
        parms = _parm_names(args)
        completed: list[str] = []
        changed = False
        with self._lock:
            for step in self.steps:
                if step.status in _CLOSED:
                    continue
                phase = step.phase.lower()
                looked_at = status == "ok" and (
                    ("inspect" in phase and (not step.node_path or step.node_path in touched))
                    or (
                        "verify" in phase
                        and not step.unset_parms
                        and bool(step.node_path)
                        and step.node_path in touched
                    )
                )
                if looked_at:
                    step.status, step.evidence = "done", f"{tool} ok"
                elif is_write and self._matches(step, touched):
                    if status == "ok":
                        # A created node whose planned parameters are still at their
                        # defaults is not a finished step.
                        step.unset_parms = [
                            p for p in step.unset_parms if not any(_covers(n, p) for n in parms)
                        ]
                        if step.unset_parms:
                            step.status = "in_progress"
                            step.evidence = f"still to set: {', '.join(step.unset_parms[:8])}"
                        else:
                            step.status, step.evidence = "done", f"{tool} ok"
                    else:
                        step.status = "failed"
                        step.evidence = f"{tool}: {str(result.get('message') or '')[:160]}"
                else:
                    continue
                changed = True
                if step.status == "done":
                    completed.append(step.step_id)
        if changed:
            self._changed()
        return completed

    @staticmethod
    def _matches(step: LedgerStep, touched: set[str]) -> bool:
        if step.node_path:
            return step.node_path in touched
        return bool(step.node_name) and any(p.rsplit("/", 1)[-1] == step.node_name for p in touched)

    def confirm_existing(self, existing_paths: set[str]) -> None:
        """Close steps whose node exists although no tracked tool created it."""
        changed = False
        with self._lock:
            for step in self.steps:
                if step.status in {"pending", "in_progress", "failed"} and not step.unset_parms:
                    if step.node_path and step.node_path in existing_paths:
                        step.status, step.evidence, changed = "done", "node exists in scene", True
        if changed:
            self._changed()

    def reconcile(self, existing_paths: set[str]) -> None:
        """Re-open steps whose node is no longer in the scene (used when resuming)."""
        changed = False
        with self._lock:
            for step in self.steps:
                if step.status == "in_progress":
                    step.status, changed = "pending", True
                elif step.status == "done" and step.node_path.startswith("/obj/"):
                    if step.node_path not in existing_paths:
                        step.status = "pending"
                        step.evidence = "node missing on resume"
                        step.unset_parms = list(step.planned_parms)
                        changed = True
        if changed:
            self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    # ── Rendering ─────────────────────────────────────────────────────
    def render(self, max_steps: int = 20) -> str:
        with self._lock:
            done, total = self.progress()
            lines = [f"{LEDGER_TAG} {done}/{total} steps closed"]
            for step in self.steps[:max_steps]:
                line = f"{_MARKS[step.status]} {step.step_id}. {step.action[:90]}"
                if step.status in {"failed", "in_progress"} and step.evidence:
                    line += f"  ({step.evidence[:110]})"
                lines.append(line)
            upcoming = self.next_step()
            if upcoming is None:
                lines.append("All steps are closed. Verify the result, then report.")
            else:
                detail = f"NEXT: step {upcoming.step_id} — {upcoming.action[:160]}"
                if upcoming.node_path:
                    detail += f" | path: {upcoming.node_path}"
                if upcoming.validation:
                    detail += f" | check: {upcoming.validation[:120]}"
                lines.append(detail)
            return "\n".join(lines)


def lint_plan(
    ledger: PlanLedger,
    *,
    known_types: list[str],
    suggest: Callable[[str], list[str]],
    existing: Callable[[list[str]], set[str] | None],
) -> list[str]:
    """Find plan steps that cannot work as written, before any tool runs.

    Findings are advice for the model, never a block: a type missing from the schema
    may be a studio HDA.
    """

    def base(name: str) -> str:
        head, sep, tail = name.lower().rpartition("::")
        return head if sep and tail.replace(".", "").isdigit() else name.lower()

    known = {base(t) for t in known_types}
    # Namespaced types are often written without the namespace (labs::tree → tree).
    known |= {t.rsplit("::", 1)[-1] for t in known}
    problems: list[str] = []
    ids = {s.step_id for s in ledger.steps}
    planned_paths: set[str] = set()
    parents: dict[str, str] = {}
    for step in ledger.steps:
        node_type = base(step.node_type)
        if node_type and node_type not in known:
            options = suggest(node_type)
            problems.append(
                f"step {step.step_id}: node type '{step.node_type}' is not in Houdini's node list"
                + (f"; close matches: {', '.join(options)}" if options else "")
                + ". Call verify_node_type first (it may be a studio HDA)."
            )
        if step.node_path.count("/") > 2:
            parent = step.node_path.rsplit("/", 1)[0]
            if parent not in planned_paths:
                parents.setdefault(parent, step.step_id)
        planned_paths.add(step.node_path)
        missing = [d for d in step.depends_on if d not in ids]
        if missing or step.step_id in step.depends_on:
            problems.append(f"step {step.step_id}: depends on a step that is not in the plan")
    if parents:
        present = existing(list(parents))
        if present is not None:
            problems.extend(
                f"step {step_id}: its container {parent} does not exist and no earlier step "
                "creates it"
                for parent, step_id in parents.items()
                if parent not in present
            )
    return problems
