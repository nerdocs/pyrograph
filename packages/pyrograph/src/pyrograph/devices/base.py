"""What every laser looks like from the application's side.

The point of this layer is that the editor never learns which machine is attached. It reads a
:class:`DeviceProfile` for what the machine can do, sends a :class:`~pyrograph.job.RasterJob`, and reads a
:class:`DeviceStatus` that means the same thing for every device — an LP2 reports mode 6 and a rate byte, a
GRBL board reports something else entirely, and neither vocabulary belongs in the GUI.

Two rules keep that promise from quietly becoming "whatever the LP2 does". The application asks the
profile what a machine *is* instead of assuming, and a driver that cannot answer something says so —
:attr:`DeviceStatus.progress` is ``None`` where a percentage does not exist, rather than a zero that
reads like one. Adding a second kind of machine should mean writing an adapter, not editing the GUI.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ..document import Document, Point, Rect
from ..job import RasterJob, frame_outlines, has_greys, is_relief, wants_raster


class DeviceState(Enum):
    """The normalised device state. Every driver maps its own vocabulary onto these six."""

    OFFLINE = "offline"
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"
    ASLEEP = "asleep"
    """Connected and answering, but on standby: it ignores commands until woken on the machine itself.
    Nothing can be framed or engraved, and a job it falls asleep in has been interrupted."""


@dataclass(frozen=True)
class DeviceStatus:
    """Where a device is right now — a normalised state plus whatever the machine calls it.

    ``state`` is the same five words for every device; ``message`` is that device's own word for the
    sub-state and belongs on screen next to it, not just when something went wrong: "held", "door open",
    "cover", an error text. The GUI prints it verbatim and never branches on it.

    ``progress`` is a percentage, and ``None`` when the machine cannot say. That is not a failure — a
    galvo controller reports busy or ready and nothing in between. A caller that needs a number to show
    must handle the absence of one rather than reading it as zero.
    """

    state: DeviceState
    progress: int | None = None
    message: str = ""
    blocked: str = ""
    """Why no engraving may start right now — an open guard, an unsupported mode — or empty when it may.

    Separate from ``state``: an LP5 with its guard open is idle, not in error, and says so; it just must
    not engrave. Framing is not affected — at the lowest power with the guard open is how an LP5 is meant
    to be lined up. The GUI shows the reason, keeps Engrave off while it is set, and stops a job that is
    running when it appears."""

    current_pass: int | None = None
    """Which pass of a multi-pass job is burning, counting from 1, where the machine says.

    With it, ``progress`` is the progress of that pass: an LP5 restarts its percentage every pass
    (measured: 0→88 %, then 4→92 %, then 10→98 % over three). ``None`` where the machine does not say, or
    nothing is running. A caller must still check it against the job's own pass count: right after a
    start the LP5 repeats the previous job's numbers once."""


class FrameShape(Enum):
    """What a frame traces on the work, given the bounding box of what will burn.

    The box is the default and what every machine can do. The centre and the circle are for lining up
    round work — a coin, a token — where a box's corners hang off the piece: the centre is LDS' "Center
    point" mode, a dot on the box's centre; the circle is the largest one inside the box, which sits on the
    rim of a round piece of the box's width. The outline traces the design itself, every shape as drawn and
    every image as its box (:func:`~pyrograph.job.frame_outlines`), as LDS' vector preview does."""

    BOX = "box"
    CENTRE = "centre"
    CIRCLE = "circle"
    OUTLINE = "outline"


CENTRE_DOT_MM = 0.1
"""The side of the square a LaserPecker traces for a dot: LDS' centre preview is a 0.1 mm rectangle."""


def frame_points(bounds: Rect, shape: FrameShape, segments: int = 72) -> list[Point]:
    """The points ``shape`` passes through on ``bounds``, in order: the closed box, the single centre, or
    ``segments`` points round the inscribed circle, closed, starting at the top and going clockwise on
    screen. Not the outline, which comes from the design rather than its box (:class:`Frame`)."""
    if shape is FrameShape.OUTLINE:
        raise ValueError("an outline frame is traced from the design, not from its box")
    cx, cy = bounds.x + bounds.width / 2, bounds.y + bounds.height / 2
    if shape is FrameShape.CENTRE:
        return [Point(cx, cy)]
    if shape is FrameShape.CIRCLE:
        radius = min(bounds.width, bounds.height) / 2
        angles = [2 * math.pi * i / segments for i in range(segments)]
        points = [Point(cx + radius * math.sin(a), cy - radius * math.cos(a)) for a in angles]
        return points + points[:1]
    right, bottom = bounds.x + bounds.width, bounds.y + bounds.height
    return [
        Point(bounds.x, bounds.y),
        Point(right, bounds.y),
        Point(right, bottom),
        Point(bounds.x, bottom),
        Point(bounds.x, bounds.y),
    ]


