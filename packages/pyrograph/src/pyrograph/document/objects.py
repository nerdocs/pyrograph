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

from .geometry import Path, Rect, Transform
from .skia import SegmentPen, solid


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

    ``data`` holds the *original* encoded image (PNG, JPEG, …), byte for byte as it entered the document, so
    a round trip through the file format is lossless. Nothing processed is ever stored: what burns is derived
    from this, the size and ``brightness``/``contrast``, at the layer's resolution, whenever it is needed.

    The two sizes are the rectangle *before* ``transform``, like every other object's local geometry. With
    the usual identity transform they are the size on the workpiece; an import that carries a scale in the
    transform is the exception, and :meth:`bounds` accounts for it either way.
    """

    data: bytes = b""
    width_mm: float = 0.0
    height_mm: float = 0.0
    brightness: float = 0.0
    """Shifts the image lighter (+) or darker (−) before it is dithered, −100…100."""

    contrast: float = 0.0
    """Stretches (+) or flattens (−) the image's tones around mid grey before it is dithered, −100…100."""

    mode: str = "dither"
    """How the image's greys become dots: one of :data:`IMAGE_MODES`.

    ``dither`` spreads dots to imitate the greys (Floyd–Steinberg), for photographs. ``threshold`` burns
    every pixel darker than :attr:`threshold` and nothing else, for an image whose dots were already decided
    elsewhere: a pre-dithered picture or crisp line art. It is resampled nearest-neighbour, so placed one
    source pixel per dot (:func:`~pyrograph.document.bitmap.pixel_for_pixel`) it burns exactly as drawn.
    """

    threshold: int = 128
    """In ``threshold`` mode, pixels darker than this burn (0…255). Design Space's "Black" mode uses 128."""

    def local_path(self) -> Path:
        return Path.rect(0.0, 0.0, self.width_mm, self.height_mm)

    def pil_image(self):
        """Decode ``data``. Only the rasteriser needs this — the model itself stays image-library free."""
        import io

        from PIL import Image

        return Image.open(io.BytesIO(self.data))

    def grey_image(self):
        """The image as it should be read for burning: turned as its EXIF data says, transparency on white,
        greyscale, brightness and contrast applied."""
        from laserpecker.imaging import levels_table
        from PIL import Image, ImageOps

        image = ImageOps.exif_transpose(self.pil_image())
        if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
            # Transparent means "not there", which for a laser is white, not the black under the alpha.
            image = image.convert("RGBA")
            white = Image.new("RGBA", image.size, (255, 255, 255, 255))
            image = Image.alpha_composite(white, image)
        grey = image.convert("L")
        if self.brightness or self.contrast:
            grey = grey.point(levels_table(self.brightness, self.contrast))
        return grey

    def file_extension(self) -> str:
        """The extension that matches ``data``'s own format, for the file it is stored in."""
        return image_extension(self.data)


IMAGE_MODES = ("dither", "threshold")
"""The values :attr:`ImageObject.mode` can take."""


_EXTENSIONS = {"PNG": "png", "JPEG": "jpg", "BMP": "bmp", "WEBP": "webp", "GIF": "gif", "TIFF": "tif"}


def image_extension(data: bytes) -> str:
    """The usual extension for encoded image ``data``; ``png`` for anything not recognised."""
    import io

    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as image:
            return _EXTENSIONS.get(image.format or "", "png")
    except Exception:
        return "png"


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
                pen = SegmentPen(scale, pen_x + position.x_offset * scale, -position.y_offset * scale, flip=True)
                font.draw_glyph_with_pen(info.codepoint, pen)
                segments += pen.segments
            pen_x += position.x_advance * scale
        return Path(solid(segments))
