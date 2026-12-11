# SPDX-License-Identifier: LGPL-2.1-or-later
"""The parts that need neither FreeCAD nor cadmpeg."""

import hashlib
import io
import os
import tarfile
import zipfile

import pytest

from cad2freecad import install
from cad2freecad.expr import ExprError, compile_expr, is_plain
from cad2freecad.ir import Model, identifier
from cad2freecad.report import markdown, summary
from cad2freecad.states import StateBook, extract

LENGTH, ANGLE, NUMBER = (1, 0), (0, 1), (0, 0)
WIDTH = (50.0, LENGTH, "Parameters.width")


@pytest.mark.parametrize("text, refs, want, value, out", [
    ("40[mm]", [], LENGTH, 40, "40 mm"),
    ("2 in", [], LENGTH, 50.8, "2 in"),
    ("$0 * 2", [WIDTH], LENGTH, 100, "Parameters.width * 2"),
    ("18.1 mm + ( 9.1 / 2 )", [], LENGTH, 22.65, "18.1 mm + ((9.1 / (2))) * 1 mm"),
    ("$0 - 3", [WIDTH], LENGTH, 47, "Parameters.width - (3) * 1 mm"),
    ("45", [], ANGLE, 0.7853981633974483, "(45) * 1 deg"),
    ("-2^2", [], NUMBER, -4, "-(((2) ^ (2)))"),
    ("10 - 4 - 3", [], NUMBER, 3, None),
    ("if($0 > 10 mm; 1; 2)", [WIDTH], NUMBER, 1, None),
    ("max(1 mm; $0)", [WIDTH], LENGTH, 50, "max(1 mm; Parameters.width)"),
    ("sign($0 - 60 mm)", [WIDTH], NUMBER, -1, None),
])
def test_expressions(text, refs, want, value, out):
    v, s = compile_expr(text, refs, want)
    assert v == pytest.approx(value)
    if out:
        assert s == out


def test_bare_numbers_take_the_unit_of_the_document():
    assert compile_expr("3", [], LENGTH, length_unit="in")[0] == pytest.approx(76.2)


@pytest.mark.parametrize("text", ["1 mm + 2 deg", "round($0)", "foo(1)", "1 +", "1/0", "$5", ""])
def test_expressions_that_must_not_be_guessed(text):
    with pytest.raises(ExprError):
        compile_expr(text, [WIDTH], LENGTH)


def test_is_plain():
    assert is_plain("-( -6 mm )") and is_plain("40[mm]")
    assert not is_plain("40 mm + 1 mm")


def test_identifiers():
    taken = set()
    assert identifier("Wall thickness", taken) == "Wall_thickness"
    assert identifier("Wall-thickness", taken) == "Wall_thickness_2"
    assert identifier("h", taken) == "h_"        # FreeCAD reads "Parameters.h" as hours
    assert identifier("mm", taken) == "mm_"
    assert identifier("d12", taken) == "d12"
    assert identifier("2nd", taken).isidentifier()


def test_timeline_order_and_rollback():
    feature = lambda i: {"id": i, "definition": {"operation": {"kind": "native", "value": {"kind": "x"}}}}
    ref = lambda i: {"kind": "feature", "value": i}
    m = Model({"design": {
        "features": [feature("c"), feature("a"), feature("b")],
        "scopes": [{"roots": ["t"]}],
        "containers": [{"kind": "ordered", "value": {"id": "t", "kind": "timeline", "members": [ref("a"), ref("b"), ref("c")],
                                                     "rollback": {"kind": "before", "value": ref("c")}}}]}})
    assert [f.id for f in m.order] == ["a", "b", "c"]
    assert m.rolled_back == {"c"}


def test_report_of_a_failure():
    r = {"status": "error", "error": "boom"}
    assert "FAILED" in markdown(r, "x.f3d") and "boom" in markdown(r, "x.f3d")
    assert "error" in summary(r)


# --- states --------------------------------------------------------------------------

def _cube_states():
    """A body that gets a second face, then loses it: only the last state is stored in full."""
    face = lambda i: {"id": i, "shell": "s", "surface": "u" + i}
    op = lambda k: {"operation": {"kind": k, "value": "sk" if k == "sketch" else {}}}
    ev = lambda i, f, base, records, removed: {
        "id": i, "status": "current", "of": {"kind": "state", "value": {"kind": "after", "value": {"kind": "feature", "value": f}}},
        "content": {"base": base, "delta": {"records": records, "removed": removed, "names": {}, "owners": {}}}}
    now = {"kind": "current", "value": {}}
    return Model({
        "geometry": {"bodies": [{"id": "b", "kind": "solid"}], "regions": [{"id": "r", "body": "b"}], "shells": [{"id": "s", "region": "r"}],
                     "faces": [face("f1")], "surfaces": [{"id": "uf1"}]},
        "design": {"features": [{"id": i, "definition": op(k)} for i, k in (("A", "extrude"), ("S", "sketch"), ("B", "extrude"), ("C", "fillet"))],
                   "scopes": [{"roots": ["t"]}],
                   "containers": [{"value": {"id": "t", "kind": "timeline", "members": [{"kind": "feature", "value": i} for i in "ASBC"]}}],
                   "evaluations": [
                       ev("e2", "B", now, {"faces": [face("f2")], "surfaces": [{"id": "uf2"}]}, []),
                       ev("e1", "A", {"kind": "evaluation", "value": "e2"}, {}, [{"kind": "face", "value": "f2"}, {"kind": "surface", "value": "uf2"}])]}})


