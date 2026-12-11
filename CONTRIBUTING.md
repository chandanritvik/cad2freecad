# Contributing

**Files that fail are the most useful contribution.** Open an issue with the `.report.md`. Attach the CAD file only
if you may share it. If you made it yourself and want it in the test suite, say that you dedicate it to the public
domain (CC0-1.0).

If the report says that *the decoder could not read* something, the fix belongs in
[cadmpeg](https://github.com/cadmpeg/cadmpeg).

## Code

```sh
pip install -e ".[test]"
cad2freecad --setup
pytest
```

Tests that need FreeCAD or cadmpeg are skipped where these are missing.

| File | Task |
|---|---|
| `decoder.py`, `install.py` | run cadmpeg; fetch it |
| `ir.py`, `expr.py` | read what it writes ([CADIR 11](https://github.com/cadmpeg/cadmpeg/blob/main/docs/cadir-v11.md)); translate formulas |
| `states.py`, `exact.py` | the solids after each step: put together, loaded, compared |
| `builder.py` | one `_do_<operation>` method for each kind of feature; what to do when a step does not agree |
| `sketch.py`, `define.py` | sketches, constraints, regions; make sketches hold their shape |
| `match.py`, `infer.py`, `place.py`, `trial.py` | find faces and edges; recover what was not read |
| `verify.py`, `report.py`, `worker.py`, `cli.py`, `fcimport.py` | final check, report, the two front ends |

- To support another feature, add a `_do_<operation>` method to `Builder`. Raise `Unsupported("why")` rather than
  guess: a reported gap can be fixed by hand, a silent error cannot.
- Where there are several ways to read something, use `self.option(...)`: each is tried, and the source's own result
  decides.
- Never count a fixed step as a live one.
- To judge a change, use files that it was not made for: see [benchmark/](benchmark/README.md). Never look into its `held-out` files.

## Licences and clean rooms

Contributions are under LGPL-2.1-or-later, and each source file starts with its SPDX line. Do not contribute code
or knowledge that comes from a vendor's SDK, from a decompiled program, or from anything under an NDA. Do not copy
code from projects with another licence.
