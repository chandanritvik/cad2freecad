# SPDX-License-Identifier: LGPL-2.1-or-later
"""Replay a decoded feature history as a FreeCAD PartDesign model."""

import itertools
import math
import time

import FreeCAD as App
import Part

from . import expr, infer, place, trial
from .exact import NO_ERROR, agrees, error, total, without
from .ir import construction_picks, identifier, kind, picks
from .match import Matcher, distance, on_surface
from .sketch import build_sketch, frame_placement, interior_point, placed, region_faces, vec
from .states import FINAL, StateBook
from .verify import measure

V = App.Vector
DEG = 180 / math.pi
FAR = 1e4

BUILT, APPROX, PATCHED, FROZEN, OMITTED = "built", "approximate", "patched", "frozen", "left out"
IMPORTED, SKIPPED, IGNORED = "imported", "skipped", "not geometry"
LIVE = (BUILT, APPROX)
OMIT = 0.05          # a step that moves more than this share of the body is not left out: too much builds on it
PATCH_FACES = 1500   # a boolean between larger shapes takes too long to be tried


class Unsupported(Exception):
    """The feature has no translation, or the decoder did not read what it needs."""


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def _rigid(rows):
    """Placement of a 3 x 4 matrix, or None where it scales or mirrors."""
    m = App.Matrix(*[x for r in rows for x in r], 0, 0, 0, 1)
    x, y, z = m.multVec(V(1, 0, 0)), m.multVec(V(0, 1, 0)), m.multVec(V(0, 0, 1))
    o = m.multVec(V(0, 0, 0))
    x, y, z = x - o, y - o, z - o
    if max(abs(a.Length - 1) for a in (x, y, z)) > 1e-6 or (x.cross(y) - z).Length > 1e-6:
        return None
    return App.Placement(m)


def _same_sheet(a, b):
    return abs(a.Area - b.Area) <= 1e-5 * b.Area and (a.BoundBox.Center - b.BoundBox.Center).Length < 0.01 + 1e-4 * b.BoundBox.DiagonalLength


def _find_edge(shape, old):
    """Name of the edge of `shape` that is what a later feature left of `old`, or None."""
    m = (old.FirstParameter + old.LastParameter) / 2
    p, t = old.valueAt(m), old.tangentAt(m)
    for i, e in enumerate(shape.Edges):
        if not e.Degenerated and distance(e, p) < 1e-5 and e.tangentAt(e.Curve.parameter(p)).cross(t).Length < 1e-4:
            return "Edge%d" % (i + 1)
    return None


class FinalStep:
    """Stands in for a feature when the finished bodies are put right."""

    op = "finished bodies"

    def __init__(self, model):
        self.id, self.label, self.name, self.component = FINAL, "Finished", "Finished bodies", None
        self.step = type("Step", (), {"after": StateBook(model).current, "new": [], "changed": [], "gone": []})()


class BodyRec:
    def __init__(self, obj, component, source=None):
        self.obj = obj
        self.component = component
        self.source = source   # id of the feature that made it
        self.ids = set()       # the source's bodies that it stands for
        self.error = NO_ERROR  # by how much it is off since a patch, or a feature that was left out
        self.sound = True      # False once a faulty shape had to be accepted
        self.missing = []      # names of the features that it lacks
        self.exact = None      # the fixed body that shows its exact shape, where it lacks some
        self.active = True

    @property
    def shape(self):
        return self.obj.Shape

    @property
    def tip(self):
        return self.obj.Tip


