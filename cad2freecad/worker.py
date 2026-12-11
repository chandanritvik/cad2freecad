# SPDX-License-Identifier: LGPL-2.1-or-later
"""The part that runs inside FreeCAD: build, verify, save."""

import itertools
import json
import os
import sys
import traceback

import FreeCAD as App

from . import __version__
from .builder import APPROX, BUILT, FROZEN, IMPORTED, OMITTED, PATCHED, SKIPPED, Builder
from .exact import Exact
from .ir import Model
from .verify import compare, load_reference


TRIES = 12


def _settle(model, stored, reference, first):
    """Answers to the questions the file leaves open that make more solids match, or None.
    Each set of answers is built in a document of its own."""
    def score(b, doc):
        return sum(r["match"] for r in compare(doc, b, reference)) - sum(not r["match"] for r in compare(doc, b, reference))

    keys = list(first.open)
    best, best_score = None, score(first, first.doc)
    for combo in itertools.islice(itertools.product(*[range(first.open[k]) for k in keys]), 1, TRIES):
        doc = App.newDocument("Trial", hidden=True, temp=True)
        try:
            choices = dict(zip(keys, combo))
            b = Builder(model, doc, stored, choices)
            b.run()
            s = score(b, doc)
            if s > best_score:
                best, best_score = choices, s
        finally:
            App.closeDocument(doc.Name)
    return best


def migrate_into(doc, ir_path, step_path, losses=(), states=None, budget=900, quick=False, bare=False):
    """Build the decoded model in `doc`. Returns the report as a dict."""
    model = Model.load(ir_path)
    reference = load_reference(step_path) if step_path else None
    stored = list(reference.Solids) if reference else []
    there = {o.Name for o in doc.Objects}
    exact = Exact(states) if states else None
    b = Builder(model, doc, stored, exact=exact, budget=budget, quick=quick, bare=bare)
    b.run()
    solids = compare(doc, b, reference)
    if not exact and b.open and reference and not all(s["match"] for s in solids):
        better = _settle(model, stored, reference, b)
        if better:
            for o in reversed(doc.Objects[:]):
                try:
                    if o.Name not in there:
                        doc.removeObject(o.Name)
                except ReferenceError:
                    pass
            model = Model.load(ir_path)
            b = Builder(model, doc, stored, better)
            b.run()
            solids = compare(doc, b, reference)
    confirmed = bool(solids) and all(s["match"] for s in solids)
    if confirmed:
        for r in b.results:
            r["notes"] = [n if "gives the original" in n else n.replace("is assumed", "is assumed, and gives the original shape") for n in r["notes"]]
    if reference is not None and reference.Solids:
        o = doc.addObject("Part::Feature", "Original")
        o.Label = "Original geometry (exact, no history)"
        o.Shape = reference
        o.Visibility = False
    for x in b.bodies:
        x.obj.Visibility = x.active
    counts = {}
    for r in b.results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    made = [r for r in b.results if r["type"] not in ("sketch", "datum", "spatial_sketch")]
    live = [r for r in made if r["status"] in (BUILT, APPROX)]
    fixed = [r for r in made if r["status"] in (PATCHED, FROZEN, OMITTED)]
    matched = confirmed
    if not live and not any(r["status"] == IMPORTED for r in made) or not b.results:
        status = "no-history" if solids else "sketches-only"
    elif not solids:
        status = "sketches-only" if not b.bodies and not b.surfaces else "unverified"
    elif any(r["match"] is False for r in solids):
        status = "differs"
    elif not matched:
        status = "unverified"
    elif any(x.exact for x in b.bodies):
        status = "exact-and-editable-apart"
    elif fixed:
        status = "matches-with-fixed-steps"
    elif counts.get(SKIPPED):
        status = "verified-with-gaps"
    else:
        status = "verified"
    if status in ("differs", "no-history") and reference is not None and reference.Solids and not any(x.active for x in b.bodies) and not b.surfaces:
        o.Visibility = True
    sk = list(b.sketches.values())
    report = {
        "tool": "cad2freecad " + __version__, "freecad": ".".join(App.Version()[:3]), "status": status,
        "features": b.results, "counts": counts, "solids": solids, "bodies": b.reach(), "checked_steps": len(model.steps),
        "parameters": {"total": sum(p.user for p in model.params.values()),
                       "migrated": sum(p.user and bool(p.fc) for p in model.params.values()),
                       "expressions": sum(bool(p.formula) for p in model.params.values()),
                       "expressions_lost": getattr(b, "lost", [])},
        "sketches": {"total": len(sk), "constraints": sum(r.constraints for r in sk), "dimensions": sum(r.dimensions for r in sk),
                     "matched": sum(r.matched for r in sk), "added": sum(r.held for r in sk), "fully_constrained": sum(bool(r.obj.FullyConstrained) for r in sk)},
        "dimensions": dict(zip(("source", "editable"), b.dimensions())), "decoder_losses": list(losses),
    }
    doc.recompute()
    return report


def main(job_path):
    """Entry point of the headless run started by cli.py."""
    with open(job_path, encoding="utf-8") as fh:
        job = json.load(fh)
    try:
        doc = App.newDocument("Migrated")
        doc.Label = job["label"]
        report = migrate_into(doc, job["ir"], job["step"], job["losses"], job.get("states"), job.get("budget", 900), job.get("quick", False), job.get("bare", False))
        doc.saveAs(job["output"])
    except Exception:
        report = {"status": "error", "error": traceback.format_exc()}
    with open(job["result"], "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    sys.stdout.flush()
    os._exit(0)  # freecadcmd would otherwise open its interactive console
