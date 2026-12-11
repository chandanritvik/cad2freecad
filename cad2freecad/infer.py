# SPDX-License-Identifier: LGPL-2.1-or-later
"""Recover what the decoder could not read, from the exact solid in the same file.

SolidWorks names the faces of its solid by the feature that made them. A sketch whose
plane is unreadable can therefore be placed: its lines must fall on the side faces of
its extrusion. Every recovery is reported on its feature, and the finished part is
still compared with the original.
"""

import math

import FreeCAD as App

from .ir import kind
from .sketch import frame_placement, vec

V = App.Vector
TOL = 2e-3
ANG = 1e-5


def _result(model, feature):
    """Context in which records are those of the state right after `feature`."""
    step = model.steps.get(feature.id)
    return model.at(step.after if step else None)


def stored_faces(model, feature_id):
    """[(role, face id, surface)] of the faces that a feature made: in the state after it
    where the file holds that, else those that survive in the finished model. The role is
    None where the file does not name faces (Fusion)."""
    step = model.steps.get(feature_id)
    if step:
        if not hasattr(model, "_made_faces"):
            model._made_faces = {}
        if feature_id not in model._made_faces:
            model._made_faces[feature_id] = _faces_after(model, feature_id, step)
        return model._made_faces[feature_id]
    if not hasattr(model, "_by_feature"):
        model._by_feature = {}
        for ent, n in model.names:
            if ent and ent[0] == "face" and kind(n) == "generated":
                v = n["value"]
                s = model.surface_of_face(ent[1])
                if s:
                    model._by_feature.setdefault(v.get("feature"), []).append((kind(v.get("role")), ent[1], s))
    return model._by_feature.get(feature_id, [])


def _faces_after(model, feature_id, step):
    out = []
    with model.at(step.after):
        for ent, n in step.after.names.items():
            if ent[0] == "face" and kind(n) == "generated" and n["value"].get("feature") == feature_id:
                s = model.surface_of_face(ent[1])
                if s:
                    out.append((kind(n["value"].get("role")), ent[1], s))
        return out or [(None, f, s) for f, s in new_faces(model, step)]


def new_faces(model, step):
    """[(face id, surface)] of the faces after a step that lie on no surface of its bodies before."""
    old = []
    with model.at(step.before):
        for b in step.changed + step.gone:
            old += [s for s in (model.surface_of_face(f["id"]) for f in step.before.faces.get(b) or []) if s]
    out = []
    with model.at(step.after):
        for b in step.changed + step.new:
            for f in step.after.faces.get(b) or []:
                s = model.surface_of_face(f["id"])
                if s and not any(_coincide(s, q) for q in old):
                    out.append((f["id"], s))
    return out


def _coincide(s, q):
    if s is q:
        return True
    if s["kind"] != q["kind"]:
        return False
    if s["kind"] in ("plane", "cylinder"):
        return _same(s, vec(s["origin"]), vec(s["normal"] if s["kind"] == "plane" else s["axis"]), q)
    return s == q


def face_points(model, face_id):
    """Vertices, and centres of circular edges, of a stored face."""
    out = []
    f = model.geo("faces", face_id)
    for lid in (f.get("loops") or {}).get("loops") or _classified(f.get("loops") or {}):
        loop = model.geo("loops", lid) or {}
        for cid in (loop.get("boundary") or {}).get("coedges") or []:
            c = model.geo("coedges", cid)
            curve, a, b = model.edge_geometry(c and c.get("edge"))
            out += [("vertex", vec(p)) for p in (a, b) if p]
            if curve and curve.get("kind") == "circle":
                out.append(("center", vec(curve["center"])))
    return out


def _classified(loops):
    o = loops.get("outer")
    return ([o] if o else []) + list(loops.get("inner") or [])


def _outward(model, face_id, s):
    f = model.geo("faces", face_id)
    return vec(s["normal"]) * (-1 if f.get("sense") == "reversed" else 1)


# --- the plane of a sketch ---------------------------------------------------

def _span(model, v):
    """(length along the direction, length against it) of an extrusion; None: not a number."""
    sp = v.get("span") or {}
    if sp.get("kind") == "symmetric":
        a = model.dim_value(sp.get("amount"))
        a = a / 2 if a is not None and sp.get("measure") == "total" else a
        return a, a
    out = []
    for key in ("end", "start"):
        lim = sp.get(key) or {}
        out.append(0.0 if lim.get("kind") == "at_origin" else model.dim_value(lim.get("value")) if lim.get("kind") == "amount" else None)
    return out[0], out[1]


