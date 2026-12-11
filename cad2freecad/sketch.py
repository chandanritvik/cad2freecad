# SPDX-License-Identifier: LGPL-2.1-or-later
"""Rebuild a decoded sketch as a live Sketcher object."""

import math

import FreeCAD as App
import Part
import Sketcher

from . import define
from .ir import kind

V = App.Vector
START, END, CENTER = 1, 2, 3
ORIGIN, H_AXIS, V_AXIS = (-1, 1), (-1, 0), (-2, 0)
TOL = 1e-6


def vec(p):
    return V(p["u"], p["v"], 0) if "u" in p else V(p["x"], p["y"], p["z"])


def frame_placement(f):
    """Placement of a FrameValue or PlaneValue."""
    if "z_axis" in f:
        x, z = vec(f["x_axis"]), vec(f["z_axis"])
    else:
        x, z = vec(f["x_axis"]), vec(f["normal"])
    y = z.cross(x)
    o = vec(f["origin"])
    return App.Placement(App.Matrix(x.x, y.x, z.x, o.x, x.y, y.y, z.y, o.y, x.z, y.z, z.z, o.z, 0, 0, 0, 1))


def placed(shape, placement):
    s = shape.copy()
    s.Placement = placement.multiply(s.Placement)
    return s


class SketchRec:
    """A built sketch and where each source entity went."""

    def __init__(self, obj, sketch_id):
        self.obj = obj
        self.id = sketch_id
        self.geo = {}       # curve entity id -> geometry index
        self.curve = {}     # curve entity id -> PlanarCurve value
        self.points = {}    # point entity id -> V
        self.locus = {}     # point entity id -> (geometry index, position)
        self.links = []     # groups of curve ends that share one source point
        self.notes = []
        self.constraints = 0
        self.matched = 0    # dimensions found by their value
        self.held = 0       # constraints that the source does not have
        self.dimensions = 0
        self.skipped = {}   # reason -> count


def _curve(entity):
    d = entity["definition"]
    if d["kind"] == "free":
        return d["value"]
    return d.get("value", d).get("solved") if isinstance(d.get("value", d), dict) else None


def part_curve(c):
    k, v = c["kind"], c.get("value")
    z = V(0, 0, 1)
    if k == "line":
        a, b = vec(v["start"]), vec(v["end"])
        return Part.LineSegment(a, b) if (a - b).Length > 1e-7 else None
    if k == "circle":
        return Part.Circle(vec(v["center"]), z, v["radius"])
    if k == "arc":
        return Part.ArcOfCircle(Part.Circle(vec(v["center"]), z, v["radius"]), v["start"], v["end"])
    if k == "ellipse":
        r, major, ce = v["radii"], vec(v["major"]), vec(v["center"])
        if r[0] < r[1]:  # FreeCAD wants the long axis first
            return None
        e = Part.Ellipse(ce + major * r[0], ce + V(-major.y, major.x, 0) * r[1], ce)
        return Part.ArcOfEllipse(e, *v["range"]) if v.get("range") else e
    if k == "nurbs":
        rows = v.get("poles") or {}
        rows = rows.get("points") or [] if isinstance(rows, dict) else rows
        knots = v.get("knots") or []
        if not rows or not knots or v.get("periodic"):
            return None
        weights = [r["weight"] for r in rows] if "weight" in rows[0] else None
        poles = [r.get("point") or r.get("position") or r for r in rows]
        distinct, mult = [], []
        for t in knots:
            if distinct and abs(t - distinct[-1]) < 1e-12:
                mult[-1] += 1
            else:
                distinct.append(t)
                mult.append(1)
        b = Part.BSplineCurve()
        b.buildFromPolesMultsKnots([vec(p) for p in poles], mult, distinct, False, v["degree"], weights)
        return b
    return None


