# SPDX-License-Identifier: LGPL-2.1-or-later
"""Fetch cadmpeg, the decoder: one pinned release, checked by its SHA-256."""

import hashlib
import io
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

VERSION = "0.7.4"
URL = "https://github.com/cadmpeg/cadmpeg/releases/download/v%s/%s"
# From the release's own checksums. A new version needs a new line for each platform.
FILES = {
    ("darwin", "arm64"): ("cadmpeg-aarch64-apple-darwin.tar.xz", "0c686001f8c72c8d027881613805e7d5a5c455ade0d753b6dab45590b41abeb8"),
    ("darwin", "x86_64"): ("cadmpeg-x86_64-apple-darwin.tar.xz", "56dafe9afc27ad216b5ff95d0fcd25dd81524a1bbc090e2c20ca9b39d2645cf7"),
    ("linux", "arm64"): ("cadmpeg-aarch64-unknown-linux-gnu.tar.xz", "4843da57e5ef2e3ffc8a63a71fa6b5b3bab4226e8d24a98b42f15c172756533f"),
    ("linux", "x86_64"): ("cadmpeg-x86_64-unknown-linux-gnu.tar.xz", "5ea127e7cf034e7b1d29fc6e321dd6e69926f06638a8a81076484b59b19fd519"),
    ("windows", "x86_64"): ("cadmpeg-x86_64-pc-windows-msvc.zip", "ed81359746d85845d6f7a77fd38a2c571eee4d674b91156314e765148e205591"),
}
QUESTION = ("cad2freecad needs cadmpeg %s, the open-source program that reads Fusion 360 and SolidWorks files "
            "(Apache-2.0, 40 to 90 MB, from github.com/cadmpeg/cadmpeg). Download it now?" % VERSION)


class InstallError(RuntimeError):
    pass


def data_dir():
    """The folder of this tool's own data."""
    if os.environ.get("CAD2FREECAD_DATA"):
        return os.environ["CAD2FREECAD_DATA"]
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "cad2freecad")


def program():
    """Where this tool keeps its copy of cadmpeg, installed or not."""
    return os.path.join(data_dir(), "cadmpeg-" + VERSION, "cadmpeg.exe" if sys.platform == "win32" else "cadmpeg")


def asset():
    system = {"win32": "windows", "cygwin": "windows"}.get(sys.platform, "linux" if sys.platform.startswith("linux") else sys.platform)
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    if system == "windows":
        machine = "x86_64"  # Windows on ARM runs it too
    found = FILES.get((system, machine))
    if not found:
        raise InstallError("There is no ready-made cadmpeg for %s on %s. Build it from its source, https://github.com/cadmpeg/cadmpeg, "
                           "and set the CADMPEG environment variable to the program." % (system, machine))
    return found


def install(progress=None):
    """Download, check and unpack cadmpeg. Returns the path of the program."""
    name, digest = asset()
    try:
        with urllib.request.urlopen(URL % (VERSION, name), timeout=60) as r:
            size = int(r.headers.get("Content-Length") or 0)
            data = io.BytesIO()
            while True:
                block = r.read(1 << 18)
                if not block:
                    break
                data.write(block)
                if progress:
                    progress(data.tell(), size)
    except OSError as e:
        raise InstallError("cadmpeg could not be downloaded: %s" % e)
    raw = data.getvalue()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise InstallError("The download of cadmpeg does not have the expected checksum. It was not installed.")
    target = program()
    folder = os.path.dirname(target)
    os.makedirs(os.path.dirname(folder), exist_ok=True)
    work = tempfile.mkdtemp(dir=os.path.dirname(folder))
    try:
        files = _members(name, raw)
        for wanted in (os.path.basename(target), "LICENSE"):
            if wanted not in files:
                raise InstallError("The cadmpeg archive holds no '%s'." % wanted)
            with open(os.path.join(work, wanted), "wb") as fh:
                fh.write(files[wanted])
        exe = os.path.join(work, os.path.basename(target))
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.chmod(work, 0o755)
        if os.path.isdir(folder):
            shutil.rmtree(folder)
        os.replace(work, folder)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return target


ADDON = '''# SPDX-License-Identifier: LGPL-2.1-or-later
# FreeCAD runs this file when the folder is installed as an addon (in its Mod directory).
import FreeCAD

FreeCAD.addImportType("Fusion 360 with history (*.f3d *.f3z)", "cad2freecad.fcimport")
FreeCAD.addImportType("SolidWorks part with history (*.sldprt *.SLDPRT)", "cad2freecad.fcimport")
'''


def install_addon(freecad):
    """Put this tool into FreeCAD's File > Open. `freecad` is the command of cli.find_freecad.
    Returns the folder."""
    code = "import FreeCAD; print('\\nUSERDIR=' + FreeCAD.getUserAppDataDir())"
    try:
        r = subprocess.run(list(freecad) + ["-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise InstallError("FreeCAD could not be started: %s" % e)
    found = [x[len("USERDIR="):].strip() for x in r.stdout.splitlines() if x.startswith("USERDIR=")]
    if not found:
        raise InstallError("FreeCAD did not say where its addons are.")
    folder = os.path.join(found[-1], "Mod", "cad2freecad")
    if os.path.islink(folder) or os.path.isdir(os.path.join(folder, ".git")):
        raise InstallError("%s is a development copy. It was left as it is." % folder)
    here = os.path.dirname(os.path.abspath(__file__))
    target = os.path.join(folder, "cad2freecad")
    if os.path.abspath(target) != here:
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(here, target, ignore=shutil.ignore_patterns("__pycache__"))
    with open(os.path.join(folder, "Init.py"), "w", encoding="utf-8") as fh:
        fh.write(ADDON)
    return folder


def _members(name, raw):
    """{file name: content} of the plain files of an archive, whatever folder they are in."""
    out = {}
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for n in z.namelist():
                if not n.endswith("/"):
                    out[n.rsplit("/", 1)[-1]] = z.read(n)
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:xz") as t:
            for m in t.getmembers():
                if m.isfile():
                    out[m.name.rsplit("/", 1)[-1]] = t.extractfile(m).read()
    return out
