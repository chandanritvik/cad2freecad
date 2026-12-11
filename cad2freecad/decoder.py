# SPDX-License-Identifier: LGPL-2.1-or-later
"""Run cadmpeg, the open-source (Apache-2.0) decoder for native CAD files.

cadmpeg is called as an external program; none of its code is included here.
"""

import json
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

from . import install, states
from .ir import SUPPORTED_IR, Model

SUPPORTED = (".f3d", ".f3z", ".sldprt", ".json")


class DecodeError(RuntimeError):
    pass


class NoDecoder(DecodeError):
    def __init__(self):
        super().__init__("cadmpeg was not found. Run 'cad2freecad --setup' to download it, or set the CADMPEG "
                         "environment variable to the full path of your own copy.")


def find_cadmpeg():
    """Path of the cadmpeg program: the one named by CADMPEG, this tool's own copy, or one
    that is installed. GUI apps often lack the shell's PATH, so the usual places are tried too."""
    explicit = os.environ.get("CADMPEG")
    if explicit:
        if os.path.isfile(explicit):
            return explicit
        raise DecodeError("CADMPEG is set to %r, which is not a file." % explicit)
    if os.path.isfile(install.program()):
        return install.program()
    home = os.path.expanduser("~")
    places = [os.path.join(home, ".cargo", "bin"), os.path.join(home, ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    found = shutil.which("cadmpeg") or shutil.which("cadmpeg", path=os.pathsep.join(places))
    if not found:
        raise NoDecoder()
    return found


def workdir():
    """A new folder for intermediate files, inside the home folder: a FreeCAD from Flatpak
    or Snap cannot see the system's temporary folder."""
    base = os.path.join(install.data_dir(), "work")
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(dir=base)


def _run(args):
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}  # no console flashing up
    r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", **flags)
    return r.returncode, r.stdout


def decode(source, workdir):
    """Decode `source` into `workdir`.

    Returns {"ir": path, "step": path or None, "losses": [text]}. `losses` is what
    the decoder itself could not read, which no later stage can bring back.
    """
    source = os.path.abspath(source)
    if not os.path.isfile(source):
        raise DecodeError("No such file: %s" % source)
    ext = os.path.splitext(source)[1].lower()
    if ext not in SUPPORTED:
        raise DecodeError("Unsupported file type %r. Supported: %s" % (ext, ", ".join(SUPPORTED)))
    exe = find_cadmpeg()
    ir = os.path.join(workdir, "model.cadir.json")
    step = os.path.join(workdir, "reference.step")
    report = os.path.join(workdir, "decode-report.json")

    if ext == ".json":
        shutil.copyfile(source, ir)
    else:
        code, out = _run([exe, "convert", source, "-o", ir, "--force", "--report", report])
        if code != 0 or not os.path.isfile(ir):
            raise DecodeError("cadmpeg could not read %s:\n%s" % (os.path.basename(source), out.strip()[-2000:]))
    extra = os.path.join(workdir, "model.cadir.fidelity.json")  # large, and only of use to write the file back
    if os.path.exists(extra):
        os.remove(extra)
    with open(ir, encoding="utf-8") as fh:
        version = str(json.load(fh).get("ir_version"))
    if version.split(".")[0] != SUPPORTED_IR:
        raise DecodeError("cadmpeg wrote CADIR version %s; this release reads version %s." % (version, SUPPORTED_IR))

    # The exact B-rep. A file that holds only sketches has none: that is not an error.
    code, _ = _run([exe, "convert", source, "-o", step, "--force", "--reject-empty"])
    return {"ir": ir, "step": step if code == 0 and os.path.isfile(step) else None, "losses": _losses(report),
            "states": _states(exe, ir, workdir)}


def _states(exe, ir, workdir):
    """Write the exact shape of each body after each feature that changed it. Returns the
    path of an index, or None: the rebuild then has only the finished solid to go by."""
    folder = os.path.join(workdir, "states")
    os.makedirs(folder, exist_ok=True)
    out, jobs = [], []
    try:
        model = Model.load(ir)
        with ThreadPoolExecutor(min(8, os.cpu_count() or 1)) as pool:
            for n, (feature, body, solid, content) in enumerate(states.versions(model, states.StateBook(model))):
                step = os.path.join(folder, "%05d.step" % n)
                states.dump(content, step + ".cadir.json")
                jobs.append(pool.submit(_write_step, exe, step))
                out.append([feature, body, solid, step])
            for j in jobs:
                j.result()
    except (OSError, KeyError, ValueError, MemoryError, RecursionError):
        return None
    out = [x for x in out if os.path.isfile(x[3])]
    if not out:
        return None
    index = os.path.join(workdir, "states.json")
    with open(index, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    return index


def _write_step(exe, path):
    try:
        _run([exe, "convert", path + ".cadir.json", "-o", path, "--force"])
    finally:
        os.remove(path + ".cadir.json")


def _losses(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    found = []

    def walk(node):
        if isinstance(node, dict):
            if "severity" in node and ("message" in node or "code" in node):
                if node["severity"] != "info":
                    code = node.get("code", "?")
                    if isinstance(code, dict):
                        code = (code.get("value") or {}).get("code") or code.get("kind")
                    found.append("%s: %s" % (code, node.get("message", "")))
            else:
                for v in node.values():
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return list(dict.fromkeys(found))
