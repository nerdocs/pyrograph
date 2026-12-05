"""The things a document is made of.

Two rules hold for every object here, and both are easy to violate later:

1. **An object stores its source, never a device-ready derivative.** ``ImageObject`` keeps the original
   bitmap; dithering depends on DPI and target size and therefore belongs to job creation. Otherwise
   resizing an object would degrade it a little more each time.
2. **Objects do not know the device.** No pixels, no DPI, no ``px`` byte — millimetres only.
"""

from __future__ import annotations

import copy
import functools
import math
import uuid
from dataclasses import dataclass, field

from .geometry import Close, CubicTo, LineTo, MoveTo, Path, Point, Rect, Transform


def new_id() -> str:
    """A document-unique identifier, usable verbatim as an XML ``id``."""
    return "o" + uuid.uuid4().hex[:12]


@dataclass
class DocumentObject:
    """Base class: identity, placement and edit state. Geometry comes from the subclasses."""

    id: str = field(default_factory=new_id)
    name: str = ""
    transform: Transform = field(default_factory=Transform)
    locked: bool = False

    stroke_width_mm: float | None = None
    """How wide this object's outline burns. ``None`` means the layer decides.

    An SVG carries its own stroke width, and it is part of the drawing: an icon drawn with a heavy stroke
    stays heavy when it is scaled up. Objects that are not stroked — a bitmap — ignore this.
    """

    fill: bool = False
    """Burn the enclosed area, not just the outline.

    A QR code is nothing but filled squares, and a glyph is a filled shape too. Subpaths are combined with
    the even-odd rule, which is what puts the hole into an "o". Objects without an outline — a bitmap —
    ignore this.
    """

    def clone(self) -> "DocumentObject":
        """A deep copy under a new identity. What copy/paste and duplicate are made of."""
        duplicate = copy.deepcopy(self)
        duplicate.id = new_id()
        return duplicate

    def local_path(self) -> Path:
        """The object's outline in its own coordinate system, before ``transform``."""
        raise NotImplementedError

    def bounds(self) -> Rect:
        """The bounding box in document millimetres, after ``transform``."""
        return self.local_path().transformed(self.transform).bounds()


@dataclass
class PathObject(DocumentObject):
    """A vector outline. Kept as a path; rasterising happens when the job is built."""

    path: Path = field(default_factory=Path)

    def local_path(self) -> Path:
        return self.path


@dataclass
class ImageObject(DocumentObject):
    """A bitmap placed on a rectangle of ``width_mm`` × ``height_mm``.

    ``data`` holds the *original* encoded image (PNG), byte for byte as it entered the document, so a
    round trip through the file format is lossless.

    The two sizes are the rectangle *before* ``transform``, like every other object's local geometry. With
    the usual identity transform they are the size on the workpiece; an import that carries a scale in the
    transform is the exception, and :meth:`bounds` accounts for it either way.
    """

    data: bytes = b""
    width_mm: float = 0.0
    height_mm: float = 0.0

    def local_path(self) -> Path:
        return Path.rect(0.0, 0.0, self.width_mm, self.height_mm)

    def pil_image(self):
        """Decode ``data``. Only the rasteriser needs this — the model itself stays image-library free."""
        import io

        from PIL import Image

        return Image.open(io.BytesIO(self.data))


SYNTHETIC_EM_PER_WEIGHT = 0.055 / 300
"""How much a synthetic weight step grows a glyph's outline, in em per weight unit.

Measured on the 'l' of two families with real regular (400) and bold (700) files: the stem is 0.049 em
wider in Liberation Sans and 0.063 em wider in Noto Sans. Taking the middle makes 700 on a regular file
look about as heavy as the family's own bold.
"""


@dataclass(frozen=True)
class FontWeights:
    """What a font file says about weight: its own, and the range of its weight axis if it has one."""

    own: float
    """The weight the file draws at untouched: the axis default for a variable font, else OS/2's class."""

    axis: tuple[float, float] | None = None
    """``(lightest, heaviest)`` a variable font can draw for real, or ``None`` for a static font."""


