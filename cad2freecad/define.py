# SPDX-License-Identifier: LGPL-2.1-or-later
"""Make a rebuilt sketch hold its shape when one of its numbers is edited.

A sketch that is left partly free moves where FreeCAD's solver pleases: an edit of one
dimension shifts unrelated lines, and taking it back does not bring them back. So, after the
source's own relations:

1. dimensions whose curves the decoder could not read are matched by their value, where
   only one measurement of the sketch has it;
2. lines that are level or upright, and curves that meet smoothly, are told to stay so;
3. whatever is still free gets a plain dimension at its present value.
"""

import math
import time

import FreeCAD as App
import Part
import Sketcher

V = App.Vector
C = Sketcher.Constraint
START, END, CENTER = 1, 2, 3
MAX_GEOMETRY = 400       # beyond this, solving takes too long
MAX_MATCHED = 150


def moved(obj, before):
    worst = 0.0
    for a, b in zip(before, obj.Geometry):
        for attr in ("StartPoint", "EndPoint", "Center"):
            if hasattr(a, attr) and hasattr(b, attr):
                worst = max(worst, (getattr(a, attr) - getattr(b, attr)).Length)
        if hasattr(a, "Radius"):
            worst = max(worst, abs(a.Radius - b.Radius))
    return worst


def add(obj, before, constraints, end=None):
    """Add those of `constraints` that say something new. Returns how many stayed."""
    if not constraints or obj.DoF == 0:
        return 0
    end = end or time.monotonic() + 8
    first = obj.ConstraintCount
    obj.addConstraint(constraints)
    ok = False
    for _ in range(8):
        ok = obj.solve() == 0
        bad = sorted({i - 1 for k in ("RedundantConstraints", "PartiallyRedundantConstraints", "ConflictingConstraints", "MalformedConstraints")
                      for i in getattr(obj, k) if i - 1 >= first}, reverse=True)
        if not bad:
            break
        for i in bad:
            obj.delConstraint(i)
    if ok and moved(obj, before) < 1e-5:
        return obj.ConstraintCount - first
    for i in reversed(range(first, obj.ConstraintCount)):
        obj.delConstraint(i)
    obj.solve()
    if moved(obj, before) > 1e-7:
        restore(obj, before)
    if len(constraints) == 1 or time.monotonic() > end:
        return 0
    half = len(constraints) // 2
    return add(obj, before, constraints[:half], end) + add(obj, before, constraints[half:], end)


def restore(obj, before):
    """Put the geometry back where the source has it, leaving flags and constraints alone."""
    flags = [obj.getConstruction(i) for i in range(len(before))]
    obj.Geometry = [g.copy() for g in before]
    for i, f in enumerate(flags):
        if obj.getConstruction(i) != f:
            obj.toggleConstruction(i)
    obj.solve()


def _ends(g):
    return isinstance(g, (Part.LineSegment, Part.ArcOfCircle, Part.ArcOfEllipse, Part.BSplineCurve))


def _relations(obj):
    """Level and upright lines, and smooth meetings of lines and arcs."""
    out, ends = [], {}
    for i, g in enumerate(obj.Geometry):
        if isinstance(g, Part.LineSegment):
            d = g.EndPoint - g.StartPoint
            if abs(d.y) < 1e-7 * d.Length:
                out.append(C("Horizontal", i))
            elif abs(d.x) < 1e-7 * d.Length:
                out.append(C("Vertical", i))
        if isinstance(g, (Part.LineSegment, Part.ArcOfCircle)):
            for pos, p in ((START, g.StartPoint), (END, g.EndPoint)):
                ends.setdefault((round(p.x, 5), round(p.y, 5)), []).append((i, pos, g))
    for meet in ends.values():
        if len(meet) == 2 and meet[0][0] != meet[1][0] and any(isinstance(m[2], Part.ArcOfCircle) for m in meet):
            t = [m[2].tangent(m[2].FirstParameter if m[1] == START else m[2].LastParameter)[0] for m in meet]
            if abs(t[0].cross(t[1]).z) < 1e-6:
                out.append(C("Tangent", meet[0][0], meet[0][1], meet[1][0], meet[1][1]))
    return out


def _sizes(obj):
    out = []
    for i, g in enumerate(obj.Geometry):
        if isinstance(g, (Part.Circle, Part.ArcOfCircle)):
            out.append(C("Radius", i, g.Radius))
    for i, g in enumerate(obj.Geometry):
        if isinstance(g, Part.LineSegment):
            out.append(C("Distance", i, g.length()))
    return out


def _from_origin(i, pos, p):
    out = []
    for v, axis in ((p.x, "DistanceX"), (p.y, "DistanceY")):
        if abs(v) < 1e-7:
            out.append(C("PointOnObject", i, pos, -2 if axis == "DistanceX" else -1))
        elif v > 0:
            out.append(C(axis, -1, 1, i, pos, v))
        else:
            out.append(C(axis, i, pos, -1, 1, -v))
    return out