@dataclass(frozen=True)
class Frame:
    """What Frame traces: a :class:`FrameShape` on the bounding box of everything that will burn. Built from
    the document as it is when Frame is pressed (:meth:`of`), so the machine is given lines, not a document
    to read."""

    bounds: Rect
    shape: FrameShape = FrameShape.BOX
    outlines: tuple[tuple[Point, ...], ...] = ()
    """The design's own lines, which the outline traces (:func:`~pyrograph.job.frame_outlines`). Empty for
    the other shapes."""

    @classmethod
    def of(cls, document: Document, shape: FrameShape = FrameShape.BOX) -> Frame | None:
        """The frame of ``shape`` on ``document``'s visible objects, or ``None`` if there are none."""
        bounds = document.bounds()
        if bounds is None:
            return None
        if shape is not FrameShape.OUTLINE:
            return cls(bounds, shape)
        return cls(bounds, shape, tuple(tuple(line) for line in frame_outlines(document)))

    def lines(self, segments: int = 72) -> list[list[Point]]:
        """The polylines the frame traces, in device millimetres: the design's outlines, or the one line
        :func:`frame_points` gives."""
        if self.shape is FrameShape.OUTLINE:
            return [list(line) for line in self.outlines]
        return [frame_points(self.bounds, self.shape, segments)]


@dataclass(frozen=True)
class LaserOption:
    """One laser a machine can fire, as the layer panel offers it."""

    wavelength_nm: int
    label: str
    frequency_khz: tuple[int, int] | None = None
    """Range of pulse frequencies it takes, or ``None`` if it takes none."""


