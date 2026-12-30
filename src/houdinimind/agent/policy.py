# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Tool policies and hooks.

Deterministic checks around every tool call. They hold no matter what the model
decides, which a rule written into the prompt cannot promise.

`<data_dir>/policies.json` lets a studio protect parts of a scene without code:

    {"rules": [{
        "id": "hero-is-locked",
        "tools": ["*"],
        "args": {"*": "/obj/HERO*"},
        "action": "deny",              // deny | confirm | warn
        "message": "HERO is approved. Work on a copy."
    }]}

A rule matches when the tool name matches any `tools` glob and every entry in
`args` matches. An `args` key of "*" is compared against every string argument.
Read-only tools are only checked by rules that set "include_reads": true.
Path rules cannot see inside code: `execute_python` needs a rule of its own.

Built in: overwriting a file or cache that already exists asks for confirmation.
"""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

ACTIONS = ("deny", "confirm", "warn")

# Arguments naming a location the tool writes to.
_OUTPUT_ARGS: dict[str, tuple[str, ...]] = {
    "export_geometry": ("file_path",),
    "bake_simulation": ("cache_dir",),
    "create_documentation_snapshot": ("output_path",),
    "convert_to_hda": ("save_path",),
    "convert_network_to_hda": ("save_path",),
    "create_hda_with_parameters": ("save_path",),
}


@dataclass(frozen=True)
class PolicyDecision:
    action: str = "allow"
    message: str = ""
    rule_id: str = ""


@dataclass(frozen=True)
class PolicyRule:
    rule_id: str
    tools: tuple[str, ...]
    args: dict[str, str]
    action: str
    message: str
    include_reads: bool = False

    def matches(self, tool: str, args: dict, *, is_read: bool) -> bool:
        if is_read and not self.include_reads:
            return False
        if not any(fnmatch.fnmatchcase(tool, pattern) for pattern in self.tools):
            return False
        for key, pattern in self.args.items():
            values = _strings(args if key == "*" else args.get(key))
            if not any(fnmatch.fnmatchcase(value, pattern) for value in values):
                return False
        return True


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _strings(item)]
    if isinstance(value, (list, tuple)):
        return [s for item in value for s in _strings(item)]
    return [] if value is None else [str(value)]


class ToolPolicy:
    def __init__(self, path: str = "", expand_path: Callable[[str], str] | None = None):
        self.path = path
        self.rules: list[PolicyRule] = []
        self.errors: list[str] = []
        self._expand = expand_path or os.path.expandvars
        self._pre_hooks: list[Callable[[str, dict], PolicyDecision | None]] = []
        self._post_hooks: list[Callable[[str, dict, dict], None]] = []
        self.reload()

    def reload(self) -> None:
        self.rules, self.errors = [], []
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw_rules = json.load(f).get("rules", [])
        except (OSError, ValueError, AttributeError) as exc:
            self._fail_closed(f"{self.path} could not be read: {exc}")
            return
        for index, raw in enumerate(raw_rules if isinstance(raw_rules, list) else [None]):
            if not isinstance(raw, dict):
                self._fail_closed(f"rule {index + 1} is not an object")
                continue
            rule_id = str(raw.get("id") or f"rule-{index + 1}")
            tools, args = raw.get("tools"), raw.get("args", {})
            action = str(raw.get("action", "")).lower()
            if (
                not isinstance(tools, list)
                or not tools
                or not isinstance(args, dict)
                or action not in ACTIONS
            ):
                self._fail_closed(f"rule '{rule_id}' is invalid")
                continue
            self.rules.append(
                PolicyRule(
                    rule_id=rule_id,
                    tools=tuple(str(t) for t in tools),
                    args={str(k): str(v) for k, v in args.items()},
                    action=action,
                    message=str(raw.get("message") or f"Blocked by policy '{rule_id}'."),
                    include_reads=bool(raw.get("include_reads", False)),
                )
            )

    def _fail_closed(self, error: str) -> None:
        """A protection rule that cannot be read must not silently stop protecting."""
        self.errors.append(error)
        self.rules.append(
            PolicyRule(
                rule_id="policy-file-error",
                tools=("*",),
                args={},
                action="confirm",
                message=f"Policy file problem ({error}). Confirm each change until it is fixed.",
            )
        )

    # ── Hooks ─────────────────────────────────────────────────────────
    def add_pre_hook(self, hook: Callable[[str, dict], PolicyDecision | None]) -> None:
        self._pre_hooks.append(hook)

    def add_post_hook(self, hook: Callable[[str, dict, dict], None]) -> None:
        self._post_hooks.append(hook)

    def run_post_hooks(self, tool: str, args: dict, result: dict) -> list[str]:
        problems = []
        for hook in self._post_hooks:
            try:
                hook(tool, args, result)
            except Exception as exc:
                problems.append(f"post hook {getattr(hook, '__name__', hook)!s}: {exc}")
        return problems

    # ── Evaluation ────────────────────────────────────────────────────
    def evaluate(self, tool: str, args: dict, *, is_read: bool = False) -> PolicyDecision:
        """Return the strictest decision among hooks, rules and built-in checks."""
        decisions = []
        for hook in self._pre_hooks:
            try:
                decision = hook(tool, args)
            except Exception as exc:
                decision = PolicyDecision("deny", f"Safety hook failed: {exc}", "hook-error")
            if decision is not None:
                decisions.append(decision)
        decisions.extend(
            PolicyDecision(rule.action, rule.message, rule.rule_id)
            for rule in self.rules
            if rule.matches(tool, args, is_read=is_read)
        )
        overwrite = self._overwrite_check(tool, args)
        if overwrite is not None:
            decisions.append(overwrite)
        for action in ACTIONS:
            for decision in decisions:
                if decision.action == action:
                    return decision
        return PolicyDecision()

    def _overwrite_check(self, tool: str, args: dict) -> PolicyDecision | None:
        for name in _OUTPUT_ARGS.get(tool, ()):
            raw = args.get(name)
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                path = self._expand(raw)
                exists = os.path.isfile(path) or (os.path.isdir(path) and bool(os.listdir(path)))
            except (OSError, ValueError):
                continue
            if exists:
                return PolicyDecision(
                    "confirm", f"{path} already exists and would be overwritten.", "overwrite"
                )
        return None
