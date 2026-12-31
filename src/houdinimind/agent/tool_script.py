# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Programmatic tool calling.

Runs a short Python-syntax script whose only side effects are HoudiniMind tool
calls. One model round-trip can then create twenty nodes in a loop or scan a
hundred parameters and return one line, instead of paying for a round per call
and carrying every intermediate result in context.

The script is *interpreted* from its AST, never passed to exec/eval. There are no
imports, no attribute access beyond a method allow-list, no file or `hou` access.
Every tool call goes through the injected `call_tool`, so schema validation,
policies, confirmation prompts and caching apply exactly as for a direct call.
"""

from __future__ import annotations

import ast
import math
import operator
import time
from collections.abc import Callable
from typing import Any


class ToolScriptError(Exception):
    """A script was rejected or failed. `line` points at the offending line."""

    def __init__(self, message: str, line: int | None = None):
        self.line = line
        super().__init__(f"line {line}: {message}" if line else message)


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Return(Exception):
    def __init__(self, value: Any):
        self.value = value


_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}
_COMPARE_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
_METHODS: dict[type, frozenset[str]] = {
    str: frozenset(
        "split rsplit strip lstrip rstrip lower upper title replace startswith endswith "
        "join find count splitlines isdigit".split()
    ),
    list: frozenset("append extend insert pop remove index count sort reverse copy".split()),
    dict: frozenset("get items keys values pop setdefault update copy".split()),
    set: frozenset("add discard union intersection difference copy".split()),
    tuple: frozenset("index count".split()),
}
_MATH = {
    name: getattr(math, name)
    for name in (
        "sin cos tan asin acos atan atan2 sqrt floor ceil radians degrees hypot log log2 log10 "
        "exp fabs pi tau"
    ).split()
}
_MAX_INT_BITS = 256


class ToolScriptRunner:
    """Interpret one script with hard limits on steps, tool calls, time and size."""

    def __init__(
        self,
        call_tool: Callable[[str, dict], dict],
        tool_params: dict[str, list[str]],
        *,
        max_steps: int = 50_000,
        max_tool_calls: int = 150,
        max_seconds: float = 180.0,
        max_collection: int = 20_000,
        is_cancelled: Callable[[], bool] | None = None,
    ):
        self._call_tool = call_tool
        self._tool_params = tool_params
        self._max_steps = max_steps
        self._max_tool_calls = max_tool_calls
        self._max_seconds = max_seconds
        self._max_collection = max_collection
        self._is_cancelled = is_cancelled or (lambda: False)
        self._builtins: dict[str, Callable[..., Any]] = {
            "abs": abs,
            "all": all,
            "any": any,
            "bool": bool,
            "dict": dict,
            "enumerate": lambda it, start=0: list(enumerate(it, start)),
            "float": float,
            "int": int,
            "len": len,
            "list": list,
            "max": max,
            "min": min,
            "print": self._print,
            "range": self._range,
            "reversed": lambda it: list(reversed(it)),
            "round": round,
            "set": set,
            "sorted": lambda it, reverse=False: sorted(it, reverse=reverse),
            "str": str,
            "sum": sum,
            "tuple": tuple,
            "zip": lambda *its: list(zip(*its, strict=False)),
        }
        self._reset()

    def _reset(self) -> None:
        self._steps = 0
        self._deadline = 0.0
        self._vars: dict[str, Any] = {}
        self._output: list[str] = []
        self.calls: list[dict[str, Any]] = []

    # ── Public API ────────────────────────────────────────────────────
    def run(self, code: str) -> dict[str, Any]:
        """Execute `code`. Returns {output, result, calls}; raises ToolScriptError."""
        self._reset()
        if len(code or "") > 20_000:
            raise ToolScriptError("script is longer than 20000 characters")
        try:
            tree = ast.parse(code or "")
        except SyntaxError as exc:
            raise ToolScriptError(f"syntax error: {exc.msg}", exc.lineno) from exc
        except (ValueError, RecursionError, MemoryError) as exc:
            raise ToolScriptError(f"script could not be parsed: {exc}") from exc
        self._deadline = time.monotonic() + self._max_seconds
        try:
            self._block(tree.body)
            result = self._vars.get("result")
        except _Return as ret:
            result = ret.value
        except (_Break, _Continue):
            raise ToolScriptError("break/continue outside a loop") from None
        except RecursionError:
            raise ToolScriptError("expression is nested too deeply") from None
        return {"output": "\n".join(self._output), "result": result, "calls": self.calls}

    @property
    def output(self) -> str:
        return "\n".join(self._output)

    # ── Limits ────────────────────────────────────────────────────────
    def _tick(self, node: ast.AST) -> None:
        self._steps += 1
        line = getattr(node, "lineno", None)
        if self._steps > self._max_steps:
            raise ToolScriptError(f"exceeded {self._max_steps} steps (infinite loop?)", line)
        if self._steps % 64 == 0:
            self._check_time(line)

    def _check_time(self, line: int | None) -> None:
        if self._is_cancelled():
            raise ToolScriptError("cancelled by user", line)
        if time.monotonic() > self._deadline:
            raise ToolScriptError(f"exceeded {self._max_seconds:.0f}s time limit", line)

    def _guard(self, value: Any, node: ast.AST) -> Any:
        line = getattr(node, "lineno", None)
        if isinstance(value, (str, list, tuple, dict, set)):
            limit = self._max_collection * (10 if isinstance(value, str) else 1)
            if len(value) > limit:
                raise ToolScriptError("value grew too large", line)
        elif isinstance(value, int) and value.bit_length() > _MAX_INT_BITS:
            raise ToolScriptError("integer grew too large", line)
        return value

    def _range(self, *args: int) -> range:
        values = range(*args)
        if len(values) > self._max_collection:
            raise ValueError(f"range is limited to {self._max_collection} items")
        return values

    def _print(self, *args: Any) -> None:
        if sum(len(line) for line in self._output) < 8000:
            self._output.append(" ".join(str(a) for a in args)[:2000])

    # ── Statements ────────────────────────────────────────────────────
    def _block(self, body: list[ast.stmt]) -> None:
        for stmt in body:
            self._statement(stmt)

    def _statement(self, node: ast.stmt) -> None:
        self._tick(node)
        if isinstance(node, ast.Expr):
            self._eval(node.value)
        elif isinstance(node, ast.Assign):
            value = self._eval(node.value)
            for target in node.targets:
                self._assign(target, value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            self._assign(node.target, self._eval(node.value))
        elif isinstance(node, ast.AugAssign):
            current = self._eval(node.target)
            self._assign(node.target, self._binary(node, node.op, current, self._eval(node.value)))
        elif isinstance(node, ast.If):
            self._block(node.body if self._eval(node.test) else node.orelse)
        elif isinstance(node, ast.For):
            self._for(node)
        elif isinstance(node, ast.While):
            self._while(node)
        elif isinstance(node, ast.Pass):
            return
        elif isinstance(node, ast.Break):
            raise _Break
        elif isinstance(node, ast.Continue):
            raise _Continue
        elif isinstance(node, ast.Return):
            raise _Return(self._eval(node.value) if node.value else None)
        else:
            raise ToolScriptError(f"{type(node).__name__} is not supported", node.lineno)

    def _for(self, node: ast.For) -> None:
        # Snapshot the iterable so a body that appends to it cannot loop forever.
        for item in list(self._iterable(node.iter)):
            self._tick(node)
            self._assign(node.target, item)
            try:
                self._block(node.body)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse)

    def _while(self, node: ast.While) -> None:
        while self._eval(node.test):
            self._tick(node)
            try:
                self._block(node.body)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse)

    def _assign(self, target: ast.expr, value: Any) -> None:
        self._guard(value, target)
        if isinstance(target, ast.Name):
            if target.id in self._tool_params or target.id in self._builtins:
                raise ToolScriptError(
                    f"cannot assign to reserved name '{target.id}'", target.lineno
                )
            self._vars[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            values = self._protect(target, lambda: list(value))
            if len(values) != len(target.elts):
                raise ToolScriptError("wrong number of values to unpack", target.lineno)
            for element, item in zip(target.elts, values, strict=True):
                self._assign(element, item)
        elif isinstance(target, ast.Subscript):
            container = self._eval(target.value)
            if not isinstance(container, (list, dict)):
                raise ToolScriptError("item assignment needs a list or dict", target.lineno)
            key = self._eval(target.slice)
            self._protect(target, lambda: container.__setitem__(key, value))
            self._guard(container, target)
        else:
            raise ToolScriptError("unsupported assignment target", target.lineno)

    # ── Expressions ───────────────────────────────────────────────────
    def _protect(self, node: ast.AST, fn: Callable[[], Any]) -> Any:
        """Run a primitive operation, turning Python errors into script errors."""
        try:
            return fn()
        except ToolScriptError:
            raise
        except Exception as exc:
            raise ToolScriptError(
                f"{type(exc).__name__}: {exc}", getattr(node, "lineno", None)
            ) from exc

    def _iterable(self, node: ast.expr) -> Any:
        value = self._eval(node)
        if not isinstance(value, (list, tuple, dict, set, str, range)) and not hasattr(
            value, "__iter__"
        ):
            raise ToolScriptError(f"{type(value).__name__} is not iterable", node.lineno)
        return value

    def _eval(self, node: ast.expr) -> Any:
        self._tick(node)
        handler = getattr(self, f"_eval_{type(node).__name__}", None)
        if handler is None:
            raise ToolScriptError(f"{type(node).__name__} is not supported", node.lineno)
        return self._guard(handler(node), node)

    def _eval_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def _eval_Name(self, node: ast.Name) -> Any:
        if node.id in self._vars:
            return self._vars[node.id]
        raise ToolScriptError(f"name '{node.id}' is not defined", node.lineno)

    def _eval_List(self, node: ast.List) -> list:
        return [self._eval(e) for e in node.elts]

    def _eval_Tuple(self, node: ast.Tuple) -> tuple:
        return tuple(self._eval(e) for e in node.elts)

    def _eval_Set(self, node: ast.Set) -> set:
        items = [self._eval(e) for e in node.elts]
        return self._protect(node, lambda: set(items))

    def _eval_Dict(self, node: ast.Dict) -> dict:
        if any(k is None for k in node.keys):
            raise ToolScriptError("dict unpacking is not supported", node.lineno)
        pairs = [
            (self._eval(k), self._eval(v)) for k, v in zip(node.keys, node.values, strict=True) if k
        ]
        return self._protect(node, lambda: dict(pairs))

    def _eval_BinOp(self, node: ast.BinOp) -> Any:
        return self._binary(node, node.op, self._eval(node.left), self._eval(node.right))

    def _binary(self, node: ast.AST, op: ast.operator, left: Any, right: Any) -> Any:
        fn = _BIN_OPS.get(type(op))
        line = getattr(node, "lineno", None)
        if fn is None:
            raise ToolScriptError(f"operator {type(op).__name__} is not supported", line)
        if isinstance(op, ast.Pow):
            if not all(isinstance(v, (int, float)) for v in (left, right)) or abs(right) > 64:
                raise ToolScriptError("exponent must be a number between -64 and 64", line)
        if isinstance(op, ast.Mult):
            for seq, n in ((left, right), (right, left)):
                if isinstance(seq, (str, list, tuple)) and isinstance(n, int):
                    if len(seq) * n > self._max_collection:
                        raise ToolScriptError("value grew too large", line)
        if isinstance(op, ast.Mod) and isinstance(left, str):
            raise ToolScriptError("use an f-string instead of % formatting", line)
        return self._protect(node, lambda: fn(left, right))

    def _eval_UnaryOp(self, node: ast.UnaryOp) -> Any:
        fn = _UNARY_OPS.get(type(node.op))
        if fn is None:
            raise ToolScriptError(
                f"operator {type(node.op).__name__} is not supported", node.lineno
            )
        value = self._eval(node.operand)
        return self._protect(node, lambda: fn(value))

    def _eval_BoolOp(self, node: ast.BoolOp) -> Any:
        stop_on = isinstance(node.op, ast.Or)
        value: Any = None
        for expr in node.values:
            value = self._eval(expr)
            if bool(value) is stop_on:
                return value
        return value

    def _eval_Compare(self, node: ast.Compare) -> bool:
        left = self._eval(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = self._eval(comparator)
            fn = _COMPARE_OPS[type(op)]
            if not self._protect(node, lambda fn=fn, a=left, b=right: fn(a, b)):
                return False
            left = right
        return True

    def _eval_IfExp(self, node: ast.IfExp) -> Any:
        return self._eval(node.body if self._eval(node.test) else node.orelse)

    def _eval_Subscript(self, node: ast.Subscript) -> Any:
        container = self._eval(node.value)
        if isinstance(node.slice, ast.Slice):
            parts = [
                self._eval(p) if p is not None else None
                for p in (node.slice.lower, node.slice.upper, node.slice.step)
            ]
            return self._protect(node, lambda: container[slice(*parts)])
        key = self._eval(node.slice)
        return self._protect(node, lambda: container[key])

    def _eval_JoinedStr(self, node: ast.JoinedStr) -> str:
        out = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
                continue
            assert isinstance(part, ast.FormattedValue)
            value = self._eval(part.value)
            spec = self._eval_JoinedStr(part.format_spec) if part.format_spec else ""
            if len(spec) > 8:
                raise ToolScriptError("format spec is too long", node.lineno)
            if part.conversion == 114:  # !r
                value = repr(value)
            out.append(self._protect(node, lambda v=value, s=spec: format(v, s)))
        return "".join(out)

    def _comprehension(self, node: Any, emit: Callable[[], None]) -> None:
        # Comprehension targets are scoped to the comprehension, as in Python.
        saved = dict(self._vars)

        def walk(depth: int) -> None:
            if depth == len(node.generators):
                emit()
                return
            gen = node.generators[depth]
            for item in list(self._iterable(gen.iter)):
                self._tick(node)
                self._assign(gen.target, item)
                if all(self._eval(cond) for cond in gen.ifs):
                    walk(depth + 1)

        try:
            walk(0)
        finally:
            self._vars = saved

    def _eval_ListComp(self, node: ast.ListComp) -> list:
        out: list = []
        self._comprehension(node, lambda: out.append(self._eval(node.elt)))
        return out

    def _eval_GeneratorExp(self, node: ast.GeneratorExp) -> list:
        out: list = []
        self._comprehension(node, lambda: out.append(self._eval(node.elt)))
        return out

    def _eval_SetComp(self, node: ast.SetComp) -> set:
        out: set = set()
        self._comprehension(node, lambda: out.add(self._eval(node.elt)))
        return out

    def _eval_DictComp(self, node: ast.DictComp) -> dict:
        out: dict = {}
        self._comprehension(
            node, lambda: out.__setitem__(self._eval(node.key), self._eval(node.value))
        )
        return out

    def _eval_Attribute(self, node: ast.Attribute) -> Any:
        if isinstance(node.value, ast.Name) and node.value.id == "math" and node.attr in _MATH:
            return _MATH[node.attr]
        raise ToolScriptError(f"attribute '.{node.attr}' is not available", node.lineno)

    def _eval_Call(self, node: ast.Call) -> Any:
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        ):
            raise ToolScriptError("argument unpacking is not supported", node.lineno)
        func = node.func
        if isinstance(func, ast.Name) and func.id in self._tool_params:
            return self._tool(node, func.id, node.args, check=True)
        if isinstance(func, ast.Name) and func.id == "attempt":
            if not node.args or not isinstance(node.args[0], ast.Constant):
                raise ToolScriptError("attempt() needs a tool name string first", node.lineno)
            return self._tool(node, str(node.args[0].value), node.args[1:], check=False)

        args = [self._eval(a) for a in node.args]
        kwargs = {str(k.arg): self._eval(k.value) for k in node.keywords}
        if isinstance(func, ast.Name):
            fn = self._builtins.get(func.id)
            if fn is None:
                raise ToolScriptError(
                    f"'{func.id}' is not a known tool or allowed function", node.lineno
                )
            return self._protect(node, lambda: fn(*args, **kwargs))
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id == "math":
                fn = self._eval_Attribute(func)
                return self._protect(node, lambda: fn(*args))
            owner = self._eval(func.value)
            allowed = _METHODS.get(type(owner), frozenset())
            if func.attr not in allowed:
                raise ToolScriptError(
                    f"method '.{func.attr}()' is not available on {type(owner).__name__}",
                    node.lineno,
                )
            value = self._protect(node, lambda: getattr(owner, func.attr)(*args, **kwargs))
            self._guard(owner, node)
            return list(value) if isinstance(owner, dict) and func.attr in _DICT_VIEWS else value
        raise ToolScriptError("unsupported call", node.lineno)

    def _tool(self, node: ast.Call, name: str, positional: list[ast.expr], *, check: bool) -> Any:
        if name not in self._tool_params:
            raise ToolScriptError(f"unknown tool '{name}'", node.lineno)
        if len(self.calls) >= self._max_tool_calls:
            raise ToolScriptError(f"exceeded {self._max_tool_calls} tool calls", node.lineno)
        names = self._tool_params[name]
        if len(positional) > len(names):
            raise ToolScriptError(f"{name}() takes at most {len(names)} arguments", node.lineno)
        args = {names[i]: self._eval(expr) for i, expr in enumerate(positional)}
        for keyword in node.keywords:
            args[str(keyword.arg)] = self._eval(keyword.value)
        self._check_time(node.lineno)
        result = self._call_tool(name, args)
        if not isinstance(result, dict):
            result = {"status": "ok", "message": "", "data": result}
        status = str(result.get("status") or "ok")
        self.calls.append(
            {
                "tool": name,
                "args": args,
                "status": status,
                "message": str(result.get("message") or "")[:200],
            }
        )
        if check and status in {"error", "cancelled"}:
            raise ToolScriptError(f"{name} failed: {result.get('message', '')}", node.lineno)
        return result


_DICT_VIEWS = frozenset({"items", "keys", "values"})
