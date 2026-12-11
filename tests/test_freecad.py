# SPDX-License-Identifier: LGPL-2.1-or-later
"""End-to-end tests: they need FreeCAD, and for the sample files cadmpeg.

Set FREECADCMD and CADMPEG where the programs are not in a usual place.
"""

import json
import math
import os
import shutil
import subprocess

import pytest

from cadir import XY, Doc, amount, circle, lit, named, xyz
from cad2freecad import install
from cad2freecad.cli import ROOT, find_freecad, migrate
from cad2freecad.report import tally
from cad2freecad.decoder import DecodeError, find_cadmpeg

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.join(HERE, "samples")


def _have(fn):
    try:
        return fn()
    except DecodeError:
        return None


FREECAD = _have(find_freecad)
needs_freecad = pytest.mark.skipif(not FREECAD, reason="FreeCAD not found")
needs_both = pytest.mark.skipif(not (FREECAD and _have(find_cadmpeg)), reason="FreeCAD or cadmpeg not found")


def run(code, tmp_path):
    """Run `code` in FreeCAD; it fills the dict `out`."""
    result = tmp_path / "out.json"
    script = tmp_path / "script.py"
    script.write_text("# -*- coding: utf-8 -*-\nimport sys, os, json, traceback\nsys.path.insert(0, %r)\nimport FreeCAD as App\nout = {}\ntry:\n%s\nexcept Exception:\n"
                      "    out['error'] = traceback.format_exc()\njson.dump(out, open(%r, 'w'))\nsys.stdout.flush()\nos._exit(0)\n"
                      % (ROOT, "\n".join("    " + x for x in code.strip().splitlines()), str(result)), encoding="utf-8")
    r = subprocess.run(FREECAD + ["-c", "exec(open(%r, encoding='utf-8').read())" % str(script)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=300)
    assert result.exists(), r.stdout[-3000:]
    out = json.loads(result.read_text())
    assert "error" not in out, out["error"]
    return out


# --- real files --------------------------------------------------------------

@needs_both
@pytest.mark.parametrize("name, live", [
    ("cut_blind_flip.SLDPRT", 2),
    ("extrude_two_dir_through_all.SLDPRT", 2),       # bound to the wrong sketch by the decoder
    ("nist_ctc_01_asme1_rd_sw1802.SLDPRT", 10),      # an industrial part
    ("extrude_sign_user_parameter.f3d", 2),
    ("suppressed_grid_corner.f3d", 3),
    ("circular_suppressed.f3d", 3),
    ("thin_extrude_open_far_end_side1.f3d", 1),      # a thin wall along an open profile
    ("region_A.f3d", 1),                             # some regions of a sketch with crossing curves
    ("two_target_pattern.f3d", 4),
    ("combine_keep_tools.f3d", 3),
    ("reverse_normal_two_bodies.f3d", 3),            # surface bodies
    ("occurrence_moved_second_instance.f3d", 2),     # components
])
def test_sample(name, live, tmp_path):
    r = migrate(os.path.join(SAMPLES, name), str(tmp_path / "x.FCStd"))
    assert r["status"] == "verified", r
    assert tally(r) == (live, 0, 0)
    assert r["checked_steps"] >= live
    assert (tmp_path / "x.FCStd").exists() and (tmp_path / "x.report.md").exists()


@needs_both
def test_file_name_and_folder_outside_ascii(tmp_path):
    folder = tmp_path / "Größe 部品"
    folder.mkdir()
    src = folder / "Teil №1.SLDPRT"
    shutil.copyfile(os.path.join(SAMPLES, "cut_blind_flip.SLDPRT"), src)
    r = migrate(str(src), str(folder / "Ergebnis é.FCStd"))
    assert r["status"] == "verified", r
    assert (folder / "Ergebnis é.FCStd").exists()


@needs_both
def test_a_step_that_cannot_be_built_is_patched_and_the_rest_stays_live(tmp_path):
    """Break one feature of a real file: the step's own recorded shape must stand in for it,
    and an edit of an earlier feature must still go through."""
    out = run("""
from cad2freecad import decoder, builder
from cad2freecad.worker import migrate_into
def broken(self, f):
    raise builder.Unsupported("broken for the test")
real = builder.Builder._do_extrude
builder.Builder._do_extrude = lambda self, f: broken(self, f) if f.name == 'Cut-Extrude1' else real(self, f)
work = %r
got = decoder.decode(%r, work)
doc = App.newDocument('x')
r = migrate_into(doc, got['ir'], got['step'], got['losses'], got['states'])
out['status'] = r['status']
out['features'] = {x['name']: x['status'] for x in r['features']}
out['bodies'] = r['bodies']
body = [o for o in doc.Objects if o.TypeId == 'PartDesign::Body' and o.Visibility][0]
pad = [o for o in doc.Objects if o.TypeId == 'PartDesign::Pad'][0]
before = body.Shape.Volume
pad.Length = pad.Length.Value + 5
doc.recompute()
out['grew'] = body.Shape.Volume - before
""" % (str(tmp_path), os.path.join(SAMPLES, "cut_blind_flip.SLDPRT")), tmp_path)
    assert out["features"]["Cut-Extrude1"] == "patched"
    assert out["features"]["Boss-Extrude1"] == "built"
    assert out["status"] == "matches-with-fixed-steps"      # never "verified"
    assert out["bodies"][0]["live"] == 1 and out["bodies"][0]["fixed"] == 1
    assert abs(out["grew"]) > 1000


@needs_both
def test_a_feature_that_cannot_even_be_patched_is_left_out_and_the_rest_stays_live(tmp_path):
    out = run("""
from cad2freecad import decoder, builder
from cad2freecad.worker import migrate_into
def broken(self, *a):
    raise builder.Unsupported("broken for the test")
builder.Builder._do_fillet = broken
builder.Builder._patch = broken
work = %r
got = decoder.decode(%r, work)
doc = App.newDocument('x')
r = migrate_into(doc, got['ir'], got['step'], got['losses'], got['states'])
out['status'] = r['status']
out['solids'] = [x['match'] for x in r['solids']]
out['features'] = {x['name']: x['status'] for x in r['features']}
row = r['bodies'][0]
out['row'] = row
shown, live = doc.getObject(row['name']), doc.getObject(row['editable']['name'])
out['visible'] = [shown.Visibility, live.Visibility]
before = live.Shape.Volume
pad = next(o for o in doc.Objects if o.Label == 'Boss-Extrude1')
pad.Length = pad.Length.Value + 5
doc.recompute()
out['grew'] = live.Shape.Volume - before
""" % (str(tmp_path), os.path.join(SAMPLES, "nist_ctc_01_asme1_rd_sw1802.SLDPRT")), tmp_path)
    assert out["features"]["Fillet1"] == out["features"]["Fillet2"] == "left out"
    assert [k for k, v in out["features"].items() if v == "frozen"] == ["Finished"]
    assert out["status"] == "exact-and-editable-apart"
    assert out["solids"] == [True] and out["visible"] == [True, False]
    e = out["row"]["editable"]
    assert out["row"]["live"] == 0 and e["live"] >= 7 and set(e["missing"]) >= {"Fillet1", "Fillet2"} and abs(e["volume"]) < 0.01
    assert out["grew"] > 1000


EDIT = """
d = App.openDocument(%r)
bodies = [o for o in d.Objects if o.TypeId == 'PartDesign::Body']
volume = lambda: sum(b.Shape.Volume for b in bodies)
broken = lambda: [o.Label for o in d.Objects if not o.isValid()]
d.recompute()
out['before'] = volume()
%s
d.recompute()
out['after'], out['broken'] = volume(), broken()
"""


@needs_both
def test_user_parameter_drives_the_model(tmp_path):
    f = str(tmp_path / "x.FCStd")
    migrate(os.path.join(SAMPLES, "extrude_sign_user_parameter.f3d"), f)
    out = run(EDIT % (f, "p = d.getObject('Parameters')\np.neg_ = p.neg_ * 1.5"), tmp_path)
    # The parameter is the depth of a hole of radius 3: 6 mm becomes 9 mm.
    assert out["before"] - out["after"] == pytest.approx(math.pi * 9 * 3, rel=1e-6)
    assert out["broken"] == []


@needs_both
def test_industrial_part_survives_edits(tmp_path):
    f = str(tmp_path / "x.FCStd")
    migrate(os.path.join(SAMPLES, "nist_ctc_01_asme1_rd_sw1802.SLDPRT"), f)
    out = run(EDIT % (f, "\n".join((
        "pad = next(o for o in d.Objects if o.Label == 'Boss-Extrude1')", "pad.Length = pad.Length.Value + 10", "d.recompute()",
        "hole = next(o for o in d.Objects if o.TypeId == 'PartDesign::Hole')", "hole.Diameter = hole.Diameter.Value + 2", "d.recompute()",
        "fillet = next(o for o in d.Objects if o.TypeId == 'PartDesign::Fillet')", "fillet.Radius = fillet.Radius.Value * 0.8"))), tmp_path)
    assert out["after"] > out["before"] * 1.05
    assert out["broken"] == []


@needs_both
def test_setup_adds_it_to_freecad(tmp_path, monkeypatch):
    for k in ("FREECAD_USER_HOME", "FREECAD_USER_DATA", "FREECAD_USER_TEMP"):
        monkeypatch.setenv(k, str(tmp_path))
    folder = install.install_addon(FREECAD)
    assert os.path.realpath(folder).startswith(os.path.realpath(str(tmp_path)))
    assert install.install_addon(FREECAD) == folder  # again, over the first
    out = run("""
sys.path.remove(%r)
d = App.newDocument('x')
App.loadFile(%r)
import cad2freecad
out['from'] = cad2freecad.__file__
out['type'] = App.getImportType('f3d')
out['report'] = [o.Text for doc in App.listDocuments().values() for o in doc.Objects if o.Name == 'MigrationReport']
""" % (ROOT, os.path.join(SAMPLES, "two_target_pattern.f3d")), tmp_path)
    assert os.path.realpath(out["from"]).startswith(os.path.realpath(folder))
    assert out["type"] == ["cad2freecad.fcimport"]
    assert "**VERIFIED" in out["report"][0]


@needs_both
def test_import_inside_freecad(tmp_path):
    out = run("""
import runpy
runpy.run_path(os.path.join(%r, 'Init.py'))
out['type'] = App.getImportType('f3d')
from cad2freecad import fcimport
doc = fcimport.open(%r)
out['objects'] = sorted({o.TypeId for o in doc.Objects})
out['report'] = doc.getObject('MigrationReport').Text
""" % (ROOT, os.path.join(SAMPLES, "two_target_pattern.f3d")), tmp_path)
    assert "cad2freecad.fcimport" in out["type"]
    assert "PartDesign::LinearPattern" in out["objects"]
    assert "**VERIFIED" in out["report"]


# --- features that no redistributable sample covers --------------------------

def build(doc, tmp_path, code=""):
    """Build a synthetic document and return what `code` measures on it."""
    path = str(tmp_path / "m.cadir.json")
    doc.dump(path)
    return run("""
from cad2freecad.ir import Model
from cad2freecad.builder import Builder
d = App.newDocument('t')
b = Builder(Model.load(%r), d)
b.run()
out['results'] = [(r['type'], r['status'], r['notes']) for r in b.results]
bodies = [x.obj for x in b.bodies if x.active]
out['volumes'] = sorted(x.Shape.Volume for x in bodies)
out['z'] = [(x.Shape.BoundBox.ZMin, x.Shape.BoundBox.ZMax) for x in bodies]
%s
""" % (path, code), tmp_path)


def all_built(out):
    return [r for r in out["results"] if r[1] == "skipped"] == []


@needs_freecad
def test_formula_survives(tmp_path):
    m = Doc()
    w = m.parameter("width", 20.0)
    h = m.parameter("height", 12.0, "$0 / 2 + 2[mm]", ["p_width"])
    s = m.rectangle(0, 0, 20, 10, relations=[{"kind": "length", "value": {"of": ["s0e0"], "value": w}}])
    m.extrude(s, h)
    out = build(m, tmp_path, "P = d.getObject('Parameters')\nP.width = 40\nd.recompute()\nout['edited'] = bodies[0].Shape.Volume")
    assert all_built(out)
    assert out["volumes"] == [pytest.approx(20 * 10 * 12)]
    assert out["edited"] == pytest.approx(40 * 10 * 22)     # the sketch stays a rectangle, and the height follows the formula


@needs_freecad
def test_a_sketch_without_relations_holds_its_shape(tmp_path):
    """The source's relations are unreadable: an edit must still move only what it means, and can be taken back."""
    m = Doc()
    m.extrude(m.rectangle(0, 0, 20, 10), 5)
    out = build(m, tmp_path, """
sk = next(o for o in d.Objects if o.TypeId == 'Sketcher::SketchObject')
out['free'] = sk.DoF
i = next(i for i, c in enumerate(sk.Constraints) if abs(c.Value - 20) < 1e-9)
for v in (33, 20):
    sk.setDatum(i, v)
    d.recompute()
    out.setdefault('after', []).append(bodies[0].Shape.Volume)
""")
    assert out["free"] == 0
    assert out["after"] == [pytest.approx(33 * 10 * 5), pytest.approx(20 * 10 * 5)]


@needs_freecad
def test_dimensions_known_by_value_only(tmp_path):
    m = Doc()
    s = m.rectangle(0, 0, 20, 10)
    own = m.design["features"][-1]["id"]
    m.parameter("D1", 20.0, owner=own)      # only the width is 20
    m.parameter("D2", 7.0, owner=own)       # nothing is 7
    m.extrude(s, 5)
    two = m.sketch([circle((30, 0), 3), circle((50, 0), 3)])
    m.parameter("D9", 3.0, owner=m.design["features"][-1]["id"])   # either circle could be meant
    m.extrude(two, 5)
    out = build(m, tmp_path, "out['names'] = sorted(c.Name for o in d.Objects if o.TypeId == 'Sketcher::SketchObject' for c in o.Constraints if c.Name)")
    assert all_built(out)
    assert out["names"] == ["D1_"]


@needs_freecad
@pytest.mark.parametrize("side, volume", [
    ("inside", 20 * 30 * 10 - 18 * 28 * 8), ("outside", 22 * 32 * 12 - 20 * 30 * 10)])
def test_closed_shell(side, volume, tmp_path):
    m = Doc()
    m.extrude(m.rectangle(0, 0, 20, 30), 10)
    m.feature("shell", {"removed": named(), "faces": [], "thickness": {"kind": "one_side", "value": {"value": lit(1.0), "side": {"kind": side}}}})
    out = build(m, tmp_path)
    assert all_built(out)
    assert out["volumes"] == [pytest.approx(volume)]


@needs_freecad
def test_split_then_delete_is_not_guessed(tmp_path):
    m = Doc()
    m.extrude(m.rectangle(0, 0, 20, 30), 10)
    plane = {"inputs": [], "resolved": {"origin": xyz(5, 0, 0), "normal": xyz(1, 0, 0), "x_axis": xyz(0, 1, 0)}}
    f = m.feature("split", {"mode": {"kind": "by_tools", "targets": named({"target": {"kind": "native", "value": {}}}),
                                     "tools": dict(plane, kind="plane"), "kept": {"kind": "all", "value": {"form": "bodies"}}}})
    m.feature("delete_bodies", {"bodies": named({"target": {"kind": "native", "value": {"within": {"kind": "feature", "value": f}}}}),
                                "retain": "delete_selected"})
    out = build(m, tmp_path)
    assert out["volumes"] == [pytest.approx(5 * 30 * 10), pytest.approx(15 * 30 * 10)]
    # Nothing in the document says which half goes: it must stay, and be reported.
    assert out["results"][-1][1] == "skipped"


@needs_freecad
def test_revolve_cut_and_two_sided(tmp_path):
    m = Doc()
    axis = {"inputs": [], "resolved": {"origin": xyz(0, 0, 0), "direction": xyz(0, 1, 0)}}
    full = {"kind": "between", "start": {"kind": "at_origin"}, "end": amount(2 * math.pi)}
    v = lambda sid, boolean: {"profile": named({"target": {"kind": "sketch", "value": sid}}), "axis": axis, "span": full,
                              "output": {"body": {"kind": "solid"}, "boolean": boolean}}
    m.feature("revolve", v(m.rectangle(0, 0, 10, 20), {"kind": "new_body"}))
    m.feature("revolve", v(m.rectangle(0, 15, 4, 20), {"kind": "apply", "op": {"kind": "cut"}}))
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(math.pi * (100 * 20 - 16 * 5), rel=1e-6)]


