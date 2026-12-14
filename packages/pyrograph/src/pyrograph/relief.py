"""Deep engraving: a depth map cut in slices, the head stepping down between them.

LightBurn calls this "3D Sliced", Design Space "3D Relief Engraving" (``Emboss`` in its code). Every slice
is a black-and-white mask of the layer, raster-scanned as lines, its scan direction turned a little from
the slice before, and after each slice the head goes down one slice height (or stays, at height zero).
Power and speed are the same for every slice. A grey level decides how many slices cut a pixel, not how
hard. White is never cut; black is cut by every slice.

How many slices a grey gets is LightBurn's rule (:func:`relief_depths`): the slices' thresholds are
spread evenly from white to black, so depth follows the grey across the whole range, a smooth depth map
works as it is, and an image posterised to ``slices + 1`` levels gets one level per slice. Design Space
differs: one slice per grey step below white, so its images keep their greys in consecutive steps just
under 255 (its ``splitImage``, run in the laserpecker-lp5 notes).

The slices go from the largest to the smallest, as in Design Space: slice *k* holds every pixel that
needs at least *k* cuts. By the time it runs, each of those pixels has been cut *k − 1* times and the head
has come down as many slice heights, so the surface being cut is at the focus — if a slice removes about
one slice height. Cutting the smallest first would burn the shallow areas last, out of focus by nearly
the whole depth.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from .document import Document, LaserParams, Point, Rect
from .job import MM_PER_INCH, is_relief, layer_box, layer_canvas

Z_STEP_MM = 0.01
"""The lift's smallest move. Smaller values still move a whole step (the firmware rounds up)."""


def relief_depths(grey, slices: int):
    """How many slices cut each pixel of ``grey`` (a 2-D array of 0–255): ``(255 − g) / 255 × slices``,
    rounded half up, from 0 for white to ``slices`` for black — LightBurn's 3D Sliced rule, its thresholds
    spread evenly over the whole range.

    A level of an image posterised to ``slices + 1`` levels lands exactly on its slice count (GIMP's levels
    are ``round(j × 255 / slices)``, off by at most half a grey, which is less than half a slice). With more
    slices than grey steps, each step gets several.
    """
    import numpy as np

    below_white = 255 - grey.astype(np.int64)
    return (2 * below_white * slices + 255) // 510


def scan_runs(mask, angle_deg: float) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """The lines that burn ``mask`` (a 2-D bool array, true = cut), scanning in direction ``angle_deg``.

    Lines are one pixel apart and sampled one pixel apart along their length, at pixel centres when the
    angle is a multiple of 90°, so a mask placed one source pixel per dot is scanned exactly. Each run of
    cut samples becomes one line from the edge of its first pixel to the edge of its last, in pixel
    coordinates (x right, y down, from the mask's top-left corner). Every other line that burns anything
    runs backwards, so the head sweeps to and fro instead of flying back each time.

    The lines are worked through a band at a time (:func:`_bands`), to keep memory down.
    """
    import numpy as np

    scan = _scan(mask.shape, angle_deg)
    (ux, uy), (vx, vy) = scan.u, scan.v
    runs = []
    lines_burnt = 0  # so far, for which way the next one runs
    for band_t, hit in _bands(mask, scan):
        edges = np.diff(hit.astype(np.int8), axis=1, prepend=0, append=0)
        rows, start = np.nonzero(edges == 1)  # row-major, so starts and stops pair up in order
        stop = np.nonzero(edges == -1)[1]
        # A run covers samples start … stop − 1. Off the grid's own directions a sample's edge can lie
        # outside the mask, so each run is cut back to the mask's box, which is what the job claims.
        first, last = _clip_to_box(scan.s[0] + start, scan.s[0] + stop, band_t[rows] + 0.5, scan, mask.shape)
        keep = last > first
        if not keep.any():
            continue
        rows, first, last, lines = _to_and_fro(rows[keep], first[keep], last[keep], lines_burnt)
        lines_burnt += lines

        line_t = band_t[rows] + 0.5
        begin = zip((first * ux + line_t * vx).tolist(), (first * uy + line_t * vy).tolist())
        end = zip((last * ux + line_t * vx).tolist(), (last * uy + line_t * vy).tolist())
        runs.extend(zip(begin, end, strict=True))
    return runs


class _Scan(NamedTuple):
    """Where the scan lines of :func:`scan_runs` lie over a mask."""

    u: tuple[float, float]
    """Along a line."""

    v: tuple[float, float]
    """From one line to the next."""

    s: object
    """Where the samples along every line start, in whole pixels: a 1-D integer array."""

    t: object
    """Where each line starts across the scan, in whole pixels: a 1-D integer array, one entry per line."""

    turns: int | None
    """At a multiple of 90°, how many quarter turns: the lines are then the rows of the mask turned that
    many times. ``None`` at any other angle."""


