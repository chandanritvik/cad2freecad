# SPDX-License-Identifier: LGPL-2.1-or-later
"""Migrate Fusion 360 and SolidWorks parts to FreeCAD with an editable history.

Pipeline::

    .f3d / .sldprt --cadmpeg--> history + the exact solids after each step
                   --builder--> live PartDesign tree (.FCStd), checked step by step
                   --verify---> the finished solids against the original ones
"""

__version__ = "0.2.0"