@needs_freecad
def test_extrude_extents(tmp_path):
    for span, box in (
        ({"kind": "between", "start": amount(3), "end": amount(5)}, (-3, 5)),
        ({"kind": "between", "start": {"kind": "at_origin"}, "end": amount(-5)}, (-5, 0)),
        ({"kind": "between", "start": amount(4), "end": {"kind": "at_origin"}}, (-4, 0)),
        ({"kind": "between", "start": amount(-2), "end": amount(6)}, (2, 6)),
        ({"kind": "symmetric", "amount": lit(6.0), "measure": "total"}, (-3, 3)),
        ({"kind": "symmetric", "amount": lit(6.0), "measure": "per_side"}, (-6, 6)),
    ):
        m = Doc()
        m.extrude(m.rectangle(0, 0, 4, 4), 1, span=span)
        out = build(m, tmp_path)
        assert all_built(out), (span, out["results"])
        assert out["z"][0] == [pytest.approx(box[0], abs=1e-6), pytest.approx(box[1], abs=1e-6)], span


@needs_freecad
def test_spline_profile(tmp_path):
    m = Doc()
    uv = lambda x, y: {"u": float(x), "v": float(y)}
    top = {"kind": "nurbs", "value": {"degree": 2, "periodic": False, "knots": [0, 0, 0, 1, 1, 1],
                                      "poles": {"kind": "polynomial", "points": [uv(10, 0), uv(5, 10), uv(0, 0)]}}}
    from cadir import line
    m.extrude(m.sketch([line((0, 0), (10, 0)), top]), 3)
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(3 * 10 * 10 / 3, rel=1e-6)]  # a parabola: 2/3 of half the pole's height