@functools.lru_cache(maxsize=64)
def font_weights(font_path: str) -> FontWeights:
    """The weights of a font file. Cached: it is asked on every redraw."""
    from fontTools.ttLib import TTFont

    font = TTFont(font_path, fontNumber=0, lazy=True)
    try:
        own = float(font["OS/2"].usWeightClass) if "OS/2" in font else 400.0
        if "fvar" in font:
            for axis in font["fvar"].axes:
                if axis.axisTag == "wght":
                    return FontWeights(own=axis.defaultValue, axis=(axis.minValue, axis.maxValue))
        return FontWeights(own=own)
    finally:
        font.close()


@functools.lru_cache(maxsize=64)
def _hb_face(font_path: str):
    import uharfbuzz as hb

    return hb.Face(hb.Blob.from_file_path(font_path))


class _PathPen:
    """Collects an outline as path segments, from a fontTools-style pen's calls.

    Scales by ``scale`` and moves by ``(dx, dy)``; with ``flip`` it also turns a font's y-up axis into
    the document's y-down one. TrueType's quadratic curves become cubics on the way, since the document's
    paths only hold cubics.
    """

    def __init__(self, scale: float = 1.0, dx: float = 0.0, dy: float = 0.0, flip: bool = False) -> None:
        self.segments: list = []
        self._scale, self._dx, self._dy = scale, dx, dy
        self._flip = -1.0 if flip else 1.0
        self._current = (0.0, 0.0)

    def _p(self, x: float, y: float) -> Point:
        return Point(x * self._scale + self._dx, self._flip * y * self._scale + self._dy)

    def moveTo(self, pt) -> None:
        self.segments.append(MoveTo(self._p(*pt)))
        self._current = pt

    def lineTo(self, pt) -> None:
        self.segments.append(LineTo(self._p(*pt)))
        self._current = pt

    def qCurveTo(self, *points) -> None:
        """One or more quadratic curves, TrueType style: several control points in a row have an implied
        on-curve point halfway between each pair, and the last point is on the curve."""
        *controls, end = points
        for index, (qx, qy) in enumerate(controls):
            if index + 1 < len(controls):
                nx, ny = controls[index + 1]
                x, y = (qx + nx) / 2, (qy + ny) / 2
            else:
                x, y = end
            x0, y0 = self._current
            c1 = (x0 + 2 / 3 * (qx - x0), y0 + 2 / 3 * (qy - y0))
            c2 = (x + 2 / 3 * (qx - x), y + 2 / 3 * (qy - y))
            self.segments.append(CubicTo(self._p(*c1), self._p(*c2), self._p(x, y)))
            self._current = (x, y)
        if not controls:
            self.lineTo(end)

    def curveTo(self, c1, c2, pt) -> None:
        self.segments.append(CubicTo(self._p(*c1), self._p(*c2), self._p(*pt)))
        self._current = pt

    def closePath(self) -> None:
        self.segments.append(Close())

    def endPath(self) -> None:
        pass


def _solid(segments: list) -> list:
    """The area ``segments`` cover under the non-zero rule, as clean outlines that read the same even-odd.

    Fonts are drawn to be filled non-zero, and many build a glyph from overlapping pieces: a variable font
    nearly always, and a synthetic weight makes sharp joins overlap themselves. The document fills even-odd
    everywhere (the rasteriser, hatching, the SVG), which turns each overlap into a hole. Merging the
    pieces with Skia's path operations removes the overlaps and keeps the curves. The same goes for
    letters that touch, under a heavy weight or a tight letter spacing: they become one shape.
    """
    import pathops

    if not segments:
        return segments
    merged = pathops.Path(fillType=pathops.FillType.WINDING)
    pen = merged.getPen()
    open_contour = False
    for segment in segments:
        if isinstance(segment, MoveTo):
            if open_contour:
                pen.closePath()
            pen.moveTo((segment.point.x, segment.point.y))
            open_contour = True
        elif isinstance(segment, LineTo):
            pen.lineTo((segment.point.x, segment.point.y))
        elif isinstance(segment, CubicTo):
            pen.curveTo(
                (segment.control1.x, segment.control1.y),
                (segment.control2.x, segment.control2.y),
                (segment.point.x, segment.point.y),
            )
        elif isinstance(segment, Close):
            pen.closePath()
            open_contour = False
    if open_contour:
        pen.closePath()
    merged.simplify(fix_winding=True)
    collected = _PathPen()
    merged.draw(collected)
    return collected.segments


