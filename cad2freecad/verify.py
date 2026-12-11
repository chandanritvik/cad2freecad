# SPDX-License-Identifier: LGPL-2.1-or-later
"""Compare the rebuilt solids with the exact solids of the source file."""

import FreeCAD as App
import Part

REL = 1e-4     # relative volume and area
ABS = 0.01     # mm, centroid and bounding box (plus REL of the part's size)


def load_reference(path):
    s = Part.Shape()
    s.read(path)
    return s


def solids_of(doc, builder):
    """(label, solid) of every body in the result, in world position, copies included."""
    live = {b.obj.Name: b for b in builder.bodies if b.active and not b.shape.isNull()}
    out = []

    def visit(o, pl):
        if o.TypeId == "App::Link" and o.LinkedObject is not None and o.LinkedObject.TypeId == "App::Part":
            for x in o.LinkedObject.Group:
                visit(x, pl.multiply(o.Placement))
        elif o.TypeId == "App::Part":
            for x in o.Group:
                visit(x, pl.multiply(o.Placement))
        elif o.Name in live:
            for s in o.Shape.Solids:
                c = s.copy()
                c.Placement = pl.multiply(c.Placement)
                out.append((o.Label, c))

    for o in doc.Objects:
        if o.TypeId in ("App::Link", "App::Part") or o.Name in live:
            if o.getParentGeoFeatureGroup() is None:
                visit(o, App.Placement())
    return out


def measure(s):
    bb = s.BoundBox
    return {"volume": abs(s.Volume), "area": s.Area, "center": tuple(s.CenterOfMass),
            "box": (bb.XMin, bb.YMin, bb.ZMin, bb.XMax, bb.YMax, bb.ZMax), "size": bb.DiagonalLength}


def difference(a, b):
    """The first measure in which two solids differ, or None."""
    for k in ("volume", "area"):
        if abs(a[k] - b[k]) > REL * max(abs(b[k]), 1e-9):
            return "%s %.6g, original %.6g (%+.3f %%)" % (k, a[k], b[k], 100 * (a[k] - b[k]) / b[k])
    tol = ABS + REL * b["size"]
    d = sum((x - y) ** 2 for x, y in zip(a["center"], b["center"])) ** 0.5
    if d > tol:
        return "centre of mass is %.4g mm away" % d
    d = max(abs(x - y) for x, y in zip(a["box"], b["box"]))
    if d > tol * 3:
        return "bounding box differs by %.4g mm" % d
    return None


def compare(doc, builder, reference):
    """Pair each original solid with a rebuilt one."""
    got = [(n, measure(s)) for n, s in solids_of(doc, builder)]
    want = [measure(s) for s in reference.Solids] if reference else []
    unread = {b.obj.Label for b in builder.bodies if b.ids & builder.unread}
    rows, free = [], list(range(len(got)))
    for w in want:
        def far(i):
            g = got[i][1]
            d = sum((x - y) ** 2 for x, y in zip(g["center"], w["center"])) ** 0.5
            return abs(g["volume"] - w["volume"]) / max(w["volume"], 1e-9) + d / max(w["size"], 1e-9)
        if not free:
            rows.append({"body": None, "match": False, "detail": "missing: original volume %.6g mm3" % w["volume"], "volume": w["volume"], "got": 0.0})
            continue
        i = min(free, key=far)
        free.remove(i)
        why = difference(got[i][1], w)
        rows.append({"body": got[i][0], "match": why is None, "detail": why or "volume, area, centre and box agree",
                     "volume": w["volume"], "got": got[i][1]["volume"]})
    if any(not r["match"] for r in rows) and want and got and len(want) != len(got):
        from .exact import agrees, total
        if agrees(total([m for _, m in got]), total(want)):
            return [{"body": "(all bodies together)", "match": True, "volume": sum(w["volume"] for w in want), "got": sum(m["volume"] for _, m in got),
                     "detail": "volume, area, centre and box agree; the number of pieces differs (%d, original %d)" % (len(got), len(want))}]
    sheets = sum(f.Area for f in reference.Faces) - sum(f.Area for x in reference.Solids for f in x.Faces) if reference else 0
    mine = sum(o.Shape.Area for o in builder.surfaces)
    if not unread and (sheets > 1e-6 or mine > 1e-6):
        ok = abs(sheets - mine) <= REL * max(sheets, 1e-9)
        rows.append({"body": "(surfaces)", "match": ok, "volume": 0.0, "got": 0.0,
                     "detail": "the total area agrees" if ok else "area %.6g, original %.6g" % (mine, sheets)})
    for i in [i for i in free if got[i][0] in unread]:
        free.remove(i)
        rows.append({"body": got[i][0], "match": None, "volume": 0.0, "got": got[i][1]["volume"],
                     "detail": "not checked: the decoder cannot give the original as a closed solid"})
    for i in free:
        rows.append({"body": got[i][0], "match": False, "detail": "extra: the original has no such solid", "volume": 0.0, "got": got[i][1]["volume"]})
    return rows
