# SPDX-License-Identifier: LGPL-2.1-or-later
# FreeCAD runs this file when the folder is installed as an addon (in its Mod directory).
import FreeCAD

FreeCAD.addImportType("Fusion 360 with history (*.f3d *.f3z)", "cad2freecad.fcimport")
FreeCAD.addImportType("SolidWorks part with history (*.sldprt *.SLDPRT)", "cad2freecad.fcimport")