@needs_freecad
def test_hole_with_counterbore_and_primitives(tmp_path):
    m = Doc()
    m.feature("primitive", {"shape": {"kind": "box", "value": {"size": [lit(40.0), lit(40.0), lit(10.0)]}},
                            "placement": {"inputs": [], "resolved": XY}, "output": {"body": {"kind": "solid"}, "boolean": {"kind": "new_body"}}})
    top = dict(XY, origin=xyz(0, 0, 10))
    s = m.sketch([{"kind": "point", "value": {"u": 10.0, "v": 10.0}}, {"kind": "point", "value": {"u": 30.0, "v": 30.0}}], frame=top)
    m.feature("hole", {"positions": {"kind": "points", "value": {"points": named({"target": {"kind": "sketch", "value": s}})}},
                       "shape": {"kind": "bore", "diameter": lit(4.0), "bottom": {"kind": "flat"},
                                 "head": {"kind": "counterbore", "value": {"diameter": lit(8.0), "depth": lit(3.0)}}},
                       "extent": {"kind": "through_all"}})
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(16000 - 2 * math.pi * (4 * 7 + 16 * 3), rel=1e-6)]


@needs_freecad
def test_hole_at_picked_points_only(tmp_path):
    m = Doc()
    m.extrude(m.rectangle(0, 0, 40, 40), 10)
    points = [{"kind": "point", "value": {"u": float(p), "v": float(p)}} for p in (10, 20, 30)]
    s = m.sketch(points, frame=dict(XY, origin=xyz(0, 0, 10)))
    m.feature("hole", {"positions": {"kind": "points", "value": {"points": named({"target": {"kind": "sketch_entity", "value": s + "e1"}})}},
                       "shape": {"kind": "bore", "diameter": lit(4.0), "bottom": {"kind": "flat"}, "head": {"kind": "plain"}},
                       "extent": amount(5)})
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(16000 - math.pi * 4 * 5, rel=1e-6)]


