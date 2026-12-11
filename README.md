# cad2freecad

Migrate Fusion 360 (`.f3d`) and SolidWorks (`.sldprt`) parts to FreeCAD **with their design
history**: live sketches, parameters and PartDesign features, not a dead STEP solid.

It reads the native files directly. You need neither Fusion nor SolidWorks.

```
part.f3d / part.sldprt
   │  cadmpeg (open source) decodes the history, and the exact solid after each step
   ▼
each feature is rebuilt in FreeCAD ── and compared with the solid after that step
   ▼
part.FCStd + a report of what is live, what is fixed, and what was left out
```

**Status: alpha.** The shape of a part is usually kept. Its history is kept in part: on average, about a third of the
features of a file can still be edited with effect. See [the results](#results), which are for files that the tool was
not developed with.

## What the result can be

| Result | Meaning |
|---|---|
| `verified` | Every feature is live, and every solid matches. |
| `verified-with-gaps` | The same, but something that does not shape the part was not rebuilt. |
| `matches-with-fixed-steps` | Every solid matches. Some steps are a fixed cut or join on the live body: they cannot be edited, and stay where they are when you edit other features. |
| `exact-and-editable-apart` | The visible body has the exact shape, but is fixed. A hidden twin, marked *(editable)*, has the live history without the few features that the report names. |
| `no-history` | The exact solids. The file has no history, or none that could be rebuilt. |
| `unverified` | The original shape of some bodies could not be read, so they were not checked. |
| `differs` | The shape is **not** the original. Use it as a starting point only. |

Read the `.report.md` beside each result. It lists every feature with what became of it, and why.

## Install

You need [FreeCAD](https://www.freecad.org) 26.3 or later, and Python 3.9 or later. Then, in a copy of this
repository:

```sh
pip install .
cad2freecad --setup
```

`--setup` downloads [cadmpeg](https://github.com/cadmpeg/cadmpeg), the program that reads the files (40 to 90 MB,
checked by its SHA-256), and adds this tool to FreeCAD's *File → Open*. It also says if FreeCAD cannot be
found: then set `FREECADCMD` to the full path of `freecadcmd`, or of FreeCAD's AppImage.

Without `pip`: copy this folder into FreeCAD's `Mod` folder and restart FreeCAD. It asks to download cadmpeg when
you first open a file.

Tested on macOS (Apple silicon) and Linux (Debian 13, ARM). **Windows is prepared but not tested yet.**

## Use

In FreeCAD: *File → Open*, and choose an `.f3d` or `.sldprt` file. On the command line:

```sh
cad2freecad bracket.f3d flange.SLDPRT -o migrated/
cad2freecad my_projects/ -o migrated/ -j 4     # a whole folder, four files at a time
cad2freecad my_projects/ -o migrated/ --strict # exit code 1 unless everything is verified
```

Each file gives `name.ext.FCStd`, `name.ext.report.md` and `name.ext.report.json`. Sources are never changed.
Large designs can take many minutes: `--timeout` sets the limit for each file (default: 30 minutes).

To get `.f3d` files out of Fusion: *File → Export*, type *Fusion Archive*.

## What is migrated

| | Fusion 360 | SolidWorks |
|---|---|---|
| Sketch curves and relations | yes | shapes yes, about half of the relations |
| Sketch dimensions | yes, by name | by name where the decoder links them, or where their value fits one place only |
| User parameters and formulas | yes (the `Parameters` object) | some; little tested |
| Extrude, revolve, hole, fillet, chamfer | yes | yes |
| Linear, circular and mirror patterns | yes | yes |
| Combine, split by plane, move, primitives, loft, sweep | basic forms | basic forms |
| Components | nested, placed, with links for copies | parts only, no `.sldasm` |

Sketches come out fully constrained where possible. Where the source leaves a sketch free, or its relations cannot be
read, plain dimensions are added at their present values, so that an edit moves only what it means.

**Not migrated as live features:** joints and mates, drawings, draft (in practice), variable fillets, ribs, sheet
metal, forms, face edits, embossing, modelled threads, appearances, other SolidWorks configurations. Their effect on
the shape is kept as fixed geometry.

**Not tested:** `.f3z` packages, and how the files look in FreeCAD's window (all tests run FreeCAD without one).

## Results

Two things can be lost in a migration, and they are measured separately, because a tool can keep one and lose the
other:

- **Geometry:** does the part have its original shape? Fixed geometry counts here.
- **Editable history:** can you change a feature, and does the finished part follow? For this, a number was really
  changed on sampled features of each result, and the model recomputed.

|  | Fusion 360 | SolidWorks |
|---|---|---|
| Files measured | 46, from 16 repositories | 45, from 11 repositories |
| **Geometry** |  |  |
| Files whose every body has the original shape | 40 of 46 (87 %) | 31 of 45 (69 %) |
| Files that could not be checked: the original is not readable as closed solids | 0 | 14 |
| Files with a wrong, missing or extra body | 6 | 0 |
| The same files with version 0.1: original shape | 5 of 46 (11 %) | 10 of 45 (22 %) |
| **Editable history** |  |  |
| Files that have one | 35 | 45 |
| Features that are live | 514 of 774 (66 %) | 130 of 437 (30 %) |
| Features kept as a fixed patch | 101 | 50 |
| Files with every feature live | 2 of 35 (6 %) | 10 of 45 (22 %) |
| Average share of live features in a file | 56 % | 45 % |
| Dimensions that are editable | 1172 of 1753 (67 %) | 221 of 1075 (21 %) |
| Edits of live features that reach the finished part | 110 of 186 (59 %), 27 ignored, 49 broke | 62 of 106 (58 %), 32 ignored, 12 broke |
| Edits of sketch dimensions that do | 26 of 71 (37 %), 18 ignored, 27 broke | 7 of 55 (13 %), 32 ignored, 16 broke |
| Edits of user parameters that do | 11 of 53 (21 %), 36 ignored, 6 broke | 0 of 11 (0 %), 11 ignored, 0 broke |
| **Average share of a file's features that can be edited with effect** | **35 %** | **32 %** |

**What this means**

- **Geometry is the strong side, and not perfect.** Most files come out with every body in its original shape. The report
  says so for each body, or says that it does not match or could not be checked. Look at it before you use a part.
- **Editing is the weak side.** On average about a third of the features of a file can be edited with effect. The average
  hides a wide spread: a simple part is often fully live, and a complex one mostly fixed.
- A high number in the first part says nothing about the second. A STEP export would score well on geometry, and zero on
  editing.

**What the numbers do not show**

- **The run was not finished.** 46 of the 82 Fusion and 45 of the 104 SolidWorks files in the held-out half were measured when it was stopped. They were taken in the order of the list, not by result, but files that were still being worked on are missing, and those tend to be the large ones. The numbers for the whole half may be lower.
- The development half of the files, which was looked at while the tool was improved, gave similar shares (35 % for
  Fusion and 47 % for SolidWorks files, with a slightly earlier version).
- Only files that search finds in public repositories were used. Yours may differ.

How to repeat this, and the exact definitions: [benchmark/](benchmark/README.md).

### What made the difference

Version 0.1 read the same files with the same decoder, and gave the original shape for few of them. The comparison
flatters the new version somewhat: it counts fixed geometry, which 0.1 did not use, also for files that have no history.
These changes mattered most, in this order:

1. **Checking every step.** Both formats record the exact solid after most features. Each rebuilt feature is compared with
   it at once, so that an error is found where it happens and does not spoil what follows.
2. **Asking the solid, where a record cannot be read.** Which regions of a sketch were extruded, which edges were
   rounded, where a SolidWorks sketch lies, which feature a pattern repeats: the material that a step moved tells. The
   decoder often links a SolidWorks feature to a stale copy of its sketch, and this finds the right one.
3. **Leaving a feature out, instead of fixing the whole body.** The first version of the step check replaced a body by a
   fixed one when a single fillet failed. The shape was then perfect, and every edit before it without effect.
4. **Sketches that hold their shape.** Sketches came out partly free, and drifted when edited.

### What fails most often

| What | Why |
|---|---|
| Fillets and chamfers on complex edges | FreeCAD's geometry kernel (OpenCASCADE) fails, or gives another shape |
| Features with no PartDesign counterpart: emboss, face offset, variable and full-round fillets, ribs, threads along a helix, draft with several faces | not translated; their effect is kept as fixed geometry |
| Sketch relations and dimensions in SolidWorks files | the decoder cannot link most of them to their curves |
| Edits that break a fillet or a pad further down | FreeCAD loses track of an edge or a sketch region when the shape before it changes |
| Very large designs | time: the rest is then taken over as finished bodies |

## What it is built on

| Project | Role |
|---|---|
| [cadmpeg](https://github.com/cadmpeg/cadmpeg) (Apache-2.0) | **The foundation.** It decodes `.f3d` and `.sldprt` files into one documented format: parameters, sketches, features, and the exact solid after each step. It runs as a separate program. Its [CC0 corpus](https://github.com/cadmpeg/cadmpeg/tree/main/corpus) also gave most of the sample files. |
| [FreeCAD](https://github.com/FreeCAD/FreeCAD) (LGPL-2.1-or-later), with its kernel [OpenCASCADE](https://github.com/Open-Cascade-SAS/OCCT) | The target. Its PartDesign workbench builds and recomputes the models. |
| [NIST MBE PMI models](https://www.nist.gov/ctl/smart-connected-systems-division/smart-connected-manufacturing-systems-group/mbe-pmi-0) (public domain) | Industrial SolidWorks parts for development. One is in the tests. |

What this project adds is the step between them: turning a decoded history into a live FreeCAD model, and proving each
step. No code was copied from other projects. [THIRD_PARTY.md](THIRD_PARTY.md) lists the other projects that were looked
at first, with their licences.

It was written with [Claude Code](https://claude.com/claude-code).

## How it works

1. `decoder.py` runs cadmpeg on the file. `states.py` puts together the solids after each step.
2. `builder.py` goes through the history. Each feature is built from its own definition, with its dimensions and formulas.
3. The result is compared with the solid that the source records. If they differ, other readings of what the file leaves
   open are tried.
4. If none fits, the difference is applied as a fixed cut or join, so that everything before it stays live. If that fails
   too, the feature is left out, and later ones are judged by what they change.
5. At the end the bodies are compared with the finished solids of the source (`verify.py`), and the report is written.

## Project state

| | |
|---|---|
| Code | about 7 100 lines of Python in `cad2freecad/`, with no dependencies beyond FreeCAD and the standard library |
| Tests | 72, of which 39 need neither FreeCAD nor cadmpeg. They include real edits of migrated models |
| macOS 15, Apple silicon | all tests pass |
| Linux, Debian 13, ARM | install, set-up and all tests passed with an earlier state of 0.2.0; not repeated since |
| Windows | **not run yet**. The downloads and paths were checked, and `.github/workflows/test.yml` runs everything on Windows, Linux and macOS once the repository is on GitHub |
| FreeCAD's window | not tested: every test runs FreeCAD without one |

**Next, by expected gain:** SolidWorks sketch dimensions (in cadmpeg), fillets that the kernel rejects, emboss and face
offset as live features, references that survive edits.

## More

- [CONTRIBUTING.md](CONTRIBUTING.md): how the code is laid out, and how to help. A file that fails is the most useful
  contribution, if you may share it.
- [CHANGELOG.md](CHANGELOG.md)
- [THIRD_PARTY.md](THIRD_PARTY.md): licences. This project is LGPL-2.1-or-later, like FreeCAD. The hard part of reading
  these formats is the work of the [cadmpeg](https://github.com/cadmpeg/cadmpeg) authors.

Fusion 360 and SolidWorks are trademarks of Autodesk and Dassault Systèmes. This project is not affiliated with either.