def _planes(model, feature):
    """[(direction of the extrusion, a point of the sketch plane)] that the caps and walls
    of `feature` allow, the likelier first."""
    v = feature.value
    faces = stored_faces(model, feature.id)
    caps = {r: (fid, s) for r, fid, s in faces if r in ("start", "end") and s["kind"] == "plane"}
    ahead, behind = _span(model, v)
    cut = kind(((v.get("output") or {}).get("boolean") or {}).get("op")) == "cut"
    if caps:
        if "end" in caps:
            out = _outward(model, *caps["end"]) * (-1 if cut else 1)
        else:
            out = _outward(model, *caps["start"]) * (1 if cut else -1)
        ways = []
        if "end" in caps and ahead is not None:
            ways.append((out, vec(caps["end"][1]["origin"]) - out * ahead))
        if "start" in caps and behind is not None:
            ways.append((out, vec(caps["start"][1]["origin"]) + out * behind))
        return ways
    # No cap survives (a cut through all): the walls give the direction and the extent.
    axis = None
    normals = [vec(s["normal"]) for r, _, s in faces if r == "side" and s["kind"] == "plane"]
    for r, _, s in faces:
        if r == "side" and s["kind"] == "cylinder":
            axis = vec(s["axis"])
    for n in normals:
        if axis is None and n.cross(normals[0]).Length > 1e-3:
            axis = n.cross(normals[0]).normalize()
    if axis is None:
        return []
    ts = [p.dot(axis) for r, fid, _ in faces if r == "side" for _, p in face_points(model, fid)]
    if not ts:
        return []
    return [(axis, axis * min(ts)), (axis * -1, axis * max(ts))]


def sketch_frame(model, sketch_id, feature):
    """(placement, share of the side faces it explains) of the sketch that `feature`, an
    extrusion, sweeps; or None."""
    with _result(model, feature):
        v = feature.value
        faces = stored_faces(model, feature.id)
        if feature.op != "extrude" or not faces or kind(v.get("direction")) not in (None, "profile_normal") \
                or kind(v.get("origin")) not in (None, "profile_plane"):
            return None
        sides = [(fid, s) for r, fid, s in faces if r == "side" and s["kind"] in ("plane", "cylinder")]
        reverse = model.flag((v.get("direction") or {}).get("reversed"))
        best = None
        for out, at in _planes(model, feature):
            z = out * (-1 if reverse else 1)
            for k, normal in enumerate((z, z * -1)):
                got = _fit(model, sketch_id, sides, normal.normalize(), at)
                if got:
                    key = got[1] + (-k,)
                    if best is None or key > best[1]:
                        best = (got[0], key)
        return best and best[0]


def sense(model, feature, where):
    """+1 where `feature` extrudes along the normal of a sketch at `where`, -1 against it."""
    with _result(model, feature):
        z = where.Rotation.multVec(V(0, 0, 1))
        faces = stored_faces(model, feature.id)
        for role, _, s in faces:
            if role == "end" and s["kind"] == "plane":
                return 1 if (vec(s["origin"]) - where.Base).dot(z) >= 0 else -1
        ts = [(p - where.Base).dot(z) for r, fid, _ in faces if r == "side" for _, p in face_points(model, fid)]
        return 1 if not ts or max(ts) + min(ts) >= 0 else -1


def _curves(model, sketch_id):
    lines, arcs = [], []
    for e in model.sketch_entities.get(sketch_id, []):
        if e.get("construction") or e.get("centerline") or e["definition"]["kind"] != "free":
            continue
        c = e["definition"]["value"]
        v = c.get("value")
        if c["kind"] == "line":
            a, b = vec(v["start"]), vec(v["end"])
            if (b - a).Length > 1e-6:
                lines.append((a, b))
        elif c["kind"] in ("arc", "circle"):
            arcs.append((vec(v["center"]), v["radius"]))
    return lines, arcs


