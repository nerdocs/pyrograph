# Ideas

Features worth having, none of them decided. Most are inspired by [MeerK40t](https://github.com/meerk40t/meerk40t)
and filtered for what makes sense on an upload device whose native format is a raster. `TODO.md` holds what is
missing from what exists; this file holds what does not exist yet at all.

## Editing

- **Node editor** — drag path points and their Bézier handles, add/remove points, convert corner ↔ smooth. The one
  tool that turns an importer into an editor.
- **Boolean path operations** — union, difference, intersection, exclusive or. Needs a clipping library
  (`pyclipper`, MIT), because doing it correctly is a research project of its own.
- **Offset / inset** — grow or shrink an outline by a distance. Same library, and what you want for a cut allowance.
- **Hatch fill** — fill an area with parallel lines at an angle and spacing instead of a raster. Only worth building
  once the line/fill command (`0x40`) is decoded; until then the raster path is the only way to fill anything.
- **Group / ungroup** — a group as a real object with its own transform, not a selection that forgets itself.
- **Guides** — draggable guide lines that objects snap to.
- **Measure tool** — click two points, read the distance. Trivial next to the rest, and constantly useful.

## Generating

- **Vectorise an image** — trace a bitmap into paths (`potrace`). Turns a logo screenshot into something scalable.
- **Living hinge** — the slit patterns that make plywood bend. A parameterised generator, popular in laser circles.
- **Box / finger joint generator** — a box with tabbed sides from three measurements and the material thickness.
- **Serial numbers and word lists** — objects carrying placeholders (`{serial}`, `{name}`) plus a list of values, so
  one job engraves n different pieces. Together with the QR and barcode generators this is what makes labelling real.
- **Wobble / dot patterns** — the effect operations MeerK40t applies to a path before it is sent.

## Images

- Gamma and inversion next to brightness and contrast (those two are in the properties panel now).
- More dithering methods (ordered, halftone) beside Floyd–Steinberg and Threshold; the canvas shows the
  result live, so a method switch would show at once.
- Greyscale images on a raster layer of an LP5 without its firmware's broken right-to-left rows. They go
  as `0x10`, as LDS' 2.5D does, and every other row is wrong (`docs/gui.md`). No other file format the LP5
  takes carries a power per dot: `0x60` is one bit per dot, `0x50` never fires the laser (burnt
  2026-12-10), and an uploaded G-code file's `S` is overridden by print start's power. The route left is
  G-code streamed as text, where `S` counts per line, as LightBurn drives it: a different way of running a
  job, worth it only if greys on an LP5 matter enough.
- Halftone / screen angle for photographic motifs — a laser resolves dots better than grey.
- **Relief: cleanup passes.** LightBurn's 3D Sliced mode has "Enable cleanup pass", "Clean after # of
  passes" and "Clean whole image": every N slices, a pass at low power, high frequency and a tighter line
  interval clears debris, by default over the area cut in the last N slices (cleaning the whole image dulls
  fine detail). On an LP5 it would be its own upload and print start, without a lift move, because a file's
  `F` and `S` are overridden by print start; only `Q` (IR frequency) can change inside a file. Left out
  until real burns show it's needed; air assist reportedly helps more.
- **Relief: a depth table and a slice slider.** The image's distinct greys with the slices and depth each
  gets; and a slider drawing one slice's mask on the canvas, like
  Design Space's Slice Preview.

## Job and device

- **Spooler** — the queue from `docs/architecture.md`: several jobs, priorities, a running one that can be paused
  while the next is prepared. The architecture is designed for it; nothing is built.
- **Simulation and time estimate** — show the dithered result and how long it will burn *before* uploading. Worth
  most on the LP2, where the upload alone takes minutes.
- **Material library** — power, depth, passes and speed per material and thickness, applied to a layer with one
  click. The paper measurements in `TODO.md` would be the first entry.
- **Placements / repeat positions** — engrave the same motif at n positions on the bed without duplicating objects.
- **Registration marks** — align a workpiece that was moved or is being engraved a second time.
- **Camera** — a webcam over the bed showing the workpiece under the design. MeerK40t does the perspective
  correction from four markers.
- **Focus and rotary UI** — the driver has the commands (`0x02` states), nothing exposes them. Untested hardware
  moves, so this wants care.
- **Device settings dialog generated from data** — the declarative settings described in `docs/architecture.md`.

## Files

- **`.lpb` export** — the baked format the vendor writes to a USB stick, so a job can be engraved without a host.
- **`.lp2` import** — the vendor's editable project format, once a sample file exists to work against.
- **DXF import** — the format CAD hands out.
- **Recent files**, and reopening the last document on start.

## View

- Zoom presets (fit, 100 %, to selection), an overview thumbnail.
- Dark canvas / high-contrast mode for a workshop screen.
- Show the machine's origin and travel direction on the bed, the way MeerK40t draws its red and green axes.