@needs_freecad
def test_circular_pattern_with_literal_angle(tmp_path):
    m = Doc()
    m.extrude(m.sketch([circle((0, 0), 20)]), 5)
    seed = m.extrude(m.sketch([circle((12, 0), 2)]), 5, op="cut")
    axis = {"inputs": [], "resolved": {"origin": xyz(0, 0, 0), "direction": xyz(0, 0, 1)}}
    m.feature("pattern", {"seeds": {"kind": "features", "features": named({"target": {"kind": "feature_result", "value": seed}})},
                          "layout": {"kind": "circular", "value": {"axis": axis, "angular": {
                              "spacing": {"kind": "pitch", "value": {"count": lit(4), "pitch": lit(math.pi / 2)}}}}},
                          "instances": {"kind": "implicit", "value": []}})
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(math.pi * 5 * (400 - 4 * 4), rel=1e-6)]


@needs_freecad
def test_fillet_chamfer_by_witness(tmp_path):
    m = Doc()
    m.extrude(m.rectangle(0, 0, 20, 20), 10)
    edge = lambda x, y: named({"target": {"kind": "native", "value": {}}, "witness": {"point": xyz(x, y, 5), "direction": xyz(0, 0, 1)}})
    m.feature("fillet", {"sets": [{"kind": "edges", "edges": edge(0, 0), "section": {"size": {"kind": "radius", "value": lit(3.0)}}}]})
    m.feature("chamfer", {"sets": [{"edges": edge(20, 20), "size": {"kind": "distance", "value": lit(2.0)}}]})
    out = build(m, tmp_path)
    assert all_built(out), out["results"]
    assert out["volumes"] == [pytest.approx(4000 - 10 * (9 - math.pi * 9 / 4) - 10 * 2, rel=1e-6)]


@needs_freecad
def test_one_bad_feature_does_not_end_the_migration(tmp_path):
    m = Doc()
    m.extrude(m.rectangle(0, 0, 20, 20), 10)
    m.extrude("no such sketch", 5, op="join")
    m.extrude(m.sketch([circle((10, 10), 2)]), 10, op="cut")
    out = build(m, tmp_path)
    assert [r[1] for r in out["results"]].count("skipped") == 1
    assert out["volumes"] == [pytest.approx(4000 - math.pi * 4 * 10, rel=1e-6)]
