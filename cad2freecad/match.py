# SPDX-License-Identifier: LGPL-2.1-or-later
"""Find, in a rebuilt shape, the face or edge that a source pick means.

The source and FreeCAD number their topology differently, so a pick is found by
geometry: its recorded witness, or the surfaces of the faces that name it.
"""

import FreeCAD as App
import Part

from .ir import kind
from .sketch import vec

TOL = 1e-3
ANG = 1e-4


def on_surface(face, s):
    """True where `face` lies on the stored surface `s`."""
    g = face.Surface
    k = s["kind"]
    if k == "plane" and isinstance(g, Part.Plane):
        n = vec(s["normal"])
        return n.cross(g.Axis).Length < ANG and abs((g.Position - vec(s["origin"])).dot(n)) < TOL
    if k == "cylinder" and isinstance(g, Part.Cylinder):
        a = vec(s["axis"])
        return (a.cross(g.Axis).Length < ANG and abs(g.Radius - s["radius"]) < TOL
                and (g.Center - vec(s["origin"])).cross(a).Length < TOL)
    if k == "cone" and isinstance(g, Part.Cone):
        a = vec(s["axis"])
        half = s.get("half_angle", s.get("semi_angle"))
        return (a.cross(g.Axis).Length < ANG and (g.Apex - vec(s["origin"])).cross(a).Length < TOL
                and (half is None or abs(abs(g.SemiAngle) - abs(half)) < 1e-3))
    if k == "sphere" and isinstance(g, Part.Sphere):
        c = s.get("center") or s.get("origin")
        return abs(g.Radius - s["radius"]) < TOL and (g.Center - vec(c)).Length < TOL
    if k == "torus" and isinstance(g, Part.Toroid):
        c = s.get("center") or s.get("origin")
        return (abs(g.MajorRadius - s["major_radius"]) < TOL and abs(g.MinorRadius - s["minor_radius"]) < TOL
                and (g.Center - vec(c)).Length < TOL)
    return False


def distance(shape, p):
    return shape.distToShape(Part.Vertex(p))[0]


class Matcher:
    def __init__(self, model, shape, body=None):
        self.model = model
        self.shape = shape
        self.faces = shape.Faces
        self.edges = shape.Edges
        self._adj = None

    # --- faces
    def faces_of_surface(self, s):
        return [i for i, f in enumerate(self.faces) if on_surface(f, s)]

    def _named_faces(self, name):
        out = set()
        for fid in self.model.faces_named(name):
            s = self.model.surface_of_face(fid)
            if s:
                out.update(self.faces_of_surface(s))
        return out

    def pick_faces(self, pick):
        """Indices of the faces that `pick` means; empty where it cannot be told."""
        w = pick.get("witness") or {}
        found = set()
        if w.get("surface"):
            found.update(self.faces_of_surface(w["surface"]))
        t = pick.get("target") or {}
        if not found and t.get("kind") == "entity":
            found.update(self._named_faces(t["value"]))
        if not found:
            for r in pick.get("resolved") or []:
                if r.get("kind") == "face":
                    s = self.model.surface_of_face(r["value"])
                    if s:
                        found.update(self.faces_of_surface(s))
        if len(found) > 1 and w.get("point"):
            p = vec(w["point"])
            near = [i for i in found if distance(self.faces[i], p) < TOL]
            if near:
                return near
        return sorted(found)

    # --- edges
    def adjacency(self):
        if self._adj is None:
            self._adj = {}
            for fi, f in enumerate(self.faces):
                for e in f.Edges:
                    self._adj.setdefault(e.hashCode(), []).append((e, fi))
        return self._adj

    def faces_of_edge(self, i):
        e = self.edges[i]
        return {fi for x, fi in self.adjacency().get(e.hashCode(), []) if x.isSame(e)}

    def pick_edges(self, pick):
        w = pick.get("witness") or {}
        found = []
        if w.get("point"):
            found = self._at(vec(w["point"]), vec(w["direction"]) if w.get("direction") else None)
        if not found:
            found = self._by_names((pick.get("target") or {}))
        if not found:
            for r in pick.get("resolved") or []:
                if r.get("kind") == "edge":
                    found += [i for i in self._stored(r["value"]) if i not in found]
        return found

    def _at(self, p, direction=None):
        out = []
        for i, e in enumerate(self.edges):
            if e.Degenerated or distance(e, p) > TOL:
                continue
            if direction is not None and direction.Length > 0.5:
                try:
                    t = e.tangentAt(e.Curve.parameter(p))
                    if t.cross(direction).Length > 0.02:
                        continue
                except Exception:
                    pass
            out.append(i)
        return out

    def _by_names(self, target):
        """SolidWorks names an edge by its two faces, and where those meet more than
        once, by the faces at its ends."""
        if target.get("kind") != "entity":
            return []
        n = target["value"]
        if kind(n) != "bounded":
            return []
        v = n["value"]
        sides = [self._named_faces(f) for f in v.get("faces") or []]
        if len(sides) != 2 or not sides[0] or not sides[1]:
            return []
        found = []
        for i in range(len(self.edges)):
            fs = self.faces_of_edge(i)
            if len(fs) == 2 and any(a in sides[0] and b in sides[1] for a, b in (tuple(fs), tuple(fs)[::-1])):
                found.append(i)
        ends = set()
        for f in v.get("ends") or []:
            ends |= self._named_faces(f)
        if len(found) > 1 and ends:
            def touches(i):
                return sum(any(distance(self.faces[f], vx.Point) < TOL for f in ends) for vx in self.edges[i].Vertexes)
            best = max(touches(i) for i in found)
            if best:
                found = [i for i in found if touches(i) == best]
        return found

    def _stored(self, edge_id):
        curve, a, b = self.model.edge_geometry(edge_id)
        if not curve:
            return []
        if curve["kind"] == "line" and a and b:
            return self._at((vec(a) + vec(b)) * 0.5, vec(curve["direction"]))
        if curve["kind"] in ("circle",) and curve.get("center"):
            c = vec(curve["center"])
            return [i for i, e in enumerate(self.edges) if not e.Degenerated and isinstance(e.Curve, Part.Circle)
                    and abs(e.Curve.Radius - curve["radius"]) < TOL and (e.Curve.Center - c).Length < TOL]
        return []

    def coplanar_faces(self, placement):
        """Planar faces in the plane of `placement`, the largest first."""
        z = placement.Rotation.multVec(App.Vector(0, 0, 1))
        o = placement.Base
        out = [(f.Area, i) for i, f in enumerate(self.faces) if isinstance(f.Surface, Part.Plane)
               and z.cross(f.Surface.Axis).Length < ANG and abs((f.Surface.Position - o).dot(z)) < 1e-5]
        return [i for _, i in sorted(out, reverse=True)]
