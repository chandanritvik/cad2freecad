# SPDX-License-Identifier: LGPL-2.1-or-later
"""A small writer of CADIR documents, for features that no sample file covers."""

import json


def lit(v):
    return {"kind": "literal", "value": v}


def amount(v):
    return {"kind": "amount", "value": v if isinstance(v, dict) else lit(v)}


def named(*targets):
    return {"at": {"kind": "input"}, "picks": {"kind": "named", "value": list(targets)}}


def xyz(x, y, z):
    return {"x": float(x), "y": float(y), "z": float(z)}


XY = {"origin": xyz(0, 0, 0), "x_axis": xyz(1, 0, 0), "y_axis": xyz(0, 1, 0), "z_axis": xyz(0, 0, 1)}


class Doc:
    def __init__(self):
        self.design = {"features": [], "sketches": [], "sketch_entities": [], "sketch_constraints": [], "parameters": []}

    def feature(self, kind, value, name=None, **more):
        fid = "f%d" % len(self.design["features"])
        self.design["features"].append(dict({"id": fid, "name": name or "%s %s" % (kind, fid),
                                             "definition": {"operation": {"kind": kind, "value": value}}}, **more))
        return fid

    def parameter(self, name, value, text=None, refs=(), length=1, owner=None):
        pid = "p_" + name
        self.design["parameters"].append({
            "id": pid, "name": name, "kind": {"kind": "quantity", "value": {"length": length, "mass": 0, "angle": 0, "time": 0}},
            "owner": {"kind": "feature", "value": owner} if owner else None, "unit": [{"symbol": "mm", "power": 1}], "value": {"kind": "number", "value": value},
            "definition": {"kind": "expression", "value": {"kind": "neutral", "value": {
                "text": text or "%r[mm]" % value, "refs": [{"target": {"kind": "parameter", "value": r}} for r in refs], "measures": []}}}})
        return {"kind": "parameter", "value": pid}

    def sketch(self, curves, frame=XY, relations=()):
        sid = "s%d" % len(self.design["sketches"])
        self.design["sketches"].append({"id": sid, "plane": {"kind": "placed", "inputs": [], "resolved": frame}})
        for i, c in enumerate(curves):
            self.design["sketch_entities"].append({"id": "%se%d" % (sid, i), "sketch": sid, "roles": [], "definition": {"kind": "free", "value": c}})
        for i, r in enumerate(relations):
            self.design["sketch_constraints"].append({"id": "%sc%d" % (sid, i), "sketch": sid, "relation": r})
        self.feature("sketch", sid)
        return sid

    def rectangle(self, x0, y0, x1, y1, **more):
        p = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        return self.sketch([line(p[i], p[(i + 1) % 4]) for i in range(4)], **more)

    def extrude(self, sid, length, op=None, **more):
        boolean = {"kind": "apply", "op": {"kind": op}, "targets": {"kind": "all"}} if op else {"kind": "new_body"}
        v = {"profile": named({"target": {"kind": "sketch", "value": sid}}), "direction": {"kind": "profile_normal"},
             "origin": {"kind": "profile_plane"}, "span": {"kind": "between", "start": {"kind": "at_origin"}, "end": amount(length)},
             "output": {"body": {"kind": "solid"}, "boolean": boolean}}
        v.update(more)
        return self.feature("extrude", v)

    def dump(self, path):
        ids = [{"kind": "feature", "value": f["id"]} for f in self.design["features"]]
        self.design["scopes"] = [{"roots": ["t"]}]
        self.design["containers"] = [{"kind": "ordered", "value": {"id": "t", "kind": "timeline", "members": ids, "rollback": {"kind": "end"}}}]
        with open(path, "w") as fh:
            json.dump({"ir_version": "11", "design": self.design, "geometry": {}, "model": {}}, fh)


def line(a, b):
    uv = lambda p: {"u": float(p[0]), "v": float(p[1])}
    return {"kind": "line", "value": {"start": uv(a), "end": uv(b)}}


def circle(c, r):
    return {"kind": "circle", "value": {"center": {"u": float(c[0]), "v": float(c[1])}, "radius": float(r)}}
