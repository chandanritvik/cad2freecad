# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exact shapes of the source's bodies after each feature, and comparison with them."""

import json

import Part

from .verify import measure


class Exact:
    """Loads, on demand, the body versions that decoder._states wrote."""

    def __init__(self, index_path):
        with open(index_path, encoding="utf-8") as fh:
            self.where = {(f, b): (path, solid) for f, b, solid, path in json.load(fh)}
        self.now = {}       # body id -> (shape, measures of its solids) as of the step being built
        self._cache = {}

    @staticmethod
    def _load(path, solid):
        s = Part.Shape()
        try:
            s.read(path)
        except Exception:
            return None
        while s.ShapeType == "Compound" and len(s.SubShapes) == 1:
            s = s.SubShapes[0]
        if not s.Faces:
            return None
        if solid and len(s.Solids) == 0:
            # A face was lost on the way. Where the rest still closes, it is the solid; else it is of no use.
            try:
                if len(s.Shells) != 1 or not s.Shells[0].isClosed():
                    return None
                s = Part.Solid(s.Shells[0])
            except Exception:
                return None
        if s.ShapeType == "Solid" and s.Volume < 0:
            s.reverse()
        return s

    def has(self, fid, body):
        return self.after(fid, body)[0] is not None

    def complete(self, fid, step):
        return all((fid, b) in self.where and self.after(fid, b)[0] is not None for b in step.new + step.changed if step.after.faces.get(b))

    def after(self, fid, body):
        """(shape, measures of its solids) of `body` after feature `fid`; (None, []) where it
        could not be read."""
        key = (fid, body)
        if key not in self._cache:
            s = self._load(*self.where[key]) if key in self.where else None
            if any(k[0] != fid for k in self._cache):
                self._cache = {}
            self._cache[key] = (s, [measure(x) for x in s.Solids] if s is not None else [])
        return self._cache[key]

    def advance(self, fid, step):
        """Make the state after `fid` the present one."""
        for b in step.gone:
            self.now.pop(b, None)
        for b in step.new + step.changed:
            self.now[b] = self.after(fid, b)


def total(ms):
    """The measures of several solids taken together."""
    v = sum(m["volume"] for m in ms) or 1e-12
    box = [f(m["box"][i] for m in ms) for f, i in zip((min,) * 3 + (max,) * 3, range(6))]
    return {"volume": sum(m["volume"] for m in ms), "area": sum(m["area"] for m in ms),
            "center": tuple(sum(m["center"][i] * m["volume"] for m in ms) / v for i in range(3)), "box": tuple(box),
            "size": sum((b - a) ** 2 for a, b in zip(box[:3], box[3:])) ** 0.5}


NO_ERROR = (0.0, 0.0, (0.0, 0.0, 0.0))


def error(have, want):
    """How far `have` is from `want`: volume, area and first moment, which add up over parts."""
    moment = lambda m: [c * m["volume"] for c in m["center"]]
    return (have["volume"] - want["volume"], have["area"] - want["area"], tuple(a - b for a, b in zip(moment(have), moment(want))))


def without(have, e):
    """`have` as it would be without the error `e`."""
    v = have["volume"] - e[0]
    return dict(have, volume=v, area=have["area"] - e[1],
                center=tuple((c * have["volume"] - m) / v for c, m in zip(have["center"], e[2])) if v else have["center"])


def agrees(have, want, was=None, loose=False):
    """True where two solids are the same. With `was`, what `want` was before the step, the
    measure is the size of the change: a small feature on a large part must not be lost in
    the tolerance. `loose` is for steps that stand in for a feature: a boolean along curved
    faces is not exact to the last digit."""
    v, size = want["volume"], want["size"]
    far = lambda a, b: sum((x - y) ** 2 for x, y in zip(a["center"], b["center"])) ** 0.5
    if was:
        dv, da, dc = abs(v - was["volume"]), abs(want["area"] - was["area"]), far(want, was)
        volume, area, center = max(5e-7 * v, 3e-4 * dv), max(1e-6 * want["area"], 2e-3 * da), max(2e-6 * size, 2e-3 * dc)
        if loose:
            volume, area, center = max(2e-5 * v, 5e-3 * dv), max(5e-5 * want["area"], 2e-2 * da), max(5e-5 * size, 2e-2 * dc)
    else:
        volume, area, center = 8e-5 * v, 8e-5 * want["area"], 8e-5 * size
    return (abs(have["volume"] - v) <= max(volume, 1e-9) and abs(have["area"] - want["area"]) <= area and far(have, want) <= max(center, 1e-6)
            and max(abs(x - y) for x, y in zip(have["box"], want["box"])) < 0.01 + 2e-4 * size)