def _points(obj):
    for i, g in enumerate(obj.Geometry):
        if isinstance(g, Part.Point):
            yield i, START, V(g.X, g.Y, 0)
        elif isinstance(g, (Part.Circle, Part.Ellipse)):
            yield i, CENTER, g.Center
        elif _ends(g):
            yield i, START, g.StartPoint
            yield i, END, g.EndPoint
            if isinstance(g, Part.ArcOfCircle):
                yield i, CENTER, g.Center


def _places(obj):
    seen, out = set(), []
    for i, pos, p in _points(obj):
        key = (round(p.x, 6), round(p.y, 6))
        if key not in seen:
            seen.add(key)
            out += _from_origin(i, pos, p)
    return out


def hold(obj, before):
    """Take up the freedom that is left. Returns the number of added constraints."""
    if not 0 < len(before) <= MAX_GEOMETRY:
        return 0
    obj.solve()
    n = 0
    for stage in (_relations, _sizes, _places):
        n += add(obj, before, stage(obj))
    return n


# --- dimensions known by value only ------------------------------------------

def _measurements(obj, value):
    """Constraints that would measure `value` somewhere in the sketch, the usual ones first."""
    near = lambda v: abs(v - value) < 1e-5 * max(1.0, value)
    out = []
    gs = obj.Geometry
    for i, g in enumerate(gs):
        if isinstance(g, (Part.Circle, Part.ArcOfCircle)):
            if near(2 * g.Radius):
                out.append(C("Diameter", i, 2 * g.Radius))
            if near(g.Radius):
                out.append(C("Radius", i, g.Radius))
        elif isinstance(g, Part.LineSegment) and near(g.length()):
            out.append(C("Distance", i, g.length()))
    lines = [(i, g, (g.EndPoint - g.StartPoint).normalize()) for i, g in enumerate(gs) if isinstance(g, Part.LineSegment)]
    for k, (i, g, d) in enumerate(lines):
        for j, h, e in lines[:k]:
            if abs(d.cross(e).z) < 1e-7 and near(abs((g.StartPoint - h.StartPoint).cross(e).z)):
                out.append(C("Distance", i, START, j, value))
    centres = [(i, CENTER, g.Center) for i, g in enumerate(gs) if isinstance(g, (Part.Circle, Part.ArcOfCircle))]
    centres += [(i, START, V(g.X, g.Y, 0)) for i, g in enumerate(gs) if isinstance(g, Part.Point)]
    for k, (i, a, p) in enumerate(centres):
        for j, b, q in centres[:k]:
            out += _between((i, a, p), (j, b, q), near)
        for j, h, e in lines:
            if near(abs((p - h.StartPoint).cross(e).z)):
                out.append(C("Distance", i, a, j, value))
    for i, a, p in _points(obj):
        out += _between((-1, 1, V(0, 0, 0)), (i, a, p), near)
    return out


def _between(a, b, near):
    out = []
    d = b[2] - a[2]
    for v, name in ((d.x, "DistanceX"), (d.y, "DistanceY")):
        if near(abs(v)):
            x, y = (a, b) if v > 0 else (b, a)
            out.append(C(name, x[0], x[1], y[0], y[1], abs(v)))
    if near(d.Length) and abs(d.x) > 1e-7 and abs(d.y) > 1e-7:
        out.append(C("Distance", a[0], a[1], b[0], b[1], d.Length))
    return out


def _angles(obj, value):
    out = []
    lines = [(i, g) for i, g in enumerate(obj.Geometry) if isinstance(g, Part.LineSegment)]
    if len(lines) > 40:
        return []
    for k, (i, g) in enumerate(lines):
        for j, h in lines[:k]:
            for a, p in ((i, START), (i, END)):
                for b, q in ((j, START), (j, END)):
                    if (obj.getPoint(a, p) - obj.getPoint(b, q)).Length > 1e-6:
                        continue
                    u = (g.EndPoint - g.StartPoint) * (1 if p == START else -1)
                    w = (h.EndPoint - h.StartPoint) * (1 if q == START else -1)
                    m = math.atan2(u.cross(w).z, u.dot(w))
                    if abs(abs(m) - value) < 1e-6:
                        out.append(C("Angle", a, p, b, q, m) if m > 0 else C("Angle", b, q, a, p, -m))
    return out


def match(obj, before, wanted):
    """Find the places of dimensions that are known by value only. `wanted` is [(key, value,
    True for an angle)]. Yields (key, index of the constraint) for each that fits in one
    place: another fits too only if it says the same."""
    if not 0 < len(before) <= MAX_MATCHED:
        return
    obj.solve()
    for key, value, angle in wanted:
        if value <= 1e-6 or obj.DoF == 0:
            continue
        options = _angles(obj, value) if angle else _measurements(obj, value)
        if not options or len(options) > 24:
            continue
        kept = None
        for c in options:
            if kept is None:
                if add(obj, before, [c]):
                    kept = obj.ConstraintCount - 1
            elif obj.DoF and add(obj, before, [c]):
                # It also fits here, independently: which one is meant cannot be told.
                obj.delConstraint(obj.ConstraintCount - 1)
                obj.delConstraint(kept)
                obj.solve()
                kept = None
                break
        if kept is not None:
            yield key, kept