def build_sketch(model, obj, sketch_id, bind, want_points=False, unplaced=()):
    """Fill the Sketcher object `obj`. `bind(target, prop, dim, sign, scale)` ties a
    dimension to its source parameter. `unplaced`: parameters of the sketch that no
    relation uses, as far as the decoder could read them."""
    rec = SketchRec(obj, sketch_id)
    curves, missing = [], {}
    for e in model.sketch_entities.get(sketch_id, []):
        c = _curve(e)
        if not c:
            k = kind(e["definition"].get("form") or e["definition"].get("value")) or "?"
            missing[k] = missing.get(k, 0) + 1
            continue
        if c["kind"] == "point":
            rec.points[e["id"]] = vec(c["value"])
            continue
        try:
            g = part_curve(c)
        except Exception:
            g = None
        if g is None:
            missing[c["kind"]] = missing.get(c["kind"], 0) + 1
            continue
        curves.append((bool(e.get("construction") or e.get("centerline")), e["id"], c, g))
    for k, n in missing.items():
        rec.notes.append("%d %s curve(s) in this sketch could not be rebuilt" % (n, k))

    curves.sort(key=lambda x: x[0])  # profile curves first: a batch shares one construction flag
    for flag in (False, True):
        batch = [g for f, _, _, g in curves if f == flag]
        if batch:
            obj.addGeometry(batch, flag)
    for i, (_, eid, c, _) in enumerate(curves):
        rec.geo[eid], rec.curve[eid] = i, c
    origin_shapes = [g.copy() for g in obj.Geometry]

    used = _used_points(model, sketch_id)
    free = []
    for e in model.sketch_entities.get(sketch_id, []):
        if e["id"] in rec.points:
            loci = _loci(rec, e)
            if loci:
                rec.locus[e["id"]] = loci[0]
                rec.links.append(loci)
            elif want_points or e["id"] in used:
                free.append(e["id"])
    for pid in free:
        # A point at the sketch origin that only anchors relations is the origin itself.
        if not want_points and rec.points[pid].Length < TOL:
            rec.locus[pid] = ORIGIN
            continue
        gi = obj.addGeometry(Part.Point(rec.points[pid]), not want_points)
        rec.locus[pid] = (gi, START)
        origin_shapes.append(obj.Geometry[gi].copy())

    _constrain(model, rec, bind, origin_shapes)
    if obj.solve() != 0:
        return rec
    # Level and upright lines first: they decide which measurements say the same.
    rec.held += define.add(obj, origin_shapes, define._relations(obj)) if len(origin_shapes) <= define.MAX_GEOMETRY else 0
    found = list(define.match(obj, origin_shapes, [(p, abs(p.value), p.type == "angle") for p in unplaced]))
    for p, i in found:
        bind(obj, i, {"kind": "parameter", "value": p.id}, 0, 1)
        rec.dimensions += 1
    rec.matched = len(found)
    rec.held += define.hold(obj, origin_shapes)
    return rec


def _used_points(model, sketch_id):
    used = set()

    def walk(n):
        if isinstance(n, str):
            used.add(n)
        elif isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    for c in model.sketch_constraints.get(sketch_id, []):
        walk(c.get("relation"))
    return used


def _position(obj, gi, p):
    g = obj.Geometry[gi]
    if isinstance(g, Part.Point):
        return START
    for pos in (START, END, CENTER):
        try:
            q = obj.getPoint(gi, pos)
        except Exception:
            continue
        if (q - p).Length < 1e-5 and not (pos == CENTER and isinstance(g, Part.LineSegment)):
            if pos in (START, END) and isinstance(g, (Part.Circle, Part.Ellipse)):
                continue
            return pos
    return None


def _loci(rec, e):
    """Curve ends and centres that the source point `e` defines."""
    out = []
    for r in e.get("roles") or []:
        gi = rec.geo.get(r["of"])
        if gi is None or kind(r["role"]) not in ("start", "end", "center"):
            continue
        pos = _position(rec.obj, gi, rec.points[e["id"]])
        if pos is not None and (gi, pos) not in out:
            out.append((gi, pos))
    return out


# --- constraints -------------------------------------------------------------

def _moved(obj, before):
    """Largest distance a defining point moved from where the source has it."""
    worst = 0.0
    for a, b in zip(before, obj.Geometry):
        for attr in ("StartPoint", "EndPoint", "Center"):
            if hasattr(a, attr) and hasattr(b, attr):
                try:
                    worst = max(worst, (getattr(a, attr) - getattr(b, attr)).Length)
                except Exception:
                    pass
        if hasattr(a, "Radius"):
            worst = max(worst, abs(a.Radius - b.Radius))
    return worst


