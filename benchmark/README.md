# Benchmark

How well does cad2freecad do on files that it was not made for?

```sh
python benchmark/run.py held-out --out results/ --jobs 4
python benchmark/run.py held-out --out results/ --score-only    # only the table, from an earlier run
```

This takes hours. The time limits count: a slower computer, or more jobs at once, gives worse results.

## The files

`files.json` lists 314 `.f3d` and `.sldprt` files in 97 public GitHub repositories with an open licence. They were drawn
at random (at most 4 Fusion or 5 SolidWorks files from each repository) from what a search for such repositories
found. The files belong to their authors, are **not** part of this project, and are downloaded and checked against their
git hash when you run the benchmark.

They are split by repository, as files by one author resemble each other:

- `development`: these were looked at while the tool was improved. Their numbers are too good.
- `held-out`: nobody looked at these, nor at the reports about them. Only the totals were read. Please keep it so: to
  debug, use files from `development`.

## What is measured

**Geometry.** Each finished solid is compared with the original one in the source file: volume and area within 0.01 %,
centre of mass and bounding box within 0.01 mm plus 0.01 % of the size. Fixed geometry counts here as much as live
features do, so this says nothing about editing.

**Editable history.**

- *Features that are live*: rebuilt from their own definition, and checked against the solid that the source records
  after them, where it does. Fixed patches, fixed bodies, and features that were left out or could not be read all
  count against it. Not counted at all: sketches and datums, joints and placements, features that change no
  geometry, and imports, which have no history in the source either.
- *Dimensions that are editable*: of all non-zero dimensions of features and sketches in the source.
- *Edits*: up to 12 features, 6 sketch dimensions and 6 user parameters of each file are changed by 1 to 10 %, one at a
  time. An edit **works** if no object fails, no body becomes faulty, the finished part changes, and putting the number
  back restores the shape. It is **ignored** if nothing changes: a fixed body further down the tree can be the reason,
  or a dimension that does not shape the part. Otherwise it **breaks**. Where a body has an editable twin, the twin
  is edited.
- *Share of a file's features that can be edited with effect*: the share of live features, times the share of their
  edits that work, averaged over the files that have a history. This is the number to compare versions by.
