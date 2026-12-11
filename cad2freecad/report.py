# SPDX-License-Identifier: LGPL-2.1-or-later
"""Render a migration report for people."""

HEAD = {
    "verified": "VERIFIED: every feature was rebuilt and every solid matches the original.",
    "verified-with-gaps": "SHAPE VERIFIED, SMALL GAPS: every solid matches the original and every step is live, but something that "
                          "does not shape it (a sketch, a joint) was not rebuilt.",
    "matches-with-fixed-steps": "SHAPE MATCHES, HISTORY PARTLY FIXED: every solid matches the original, but some steps are fixed "
                                "geometry. They cannot be edited, and do not follow edits to other features.",
    "exact-and-editable-apart": "SHAPE MATCHES, HISTORY IS BESIDE IT: the visible bodies have the original shape, but are fixed. For some of them, a "
                                "hidden body marked '(editable)' has the live history, without the few features named below.",
    "differs": "DIFFERS: the rebuilt model does not have the original shape. Do not use it without checking.",
    "no-history": "GEOMETRY ONLY: the file holds no history that could be rebuilt.",
    "sketches-only": "SKETCHES ONLY: the source holds no solid.",
    "unverified": "NOT FULLY VERIFIED: the decoder could not give the exact original of some bodies, so they were not checked.",
    "error": "FAILED",
}
WORD = {
    "built": "live", "approximate": "live, see notes", "patched": "**fixed patch**", "frozen": "**fixed body**",
    "left out": "**left out**", "imported": "imported", "skipped": "**skipped**", "not geometry": "-",
}


def tally(r):
    """(live, fixed, left out) features, sketches and datums left out."""
    t = {}
    for f in r.get("features", []):
        if f["type"] not in ("sketch", "datum", "spatial_sketch"):
            t[f["status"]] = t.get(f["status"], 0) + 1
    return (t.get("built", 0) + t.get("approximate", 0), t.get("patched", 0) + t.get("frozen", 0), t.get("skipped", 0) + t.get("left out", 0))


def summary(r):
    if r["status"] == "error":
        return "error: " + (r.get("error", "").strip().splitlines() or ["?"])[-1][:200]
    live, fixed, skipped = tally(r)
    ok = sum(bool(s["match"]) for s in r["solids"])
    return "%s: %d of %d features live, %d fixed, %d left out; %d of %d solids match" % (
        r["status"], live, live + fixed + skipped, fixed, skipped, ok, len(r["solids"]))


def markdown(r, source):
    if r["status"] == "error":
        return "# %s\n\n**FAILED**\n\n```\n%s\n```\n" % (source, r.get("error", ""))
    live, fixed, skipped = tally(r)
    out = ["# Migration report: %s" % source, "", "**%s**" % HEAD[r["status"]], "",
           "%d of %d features are live, %d are fixed geometry, %d were left out." % (live, live + fixed + skipped, fixed, skipped), "",
           "%s, FreeCAD %s" % (r["tool"], r["freecad"]), ""] + (
               ["The full rebuild took too long or failed. This is a simpler one%s. A longer `--timeout` may help."
                % (", of the finished bodies alone" if r.get("bare") else ", with more fixed steps"), ""]
               if r.get("quick") or r.get("bare") else []) + [
           "## Solids", "",
           "| Rebuilt body | Matches original | Detail |", "|---|---|---|"]
    for s in r["solids"]:
        out.append("| %s | %s | %s |" % (_cell(s["body"] or "-"), {True: "yes", None: "not checked"}.get(s["match"], "**NO**"), s["detail"]))
    if not r["solids"]:
        out.append("| - | - | no solids |")
    if r.get("bodies"):
        out += ["", "How much of the history still drives each finished body (a fixed body cuts off what came before it):", "",
                "| Body | Live features | Fixed shapes |", "|---|---|---|"]
        for b in r["bodies"]:
            out.append("| %s | %d | %d |" % (_cell(b["body"]), b["live"], b["fixed"]))
            e = b.get("editable")
            if e:
                out.append("| %s | %d | %d |" % (_cell(e["body"]), e["live"], e["fixed"]))
        for e in [b["editable"] for b in r["bodies"] if b.get("editable")]:
            out += ["", "**%s** is hidden. Its volume is %+.3f %% off the original. It lacks: %s." % (
                _cell(e["body"]), 100 * e["volume"], _cell(", ".join(e["missing"])) or "what the notes below say")]
    p, k = r["parameters"], r["sketches"]
    out += ["", "## What stays editable", "",
            "- User parameters: %d of %d (in the `Parameters` object)" % (p["migrated"], p["total"]),
            "- Formulas kept: %d; replaced by their value: %d" % (p["expressions"], len(p["expressions_lost"]))]
    out += ["  - `%s`" % x for x in p["expressions_lost"]]
    if r.get("dimensions"):
        out += ["- Dimensions of features and sketches: %d of %d" % (r["dimensions"]["editable"], r["dimensions"]["source"])]
    out += ["- Sketches: %d, with %d constraints, of which %d are named dimensions from the source; %d fully constrained"
            % (k["total"], k["constraints"] + k.get("matched", 0), k["dimensions"], k["fully_constrained"]),
            "  - %d of these dimensions were placed by their value, because their curves could not be read" % k.get("matched", 0),
            "  - %d relations and unnamed dimensions were added that the source does not have: they hold the sketch in shape while you edit"
            % k.get("added", 0),
            "", "## Feature history", ""]
    if r.get("checked_steps"):
        out += ["%d steps were compared with the shape that the file itself records after them." % r["checked_steps"], ""]
    out += ["| # | Feature | Type | Result | Notes |", "|---|---|---|---|---|"]
    for i, f in enumerate(r["features"]):
        out.append("| %d | %s | %s | %s | %s |" % (i + 1, _cell(f["name"]), f["type"], WORD[f["status"]], _cell("; ".join(f["notes"]))))
    if r["decoder_losses"]:
        out += ["", "## What the decoder could not read", "",
                "These records never reached the rebuild. cadmpeg reported:", ""]
        out += ["- %s" % _cell(x)[:400] for x in r["decoder_losses"]]
    return "\n".join(out) + "\n"


def _cell(t):
    return str(t).replace("|", "\\|").replace("\n", " ")