def _scan(shape: tuple[int, int], angle_deg: float) -> _Scan:
    """The scan lines in direction ``angle_deg`` over a mask of ``shape``, covering its rotated box."""
    import numpy as np

    height, width = shape
    quarter = angle_deg / 90.0
    if quarter == round(quarter):
        # Exact directions: cos 90° is not quite 0 in floating point, and then neither is the geometry.
        turns = int(round(quarter)) % 4
        ux, uy = ((1, 0), (0, 1), (-1, 0), (0, -1))[turns]
    else:
        turns = None
        theta = math.radians(angle_deg)
        ux, uy = math.cos(theta), math.sin(theta)
    vx, vy = -uy, ux
    corners = ((0, 0), (width, 0), (0, height), (width, height))
    along = [x * ux + y * uy for x, y in corners]
    across = [x * vx + y * vy for x, y in corners]
    s = np.arange(math.floor(min(along)), math.ceil(max(along)))
    t = np.arange(math.floor(min(across)), math.ceil(max(across)))
    return _Scan((ux, uy), (vx, vy), s, t, turns)


_BAND_SAMPLES = 1 << 18
"""How many samples :func:`_bands` yields at once: a band of whole scan lines, never fewer than one.
Its working arrays come to a few MB however large the mask, where the whole grid at once would be several
hundred MB per array at 8K."""