def _fit(model, sketch_id, sides, z, at):
    """Turn and shift the sketch in its plane until its curves fall on the side faces."""
    lines, arcs = _curves(model, sketch_id)
    u = V(1, 0, 0) if abs(z.x) < 0.9 else V(0, 1, 0)
    u = (u - z * u.dot(z)).normalize()
    w = z.cross(u)
    flat = lambda p: V((p - at).dot(u), (p - at).dot(w), 0)
    walls, rounds = [], []
    for fid, s in sides:
        if s["kind"] == "plane":
            n = V(vec(s["normal"]).dot(u), vec(s["normal"]).dot(w), 0)
            if abs(n.Length - 1) > 1e-6:
                return None  # drafted or not swept along z
            walls.append((n, n.dot(flat(vec(s["origin"]))), [flat(p) for k, p in face_points(model, fid) if k == "vertex"]))
        else:
            if vec(s["axis"]).cross(z).Length > 1e-6:
                return None
            rounds.append((flat(vec(s["origin"])), s["radius"]))
    if not (walls or rounds) or not (lines or arcs):
        return None

    angles = {0.0}
    for a, b in lines:
        t = math.atan2((b - a).y, (b - a).x)
        for n, _, _ in walls:
            d = (math.atan2(n.y, n.x) + math.pi / 2 - t) % math.pi
            for x in (d, d + math.pi):
                if not any(abs((x - y + 1) % (2 * math.pi) - 1) < 1e-6 for y in angles):
                    angles.add(x)
        if len(angles) > 48:
            break
    if not walls:
        for k in (1, 2, 3):
            angles.add(k * math.pi / 2)

    n = len(walls) + len(rounds)
    # SolidWorks puts the origin of a sketch where the model's origin projects, and its
    # axes along the model's: try that before any other position.
    home = flat(V(0, 0, 0))
    quarters = [k * math.pi / 2 for k in range(4)]
    best, best_key = None, None
    for th in quarters + sorted(angles):
        c, s_ = math.cos(th), math.sin(th)
        rot = lambda p: V(c * p.x - s_ * p.y, s_ * p.x + c * p.y, 0)
        L = [(rot(a), rot(b)) for a, b in lines]
        A = [(rot(p), r) for p, r in arcs]
        square = min(abs(th - q) for q in quarters + [2 * math.pi]) < 1e-6
        for t in ([home] if square else []) + _shifts(L, A, walls, rounds):
            hit, points = 0, 0.0
            for m, d, pts in walls:
                for a, b in L:
                    if abs(m.dot(a + t) - d) < TOL and abs(m.dot(b + t) - d) < TOL:
                        e = b - a
                        on = sum(-TOL < (p - a - t).dot(e) / e.Length < e.Length + TOL for p in pts) / max(len(pts), 1)
                        if on > 0 or not pts:
                            hit += 1
                            points += on
                            break
            for ce, r in rounds:
                hit += any(abs(r - q) < TOL and (p + t - ce).Length < TOL for p, q in A)
            usual = square and (t - home).Length < TOL
            if not (n >= 3 or (rounds and lines) or usual):
                continue
            key = (hit / n, round(points / n, 3), usual, square, -round(t.Length, 3))
            if best_key is None or key > best_key:
                best_key, best = key, (th, t)
    if best is None or best_key[0] < 1:
        return None
    th, t = best
    x = u * math.cos(th) + w * math.sin(th)
    return frame_placement({"origin": _d(at + u * t.x + w * t.y), "x_axis": _d(x), "normal": _d(z)}), best_key


def _d(p):
    return {"x": p.x, "y": p.y, "z": p.z}


def _shifts(L, A, walls, rounds):
    """Translations that put two independent curves of the sketch on side faces."""
    out = []

    def add(t):
        if len(out) < 4000 and not any((t - q).Length < 1e-4 for q in out):
            out.append(t)

    for ce, r in rounds[:3]:
        for p, q in A:
            if abs(r - q) < TOL:
                add(ce - p)
    if out and rounds:
        return out
    for i, (n1, d1, _) in enumerate(walls[:6]):
        for n2, d2, _ in walls[i + 1:]:
            det = n1.x * n2.y - n1.y * n2.x
            if abs(det) < 1e-3:
                continue
            for a1, b1 in L:
                if abs((b1 - a1).dot(n1)) > 1e-5 * (b1 - a1).Length + 1e-9:
                    continue
                for a2, b2 in L:
                    if abs((b2 - a2).dot(n2)) > 1e-5 * (b2 - a2).Length + 1e-9:
                        continue
                    e1, e2 = d1 - n1.dot(a1), d2 - n2.dot(a2)
                    add(V((e1 * n2.y - e2 * n1.y) / det, (n1.x * e2 - n2.x * e1) / det, 0))
            if out:
                return out
    return out


