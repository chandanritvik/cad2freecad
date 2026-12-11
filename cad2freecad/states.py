# SPDX-License-Identifier: LGPL-2.1-or-later
"""The exact geometry that the source file holds after each feature.

Both formats keep the solid as it was after every step, as differences from one state to
the next. This module puts the states together, says which bodies each feature changed,
and has cadmpeg write those bodies as B-rep that FreeCAD can load. It needs no FreeCAD.

A record keeps its id through all states, so a body can be followed through the history.
"""

import json

FINAL = "(finished)"   # in place of a feature id: the current geometry

ARENAS = ("bodies", "regions", "shells", "faces", "loops", "coedges", "edges", "vertices", "points",
          "surfaces", "curves", "subds", "pcurves", "procedural_surfaces", "procedural_curves")
KIND = {"body": "bodies", "region": "regions", "shell": "shells", "face": "faces", "loop": "loops", "coedge": "coedges",
        "edge": "edges", "vertex": "vertices", "point": "points", "surface": "surfaces", "curve": "curves", "subd": "subds",
        "pcurve": "pcurves", "procedural_surface": "procedural_surfaces", "procedural_curve": "procedural_curves"}
MAX_RECORDS = 40_000_000   # states times records: beyond this, memory would run out
MAX_FACES = 60_000         # faces of all body versions together


class State:
    """One composed state: {arena: {id: record}}, the names of its entities, and the
    component that owns each body."""

    def __init__(self, arenas, names, owners):
        self.arenas, self.names, self.owners = arenas, names, owners
        self._faces = None

    def get(self, arena, ident):
        return self.arenas[arena].get(ident)

    @property
    def faces(self):
        """{body id: its face records}"""
        if self._faces is None:
            region = {r["id"]: r.get("body") for r in self.arenas["regions"].values()}
            shell = {s["id"]: region.get(s.get("region")) for s in self.arenas["shells"].values()}
            self._faces = {b: [] for b in self.arenas["bodies"]}
            for f in self.arenas["faces"].values():
                self._faces.setdefault(shell.get(f.get("shell")), []).append(f)
        return self._faces


class StateBook:
    """The states of a model, by the feature they follow."""

    def __init__(self, model):
        self.model = model
        self.after = {}     # feature id -> State
        self.why = None     # why there are none
        design = model.design
        owners = {b: d["id"] for d in (model.data.get("model") or {}).get("product_definitions", []) for b in d.get("bodies") or []}
        current = State({a: {r["id"]: r for r in model.geometry.get(a) or [] if "id" in r} for a in ARENAS},
                        _names(design.get("names")), owners)
        self.current = current
        evals = {}
        for e in design.get("evaluations") or []:
            at = (e.get("of") or {}).get("value") or {}
            target = at.get("value") if isinstance(at, dict) else None
            if (e.get("of") or {}).get("kind") == "state" and at.get("kind") == "after" and (target or {}).get("kind") == "feature" \
                    and e.get("content") and e.get("status") == "current" and self._active(e):
                evals[e["id"]] = (e, target["value"])
        size = sum(len(v) for v in current.arenas.values())
        if not evals:
            self.why = "the file holds no intermediate geometry that can be read"
        elif size * len(evals) > MAX_RECORDS:
            self.why = "the model is too large to follow its geometry step by step"
            return
        done = {}
        for start in evals:
            chain = []
            at = start
            while at in evals and at not in done and at not in chain:
                chain.append(at)
                base = evals[at][0]["content"]["base"]
                at = base.get("value") if base.get("kind") == "evaluation" else base.get("kind")
            if at == "current":
                state = current
            elif at == "empty":
                state = State({a: {} for a in ARENAS}, {}, {})
            else:
                state = done.get(at)
            for ident in reversed(chain):
                state = self._apply(state, evals[ident][0]["content"]["delta"]) if state else None
                done[ident] = state
        for ident, (_, fid) in evals.items():
            if done.get(ident):
                self.after[fid] = done[ident]
        last = self._last_shaping()
        if last and last not in self.after:
            self.after[last] = current

    def _active(self, e):
        c = e.get("configuration")
        active = {s.get("active_configuration") for s in self.model.design.get("scopes") or []} - {None}
        return c is None or not active or c in active

    def _last_shaping(self):
        """The feature whose result is the current geometry."""
        for s in self.model.design.get("scopes") or []:
            for c in s.get("current") or []:
                at = (c.get("at") or {}).get("value") or {}
                if at.get("kind") == "feature":
                    i = next((k for k, f in enumerate(self.model.order) if f.id == at["value"]), None)
                    if i is not None:
                        return self._shaping(self.model.order[:i + 1])
        return self._shaping([f for f in self.model.order if f.id not in self.model.rolled_back])

    @staticmethod
    def _shaping(features):
        for f in reversed(features):
            if not stateless(f):
                return f.id
        return None

    @staticmethod
    def _apply(base, delta):
        out = dict(base.arenas)
        touched = {}
        for r in delta.get("removed") or []:
            a = KIND.get(r.get("kind"))
            if a:
                touched.setdefault(a, dict(out[a])).pop(r.get("value"), None)
        for a, records in (delta.get("records") or {}).items():
            if a in out and records:
                d = touched.setdefault(a, dict(out[a]))
                for r in records:
                    if "id" in r:
                        d[r["id"]] = r
        out.update(touched)
        names = base.names
        if delta.get("names"):
            names = dict(names)
            for key, name in _names(delta["names"]).items():
                if name is None:
                    names.pop(key, None)
                else:
                    names[key] = name
        owners = base.owners
        if delta.get("owners"):
            owners = dict(owners)
            owners.update(_pairs(delta["owners"]))
        return State(out, names, owners)

    def steps(self):
        """{feature id: Step} in build order. A step starts at the last known state, so
        where a state is missing, the next step also holds the changes before it."""
        out = {}
        before = State({a: {} for a in ARENAS}, {}, {})
        for f in self.model.order:
            if stateless(f) or f.id in self.model.rolled_back:
                continue
            after = self.after.get(f.id)
            if after is not None:
                out[f.id] = Step(before, after)
                before = after
        return out