def _bands(mask, scan: _Scan):
    """The scan lines a band at a time, as ``(band_t, hit)``: where each of the band's lines lies across the
    scan, and whether each of its samples falls on a cut pixel (one row per line).

    At a multiple of 90° a band is a view of the mask turned by that angle, so nothing is resampled; at any
    other angle each band is sampled from the mask on its own (:func:`_sample`).
    """
    import numpy as np

    turned = None if scan.turns is None else np.rot90(mask, scan.turns)
    lines_per_band = max(1, _BAND_SAMPLES // max(1, len(scan.s)))
    for top in range(0, len(scan.t), lines_per_band):
        band_t = scan.t[top : top + lines_per_band]
        if turned is not None:
            yield band_t, turned[top : top + lines_per_band]
        else:
            yield band_t, _sample(mask, band_t, scan)


def _sample(mask, band_t, scan: _Scan):
    """Whether each sample of the scan lines ``band_t`` (one row each, at ``s + ½`` along them) falls on a
    cut pixel of ``mask``; samples outside the mask don't."""
    import numpy as np

    height, width = mask.shape
    (ux, uy), (vx, vy) = scan.u, scan.v
    along = scan.s + 0.5
    across = band_t[:, None] + 0.5
    xi = np.floor(along * ux + across * vx).astype(np.intp)
    yi = np.floor(along * uy + across * vy).astype(np.intp)
    inside = (xi >= 0) & (xi < width) & (yi >= 0) & (yi < height)
    return mask[np.clip(yi, 0, height - 1), np.clip(xi, 0, width - 1)] & inside


def _clip_to_box(first, last, line_t, scan: _Scan, shape: tuple[int, int]):
    """The part ``first`` … ``last`` of each line ``s·u + line_t·v`` that lies within the mask's box,
    ``0…width`` × ``0…height``, as ``(first, last)`` again (``last <= first`` where none of it does).
    Arrays, one entry per run."""
    import numpy as np

    height, width = shape
    first, last = first.astype(float), last.astype(float)
    for axis, size in ((0, width), (1, height)):
        origin = line_t * scan.v[axis]
        step = scan.u[axis]
        if abs(step) < 1e-12:
            outside = (origin < -1e-9) | (origin > size + 1e-9)
            last = np.where(outside, first, last)
            continue
        low, high = -origin / step, (size - origin) / step
        first = np.maximum(first, np.minimum(low, high))
        last = np.minimum(last, np.maximum(low, high))
    return first, last


def _to_and_fro(rows, first, last, lines_before: int):
    """A band's runs put in the order they burn: every other line that burns anything runs backwards,
    counting on from the ``lines_before`` lines burnt in earlier bands, so where a band ends doesn't show.
    A backward line takes its runs last to first, each from its end to its beginning.

    ``rows`` is the line of each run, in order (runs on a line in order too); ``first`` and ``last`` are
    where each starts and ends along it. Returns those reordered, ``first`` and ``last`` swapped on backward
    lines, and how many lines the band burns.
    """
    import numpy as np

    _, nth = np.unique(rows, return_inverse=True)  # which of the band's burning lines each run is on
    backward = (lines_before + nth) % 2 == 1
    position = np.arange(len(rows))
    order = np.lexsort((np.where(backward, -position, position), rows))
    first, last = np.where(backward, last, first), np.where(backward, first, last)
    return rows[order], first[order], last[order], int(nth[-1]) + 1


@dataclass
class ReliefSlice:
    """One slice of a :class:`ReliefJob`: what it burns, and how far the head moves when it is done."""

    polylines: list[list[Point]]
    bounds: Rect
    params: LaserParams
    index: int
    """Which slice, from 0. Slice 0 is the largest."""

    count: int
    z_after_mm: float
    """How far the head moves once the slice is burnt: down (negative) by one slice height after every
    slice but the last, and back up by everything it went down after the last."""

    def shifted(self, dx: float, dy: float) -> "ReliefSlice":
        """The same slice placed ``dx``, ``dy`` mm further on — to cancel a laser's offset."""
        return replace(
            self,
            polylines=[[Point(p.x + dx, p.y + dy) for p in line] for line in self.polylines],
            bounds=Rect(self.bounds.x + dx, self.bounds.y + dy, self.bounds.width, self.bounds.height),
        )


@dataclass
class ReliefJob:
    """A layer cut as a deep engraving: how many slices cut each pixel, on the layer's pixel grid.

    The slices themselves are made one at a time (:meth:`slice`), as they are sent: at 8K a single slice
    can be a sizeable file, and a job of a few hundred of them would not fit in memory at once.
    """

    depths: object
    """A 2-D integer array: how many slices cut each pixel (:func:`relief_depths`)."""

    x_mm: float
    y_mm: float
    dpi: float
    params: LaserParams
    skipped: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        """How many slices there are: as many as the deepest pixel needs. Slices past it would be empty
        and only move the head, so a range wider than the image uses costs nothing."""
        return int(self.depths.max()) if self.depths.size else 0

    @property
    def step_mm(self) -> float:
        """The slice height, in whole lift steps: anything above zero is at least one step, and zero keeps
        the head where it is."""
        if self.params.slice_height_mm <= 0:
            return 0.0
        return max(1, round(self.params.slice_height_mm / Z_STEP_MM)) * Z_STEP_MM

    @property
    def bounds(self) -> Rect:
        rows, columns = self.depths.shape
        pitch = MM_PER_INCH / self.dpi
        return Rect(self.x_mm, self.y_mm, columns * pitch, rows * pitch)

    def lowered_mm(self, done: int) -> float:
        """How far below its starting height the head is once ``done`` slices have finished: one slice
        height each, except that the last one brings it back up."""
        if done >= self.count:
            return 0.0
        return round(done * self.step_mm, 2)

    def slice(self, index: int) -> ReliefSlice:
        """Slice ``index`` (from 0): the pixels needing more than ``index`` cuts, scanned at
        ``index × slice_angle_step`` degrees."""
        pitch = MM_PER_INCH / self.dpi
        angle = (index * self.params.slice_angle_step) % 360.0
        runs = scan_runs(self.depths > index, angle)
        polylines = [
            [
                Point(self.x_mm + x0 * pitch, self.y_mm + y0 * pitch),
                Point(self.x_mm + x1 * pitch, self.y_mm + y1 * pitch),
            ]
            for (x0, y0), (x1, y1) in runs
        ]
        last = index == self.count - 1
        z_after = round((self.count - 1) * self.step_mm, 2) if last else -self.step_mm
        z_after = z_after or 0.0  # no −0.0 for a head that doesn't move
        return ReliefSlice(polylines, self.bounds, self.params, index, self.count, z_after)

    def shifted(self, dx: float, dy: float) -> "ReliefJob":
        """The same job placed ``dx``, ``dy`` mm further on — to cancel a laser's offset."""
        return replace(self, x_mm=self.x_mm + dx, y_mm=self.y_mm + dy)


def build_relief_job(document: Document, layer_index: int) -> ReliefJob | None:
    """The deep engraving a relief layer (:func:`~pyrograph.job.is_relief`) makes, at the layer's
    resolution: that is also the distance between scan lines. ``None`` if nothing on it gets cut.

    The layer is drawn as for a raster job — greyscale images as their greys, dithered and thresholded ones
    as their dots, shapes and text in black — and each pixel's grey turned into a number of slices
    (:func:`relief_depths`).
    """
    import numpy as np

    layer = document.layers[layer_index]
    if not is_relief(layer):
        raise ValueError(f"layer {layer.name!r} is not a relief layer")
    box = layer_box(layer)
    if box is None:
        return None
    grey = np.asarray(layer_canvas(layer, box))
    depths = relief_depths(grey, layer.params.relief_slices)
    job = ReliefJob(depths=depths, x_mm=box.x, y_mm=box.y, dpi=layer.params.dpi, params=layer.params)
    return job if job.count else None
