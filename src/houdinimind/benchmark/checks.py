# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Benchmark scene checks.

Each check measures the finished scene; none asks a model. A check has three outcomes:
passed, failed, or error when it could not be carried out. An error never counts as a pass.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Callable
from typing import Any

import hou

MAX_PRIMS = 200_000


def _base_type(node: Any) -> str:
    """'labs::tree::2.0' → 'labs::tree', 'scatter::2.0' → 'scatter'."""
    name = node.type().name()
    head, sep, tail = name.rpartition("::")
    return head if sep and tail.replace(".", "").isdigit() else name


class Scene:
    """What the artist would see: the display output of every visible object."""

    def __init__(self) -> None:
        self._frame = 0  # nothing cooked yet

    def nodes(self) -> list[Any]:
        return list(hou.node("/obj").allSubChildren(True, False))

    def outputs(self, frame: int | None = None) -> list[tuple[Any, Any]]:
        """(geometry, world transform) per visible geo object, at `frame`."""
        if frame is not None or self._frame == 0:
            self._advance(int(frame or 1))
        return self._cook()

    def _cook(self) -> list[tuple[Any, Any]]:
        found = []
        for obj in self.nodes():
            if (
                obj.type().category().name() != "Object"
                or _base_type(obj) != "geo"
                or not obj.isObjectDisplayed()
            ):
                continue
            sop = obj.displayNode()
            try:
                geometry = sop.geometry() if sop is not None else None
            except hou.OperationFailed:
                geometry = None  # a node with an error shows nothing
            if geometry is not None:
                found.append((geometry, obj.worldTransform()))
        return found

    def _advance(self, frame: int) -> None:
        # Simulations must cook every frame in order, starting at the first.
        start = self._frame if self._frame <= frame else 1
        for number in range(start, frame + 1):
            hou.setFrame(number)
            self._cook()
        self._frame = frame

    def bounds(self, frame: int | None = None) -> tuple[list[float], list[float]] | None:
        low, high = [float("inf")] * 3, [float("-inf")] * 3
        for geometry, transform in self.outputs(frame):
            if len(geometry.prims()) == 0 and len(geometry.points()) == 0:
                continue
            box = geometry.boundingBox()
            a, b = box.minvec(), box.maxvec()
            for x in (a[0], b[0]):
                for y in (a[1], b[1]):
                    for z in (a[2], b[2]):
                        corner = hou.Vector3(x, y, z) * transform
                        for axis in range(3):
                            low[axis] = min(low[axis], corner[axis])
                            high[axis] = max(high[axis], corner[axis])
        return None if low[0] > high[0] else (low, high)

    def positions(self, frame: int | None = None) -> list[tuple[float, ...]]:
        return [tuple(geometry.pointFloatAttribValues("P")) for geometry, _t in self.outputs(frame)]


def _is_volume(prim: Any) -> bool:
    return prim.type().name() in {"VDB", "Volume"}


def _volume_has_content(prim: Any) -> bool:
    if prim.type().name() == "VDB":
        return prim.activeVoxelCount() > 0
    return prim.volumeMax() > 0


def count_pieces(geometry: Any) -> int:
    """Separate pieces: each packed primitive is one, other prims join through shared points."""
    prims = geometry.prims()
    if len(prims) > MAX_PRIMS:
        raise RuntimeError(f"{len(prims)} primitives are too many to count pieces")
    parent: dict[int, int] = {}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    packed = 0
    for prim in prims:
        if prim.type().name().startswith("Packed"):
            packed += 1
            continue
        points = [vertex.point().number() for vertex in prim.vertices()]
        for number in points:
            parent.setdefault(number, number)
        for number in points[1:]:
            parent[root(number)] = root(points[0])
    return packed + sum(1 for i in parent if root(i) == i)


# ── Checks ────────────────────────────────────────────────────────────
# Each returns (passed, what was measured).
def _no_errors(scene: Scene, _spec: dict) -> tuple[bool, str]:
    scene.outputs()  # errors only appear once a node has cooked
    broken = [f"{n.path()}: {n.errors()[0]}"[:160] for n in scene.nodes() if n.errors()]
    return not broken, "; ".join(broken[:3]) or "none"


def _node_type(scene: Scene, spec: dict) -> tuple[bool, str]:
    names = [_base_type(n) for n in scene.nodes()]
    hits = [n for n in names if any(fnmatch.fnmatchcase(n, p) for p in spec["types"])]
    return len(hits) >= int(spec.get("min", 1)), f"{len(hits)} found"


def _node_exists(_scene: Scene, spec: dict) -> tuple[bool, str]:
    exists = hou.node(spec["path"]) is not None
    return exists, "present" if exists else "missing"