def _pairs(m):
    """A map of the format, which writes maps with structured keys as lists of pairs."""
    return list(m.items()) if isinstance(m, dict) else [tuple(p) for p in m]


def _names(m):
    out = {}
    for k, v in _pairs(m or []):
        if isinstance(k, dict):
            out[(k.get("kind"), k.get("value"))] = (v or {}).get("name") if v is not None else None
    return out


def stateless(f):
    return f.suppressed or f.op in ("sketch", "spatial_sketch", "datum", "spreadsheet", "decal", "template_instance")


class Step:
    """What one feature did to the bodies."""

    def __init__(self, before, after):
        self.before, self.after = before, after
        b, a = before.faces, after.faces
        self.gone = [i for i in b if i not in a and i is not None]
        self.new = [i for i in a if i not in b and i is not None]
        self.changed = [i for i in a if i in b and i is not None and self._differs(b[i], a[i])]

    def _differs(self, old, new):
        if len(old) != len(new):
            return True
        if old is new:
            return False
        mine = {f["id"]: f for f in old}
        for f in new:
            g = mine.get(f["id"])
            if g is None or (g is not f and g != f):
                return True
            s = f.get("surface")
            if self.before.get("surfaces", s) is not self.after.get("surfaces", s):
                return True
            for l in _loops(f):
                x, y = self.before.get("loops", l), self.after.get("loops", l)
                if x is not y and x != y:
                    return True
        return False


def _loops(face):
    loops = face.get("loops") or {}
    if isinstance(loops.get("loops"), list):
        return loops["loops"]
    return ([loops["outer"]] if loops.get("outer") else []) + list(loops.get("inner") or [])


# --- writing body versions ---------------------------------------------------

def extract(state, body_ids):
    """{arena: [records]} of the bodies and all they reach."""
    want = set(body_ids)
    keep = {a: {} for a in ARENAS}
    queue = []

    def add(arena, ident):
        if ident not in keep[arena]:
            r = state.get(arena, ident)
            if r is not None:
                keep[arena][ident] = r
                queue.append(r)

    where = {}
    for b in want:
        add("bodies", b)
        for f in state.faces.get(b, []):
            add("faces", f["id"])
    arenas = [(a, state.arenas[a]) for a in ARENAS if a not in ("bodies", "faces")]

    def walk(n):
        if isinstance(n, str):
            hit = where.get(n)
            if hit is None:
                hit = next((a for a, d in arenas if n in d), "")
                where[n] = hit
            if hit:
                add(hit, n)
        elif isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    while queue:
        walk(queue.pop())
    return {a: list(d.values()) for a, d in keep.items()}


def document(model, geometry):
    """A CADIR document that holds geometry only."""
    src = model.data
    out = {k: src[k] for k in ("ir_version", "units", "tolerances", "source") if k in src}
    out["geometry"] = geometry
    return out


def versions(model, book):
    """Yields (feature id, body id, True for a solid, document) for every body version, the finished bodies
    last. Each gets a document of its own: in a shared one, shapes could not be told apart
    after the conversion."""
    todo = [(fid, b, step.after) for fid, step in book.steps().items() for b in step.new + step.changed if step.after.faces.get(b)]
    todo += [(FINAL, b, book.current) for b in book.current.arenas["bodies"] if book.current.faces.get(b)]
    if sum(len(st.faces[b]) for _, b, st in todo) > MAX_FACES:
        book.why = "the model is too large to follow its geometry step by step"
        return
    for fid, b, state in todo:
        yield fid, b, state.get("bodies", b).get("kind") == "solid", document(model, extract(state, [b]))


def dump(doc, path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
