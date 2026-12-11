# Changes

## 0.2.0

- **Every step is checked.** Both formats record the exact solid after most features. Each rebuilt feature is
  now compared with it, and what the decoder could not read (sketch regions, edges, planes, seeds, bodies) is
  found by what the feature did to the part.
- **The shape is kept where a step cannot be.** Such a step becomes a fixed cut or join on the live body, so that
  earlier features still drive the rest. Where that fails too, the feature is left out and the rest stays live, beside
  a fixed body with the exact shape. The report counts live and fixed steps separately, and `verified` still means
  that every step is live.
- **Sketches hold their shape.** What the source leaves free gets plain dimensions, so that an edit moves only what it
  means and can be taken back. SolidWorks dimensions that the decoder cannot link are placed by their value, where
  only one place fits.
- A benchmark on public files measures geometry and editable history separately, with real edits.
- SolidWorks: sketches are matched to their features, and placed, by the faces and by the material they moved.
- Fusion: moved bodies, nested components, unread sketch regions, several bodies from one extrusion.
- `cad2freecad --setup` fetches cadmpeg, checks it, and adds the tool to FreeCAD's *File > Open*.
- `--jobs`, AppImage and Flatpak versions of FreeCAD, file names outside ASCII.
- A file that takes too long or crashes FreeCAD is tried again in simpler ways instead of ending in an error.
- Two sample files without a recorded licence were replaced.

## 0.1.0

First version. Not released.