def _wired(_scene: Scene, spec: dict) -> tuple[bool, str]:
    node = hou.node(spec["node"])
    if node is None:
        return False, f"{spec['node']} is missing"
    inputs = node.inputs()
    index = int(spec["input"])
    source = inputs[index] if index < len(inputs) else None
    path = source.path() if source is not None else "nothing"
    return path == spec["from"], f"input {index} comes from {path}"


def _bounds(scene: Scene, spec: dict) -> tuple[bool, str]:
    box = scene.bounds(spec.get("frame"))
    if box is None:
        return False, "no geometry is displayed"
    size = [round(b - a, 3) for a, b in zip(*box, strict=True)]
    ok = all(
        want is None or abs(have - want) <= float(spec["tolerance"])
        for have, want in zip(size, spec["size"], strict=True)
    )
    return ok, f"size {size}"


def _on_ground(scene: Scene, spec: dict) -> tuple[bool, str]:
    box = scene.bounds(spec.get("frame"))
    if box is None:
        return False, "no geometry is displayed"
    return abs(box[0][1]) <= float(spec["tolerance"]), f"lowest point y={box[0][1]:.3f}"


def _in_range(value: int, spec: dict) -> bool:
    return spec.get("min", 0) <= value <= spec.get("max", float("inf"))


def _points(scene: Scene, spec: dict) -> tuple[bool, str]:
    total = sum(len(g.points()) for g, _t in scene.outputs(spec.get("frame")))
    return _in_range(total, spec), f"{total} points"


def _pieces(scene: Scene, spec: dict) -> tuple[bool, str]:
    total = sum(count_pieces(g) for g, _t in scene.outputs(spec.get("frame")))
    return _in_range(total, spec), f"{total} pieces"


def _attribute(scene: Scene, spec: dict) -> tuple[bool, str]:
    name = spec["name"]
    for geometry, _t in scene.outputs(spec.get("frame")):
        if geometry.findPointAttrib(name) is None:
            continue
        if "min" not in spec:
            return True, "present"
        values = geometry.pointFloatAttribValues(name)
        if not values:
            return False, "present but has no points"
        low, high = min(values), max(values)
        slack = float(spec.get("tolerance", 0.0))
        ok = abs(low - spec["min"]) <= slack and abs(high - spec["max"]) <= slack
        return ok, f"{low:.3f} to {high:.3f}"
    return False, "missing"


def _volumes(scene: Scene, spec: dict) -> tuple[bool, str]:
    volumes = [p for g, _t in scene.outputs(spec.get("frame")) for p in g.prims() if _is_volume(p)]
    filled = sum(_volume_has_content(p) for p in volumes)
    return filled >= int(spec.get("min", 1)), f"{len(volumes)} volumes, {filled} not empty"


def _animated(scene: Scene, spec: dict) -> tuple[bool, str]:
    first, last = spec["frames"]
    before, box_before = scene.positions(first), scene.bounds()
    after, box_after = scene.positions(last), scene.bounds()
    if box_before is None and box_after is None:
        return False, "no geometry is displayed"
    # Volumes move without moving their point, so the bounds are compared as well.
    moved = before != after or box_before != box_after
    return moved, f"{'changes' if moved else 'identical'} between frames {first} and {last}"


CHECKS: dict[str, Callable[[Scene, dict], tuple[bool, str]]] = {
    "animated": _animated,
    "attribute": _attribute,
    "bounds": _bounds,
    "no_errors": _no_errors,
    "node_exists": _node_exists,
    "node_type": _node_type,
    "on_ground": _on_ground,
    "pieces": _pieces,
    "points": _points,
    "volumes": _volumes,
    "wired": _wired,
}


def describe(spec: dict) -> str:
    details = ", ".join(f"{k}={v}" for k, v in spec.items() if k != "check")
    return f"{spec['check']}({details})" if details else spec["check"]


def run_checks(specs: list[dict]) -> list[dict]:
    scene = Scene()
    results: dict[int, dict] = {}
    # Errors of a simulation only show once its frames have cooked, so look for them last.
    order = sorted(range(len(specs)), key=lambda i: specs[i]["check"] == "no_errors")
    for index in order:
        spec = specs[index]
        try:
            passed, measured = CHECKS[spec["check"]](scene, spec)
            outcome = "passed" if passed else "failed"
        except Exception as exc:
            outcome, measured = "error", f"{type(exc).__name__}: {exc}"[:300]
        results[index] = {"check": describe(spec), "outcome": outcome, "measured": measured}
    return [results[i] for i in range(len(specs))]