# --- holes -------------------------------------------------------------------

def hole_axes(model, feature, diameter):
    """[(point, direction, low, high)] of the bores that a hole feature made. low and
    high are the extent of all its faces along the direction."""
    with _result(model, feature):
        faces = [(fid, s) for _, fid, s in stored_faces(model, feature.id) if s["kind"] in ("cylinder", "cone")]
        out = []
        for fid, s in faces:
            a = vec(s["axis"]).normalize()
            big = max((abs(a.x), 0), (abs(a.y), 1), (abs(a.z), 2))[1]
            if a[big] < 0:
                a = a * -1
            o = vec(s["origin"])
            o = o - a * o.dot(a)
            ts = [p.dot(a) for _, p in face_points(model, fid)]
            if not ts:
                continue
            bore = s["kind"] == "cylinder" and (diameter is None or abs(2 * s["radius"] - diameter) < TOL)
            for x in out:
                if x[1].cross(a).Length < ANG and (x[0] - o).Length < TOL:
                    x[2], x[3], x[4] = min(x[2], *ts), max(x[3], *ts), x[4] or bore
                    break
            else:
                out.append([o, a, min(ts), max(ts), bore])
        return [x[:4] for x in out if x[4]]


# --- pattern seeds -----------------------------------------------------------

def repeats(model, feature, moves, state=None):
    """True where every bore or wall of `feature` also exists, in `state`, at each of
    `moves`, which are pairs of functions: on a point, and on a direction."""
    mine = [s for _, _, s in stored_faces(model, feature.id) if s["kind"] in ("cylinder", "plane")]
    if any(s["kind"] == "cylinder" for s in mine):
        mine = [s for s in mine if s["kind"] == "cylinder"]
    if not mine or not moves:
        return False
    if getattr(model, "_surfaces", (0,))[0] is not state:
        with model.at(state):
            faces = state.arenas["faces"] if state else [f["id"] for f in model.geometry.get("faces") or []]
            model._surfaces = (state, [g for g in (model.surface_of_face(f) for f in faces) if g])
    for point, turn in moves:
        moved = False
        for s in mine:
            o = point(vec(s["origin"]))
            n = turn(vec(s["axis"] if s["kind"] == "cylinder" else s["normal"]))
            # A wall that slides in its own plane proves nothing.
            moved = moved or s["kind"] == "cylinder" or abs((o - vec(s["origin"])).dot(n)) > TOL
            if not any(_same(s, o, n, q) for q in model._surfaces[1]):
                return False
        if not moved:
            return False
    return True


def _same(s, o, n, q):
    if q["kind"] != s["kind"]:
        return False
    if s["kind"] == "plane":
        return n.cross(vec(q["normal"])).Length < ANG and abs((vec(q["origin"]) - o).dot(n)) < TOL
    return (abs(q["radius"] - s["radius"]) < TOL and n.cross(vec(q["axis"])).Length < ANG
            and (vec(q["origin"]) - o).cross(n).Length < TOL)


# --- which sketch, which reading ---------------------------------------------

def agreement(model, sketch_id, where, feature):
    """Share of the surviving side faces of `feature` that the curves of the sketch, at
    `where`, would sweep. None where the feature has no such face."""
    with _result(model, feature):
        lines, arcs = _curves(model, sketch_id)
        L = [(where.multVec(a), where.multVec(b)) for a, b in lines]
        A = [(where.multVec(p), r) for p, r in arcs]
        z = where.Rotation.multVec(V(0, 0, 1))
        hit = n = 0
        for role, _, s in stored_faces(model, feature.id):
            if role != "side" or s["kind"] not in ("plane", "cylinder"):
                continue
            n += 1
            o = vec(s["origin"])
            if s["kind"] == "plane":
                m = vec(s["normal"])
                hit += any(abs((a - o).dot(m)) < TOL and abs((b - o).dot(m)) < TOL for a, b in L)
            else:
                x = vec(s["axis"])
                hit += x.cross(z).Length < ANG and any(abs(r - s["radius"]) < TOL and (p - o).cross(x).Length < TOL for p, r in A)
        if n and any(r in ("start", "end") and s["kind"] == "plane" for r, _, s in stored_faces(model, feature.id)):
            # The walls do not show how far along the extrusion the sketch lies: the caps do.
            ways = _planes(model, feature)
            if ways:
                n += 1
                hit += any(out.cross(z).Length < ANG and abs((where.Base - at).dot(out)) < TOL for out, at in ways)
        return hit / n if n else None