def _constrain(model, rec, bind, before):
    obj = rec.obj
    todo = []  # (constraint, dimension or None, sign, scale)
    joined = set()

    def coincide(a, b):
        key = frozenset((a, b))
        if a != b and a[0] != b[0] and key not in joined:
            joined.add(key)
            todo.append((Sketcher.Constraint("Coincident", a[0], a[1], b[0], b[1]), None, 1, 1))

    # Source points shared between curves are coincidences in FreeCAD.
    group = {}
    for loci in rec.links:
        for other in loci[1:]:
            coincide(loci[0], other)
        for l in loci:
            group[l] = loci[0]
    # Ends that meet exactly but share no source point: join them, so the profile stays closed when edited.
    ends = []
    for gi, g in enumerate(obj.Geometry):
        if isinstance(g, (Part.Circle, Part.Ellipse, Part.Point)):
            continue
        ends += [((gi, START), g.StartPoint), ((gi, END), g.EndPoint)]
    for i, (l, p) in enumerate(ends):
        for m, q in ends[:i]:
            if l[0] != m[0] and group.get(l, l) != group.get(m, m) and (p - q).Length < TOL:
                coincide(m, l)
                root, old = group.get(m, m), group.get(l, l)
                for k in [k for k, v in group.items() if v == old] + [l]:
                    group[k] = root
                group[m] = root
                break
    # Fusion and SolidWorks snap the first corner to the fixed origin without a typed relation.
    for l, p in ends:
        if p.Length < TOL:
            todo.append((Sketcher.Constraint("Coincident", l[0], l[1], -1, 1), None, 1, 1))
            break
    else:
        for gi, g in enumerate(obj.Geometry):
            if isinstance(g, Part.Circle) and g.Center.Length < TOL:
                todo.append((Sketcher.Constraint("Coincident", gi, CENTER, -1, 1), None, 1, 1))
                break

    dims, rels = [], []
    for c in model.sketch_constraints.get(rec.id, []):
        if c.get("active") is not None and model.dim_value(c["active"]) is False:
            continue
        r = c["relation"]
        try:
            made = _translate(model, rec, r)
        except _Skip as s:
            rec.skipped[str(s)] = rec.skipped.get(str(s), 0) + 1
            continue
        (dims if any(m[1] for m in made) else rels).extend(made)
    todo += dims + rels
    if not todo:
        return

    # Fast path: all at once. Otherwise one by one, leaving out what the solver rejects.
    obj.addConstraint([t[0] for t in todo])
    if obj.solve() == 0 and _moved(obj, before) < 1e-4:
        kept = todo
    else:
        obj.deleteAllConstraints()
        _restore(obj, before)
        kept = []
        for t in todo:
            obj.addConstraint(t[0])
            if obj.solve() == 0 and _moved(obj, before) < 1e-4:
                kept.append(t)
            else:
                obj.delConstraint(obj.ConstraintCount - 1)
                _restore(obj, before)
                why = "redundant or conflicting in FreeCAD's solver"
                rec.skipped[why] = rec.skipped.get(why, 0) + 1
    obj.solve()
    rec.constraints = len(kept)
    for i, (_, dim, sign, scale) in enumerate(kept):
        if dim:
            rec.dimensions += 1
            bind(obj, i, dim, sign, scale)


def _restore(obj, before):
    if _moved(obj, before) > 1e-9:
        flags = [obj.getConstruction(i) for i in range(len(before))]
        obj.Geometry = [g.copy() for g in before]
        for i, f in enumerate(flags):
            if obj.getConstruction(i) != f:
                obj.toggleConstruction(i)


class _Skip(Exception):
    pass


def _operand(rec, o):
    """(geometry index, position) of an operand; position 0 is the whole curve."""
    if isinstance(o, str):
        o = {"kind": "entity", "value": o}
    k = o.get("kind")
    if k == "entity":
        e = o["value"]
        if e in rec.geo:
            return (rec.geo[e], 0)
        if e in rec.locus:
            return rec.locus[e]
        raise _Skip("refers to geometry that was not rebuilt")
    if k == "frame":
        at = {"origin": ORIGIN, "x_axis": H_AXIS, "y_axis": V_AXIS}.get(o["value"])
        if at:
            return at
    raise _Skip("refers to model geometry outside the sketch")


def _xy(rec, l):
    if l == ORIGIN:
        return V(0, 0, 0)
    return rec.obj.getPoint(l[0], l[1])


def _is(rec, l, cls):
    if l[1] != 0:
        return False
    if l[0] < 0:
        return cls is Part.LineSegment
    return isinstance(rec.obj.Geometry[l[0]], cls)


ROUND = (Part.Circle, Part.ArcOfCircle)