@dataclass
class TextObject(DocumentObject):
    """A line of text with a font file. Converts to a path on demand.

    ``font_path`` names a font file on disk; there is no lookup by family name, because that needs a font
    database and belongs to the GUI. The baseline sits at y = 0, the text starts at x = 0.

    The text is laid out by HarfBuzz: kerning, ligatures and scripts that need shaping come out as the
    font intends, and weight and slant can be set on any font (:attr:`weight`, :attr:`slant_deg`).
    """

    text: str = ""
    font_path: str = ""
    size_mm: float = 10.0

    letter_spacing_mm: float = 0.0
    """Extra room between neighbouring characters, on top of the font's own advance. Negative tightens."""

    weight: float | None = None
    """How heavy the text is drawn, on the usual 100 (thin) to 900 (black) scale. ``None`` draws the font
    file as it is.

    A variable font is drawn at that point of its own weight axis, which is the type designer's real
    weight. Any other font is drawn synthetically: every outline grows or shrinks by
    :data:`SYNTHETIC_EM_PER_WEIGHT` for each unit away from the file's own weight, so 700 on a regular
    file is about as heavy as the family's bold. Synthetic weight makes the text a little taller or
    shorter as well (about 0.3 mm on 10 mm text at 700 on a regular file): growing an outline grows it in every direction.
    """

    slant_deg: float = 0.0
    """Synthetic slant, in degrees from upright; positive leans right. For a family without an italic."""

    fill: bool = True
    """Glyphs are areas, not outlines — engraving only their contour reads as a hollow font."""

    def local_path(self) -> Path:
        return self.to_path()

    def to_path(self) -> Path:
        """Convert the text to glyph outlines, scaled so that one em equals ``size_mm``."""
        import uharfbuzz as hb

        if not self.text:
            return Path()

        face = _hb_face(self.font_path)
        font = hb.Font(face)
        if self.weight is not None:
            weights = font_weights(self.font_path)
            if weights.axis is not None:
                low, high = weights.axis
                font.set_variations({"wght": min(max(self.weight, low), high)})
            else:
                grow = (self.weight - weights.own) * SYNTHETIC_EM_PER_WEIGHT
                if grow:
                    # Vertically by half: a real bold thickens stems more than horizontal bars, and it
                    # keeps its cap height, which full vertical growth would raise by the whole amount.
                    # Not in place: the advance grows with the glyph, so letters keep their distance.
                    font.synthetic_bold = (grow, grow / 2, False)
        if self.slant_deg:
            font.synthetic_slant = math.tan(math.radians(self.slant_deg))

        buffer = hb.Buffer()
        buffer.add_str(self.text)
        buffer.guess_segment_properties()
        hb.shape(font, buffer)

        scale = self.size_mm / face.upem
        segments: list = []
        pen_x = 0.0
        for index, (info, position) in enumerate(zip(buffer.glyph_infos, buffer.glyph_positions)):
            if index:
                pen_x += self.letter_spacing_mm  # between glyphs only, so the text still starts at x = 0
            if info.codepoint:  # glyph 0 is the font's "missing" box; leave a gap rather than draw it
                pen = _PathPen(scale, pen_x + position.x_offset * scale, -position.y_offset * scale, flip=True)
                font.draw_glyph_with_pen(info.codepoint, pen)
                segments += pen.segments
            pen_x += position.x_advance * scale
        return Path(_solid(segments))