@dataclass(frozen=True)
class DeviceProfile:
    """What a machine is and what it can do. The GUI reads this instead of hard-coding device knowledge."""

    name: str
    width_mm: float
    height_mm: float
    dpi_steps: tuple[float, ...]
    max_power: int = 100
    dpi_presets: tuple[tuple[str, float], ...] = ()
    """Named resolutions, in the device maker's terms: ``(("1K", 254.0), ("2K", 508.0), …)``."""

    lasers: tuple[LaserOption, ...] = ()
    """The lasers the machine has, which a layer must pick from. Empty where that isn't known (a galvo's
    source isn't reported), and then any layer's laser goes."""

    best_area: Rect | None = None
    """The part of the work area where the machine does its best work, if it is smaller than the whole.

    The LP5 takes coordinates across 160 × 160 mm but only its central 120 × 160 mm is in its sweet spot.
    The work area has to be the full coordinate space, or every position lands shifted; this rectangle lets
    the editor show where the good part is."""

    safe_zone: tuple[Point, ...] = ()
    """The outline, as a closed polygon in device millimetres, outside which the machine should not be asked
    to burn, where it has one. Empty where the whole work area is fine.

    An LP5's beam can't reach the bed in the outer corners of its best area, and its firmware only clamps
    to the rectangle; LDS draws this shape and warns when a frame goes outside it."""

    raster: bool = True
    """The device runs bitmaps."""

    paths: bool = False
    """The device runs vectors directly, without rasterising them first."""

    relief: bool = False
    """The device can cut a depth map in slices, moving its head down between them
    (:mod:`pyrograph.relief`)."""

    grey_raster: bool = False
    """The device can burn each dot of a raster at its own power, so a ``greyscale`` image can go on a
    raster layer (:attr:`laserpecker.models.Model.grey_rasters`: the LP2, and the LP5 with its firmware's
    broken right-to-left rows)."""

    grey_raster_experimental: bool = False
    """:attr:`grey_raster` is untried on real hardware (the LP2): it burns, with a warning
    (:meth:`experimental`)."""

    rotary: bool = False
    autofocus: bool = False

    frame_shapes: tuple[FrameShape, ...] = (FrameShape.BOX,)
    """The shapes :meth:`LaserDevice.frame` can trace on this machine. The box always."""

    depth_speeds: tuple[float, ...] = ()
    """The speed in mm/s each depth stands for on a vector job when no speed is set (index = depth − 1), the
    machine's own curve. Empty where it is not known."""

    raster_speed: bool = True
    """Whether a raster job's speed means anything. False where the machine burns bitmaps dot by dot and
    only depth (the dwell on each dot) counts."""

    dot_dwell_us: float = 0.0
    """How long a bitmap dot burns per step of depth, in µs, where known (20 on the LP2 and LP5)."""

    streams: bool = False
    """The device has no hand-over stage — sending the job *is* running it.

    An LP2 uploads a raster, then starts it, so there is a moment where the job belongs to the machine
    and :meth:`LaserDevice.run` can return while it burns. A galvo controller has no such moment: it
    executes the command list while the list is still being sent. For those devices ``run`` returns only
    when the job is over, and polling :meth:`LaserDevice.status` afterwards would just find an idle
    machine — so the caller must not wait for one.
    """

    @property
    def area(self) -> Rect:
        """The bed: the machine's whole coordinate space, from its top-left corner."""
        return Rect(0.0, 0.0, self.width_mm, self.height_mm)

    def outside(self, bounds: Rect | None) -> str:
        """Why ``bounds`` cannot be burnt on this machine because it leaves the bed, or empty if it fits."""
        if bounds is None or self.area.contains(bounds):
            return ""
        return (
            f"the motif ({bounds.x:g}, {bounds.y:g}) – ({bounds.right:g}, {bounds.bottom:g}) mm extends beyond "
            f"the {self.width_mm:g} × {self.height_mm:g} mm bed of the {self.name}; move it inside"
        )

    def laser(self, wavelength_nm: int) -> LaserOption | None:
        return next((laser for laser in self.lasers if laser.wavelength_nm == wavelength_nm), None)

    def runs_raster(self, layer) -> bool:
        """Whether this machine burns ``layer`` as a bitmap rather than by following its outlines.

        A machine with only one way decides for itself: an LP2 rasterises everything, a galvo traces
        everything. One with both traces a layer unless it holds an image or has been switched to raster
        (:func:`~pyrograph.job.wants_raster`).
        """
        if not self.paths:
            return True
        if not self.raster:
            return False
        return wants_raster(layer)

    def cannot_engrave(self, document) -> str:
        """Why this machine can't burn ``document`` at all, or empty if it can: a relief layer without a
        lift, or set to repeat slices that step down, a greyscale image on a raster layer where dots can't
        each have their own power, or a layer asking for a laser it doesn't have.

        Asked of the whole document before anything burns. Found only when a job reached the layer, every
        layer above it would already be burnt. What a machine can do another way is no reason: an LP2
        burns a vector layer as a raster.
        """
        layers = [layer for layer in document.layers if layer.visible and layer.objects]
        relief = [layer.name for layer in layers if is_relief(layer)]
        if relief and not self.relief:
            which = "is a relief layer" if len(relief) == 1 else "are relief layers"
            return f"the {self.name} cannot engrave in relief, and {', '.join(map(repr, relief))} {which}"
        for layer in layers:
            # A pass repeats the slice's whole file, the head's step down included (``ReliefSlice``).
            if is_relief(layer) and layer.params.passes != 1 and layer.params.slice_height_mm > 0:
                return (
                    f"relief layer {layer.name!r} moves the head between slices, so it burns each slice once; "
                    "set its passes to 1, or its slice height to 0"
                )
            if not self.grey_raster and not is_relief(layer) and self.runs_raster(layer) and has_greys(layer):
                return (
                    f"layer {layer.name!r} holds a greyscale image, and the {self.name} cannot burn greys on a "
                    "raster layer; make it a relief layer, or set the image to Dither or Threshold"
                )
        have = {laser.wavelength_nm for laser in self.lasers}
        for layer in layers:
            if have and layer.params.laser_nm not in have:
                names = ", ".join(laser.label for laser in self.lasers)
                return (
                    f"layer {layer.name!r} asks for the {layer.params.laser_nm} nm laser, and the {self.name} "
                    f"has {names}; pick one of its lasers for that layer"
                )
        return ""

    def experimental(self, document) -> list[str]:
        """What ``document`` asks of this machine that is experimental here: allowed, but untried on real
        hardware, so whoever burns it is told before it starts. One line per layer, empty if nothing is."""
        if not self.grey_raster_experimental:
            return []
        return [
            f"{layer.name}: greyscale raster on the {self.name} is experimental — worked out from its firmware, "
            "not yet burnt on one. Try it on scrap first."
            for layer in document.layers
            if layer.visible
            and layer.objects
            and not is_relief(layer)
            and self.runs_raster(layer)
            and has_greys(layer)
        ]

    def in_safe_zone(self, point: Point) -> bool:
        """Whether ``point`` is inside :attr:`safe_zone` or on its edge. Always true where there is none."""
        return not self.safe_zone or inside_polygon(point, self.safe_zone)

    def box_in_safe_zone(self, box: Rect) -> bool:
        """Whether all four corners of ``box`` are in the safe zone — the check LDS makes before framing."""
        corners = (
            Point(box.x, box.y),
            Point(box.x + box.width, box.y),
            Point(box.x, box.y + box.height),
            Point(box.x + box.width, box.y + box.height),
        )
        return all(self.in_safe_zone(corner) for corner in corners)

    def cannot_frame(self, frame: Frame) -> str:
        """Why ``frame`` can't be traced on this machine, or empty if it can: a shape it can't trace
        (:attr:`frame_shapes`), an outline with no lines, or a frame that leaves the bed. That is refused as
        Engrave refuses it: it would show where nothing can burn, and an LP5 can't even encode a traced file
        there."""
        if frame.shape not in self.frame_shapes:
            return f"the {self.name} has no {frame.shape.value} frame"
        if frame.shape is FrameShape.OUTLINE and not frame.outlines:
            return "nothing to trace — no visible object has an outline"
        return self.outside(frame.bounds)

    def frame_in_safe_zone(self, frame: Frame) -> bool:
        """Whether ``frame`` stays in the safe zone. For the box that is LDS' check, its four corners; for the
        other shapes every point they trace (every point of the design's outlines for the outline)."""
        if frame.shape is FrameShape.BOX:
            return self.box_in_safe_zone(frame.bounds)
        return all(self.in_safe_zone(point) for line in frame.lines() for point in line)

    def nearest_dpi(self, dpi: float) -> float:
        """The supported resolution closest to ``dpi`` — a layer may ask for anything.

        A device that runs vectors has no resolution steps to snap to, so it takes the layer's own value
        unchanged rather than pretending to have an opinion about it.
        """
        if not self.dpi_steps:
            return dpi
        return min(self.dpi_steps, key=lambda step: abs(step - dpi))


