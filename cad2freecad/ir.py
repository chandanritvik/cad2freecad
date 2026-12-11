# SPDX-License-Identifier: LGPL-2.1-or-later
"""Read access to a CADIR document: ids, order, dimensions and picks.

Field names follow https://github.com/cadmpeg/cadmpeg/blob/main/docs/cadir-v11.md
"""

import contextlib
import json
import re

from . import expr

SUPPORTED_IR = "11"


def kind(node):
    return node.get("kind") if isinstance(node, dict) else None


class Param:
    """One source parameter and how it reads in FreeCAD."""

    def __init__(self, raw):
        self.raw = raw
        self.id = raw["id"]
        self.name = raw.get("name") or ""
        self.comment = raw.get("comment") or ""
        owner = raw.get("owner") or {}
        self.user = not owner
        self.owner = owner.get("value")
        self.driven = kind(raw.get("definition")) == "driven"
        v = (raw.get("value") or {})
        self.value = v.get("value")
        k = raw.get("kind") or {}
        q = k.get("value") if k.get("kind") == "quantity" else None
        if isinstance(q, dict) and (q.get("mass") or q.get("time")):
            self.type, self.dim = "other", expr.NONE
        elif isinstance(q, dict):
            self.dim = (q.get("length", 0), q.get("angle", 0))
            self.type = {(1, 0): "length", (0, 1): "angle", (0, 0): "number"}.get(self.dim, "other")
        else:
            self.dim = expr.NONE
            self.type = k.get("kind") or "other"
        self.refs, self.text, self.dialect = self._expression(raw.get("definition") or {})
        self.fc = None        # address in the Parameters set, where it lives there
        self.formula = None   # FreeCAD text of its definition, where it is more than a number

    @staticmethod
    def _expression(definition):
        if definition.get("kind") != "expression":
            return [], None, None
        e = definition["value"]
        if e.get("kind") == "neutral":
            n = e["value"]
            if n.get("measures"):
                return [], None, None
            return [_ref(r) for r in n.get("refs", [])], n["text"], "neutral"
        if e.get("kind") == "source":
            refs, text = [], ""
            for t in e["value"].get("tokens", []):
                if t["kind"] == "text":
                    text += str(t["value"])
                else:
                    text += " $%d " % len(refs)
                    refs.append(_ref(t["value"]))
            return refs, text, kind(e["value"].get("dialect"))
        return [], None, None

    @property
    def units(self):
        """Default (length, angle) units of bare numbers in this parameter's text."""
        ln, an = "mm", "deg"
        for u in self.raw.get("unit") or []:
            if u.get("power") == 1 and u["symbol"] in expr.LENGTH:
                ln = u["symbol"]
            elif u.get("power") == 1 and u["symbol"] in expr.ANGLE:
                an = u["symbol"]
        return ln, an


def _ref(r):
    if isinstance(r, str):
        return r
    t = r.get("target", r)
    return t.get("value") if t.get("kind") == "parameter" else None


class Feature:
    def __init__(self, raw):
        self.raw = raw
        self.id = raw["id"]
        op = (raw.get("definition") or {}).get("operation")
        self.op = op.get("kind") if isinstance(op, dict) else str(op)
        self.value = op.get("value") if isinstance(op, dict) else None
        self.name = raw.get("name") or ""
        self.component = raw.get("component")
        s = raw.get("suppressed")
        self.suppressed = bool(s.get("value")) if kind(s) == "literal" else False

    @property
    def label(self):
        return self.name or self.op


