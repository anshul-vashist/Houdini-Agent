"""A small working stand-in for `hou`: nodes, wiring and enough geometry to be measured.

Only box, grid, scatter and copytopoints make geometry. Calls off the main thread raise, as
that is what freezes the real Houdini. Anything not modelled here is a MagicMock.
"""

import os
import threading
from unittest.mock import MagicMock


class Error(Exception):
    pass


class OperationFailed(Error):
    pass


def _check_thread():
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("hou was used off the main thread")


class Vector3(tuple):
    def __new__(cls, *xyz):
        return super().__new__(cls, xyz[0] if len(xyz) == 1 else xyz)

    def __mul__(self, transform):
        return Vector3(a + b for a, b in zip(self, transform, strict=True))


class _Named:
    def __init__(self, name, category=None):
        self._name, self._category = name, category

    def name(self):
        return self._name

    def category(self):
        return self._category

    def definition(self):
        return None

    def nameWithCategory(self):
        return f"{self._category.name()}/{self._name}"


class _Point:
    def __init__(self, number, position):
        self._number, self.xyz = number, position

    def number(self):
        return self._number


class _Vertex:
    def __init__(self, point):
        self._point = point

    def point(self):
        return self._point


class _Prim:
    def __init__(self, kind, points):
        self._kind, self._points = kind, points

    def type(self):
        return _Named(self._kind)

    def vertices(self):
        return [_Vertex(p) for p in self._points]


class Geometry:
    def __init__(self, faces=(), loose=(), attributes=None):
        self._points, self._prims = [], []
        for face in faces:
            made = [_Point(len(self._points) + i, xyz) for i, xyz in enumerate(face)]
            self._points += made
            self._prims.append(_Prim("Polygon", made))
        self._points += [_Point(len(self._points) + i, xyz) for i, xyz in enumerate(loose)]
        self._attributes = attributes or {}

    def points(self):
        return self._points

    def prims(self):
        return self._prims

    def pointFloatAttribValues(self, name):
        if name == "P":
            return [value for point in self._points for value in point.xyz]
        return self._attributes[name]

    def findPointAttrib(self, name):
        return name if name in self._attributes else None

    def boundingBox(self):
        columns = list(zip(*(p.xyz for p in self._points), strict=True))
        box = MagicMock()
        box.minvec.return_value = [min(c) for c in columns]
        box.maxvec.return_value = [max(c) for c in columns]
        return box


class Node:
    def __init__(self, parent, name, kind):
        self._parent, self._name, self._kind = parent, name, kind
        self._children, self._inputs, self._parms = [], [], {}
        self._display = parent is None or not parent._children or kind == "geo"
        self.offset = (0.0, 0.0, 0.0)

    def path(self):
        return "/" if self._parent is None else f"{self._parent.path().rstrip('/')}/{self._name}"

    def name(self):
        return self._name

    def parent(self):
        return self._parent

    def type(self):
        depth = self.path().count("/")
        category = "Manager" if depth < 2 else ("Object" if depth == 2 else "Sop")
        return _Named(self._kind, _Named(category))

    def children(self):
        _check_thread()
        return tuple(self._children)

    def allSubChildren(self, *_args, **_kw):
        return tuple(n for c in self.children() for n in (c, *c.allSubChildren()))

    def createNode(self, kind, name=None, **_kw):
        _check_thread()
        node = Node(self, name or f"{kind}1", kind)
        self._children.append(node)
        return node

    def parm(self, name):
        parm = MagicMock()
        parm.set = lambda value: self._parms.__setitem__(name, value)
        parm.eval = lambda: self._parms.get(name, 0)
        return parm

    def setInput(self, index, source, _output=0):
        _check_thread()
        self._inputs += [None] * (index + 1 - len(self._inputs))
        self._inputs[index] = source

    def inputs(self):
        return tuple(self._inputs)

    def outputs(self):
        return tuple(n for n in self._parent._children if self in n._inputs)

    def errors(self):
        return ("Syntax error",) if "BROKEN" in str(self._parms.get("snippet", "")) else ()

    def warnings(self):
        return ()

    def setDisplayFlag(self, on):
        if on:
            for sibling in self._parent._children:
                sibling._display = False
        self._display = bool(on)

    def setRenderFlag(self, _on):
        pass

    def isDisplayFlagSet(self):
        return self._display

    def isObjectDisplayed(self):
        return self._display

    def displayNode(self):
        return next((c for c in self._children if c._display), None)

    def worldTransform(self):
        return self.offset

    def geometry(self):
        _check_thread()
        if self.errors():
            raise OperationFailed("The attempted operation failed.")
        sources = [n.geometry() for n in self._inputs if n is not None]
        if self._kind == "box":
            return Geometry(faces=[[(0, 0, 0), (1, 0, 0), (1, 1, 0)]])
        if self._kind == "grid":
            return Geometry(faces=[[(-5, 0, -5), (5, 0, -5), (5, 0, 5)]])
        if self._kind == "scatter":
            return Geometry(loose=[(i, 0, 0) for i in range(self._parms.get("npts", 10))])
        if self._kind == "copytopoints" and len(sources) == 2:
            shape = [[p.xyz for p in prim._points] for prim in sources[0].prims()]
            return Geometry(
                faces=[
                    [tuple(a + b for a, b in zip(xyz, at.xyz, strict=True)) for xyz in face]
                    for at in sources[1].points()
                    for face in shape
                ]
            )
        return sources[0] if sources else Geometry()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return MagicMock()


_root = Node(None, "", "root")
_obj = _root.createNode("obj", "obj")
_state = {"path": "untitled.hip", "frame": 1}


def node(path):
    _check_thread()
    current = _root
    for part in path.strip("/").split("/"):
        if part:
            current = next((c for c in current._children if c._name == part), None)
        if current is None:
            return None
    return current


def frame():
    return _state["frame"]


def setFrame(number):
    _check_thread()
    _state["frame"] = number


def isUIAvailable():
    return bool(os.environ.get("FAKE_HOUDINI_UI"))


def applicationVersionString():
    return "21.0.440"


class hipFile:
    @staticmethod
    def clear(suppress_save_prompt=False):
        _obj._children.clear()

    @staticmethod
    def hasUnsavedChanges():
        return False

    @staticmethod
    def addEventCallback(_callback):
        pass

    @staticmethod
    def setName(path):
        _state["path"] = path

    @staticmethod
    def path():
        return _state["path"]

    @staticmethod
    def save(path=None):
        _state["path"] = (path or _state["path"]) + "nc"  # as an Apprentice licence does
        with open(_state["path"], "w", encoding="utf-8") as f:
            f.write("scene")


class text:
    @staticmethod
    def expandString(value):
        _check_thread()
        return value.replace("$HIP", os.path.dirname(_state["path"]))


def __getattr__(name):
    if name.startswith("__"):
        raise AttributeError(name)
    return MagicMock()
