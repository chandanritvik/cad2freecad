# SPDX-License-Identifier: LGPL-2.1-or-later
"""Measure cad2freecad on public files that it was not made for.

    python benchmark/run.py held-out --out results/ [--jobs 4]
    python benchmark/run.py held-out --out results/ --score-only

The files belong to their authors and are not part of this project: `files.json` lists where they
are, and each is downloaded and checked against its git hash. Geometry and editability are
measured separately, because either can be perfect while the other is lost.
"""

import argparse
import collections
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from cad2freecad.cli import find_freecad, migrate  # noqa: E402
from cad2freecad.decoder import DecodeError  # noqa: E402

LIVE = ("built", "approximate")
NOT_SHAPING = ("sketch", "datum", "spatial_sketch", "joint", "place", "rigid_group", "finished bodies")


def fetch(item, folder):
    path = os.path.join(folder, item["id"] + os.path.splitext(item["path"])[1].lower())
    if not os.path.exists(path):
        raw = urllib.request.urlopen(item["url"], timeout=120).read()
        if hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() != item["git_blob"]:
            raise OSError("%s has changed since the list was made" % item["id"])
        with open(path, "wb") as fh:
            fh.write(raw)
    return path


def one(item, args, freecad):
    try:
        src = fetch(item, args.files)
    except OSError as e:
        return print("%s: %s" % (item["id"], e), flush=True)
    base = os.path.join(args.out, item["id"])
    try:
        r = migrate(src, base + ".FCStd", freecad=freecad, timeout=args.timeout)
    except DecodeError as e:
        r = {"status": "error", "error": str(e)}
        with open(base + ".report.json", "w", encoding="utf-8") as fh:
            json.dump(r, fh)
    if r["status"] != "error":
        code = "import sys; sys.path.append(%r); import edits; edits.main(%r, %r, %r, %d)" % (
            HERE, base + ".FCStd", base + ".report.json", base + ".edits.json", args.edit_time)
        try:
            subprocess.run(freecad + ["-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=args.edit_time * 2)
        except subprocess.TimeoutExpired:
            pass
    if not args.keep and os.path.exists(base + ".FCStd"):
        os.remove(base + ".FCStd")
    print("%s: %s" % (item["id"], r["status"]), flush=True)


def pct(a, b):
    return "%d of %d (%.0f %%)" % (a, b, 100 * a / b) if b else "none"


def score(items, out):
    """The table, for each format."""
    rows = {}
    for item in items:
        t = rows.setdefault(os.path.splitext(item["path"])[1].lower(), collections.Counter())
        path = os.path.join(out, item["id"])
        if not os.path.exists(path + ".report.json"):
            continue
        with open(path + ".report.json", encoding="utf-8") as fh:
            r = json.load(fh)
        t["files"] += 1
        if r["status"] == "error":
            t["failed"] += 1
            continue
        real = [s for s in r["solids"] if s["match"] is not None]
        solid = [s for s in real if s["volume"]]
        if real:
            t["with_shape"] += 1
            t["exact_files"] += all(s["match"] for s in real) and len(real) == len(r["solids"])
            t["solids"] += len(solid)
            t["exact_solids"] += sum(bool(s["match"]) for s in solid)
        shaping = [f for f in r["features"] if f["type"] not in NOT_SHAPING and f["status"] not in ("not geometry", "imported")]
        if not shaping:
            t["no_history"] += 1
            continue
        live = [f for f in shaping if f["status"] in LIVE]
        t["with_history"] += 1
        t["features"] += len(shaping)
        t["live"] += len(live)
        t["patched"] += sum(f["status"] == "patched" for f in shaping)
        t["frozen"] += sum(f["status"] == "frozen" for f in shaping)
        t["omitted"] += sum(f["status"] in ("left out", "skipped") for f in shaping)
        for b in r.get("bodies") or []:
            t["bodies"] += 1
            e = b.get("editable")
            t["same"] += e is None and b["live"] > 0
            t["apart"] += e is not None and e["live"] > 0
            if e is not None and e["live"] > 0:
                t["near"] += abs(e["volume"]) < 0.001
        share = len(live) / len(shaping)
        t["all_live"] += share == 1
        t["half_live"] += share >= 0.5
        t["share"] += share
        d = r.get("dimensions") or {}
        t["dims"] += d.get("source", 0)
        t["dims_kept"] += d.get("editable", 0)
        t["params"] += r["parameters"]["total"]
        t["params_kept"] += r["parameters"]["migrated"]
        if os.path.exists(path + ".edits.json"):
            with open(path + ".edits.json", encoding="utf-8") as fh:
                e = json.load(fh)
            t["tested"] += bool(e["edits"])
            t["opens_clean"] += e["opens_clean"]
            t["opened"] += 1
            for kind, _, what in e["edits"]:
                t[kind, what] += 1
            mine = [w for k, _, w in e["edits"] if k == "feature"]
            if mine:
                # Features that an edit of really reaches the finished part, of all that the source has.
                t["reach"] += share * mine.count("works") / len(mine)
    lines = []
    for ext, t in sorted(rows.items()):
        edits = lambda k: pct(t[k, "works"], sum(t[k, w] for w in ("works", "is ignored", "breaks"))) \
            + (", %d ignored, %d break" % (t[k, "is ignored"], t[k, "breaks"]) if any(t[k, w] for w in ("works", "is ignored", "breaks")) else "")
        lines += ["", "## %s: %d files" % (ext, t["files"]), "", "| Geometry | |", "|---|---|",
                  "| Files whose every body has the original shape | %s |" % pct(t["exact_files"], t["with_shape"]),
                  "| Solids with the original shape | %s |" % pct(t["exact_solids"], t["solids"]),
                  "| Files that failed | %d |" % t["failed"], "",
                  "| Editable history (%d files have one) | |" % t["with_history"], "|---|---|",
                  "| Features that are live | %s |" % pct(t["live"], t["features"]),
                  "| Features kept as a fixed patch / as a fixed body / left out | %d / %d / %d |" % (t["patched"], t["frozen"], t["omitted"]),
                  "| Bodies whose exact shape is itself driven by live features | %s |" % pct(t["same"], t["bodies"]),
                  "| Bodies with a live twin beside the exact one (volume within 0.1 %%) | %d (%d) |" % (t["apart"], t["near"]),
                  "| Average share of live features in a file | %.0f %% |" % (100 * t["share"] / max(t["with_history"], 1)),
                  "| Files with every feature live / at least half | %d / %d |" % (t["all_live"], t["half_live"]),
                  "| Dimensions that are editable | %s |" % pct(t["dims_kept"], t["dims"]),
                  "| User parameters that are editable | %s |" % pct(t["params_kept"], t["params"]), "",
                  "| Edits tried on the result | |", "|---|---|",
                  "| Files that open without any faulty object or shape | %s |" % pct(t["opens_clean"], t["opened"]),
                  "| Features: the edit reaches the finished part | %s |" % edits("feature"),
                  "| Sketch dimensions | %s |" % edits("dimension"),
                  "| User parameters | %s |" % edits("parameter"),
                  "| **Average share of a file's features that can be edited with effect** | **%.0f %%** |" % (100 * t["reach"] / max(t["with_history"], 1))]
    return "\n".join(lines).strip() + "\n"


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("split", choices=["development", "held-out"])
    a.add_argument("--out", required=True)
    a.add_argument("--files", help="where the downloaded files are kept (default: OUT/files)")
    a.add_argument("--jobs", type=int, default=4)
    a.add_argument("--timeout", type=int, default=600, help="seconds for each file")
    a.add_argument("--edit-time", type=int, default=90, help="seconds for the edits of each file")
    a.add_argument("--only", help="ids, separated by commas")
    a.add_argument("--keep", action="store_true", help="keep the .FCStd files")
    a.add_argument("--score-only", action="store_true")
    args = a.parse_args()
    args.files = args.files or os.path.join(args.out, "files")
    os.makedirs(args.files, exist_ok=True)
    with open(os.path.join(HERE, "files.json"), encoding="utf-8") as fh:
        items = [x for x in json.load(fh) if x["split"] == args.split and (not args.only or x["id"] in args.only.split(","))]
    if not args.score_only:
        freecad = find_freecad()
        with ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(lambda x: one(x, args, freecad), items))
    print(score(items, args.out))


if __name__ == "__main__":
    main()
