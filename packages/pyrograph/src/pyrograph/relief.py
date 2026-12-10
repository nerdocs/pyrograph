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
    """
    import numpy as np

    height, width = mask.shape
    theta = math.radians(angle_deg)
    ux, uy = math.cos(theta), math.sin(theta)  # along a line
    vx, vy = -uy, ux  # from one line to the next
    corners = ((0, 0), (width, 0), (0, height), (width, height))
    along = [x * ux + y * uy for x, y in corners]
    across = [x * vx + y * vy for x, y in corners]
    s = np.arange(math.floor(min(along)), math.ceil(max(along)))
    t = np.arange(math.floor(min(across)), math.ceil(max(across)))
    sample_s, sample_t = np.meshgrid(s + 0.5, t + 0.5)
    xi = np.floor(sample_s * ux + sample_t * vx).astype(np.int64)
    yi = np.floor(sample_s * uy + sample_t * vy).astype(np.int64)
    inside = (xi >= 0) & (xi < width) & (yi >= 0) & (yi < height)
    hit = np.zeros(xi.shape, dtype=bool)
    hit[inside] = mask[yi[inside], xi[inside]]

    edges = np.diff(np.pad(hit, ((0, 0), (1, 1))).astype(np.int8), axis=1)
    starts = np.argwhere(edges == 1)  # row-major, so starts and ends pair up in order
    ends = np.argwhere(edges == -1)
    runs = []
    forward = True
    row_of = starts[:, 0]
    for row in np.unique(row_of):
        picked = row_of == row
        line_t = t[row] + 0.5
        segments = []
        for a, b in zip(starts[picked, 1], ends[picked, 1]):
            # Edges: the run covers samples a … b − 1. Off the grid's own directions a sample's edge can lie
            # outside the mask, so the run is cut back to the mask's box, which is what the job claims.
            first, last = _inside(s[0] + a, s[0] + b, line_t, (ux, uy), (vx, vy), width, height)
            if last <= first:
                continue
            begin = (float(first * ux + line_t * vx), float(first * uy + line_t * vy))
            end = (float(last * ux + line_t * vx), float(last * uy + line_t * vy))
            segments.append((begin, end))
        if not segments:
            continue
        if not forward:
            segments = [(end, begin) for begin, end in reversed(segments)]
        runs.extend(segments)
        forward = not forward
    return runs


def _inside(first: float, last: float, line_t: float, u, v, width: int, height: int) -> tuple[float, float]:
    """The part ``first`` … ``last`` of the line ``s·u + line_t·v`` that lies within ``0…width`` ×
    ``0…height``, as ``(first, last)`` again (``last <= first`` if none of it does)."""
    for axis, size in ((0, width), (1, height)):
        origin = line_t * v[axis]
        step = u[axis]
        if abs(step) < 1e-12:
            if not -1e-9 <= origin <= size + 1e-9:
                return first, first
            continue
        low, high = sorted(((0 - origin) / step, (size - origin) / step))
        first, last = max(first, low), min(last, high)
    return first, last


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