class Model:
    def __init__(self, data):
        self.data = data
        d = data.get("design") or {}
        self.design = d
        self.features = {f["id"]: Feature(f) for f in d.get("features", [])}
        self.sketches = {s["id"]: s for s in d.get("sketches", [])}
        self.entities = {e["id"]: e for e in d.get("sketch_entities", [])}
        self.spatial_entities = {e["id"]: e for e in d.get("spatial_sketch_entities", [])}
        self.sketch_entities, self.sketch_constraints = {}, {}
        for e in d.get("sketch_entities", []):
            self.sketch_entities.setdefault(e["sketch"], []).append(e)
        for c in d.get("sketch_constraints", []):
            self.sketch_constraints.setdefault(c["sketch"], []).append(c)
        self.sketch_feature = {}
        for f in self.features.values():
            if f.op == "sketch":
                self.sketch_feature[f.value] = f
        self.params = {p["id"]: Param(p) for p in d.get("parameters", [])}
        self.names = [(self._ent(n[0]), (n[1] or {}).get("name")) for n in d.get("names", []) if n]
        m = data.get("model") or {}
        self.definitions = {p["id"]: p for p in m.get("product_definitions", [])}
        self.occurrences = {o["id"]: o for o in m.get("occurrences", [])}
        g = data.get("geometry") or {}
        self.bodies = g.get("bodies") or []
        self.geometry = g
        self._geo = {}
        self.steps = {}       # feature id -> states.Step, filled by the builder
        self.view = None      # the State that picks resolve in; None: the finished model
        self.order, self.rolled_back = self._timeline()

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as fh:
            return cls(json.load(fh))

    @staticmethod
    def _ent(e):
        return (e.get("kind"), e.get("value")) if isinstance(e, dict) else None

    def _timeline(self):
        """Features in build order, and the ids after the source's rollback marker."""
        order, after, seen = [], set(), set()
        containers = {}
        for c in self.design.get("containers", []):
            v = c.get("value", c)
            containers[v.get("id")] = v

        def walk(cid, inherited=False):
            c = containers.get(cid)
            if not c or cid in seen:
                return
            seen.add(cid)
            rollback = c.get("rollback") or {}
            at = rollback.get("value") if rollback.get("kind") in ("before", "after") else None
            at_id = at.get("value") if isinstance(at, dict) else at
            rolled = inherited or rollback.get("kind") == "start"
            for m in c.get("members", []):
                mid = m.get("value")
                if at_id == mid and rollback["kind"] == "before":
                    rolled = True
                if mid in containers:
                    walk(mid, rolled)
                elif mid in self.features and mid not in seen:
                    seen.add(mid)
                    order.append(self.features[mid])
                    if rolled:
                        after.add(mid)
                if at_id == mid and rollback["kind"] == "after":
                    rolled = True

        for s in self.design.get("scopes", []):
            for r in s.get("roots", []):
                walk(r)
        for cid, c in containers.items():
            if c.get("kind") == "timeline":
                walk(cid)
        return order, after

    # --- geometry arenas, indexed on demand (they can hold 100 000 records)
    @contextlib.contextmanager
    def at(self, state):
        """Look records up in `state` first."""
        old, self.view = self.view, state
        try:
            yield
        finally:
            self.view = old

    def geo(self, arena, ident):
        if self.view is not None:
            r = self.view.get(arena, ident)
            if r is not None:
                return r
        if arena not in self._geo:
            self._geo[arena] = {x["id"]: x for x in self.geometry.get(arena) or [] if isinstance(x, dict) and "id" in x}
        return self._geo[arena].get(ident)

    def surface_of_face(self, face_id):
        f = self.geo("faces", face_id)
        s = f and self.geo("surfaces", f.get("surface"))
        g = s and s.get("geometry")
        return g.get("value") if kind(g) == "solved" else None

    def point_of_vertex(self, vertex_id):
        v = self.geo("vertices", vertex_id)
        p = v and self.geo("points", v.get("point"))
        return p and p.get("position")

    def edge_geometry(self, edge_id):
        """(curve or None, start point or None, end point or None) of a stored edge."""
        e = self.geo("edges", edge_id)
        if not e:
            return None, None, None
        c = self.geo("curves", (e.get("carrier") or {}).get("curve"))
        g = c and c.get("geometry")
        ends = e.get("ends") or {}
        return (g.get("value") if kind(g) == "solved" else None,
                self.point_of_vertex(ends.get("start")), self.point_of_vertex(ends.get("end")))

    def faces_named(self, name):
        """Stored faces that carry the topological name `name`."""
        key = json.dumps(name, sort_keys=True)
        if not hasattr(self, "_named"):
            self._named = {}
            for ent, n in self.names:
                if ent and ent[0] == "face" and n:
                    self._named.setdefault(json.dumps(n, sort_keys=True), []).append(ent[1])
        return self._named.get(key, [])

    # --- dimensions
    def dim_value(self, dim):
        """Number (or flag) of a Dimension in canonical units; None where it is unstated."""
        if dim is None:
            return None
        if not isinstance(dim, dict):
            return dim
        k = dim.get("kind")
        if k == "literal":
            return dim.get("value")
        p = self.params.get(dim.get("value"))
        if p is None or p.value is None:
            return None
        if k == "negated":
            return (not p.value) if isinstance(p.value, bool) else -p.value
        return p.value

    def flag(self, dim):
        return bool(self.dim_value(dim))

    def dim_param(self, dim):
        return self.params.get(dim.get("value")) if kind(dim) in ("parameter", "negated") else None


def picks(selection):
    """The picks of a selection, or None where the decoder could not read them."""
    p = (selection or {}).get("picks") or {}
    if p.get("kind") == "named":
        return p.get("value") or []
    if p.get("kind") == "rule":
        r = p.get("value", p)
        if r.get("resolved") is not None:
            return r["resolved"]
    return None


def construction_picks(con):
    """Every pick that a construction (plane, axis, direction) is built from."""
    out = []
    for i in (con or {}).get("inputs") or []:
        ref = i.get("reference") or {}
        if ref.get("kind") == "picks":
            out += picks(ref.get("value")) or []
    return out


def identifier(name, taken):
    """A FreeCAD property name for a source parameter name."""
    n = re.sub(r"[^A-Za-z0-9_]", "_", name.strip()) or "p"
    if not n[0].isalpha():
        n = "p_" + n
    # A name FreeCAD's parser reads as a unit, constant or function ("Set.h") does not parse.
    if len(n) <= 3 or n.lower() in expr.FUNCTIONS or n.lower() in expr.CONSTANTS:
        if not re.fullmatch(r"d\d+", n):
            n += "_"
    base, i = n, 2
    while n in taken:
        n, i = "%s_%d" % (base, i), i + 1
    taken.add(n)
    return n