def inside_polygon(point: Point, polygon: tuple[Point, ...], tolerance: float = 1e-6) -> bool:
    """Whether ``point`` lies inside ``polygon`` (closed implicitly) or within ``tolerance`` mm of its edge."""
    inside = False
    count = len(polygon)
    for index in range(count):
        a, b = polygon[index], polygon[(index + 1) % count]
        # On the edge counts as inside: a job drawn right up to the zone's straight sides is fine.
        dx, dy = b.x - a.x, b.y - a.y
        length2 = dx * dx + dy * dy
        t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((point.x - a.x) * dx + (point.y - a.y) * dy) / length2))
        if (point.x - a.x - t * dx) ** 2 + (point.y - a.y - t * dy) ** 2 <= tolerance * tolerance:
            return True
        if (a.y > point.y) != (b.y > point.y):
            crossing = a.x + (point.y - a.y) * dx / dy
            if point.x < crossing:
                inside = not inside
    return inside


class LaserDevice(Protocol):
    """The interface an adapter implements. Every method blocks, like the drivers underneath it.

    Blocking here means synchronous, not that anything freezes: the caller already runs this on a thread
    of its own, and the transports keep their own reader threads. Putting the concurrency above and below
    this layer, never inside it, is what keeps an adapter readable.

    ``run`` returns when the device has taken the job over — which for a machine with
    :attr:`DeviceProfile.streams` set is only once the job is finished, because such a machine has no
    earlier moment to return at. Whether to then poll :meth:`status` until the burn ends is therefore not
    the caller's guess to make; it reads ``streams`` and does the one or the other.
    """

    profile: DeviceProfile

    def status(self) -> DeviceStatus: ...

    def frame(self, frame: Frame, power: int = 1) -> str:
        """Trace ``frame`` with the laser at low power, so the workpiece can be aligned.

        A frame the machine can't trace (:meth:`DeviceProfile.cannot_frame`) raises :class:`ValueError`
        before anything is sent. Returns a note for the user where the frame was traced differently from
        what was asked (empty otherwise).

        Returns as soon as the device has been told to start. Tracing then repeats until
        :meth:`stop_frame` ends it — the point is to leave the outline visible while the workpiece is
        being moved into place.
        """

    def stop_frame(self) -> None:
        """Stop tracing. Safe to call when nothing is being traced."""

    def run(self, job: RasterJob, name: str = "pyrograph", progress=None) -> None: ...

    def pause(self) -> None: ...

    def resume(self) -> None: ...

    def abort(self) -> None: ...

    def close(self) -> None: ...