def _translate(model, rec, r):
    """[(constraint, dimension or None, sign, scale)] for one source relation."""
    k, v = r["kind"], r.get("value") or {}
    C = Sketcher.Constraint
    op = lambda n: _operand(rec, v[n])

    if k in ("horizontal", "vertical"):
        a = op("a")
        name = k.capitalize()
        if v.get("b"):
            b = op("b")
            if a[1] == 0 or b[1] == 0:
                raise _Skip("%s between curves" % k)
            return [(C(name, a[0], a[1], b[0], b[1]), None, 1, 1)]
        if not _is(rec, a, Part.LineSegment) or a[0] < 0:
            raise _Skip("%s on something that is not a line" % k)
        return [(C(name, a[0]), None, 1, 1)]
    if k in ("coincident", "concentric", "collinear"):
        a, b = op("a"), op("b")
        if k == "concentric":
            a = (a[0], CENTER) if a[1] == 0 else a
            b = (b[0], CENTER) if b[1] == 0 else b
        if k == "collinear" or (a[1] == 0 and b[1] == 0):
            if not (_is(rec, a, Part.LineSegment) and _is(rec, b, Part.LineSegment)):
                raise _Skip("coincident curves")
            return [(C("Tangent", a[0], b[0]), None, 1, 1)]
        if a[1] and b[1]:
            return [] if a == b else [(C("Coincident", a[0], a[1], b[0], b[1]), None, 1, 1)]
        p, c = (a, b) if a[1] else (b, a)
        if p[0] == c[0]:
            return []
        return [(C("PointOnObject", p[0], p[1], c[0]), None, 1, 1)]
    if k in ("parallel", "perpendicular", "tangent"):
        a, b = op("a"), op("b")
        if a[1] or b[1]:
            raise _Skip("%s at a point" % k)
        if k == "tangent":
            shared = _shared_end(rec, a[0], b[0])
            if shared:
                return [(C("Tangent", a[0], shared[0], b[0], shared[1]), None, 1, 1)]
        return [(C(k.capitalize(), a[0], b[0]), None, 1, 1)]
    if k == "equal":
        m = [_operand(rec, x) for x in v["members"]]
        return [(C("Equal", m[0][0], x[0]), None, 1, 1) for x in m[1:]]
    if k == "midpoint":
        p, c = _operand(rec, v["point"]), op("of")
        if not p[1] or not _is(rec, c, Part.LineSegment) or c[0] < 0:
            raise _Skip("midpoint of something that is not a line")
        return [(C("Symmetric", c[0], START, c[0], END, p[0], p[1]), None, 1, 1)]
    if k == "symmetric":
        a, b, c = op("a"), op("b"), op("about")
        if a[1] == 0 and b[1] == 0 and _is(rec, a, ROUND) and _is(rec, b, ROUND):
            a, b = (a[0], CENTER), (b[0], CENTER)
        if not a[1] or not b[1]:
            raise _Skip("symmetric curves")
        args = (a[0], a[1], b[0], b[1], c[0]) + ((c[1],) if c[1] else ())
        return [(C("Symmetric", *args), None, 1, 1)]
    if k == "radial":
        a = _operand(rec, v["of"])
        if v["measure"] not in ("radius", "diameter") or not _is(rec, a, ROUND):
            raise _Skip("ellipse radius")
        g = rec.obj.Geometry[a[0]]
        dia = v["measure"] == "diameter"
        return [(C("Diameter" if dia else "Radius", a[0], g.Radius * (2 if dia else 1)), v["value"], 1, 1)]
    if k == "length":
        if len(v["of"]) != 1:
            raise _Skip("length of a chain")
        a = _operand(rec, v["of"][0])
        if not _is(rec, a, Part.LineSegment):
            raise _Skip("length of a curve")
        g = rec.obj.Geometry[a[0]]
        return [(C("Distance", a[0], g.length()), v["value"], 1, 1)]
    if k == "distance":
        return _distance(model, rec, v)
    if k == "angle":
        return _angle(model, rec, v)
    if k == "offset":
        return _offset(model, rec, v)
    if k == "native":
        raise _Skip("relation the decoder could not read (%s)" % str(v.get("kind", "?")))
    raise _Skip("relation '%s' has no FreeCAD counterpart" % k)


def _shared_end(rec, a, b):
    for p in (START, END):
        for q in (START, END):
            try:
                if (rec.obj.getPoint(a, p) - rec.obj.getPoint(b, q)).Length < TOL:
                    if not isinstance(rec.obj.Geometry[a], Part.Circle) and not isinstance(rec.obj.Geometry[b], Part.Circle):
                        return p, q
            except Exception:
                pass
    return None


