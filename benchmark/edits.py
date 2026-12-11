# SPDX-License-Identifier: LGPL-2.1-or-later
"""Runs inside FreeCAD: edit a migrated model as a person would, and see what happens.

For each sampled live feature one number is changed and the model recomputed. The edit
  works      - no object breaks, every finished body stays a valid shape, and the result changes
  is ignored - nothing breaks, but the finished bodies stay the same
  breaks     - an object fails, or a body that was valid no longer is
The number is then put back. An edit that does not come back to the same shape counts as broken.
"""

import json
import os
import sys
import time

import FreeCAD as App

NUMBERS = {  # type of object: (property, factor), the first that applies
    "PartDesign::Pad": [("Length", 1.04)], "PartDesign::Pocket": [("Length", 0.96)], "PartDesign::Hole": [("Diameter", 0.96), ("Depth", 0.96)],
    "PartDesign::Fillet": [("Radius", 0.9)], "PartDesign::Chamfer": [("Size", 0.9)], "PartDesign::Thickness": [("Value", 0.95)],
    "PartDesign::Revolution": [("Angle", 0.97)], "PartDesign::Groove": [("Angle", 0.97)], "PartDesign::Draft": [("Angle", 0.9)],
    "PartDesign::LinearPattern": [("Offset", 0.99), ("Length", 0.99)], "PartDesign::PolarPattern": [("Angle", 0.97), ("Offset", 0.97)],
    "PartDesign::AdditiveBox": [("Height", 1.04)], "PartDesign::AdditiveCylinder": [("Height", 1.04)], "PartDesign::AdditiveSphere": [("Radius", 1.04)],
    "Part::Extrusion": [("LengthFwd", 1.04)], "Part::Revolution": [("Angle", 0.97)], "Part::Offset": [("Value", 0.97)],
}


def finished(doc, names):
    out = []
    for n in names:
        o = doc.getObject(n)
        s = o.Shape
        if s.isNull():
            return None
        b = s.BoundBox
        out.append((s.Volume, s.Area, b.XMin, b.YMin, b.ZMin, b.XMax, b.YMax, b.ZMax))
    return out


def differs(a, b):
    return any(abs(x - y) > 1e-7 * max(1.0, abs(x), abs(y)) for p, q in zip(a, b) for x, y in zip(p, q))


def spread(items, n):
    """At most n of them, evenly over the history."""
    return items if len(items) <= n else [items[i * len(items) // n] for i in range(n)]


def numbers(doc, report):
    """[(kind, label, get, set)] of what a person could edit."""
    feats, dims, params = [], [], []
    for f in report["features"]:
        if f["status"] not in ("built", "approximate"):
            continue
        for o in filter(None, map(doc.getObject, f["objects"][:1])):
            if o.TypeId == "Sketcher::SketchObject":
                for i, c in enumerate(o.Constraints):
                    if c.Name and c.Driving and c.Type in ("Distance", "DistanceX", "DistanceY", "Radius", "Diameter") \
                            and not any(p.endswith("." + c.Name) for p, _ in o.ExpressionEngine):
                        dims.append(("dimension", "%s.%s" % (o.Label, c.Name), lambda o=o, i=i: o.getDatum(i).Value, lambda v, o=o, i=i: o.setDatum(i, App.Units.Quantity(v, App.Units.Length)), 1.02))
                continue
            for prop, factor in NUMBERS.get(o.TypeId, []):
                if not hasattr(o, prop) or prop == "Length" and getattr(o, "Type", "Length") != "Length" and o.TypeId[12:] in ("Pad", "Pocket"):
                    continue
                if any(p == prop for p, _ in o.ExpressionEngine):
                    continue  # driven by a parameter, which is edited below
                v = getattr(getattr(o, prop), "Value", getattr(o, prop))
                if v:
                    feats.append(("feature", o.Label, lambda o=o, p=prop: getattr(getattr(o, p), "Value", getattr(o, p)), lambda v, o=o, p=prop: setattr(o, p, v), factor))
                    break
    ps = doc.getObject("Parameters")
    driven = {p for p, _ in ps.ExpressionEngine} if ps else set()
    for p in ps.PropertiesList if ps else []:
        if ps.getGroupOfProperty(p) == "User parameters" and p not in driven and ps.getTypeIdOfProperty(p) in ("App::PropertyDistance", "App::PropertyFloat"):
            if getattr(getattr(ps, p), "Value", getattr(ps, p)):
                params.append(("parameter", p, lambda p=p: getattr(getattr(ps, p), "Value", getattr(ps, p)), lambda v, p=p: setattr(ps, p, v), 1.02))
    return spread(feats, 12) + spread(dims, 6) + spread(params, 6)


def main(path, report_path, result, limit):
    end = time.monotonic() + limit
    with open(report_path, encoding="utf-8") as fh:
        report = json.load(fh)
    doc = App.openDocument(path)
    doc.recompute()
    # Where a body has an editable twin, that is the one a person would edit.
    names = [(b.get("editable") or b)["name"] for b in report["bodies"]]
    names += [o.Name for o in doc.Objects if o.TypeId in ("Part::Extrusion", "Part::Revolution", "Part::Loft") and o.Visibility]
    base = finished(doc, names)
    broken = {o.Name for o in doc.Objects if not o.isValid()}
    faulty = {n for n in names if not doc.getObject(n).Shape.isValid()}  # before any edit
    out = {"bodies": len(names), "edits": [], "opens_clean": not broken and not faulty and base is not None}
    for kind, label, get, put, factor in numbers(doc, report) if base else []:
        if time.monotonic() > end:
            out["cut_short"] = True
            break
        was = get()
        try:
            put(was * factor)
            doc.recompute()
            now = finished(doc, names)
            bad = {o.Name for o in doc.Objects if not o.isValid()} - broken
            fine = now is not None and not bad and all(n in faulty or doc.getObject(n).Shape.isValid() for n in names)
            what = "breaks" if not fine else "works" if differs(now, base) else "is ignored"
        except Exception:
            what = "breaks"
        try:
            put(was)
            doc.recompute()
            back = finished(doc, names)
            if back is None or differs(back, base):
                what = "breaks"
                doc = None
        except Exception:
            doc = None
        out["edits"].append([kind, label, what])
        if doc is None:
            break  # the model is no longer the one to be tested
        with open(result, "w", encoding="utf-8") as fh:
            json.dump(out, fh)
    with open(result, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    sys.stdout.flush()
    os._exit(0)
