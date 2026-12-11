# Licences

## This project

cad2freecad is free software under the GNU Lesser General Public License, version 2.1 or (at your
option) any later version: see [LICENSE](LICENSE). FreeCAD uses the same licence. Each source file
says so in its first line.

The code was written for this project. It contains no code from other projects, and the package
has no Python dependencies beyond the standard library.

## Programs that it runs

These are separate programs. They are not part of this repository or of its packages.

| Program | Licence | How it is used |
|---|---|---|
| [cadmpeg](https://github.com/cadmpeg/cadmpeg) 0.7.4 | Apache-2.0 | Started as its own process to decode files. `cad2freecad --setup` downloads the official build from GitHub, after you ask for it, checks its SHA-256, and keeps its licence beside it. |
| [FreeCAD](https://github.com/FreeCAD/FreeCAD) | LGPL-2.1-or-later | Runs this tool's FreeCAD part as an addon does. You install it yourself. |

`ir.py` and `states.py` read the data format that cadmpeg writes. They were written from its public
[specification](https://github.com/cadmpeg/cadmpeg/blob/main/docs/cadir-v11.md), which is © the cadmpeg
authors, CC BY 4.0.

## Projects that it learned from

Other open-source work was looked at before this was written. Only their public descriptions were read; none of their
code was used, and a comparison found no shared lines.

| Project | Licence | What it does |
|---|---|---|
| [OpenSW](https://github.com/cehaho/OpenSW) | AGPL-3.0 | SolidWorks files to exact solids, without history |
| [openswx](https://github.com/schwitters/openswx) | MIT | SolidWorks metadata, bills of materials, some geometry |
| [freecad_solidworks_plugin](https://github.com/djbarrow/freecad_solidworks_plugin) | LGPL-2.1 | SolidWorks parts and assemblies in FreeCAD, without history |
| [ezf3d](https://github.com/AlexSabaka/ezf3d) | MIT | reads Fusion archives: parameters, timeline, sketches |
| [fusion-to-solidcraft](https://github.com/acbrazzl/fusion-to-solidcraft) | Apache-2.0 | Fusion timelines to SolidCraft, through a running Fusion. It also measures each step instead of trusting that it "built" |
| [sldprt-format-research](https://github.com/blussyya/sldprt-format-research) | CC-BY-SA-4.0 | notes on the SolidWorks format |
| [morphe](https://github.com/CodeReclaimers/morphe) | MIT | sketches between CAD systems |

## Files for the tests

See [tests/samples](tests/samples/README.md): all are in the public domain, by CC0-1.0 or as works of the
U.S. government. They are in the repository only, not in the installed package.

## Names

Fusion 360 is a trademark of Autodesk, SolidWorks of Dassault Systèmes, Parasolid of Siemens. They are
used only to say which files this tool reads. This project is not affiliated with, or endorsed by,
any of them, NIST, or the FreeCAD project.

## Your files

The tool reads files that you already have, and needs no vendor software. Whether you may convert a
given file is between you, its author, and the terms you accepted for the program that made it.