def _agrees(model, dim, measured):
    """A dimension must state what the stored geometry measures; else it is read wrong or stale."""
    v = model.dim_value(dim)
    return v is not None and abs(abs(v) - abs(measured)) < 1e-4 * max(1.0, abs(measured))


def _distance(model, rec, v):
    C = Sketcher.Constraint
    a, b = _operand(rec, v["a"]), _operand(rec, v["b"])
    along = kind(v.get("along")) or "aligned"
    if along == "along":
        raise _Skip("distance along a direction")
    scale = 0.5 if v.get("doubled") else 1
    # Round things are measured from their centre.
    a = (a[0], CENTER) if a[1] == 0 and _is(rec, a, ROUND) else a
    b = (b[0], CENTER) if b[1] == 0 and _is(rec, b, ROUND) else b
    if a[1] == 0 and b[1] == 0:
        if a[0] < 0:
            a, b = b, a
        if a[0] == b[0] or a[0] < 0:
            raise _Skip("distance between axes")
        a = (a[0], START)  # parallel lines: from a point of one to the other
    if a[1] and b[1]:
        p, q = _xy(rec, a), _xy(rec, b)
        d = q - p
        if along in ("horizontal", "vertical"):
            m = d.x if along == "horizontal" else d.y
            if m < 0:
                a, b, m = b, a, -m
            if not _agrees(model, v["value"], m / scale):
                raise _Skip("dimension disagrees with the stored geometry")
            return [(C("DistanceX" if along == "horizontal" else "DistanceY", a[0], a[1], b[0], b[1], m), v["value"], 0, scale)]
        if not _agrees(model, v["value"], d.Length / scale):
            raise _Skip("dimension disagrees with the stored geometry")
        if d.Length < 1e-7:
            raise _Skip("zero distance")
        return [(C("Distance", a[0], a[1], b[0], b[1], d.Length), v["value"], 0, scale)]
    p, l = (a, b) if a[1] else (b, a)
    if not _is(rec, l, Part.LineSegment):
        raise _Skip("distance to a curve")
    if l[0] < 0:
        o, dr = V(0, 0, 0), (V(1, 0, 0) if l == H_AXIS else V(0, 1, 0))
    else:
        g = rec.obj.Geometry[l[0]]
        o, dr = g.StartPoint, g.EndPoint - g.StartPoint
    m = abs((_xy(rec, p) - o).cross(dr.normalize()).z)
    if not _agrees(model, v["value"], m / scale):
        raise _Skip("dimension disagrees with the stored geometry")
    if m < 1e-7:
        raise _Skip("zero distance")
    if l[0] < 0:  # from the origin, in the direction the axis is measured
        q, name = _xy(rec, p), ("DistanceY" if l == H_AXIS else "DistanceX")
        s = q.y if l == H_AXIS else q.x
        e = (-1, 1) + p if s > 0 else p + (-1, 1)
        return [(C(name, e[0], e[1], e[2], e[3], abs(s)), v["value"], 0, scale)]
    return [(C("Distance", p[0], p[1], l[0], m), v["value"], 0, scale)]


def _angle(model, rec, v):
    C = Sketcher.Constraint
    b = v["between"]
    if b.get("kind") != "between":
        raise _Skip("angle of an arc or of three points")
    a, c = [_operand(rec, x) for x in b["value"]]
    if not (_is(rec, a, Part.LineSegment) and _is(rec, c, Part.LineSegment)) or a[0] < 0 or c[0] < 0:
        raise _Skip("angle to an axis")
    want = model.dim_value(v["value"])
    ga, gc = rec.obj.Geometry[a[0]], rec.obj.Geometry[c[0]]
    da, dc = ga.EndPoint - ga.StartPoint, gc.EndPoint - gc.StartPoint
    # The ends to measure from decide the sector: take the pair that gives the stored value.
    for pa, sa in ((START, 1), (END, -1)):
        for pc, sc in ((START, 1), (END, -1)):
            for first, second, u, w in ((( a[0], pa), (c[0], pc), da * sa, dc * sc), ((c[0], pc), (a[0], pa), dc * sc, da * sa)):
                m = math.atan2(u.cross(w).z, u.dot(w))
                if want is not None and m > 0 and abs(m - abs(want)) < 1e-5:
                    return [(C("Angle", first[0], first[1], second[0], second[1], m), v["value"], 0, 1)]
    raise _Skip("dimension disagrees with the stored geometry")


