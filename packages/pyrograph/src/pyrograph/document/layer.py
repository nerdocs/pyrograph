"""Layers and their laser parameters.

Parameters live on the layer, not on the object — the same split LightBurn and LaserPecker's own software
use. An object inherits the settings of the layer it sits in, and moving it to another layer is how you
change how it burns.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .objects import DocumentObject


@dataclass
class LaserParams:
    """What the laser does with a layer. Device-independent; the driver maps it onto its own encoding."""

    power: int = 60
    """Laser power, 1..100 %."""

    depth: int = 10
    """Burn depth, 1..100. The LP2 inverts this on the wire; that is the driver's business, not ours."""

    passes: int = 1
    """How often the job is repeated."""

    speed_mm_s: int = 0
    """Engraving speed in mm/s. 0 means "leave it to the device"."""

    dpi: float = 254.0
    """Resolution the layer is rasterised at when the job is built."""

    laser_nm: int = 450
    """Which laser burns the layer, by wavelength — 450 nm blue or 1064 nm infrared on an LP5.

    Named by wavelength rather than by a device's laser number so a document still means the same thing
    on another machine; the driver maps it onto its own encoding and refuses a laser the machine lacks.
    """

    frequency_khz: int = 26
    """Pulse frequency for a laser that takes one (the LP5's 1064 nm, 26–60 kHz). Ignored by others."""

    line_width_mm: float = 0.1
    """How wide a path is stroked when it is rasterised.

    A hairline burns much fainter than a filled area: neighbouring rows of a solid patch reinforce each
    other, a single-pixel line gets exactly one pass. Measured on paper at power 30 — a 0.1 mm line is
    barely visible where a filled square is solid black.
    """

    hatch_mm: float = 0.1
    """How far apart the lines are that fill a solid area on a vector machine.

    A galvo cannot darken an area, only sweep the spot across it, so a filled shape is burnt as parallel
    lines this far apart (:mod:`pyrograph.hatch`). Roughly the width the spot burns is what closes the
    area without going over it twice: wider leaves stripes, narrower costs time and heat. A raster device
    ignores this — it fills by darkening pixels.
    """

    hatch_angle: float = 0.0
    """Which way those lines run, in degrees. Zero is horizontal."""

    relief_slices: int = 10
    """Relief: how many slices the layer is cut in, so how many times the deepest (black) pixels are cut.

    The slices' thresholds are spread evenly from white to black, as in LightBurn's 3D Sliced mode
    (:func:`~pyrograph.relief.relief_depths`): a pixel of grey ``g`` is cut ``(255 − g) / 255 × slices``
    times, rounded. White is never cut, mid grey about half the time, and an image posterised to
    ``slices + 1`` levels gets one level per slice.
    """

    slice_height_mm: float = 0.01
    """Relief: how far the head moves down after each slice, in whole 0.01 mm (the lift's smallest step).
    Design Space's Slice Height, 0.01–1 mm. Zero keeps the head where it is, as LightBurn does on a galvo:
    the depth then comes from the passes alone."""

    slice_angle_step: float = 45.0
    """Relief: how far the scan direction turns from one slice to the next, in degrees, so the lines of
    successive slices cross instead of digging grooves. Design Space turns 45° per slice."""

    burn_as: str = "auto"
    """How the layer burns: one of :data:`BURN_AS`.

    ``auto`` is a vector job where the machine can run one: its outlines are traced and its filled shapes
    hatched (:mod:`pyrograph.hatch`). A layer holding an image is a raster job anyway, since a bitmap has
    no outline to follow. ``raster`` makes a layer of shapes and text a raster job too, darkening pixels
    the way the vendor software fills an area.

    ``relief`` makes the layer a deep engraving, cut in slices with the head stepping down between them
    (:mod:`pyrograph.relief`): the layer is drawn as for a raster, and the darker a pixel, the more slices
    cut it. An image in ``greyscale`` mode is a depth map; a dithered or thresholded one, and any shape or
    text, is cut to full depth where it is black.
    """


BURN_AS = ("auto", "raster", "relief")
"""The values :attr:`LaserParams.burn_as` can take."""


LAYER_COLOURS = ("#101010", "#e03131", "#2f9e44", "#f08c00", "#9c36b5", "#0c8599", "#c2255c", "#5c940d")
"""What new layers are drawn in, in order. The first is the ink every layer was drawn in before layers had
a colour, so an old document looks the same. Blue is left out: the canvas marks the selection in blue."""


@dataclass
class Layer:
    """A named group of objects sharing one set of laser parameters.

    The document's layers are also the job: engraving runs every visible layer in order, first to last,
    each as its own run on the machine.
    """

    name: str = "Layer"
    params: LaserParams = field(default_factory=LaserParams)
    visible: bool = True
    objects: list[DocumentObject] = field(default_factory=list)

    colour: str = LAYER_COLOURS[0]
    """How the layer's objects are drawn on the canvas, as ``#rrggbb``. Only for telling layers apart on
    screen: it says nothing about how they burn, and the SVG in a ``.pyg`` stays black."""
