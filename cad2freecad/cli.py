# SPDX-License-Identifier: LGPL-2.1-or-later
"""Command line: ``cad2freecad part.f3d other.SLDPRT -o out/``"""

import argparse
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from . import __version__, install
from .decoder import DecodeError, NoDecoder, SUPPORTED, decode, find_cadmpeg, workdir
from .report import markdown, summary

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FULL = ("verified", "verified-with-gaps")


def find_freecad():
    """The command that runs FreeCAD without a window, as a list."""
    explicit = os.environ.get("FREECADCMD")
    if explicit:
        if os.path.isfile(explicit):
            # An AppImage takes the name of the program to run as its first argument.
            return [explicit, "freecadcmd"] if explicit.lower().endswith(".appimage") else [explicit]
        words = shlex.split(explicit)
        if words and shutil.which(words[0]) and len(words) > 1:
            return words
        raise DecodeError("FREECADCMD is set to %r, which is neither a file nor a command." % explicit)
    for n in ("freecadcmd", "FreeCADCmd", "freecad.cmd"):
        if shutil.which(n):
            return [shutil.which(n)]
    places = ["/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd",
              os.path.expanduser("~/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd")]
    if os.name == "nt":
        for base in filter(None, (os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA") and os.path.join(os.environ["LOCALAPPDATA"], "Programs"))):
            places += sorted(glob.glob(os.path.join(base, "FreeCAD*", "bin", "freecadcmd.exe")), reverse=True)
    for p in places:
        if os.path.isfile(p):
            return [p]
    if shutil.which("flatpak") and subprocess.run(["flatpak", "info", "org.freecad.FreeCAD"], stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL).returncode == 0:
        return ["flatpak", "run", "--command=freecadcmd", "--filesystem=home", "org.freecad.FreeCAD"]
    for d in (".", "~", "~/Applications", "~/Downloads", "~/.local/bin", "/opt"):
        for p in sorted(glob.glob(os.path.join(os.path.expanduser(d), "FreeCAD*.AppImage")), reverse=True):
            if os.access(p, os.X_OK):
                return [os.path.abspath(p), "freecadcmd"]
    raise DecodeError("FreeCAD was not found. Install it from https://www.freecad.org, or set the FREECADCMD environment "
                      "variable to the full path of its freecadcmd program (or of its AppImage).")


def migrate(source, output, freecad=None, timeout=1800, keep=None):
    """Migrate one file. Writes `output` (.FCStd) and its report; returns the report."""
    freecad = freecad or find_freecad()
    output = os.path.abspath(output)
    work = os.path.abspath(keep) if keep else workdir()
    os.makedirs(work, exist_ok=True)
    try:
        got = decode(source, work)
        job = {"ir": got["ir"], "step": got["step"], "losses": got["losses"], "states": got["states"], "output": output,
               "result": os.path.join(work, "result.json"), "label": os.path.splitext(os.path.basename(source))[0]}
        # If FreeCAD gets stuck or crashes, a quicker run, and then one that only takes the
        # finished bodies, still give a usable file.
        for run, share in (({}, 0.5), ({"quick": True}, 0.3), ({"bare": True}, 0.2)):
            report = _rebuild(freecad, dict(job, budget=timeout * share * 0.6, **run), os.path.join(work, "job.json"), timeout * share)
            if report["status"] != "error":
                report.update(run)
                break
        base = os.path.splitext(output)[0]
        with open(base + ".report.md", "w", encoding="utf-8") as fh:
            fh.write(markdown(report, os.path.basename(source)))
        with open(base + ".report.json", "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1)
        return report
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def _rebuild(freecad, job, job_path, timeout):
    """One run of FreeCAD over a decoded file."""
    with open(job_path, "w", encoding="utf-8") as fh:
        json.dump(job, fh)
    code = "import sys; sys.path.append(%r); from cad2freecad.worker import main; main(%r)" % (ROOT, job_path)
    try:
        r = subprocess.run(freecad + ["-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=timeout)
        log = r.stdout
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "FreeCAD did not finish within %d seconds." % timeout}
    except OSError as e:
        return {"status": "error", "error": "FreeCAD could not be started: %s" % e}
    if os.path.isfile(job["result"]):
        with open(job["result"], encoding="utf-8") as fh:
            return json.load(fh)
    return {"status": "error", "error": "FreeCAD ended without a result.\n" + (log or "")[-3000:]}


def _sources(paths):
    for p in paths:
        if os.path.isdir(p):
            for d, _, names in sorted(os.walk(p)):
                for n in sorted(names):
                    if os.path.splitext(n)[1].lower() in SUPPORTED[:3] and not n.startswith("~$"):
                        yield os.path.join(d, n), os.path.relpath(d, p)
        else:
            yield p, "."


def _setup():
    def progress(done, size):
        if sys.stderr.isatty() and size:
            print("\r%3d %%" % (100 * done // size), end="", file=sys.stderr, flush=True)
    print("Downloading cadmpeg %s ..." % install.VERSION)
    path = install.install(progress)
    print("\rInstalled %s" % path)


def _present(fn):
    try:
        return fn()
    except DecodeError:
        return None


def _doctor():
    bad = 0
    for what, fn in (("cadmpeg", find_cadmpeg), ("FreeCAD", lambda: " ".join(find_freecad()))):
        try:
            print("%-8s %s" % (what, fn()))
        except DecodeError as e:
            print("%-8s MISSING: %s" % (what, e))
            bad = 2
    return bad


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # file names need not exist in a Windows code page
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    a = argparse.ArgumentParser(prog="cad2freecad", description="Migrate Fusion 360 (.f3d) and SolidWorks (.sldprt) files to FreeCAD with an editable history.")
    a.add_argument("files", nargs="*", help="files, or folders to search")
    a.add_argument("-o", "--out", default=".", help="output folder (default: here)")
    a.add_argument("-j", "--jobs", type=int, default=1, help="files to migrate at the same time (default 1)")
    a.add_argument("--force", action="store_true", help="replace existing .FCStd files")
    a.add_argument("--strict", action="store_true", help="exit with 1 unless the whole history of every file is live and verified")
    a.add_argument("--timeout", type=int, default=1800, help="seconds per file (default 1800)")
    a.add_argument("--keep", metavar="DIR", help="keep the decoded intermediate files here")
    a.add_argument("--setup", action="store_true", help="download cadmpeg, the program that reads the files, and add this tool to FreeCAD's File > Open")
    a.add_argument("--doctor", action="store_true", help="check that cadmpeg and FreeCAD can be found")
    a.add_argument("--version", action="version", version=__version__)
    args = a.parse_args(argv)

    if args.setup:
        try:
            if not _present(find_cadmpeg):
                _setup()
            freecad = _present(find_freecad)
            if freecad:
                print("Added to FreeCAD: %s (restart FreeCAD to use it)" % install.install_addon(freecad))
        except install.InstallError as e:
            print(e)
            return 2
        return _doctor()
    if args.doctor:
        return _doctor()
    if not args.files:
        a.error("no files given")
    try:
        find_freecad()
        find_cadmpeg()
    except NoDecoder as e:
        if not (sys.stdin and sys.stdin.isatty()) or input(install.QUESTION + " [y/N] ").strip().lower() not in ("y", "yes"):
            print(e)
            return 2
        try:
            _setup()
        except install.InstallError as e:
            print(e)
            return 2
    except DecodeError as e:
        print(e)
        return 2

    def one(item):
        src, rel = item
        folder = os.path.join(args.out, rel)
        name = os.path.basename(src)
        # The source extension stays in the name: part.f3d and part.sldprt must not collide.
        out = os.path.normpath(os.path.join(folder, name + ".FCStd"))
        if os.path.exists(out) and not args.force:
            print("%s: %s exists (use --force to replace it)" % (name, out), flush=True)
            return 2
        os.makedirs(folder, exist_ok=True)
        try:
            r = migrate(src, out, timeout=args.timeout, keep=args.keep and os.path.join(args.keep, rel, name))
        except DecodeError as e:
            print("%s: %s" % (name, e), flush=True)
            return 2
        print("%s: %s" % (name, summary(r)), flush=True)
        return 2 if r["status"] == "error" else 1 if args.strict and r["status"] not in FULL else 0

    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        codes = list(pool.map(one, _sources(args.files)))
    if not codes:
        print("No .f3d, .f3z or .sldprt files found.")
        return 2
    return max(codes)


if __name__ == "__main__":
    sys.exit(main())
