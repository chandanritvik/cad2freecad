# SPDX-License-Identifier: LGPL-2.1-or-later
"""Find the sketch of an extrusion, and its place, by the material the step moved.

`infer` does this with the faces that a feature made. Where too few of them are left, the
solids before and after the step still decide: the swept profile must account for all the
material that appeared or disappeared, and for nothing else."""

import math

import FreeCAD as App
import Part

from . import infer
from .ir import kind
from .sketch import frame_placement, part_curve, placed, vec

V = App.Vector
MAX_SKETCHES = 10


def outline(model, sketch_id):
    """Faces of the sketch's closed loops, in its own plane."""
    edges = []
    for e in model.sketch_entities.get(sketch_id, []):
        if e.get("construction") or e.get("centerline") or e["definition"]["kind"] != "free":
            continue
        c = e["definition"]["value"]
        if c["kind"] == "point":
            continue
        g = part_curve(c)
        if g is not None:
            edges.append(g.toShape())
    if not edges:
        return []
    try:
        wires = [Part.Wire(c) for c in Part.sortEdges(edges)]
        wires = [w for w in wires if w.isClosed()]
        f = Part.makeFace(wires, "Part::FaceMakerBullseye")
        return f.Faces if f.isValid() else []
    except Exception:
        return []


def search(model, feature, stated, before, after, cut):
    """(sketch id, placement) of the profile of `feature`, an extrusion that took the solid
    `before` (None: there was none) to `after`; or None. `stated` is tried first."""
    v = feature.value
    ahead, behind = infer._span(model, v)
    if ahead is None and not cut or kind(v.get("direction")) not in (None, "profile_normal"):
        return None
    try:
        moved = (before.cut(after) if cut else after.cut(before)) if before is not None else after
    except Exception:
        return None
    if not moved.Solids:
        return None
    used = {r for f in model.order if f.id != feature.id for r in infer._sketch_refs(f.value)}
    others = [s for s in model.sketches if s != stated and s not in used][:MAX_SKETCHES]
    box = moved.BoundBox
    size = max(after.BoundBox.DiagonalLength, box.DiagonalLength)
    for sid in [stated] + others:
        faces = outline(model, sid)
        if not faces:
            continue
        flat = Part.Compound(faces)
        for where, out in _places(model, feature, sid, box):
            la = ahead if ahead is not None else size
            lb = behind if behind is not None else size
            if la + lb <= 0:
                continue
            tool = placed(flat, where)
            tool.translate(out * -lb)
            b = tool.BoundBox
            b.add(App.BoundBox(*[x + y * (la + lb) for x, y in zip((b.XMin, b.YMin, b.ZMin), out)],
                               *[x + y * (la + lb) for x, y in zip((b.XMax, b.YMax, b.ZMax), out)]))
            if not _holds(b, box) or not cut and not _holds(after.BoundBox, b):
                continue
            try:
                tool = tool.extrude(out * (la + lb))
                eps = 1e-5 * moved.Volume
                if moved.cut(tool).Volume > eps:
                    continue
                if (tool.common(after) if cut else tool.cut(after)).Volume > eps:
                    continue
            except Exception:
                continue
            return sid, where
    return None


def _holds(a, b, tol=2e-3):
    return (a.XMin < b.XMin + tol and a.YMin < b.YMin + tol and a.ZMin < b.ZMin + tol
            and a.XMax > b.XMax - tol and a.YMax > b.YMax - tol and a.ZMax > b.ZMax - tol)


def _places(model, feature, sid, box):
    """[(placement, direction of the extrusion)]: the stated one, then the usual ones, with
    the sketch's origin where the model's projects and its axes along the model's."""
    r = ((model.sketches.get(sid) or {}).get("plane") or {}).get("resolved")
    reverse = model.flag((feature.value.get("direction") or {}).get("reversed"))
    if r:
        w = frame_placement(r)
        z = w.Rotation.multVec(V(0, 0, 1))
        yield w, z * (-1 if reverse else 1)
        yield w, z * (1 if reverse else -1)
    ahead, behind = infer._span(model, feature.value)
    planes = []
    with infer._result(model, feature):
        planes += infer._planes(model, feature)
    c = (V(box.XMin, box.YMin, box.ZMin), V(box.XMax, box.YMax, box.ZMax))
    axes = [V(1, 0, 0), V(0, 1, 0), V(0, 0, 1)]
    if r:
        z = vec(r["z_axis"])
        axes.sort(key=lambda a: -abs(a.dot(z)))
    for a in axes:  # from the ends of the moved material
        lo, hi = sorted((c[0].dot(a), c[1].dot(a)))
        for out, start, end in ((a, lo, hi), (a * -1, -hi, -lo)):
            planes.append((out, out * start))
            if ahead:
                planes.append((out, out * (end - ahead)))
            if behind:
                planes.append((out, out * (start + behind)))
    seen = set()
    for out, at in planes:
        for z in (out, out * -1):
            u = V(1, 0, 0) if abs(z.x) < 0.9 else V(0, 1, 0)
            u = (u - z * u.dot(z)).normalize()
            w = z.cross(u)
            home = z * at.dot(z)
            for k in range(4):
                x = u * math.cos(k * math.pi / 2) + w * math.sin(k * math.pi / 2)
                key = tuple(round(q, 4) for p in (home, z, x, out) for q in p)
                if key not in seen:
                    seen.add(key)
                    yield frame_placement({"origin": infer._d(home), "x_axis": infer._d(x), "normal": infer._d(z)}), out