def _offset(model, rec, v):
    """An offset chain: parallel lines at a distance, concentric arcs, one driving value."""
    C = Sketcher.Constraint
    out, dim = [], v["distance"]
    for x, y in v["pairs"]:
        a, b = _operand(rec, x), _operand(rec, y)
        if _is(rec, a, Part.LineSegment) and _is(rec, b, Part.LineSegment):
            g = rec.obj.Geometry[b[0]]
            m = abs((rec.obj.getPoint(a[0], START) - g.StartPoint).cross((g.EndPoint - g.StartPoint).normalize()).z)
            if not _agrees(model, dim, m) or m < 1e-7:
                raise _Skip("dimension disagrees with the stored geometry")
            out.append((C("Parallel", a[0], b[0]), None, 1, 1))
            out.append((C("Distance", a[0], START, b[0], m), dim, 0, 1))
        elif _is(rec, a, ROUND) and _is(rec, b, ROUND):
            out.append((C("Coincident", a[0], CENTER, b[0], CENTER), None, 1, 1))
        else:
            raise _Skip("offset of a curve")
    return out


# --- regions -----------------------------------------------------------------

def region_faces(rec, regions):
    """Names of the InternalFaces of the sketch that lie in the picked regions."""
    obj = rec.obj
    faces = obj.InternalShape.Faces  # already in the coordinates of the sketch
    pieces = _pieces(rec)

    def ring(uses):
        es = []
        for u in uses:
            ps = pieces.get(u["entity"]) or []
            fr = u.get("fragment")
            if fr:
                if len(ps) != fr["count"]:
                    return None
                ps = [ps[fr["index"]]]
            es += [e for p in ps for e in p]
        if not es:
            return None
        try:
            return Part.Face(Part.Wire(Part.__sortEdges__(es)))
        except Exception:
            return None

    chosen, unresolved = set(), 0
    inside = []
    for f in faces:
        inside.append(interior_point(f))
    for r in regions:
        outer = ring(r["outer"])
        holes = [ring(h) for h in r.get("holes") or []]
        if outer is None or any(h is None for h in holes):
            unresolved += 1
            continue
        for i, p in enumerate(inside):
            if outer.isInside(p, 1e-6, False) and not any(h.isInside(p, 1e-6, False) for h in holes):
                chosen.add(i)
    return sorted(chosen), faces, unresolved


def _pieces(rec):
    """{curve entity: its pieces in order}, a piece being a list of edges. The other
    profile curves cut each curve; a circle's pieces start at its first cut after angle 0."""
    ids, shapes = [], []
    for ent, gi in rec.geo.items():
        if not rec.obj.getConstruction(gi):
            ids.append(ent)
            shapes.append(part_curve(rec.curve[ent]).toShape())
    if len(shapes) < 2:
        return {e: [[s]] for e, s in zip(ids, shapes)}
    _, parts = shapes[0].generalFuse(shapes[1:], 1e-7)
    out = {}
    for ent, shape, got in zip(ids, shapes, parts):
        c = rec.curve[ent]
        curve = shape.Curve
        keyed = []
        for e in got.Edges if not isinstance(got, (list, tuple)) else [x for g in got for x in g.Edges]:
            mid = e.valueAt((e.FirstParameter + e.LastParameter) / 2)
            t = curve.parameter(mid)
            if c["kind"] in ("circle", "arc", "ellipse"):
                t = (t - shape.FirstParameter) % (2 * math.pi)
            keyed.append((t, e))
        keyed.sort(key=lambda x: x[0])
        ps = [[e] for _, e in keyed] or [[shape]]  # nothing touches it
        if c["kind"] == "circle" and len(ps) > 1:
            # The kernel also cuts a circle at angle 0, where the source has no cut unless a curve passes.
            seam = Part.Vertex(shape.valueAt(shape.FirstParameter))
            if not any(s is not shape and s.distToShape(seam)[0] < 1e-6 for s in shapes):
                ps = ps[1:-1] + [ps[-1] + ps[0]]
        out[ent] = ps
    return out


def interior_point(face):
    u0, u1, v0, v1 = face.ParameterRange
    n = 7
    best, dist = None, -1
    outline = Part.Compound(face.Edges)
    for k in (n, 23, 61):
        for i in range(1, k):
            for j in range(1, k):
                p = face.valueAt(u0 + (u1 - u0) * i / k, v0 + (v1 - v0) * j / k)
                if face.isInside(p, 1e-7, False):
                    d = outline.distToShape(Part.Vertex(p))[0]
                    if d > dist:
                        best, dist = p, d
        if best is not None:
            return best
    return face.CenterOfMass
