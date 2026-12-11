# SPDX-License-Identifier: LGPL-2.1-or-later
"""The difference between two solids, worked out in a separate FreeCAD with a time limit.

Booleans along tangent or free-form faces can keep the geometry kernel busy for minutes or
crash it, and nothing can interrupt it from inside."""

import os
import shutil
import subprocess
import sys

import FreeCAD as App
import Part

from .decoder import workdir

LIMIT = 25   # seconds


def program():
    """The windowless FreeCAD that belongs to the running one, or None."""
    base = os.path.join(App.getHomePath(), "bin")
    for n in ("freecadcmd", "FreeCADCmd", "freecadcmd.exe", "FreeCADCmd.exe"):
        if os.path.isfile(os.path.join(base, n)):
            return os.path.join(base, n)
    return None


def solids(shape):
    return [x for x in shape.Solids if x.Volume > 1e-7]


def split(have, want, tolerances=(0.0, 1e-5, 1e-4, 1e-3)):
    """(solids to cut from `have`, solids to add, tolerance) that turn it into `want`; or None.
    A boolean can end without an error and be wrong, so the result is put to the test."""
    change = abs(have.Volume - want.Volume)
    allowed = max(1e-5 * want.Volume, 4e-3 * change)
    for tol in tolerances:
        try:
            cut, add = (solids(a.cut([b], tol) if tol else a.cut(b)) for a, b in ((have, want), (want, have)))
            if not cut and not add:
                continue
            if abs(have.Volume - sum(x.Volume for x in cut) + sum(x.Volume for x in add) - want.Volume) > allowed:
                continue
            got = have
            for parts, op in ((cut, "cut"), (add, "fuse")):
                if parts:
                    c = compound(parts)
                    got = getattr(got, op)([c], tol) if tol else getattr(got, op)(c)
            if abs(got.Volume - want.Volume) <= allowed and got.Solids:
                return cut, add, tol
        except Exception:
            continue
    return None


def compound(parts):
    return parts[0] if len(parts) == 1 else Part.Compound(parts)


def difference(have, want):
    """The same, in a process of its own."""
    exe = program()
    if exe is None:
        return None
    folder = workdir()
    try:
        names = [os.path.join(folder, n) for n in ("have.brep", "want.brep", "cut.brep", "add.brep", "done")]
        have.exportBrep(names[0])
        want.exportBrep(names[1])
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = "import sys; sys.path.append(%r); from cad2freecad.trial import child; child(%r)" % (root, names)
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        try:
            subprocess.run([exe, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=LIMIT, **flags)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not os.path.isfile(names[4]):
            return None
        out = []
        for n in names[2:4]:
            s = Part.Shape()
            if os.path.isfile(n):
                s.read(n)
            out.append([] if s.isNull() else solids(s))
        with open(names[4]) as fh:
            return out[0], out[1], float(fh.read())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def child(names):
    try:
        have, want = Part.Shape(), Part.Shape()
        have.read(names[0])
        want.read(names[1])
        got = split(have, want)
        if got:
            for parts, n in zip(got, names[2:4]):
                if parts:
                    Part.Compound(parts).exportBrep(n)
            with open(names[4], "w") as fh:
                fh.write(repr(got[2]))
    except Exception:
        pass
    sys.stdout.flush()
    os._exit(0)