def true_sketch(model, sketch_id, feature):
    """(sketch, placement) that made the faces of `feature`, where that is not the sketch,
    or not the place, that the decoder states: SolidWorks files hold stale copies of
    sketches, and the decoder cannot always tell them apart."""
    r = ((model.sketches.get(sketch_id) or {}).get("plane") or {}).get("resolved")
    own = agreement(model, sketch_id, frame_placement(r), feature) if r else 0
    if own is None or own == 1:
        return None
    used = {v for f in model.order if f.id != feature.id for v in _sketch_refs(f.value)}
    best = None
    for sid, s in model.sketches.items():
        lines, arcs = _curves(model, sid)
        n = len(lines) + len(arcs)
        if not n:
            continue
        r = (s.get("plane") or {}).get("resolved")
        ways = [frame_placement(r)] if r else []
        if not any(agreement(model, sid, w, feature) == 1 for w in ways):
            ways = [sketch_frame(model, sid, feature)]
        for where in ways:
            if where and agreement(model, sid, where, feature) == 1:
                # Of several that explain the faces: the stated one, one no other feature uses, the plainest.
                key = (sid == sketch_id, sid not in used, -n)
                if best is None or key > best[0]:
                    best = (key, sid, where)
    return best and best[1:]


def _sketch_refs(node):
    if isinstance(node, dict):
        if node.get("kind") == "sketch" and isinstance(node.get("value"), str):
            yield node["value"]
        for v in node.values():
            yield from _sketch_refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _sketch_refs(v)


def fit(model, feature, shape):
    """Share of the faces that `feature` made in the source that `shape` has, or None."""
    from .match import on_surface
    want = [s for _, _, s in stored_faces(model, feature.id)]
    if not want:
        return None
    faces = shape.Faces
    return sum(any(on_surface(f, s) for f in faces) for s in want) / len(want)


# --- rounded and bevelled edges ----------------------------------------------

def blended_edges(model, feature, matcher):
    """Edges of the part that the surviving faces of a fillet or chamfer have replaced.

    A face that a pick names may be gone: the blend consumed it. The blend itself is
    still there. A fillet's cylinder is tangent to both faces at its edge; a chamfer's
    plane is parallel to its edge and cuts it off."""
    import Part
    out = set()
    info = None
    for s, pts in blend_faces(model, feature):
        if s["kind"] not in ("cylinder", "torus", "plane", "cone") or not pts:
            continue
        if info is None:
            info = []
            for i, e in enumerate(matcher.edges):
                if not e.Degenerated and isinstance(e.Curve, (Part.Line, Part.Circle)):
                    fs = [matcher.faces[k] for k in matcher.faces_of_edge(i)]
                    if len(fs) == 2:
                        info.append((i, e, fs))
        for i, e, fs in info:
            line = isinstance(e.Curve, Part.Line)
            if feature.op == "fillet" and s["kind"] == "cylinder" and line:
                a, o, r = vec(s["axis"]), vec(s["origin"]), s["radius"]
                ok = (e.Curve.Direction.cross(a).Length < 1e-4 and r * 0.9 < (e.Curve.Location - o).cross(a).Length < r * 6
                      and all(_tangent(f, o, a, r) for f in fs) and _overlap(e, pts))
            elif feature.op == "fillet" and s["kind"] == "torus" and not line:
                a, o, r, R = vec(s["axis"]), vec(s["center"]), s["minor_radius"], s["major_radius"]
                c = e.Curve
                ok = (c.Axis.cross(a).Length < 1e-4 and (c.Center - o).cross(a).Length < TOL
                      and abs(abs((c.Center - o).dot(a)) - r) < TOL and abs(abs(c.Radius - R) - r) < TOL)
            elif feature.op == "chamfer" and s["kind"] == "plane" and line:
                n_, o = vec(s["normal"]), vec(s["origin"])
                d = abs((e.Curve.Location - o).dot(n_))
                width = max((p - pts[0]).cross(e.Curve.Direction).Length for p in pts)
                ok = (abs(e.Curve.Direction.dot(n_)) < 1e-5 and TOL < d < width and _overlap(e, pts)
                      and min((p - e.Curve.Location).cross(e.Curve.Direction).Length for p in pts) < width
                      and all(_meets(f, pts) for f in fs))
            elif feature.op == "chamfer" and s["kind"] == "cone" and not line:
                a, o = vec(s["axis"]), vec(s["origin"])
                c = e.Curve
                rs = [(p - o).cross(a).Length for p in pts]
                ts = [(p - c.Center).dot(a) for p in pts]
                ok = (c.Axis.cross(a).Length < 1e-4 and (c.Center - o).cross(a).Length < TOL and max(rs) - min(rs) > TOL
                      and min(abs(c.Radius - x) for x in rs) < TOL and min(abs(t) for t in ts) < TOL)
            else:
                continue
            if ok:
                out.add(i)
    return out