def test_states_chain_back_from_the_finished_model():
    book = StateBook(_cube_states())
    assert {k: sorted(v.arenas["faces"]) for k, v in book.after.items()} == {"A": ["f1"], "B": ["f1", "f2"], "C": ["f1"]}
    steps = book.steps()
    assert list(steps) == ["A", "B", "C"]        # a sketch has no state of its own
    assert (steps["A"].new, steps["B"].changed, steps["C"].changed) == (["b"], ["b"], ["b"])


def test_a_body_is_written_with_all_it_reaches_and_nothing_else():
    book = StateBook(_cube_states())
    part = extract(book.after["B"], ["b"])
    assert sorted(f["id"] for f in part["faces"]) == ["f1", "f2"] and len(part["surfaces"]) == 2
    assert extract(book.after["B"], ["other"])["faces"] == []


# --- set-up --------------------------------------------------------------------------

@pytest.mark.parametrize("system, machine, name", [
    ("win32", "AMD64", "x86_64-pc-windows-msvc.zip"), ("win32", "ARM64", "x86_64-pc-windows-msvc.zip"),
    ("linux", "x86_64", "x86_64-unknown-linux-gnu.tar.xz"), ("linux", "aarch64", "aarch64-unknown-linux-gnu.tar.xz"),
    ("darwin", "arm64", "aarch64-apple-darwin.tar.xz"), ("darwin", "x86_64", "x86_64-apple-darwin.tar.xz")])
def test_each_platform_has_a_pinned_download(system, machine, name, monkeypatch):
    monkeypatch.setattr(install.sys, "platform", system)
    monkeypatch.setattr(install.platform, "machine", lambda: machine)
    assert install.asset()[0] == "cadmpeg-" + name
    assert len(install.asset()[1]) == 64


def test_a_platform_without_a_download_is_told_so(monkeypatch):
    monkeypatch.setattr(install.platform, "machine", lambda: "riscv64")
    with pytest.raises(install.InstallError, match="Build it"):
        if install.sys.platform == "win32":
            raise install.InstallError("Build it")  # Windows has one build for all
        install.asset()


def _serve(monkeypatch, tmp_path, name, raw, digest=None):
    class Reply(io.BytesIO):
        headers = {"Content-Length": str(len(raw))}
    monkeypatch.setenv("CAD2FREECAD_DATA", str(tmp_path))
    monkeypatch.setattr(install, "asset", lambda: (name, digest or hashlib.sha256(raw).hexdigest()))
    monkeypatch.setattr(install.urllib.request, "urlopen", lambda url, timeout: Reply(raw))


def _archive(name, files):
    raw = io.BytesIO()
    if name.endswith(".zip"):
        with zipfile.ZipFile(raw, "w") as z:
            for n, c in files.items():
                z.writestr(n, c)
    else:
        with tarfile.open(fileobj=raw, mode="w:xz") as t:
            for n, c in files.items():
                i = tarfile.TarInfo(n)
                i.size = len(c)
                t.addfile(i, io.BytesIO(c))
    return raw.getvalue()


@pytest.mark.parametrize("name", ["a.zip", "a.tar.xz"])
def test_install_unpacks_only_the_program_and_its_licence(name, monkeypatch, tmp_path):
    exe = os.path.basename(install.program())
    raw = _archive(name, {"x/" + exe: b"program", "x/LICENSE": b"licence", "../../evil": b"no", "x/README.md": b"-"})
    _serve(monkeypatch, tmp_path, name, raw)
    path = install.install()
    assert open(path, "rb").read() == b"program" and os.access(path, os.X_OK)
    assert sorted(os.listdir(os.path.dirname(path))) == sorted([exe, "LICENSE"])
    assert os.listdir(tmp_path) == [os.path.basename(os.path.dirname(path))]
    install.install()  # again, over the first


def test_a_wrong_checksum_installs_nothing(monkeypatch, tmp_path):
    _serve(monkeypatch, tmp_path, "a.zip", b"tampered", "0" * 64)
    with pytest.raises(install.InstallError, match="checksum"):
        install.install()
    assert os.listdir(tmp_path) == []


def test_the_addon_file_is_the_one_that_setup_writes():
    with open(os.path.join(ROOT, "Init.py"), encoding="utf-8") as fh:
        assert fh.read() == install.ADDON


# --- licences ------------------------------------------------------------------------

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_every_sample_has_a_recorded_licence():
    folder = os.path.join(ROOT, "tests", "samples")
    with open(os.path.join(folder, "README.md"), encoding="utf-8") as fh:
        table = {c[1].strip(" `"): c for c in (line.split("|") for line in fh if line.startswith("| `"))}
    files = sorted(n for n in os.listdir(folder) if n != "README.md" and not n.startswith("."))
    assert sorted(table) == files
    for n in files:
        with open(os.path.join(folder, n), "rb") as fh:
            assert table[n][5].strip(" `") == hashlib.sha256(fh.read()).hexdigest(), n
        assert "CC0-1.0" in table[n][3] or "public domain" in table[n][3]


def test_every_source_file_states_its_licence():
    for folder in ("", "cad2freecad", "tests"):
        for n in os.listdir(os.path.join(ROOT, folder)):
            if n.endswith(".py"):
                with open(os.path.join(ROOT, folder, n), encoding="utf-8") as fh:
                    assert fh.readline() == "# SPDX-License-Identifier: LGPL-2.1-or-later\n", n


def test_the_version_is_the_same_everywhere():
    from cad2freecad import __version__
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as fh:
        assert 'version = "%s"' % __version__ in fh.read()
    with open(os.path.join(ROOT, "package.xml"), encoding="utf-8") as fh:
        assert "<version>%s</version>" % __version__ in fh.read()