class Builder:
    def __init__(self, model, doc, stored=None, choices=None, exact=None, budget=900, quick=False, bare=False):
        self.model = model
        self.doc = doc
        self.exact = exact           # exact.Exact: the source's shapes after each feature
        self.bare = bare             # only the parameters and the finished bodies: nothing else worked
        self.quick = quick           # no second attempts: the first run took too long
        self.deadline = time.monotonic() + budget
        self.step = None             # what the feature being built did in the source
        model.steps = StateBook(model).steps() if exact and not bare else {}
        self.stored = stored or []   # exact solids of the source file
        self.bodies = []
        self.results = []            # one dict per source feature
        self.made = {}               # source feature id -> [(BodyRec, object)]
        self.sketches = {}           # sketch id -> SketchRec
        self.home = {}               # sketch id -> BodyRec
        self.datums = {}             # (feature id, body name) -> object
        self.notes = []
        self.touched = set()         # parameters that the present attempt has used
        self.kept = {}               # parameter id -> name of the object it is editable on
        self.unread = set()          # bodies of the source whose finished shape cannot be read
        self.recovered = {}          # sketch id -> placement found from the faces it made
        self.sheets = {}             # id of a surface body in the source -> its object
        self.surfaces = []           # surface bodies: Part objects outside any PartDesign body
        self.choices = choices or {} # question the file leaves open -> index of the answer to use
        self.backwards = set()       # (pattern, run) that go against their stored direction
        self.open = {}               # question -> number of possible answers
        self.set = None
        self.parts = {}

    # ======================================================================
    def run(self):
        self._parameters()
        if not self.bare:
            self._arbitrate()
        for f in self.model.order if not self.bare else []:
            if f.id in self.model.rolled_back:
                self._record(f, IGNORED, ["after the rollback marker in the source: not applied there either"])
                continue
            self._feature(f)
        self._last_word()
        self._leftovers()
        self._components()
        self.doc.recompute()
        return self.results

    def _last_word(self):
        """The finished model must be the source's, whatever happened on the way."""
        if self.exact is None:
            return
        final = [x["id"] for x in self.model.bodies if self.exact.has(FINAL, x["id"])]
        lost = self.unread = {x["id"] for x in self.model.bodies if x.get("kind") == "solid"} - set(final)  # these cannot be checked
        right, wrong = {}, []
        for b in [b for b in self.bodies if b.active]:
            if b.ids & lost:
                continue
            ids = {i for i in b.ids if i in final}
            want = [m for i in sorted(ids) for m in self.exact.after(FINAL, i)[1]]
            have = [] if b.shape.isNull() else [measure(x) for x in b.shape.Solids]
            ok = bool(ids) and len(have) == len(want)
            if ids and have and want and not ok:
                right_total = agrees(total(have), total(want))
                if right_total:
                    right.update({i: b for i in ids})
                    continue
            for h in have if ok else []:
                hit = next((w for w in want if agrees(h, w)), None)
                if hit is None:
                    ok = False
                    break
                want.remove(hit)
            if ok:
                right.update({i: b for i in ids})
            else:
                wrong.append(b)
        missing = [i for i in final if i not in right and self.exact.after(FINAL, i)[1]]
        if not missing and not wrong:
            return
        end = FinalStep(self.model)
        self.step = None
        # What is left to do may be small: then the bodies stay live, with one more fixed cut or join.
        patched = []
        for b in [b for b in wrong if b.ids and b.ids <= set(missing)]:
            mark = self._mark()
            end.step.changed = sorted(b.ids)
            try:
                objs = self._patch(end, end.step)
                if not agrees(total([measure(x) for x in b.shape.Solids]), total([m for i in b.ids for m in self.exact.after(FINAL, i)[1]])):
                    raise Unsupported("no match")
                patched += objs
                wrong.remove(b)
                missing = [i for i in missing if i not in b.ids]
                b.missing, b.error = [], NO_ERROR
            except Exception:
                self._undo(*mark)
        if patched:
            self._record(end, PATCHED, ["the steps above do not quite end in the original shape: the rest is a fixed patch"], patched)
        for b in wrong:
            b.active = False
            b.obj.Label += " (editable)" if b.ids else " (does not match)"
        objs = []
        for i in missing:
            try:
                objs += self._fixed_body(end, end.step, i)
                for b in wrong:
                    if i in b.ids:
                        b.exact = self.bodies[-1]
                        b.off = total([m for k in b.ids for m in self.exact.after(FINAL, k)[1]])
            except Exception:
                pass
        if objs:
            self._record(end, FROZEN, ["the finished bodies of the source, without history" if self.bare or not self.model.order
                                         else "the steps above do not end in the original shape of these bodies"], objs)

    def _record(self, f, status, notes, objects=()):
        if status in LIVE and objects and f.op != "sketch":
            self.kept.update({i: objects[0].Name for i in self.touched})
        self.results.append({"id": f.id, "name": f.label, "type": f.op, "status": status,
                             "notes": notes, "objects": [o.Name for o in objects]})

    def _feature(self, f):
        step = self.step = self.model.steps.get(f.id)
        if step and not self.exact.complete(f.id, step):
            step = self.step = None
        idle = step is not None and not (step.new or step.changed or step.gone)
        if f.op in ("stored", "extract") or f.op == "native" and "ase Feature" in str(f.value.get("kind")):
            if step and not idle:
                return self._import(f, step)
        mark = self._mark()
        self._tips, self._old_surfaces = mark[1], mark[2][0]
        late = time.monotonic() > self.deadline
        with self.model.at(step.before if step else None):
            if late and self.exact is not None and f.op not in ("sketch", "datum"):
                return self._record(f, SKIPPED, ["time ran out: the finished bodies are used as they are"])
            status, notes, objs = self._attempt(f, mark)
            if step and not idle:
                best = None
                if status == SKIPPED or status in LIVE and not self._settled(f, step):
                    best = self._gap(step) if status in LIVE else None
                    status, notes, objs = self._retry(f, step, mark, status, notes, objs)
                if status not in LIVE or not self._settled(f, step):
                    status, notes, objs = self._repair(f, step, mark, status, notes, objs, best)
        if idle and status == SKIPPED:
            status, notes = IGNORED, ["it changes no geometry"]
        if step:
            self._advance(f, step)
        self._record(f, status, notes, objs)

    def _advance(self, f, step):
        """Go on to the next step. A body whose last counterpart is gone in the source is done."""
        self.exact.advance(f.id, step)
        for b in self.bodies:
            if b.ids and b.ids <= set(step.gone):
                b.active = False
            b.ids -= set(step.gone)

    def _mark(self):
        """What to go back to if a feature fails."""
        return {o.Name for o in self.doc.Objects}, [(b, b.tip, b.active, set(b.ids), b.obj.Label, b.error, list(b.missing)) for b in self.bodies], (list(self.surfaces), dict(self.sheets))

    def _attempt(self, f, mark):
        """Build the feature from its definition: (status, notes, objects)."""
        self.notes = []
        self.touched = set()
        fn = getattr(self, "_do_" + f.op, None)
        if fn is None:
            return SKIPPED, ["no translation for '%s'" % f.op], []
        try:
            objs = fn(f) or []
            if objs == "ignored":
                return BUILT if f.op == "delete_bodies" or self.step and f.op == "native" else IGNORED, self.notes, []
            if f.suppressed:
                for o in objs:
                    if hasattr(o, "Suppressed"):
                        o.Suppressed = True
                self.doc.recompute()
                self.notes.append("suppressed in the source, and here")
            return (APPROX if self.notes else BUILT), self.notes, objs
        except Exception as e:  # one bad feature must not end the migration
            self._undo(*mark)
            text = str(e) or type(e).__name__
            if not isinstance(e, Unsupported):
                text = "%s: %s" % (type(e).__name__, text)
            return SKIPPED, self.notes + [text], []

    # ====================================================================== the source's own steps
    def _import(self, f, step):
        """Geometry without history in the source either: an import, a direct edit."""
        self.notes = []
        mark = self._mark()
        try:
            status, notes, objs = self._freeze(f, step, [])
            if not (step.changed or step.gone):
                status, notes = IMPORTED, ["it has no history in the source either"]
        except Exception as e:
            self._undo(*mark)
            status, notes, objs = SKIPPED, [str(e)], []
        self._advance(f, step)
        self._record(f, status, notes, objs)

    def _of(self, body_id):
        """The live body that stands for a body of the source."""
        return next((b for b in self.bodies if b.active and body_id in b.ids), None)

    def _picked_bodies(self, selection):
        """Bodies of a selection whose ids the source resolves."""
        out = []
        for p in picks(selection) or []:
            for r in p.get("resolved") or []:
                b = self._of(r["value"]) if r.get("kind") == "body" else None
                if b is not None and b not in out:
                    out.append(b)
        return out

    def _want(self, f, step):
        """{body id: (solids after the step, its solids before)}"""
        out = {}
        for i in step.after.faces:
            if i in step.new or i in step.changed:
                out[i] = (self.exact.after(f.id, i)[1], (self.exact.now.get(i) or (None, None))[1])
            elif i in self.exact.now:
                out[i] = (self.exact.now[i][1],) * 2
        return out

    def _settled(self, f, step, loose=False):
        """True where the rebuilt bodies are what the source has after this step. Notes
        which body of the source each one now stands for."""
        want = self._want(f, step)
        touched = set(step.new) | set(step.changed)
        recs = [b for b in self.bodies if b.active and not b.shape.isNull()]
        solid = {i for i in want if want[i][0]}
        claimed = set().union(*[b.ids for b in recs]) if recs else set()
        free = {i for i in solid if i in step.new or i not in claimed}
        old = {b.obj.Name for b, *_ in self._tips}
        result, strays, errors = {}, [], {}
        for b in recs:
            mine = b.ids - set(step.gone)
            if not b.ids and b.obj.Name in old:
                # Built by a feature after which the file records no shape. Now one is recorded: it must be in it.
                got = self._assign([measure(x) for x in b.shape.Solids], set(), free, want)
                if got is None:
                    strays.append(b)
                else:
                    free -= got
                    result[b] = got
                continue
            if b.ids and not mine and b.tip is not None:
                # All its bodies are gone in the source: it must have been used up, unless it took a new id.
                if not free:
                    return False
            if not (mine & touched) and mine and len(mine) == len(b.ids) and b.source != f.id and not self._was_changed(b):
                result[b] = mine
                continue
            have = [measure(x) for x in b.shape.Solids]
            real = total(have) if have else None
            if b.ids and have and b.error is not NO_ERROR:
                # What an earlier step lacks is not the fault of this one.
                w = [m for i in mine & solid for m in want[i][0]]
                o = [m for i in mine & solid for m in want[i][1] or []]
                less = without(real, b.error)
                if b.missing and w:
                    less["box"] = total(w)["box"]
                got = set(mine) if w and agrees(less, total(w), total(o) if o else None, loose) else None
                if got is None and len(have) > 1:
                    got = self._assign(have, mine & solid, free, want, True)  # copies of it lack the same
            else:
                got = self._assign(have, mine & solid, free, want, loose)
            if got is None:
                return False
            w = [m for i in got for m in want[i][0]]
            errors[b] = error(real, total(w)) if loose or b.error is not NO_ERROR else NO_ERROR
            free -= got
            result[b] = got
        if free & set(step.new) or not (set().union(*result.values()) if result else set()) >= {i for i in touched & solid if i in claimed or i in step.new}:
            return False
        if not self._sheets_agree(f, step):
            return False
        for b in result:
            # A faulty shape can have the right measures, and fail later, when something is edited.
            if b.sound and (b.obj.Name not in old or self._was_changed(b)) and not b.shape.isValid():
                if not loose:
                    return False
                b.sound = False
        for b, ids in result.items():
            b.ids = ids
            b.error = errors.get(b, b.error)
        for b in strays:
            b.active = False
            b.obj.Label += " (not in the original)"
        return True

    def _was_changed(self, b):
        return any(b is x and b.tip != tip for x, tip, *_ in self._tips)

    @classmethod
    def _assign(cls, have, mine, free, want, loose=False):
        """Ids whose solids are exactly `have`: all of `mine`, and as many of `free` as it takes."""
        got = cls._assign_each(have, mine, free, want, loose)
        if got or not have:
            return got
        # Pieces that only touch can be one solid in one kernel, and several in the other.
        for ids in [mine] + [mine | {i} for i in sorted(free)] + [mine | free]:
            w = [m for i in ids for m in want[i][0]]
            b = [m for i in ids for m in want[i][1] or []]
            if w and len(w) != len(have) and agrees(total(have), total(w), total(b) if b else None, loose):
                return set(ids)
        return None

    @staticmethod
    def _assign_each(have, mine, free, want, loose):
        was = {}
        for i in mine | free:
            w, b = want[i]
            was[i] = b if b and len(b) == len(w) else [None] * len(w)
        left = list(have)
        for i in mine:
            for w, b in zip(want[i][0], was[i]):
                hit = next((h for h in left if agrees(h, w, b, loose)), None)
                if hit is None:
                    return None
                left.remove(hit)
        got = set(mine)
        for i in sorted(free):
            hits = []
            for w in want[i][0]:
                hit = next((h for h in left if h not in hits and agrees(h, w)), None)
                if hit is None:
                    break
                hits.append(hit)
            else:
                for h in hits:
                    left.remove(h)
                got.add(i)
        return got if not left and got else None

    def _sheets_agree(self, f, step):
        """Surface bodies: pair new ones with new objects by area and place."""
        new = {i: self.exact.after(f.id, i)[0] for i in step.new + step.changed if not self.exact.after(f.id, i)[1]}
        new = {i: s for i, s in new.items() if s is not None}
        for i in [i for i in new if i in step.changed and i in self.sheets]:
            if _same_sheet(self.sheets[i].Shape, new[i]):  # only its direction or its name changed
                del new[i]
        free = [o for o in self.surfaces if o not in self._old_surfaces]
        bound = {}
        for i, s in new.items():
            hit = next((o for o in free if _same_sheet(o.Shape, s)), None)
            if hit is None:
                return False
            free.remove(hit)
            bound[i] = hit
        if free:
            return False
        self.sheets.update(bound)
        return True

    def _gap(self, step):
        """Volume by which the bodies of this step are still off."""
        total = sum(abs(m["volume"]) for i in step.after.faces for m in self._measures(i, step))
        mine = sum(b.shape.Volume for b in self.bodies if b.active and not b.shape.isNull())
        return abs(total - mine)

    def _measures(self, i, step):
        if i in step.new or i in step.changed:
            return self.exact.after(self._fid, i)[1]
        return (self.exact.now.get(i) or (None, []))[1]

    def _retry(self, f, step, mark, status, notes, objs):
        """Other readings of what the file leaves open, until one gives the source's shape."""
        keys = [k for k in self.open if k.startswith(f.id + "/")]
        combos = list(itertools.islice(itertools.product(*[range(self.open[k]) for k in keys]), 1, 64)) if keys else []
        combos = sorted(combos, key=sum)[:0 if self.quick else 18]  # one change at a time first
        for combo in combos:
            if time.monotonic() > self.deadline:
                break
            self._undo(*mark)
            self.choices.update(zip(keys, combo))
            got = self._attempt(f, mark)
            if got[0] in LIVE and self._settled(f, step):
                return got[0], got[1], got[2]
        if combos:
            self._undo(*mark)
            for k in keys:
                self.choices.pop(k, None)
            return (status, notes, objs) if status == SKIPPED else self._attempt(f, mark)
        return status, notes, objs

    def _repair(self, f, step, mark, status, notes, objs, live_gap):
        """Make up for what could not be built: by the difference as a fixed cut or join, so
        that earlier features still drive the rest; failing that, by a fixed body."""
        why = list(notes)
        partial = False
        if status in LIVE:
            why.append("rebuilt from its definition, it does not give the original shape")
            kept = self._mark()
            # Building on the attempt is better where it did most of the work.
            before = sum(abs(a["volume"] - b["volume"]) for a, b in self._changes(f, step)) or None
            if before and live_gap is not None and live_gap < 0.5 * before:
                try:
                    out = self._patch(f, step)
                    if self._settled(f, step, True):
                        return PATCHED, why + ["the rest of it is a fixed patch"], objs + out
                except Exception:
                    pass
                self._undo(*kept)
                partial = True
            self._undo(*mark)
        self._recognise(f, step)
        mark = self._mark()
        try:
            out = self._patch(f, step)
            if self._settled(f, step, True):
                return PATCHED, why, out
        except Exception:
            pass
        self._undo(*mark)
        got = self._leave_out_feature(f, step, mark, why, partial)
        if got:
            return got
        try:
            return self._freeze(f, step, why)
        except Exception as e:
            self._undo(*mark)
            return SKIPPED, why + ["its exact shape could not be used either: %s" % e], []

    def _recognise(self, f, step):
        """Bodies built before the file recorded any shape: see which of the source's they are."""
        want = self._want(f, step)
        free = {i for i in want if want[i][0] and self._of(i) is None}
        for b in self.bodies:
            if b.active and not b.ids and free and not b.shape.isNull():
                got = self._assign([measure(x) for x in b.shape.Solids], set(), free, want)
                if got:
                    b.ids = got
                    free -= got

    def _leave_out_feature(self, f, step, mark, why, partial):
        """Go on without this feature, or with as much of it as could be built. The bodies
        stay live, and later steps are judged by what they change."""
        bodies = [self._of(i) for i in step.changed]
        if step.new or step.gone or not bodies or None in bodies or f.op in ("transform_bodies", "joint", "place", "native"):
            return None
        bodies = list(dict.fromkeys(bodies))
        objs = []
        if partial:
            status, _, objs = self._attempt(f, mark)
            if status not in LIVE:
                self._undo(*mark)
                objs, partial = [], False
        want = self._want(f, step)
        new = {}
        for b in bodies:
            w = total([m for i in b.ids for m in want[i][0]])
            have = [measure(x) for x in b.shape.Solids]
            if not have or not b.active:
                self._undo(*mark)
                return None
            new[b] = error(total(have), w)
            shift = sum((x - y) ** 2 for x, y in zip(total(have)["center"], w["center"])) ** 0.5
            if abs(new[b][0] - b.error[0]) > OMIT * w["volume"] or shift > OMIT * w["size"]:
                self._undo(*mark)
                return None
        for b, e in new.items():
            b.error = e
            b.missing = b.missing + [f.label]
        return OMITTED, why + ["it is built in part" if partial else "it is left out"], objs

    def _changes(self, f, step):
        for i in step.changed:
            a, b = self.exact.after(f.id, i)[1], (self.exact.now.get(i) or (None, []))[1]
            if len(a) == len(b):
                yield from zip(a, b)

    def _patch(self, f, step):
        """Turn the bodies before the step into those after it by fixed booleans."""
        out = []
        if step.gone and not step.changed:
            raise Unsupported("bodies disappear")
        for i in step.gone:
            b = self._of(i)
            if b is not None and not (b.ids - set(step.gone)):
                b.active = False
        touched = []
        for i in step.changed:
            b = self._of(i)
            if b is None:
                raise Unsupported("a body it changes was not rebuilt")
            if b not in touched:
                touched.append(b)
        for b in touched:
            target = self._exact_of(f, step, b.ids - set(step.gone))
            have = b.shape
            if len(target.Faces) + len(have.Faces) > PATCH_FACES or not target.Solids:
                raise Unsupported("too large for a patch")
            hard = f.op in ("fillet", FinalStep.op) or any(s["kind"] not in ("plane", "cylinder", "cone", "sphere")
                                           for _, s in infer.new_faces(self.model, step))
            if hard and self.quick:
                raise Unsupported("too difficult for a patch")
            diff = trial.difference(have, target) if hard else trial.split(have, target)
            if diff is None:
                raise Unsupported("too difficult for a patch")
            for kind_, parts, type_ in (("removed", diff[0], "Cut"), ("added", diff[1], "Fuse")):
                if not parts:
                    continue
                fixed = self.doc.addObject("Part::Feature", "Fixed")
                fixed.Label = "%s (fixed shape, %s)" % (f.label, kind_)
                fixed.Shape = Part.Compound(parts) if len(parts) > 1 else parts[0]
                fixed.Visibility = False
                tool = self.doc.addObject("PartDesign::Body", "Tool")
                tool.Label = "%s (%s)" % (f.label, kind_)
                tool.AllowCompound = True
                tool.BaseFeature = fixed
                self.doc.recompute()
                o = self._add(b, "PartDesign::Boolean", f, " (fixed)")
                o.Type = type_
                if diff[2] and hasattr(o, "FuzzyTolerance"):
                    o.FuzzyTolerance = diff[2]
                o.setObjects([tool])
                self._check(o)
                out.append(o)
        for i in step.new:
            if self._of(i) is None:
                out += self._fixed_body(f, step, i)
        if not out:
            raise Unsupported("no difference")
        return out

    def _exact_of(self, f, step, ids):
        shapes = [self.exact.after(f.id, i)[0] if i in step.new or i in step.changed else self.exact.now[i][0] for i in sorted(ids)]
        solids = [x for s in shapes for x in s.Solids]
        return solids[0] if len(solids) == 1 else Part.Compound(solids)

    def _fixed_body(self, f, step, i):
        shape, solids = self.exact.after(f.id, i)
        o = self.doc.addObject("Part::Feature", "Fixed")
        o.Label = f.label + " (fixed shape)"
        o.Shape = shape
        if not solids:
            self.surfaces.append(o)
            self.sheets[i] = o
            return [o]
        b = self._new_body(f)
        b.component = step.after.owners.get(i, f.component)
        b.obj.BaseFeature = o
        b.ids = {i}
        name = (step.after.get("bodies", i) or {}).get("name") or next((x.get("name") for x in self.model.bodies if x["id"] == i), None)
        b.obj.Label = name or f.label
        o.Visibility = False
        self.doc.recompute()
        if b.obj.Shape.isNull():
            raise Unsupported("FreeCAD cannot read it")
        return [o]

    def _freeze(self, f, step, notes):
        """Replace every body that the step touched by its exact shape. What was built before
        stays in the tree as the earlier history, but no longer drives these bodies."""
        out = []
        for i in step.gone:
            b = self._of(i)
            if b is not None:
                b.ids.discard(i)
                if not b.ids:
                    b.active = False
        for i in step.changed + step.gone:
            old = self.sheets.pop(i, None)
            if old is not None and old in self.surfaces:
                self.surfaces.remove(old)
        todo = list(step.changed)
        while todo:
            i = todo.pop()
            b = self._of(i)
            if b is None:
                out += self._fixed_body(f, step, i)
                continue
            b.active = False
            for j in sorted(b.ids - set(step.gone)):  # a rebuilt body can stand for several
                if j in todo:
                    todo.remove(j)
                if j in step.changed:
                    out += self._fixed_body(f, step, j)
                else:
                    o = self.doc.addObject("Part::Feature", "Fixed")
                    o.Shape, o.Label = self.exact.now[j][0], f.label + " (fixed shape)"
                    n = self._new_body(f)
                    n.component, n.obj.BaseFeature, n.ids = b.component, o, {j}
                    o.Visibility = False
                    out.append(o)
            b.obj.Label += " before %s" % f.label
        for i in step.new:
            if self._of(i) is None:
                out += self._fixed_body(f, step, i)
        self.doc.recompute()
        return FROZEN, notes, out

    @property
    def _fid(self):
        return next(k for k, v in self.model.steps.items() if v is self.step)

    def _undo(self, before, tips, surfaces):
        """Remove what a failed feature left behind, sketches and datums excepted."""
        self.surfaces, self.sheets = list(surfaces[0]), dict(surfaces[1])
        for fid in [k for k, v in self.made.items() if any(o.Name not in before for _, o in v)]:
            del self.made[fid]
        keep = {r.obj.Name for r in self.sketches.values()} | {d.Name for d in self.datums.values()}
        old = {b.obj.Name for b, *_ in tips}
        for b in [b for b in self.bodies if b.obj.Name not in old]:
            for sid in [s for s, h in self.home.items() if h is b]:
                b.obj.removeObject(self.sketches[sid].obj)
                self._detach(self.sketches[sid].obj)
                del self.home[sid]
            for k in [k for k, d in self.datums.items() if k[1] == b.obj.Name]:
                keep.discard(self.datums.pop(k).Name)
            self.bodies.remove(b)
            b.obj.removeObjectsFromDocument()
        for o in reversed(self.doc.Objects[:]):
            try:
                if o.Name in before or o.Name in keep or o.TypeId.startswith("App::"):
                    continue
                parent = o.getParentGeoFeatureGroup()
                if parent is not None and o.TypeId != "PartDesign::Body":
                    parent.removeObject(o)
                self.doc.removeObject(o.Name)
            except Exception:
                pass
        for b, tip, active, ids, label, off, missing in tips:
            b.active, b.ids, b.obj.Label, b.error, b.missing = active, set(ids), label, off, list(missing)
            if b.obj.Tip != tip:
                b.obj.Tip = tip
        self.doc.recompute()

    @staticmethod
    def _drivers(body, status):
        """(live features, fixed shapes) that a body is made of."""
        live, fixed, seen, todo = 0, 0, set(), [body]
        while todo:
            o = todo.pop()
            if o is None or o.Name in seen:
                continue
            seen.add(o.Name)
            if o.TypeId == "PartDesign::Body":
                todo += [o.BaseFeature] + list(o.Group)
            elif o.TypeId == "PartDesign::Boolean":
                todo += list(o.Group)
            if o.TypeId.startswith("PartDesign::") and o.Name in status and o.TypeId not in ("PartDesign::Plane", "PartDesign::Line"):
                live += status[o.Name] in LIVE
            fixed += o.TypeId == "Part::Feature"
        return live, fixed

    def dimensions(self):
        """(dimensions of the source's features and sketches, how many of them are editable).
        Zeros are left out: formats store one for each option that is off."""
        there = {o.Name for o in self.doc.Objects}
        own = [p for p in self.model.params.values() if p.owner and not p.driven and p.type in ("length", "angle", "integer", "number")
               and p.value and p.owner in self.model.features and not self.model.features[p.owner].suppressed]
        return len(own), sum(self.kept.get(p.id) in there for p in own)

    def reach(self):
        """For each finished body, how much of its history still drives it: the features in
        its tree, back to the last fixed body."""
        status = {o: r["status"] for r in self.results for o in r["objects"]}
        out = []
        for b in self.bodies:
            if not b.active:
                continue
            live, fixed = self._drivers(b.obj, status)
            row = {"body": b.obj.Label, "name": b.obj.Name, "live": live, "fixed": fixed}
            twin = [x for x in self.bodies if x.exact is b]
            if twin:
                x = twin[0]
                inner = self._drivers(x.obj, status)
                row["editable"] = {"body": x.obj.Label, "name": x.obj.Name, "live": inner[0], "fixed": inner[1], "missing": x.missing,
                                   "volume": x.shape.Volume / x.off["volume"] - 1 if x.off["volume"] else 0.0}
            out.append(row)
        return out

    # ====================================================================== parameters
    def _parameters(self):
        """User parameters, and dimensions that other parameters use, live in one
        variable set. Every other dimension lives on the feature it belongs to."""
        m = self.model
        shared = {r for p in m.params.values() for r in p.refs if r}
        wanted = [p for p in m.params.values() if p.user or p.id in shared]
        taken = set()
        if wanted:
            self.set = self.doc.addObject("App::VarSet", "Parameters")
        types = {"length": "App::PropertyDistance", "angle": "App::PropertyAngle", "number": "App::PropertyFloat",
                 "integer": "App::PropertyInteger", "boolean": "App::PropertyBool", "text": "App::PropertyString"}
        for p in wanted:
            t = types.get(p.type)
            if t is None or p.value is None:
                continue
            n = identifier(p.name or "p", taken)
            help_ = "; ".join(x for x in (p.comment, "named '%s' in the source" % p.name if n != p.name else "") if x)
            self.set.addProperty(t, n, "User parameters" if p.user else "Shared dimensions", help_)
            setattr(self.set, n, p.value * DEG if p.type == "angle" else p.value)
            p.fc = "Parameters." + n
        for p in m.params.values():
            self._formula(p)
        for p in wanted:
            if p.fc and p.formula:
                try:
                    self.set.setExpression(p.fc.split(".")[1], p.formula)
                except Exception:
                    p.formula = None
        self.doc.recompute()

    def _formula(self, p):
        """FreeCAD text of the parameter's definition, where it is more than a number."""
        if not p.text or p.value is None or p.type not in ("length", "angle", "number") or (not p.refs and expr.is_plain(p.text)):
            return
        refs = []
        for r in p.refs:
            q = self.model.params.get(r)
            if q is None or q.fc is None or q.type not in ("length", "angle", "number", "integer"):
                return self._lost(p, "refers to a parameter that was not migrated")
            refs.append((float(q.value), q.dim, q.fc))
        try:
            v, text = expr.compile_expr(p.text, refs, p.dim, *p.units)
        except expr.ExprError as e:
            return self._lost(p, str(e))
        if abs(v - p.value) > 1e-6 * max(1, abs(p.value)):
            return self._lost(p, "gives %g, the source has %g" % (v, p.value))
        p.formula = text

    def _lost(self, p, why):
        self.lost = getattr(self, "lost", [])
        self.lost.append("%s = %s (%s)" % (p.name or "?", (p.text or "").strip(), why))

    def choose(self, f, question, answers):
        """One of `answers` to what the file does not state. The caller of the builder
        tries the others, and keeps one only where the original solid confirms it."""
        key = "%s/%s" % (f.id, question)
        self.open[key] = len(answers)
        a = answers[self.choices.get(key, 0)]
        self.notes.append("the file does not state %s: '%s' is assumed" % (question, a))
        return a

    def option(self, f, key, n):
        """Which of `n` ways to build something to try. Only where each step can be checked
        against the source's own result."""
        if self.step is None:
            return 0
        key = "%s/%s" % (f.id, key)
        self.open[key] = n
        return self.choices.get(key, 0)

    def dim(self, d, factor=1.0, angle=False):
        """(value in mm or degrees, FreeCAD expression or None) of a source dimension.
        `angle`: the place it is used in takes an angle, so a literal is in radians."""
        v = self.model.dim_value(d)
        if v is None:
            raise Unsupported("a dimension was not read by the decoder")
        if isinstance(v, bool):
            return v, None
        p = self.model.dim_param(d)
        if p is not None:
            self.touched.add(p.id)
        unit = DEG if angle or (p is not None and p.type == "angle") else 1.0
        text = p and (p.fc or p.formula)
        if text and kind(d) == "negated":
            factor_text = -factor
        else:
            factor_text = factor
        if text and factor_text != 1:
            text = "(%s) * %s" % (text, "%g" % factor_text)
        return v * unit * factor, text or None

    def bind(self, obj, prop, d, factor=1.0, unit=None):
        v, text = self.dim(d, factor, unit == "angle")
        setattr(obj, prop, int(v) if isinstance(getattr(obj, prop), int) else v)
        if text:
            obj.setExpression(prop, text)
        return v

    def _bind_constraint(self, sk, i, d, sign, scale):
        """Name a driving dimension as the source does and tie it to its formula."""
        p = self.model.dim_param(d)
        if p is None:
            return
        names = {c.Name for c in sk.Constraints if c.Name}
        n = identifier(p.name or "dim", names)
        try:
            sk.renameConstraint(i, n)
        except Exception:
            return
        if p.driven:
            sk.setDriving(i, False)
            return
        self.kept[p.id] = sk.Name
        if p.fc or p.formula:
            s = scale
            if sign == 0 and (self.model.dim_value(d) or 0) < 0:
                s = -scale
            _, text = self.dim(d, s)
            sk.setExpression("Constraints." + n, text)

    # ====================================================================== bodies, sketches, datums
    def _live(self, component=None):
        live = [b for b in self.bodies if b.active]
        own = [b for b in live if b.component == component]
        return own or live

    def _new_body(self, f):
        o = self.doc.addObject("PartDesign::Body", "Body")
        if hasattr(o, "AllowCompound"):
            o.AllowCompound = True
        b = BodyRec(o, f.component, f.id)
        self.bodies.append(b)
        return b

    def _continue(self, f, old, base, label=None):
        """A new body that starts from `base` (a body or a Part object) and takes over
        from `old`, which stays in the tree as the earlier history."""
        b = self._new_body(f)
        b.component = old.component
        b.obj.Label = label or old.obj.Label
        b.obj.BaseFeature = base
        old.active = False
        self.doc.recompute()
        if b.obj.Shape.isNull() or not b.obj.Shape.Solids:
            raise Unsupported("FreeCAD could not start a body from the earlier one")
        return b

    def _add(self, body, type_, f, suffix=""):
        o = body.obj.newObject(type_, type_.split("::")[1])
        body.obj.Tip = o  # newObject does not move the tip for patterns
        o.Label = f.label + suffix
        return o

    def _check(self, o, body=None):
        self.doc.recompute()
        if not o.isValid():
            raise Unsupported("FreeCAD could not compute it: %s" % o.getStatusString())
        if o.Shape.isNull() or not o.Shape.Faces:
            raise Unsupported("FreeCAD gives an empty shape")
        return o

    def _check_sense(self, f, o):
        """SolidWorks files: keep the direction that gives the faces the feature made. The
        stated one can belong to another sketch."""
        self.doc.recompute()
        have = infer.fit(self.model, f, o.Shape) if o.isValid() and not o.Shape.isNull() else 0
        if have is not None and have < 0.5 and (f.id in self.truth or have == 0) and hasattr(o, "Reversed"):
            o.Reversed = not o.Reversed
            self.doc.recompute()
            if not o.isValid() or o.Shape.isNull() or infer.fit(self.model, f, o.Shape) <= have:
                o.Reversed = not o.Reversed
        self._check(o)

    def _sketch(self, sid):
        if sid in self.sketches:
            return self.sketches[sid]
        s = self.model.sketches.get(sid)
        if s is None:
            raise Unsupported("its sketch was not decoded")
        frame = (s.get("plane") or {}).get("resolved")
        where = self.recovered.get(sid) or (frame and frame_placement(frame))
        if not where:
            raise Unsupported("the plane of its sketch was not decoded")
        f = self.model.sketch_feature.get(sid)
        o = self.doc.addObject("Sketcher::SketchObject", "Sketch")
        o.Label = (f and f.name) or s.get("name") or "Sketch"
        o.Placement = where
        rec = build_sketch(self.model, o, sid, self._bind_constraint, sid in self._drilled_sketches(), self._unplaced(sid, f))
        self.sketches[sid] = rec
        self.doc.recompute()
        return rec

    @staticmethod
    def _whole_sketch(v):
        ps = picks(v.get("profile")) or []
        return ps[0]["target"]["value"] if len(ps) == 1 and ps[0]["target"]["kind"] == "sketch" else None

    def _arbitrate(self):
        """Check each extrusion's sketch against the faces it made, before anything is built."""
        self.truth, self.wrong, self._searched = {}, {}, set()
        for f in self.model.order:
            stated = self._whole_sketch(f.value) if f.op == "extrude" else None
            if stated:
                got = infer.true_sketch(self.model, stated, f)
                if got:
                    self.truth[f.id] = got
                    self.recovered.setdefault(*got)
                    continue
                r = ((self.model.sketches.get(stated) or {}).get("plane") or {}).get("resolved")
                if r and infer.agreement(self.model, stated, frame_placement(r), f) == 0:
                    self.wrong[f.id] = (stated,)

    def _look_ahead(self, f, sid):
        """SolidWorks files: before a sketch is built, see whether its extrusion agrees with it."""
        if self.exact is None or sid in self.sketches or not f.id.startswith("sldprt:"):
            return
        i = self.model.order.index(f)
        user = next((g for g in self.model.order[i + 1:] if g.op == "extrude" and self._whole_sketch(g.value) == sid), None)
        between = self.model.order[i + 1:self.model.order.index(user)] if user else []
        if user and not any(g.id in self.model.steps for g in between):
            self._find_profile(user, sid)

    def _find_profile(self, user, sid):
        """Search for the profile by the material that `user` moved, if the faces did not tell."""
        step = self.model.steps.get(user.id)
        if step is None or user.id in self.truth or user.id in self._searched or not self.exact.complete(user.id, step):
            return
        self._searched.add(user.id)
        r = ((self.model.sketches.get(sid) or {}).get("plane") or {}).get("resolved")
        if r and infer.agreement(self.model, sid, frame_placement(r), user) == 1:
            return
        got = self._by_material(user, step, sid)
        if got and got[0] not in self.sketches:
            self._adjudge(user, got)

    def _adjudge(self, user, got):
        self.truth[user.id] = got
        self.wrong.pop(user.id, None)
        self.recovered[got[0]] = got[1]

    def _by_material(self, user, step, sid):
        touched = [s for i in step.new + step.changed for s in self.exact.after(user.id, i)[0].Solids]
        old = [s for i in step.changed + step.gone if i in self.exact.now for s in self.exact.now[i][0].Solids]
        if not touched or sum(len(s.Faces) for s in touched + old) > PATCH_FACES:
            return None
        b = (user.value.get("output") or {}).get("boolean") or {}
        return place.search(self.model, user, sid, Part.Compound(old) if old else None, Part.Compound(touched), kind(b.get("op")) == "cut")

    def _search_again(self, f, sid):
        """The faces led to a place that does not give the original shape: go by the material."""
        got = self._by_material(f, self.step, sid)
        if not got:
            raise Unsupported("no sketch, at no usual place, gives its shape")
        self._adjudge(f, got)
        rec = self.sketches.get(got[0])
        if rec is None:
            return
        d = rec.obj.Placement.inverse().multiply(got[1])
        if d.Base.Length < 1e-5 and abs(d.Rotation.Angle) < 1e-6:
            return
        if any(k != f.id and o.Name != rec.obj.Name and rec.obj in o.OutList for k, v in self.made.items() for _, o in v):
            raise Unsupported("its sketch is needed elsewhere at another place")
        self._detach(rec.obj)
        rec.obj.Placement = got[1]
        self.doc.recompute()
        if got[0] in self.home:
            self._attach(rec.obj, self.home[got[0]], got[1])

    @staticmethod
    def _detach(o):
        pl = o.Placement
        o.MapMode = "Deactivated"
        o.AttachmentSupport = []
        o.Placement = pl

    def _adopt(self, sid, body):
        """Put the sketch into the body that first uses it and attach it there."""
        rec = self.sketches[sid]
        if sid in self.home:
            return rec
        body.obj.addObject(rec.obj)
        self.home[sid] = body
        plane = self.model.sketches[sid].get("plane") or {}
        self._attach(rec.obj, body, rec.obj.Placement, construction_picks(plane))
        return rec

    def _attach(self, o, body, target, sources=()):
        """Attach `o` so that it sits at `target`: to the datum it was drawn on, to the
        face it lies on, or to the nearest origin plane, in this order."""
        supports = []
        for p in sources:
            t = p.get("target") or {}
            if t.get("kind") == "principal":
                supports.append((self._origin(body, t["value"].get("entity")), ""))
            elif t.get("kind") == "datum":
                d = self._datum(t["value"].get("feature"), body)
                supports.append((d, "") if d is not None else (None, ""))
        tip = body.tip
        if not any(s[0] for s in supports) and tip is not None and not tip.Shape.isNull():
            for i in Matcher(self.model, tip.Shape).coplanar_faces(target)[:1]:
                supports.append((tip, "Face%d" % (i + 1)))
        z = target.Rotation.multVec(V(0, 0, 1))
        best = max(("xy_plane", abs(z.z)), ("xz_plane", abs(z.y)), ("yz_plane", abs(z.x)), key=lambda x: x[1])[0]
        supports.append((self._origin(body, best), ""))
        for s in supports:
            if s[0] is None or s[0] is o:
                continue
            o.AttachmentSupport = [s]
            o.MapMode = "FlatFace"
            o.AttachmentOffset = App.Placement()
            self.doc.recompute()
            if not o.isValid():
                continue
            o.AttachmentOffset = o.Placement.inverse().multiply(target)
            self.doc.recompute()
            d = o.Placement.inverse().multiply(target)
            if o.isValid() and d.Base.Length < 1e-6 and abs(d.Rotation.Angle) < 1e-7:
                return s
        self._detach(o)
        o.Placement = target
        return None

    def _origin(self, body, entity):
        role = {"xy_plane": "XY_Plane", "xz_plane": "XZ_Plane", "yz_plane": "YZ_Plane",
                "x_axis": "X_Axis", "y_axis": "Y_Axis", "z_axis": "Z_Axis", "origin": "Origin"}.get(entity)
        for o in body.obj.Origin.OriginFeatures:
            if getattr(o, "Role", None) == role:
                return o
        return None

    def _datum(self, fid, body):
        """The datum feature `fid` inside `body`: its origin plane or axis, or a datum object."""
        f = self.model.features.get(fid)
        if f is None or f.op != "datum":
            return None
        el = f.value["element"]
        con = el.get("value")
        if not isinstance(con, dict):
            return None
        for p in construction_picks(con):
            t = p.get("target") or {}
            if t.get("kind") == "principal" and len(construction_picks(con)) == 1 and not con.get("after") \
                    and not any(i.get("value") for i in con["inputs"]):
                return self._origin(body, t["value"].get("entity"))
        key = (fid, body.obj.Name)
        if key in self.datums:
            return self.datums[key]
        r = con.get("resolved")
        if not r:
            return None
        if el["kind"] == "axis":
            o = self._axis_object(body, vec(r["origin"]), vec(r["direction"]), f.label)
        elif el["kind"] in ("plane", "frame"):
            o = body.obj.newObject("PartDesign::Plane" if el["kind"] == "plane" else "PartDesign::CoordinateSystem", "Datum")
            o.Label = f.label
            self.datums[key] = o
            target = frame_placement(r)
            s = self._attach(o, body, target, construction_picks(con))
            # A plane at a distance from another keeps that distance as its own value.
            for i in con.get("inputs") or []:
                val = i.get("value") or {}
                if s and val.get("kind") == "length" and kind((i.get("role") or {}).get("relation")) == "offset":
                    z = o.AttachmentOffset.Base.z
                    v = self.model.dim_value(val["value"]) or 0
                    if abs(abs(z) - abs(v)) < 1e-6 and v:
                        _, text = self.dim(val["value"], 1 if z * v > 0 else -1)
                        if text:
                            o.setExpression(".AttachmentOffset.Base.z", text)
        else:
            return None
        self.datums[key] = o
        self.doc.recompute()
        return o

    def _axis_object(self, body, origin, direction, label="Axis"):
        o = body.obj.newObject("PartDesign::Line", "Axis")
        o.Label = label
        self._attach(o, body, App.Placement(origin, App.Rotation(V(0, 0, 1), direction)))
        return o

    def _axis(self, con, body, need_point=True):
        """(reference, direction) of an axis or a direction construction, in `body`."""
        r = (con or {}).get("resolved")
        if not r:
            raise Unsupported("its axis or direction was not read by the decoder")
        d = vec(r["direction"]) if "direction" in r else vec(r)
        p = vec(r["origin"]) if "origin" in r else V(0, 0, 0)
        for q in construction_picks(con):
            t = q.get("target") or {}
            if t.get("kind") == "sketch_entity":
                sid = self.model.entities[t["value"]]["sketch"]
                rec = self._sketch(sid)
                self._adopt(sid, body)
                gi = rec.geo.get(t["value"])
                if gi is not None and self.home[sid] is body and isinstance(rec.obj.Geometry[gi], Part.LineSegment):
                    g = rec.obj.Geometry[gi]
                    u = rec.obj.Placement.Rotation.multVec(g.EndPoint - g.StartPoint)
                    if rec.obj.getConstruction(gi):
                        n = "Axis%d" % sum(rec.obj.getConstruction(i) and isinstance(rec.obj.Geometry[i], Part.LineSegment) for i in range(gi))
                    else:
                        n = "Edge%d" % (gi + 1)
                    return (rec.obj, [n]), u.normalize(), d
            if t.get("kind") == "datum":
                o = self._datum(t["value"].get("feature"), body)
                if o is not None and o.TypeId == "PartDesign::Line":
                    return (o, [""]), o.Placement.Rotation.multVec(V(0, 0, 1)), d
        if not need_point or (p - d * p.dot(d)).Length < 1e-7:
            for e, u in (("x_axis", V(1, 0, 0)), ("y_axis", V(0, 1, 0)), ("z_axis", V(0, 0, 1))):
                if u.cross(d).Length < 1e-7:
                    return (self._origin(body, e), [""]), u, d
        return (self._axis_object(body, p, d), [""]), d, d

    def _plane(self, con, body):
        for q in construction_picks(con):
            t = q.get("target") or {}
            o = None
            if t.get("kind") == "principal":
                o = self._origin(body, t["value"].get("entity"))
            elif t.get("kind") == "datum":
                o = self._datum(t["value"].get("feature"), body)
            if o is not None:
                return o
        r = (con or {}).get("resolved")
        if not r:
            raise Unsupported("its plane was not read by the decoder")
        n, p = vec(r["normal"]), vec(r["origin"])
        if abs(n.dot(p)) < 1e-7:
            for e, u in (("yz_plane", V(1, 0, 0)), ("xz_plane", V(0, 1, 0)), ("xy_plane", V(0, 0, 1))):
                if u.cross(n).Length < 1e-7:
                    return self._origin(body, e)
        o = body.obj.newObject("PartDesign::Plane", "Plane")
        self._attach(o, body, frame_placement(r))
        return o

    # ====================================================================== profiles
    class Profile:
        """What a swept feature uses: faces in world space, and how to link to them."""
        def __init__(self, faces, normal, sid=None, subs=("",), support=None, wires=None):
            self.faces, self.normal, self.sid = faces, normal, sid
            self.undecided = False   # its regions were not read
            self.extra = []   # binders that stand between the sketch and the feature
            self.order = []   # picked curves, in pick order
            self.subs, self.support, self.wires = list(subs), support, wires

    def _profile(self, selection, curves=False):
        ps = picks(selection)
        if not ps:
            raise Unsupported("its profile was not read by the decoder")
        kinds = {p["target"]["kind"] for p in ps}
        within = {(p["target"].get("value") or {}).get("within", {}).get("value") for p in ps if p["target"]["kind"] == "native"}
        if self.step is not None and not curves and len(within) == 1 and None not in within and within <= set(self.model.sketches) \
                and all(p["target"]["kind"] == "native" or p["target"].get("value", {}).get("sketch") in within for p in ps
                        if p["target"]["kind"] in ("native", "sketch_region")) and kinds <= {"native", "sketch_region"}:
            return self._open_profile(within.pop())
        if kinds <= {"sketch", "sketch_region", "sketch_entity"}:
            sids = []
            for p in ps:
                t = p["target"]
                s = t["value"] if t["kind"] == "sketch" else t["value"]["sketch"] if t["kind"] == "sketch_region" \
                    else self.model.entities[t["value"]]["sketch"]
                if s not in sids:
                    sids.append(s)
            if len(sids) > 1:
                raise Unsupported("its profile uses several sketches")
            return self._sketch_profile(sids[0], ps, kinds, curves)
        if len(ps) == 1:  # a face of the model
            for b in self._live():
                m = Matcher(self.model, b.shape)
                hit = m.pick_faces(ps[0])
                if len(hit) == 1 and isinstance(m.faces[hit[0]].Surface, Part.Plane):
                    face = m.faces[hit[0]]
                    return self.Profile([face], face.normalAt(0, 0), None, ["Face%d" % (hit[0] + 1)], (b.tip, b))
        raise Unsupported("its profile is model geometry that could not be found")

    def _open_profile(self, sid):
        """The whole sketch, whose used regions are still to be found by `_regions`."""
        rec = self._sketch(sid)
        pl = rec.obj.Placement
        faces = [placed(x, pl) for x in self._internals(rec)]
        if not faces:
            raise Unsupported("the profile is not closed")
        prof = self.Profile(faces, pl.Rotation.multVec(V(0, 0, 1)), sid)
        prof.undecided = True
        return prof

    def _regions(self, f, prof, sense, a, b, ends, shift, op):
        """Regions of the sketch that the source used: those over which material appears, or
        for a cut disappears. Returns {index of the region: the body it became or None}."""
        rec = self.sketches[prof.sid]
        step = self.step
        after = {i: self.exact.after(f.id, i)[0] for i in step.new + step.changed}
        before = [self.exact.now[i][0] for i in step.changed + step.gone if i in self.exact.now]
        size = max([s.BoundBox.DiagonalLength for s in list(after.values()) + before if s is not None] or [1])
        known = all(x is None or x["type"] == "Length" for x in (a, b))
        la = a["value"] if a["type"] == "Length" else size
        lb = 0 if b is None else b["value"] if b["type"] == "Length" else size
        if ends:
            la = lb = la / 2
        ts = [shift - lb + (la + lb) * t for t in (0.02, 0.17, 0.35, 0.5, 0.68, 0.84, 0.98)]
        if op != "cut" and not known:
            ts = [shift + size * 1e-4]
        return self._used_regions(rec, after, before, lambda p: [p + sense * t for t in ts], op)

    def _swept_regions(self, f, prof, origin, axis, low, high, op):
        """The same for a revolution from `low` to `high` degrees."""
        step = self.step
        after = {i: self.exact.after(f.id, i)[0] for i in step.new + step.changed}
        before = [self.exact.now[i][0] for i in step.changed + step.gone if i in self.exact.now]
        turns = [App.Placement(V(0, 0, 0), App.Rotation(axis, low + (high - low) * t), origin)
                 for t in (0.02, 0.17, 0.35, 0.5, 0.68, 0.84, 0.98)]
        return self._used_regions(self.sketches[prof.sid], after, before, lambda p: [t.multVec(p) for t in turns], op)

    def _used_regions(self, rec, after, before, sweep, op):
        pl = rec.obj.Placement
        out = {}
        inside = lambda s, p: s is not None and any(x.isInside(p, 1e-7, False) for x in s.Solids)
        for i, face in enumerate(self._internals(rec)):
            qs = sweep(pl.multVec(interior_point(face)))
            was = [any(inside(s, q) for s in before) for q in qs]
            if op == "cut":
                if any(was) and not any(inside(s, q) for s in after.values() for q in qs):
                    out[i] = None
            elif not all(was):
                home = next((k for k, s in after.items() if all(inside(s, q) for q in qs)), None)
                if home is not None:
                    out[i] = home
        return out

    def _sketch_profile(self, sid, ps, kinds, curves):
        rec = self._sketch(sid)
        pl = rec.obj.Placement
        z = pl.Rotation.multVec(V(0, 0, 1))
        edges = [placed(g.toShape(), pl) for i, g in enumerate(rec.obj.Geometry)
                 if not rec.obj.getConstruction(i) and not isinstance(g, Part.Point)]
        if curves:
            subs, ids = [""], []
            if "sketch_entity" in kinds or "sketch_region" in kinds:
                for p in ps:
                    t = p["target"]
                    ids += [t["value"]] if t["kind"] == "sketch_entity" else [u["entity"] for u in t["value"]["region"]["outer"]] \
                        + [u["entity"] for h in t["value"]["region"].get("holes") or [] for u in h]
                gis = [rec.geo[i] for i in dict.fromkeys(ids) if i in rec.geo]
                total = [i for i, g in enumerate(rec.obj.Geometry) if not rec.obj.getConstruction(i) and not isinstance(g, Part.Point)]
                if sorted(gis) != total:
                    subs = ["Edge%d" % (i + 1) for i in gis]
                edges = [placed(rec.obj.Geometry[i].toShape(), pl) for i in gis]
            prof = self.Profile([], z, sid, subs, wires=[Part.Wire(c) for c in Part.sortEdges(edges)])
            prof.order = ids
            return prof

        whole = self._bullseye(edges)
        if kinds == {"sketch"}:
            if not whole:
                whole = self._internals(rec)  # crossing curves: every region
                if not whole:
                    raise Unsupported("the profile is not closed")
            return self.Profile(whole, z, sid)
        regions = []
        loose = [p["target"]["value"] for p in ps if p["target"]["kind"] == "sketch_entity"]
        for p in ps:
            if p["target"]["kind"] == "sketch_region":
                regions.append(p["target"]["value"]["region"])
            elif p["target"]["kind"] == "sketch":
                return self.Profile(whole, z, sid)
        if loose:
            regions.append({"outer": [{"entity": e} for e in loose], "holes": []})
        self._internals(rec)
        chosen, faces, bad = region_faces(rec, regions)
        if bad or not chosen:
            raise Unsupported("%d of %d picked sketch regions could not be found" % (bad or len(regions), len(regions)))
        area = sum(faces[i].Area for i in chosen)
        if whole and abs(sum(w.Area for w in whole) - area) < 1e-6 * max(area, 1):
            return self.Profile(whole, z, sid)
        world = [placed(faces[i], pl) for i in chosen]
        return self.Profile(world, z, sid, ["InternalFace%d" % (i + 1) for i in chosen])

    def _internals(self, rec):
        if not rec.obj.MakeInternals:
            rec.obj.MakeInternals = True
            rec.obj.touch()
            self.doc.recompute()
        return rec.obj.InternalShape.Faces

    @staticmethod
    def _bullseye(edges):
        try:
            wires = [Part.Wire(c) for c in Part.sortEdges(edges)]
            if not wires or not all(w.isClosed() for w in wires):
                return []
            f = Part.makeFace(wires, "Part::FaceMakerBullseye")
            return f.Faces if f.isValid() else []
        except Exception:
            return []

    def _use(self, o, prof, body):
        """Link feature `o` to its profile; through a binder where that is another body's."""
        if prof.support:
            tip, owner = prof.support
            if owner is body:
                o.Profile = (tip, prof.subs)
                return False
            src = tip
        else:
            rec = self._adopt(prof.sid, body)
            if prof.extra:
                if prof.extra[0].getParentGeoFeatureGroup() is None:
                    for x in prof.extra:
                        body.obj.addObject(x)
                o.Profile = (prof.extra[-1], [""])
                return False
            if self.home[prof.sid] is body:
                o.Profile = (rec.obj, prof.subs)
                return True
            src = rec.obj
        b = self._binder(body, src, prof.subs)
        o.Profile = (b, [""])
        return False

    def _binder(self, body, src, subs):
        b = body.obj.newObject("PartDesign::SubShapeBinder", "Binder")
        b.Support = [(src, tuple(subs))]
        b.Label = src.Label + " (linked)"
        b.Visibility = False
        self.doc.recompute()
        return b

    # ====================================================================== which bodies
    def _targets(self, f, output_boolean, tool):
        """(operation, bodies) for a feature whose rough solid is `tool`."""
        b = output_boolean
        live = self._live(f.component)
        if self.step is not None:
            return self._targets_seen(b)
        if b is None:
            if live:
                self.notes.append("the file does not say how it combines with the part: joined")
            return ("join", live[:1]) if live else ("new", [])
        if b["kind"] == "new_body" or not live:
            if b["kind"] == "apply" and b.get("op", {}).get("kind") != "join":
                raise Unsupported("no body to cut")
            return "new", []
        op = b["op"]["kind"] if isinstance(b["op"], dict) else b["op"]
        if op not in ("join", "cut", "intersect"):
            raise Unsupported("boolean '%s'" % op)
        if len(live) == 1:
            return op, live
        hit = []
        for x in live:
            try:
                if op == "join":
                    ok = x.shape.distToShape(tool)[0] < 1e-5
                else:
                    ok = x.shape.common(tool).Volume > 1e-6
            except Exception:
                ok = False
            if ok:
                hit.append(x)
        named = picks((b.get("targets") or {}) if (b.get("targets") or {}).get("kind") == "selected" else {})
        if named and len(named) < len(hit):
            ids = {r["value"] for p in named for r in p.get("resolved") or []}
            ranked = sorted(hit, key=lambda x: -max([self._likeness(x, i) for i in ids] or [0]))
            hit = ranked[:len(named)]
        if not hit:
            if op == "join":
                return op, live[-1:]
            raise Unsupported("it does not touch any body")
        return op, hit

    def _targets_seen(self, b):
        """The same, from what the step did in the source."""
        step = self.step
        op = None
        if b and b["kind"] == "apply":
            op = b["op"]["kind"] if isinstance(b["op"], dict) else b["op"]
            if op not in ("join", "cut", "intersect"):
                raise Unsupported("boolean '%s'" % op)
        elif b is None and step.changed:
            grown = sum(m["volume"] for i in step.changed for m in self.exact.after(self._fid, i)[1]) \
                > sum(m["volume"] for i in step.changed for m in (self.exact.now.get(i) or (0, []))[1])
            op = "join" if grown else "cut"
        survivors = [x for x in (self._of(i) for i in step.changed) if x is not None]
        others = [x for x in (self._of(i) for i in step.gone) if x is not None]
        hit = list(dict.fromkeys(survivors + others))
        if op is None or op == "join" and not hit:
            return "new", []
        if not hit:
            raise Unsupported("the body it works on was not rebuilt" if step.changed or step.gone else "it changes no body")
        return op, hit

    def _likeness(self, body, stored_id):
        """How much of a stored body's surfaces `body` has: pairs them across the kernel change."""
        if not hasattr(self, "_body_surfaces"):
            g, region, shell = self.model.geometry, {}, {}
            for r in g.get("regions") or []:
                region[r["id"]] = r.get("body")
            for s in g.get("shells") or []:
                shell[s["id"]] = region.get(s.get("region"))
            self._body_surfaces = {}
            for fa in g.get("faces") or []:
                self._body_surfaces.setdefault(shell.get(fa.get("shell")), []).append(fa["id"])
        ids = self._body_surfaces.get(stored_id) or []
        faces = body.shape.Faces
        if not ids or len(ids) * len(faces) > 2000000:
            return 0
        hits = 0
        for i in ids:
            s = self.model.surface_of_face(i)
            hits += bool(s) and any(on_surface(x, s) for x in faces)
        return hits / (len(ids) + abs(len(faces) - len(ids)) * 0.5)

    def _fuse(self, f, bodies):
        """A join that touches several bodies makes them one."""
        if len(bodies) > 1:
            o = self._add(bodies[0], "PartDesign::Boolean", f, " (merge)")
            o.Type = "Fuse"
            o.setObjects([b.obj for b in bodies[1:]])
            for b in bodies[1:]:
                b.active = False
            self._check(o)
            return [o]
        return []

    def _apply(self, f, boolean, tool, additive, subtractive, configure):
        """Create the additive or subtractive feature in every body it acts on."""
        op, bodies = self._targets(f, boolean, tool)
        if op == "new":
            bodies = [self._new_body(f)]
            named = [x for x in self.model.bodies if x.get("name")]
            if len(named) == 1 and len(self.model.bodies) == 1:
                bodies[0].obj.Label = named[0]["name"]
        out = []
        targets = bodies[:1] if op in ("new", "join") else bodies
        for b in targets:
            before = b.shape.Volume if b.tip else 0.0
            o = self._add(b, "PartDesign::" + (additive if op in ("new", "join") else subtractive), f)
            if op == "intersect":
                o.Operation = "Common"
            configure(o, b, op not in ("new", "join"))
            self._check_sense(f, o)
            out.append(o)
            self.made.setdefault(f.id, []).append((b, o))
            if op == "join" and o.Shape.Volume < before * (1 - 1e-6):
                # A union that loses material is a failure of the kernel: often of its clean-up of seams.
                o.Refine = False
                self.doc.recompute()
                if o.Shape.isNull() or o.Shape.Volume < before * (1 - 1e-6):
                    raise Unsupported("FreeCAD's kernel cannot join it to the part")
            if op != "join" and before and o.Shape.Volume < 0.5 * before and infer.fit(self.model, f, o.Shape) == 0:
                raise Unsupported("as decoded it would remove most of the part, and gives none of the faces it made")
            if op in ("cut", "join") and b.tip and abs(o.Shape.Volume - before) < 1e-9 * max(before, 1):
                self.notes.append("it does not change the part")
        if op == "join":
            out += self._fuse(f, bodies)
        return out

    # ====================================================================== sketches and datums
    def _do_sketch(self, f):
        sid = f.value
        s = self.model.sketches.get(sid)
        if s is None:
            raise Unsupported("its contents were not decoded")
        if sid in self._hole_sketches():
            return "ignored"  # built, or replaced, by its hole feature
        self._look_ahead(f, sid)
        rec = self._sketch(sid)
        self.notes += rec.notes
        if sid in self.recovered:
            self.notes.append("its plane was not decoded, or wrongly: placed so that its curves meet the faces it made")
        hard = {k: n for k, n in rec.skipped.items() if "redundant" not in k}
        if hard:
            self.notes.append("%d relation(s) left out: %s" % (
                sum(hard.values()), "; ".join("%s x%d" % kv for kv in sorted(hard.items()))))
        if rec.matched:
            self.notes.append("%d dimension(s) placed by their value" % rec.matched)
        return [rec.obj]

    def _unplaced(self, sid, f):
        """Dimensions of a sketch that belong to no relation which could be read."""
        if f is None:
            return []
        if not hasattr(self, "_related"):
            self._related = {v for cs in self.model.sketch_constraints.values() for c in cs
                             if kind(c.get("relation")) != "native" for v in _strings(c["relation"])}
        return [p for p in self.model.params.values() if p.owner == f.id and not p.driven and p.type in ("length", "angle")
                and p.value and p.id not in self._related]

    def _drilled_sketches(self):
        """Sketches whose free points are hole centres."""
        if not hasattr(self, "_centres"):
            self._centres = set()
            for f in self.model.order:
                if f.op == "hole" and f.value["positions"].get("kind") == "points":
                    pos = f.value["positions"]
                    for p in picks((pos.get("value") or pos).get("points")) or []:
                        t = p["target"]
                        if t["kind"] == "sketch":
                            self._centres.add(t["value"])
                        elif t["kind"] == "sketch_entity":
                            self._centres.add(self.model.entities[t["value"]]["sketch"])
        return self._centres

    def _hole_sketches(self):
        """The two sketches that SolidWorks' hole wizard keeps per hole: positions, and
        the bore's outline, which the Hole feature states as numbers."""
        if not hasattr(self, "_wizard"):
            self._wizard, used = set(), set()
            for f in self.model.order:
                if f.op != "hole" and isinstance(f.value, dict):
                    used |= {p["target"].get("value") for p in picks(f.value.get("profile")) or [] if p["target"]["kind"] == "sketch"}
            for i, f in enumerate(self.model.order):
                if f.op == "hole" and f.id.startswith("sldprt:"):
                    for g in self.model.order[max(0, i - 2):i]:
                        if g.op == "sketch" and g.value not in used:
                            self._wizard.add(g.value)
        return self._wizard

    def _do_spatial_sketch(self, f):
        i = self.model.order.index(f)
        if any(g.op == "hole" for g in self.model.order[i + 1:i + 3]):
            return "ignored"
        raise Unsupported("a 3D sketch")

    def _do_thread(self, f):
        if self.model.flag(((f.value.get("spec") or {}).get("modeled"))):
            raise Unsupported("a modelled thread")
        self.notes.append("a cosmetic thread: it has no geometry, and is not migrated")
        return "ignored"

    def _do_datum(self, f):
        el = f.value["element"]
        con = el.get("value")
        if el["kind"] == "points" or (isinstance(con, dict) and not con.get("resolved")):
            ps = construction_picks(con) if isinstance(con, dict) else []
            if el["kind"] == "points" or (ps and ps[0]["target"]["kind"] == "principal"):
                return "ignored"
            raise Unsupported("its position was not decoded")
        return "ignored" if not self.bodies else self._datum_now(f)

    def _datum_now(self, f):
        b = self._live(f.component)
        o = self._datum(f.id, b[-1]) if b else None
        return [o] if o is not None else "ignored"

    def _leftovers(self):
        """Sketches and datums that no feature used still belong in the tree."""
        live = self._live()
        for sid, rec in self.sketches.items():
            if sid not in self.home and live:
                fid = self.model.sketch_feature.get(sid)
                own = self._live(fid.component if fid else None)
                self._adopt(sid, own[0])
        for sid, rec in self.sketches.items():
            rec.obj.Visibility = False
        for d in self.datums.values():
            d.Visibility = False

    # ====================================================================== extrude, revolve
    def _limit(self, f, prof, lim, direction, role):
        """One end of an extrusion as a dict: {'type', 'value', 'text', 'face', 'offset'}."""
        k = kind(lim)
        if k in (None, "at_origin"):
            return None
        if k == "amount":
            v, t = self.dim(lim["value"])
            return {"type": "Length", "value": v, "text": t}
        if k in ("through_all", "last"):
            return {"type": "ThroughAll"}
        if k == "next":
            return {"type": "UpToFirst"}
        if k == "to_geometry":
            ps = picks(lim["value"].get("target") if "value" in lim else lim.get("target")) or []
            for b in self._live(f.component):
                m = Matcher(self.model, b.shape)
                for p in ps:
                    hit = m.pick_faces(p)
                    if len(hit) == 1:
                        off = (lim.get("value") or lim).get("offset")
                        o = self.dim(off["value"]) if kind(off) in ("distance", "translated") else (0, None)
                        return {"type": "UpToFace", "face": (b, hit[0]), "offset": o}
        # The target is unread, but the source names the cap this feature made: measure to it.
        d = infer.cap_distance(self.model, f, role, prof.faces[0].CenterOfMass, direction)
        if d is not None:
            self.notes.append("its end condition (%s) was not decoded: the length %.6g mm is measured on the original part and will not follow edits" % (k, d))
            return {"type": "Length", "value": d, "text": None}
        capped = any(r in (role, None) and s["kind"] == "plane" and vec(s["normal"]).cross(direction).Length < 1e-6
                     for r, _, s in infer.stored_faces(self.model, f.id))
        op = kind(((f.value.get("output") or {}).get("boolean") or {}).get("op"))
        if not capped and op == "cut" and infer.stored_faces(self.model, f.id):
            self.notes.append("its end condition (%s) was not decoded: it leaves no bottom on the original part, so it cuts through all" % k)
            return {"type": "ThroughAll"}
        raise Unsupported("its end condition (%s) was not decoded" % k)

    def _do_extrude(self, f):
        v = f.value
        form = kind((v.get("output") or {}).get("body")) or "solid"
        thin = v["output"]["body"] if form == "thin" else None
        source = v["profile"]
        stated = self._whole_sketch(v)
        if stated and self.step is not None and f.id.startswith("sldprt:") and stated not in self.sketches:
            self._find_profile(f, stated)
        if stated and self.step is not None and f.id.startswith("sldprt:") and self.option(f, "search", 2):
            self._search_again(f, stated)
        better = stated and self.truth.get(f.id)
        if stated in self.wrong.get(f.id, ()):
            raise Unsupported("the decoder bound it to a sketch that does not give the faces it made, and no other sketch does")
        if better and better[0] != stated:
            source = {"picks": {"kind": "named", "value": [{"target": {"kind": "sketch", "value": better[0]}}]}}
            self.notes.append("the decoder bound it to another sketch, which does not give its faces: '%s' does"
                              % self._sketch(better[0]).obj.Label)
        prof = self._profile(source, curves=form in ("thin", "sheet"))
        if form == "thin":
            self._thin(f, prof, thin)
        d = v.get("direction") or {"kind": "profile_normal"}
        reverse, custom = False, None
        if d["kind"] == "profile_normal":
            reverse = self.model.flag(d.get("reversed"))
            axis = prof.normal
            if prof.sid in self.recovered:  # the stated sense belongs to another sketch or place
                reverse = infer.sense(self.model, f, self.recovered[prof.sid]) < 0
        else:
            r = (d.get("direction") or d.get("value") or {}).get("resolved") or d.get("resolved")
            if not r:
                raise Unsupported("its direction was not decoded")
            axis = custom = vec(r)
        if v.get("outside") is not None and self.model.flag(v["outside"]):
            raise Unsupported("'flip side to cut'")
        if self.option(f, "sense", 2):
            reverse = not reverse
            self.notes.append("it runs against the stored direction")
        sense = axis * (-1 if reverse else 1)
        if form == "sheet":
            return self._sheet_extrude(f, prof, sense, v.get("span") or {}, v.get("origin"))

        span = v.get("span") or {}
        ends = None
        measured = None
        if self.step is not None and form in ("solid", "thin") and self.option(f, "length", 2):
            measured = self._extent(f, kind(((v.get("output") or {}).get("boolean") or {}).get("op")) == "cut",
                                    self.sketches[prof.sid].obj.Placement.Base if prof.sid else prof.faces[0].CenterOfMass, sense)
            self.notes.append("its length does not give the original shape, or was not read: it is measured on the original part")
            a, b = measured
        elif span.get("kind") == "symmetric":
            measure = span.get("measure") or self.choose(f, "whether its length is per side or in total", ["per_side", "total"])
            total = self.dim(span["amount"], 2 if measure == "per_side" else 1)
            a, b = {"type": "Length", "value": total[0], "text": total[1]}, None
            ends = "Symmetric"
        elif span.get("kind") == "between":
            a = self._limit(f, prof, span.get("end"), sense, "end")
            b = self._limit(f, prof, span.get("start"), sense * -1, "start")
        else:
            raise Unsupported("its length was not decoded")
        if b is None and a and a["type"] == "Length" and f.id.startswith("sldprt:") and self.option(f, "span", 2):
            ends = "Symmetric"
            self.notes.append("it extends to both sides of its sketch, not to one as decoded")
        origin = v.get("origin") or {} if measured is None else {}
        shift = None
        if origin.get("kind") == "offset":
            shift = self.dim(origin["value"])
        elif origin.get("kind") == "faces":
            shift = self._start_face(origin["value"], prof, sense)
        elif origin.get("kind") not in (None, "profile_plane"):
            raise Unsupported("it starts at a plane or point other than the sketch")
        if a is None:
            a, b, reverse, sense = b, None, not reverse, sense * -1
            if shift:
                shift = (-shift[0], shift[1] and "-(%s)" % shift[1])
        if a is None:
            raise Unsupported("it has no length")
        if b and b["type"] == "Length" and a["type"] == "Length" and b["value"] < 0 and a["value"] + b["value"] > 0:
            # The far side starts beyond the profile: a start offset.
            shift = (-b["value"], "-(%s)" % b["text"] if b["text"] else None)
            a = {"type": "Length", "value": a["value"] + b["value"],
                 "text": "(%s) + (%s)" % (a["text"] or "%r mm" % a["value"], b["text"] or "%r mm" % b["value"]) if a["text"] or b["text"] else None}
            b = None
        if a["type"] == "Length" and a["value"] < 0 and (b is None or b["value"] < 0 if b and b["type"] == "Length" else b is None):
            a["value"], a["text"] = -a["value"], a["text"] and "-(%s)" % a["text"]
            if b:
                b["value"], b["text"] = -b["value"], b["text"] and "-(%s)" % b["text"]
            if ends != "Symmetric":
                reverse, sense = not reverse, sense * -1
                if shift:
                    shift = (-shift[0], shift[1] and "-(%s)" % shift[1])
        if any(x and x["type"] == "Length" and x["value"] < 0 for x in (a, b)):
            raise Unsupported("its two ends overlap")

        op = kind(((v.get("output") or {}).get("boolean") or {}).get("op")) or "new"
        groups = None
        if self.step is not None and prof.sid and form == "solid" and op in ("new", "join", "cut") \
                and (prof.undecided or self.option(f, "regions", 2)):
            used = self._regions(f, prof, sense, a, b, ends, shift[0] if shift else 0, op)
            if not used:
                raise Unsupported("no region of its sketch gives its shape")
            prof = self._with_regions(prof, used)
            self.notes.append("the regions of its sketch were found by what it did to the original part")
        if self.step is not None and prof.sid and form == "solid" and op == "new" and 1 < len(self.step.new) <= 12:
            used = self._regions(f, prof, sense, a, b, ends, shift[0] if shift else 0, op)
            mine = {int(x[12:]) - 1 for x in prof.subs if x} or set(used)
            homes = {}
            for i in mine & set(used):
                homes.setdefault(used[i], set()).add(i)
            if len(homes) > 1 and mine <= set(used):
                groups = [self._with_regions(prof, h) for _, h in sorted(homes.items())]

        draft = v.get("draft") or {}
        tool = self._rough(prof, sense, a, b, ends, shift[0] if shift else 0)

        def configure(o, body, subtractive):
            direct = self._use(o, prof, body)
            if custom is not None or not direct:
                o.UseCustomVector = True
                o.Direction = sense
                o.AlongSketchNormal = False
                o.Reversed = False
            else:
                o.Reversed = (not reverse) if subtractive else reverse
            o.SideType = "Symmetric" if ends else ("Two sides" if b else "One side")
            for lim, n in ((a, ""), (b, "2")):
                if not lim:
                    continue
                t = lim["type"]
                if t == "ThroughAll" and not subtractive:
                    t = "UpToLast"
                if t == "UpToFace":
                    owner, i = lim["face"]
                    if owner is body:
                        setattr(o, "UpToFace" + n, (body_tip_before, ["Face%d" % (i + 1)]))
                    else:
                        bd = self._binder(body, owner.tip, ["Face%d" % (i + 1)])
                        setattr(o, "UpToFace" + n, (bd, ["Face1"]))
                    off, text = lim["offset"]
                    setattr(o, "Offset" + n, -off)
                    if text:
                        o.setExpression("Offset" + n, "-(%s)" % text)
                setattr(o, "Type" + n, t)
                if t == "Length":
                    setattr(o, "Length" + n, lim["value"])
                    if lim["text"]:
                        o.setExpression("Length" + n, lim["text"])
            if draft.get("end"):
                self.bind(o, "TaperAngle", draft["end"], -1, "angle")
            if draft.get("start") and b:
                self.bind(o, "TaperAngle2", draft["start"], -1, "angle")
            if shift:
                o.StartType = "Offset"
                o.StartOffset = shift[0]
                if shift[1]:
                    o.setExpression("StartOffset", shift[1])

        # Up-to faces belong to the state before this feature.
        tips = {b_.obj.Name: b_.tip for b_ in self.bodies}
        inner = configure

        def configure_at(o, body, subtractive):
            nonlocal body_tip_before
            body_tip_before = tips.get(body.obj.Name)
            inner(o, body, subtractive)

        body_tip_before = None
        if groups:  # the source made several bodies: so does this
            out = []
            for prof in groups:
                out += self._apply(f, {"kind": "new_body"}, tool, "Pad", "Pocket", configure_at)
            return out
        return self._apply(f, (v.get("output") or {}).get("boolean"), tool, "Pad", "Pocket", configure_at)

    def _with_regions(self, prof, used):
        rec = self.sketches[prof.sid]
        inner = self._internals(rec)
        out = self.Profile([placed(inner[i], rec.obj.Placement) for i in sorted(used)], prof.normal, prof.sid,
                           ["InternalFace%d" % (i + 1) for i in sorted(used)])
        return out

    def _extent(self, f, cut, point, sense):
        """The ends of an extrusion, as _limit gives them, by the material that it moved."""
        step = self.step
        key = (f.id, cut)
        if getattr(self, "_moved", (None,))[0] != key:
            after = [s for i in step.new + step.changed for s in self.exact.after(f.id, i)[0].Solids]
            before = [s for i in step.changed + step.gone if i in self.exact.now for s in self.exact.now[i][0].Solids]
            if not after or sum(len(s.Faces) for s in after + before) > PATCH_FACES // 2:
                raise Unsupported("its length cannot be measured")
            after, before = Part.Compound(after), Part.Compound(before) if before else None
            self._moved = (key, after if before is None else before.cut(after) if cut else after.cut(before))
        m = self._moved[1]
        if not m.Solids:
            raise Unsupported("its length cannot be measured")
        box = placed(m, App.Placement(V(0, 0, 0), App.Rotation(sense, V(0, 0, 1)))).BoundBox
        at = point.dot(sense)
        low, high = box.ZMin - at, box.ZMax - at
        low = 0.0 if abs(low) < 1e-5 else low
        end = {"type": "Length", "value": high, "text": None}
        return end, ({"type": "Length", "value": -low, "text": None} if low else None)

    def _start_face(self, v, prof, sense):
        for p in picks(v["faces"]) or []:
            s = (p.get("witness") or {}).get("surface")
            if s and s["kind"] == "plane" and vec(s["normal"]).cross(sense).Length < 1e-6:
                d = (vec(s["origin"]) - prof.faces[0].CenterOfMass).dot(sense)
                off = self.dim(v["offset"]) if v.get("offset") else (0, None)
                self.notes.append("it starts at a face: here at the same fixed distance from its sketch")
                return d + off[0], ("%r mm + (%s)" % (d, off[1]) if off[1] else None)
        raise Unsupported("the face it starts at could not be found")

    @staticmethod
    def _rough(prof, sense, a, b, ends, shift):
        """An approximate tool solid: good enough to see which bodies it meets."""
        la = a["value"] if a["type"] == "Length" else FAR
        lb = b and (b["value"] if b["type"] == "Length" else FAR) or 0
        if ends:
            la = lb = la / 2
        base = Part.Compound(prof.faces)
        base.translate(sense * (shift - lb))
        return base.extrude(sense * (la + lb))

    def _thin(self, f, prof, form):
        """Turn the profile's curves into the cross-section of a thin wall: FreeCAD's
        binder offsets them and fills the gap."""
        t = form["thickness"]
        if form.get("ends") or form.get("start") or t["kind"] == "offsets":
            raise Unsupported("a thin wall with caps or two thicknesses")
        if t["kind"] == "symmetric":
            d, side = t["value"], "center"
        else:
            d, side = t["value"]["value"], kind(t["value"].get("side"))
        if len(prof.wires) != 1:
            raise Unsupported("a thin wall of %d separate curves" % len(prof.wires))
        w = prof.wires[0]
        closed = w.isClosed()
        if not closed and len(w.Edges) == 1 and isinstance(w.Edges[0].Curve, Part.Line):
            raise Unsupported("a thin wall along one straight line: FreeCAD cannot offset it")
        if side not in ("center", "inside", "outside", "left", "right"):
            raise Unsupported("it is not known on which side its wall grows")
        rec = self.sketches[prof.sid]
        src, subs = rec.obj, prof.subs
        v, _ = self.dim(d)

        def ribbon(factor, fill, source, names, shift=None):
            b = self.doc.addObject("PartDesign::SubShapeBinder", "Wall")
            b.Label = "%s wall" % f.label
            b.Support = [(source, tuple(names))]
            b.MakeFace = False
            b.OffsetJoinType = "Intersection"
            b.OffsetFill = fill
            b.OffsetOpenResult = not closed
            self.bind(b, "Offset", d, factor)
            b.Visibility = False
            self.doc.recompute()
            return b

        if side == "center":
            inner = ribbon(-0.5, False, src, subs)
            wall = ribbon(1, True, inner, [""])
            prof.extra = [inner, wall]
        else:
            wall = ribbon(1 if side in ("outside", "right") else -1, True, src, subs)
            if side in ("left", "right") and wall.Shape.Faces and not self._on_side(w, wall.Shape, side, prof.normal, self._start(prof, rec)):
                self.bind(wall, "Offset", d, -wall.Offset / v)
                self.doc.recompute()
            prof.extra = [wall]
        if len(wall.Shape.Faces) != 1:
            raise Unsupported("FreeCAD cannot offset its profile")
        prof.faces = wall.Shape.Faces

    def _start(self, prof, rec):
        """The first picked curve in its own direction: what left and right refer to."""
        for p in prof.order:
            gi = rec.geo.get(p)
            if gi is not None:
                return placed(rec.obj.Geometry[gi].toShape(), rec.obj.Placement)
        return prof.wires[0].Edges[0]

    @staticmethod
    def _on_side(wire, face, side, normal, first):
        """Left and right are seen looking against the profile normal."""
        m = (first.FirstParameter + first.LastParameter) / 2
        p, t = first.valueAt(m), first.tangentAt(m)
        left = normal.cross(t).normalize()
        q = p + left * (1e-3 if side == "left" else -1e-3)
        return face.distToShape(Part.Vertex(q))[0] < 1e-6

    def _surface(self, f, type_, prof):
        """A surface body: a Part object, as PartDesign holds solids only."""
        b = ((f.value.get("output") or {}).get("boolean") or {}).get("kind")
        if b not in (None, "new_body"):
            raise Unsupported("a surface joined to or cut from another body")
        o = self.doc.addObject(type_, type_.split("::")[1])
        o.Label = f.label
        src = self.sketches[prof.sid].obj if prof else None
        if prof and prof.subs != [""]:
            w = self.doc.addObject("PartDesign::SubShapeBinder", "Binder")
            w.Support = [(src, tuple(prof.subs))]
            w.Label = src.Label + " (picked curves)"
            w.MakeFace = False
            w.Visibility = False
            self.doc.recompute()
            src = w
        self.surfaces.append(o)
        return o, src

    def _sheet_extrude(self, f, prof, sense, span, origin):
        if kind(origin) not in (None, "profile_plane"):
            raise Unsupported("a surface that starts away from its sketch")
        o, src = self._surface(f, "Part::Extrusion", prof)
        o.Base, o.DirMode, o.Dir, o.Solid = src, "Custom", sense, False
        try:
            if span.get("kind") == "symmetric":
                measure = span.get("measure") or self.choose(f, "whether its length is per side or in total", ["per_side", "total"])
                o.Symmetric = True
                self.bind(o, "LengthFwd", span["amount"], 2 if measure == "per_side" else 1)
            else:
                for key, prop in (("end", "LengthFwd"), ("start", "LengthRev")):
                    lim = span.get(key) or {}
                    if lim.get("kind") == "amount":
                        self.bind(o, prop, lim["value"])
                    elif lim.get("kind") not in (None, "at_origin"):
                        raise Unsupported("a surface with the end condition '%s'" % lim["kind"])
            return [self._check(o)]
        except Exception:
            self.surfaces.remove(o)
            raise

    def _sheet_revolve(self, f, v):
        prof = self._profile(v["profile"], curves=True)
        r = (v.get("axis") or {}).get("resolved")
        if not r:
            raise Unsupported("its axis was not decoded")
        span = v.get("span") or {}
        o, src = self._surface(f, "Part::Revolution", prof)
        try:
            o.Source, o.Solid = src, False
            o.Base, o.Axis = vec(r["origin"]), vec(r["direction"])
            if span.get("kind") == "symmetric":
                measure = span.get("measure") or self.choose(f, "whether its angle is per side or in total", ["per_side", "total"])
                o.Symmetric = True
                self.bind(o, "Angle", span["amount"], 2 if measure == "per_side" else 1, "angle")
            elif kind(span.get("end")) == "amount" and kind(span.get("start")) in (None, "at_origin"):
                self.bind(o, "Angle", span["end"]["value"], unit="angle")
            else:
                raise Unsupported("a surface of revolution with two ends")
            return [self._check(o)]
        except Exception:
            self.surfaces.remove(o)
            raise

    def _do_native(self, f):
        k = f.value.get("kind")
        if k == "f3d:reverse_shape":
            self.notes.append("it flips the normals of a surface: its shape stays the same")
            return "ignored"
        if k in ("f3d:NewComponent", "f3d:Position"):
            return "ignored"
        raise Unsupported("no translation for '%s'" % k)

    _do_place = _do_joint = _do_rigid_group = lambda self, f: self._assembly(f)

    def _assembly(self, f):
        raise Unsupported("an assembly record: components are placed, and joints are not rebuilt")

    def _do_revolve(self, f):
        v = f.value
        form = kind((v.get("output") or {}).get("body")) or "solid"
        if form == "sheet":
            return self._sheet_revolve(f, v)
        if form != "solid":
            raise Unsupported("a thin revolve")
        prof = self._profile(v["profile"])
        r = (v.get("axis") or {}).get("resolved")
        if not r:
            raise Unsupported("its axis was not decoded")
        span = v.get("span") or {}
        sym = span.get("kind") == "symmetric"
        a2 = None
        if sym:
            measure = span.get("measure") or self.choose(f, "whether its angle is per side or in total", ["per_side", "total"])
            a = self.dim(span["amount"], 2 if measure == "per_side" else 1, True)
        elif span.get("kind") == "between":
            e, s = span.get("end"), span.get("start")
            if kind(e) == "at_origin":
                e, s = s, e
                flip = True
            else:
                flip = False
            if kind(e) != "amount" or kind(s) not in (None, "at_origin", "amount"):
                raise Unsupported("its end condition is not an angle")
            a = self.dim(e["value"], angle=True)
            a2 = self.dim(s["value"], angle=True) if kind(s) == "amount" else None
            if flip:
                a = (-a[0], a[1] and "-(%s)" % a[1])
        else:
            raise Unsupported("its angle was not decoded")
        back = a[0] < 0
        if back:
            a = (-a[0], a[1] and "-(%s)" % a[1])
        o0, d0 = vec(r["origin"]), vec(r["direction"])
        op = kind(((v.get("output") or {}).get("boolean") or {}).get("op")) or "new"
        if self.step is not None and prof.sid and op in ("new", "join", "cut") and (prof.undecided or self.option(f, "regions", 2)):
            turn = -a[0] if back else a[0]
            low, high = (-a[0] / 2, a[0] / 2) if sym else (-a2[0], turn) if a2 else (0, turn)
            used = self._swept_regions(f, prof, o0, d0, low, high, op)
            if not used:
                raise Unsupported("no region of its sketch gives its shape")
            prof = self._with_regions(prof, used)
            self.notes.append("the regions of its sketch were found by what it did to the original part")
        tool = Part.Compound([x.revolve(o0, d0, 360 if sym or a2 else (-a[0] if back else a[0])) for x in prof.faces]) if self.step is None else None

        def configure(o, body, subtractive):
            self._use(o, prof, body)
            ref, have, want = self._axis(v["axis"], body)
            o.ReferenceAxis = ref
            rev = back != (have.dot(want) < 0)
            o.Reversed = (not rev) if subtractive else rev
            o.SideType = "Symmetric" if sym else ("Two sides" if a2 else "One side")
            for x, n in ((a, "Angle"), (a2, "Angle2")):
                if x:
                    setattr(o, n, x[0])
                    if x[1]:
                        o.setExpression(n, x[1])

        return self._apply(f, (v.get("output") or {}).get("boolean"), tool, "Revolution", "Groove", configure)

    # ====================================================================== dress-up
    def _edges(self, f, selection):
        """{body: edge names} of an edge selection, and how many picks were not found."""
        ps = picks(selection) or []
        one = len(f.value["sets"]) == 1
        found, lost = {}, 0
        ms = [(b, Matcher(self.model, b.shape)) for b in self._live(f.component) if b.tip]
        if self.step is not None:
            hit = [b for b in (self._of(i) for i in self.step.changed) if b is not None]
            ms = [(b, Matcher(self.model, b.shape)) for b in hit] or ms
        way = self.option(f, "edges", 3) if one else 0
        for p in ps if way == 0 else []:
            for b, m in ms:
                hit = m.pick_edges(p)
                if not hit and kind(p.get("target")) != "entity":
                    for i in m.pick_faces(p):  # a face pick means all its edges
                        hit += [k for k in range(len(m.edges)) if i in m.faces_of_edge(k)]
                if hit:
                    found.setdefault(b.obj.Name, (b, []))[1].extend(hit)
                    break
            else:
                lost += 1
        proven = 0
        if one and (way == 1 or way == 0 and (lost or not ps or self.step is None)):
            for b, m in ms:
                got = infer.blended_edges(self.model, f, m)
                if got:
                    proven += len(got)
                    found.setdefault(b.obj.Name, (b, []))[1].extend(got)
        if way == 2 or (one and not found and self.step is not None):
            for b, m in ms:
                got = infer.vanished_edges(b.shape, self._exact_of(f, self.step, b.ids - set(self.step.gone))) if b.ids else []
                if got:
                    proven += len(got)
                    found.setdefault(b.obj.Name, (b, []))[1].extend(got)
        out = [(b, ["Edge%d" % (i + 1) for i in sorted(set(e))]) for b, e in found.values()]
        if not out:
            raise Unsupported("its edges were not read by the decoder" if not ps
                              else "none of its %d edges could be found on the rebuilt part" % len(ps))
        total = sum(len(n) for _, n in out)
        if proven and (lost or not ps or way):
            self.notes.append("its edges were found by what it did to the original part")
        elif lost and total < len(ps):
            self.notes.append("%d of %d picked edges could not be found" % (lost, len(ps)))
        return out

    def _do_fillet(self, f):
        out = []
        for n, s in enumerate(f.value["sets"]):
            if s["kind"] != "edges":
                raise Unsupported("a %s fillet" % s["kind"].replace("_", " "))
            size = (s.get("section") or {}).get("size")
            if kind(size) != "radius":
                raise Unsupported("a fillet with a %s size" % (kind(size) or "unread"))
            for b, names in self._edges(f, s["edges"]):
                tip = b.tip
                o = self._add(b, "PartDesign::Fillet", f, " (%d)" % (n + 1) if len(f.value["sets"]) > 1 else "")
                o.Base = (tip, names)
                way = self.option(f, "kernel", 3)
                # Two rounds that just meet leave a face of no width, which the kernel cannot build.
                self.bind(o, "Radius", size["value"], 0.99995 if way == 1 else 1)
                if way == 1:
                    self.notes.append("its radius is 0.005 % smaller: FreeCAD cannot build rounds that just meet")
                if way == 2:
                    o.Refine = False
                self._dress(f, b, o, tip)
                out.append(o)
        return out

    def _dress(self, f, b, o, tip):
        self.made.setdefault(f.id, []).append((b, o))
        self.doc.recompute()
        if o.isValid() and not o.Shape.isNull() and o.Shape.isValid():
            return
        # One edge may be impossible after its neighbour is rounded (a tangent chain picked twice).
        src, names = o.Base
        good = []
        start = time.monotonic()
        for e in list(names) if not self.quick else []:
            if time.monotonic() - start > 20:
                break
            o.Base = (src, good + [e])
            self.doc.recompute()
            if o.isValid() and not o.Shape.isNull() and o.Shape.isValid():
                good.append(e)
            if len(names) > 60:
                break
        if not good:
            raise Unsupported("FreeCAD could not compute it: %s" % o.getStatusString())
        o.Base = (src, good)
        self.notes.append("%d of %d edges failed in FreeCAD's kernel" % (len(names) - len(good), len(names)))
        self._check(o)

    def _do_chamfer(self, f):
        out = []
        for n, s in enumerate(f.value["sets"]):
            size = s.get("size") or {}
            k = size.get("kind")
            if k not in ("distance", "distances", "distance_angle"):
                raise Unsupported("a chamfer with a %s size" % (k or "unread"))
            for b, names in self._edges(f, s["edges"]):
                tip = b.tip
                o = self._add(b, "PartDesign::Chamfer", f, " (%d)" % (n + 1) if len(f.value["sets"]) > 1 else "")
                o.Base = (tip, names)
                v = size.get("value", size)
                if k == "distance":
                    self.bind(o, "Size", v)
                elif k == "distances":
                    o.ChamferType = "Two distances"
                    self.bind(o, "Size", v["first"])
                    self.bind(o, "Size2", v["second"])
                else:
                    o.ChamferType = "Distance and Angle"
                    self.bind(o, "Size", v["distance"])
                    self.bind(o, "Angle", v["angle"], unit="angle")
                uneven = k == "distances" and abs(o.Size.Value - o.Size2.Value) > 1e-9 or k == "distance_angle" and abs(o.Angle.Value - 45) > 1e-6
                if not uneven:
                    self._dress(f, b, o, tip)
                    out.append(o)
                    continue
                sides = self._chamfer_sides(f, o, names)
                if sides is None:
                    stated = bool(self.model.flag(s.get("flip")))
                    o.FlipDirection = stated != (self.choose(f, "which face gets the first distance", ["one face", "the other"]) == "the other")
                    self._dress(f, b, o, tip)
                    out.append(o)
                    continue
                first, other = sides
                o.Base, o.FlipDirection = (tip, first or other), not first
                self._dress(f, b, o, tip)
                out.append(o)
                if first and other:  # a second feature, whose edges must be found again on the new shape
                    again = [_find_edge(o.Shape, tip.Shape.getElement(e)) for e in other]
                    if None in again:
                        raise Unsupported("its edges need different sides, and some could not be found again")
                    q = self._add(b, "PartDesign::Chamfer", f, " (other side)")
                    q.Base, q.ChamferType, q.FlipDirection = (o, again), o.ChamferType, True
                    self.bind(q, "Size", v["distance"] if k == "distance_angle" else v["first"])
                    if k == "distance_angle":
                        self.bind(q, "Angle", v["angle"], unit="angle")
                    else:
                        self.bind(q, "Size2", v["second"])
                    self._dress(f, b, q, o)
                    out.append(q)
        return out

    def _chamfer_sides(self, f, o, names):
        """(edges right as they are, edges to flip) by the faces the chamfer left, or None."""
        want = [x for x, _ in infer.blend_faces(self.model, f)]
        if not want:
            return None
        src = o.Base[0]
        first, other = [], []
        for e in names:
            for flip, group in ((False, first), (True, other)):
                o.Base, o.FlipDirection = (src, [e]), flip
                self.doc.recompute()
                if o.isValid() and not o.Shape.isNull():
                    new = [x for x in o.Shape.Faces if any(on_surface(x, w) for w in want)]
                    if new:
                        group.append(e)
                        break
            else:
                return None
        return first, other

    def _do_shell(self, f):
        v = f.value
        ps = picks(v["removed"])
        t = v.get("thickness") or {}
        if ps is None or t.get("kind") != "one_side" or v.get("faces"):
            raise Unsupported("a shell without openings read, or with several thicknesses")
        if not ps:
            return self._hollow(f, t)
        for b in self._live(f.component):
            m = Matcher(self.model, b.shape)
            faces = sorted({i for p in ps for i in m.pick_faces(p)})
            if faces:
                tip = b.tip
                o = self._add(b, "PartDesign::Thickness", f)
                o.Base = (tip, ["Face%d" % (i + 1) for i in faces])
                self.bind(o, "Value", t["value"]["value"])
                side = kind(t["value"].get("side"))
                o.Reversed = side != "outside"
                o.Join = "Intersection"
                if side is None:
                    self.notes.append("the wall side is not stated: inside is assumed")
                self.made.setdefault(f.id, []).append((b, o))
                self._check(o)
                return [o]
        raise Unsupported("its open faces could not be found")

    def _hollow(self, f, t):
        """A shell without an opening. PartDesign has none: cut the body from its own
        offset (wall outside), or the offset from the body (wall inside)."""
        live = self._live(f.component)
        if self.step is not None:
            live = [b for b in live if b.ids & set(self.step.changed)]
        if len(live) != 1:
            raise Unsupported("a closed shell of one of several bodies")
        old = live[0]
        side = kind(t["value"].get("side"))
        outside = side == "outside"
        if side is None:
            outside = self.choose(f, "on which side its wall grows", ["inside", "outside"]) == "outside"
        off = self.doc.addObject("Part::Offset", "Offset")
        off.Label = f.label + " offset"
        off.Source = old.obj
        off.Visibility = False
        self.bind(off, "Value", t["value"]["value"], 1 if outside else -1)
        for join in ("Intersection", "Arc", "Tangent"):  # sharp corners first, as the source has them
            off.Join = join
            self.doc.recompute()
            if off.isValid() and not off.Shape.isNull() and off.Shape.Solids:
                break
        self._check(off)
        name = old.obj.Label
        b = self._continue(f, old, off if outside else old.obj, name)
        old.obj.Label = "%s before %s" % (name, f.label)
        tool = self.doc.addObject("PartDesign::Body", "Tool")
        tool.Label = f.label + " core"
        tool.AllowCompound = True
        tool.BaseFeature = old.obj if outside else off
        self.doc.recompute()
        o = self._add(b, "PartDesign::Boolean", f)
        o.Type = "Cut"
        o.setObjects([tool])
        self.made.setdefault(f.id, []).append((b, o))
        self.notes.append("a closed shell is not one feature in FreeCAD: it is an offset and a boolean here, and the thickness is on '%s'" % off.Label)
        return [self._check(o)]

    def _do_split(self, f):
        """Split a body by a plane: two bodies, each starting from the whole, each with
        the other side cut away."""
        m = f.value["mode"]
        v = m.get("value", m)
        tools = v.get("tools") or {}
        if m.get("kind") != "by_tools" or tools.get("kind") != "plane":
            raise Unsupported("a split by something other than a plane" if v.get("method") is None
                              else "a split of faces: it changes no solid")
        kept = v.get("kept") or {}
        if kept.get("kind") not in (None, "all"):
            raise Unsupported("a split that keeps one side")
        con = tools.get("value", tools)
        live = self._live(f.component)
        ps = picks(v.get("targets")) or []
        where = self._plane_of(con)
        z = where.Rotation.multVec(V(0, 0, 1))
        cut = [b for b in live if self._straddles(b.shape, where.Base, z)]
        if self.step is not None:
            cut = [b for b in cut if b.ids & (set(self.step.changed) | set(self.step.gone))]
        elif len(cut) > 1:
            ids = [r["value"] for p in ps for r in p.get("resolved") or []]
            if not ids or not ps:
                raise Unsupported("the body it splits could not be told apart")
            cut = sorted(cut, key=lambda b: -max(self._likeness(b, i) for i in ids))[:len(ps)]
        if not cut:
            raise Unsupported("its plane does not cross the body")
        out = []
        for old in cut:
            name = old.obj.Label
            for n, reverse in ((1, False), (2, True)):
                b = self._continue(f, old, old.obj, "%s (%d)" % (name, n))
                plane = self._plane(con, b)
                box = old.shape.BoundBox
                sk = b.obj.newObject("Sketcher::SketchObject", "Sketch")
                sk.Label = f.label + " half"
                c = box.Center - z * (box.Center - where.Base).dot(z)
                r = box.DiagonalLength * 2
                corner = [V(-r, -r, 0), V(r, -r, 0), V(r, r, 0), V(-r, r, 0)]
                sk.addGeometry([Part.LineSegment(corner[i], corner[(i + 1) % 4]) for i in range(4)], False)
                sk.AttachmentSupport = [(plane, "")]
                sk.MapMode = "FlatFace"
                self.doc.recompute()
                at = sk.Placement.inverse().multVec(c)
                sk.AttachmentOffset = App.Placement(V(at.x, at.y, at.z), App.Rotation())
                sk.Visibility = False
                o = self._add(b, "PartDesign::Pocket", f, " (%d)" % n)
                o.Profile = (sk, [""])
                o.Type = "ThroughAll"
                o.Reversed = reverse
                self._check(o)
                self.made.setdefault(f.id, []).append((b, o))
                out.append(o)
            old.obj.Label = "%s before %s" % (name, f.label)
            if abs(sum(o.Shape.Volume for o in out[-2:]) - old.shape.Volume) > 1e-6 * old.shape.Volume:
                raise Unsupported("FreeCAD's kernel could not split it cleanly")
        return out

    def _plane_of(self, con):
        r = con.get("resolved")
        for q in construction_picks(con) if not r else []:
            t = q.get("target") or {}
            if t.get("kind") == "datum":
                g = self.model.features.get(t["value"].get("feature"))
                r = g and ((g.value["element"].get("value") or {}).get("resolved"))
            elif t.get("kind") == "principal":
                n = {"xy_plane": (0, 0, 1), "xz_plane": (0, 1, 0), "yz_plane": (1, 0, 0)}.get(t["value"].get("entity"))
                if n:
                    return App.Placement(V(0, 0, 0), App.Rotation(V(0, 0, 1), V(*n)))
        if not r:
            raise Unsupported("its plane was not read by the decoder")
        return frame_placement(r)

    @staticmethod
    def _straddles(shape, p, z):
        ts = [(v.Point - p).dot(z) for v in shape.Vertexes]
        return bool(ts) and min(ts) < -1e-6 and max(ts) > 1e-6

    def _do_draft(self, f):
        v = f.value
        out = []
        for s in v["sets"]:
            ps = picks(s.get("faces"))
            if not ps or kind(s.get("angle")) != "one":
                raise Unsupported("its faces or angle were not decoded")
            for b in self._live(f.component):
                m = Matcher(self.model, b.shape)
                faces = [m.pick_faces(p) for p in ps]
                if not all(faces):
                    raise Unsupported("its faces were not decoded")
                neutral = [i for p in construction_picks(v.get("neutral")) for i in m.pick_faces(p)]
                if not neutral:
                    raise Unsupported("its neutral plane was not decoded")
                tip = b.tip
                o = self._add(b, "PartDesign::Draft", f)
                o.Base = (tip, ["Face%d" % (i + 1) for i in sorted({i for x in faces for i in x})])
                o.NeutralPlane = (tip, ["Face%d" % (neutral[0] + 1)])
                self.bind(o, "Angle", s["angle"]["value"], unit="angle")
                self.made.setdefault(f.id, []).append((b, o))
                out.append(self._check(o))
                break
        return out

    # ====================================================================== holes
    def _do_hole(self, f):
        v = f.value
        shape = v["shape"]
        if shape["kind"] != "bore":
            raise Unsupported("a %s hole" % shape["kind"])
        bore = shape.get("value", shape)
        if not bore.get("diameter"):
            raise Unsupported("its diameter was not decoded")
        pos = v["positions"]
        if pos["kind"] != "points":
            raise Unsupported("positions given by construction")
        ps = picks((pos.get("value") or pos)["points"]) or []
        sid, exact, chosen = None, [], []
        for p in ps:
            t = p["target"]
            if t["kind"] == "sketch":
                sid = t["value"]
            elif t["kind"] == "sketch_entity":
                sid = self.model.entities[t["value"]]["sketch"]
                chosen.append(t["value"])
            elif t["kind"] == "spatial_sketch_entity":
                e = self.model.spatial_entities.get(t["value"])
                c = e and e["definition"].get("value")
                if c and c.get("kind") == "point":
                    exact.append(vec(c["value"]))
        live = self._live(f.component)
        if not live:
            raise Unsupported("no body to drill")
        axes = infer.hole_axes(self.model, f, self.model.dim_value(bore["diameter"]))
        rec = None
        if sid and ((self.model.sketches.get(sid) or {}).get("plane") or {}).get("resolved"):
            rec = self._sketch(sid)
        if rec and axes and not self._keep_drilled(rec, axes):
            rec = None
        if rec and chosen:
            at = [self._centre(rec, e) for e in chosen]
            if None in at:
                raise Unsupported("a point it is drilled at was not rebuilt")
            if len(at) != len(self._points(rec)) or any(min((p - q).Length for q in self._points(rec)) > 1e-6 for p in at):
                # Some of the sketch's points only: a Hole drills all of them, so it gets its own.
                exact, rec, axes = at, None, []
                self.notes.append("it uses some points of '%s': they are copied to a sketch of its own, and do not follow that one"
                                  % self.sketches[sid].obj.Label)
        if rec:
            world = self._points(rec)
            z = rec.obj.Placement.Rotation.multVec(V(0, 0, 1))
            body, face = self._drilled(live, world, z)
            if not world:
                raise Unsupported("its position sketch holds no points")
            self._adopt(sid, body)
            if self.home[sid] is not body:
                raise Unsupported("its position sketch is in another body")
            jobs = [(body, rec.obj)]
        elif axes:
            jobs = self._mouths(f, live, axes)
            self.notes.append("its positions were not decoded: taken from the original solid")
        elif exact:
            body, face = self._drilled(live, exact, None)
            if face is None:
                raise Unsupported("its points do not lie on one flat face")
            jobs = [(body, self._point_sketch(f, body, face.normalAt(0, 0), exact))]
        else:
            raise Unsupported("its positions were not decoded")
        out = []
        for n, (body, sk) in enumerate(jobs):
            out.append(self._drill(f, v, bore, body, sk, " (%d)" % (n + 1) if len(jobs) > 1 else ""))
        return out

    @staticmethod
    def _centre(rec, entity):
        """World position of a sketch point, or of the centre of a circle."""
        if entity in rec.points:
            return rec.obj.Placement.multVec(rec.points[entity])
        c = rec.curve.get(entity)
        return rec.obj.Placement.multVec(vec(c["value"]["center"])) if c and c["kind"] in ("circle", "arc") else None

    def _keep_drilled(self, rec, axes):
        """Keep as points only those that carry a hole. False where the sketch lacks one."""
        seen = set()
        for i, g in enumerate(rec.obj.Geometry):
            if not isinstance(g, Part.Point):
                continue
            p = rec.obj.Placement.multVec(V(g.X, g.Y, 0))
            hit = None
            for k, (o, a, _, _) in enumerate(axes):
                if (p - o).cross(a).Length < 2e-3 and k not in seen:
                    hit = k
                    break
            if hit is not None:
                seen.add(hit)
            if rec.obj.getConstruction(i) == (hit is not None):
                rec.obj.toggleConstruction(i)
        self.doc.recompute()
        z = rec.obj.Placement.Rotation.multVec(V(0, 0, 1))
        return len(seen) == len(axes) and all(a.cross(z).Length < 1e-5 for _, a, _, _ in axes)

    @staticmethod
    def _points(rec):
        return [rec.obj.Placement.multVec(V(g.X, g.Y, 0)) for i, g in enumerate(rec.obj.Geometry)
                if isinstance(g, Part.Point) and not rec.obj.getConstruction(i)]

    def _mouths(self, f, live, axes):
        """Group bores by the flat face they enter: one position sketch for each."""
        groups = []
        for o, a, lo, hi in axes:
            best = None
            for b in live:
                for fa in b.shape.Faces:
                    if not isinstance(fa.Surface, Part.Plane) or fa.Surface.Axis.cross(a).Length > 1e-5:
                        continue
                    t = fa.Surface.Position.dot(a)
                    p = o + a * t
                    if distance(fa, p) > 1e-4:
                        continue
                    n = fa.normalAt(0, 0)
                    # The mouth is at an end of the bore, and the bore lies behind its face.
                    miss = abs(t - hi) if n.dot(a) > 0 else abs(t - lo)
                    if best is None or miss < best[0] - 1e-6:
                        best = (miss, b, n, p)
            if best is None:
                raise Unsupported("the face it is drilled into could not be found")
            for g in groups:
                if g[0] is best[1] and (g[1] - best[2]).Length < 1e-6 and abs((g[2][0] - best[3]).dot(best[2])) < 1e-4:
                    g[2].append(best[3])
                    break
            else:
                groups.append((best[1], best[2], [best[3]]))
        return [(b, self._point_sketch(f, b, n, ps)) for b, n, ps in groups]

    def _drill(self, f, v, bore, body, sk, suffix):
        before = body.shape.Volume
        o = self._add(body, "PartDesign::Hole", f, suffix)
        o.Profile = (sk, [""])
        o.BaseProfileType = 1  # points only
        o.ThreadType = "None"
        self.bind(o, "Diameter", bore["diameter"])
        ext = v.get("extent") or {}
        if ext.get("kind") == "amount":
            o.DepthType = "Dimension"
            self.bind(o, "Depth", ext["value"])
        elif ext.get("kind") in ("through_all", "last"):
            o.DepthType = "ThroughAll"
        elif ext.get("kind") in ("next", "to_geometry", "to_plane"):
            o.DepthType = "ThroughAll"
            self.notes.append("its end condition '%s' is drilled through all" % ext["kind"])
        else:
            raise Unsupported("its depth was not decoded")
        bottom = bore.get("bottom") or {}
        if bottom.get("kind") == "drill_point" and (bottom.get("value") or bottom).get("angle"):
            bv = bottom.get("value") or bottom
            o.DrillPoint = "Angled"
            self.bind(o, "DrillPointAngle", bv["angle"], unit="angle")
            o.DrillForDepth = bv.get("depth_to") == "tip"
        else:
            o.DrillPoint = "Flat"
        self._hole_head(o, bore)
        th = v.get("thread")
        if th:
            self.notes.append("its thread is not cut or annotated (the bore has the stored diameter)")
        self.doc.recompute()
        if not o.isValid() or abs(o.Shape.Volume - before) < 1e-6:
            o.Reversed = not o.Reversed
            self.doc.recompute()
        self._check(o)
        if abs(o.Shape.Volume - before) < 1e-6:
            raise Unsupported("it removes nothing from the part")
        self.made.setdefault(f.id, []).append((body, o))
        return o

    def _hole_head(self, o, bore):
        h = bore.get("head") or {}
        k = h.get("kind")
        v = h.get("value") or h
        if k in (None, "plain"):
            o.HoleCutType = "None"
            return
        if k in ("counterbore", "spotface"):
            o.HoleCutType = "Counterbore"
        elif k == "countersink":
            o.HoleCutType = "Countersink"
        elif k == "counterdrill":
            o.HoleCutType = "Counterdrill"
        else:
            raise Unsupported("hole head '%s'" % k)
        o.HoleCutCustomValues = True
        if v.get("diameter"):
            self.bind(o, "HoleCutDiameter", v["diameter"])
        if v.get("depth"):
            self.bind(o, "HoleCutDepth", v["depth"])
        if v.get("angle") and k != "counterbore":
            self.bind(o, "HoleCutCountersinkAngle", v["angle"], unit="angle")

    def _drilled(self, live, world, z):
        for b in live:
            for f in b.shape.Faces:
                if isinstance(f.Surface, Part.Plane) and (z is None or f.Surface.Axis.cross(z).Length < 1e-6) \
                        and all(abs((p - f.Surface.Position).dot(f.Surface.Axis)) < 1e-4 for p in world) \
                        and any(distance(f, p) < 1e-4 for p in world):
                    return b, f
        return live[0], None

    def _point_sketch(self, f, body, n, world):
        o = self.doc.addObject("Sketcher::SketchObject", "Sketch")
        o.Label = f.label + " positions"
        pl = App.Placement(world[0], App.Rotation(V(0, 0, 1), n))
        o.Placement = pl
        inv = pl.inverse()
        for p in world:
            q = inv.multVec(p)
            o.addGeometry(Part.Point(V(q.x, q.y, 0)), False)
        body.obj.addObject(o)
        self._attach(o, body, pl)
        o.Visibility = False
        return o

    # ====================================================================== patterns
    def _do_pattern(self, f):
        v = f.value
        seeds, lay = v["seeds"], v["layout"]
        if v.get("instances", {}).get("kind") == "members":
            raise Unsupported("a pattern stored as separate features")
        jobs = []
        if seeds["kind"] == "features":
            ps = picks(seeds["features"])
            if ps is None:
                g = self._seed(f, lay)
                ps = [{"target": {"kind": "feature_result", "value": g.id}}]
                self.notes.append("the decoder did not read what it repeats: '%s' fits the original solid" % g.label)
            by = {}
            for p in ps:
                t = p["target"]
                made = self.made.get(t.get("value")) if t["kind"] in ("feature", "feature_result") else None
                if not made:
                    raise Unsupported("a feature it repeats was not rebuilt")
                for b, o in made:
                    if not b.active:
                        raise Unsupported("a feature it repeats is in a body that was merged into another")
                    by.setdefault(b.obj.Name, (b, []))[1].append(o)
            jobs = list(by.values())
        elif seeds["kind"] == "bodies":
            ps = picks(seeds["bodies"])
            live = self._live(f.component)
            known = self._picked_bodies(seeds["bodies"]) if self.step else []
            if known:
                jobs = [(b, None) for b in known]
            elif len(live) == 1:
                jobs = [(live[0], None)]
            else:
                ids = {r["value"] for p in ps or [] for r in p.get("resolved") or []}
                if not ids or len(ids) > len(live):
                    raise Unsupported("the bodies it repeats could not be told apart")
                for i in ids:
                    best = max(live, key=lambda b: self._likeness(b, i))
                    if self._likeness(best, i) == 0:
                        raise Unsupported("the bodies it repeats could not be told apart")
                    jobs.append((best, None))
        else:
            raise Unsupported("a pattern of %s" % seeds["kind"])
        if not jobs:
            raise Unsupported("nothing to repeat")
        out = []
        for b, originals in jobs:
            fn = {"linear": self._linear, "circular": self._circular, "mirror": self._mirror}.get(lay["kind"])
            if fn is None:
                raise Unsupported("a %s pattern" % lay["kind"])
            out += fn(f, b, originals, lay.get("value", lay), v)
        return out

    def _seed(self, f, lay):
        """The nearest earlier feature whose faces recur where this pattern puts copies.
        The stored sense of each direction is tried first, then the other."""
        v = lay.get("value", lay)
        runs = []  # (which run, [copies for each sense]); a copy is (what it does to a point, to a direction)
        if lay["kind"] == "mirror":
            r = (v.get("plane") or {}).get("resolved")
            if r:
                n, p = vec(r["normal"]), vec(r["origin"])
                runs = [(None, [[(lambda q: q - n * (2 * (q - p).dot(n)), lambda d: d - n * (2 * d.dot(n)))]])]
        elif lay["kind"] == "linear":
            for key in ("first", "second"):
                r = v.get(key)
                d = ((r or {}).get("direction") or {}).get("resolved")
                try:
                    count, dist, mode, _ = self._run((r or {}).get("run") or {})
                except Unsupported:
                    continue
                n, step = self.model.dim_value(count), self.model.dim_value(dist)
                if d and n and step and n > 1:
                    step = step / (n - 1) if mode == "Extent" else step
                    runs.append((key, [[((lambda q, t=vec(d) * (step * i * sign): q + t), lambda q: q)
                                        for i in range(1, int(n))] for sign in (1, -1)]))
        i = self.model.order.index(f)
        for g in reversed(self.model.order[:i]):
            if not runs or g.op not in ("hole", "extrude", "revolve") or g.id not in self.made:
                continue
            senses = [next((k for k, moves in enumerate(ways) if infer.repeats(self.model, g, moves, self.step.after if self.step else None)), None) for _, ways in runs]
            if None not in senses:
                for (key, _), k in zip(runs, senses):
                    if k:
                        self.backwards.add((f.id, key))
                        self.notes.append("its %s direction runs against the stored one" % key)
                return g
        near = [g for g in reversed(self.model.order[:i]) if g.op in ("hole", "extrude", "revolve") and g.id in self.made][:5]
        if self.step is not None and near:
            return near[self.option(f, "seed", len(near))]
        raise Unsupported("the features it repeats were not read by the decoder")

    def _transformed(self, b, type_, f, originals, suffix=""):
        o = self._add(b, "PartDesign::" + type_, f, suffix)
        if originals is None:
            o.TransformMode = "Whole shape"
        else:
            o.TransformMode = "Features"
            o.Originals = originals
        return o

    def _run(self, run, angular=False):
        """(count dim, distance dim, 'Spacing' or 'Extent', sides kind) of a pattern run."""
        sp = run.get("spacing") or {}
        v = sp.get("value", sp)
        if run.get("increments") or run.get("seed"):
            raise Unsupported("a pattern with varying dimensions")
        k = sp.get("kind")
        if k == "pitch":
            return v.get("count"), v.get("pitch"), "Spacing", run.get("sides")
        if k == "span":
            return v.get("count"), v.get("span"), "Extent", run.get("sides")
        if k == "fit" and angular:
            return v.get("count"), None, "Fit", run.get("sides")
        raise Unsupported("its spacing was not read by the decoder")

    def _linear(self, f, b, originals, lay, v):
        runs = []
        for key in ("first", "second"):
            r = lay.get(key)
            if not r:
                continue
            try:
                count, dist, mode, sides = self._run(r["run"])
            except Unsupported:
                if key == "second":
                    continue
                raise
            if key == "second" and runs and not r["direction"].get("resolved"):
                n2 = self.model.dim_value(count)
                if n2 and n2 > 1 and self.model.dim_value(dist) and not f.id.startswith("sldprt:"):
                    raise Unsupported("its second direction was not read by the decoder")
                continue  # SolidWorks keeps default numbers for a second direction that is off
            n = self.model.dim_value(count)
            if n is None or n <= 1 or not self.model.dim_value(dist):
                continue  # a run of one, or of no length
            runs.append((r["direction"], count, dist, mode, sides, (f.id, key) in self.backwards))
        if not runs:
            raise Unsupported("it repeats nothing")
        sym = [kind(r[4]) == "symmetric" for r in runs]
        for s in [r[4] for r in runs]:
            if kind(s) not in (None, "one", "symmetric"):
                raise Unsupported("a pattern with sides '%s'" % kind(s))
        out = []
        counts = [int(self.model.dim_value(r[1])) for r in runs]
        if not any(sym):
            o = self._transformed(b, "LinearPattern", f, originals)
            for i, (d, count, dist, mode, _, against) in enumerate(runs):
                self._run_into(o, "2" if i else "", b, d, count, dist, mode, against)
            self._skip_instances(o, v, counts)
            out.append(self._check(o))
        else:
            # FreeCAD has no symmetric run: one pattern for each way or quadrant.
            if originals is None:
                raise Unsupported("a symmetric pattern of a body")
            splits = [self._split(r, n, s) for r, n, s in zip(runs, counts, sym)]
            left_out = self._left_out(v)
            for combo in [(x,) for x in splits[0]] if len(splits) == 1 else [(x, y) for x in splits[0] for y in splits[1]]:
                if all(n == 0 for _, n, _ in combo):
                    continue
                tag = "".join("+" if sign > 0 else "-" for sign, _, _ in combo)
                o = self._transformed(b, "LinearPattern", f, originals, " (%s)" % tag)
                for i, ((sign, n, pitch), r) in enumerate(zip(combo, runs)):
                    suffix = "2" if i else ""
                    ref, have, want = self._axis(r[0], b, need_point=False)
                    setattr(o, "Direction" + suffix, ref)
                    setattr(o, "Mode" + suffix, "Spacing")
                    setattr(o, "Reversed" + suffix, have.dot(want) * sign * pitch < 0)
                    setattr(o, "Occurrences" + suffix, n + 1)
                    self._even(o, suffix)
                    if r[3] == "Spacing":
                        self.bind(o, "Offset" + suffix, r[2], 1 if pitch > 0 else -1)
                    else:
                        setattr(o, "Offset" + suffix, abs(pitch))
                idx = []
                for c in left_out:
                    at = [c[i] * combo[i][0] for i in range(len(combo))]
                    if all(0 <= x <= combo[i][1] for i, x in enumerate(at)):
                        idx.append(tuple(at))
                self._leave_out(o, idx)
                out.append(self._check(o))
            self.notes.append("symmetric in the source: here %d patterns, whose counts are separate numbers" % len(out))
        self.made.setdefault(f.id, []).extend((b, o) for o in out)
        return out

    def _split(self, run, n, symmetric):
        """[(sign, copies beyond the seed, pitch)] for each way of a run."""
        _, _, dist, mode, sides = run[:5]
        pitch = self.model.dim_value(dist)
        if pitch is None:
            raise Unsupported("its spacing was not read by the decoder")
        if not symmetric:
            return [(1, n - 1, pitch / (n - 1) if mode == "Extent" else pitch)]
        sv = sides.get("value", sides)
        c = sv.get("count")
        if c is None:
            raise Unsupported("it is not known how its count splits")
        up = n - 1 if c == "per_side" else n - 1 - (n - 1) // 2
        down = n - 1 if c == "per_side" else (n - 1) // 2
        if mode == "Extent":
            e = sv.get("extent")
            if e is None:
                raise Unsupported("it is not known how its length splits")
            pitch = pitch * (2 if e == "per_side" else 1) / (up + down)
        return [(1, up, pitch)] + ([(-1, down, pitch)] if down else [])

    def _run_into(self, o, n, b, d, count, dist, mode, against=False):
        ref, have, want = self._axis(d, b, need_point=False)
        setattr(o, "Direction" + n, ref)
        setattr(o, "Mode" + n, mode)
        prop = ("Offset" if mode == "Spacing" else "Length") + n
        val, _ = self.dim(dist)
        s = -1 if val < 0 else 1
        setattr(o, "Reversed" + n, (have.dot(want) * s < 0) != against)
        self.bind(o, prop, dist, s)
        self._count(o, "Occurrences" + n, count)

    def _count(self, o, prop, count, plus=0):
        v, text = self.dim(count)
        setattr(o, prop, int(v) + plus)
        if prop.startswith("Occurrences"):
            self._even(o, prop[len("Occurrences"):])
        if text:
            o.setExpression(prop, text + (" + %d" % plus if plus else ""))

    def _left_out(self, v):
        """Grid positions of the instances the source leaves out."""
        out = []
        for c in v.get("instances", {}).get("value") or []:
            if kind(c.get("change")) not in ("skipped", None) and c.get("change") != "skipped":
                raise Unsupported("a pattern whose instances vary")
            out.append(c["index"])
        return out

    def _skip_instances(self, o, v, counts):
        self._leave_out(o, [tuple(i) if len(counts) > 1 else (sum(i),) for i in self._left_out(v)])

    @staticmethod
    def _leave_out(o, positions):
        if not positions:
            return
        if hasattr(o, "SuppressedPositions"):
            o.SuppressedPositions = [(p + (0,))[:2] for p in positions]
        elif all(len(p) == 1 for p in positions):
            o.SuppressedIndices = sorted(p[0] for p in positions)
        else:
            raise Unsupported("left-out instances of a grid: this needs a newer FreeCAD")

    @staticmethod
    def _even(o, suffix=""):
        """Every gap takes the common spacing. FreeCAD leaves a stale 0 in the second list."""
        n = getattr(o, "Occurrences" + suffix)
        if hasattr(o, "Spacings" + suffix):
            setattr(o, "Spacings" + suffix, [-1.0] * (n - 1))

    def _circular(self, f, b, originals, lay, v):
        sp = lay["angular"].get("spacing") or {}
        own = v.get("native_options") or {}
        if sp.get("kind") == "native" and sp.get("value") == "sldprt:circular_angle" and self.step is not None:
            pick = lambda k: next((o["value"] for o in own.values() if o.get("kind") == k), None)
            count, ang, sides = pick("integer"), pick("angle"), None
            mode = ("Spacing", "Extent", "Fit")[self.option(f, "angle", 3)]
            if count is None or ang is None:
                raise Unsupported("its spacing was not read by the decoder")
        else:
            count, ang, mode, sides = self._run(lay["angular"], True)
        if lay.get("radial"):
            raise Unsupported("a circular pattern with rings")
        if kind(lay.get("orientation")) == "fixed":
            raise Unsupported("a circular pattern that keeps its orientation")
        if kind(sides) not in (None, "one"):
            return self._symmetric_circular(f, b, originals, lay, count, ang, mode, sides, v)
        try:
            ref, have, want = self._axis(lay["axis"], b)
        except Unsupported:
            ref, have, want = self._guess_axis(f, b)
        o = self._transformed(b, "PolarPattern", f, originals)
        o.Axis = ref
        back = have.dot(want) < 0
        n = self.model.dim_value(count)
        if n is None:
            raise Unsupported("its count was not read by the decoder")
        n = int(n)
        if mode == "Fit":
            o.Mode, o.Angle = "Extent", 360
        else:
            val, _ = self.dim(ang, angle=True)
            s = -1 if val < 0 else 1
            back = back != (s < 0)
            o.Mode = mode
            if mode == "Extent" and abs(abs(val) - 360) < 1e-9:
                self.notes.append("a full turn from the first to the last instance overlaps them")
            self.bind(o, "Offset" if mode == "Spacing" else "Angle", ang, s, "angle")
        o.Reversed = back
        self._count(o, "Occurrences", count)
        self._skip_instances(o, v, [n])
        self.made.setdefault(f.id, []).append((b, self._check(o)))
        return [o]

    def _guess_plane(self, f, b):
        """Try the planes a mirror usually uses: the result shows which it was."""
        if self.step is None:
            raise Unsupported("its plane was not read by the decoder")
        known = [self._origin(b, p) for p in ("yz_plane", "xz_plane", "xy_plane")]
        for g in self.model.order[:self.model.order.index(f)][::-1]:
            if g.op == "datum" and g.value["element"]["kind"] == "plane" and len(known) < 7:
                d = self._datum(g.id, b)
                if d is not None and d not in known:
                    known.append(d)
        self.notes.append("its plane was not read by the decoder: one was found that gives the original shape")
        return known[self.option(f, "plane", len(known))]

    def _guess_axis(self, f, b):
        """The same for the axis of a circular pattern: the origin's, or that of a round face."""
        if self.step is None:
            raise Unsupported("its axis or direction was not read by the decoder")
        known = [((self._origin(b, a), [""]), V(*d), V(*d)) for a, d in (("z_axis", (0, 0, 1)), ("y_axis", (0, 1, 0)), ("x_axis", (1, 0, 0)))]
        seen = []
        for x in sorted((x for x in b.shape.Faces if isinstance(x.Surface, Part.Cylinder)), key=lambda x: -x.Surface.Radius):
            c, a = x.Surface.Center, x.Surface.Axis
            if len(seen) < 4 and not any(a.cross(q).Length < 1e-6 and (c - p).cross(q).Length < 1e-5 for p, q in seen):
                seen.append((c, a))
        n = self.option(f, "axis", len(known) + len(seen))
        self.notes.append("its axis was not read by the decoder: one was found that gives the original shape")
        if n < len(known):
            return known[n]
        c, a = seen[n - len(known)]
        return (self._axis_object(b, c, a), [""]), a, a

    def _symmetric_circular(self, f, b, originals, lay, count, ang, mode, sides, v):
        if kind(sides) != "symmetric" or originals is None or self._left_out(v):
            raise Unsupported("a symmetric circular pattern of a body, or with left-out instances")
        sv = dict(sides.get("value", sides))
        for k in ("count",) + (("extent",) if mode == "Extent" else ()):
            sv[k] = sv.get(k) or self.choose(f, "whether its %s is per side or in total" % ("count" if k == "count" else "angle"), ["total", "per_side"])
        n = int(self.model.dim_value(count))
        out = []
        for sign, more, pitch in self._split((None, count, ang, mode, {"kind": "symmetric", "value": sv}), n, True):
            o = self._transformed(b, "PolarPattern", f, originals, " (%s)" % ("+" if sign > 0 else "-"))
            ref, have, want = self._axis(lay["axis"], b)
            o.Axis, o.Mode = ref, "Spacing"
            o.Reversed = have.dot(want) * sign * pitch < 0
            o.Occurrences = more + 1
            self._even(o)
            o.Offset = abs(pitch) * DEG
            out.append(self._check(o))
        self.notes.append("symmetric in the source: here %d patterns, whose counts and angles are separate numbers" % len(out))
        self.made.setdefault(f.id, []).extend((b, o) for o in out)
        return out

    def _mirror(self, f, b, originals, lay, v):
        try:
            plane = self._plane(lay["plane"], b)
        except Unsupported:
            plane = self._guess_plane(f, b)
        o = self._transformed(b, "Mirrored", f, originals)
        o.MirrorPlane = (plane, [""])
        self.made.setdefault(f.id, []).append((b, self._check(o)))
        return [o]

    # ====================================================================== bodies
    def _do_combine(self, f):
        v = f.value
        op = kind(v.get("op")) or v.get("op")
        types = {"join": "Fuse", "cut": "Cut", "intersect": "Common"}
        if op not in types:
            raise Unsupported("boolean '%s'" % op)
        live = self._live(None) if not f.component else self._live(f.component)
        live = [b for b in self.bodies if b.active] if len(live) < 2 else live
        tp, tl = picks(v.get("target")), picks(v.get("tools"))
        if self.step is not None:
            seen = self._combine_seen(f, v, types[op])
            if seen:
                return seen
        if not tl:
            raise Unsupported("its bodies were not read by the decoder")
        if len(live) < 2:
            raise Unsupported("it needs two bodies, and the rebuilt model has %d" % len(live))
        if len({b.component for b in live}) > 1 and self.model.occurrences:
            raise Unsupported("it combines bodies of several components")
        ids = [r["value"] for p in tp or [] for r in p.get("resolved") or [] if r["kind"] == "body"]
        if len(live) == len(tl) + 1 and op == "join":
            target = max(live, key=lambda b: max([self._likeness(b, i) for i in ids] or [0])) if ids else live[0]
        elif ids:
            target = max(live, key=lambda b: max(self._likeness(b, i) for i in ids))
        else:
            raise Unsupported("its target body could not be told apart")
        rest = [b for b in live if b is not target]
        if len(rest) > len(tl):
            tids = [r["value"] for p in tl for r in p.get("resolved") or [] if r["kind"] == "body"]
            if tids:
                rest = sorted(rest, key=lambda b: -max(self._likeness(b, i) for i in tids))[:len(tl)]
            else:
                touching = [b for b in rest if b.shape.distToShape(target.shape)[0] < 1e-5]
                if len(touching) != len(tl):
                    raise Unsupported("its tool bodies could not be told apart")
                rest = touching
        kept = kind(v.get("tools_after")) or v.get("tools_after")
        return self._boolean(f, target, rest, types[op], lambda b: kept != "kept")

    def _combine_seen(self, f, v, type_):
        """The bodies of a boolean, from its picks and from which bodies it used up."""
        step = self.step
        target = self._picked_bodies(v.get("target")) or [b for b in (self._of(i) for i in step.changed) if b is not None]
        used = [b for b in (self._of(i) for i in step.gone) if b is not None]
        tools = [b for b in self._picked_bodies(v.get("tools")) + used if b not in target[:1]]
        tools = list(dict.fromkeys(tools))
        if not target or not tools:
            return None
        if len({b.component for b in target[:1] + tools}) > 1 and self.model.occurrences:
            raise Unsupported("it combines bodies of several components")
        return self._boolean(f, target[0], tools, type_, lambda b: b in used)

    def _boolean(self, f, target, sources, type_, consumed):
        tools = []
        for b in sources:
            if consumed(b):
                b.active = False
                tools.append(b.obj)
            else:  # the original stays a body: work on a linked copy
                c = self.doc.addObject("PartDesign::Body", "Tool")
                c.Label = b.obj.Label + " (tool copy)"
                if hasattr(c, "AllowCompound"):
                    c.AllowCompound = True
                c.BaseFeature = b.obj
                self.doc.recompute()
                tools.append(c)
        o = self._add(target, "PartDesign::Boolean", f)
        o.Type = type_
        o.setObjects(tools)
        self.made.setdefault(f.id, []).append((target, o))
        return [self._check(o)]

    def _do_delete_bodies(self, f):
        v = f.value
        if self.step is not None:
            for i in self.step.gone:
                b = self._of(i)
                if b is not None and not (b.ids - set(self.step.gone)):
                    b.active = False
                    b.obj.Label += " (deleted by %s)" % f.label
            return "ignored"
        ps = picks(v.get("bodies"))
        live = self._live(f.component)
        if not ps or v.get("retain") == "keep_selected":
            raise Unsupported("the bodies it deletes were not read by the decoder")
        doomed = []
        for p in ps:
            w = ((p.get("target") or {}).get("value") or {}).get("within") or {}
            group = [b for b in live if b.source == w.get("value") and b not in doomed] or [b for b in live if b not in doomed]
            if not group:
                raise Unsupported("a body it deletes was not rebuilt")
            if len(group) > 1:
                # The deleted one is the one that resembles no body of the finished model.
                likes = sorted((max([self._likeness(b, x["id"]) for x in self.model.bodies] or [0]), i) for i, b in enumerate(group))
                if likes[1][0] - likes[0][0] < 0.05:
                    raise Unsupported("the bodies it deletes could not be told apart")
                group = [group[likes[0][1]]]
            doomed += group
        for b in doomed:
            b.active = False
            b.obj.Label += " (deleted by %s)" % f.label
        return "ignored"

    def _do_primitive(self, f):
        v = f.value
        s = v["shape"]
        fr = (v.get("placement") or {}).get("resolved")
        if not fr:
            raise Unsupported("its position was not decoded")
        pl = frame_placement(fr)
        sv = s.get("value") or {}
        if s["kind"] == "box":
            dims = [self.dim(x)[0] for x in sv["size"]]
            tool = Part.makeBox(*dims)
            set_ = [("Length", sv["size"][0], 1), ("Width", sv["size"][1], 1), ("Height", sv["size"][2], 1)]
        elif s["kind"] == "cylinder":
            r, k = sv["radius"], (0.5 if sv["radius"]["kind"] == "diameter" else 1)
            tool = Part.makeCylinder(self.dim(r["value"], k)[0], abs(self.dim(sv["height"])[0]))
            set_ = [("Radius", r["value"], k), ("Height", sv["height"], 1)]
        elif s["kind"] == "sphere":
            r, k = sv["radius"], (0.5 if sv["radius"]["kind"] == "diameter" else 1)
            tool = Part.makeSphere(self.dim(r["value"], k)[0])
            set_ = [("Radius", r["value"], k)]
        else:
            raise Unsupported("a %s primitive" % s["kind"])
        if any(self.dim(d, k)[0] <= 0 for _, d, k in set_):
            raise Unsupported("a primitive with a negative size")
        tool.Placement = pl
        name = s["kind"].capitalize()

        def configure(o, body, _):
            for prop, d, k in set_:
                self.bind(o, prop, d, k)
            self._attach(o, body, pl)

        return self._apply(f, (v.get("output") or {}).get("boolean"), tool, "Additive" + name, "Subtractive" + name, configure)

    def _do_transform_bodies(self, f):
        """A moved body continues as a new one that starts from the old, placed elsewhere."""
        v = f.value
        mode = v.get("mode")
        if (kind(mode) or mode) not in ("move",):
            raise Unsupported("a copy, or a move the decoder did not read")
        m = None
        for s in v["transformation"].get("steps") or []:
            if s["kind"] != "fixed" or m is not None:
                raise Unsupported("a move by '%s'" % s["kind"])
            m = s["value"]
        pl = m and _rigid(m)
        if pl is None:
            raise Unsupported("a move that is not rigid")
        moved = self._picked_bodies(v["bodies"])
        if not moved and self.step is not None:
            moved = [b for b in (self._of(i) for i in self.step.changed) if b is not None]
        if not moved:
            raise Unsupported("the bodies it moves could not be told apart")
        out = []
        for old in dict.fromkeys(moved):
            name = old.obj.Label
            c = self.doc.addObject("Part::Compound", "Move")
            c.Label = f.label
            c.Links = [old.obj]
            c.Placement = pl
            c.Visibility = False
            self._check(c)
            b = self._continue(f, old, c, name)
            b.ids, b.missing, b.sound = set(old.ids), list(old.missing), old.sound
            if old.error is not NO_ERROR:  # what it lacks moves with it
                dv, da, dm = old.error
                b.error = (dv, da, tuple(pl.Rotation.multVec(V(*dm)) + pl.Base * dv))
            old.obj.Label = "%s before %s" % (name, f.label)
            out.append(c)
        return out

    # ====================================================================== loft, sweep
    def _do_loft(self, f):
        v = f.value
        sheet = (kind((v.get("output") or {}).get("body")) or "solid") != "solid"
        if v.get("guides") or v.get("cross"):
            raise Unsupported("a loft with guide rails")
        profs = []
        for s in v["sections"]:
            form = s["form"]
            if form["kind"] != "profile":
                raise Unsupported("a loft to a %s" % form["kind"])
            profs.append(self._profile(form))
        if len(profs) < 2 or any(p.sid is None for p in profs):
            raise Unsupported("a loft between model faces")
        if sheet:
            o, _ = self._surface(f, "Part::Loft", None)
            o.Sections = [self.sketches[p.sid].obj for p in profs]
            o.Solid = False
            try:
                return [self._check(o)]
            except Exception:
                self.surfaces.remove(o)
                raise

        def configure(o, body, _):
            self._use(o, profs[0], body)
            o.Sections = [self._section(p, body) for p in profs[1:]]
            o.Ruled = False

        tool = Part.Compound([x for p in profs for x in p.faces])
        return self._apply(f, v["output"].get("boolean"), tool, "AdditiveLoft", "SubtractiveLoft", configure)

    def _section(self, prof, body):
        rec = self._adopt(prof.sid, body)
        if self.home[prof.sid] is body:
            return (rec.obj, prof.subs)
        return (self._binder(body, rec.obj, prof.subs), [""])

    def _do_sweep(self, f):
        v = f.value
        if (kind((v.get("output") or {}).get("body")) or "solid") != "solid":
            raise Unsupported("a surface or thin sweep")
        if v["section"]["kind"] != "profile" or v.get("guides") or (v.get("controls") or {}).get("twist") \
                or (v.get("controls") or {}).get("scaling"):
            raise Unsupported("a pipe, or a sweep with guides, twist or scaling")
        for side in ("along", "against"):
            e = (v.get("extent") or {}).get(side)
            if e is not None and abs((self.model.dim_value(e) or 0) - (1 if side == "along" else 0)) > 1e-9:
                raise Unsupported("a sweep along part of its path")
        prof = self._profile(v["section"])
        path = self._profile(v["path"], curves=True)
        if prof.sid is None or path.sid is None:
            raise Unsupported("a sweep along model edges")

        def configure(o, body, _):
            self._use(o, prof, body)
            o.Spine = self._section(path, body)
            o.Mode = "Standard"
            o.Transition = "Right corner"

        tool = Part.Compound(prof.faces + [w for w in path.wires])
        return self._apply(f, v["output"].get("boolean"), tool, "AdditivePipe", "SubtractivePipe", configure)

    # ====================================================================== stored geometry
    def _do_stored(self, f):
        """Geometry that has no history in the source either (an import, a direct edit)."""
        ids = [b["id"] for b in self.model.bodies]
        out = []
        for bid in f.value.get("bodies") or []:
            if bid not in ids or len(self.stored) != len(ids):
                raise Unsupported("its stored body is not part of the final model")
            base = self.doc.addObject("Part::Feature", "Imported")
            base.Label = f.label
            base.Shape = self.stored[ids.index(bid)]
            b = self._new_body(f)
            b.obj.BaseFeature = base
            self.doc.recompute()
            base.Visibility = False
            out.append(base)
        if not out:
            raise Unsupported("no stored body")
        return out

    # ====================================================================== product structure
    def _components(self):
        """Components become Parts, nested as in the source; further copies are Links."""
        m = self.model
        if not m.occurrences or not any(b.component for b in self.bodies):
            return
        prototypes = {o.get("prototype") for o in m.occurrences.values()}
        for root in [d for i, d in m.definitions.items() if i not in prototypes]:
            self._place(root, None, set())

    def _place(self, definition, parent, above):
        m = self.model
        for oid in definition.get("occurrences") or []:
            o = m.occurrences.get(oid)
            d = o and m.definitions.get(o.get("prototype"))
            if not d or d["id"] in above:
                continue
            pl = _rigid(o["transform"]) if o.get("transform") else App.Placement()
            if pl is None:
                continue  # a mirrored copy: FreeCAD's placements cannot mirror
            p = self.parts.get(d["id"])
            if p is None:
                p = self.doc.addObject("App::Part", "Component")
                p.Label = d.get("source_name") or d.get("name") or "Component"
                self.parts[d["id"]] = p
                for b in self.bodies:
                    if b.component == d["id"]:
                        p.addObject(b.obj)
                self._place(d, p, above | {d["id"]})
            else:
                first = p
                p = self.doc.addObject("App::Link", "Copy")
                p.setLink(first)
                p.Label = first.Label + " (copy)"
            p.Placement = pl
            if parent is not None:
                parent.addObject(p)