def _tangent(face, o, a, r):
    import Part
    g = face.Surface
    if isinstance(g, Part.Plane):
        return abs(g.Axis.dot(a)) < 1e-4 and abs(abs((o - g.Position).dot(g.Axis)) - r) < TOL
    if isinstance(g, Part.Cylinder):
        d = (g.Center - o).cross(a).Length
        return g.Axis.cross(a).Length < 1e-4 and min(abs(d - g.Radius - r), abs(abs(g.Radius - d) - r)) < TOL
    return False


def _meets(face, pts):
    """True where a side of the blend, two of its corners, lies on the surface of `face`."""
    import Part
    g = face.Surface
    if isinstance(g, Part.Plane):
        return sum(abs((p - g.Position).dot(g.Axis)) < TOL for p in pts) >= 2
    if isinstance(g, Part.Cylinder):
        return sum(abs((p - g.Center).cross(g.Axis).Length - g.Radius) < TOL for p in pts) >= 2
    return False


def _overlap(e, pts):
    d, o = e.Curve.Direction, e.Curve.Location
    a = sorted((v.Point - o).dot(d) for v in e.Vertexes)
    b = sorted((p - o).dot(d) for p in pts)
    if len(a) < 2:
        return False
    both = min(a[-1], b[-1]) - max(a[0], b[0])
    return both > 0.5 * min(a[-1] - a[0], b[-1] - b[0]) > 0


def blend_faces(model, feature):
    """[(surface, corner points)] of the faces that a fillet or chamfer made."""
    step = model.steps.get(feature.id)
    with _result(model, feature):
        if step:
            named = [e[1] for e, n in step.after.names.items() if e[0] == "face" and isinstance((n or {}).get("value"), dict)
                     and n["value"].get("feature") == feature.id]
            ids = named or [i for i, _ in new_faces(model, step)]
        else:
            ids = [e[1] for e, n in model.names if e and e[0] == "face" and isinstance((n or {}).get("value"), dict)
                   and n["value"].get("feature") == feature.id]
        out = [(model.surface_of_face(i), [p for k, p in face_points(model, i) if k == "vertex"]) for i in ids]
    return [x for x in out if x[0]]


def vanished_edges(shape, after):
    """Edges of `shape` that the solid `after` no longer has: their middle is off its surface."""
    import Part
    skin = Part.Compound(after.Faces)
    out = []
    for i, e in enumerate(shape.Edges):
        if e.Degenerated:
            continue
        p = e.valueAt((e.FirstParameter + e.LastParameter) / 2)
        if skin.distToShape(Part.Vertex(p))[0] > 1e-4:
            out.append(i)
    return out


def cap_distance(model, feature, role, point, direction):
    """Distance from `point` along `direction` to the flat end that an extrusion made."""
    found = set()
    for r, _, s in stored_faces(model, feature.id):
        if r in (role, None) and s["kind"] == "plane" and vec(s["normal"]).cross(direction).Length < 1e-6:
            d = (vec(s["origin"]) - point).dot(direction)
            if abs(d) > 1e-6 and (r is not None or d > 0):
                found.add(round(d, 9))
    return found.pop() if len(found) == 1 else None
