"""Turning a layer of the document into something a laser can run.

This is the one place where millimetres become pixels. The document knows nothing about DPI; the device
knows nothing about documents. Here the layer's DPI decides the raster size, the layer's bounding box
decides the origin, and the layer's parameters ride along unchanged.

Two outputs exist, because the two device families want opposite things. An LP2's native format *is* the
raster, so a path gets stroked into pixels. A galvo has no raster format at all and wants the paths
themselves. Neither is a conversion of the other, so both are built from the document rather than one
from the other.

The LP2 still cannot take vectors — its line/fill command (`0x40`) is undecoded (``TODO.md``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

from laserpecker.imaging import Raster, dither_image, levels_table, pack_bits

from .document import Document, ImageObject, LaserParams, Point, Rect, Transform
from .hatch import hatch

MM_PER_INCH = 25.4


@dataclass
class RasterJob:
    """A bitmap plus where it goes and how it should burn."""

    raster: Raster
    x_mm: float
    y_mm: float
    dpi: float
    params: LaserParams
    greys: bool = False
    """The pixels are greys, each a share of the layer's power, rather than only 0 (burn) and 255 (skip):
    the layer holds a ``greyscale`` image. Only a machine with
    :attr:`~pyrograph.devices.DeviceProfile.grey_raster` can burn one."""

    @property
    def x_px(self) -> int:
        """The origin in device pixels — what the raster header calls ``nx``."""
        return max(0, int(_on_grid(self.x_mm * self.dpi / MM_PER_INCH)))

    @property
    def y_px(self) -> int:
        return max(0, int(_on_grid(self.y_mm * self.dpi / MM_PER_INCH)))

    def shifted(self, dx: float, dy: float) -> "RasterJob":
        """The same job placed ``dx``, ``dy`` mm further on — to cancel a laser's offset."""
        return replace(self, x_mm=self.x_mm + dx, y_mm=self.y_mm + dy)


@dataclass
class VectorJob:
    """Flattened outlines in document millimetres, plus how they should burn.

    Curves are already gone — a galvo moves in straight segments between two points, so the flattening
    has to happen somewhere and doing it here keeps the driver free of geometry.
    """

    polylines: list[list[Point]]
    bounds: Rect
    params: LaserParams

    skipped: list[str] = field(default_factory=list)
    """What could not be expressed as an outline, by object name. See :func:`build_vector_job`."""

    def shifted(self, dx: float, dy: float) -> "VectorJob":
        """The same job placed ``dx``, ``dy`` mm further on — to cancel a laser's offset."""
        return replace(
            self,
            polylines=[[Point(p.x + dx, p.y + dy) for p in line] for line in self.polylines],
            bounds=Rect(self.bounds.x + dx, self.bounds.y + dy, self.bounds.width, self.bounds.height),
        )


def _stroke_width_mm(obj, layer) -> float:
    """How wide this object burns: its own width if it has one, else the layer's.

    A filled object without a width of its own is not stroked at all — the same as SVG's ``stroke: none``.
    Adding the layer's outline to a filled shape would fatten every QR module by a line width.
    """
    if isinstance(obj, ImageObject):
        return 0.0
    if obj.stroke_width_mm is not None:
        return obj.stroke_width_mm
    return 0.0 if obj.fill else layer.params.line_width_mm


def _fill_mask(size: tuple[int, int], lines: list[list]) -> "object":
    """A mask of the area enclosed by ``lines``, combined with the even-odd rule.

    Even-odd is what gives an "o" its hole and a QR code its light modules: a subpath inside another one
    cuts the area away instead of adding to it. Each subpath is drawn in its own bounding box and XORed
    into the mask, so a code made of four hundred small squares does not cost four hundred full-size
    images.
    """
    from PIL import Image, ImageChops, ImageDraw

    mask = Image.new("1", size, 0)
    for line in lines:
        if len(line) < 3:
            continue
        xs = [p.x for p in line]
        ys = [p.y for p in line]
        left, top = max(0, int(min(xs)) - 1), max(0, int(min(ys)) - 1)
        right, bottom = min(size[0], int(max(xs)) + 2), min(size[1], int(max(ys)) + 2)
        if right <= left or bottom <= top:
            continue
        piece = Image.new("1", (right - left, bottom - top), 0)
        ImageDraw.Draw(piece).polygon([(p.x - left, p.y - top) for p in line], fill=1)
        box = (left, top, right, bottom)
        mask.paste(ImageChops.logical_xor(mask.crop(box), piece), box)
    return mask


def _stroke(draw, points: list[tuple[float, float]], width_px: int) -> None:
    """Draw a polyline with round joints and round caps.

    Pillow's own ``joint="curve"`` rasterises the joints slightly differently from the line itself, which
    leaves notches along a wide outline, and it has no caps at all. Both matter here: SVG icon sets draw a
    dot as a zero-length segment (``<line x1="10" x2="10.01">``) that exists only because of a round cap,
    and without one the dot disappears.

    Round rather than SVG's default butt cap: the difference is half a line width, while the failure mode
    of a butt cap is losing a dot entirely.
    """
    draw.line(points, fill=0, width=width_px)
    if width_px <= 2:
        return  # a thin line needs no help; the joints are a pixel wide
    radius = width_px / 2
    for x, y in points:
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=0)


def layer_box(layer) -> Rect | None:
    """The area a layer's raster covers: its objects' bounds, grown by half of each stroke's width.

    A stroke straddles the path, so the ink reaches half a line width beyond the geometry. Ignoring that
    clips the outer half of every outline — and gives a dot no area at all. ``None`` for nothing to burn.
    """
    box = None
    for obj in layer.objects:
        inked = obj.bounds().grown(_stroke_width_mm(obj, layer) / 2)
        box = inked if box is None else box.union(inked)
    if box is None or box.width <= 0 or box.height <= 0:
        return None
    return box


def _on_grid(value: float) -> float:
    """``value`` with float noise removed, so an edge that lies on a pixel boundary is floored or ceiled
    onto that boundary and not the next one. An image placed one pixel per dot would otherwise gain a
    blank row or column whenever ``29.999999999`` stood for 30."""
    return round(value, 6)


def grey_image(obj: ImageObject, levels: bool = True):
    """``obj``'s bitmap as it is read for burning: turned as its EXIF data says, transparency on white,
    greyscale, brightness and contrast applied unless ``levels`` is false."""
    from PIL import Image, ImageOps

    image = ImageOps.exif_transpose(obj.pil_image())
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        # Transparent means "not there", which for a laser is white, not the black under the alpha.
        image = image.convert("RGBA")
        white = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(white, image)
    grey = image.convert("L")
    if levels and (obj.brightness or obj.contrast):
        grey = grey.point(levels_table(obj.brightness, obj.contrast))
    return grey


def render_image(obj: ImageObject, box: Rect, dpi: float):
    """One image as it burns: placed, adjusted and turned into dots on the pixel grid of a layer covering
    ``box``.

    Returns ``(x, y, image)``: an ``L`` image of 0 (burn) / 255 (skip) and where its top-left pixel sits in
    that layer's raster. The job pastes it there, and the canvas draws the very same pixels, so what the
    canvas shows is what burns. The image becomes dots on its own, before anything else in the layer is
    drawn over it: strokes and fills are black and white already.

    How depends on :attr:`~pyrograph.document.ImageObject.mode`. ``dither`` resamples bicubic, which keeps
    a photograph's tones, and dithers. ``threshold`` resamples nearest-neighbour, the way Design Space
    resamples every image, so no pixel is invented: placed one source pixel per dot it burns exactly as
    drawn, and scaled it keeps hard edges instead of smearing them into greys for the threshold to cut.
    ``greyscale`` resamples nearest-neighbour too and returns the greys themselves: on a relief layer
    they are depths, which :func:`~pyrograph.relief.relief_depths` reads. Brightness and contrast apply in
    every mode; at 0 they leave the greys exactly as they are.
    """
    from PIL import Image

    scale = dpi / MM_PER_INCH
    bounds = obj.bounds()
    x0 = max(0, math.floor(_on_grid((bounds.x - box.x) * scale)))
    y0 = max(0, math.floor(_on_grid((bounds.y - box.y) * scale)))
    x1 = max(x0 + 1, math.ceil(_on_grid((bounds.right - box.x) * scale)))
    y1 = max(y0 + 1, math.ceil(_on_grid((bounds.bottom - box.y) * scale)))
    exact = obj.mode in ("threshold", "greyscale")
    source = grey_image(obj)
    pixels_to_mm = Transform.scale(obj.width_mm / source.width, obj.height_mm / source.height)
    # Source pixels → document millimetres → this region's pixels; Pillow wants the way back.
    to_region = Transform.translate(-box.x, -box.y).then(Transform.scale(scale)).then(Transform.translate(-x0, -y0))
    back = pixels_to_mm.then(obj.transform).then(to_region).inverse()
    placed = source.transform(
        (x1 - x0, y1 - y0),
        Image.AFFINE,
        (back.a, back.c, back.e, back.b, back.d, back.f),
        resample=Image.Resampling.NEAREST if exact else Image.Resampling.BICUBIC,
        fillcolor=255,
    )
    if obj.mode == "greyscale":
        return x0, y0, placed
    if exact:
        limit = obj.threshold
        return x0, y0, placed.point(lambda value: 0 if value < limit else 255)
    return x0, y0, dither_image(placed)


def layer_canvas(layer, box: Rect):
    """Everything on ``layer`` drawn on its pixel grid, covering ``box``: each image as
    :func:`render_image` gives it, then the paths over it, stroked at their own ``stroke_width_mm`` or the
    layer's ``line_width_mm`` and filled where asked, in black. An ``L`` image, 255 where nothing is."""
    from PIL import Image, ImageChops, ImageDraw

    scale = layer.params.dpi / MM_PER_INCH
    width_px = max(1, round(box.width * scale))
    height_px = max(1, round(box.height * scale))
    # Document millimetres → canvas pixels.
    to_canvas = Transform.translate(-box.x, -box.y).then(Transform.scale(scale))

    canvas = Image.new("L", (width_px, height_px), 255)  # 255 = untouched
    for obj in layer.objects:
        if isinstance(obj, ImageObject):
            x0, y0, dots = render_image(obj, box, layer.params.dpi)
            # Darker of what is there and the dots, over the image's own region only. Where the region
            # overhangs the canvas, the crop pads with black, which the paste then clips away.
            under = canvas.crop((x0, y0, x0 + dots.width, y0 + dots.height))
            canvas.paste(ImageChops.darker(under, dots), (x0, y0))
    draw = ImageDraw.Draw(canvas)
    for obj in layer.objects:
        if isinstance(obj, ImageObject):
            continue
        placement = obj.transform.then(to_canvas)
        lines = obj.local_path().transformed(placement).polylines()
        if obj.fill:
            canvas.paste(0, None, _fill_mask(canvas.size, lines))
        width_mm = _stroke_width_mm(obj, layer)
        if width_mm > 0:
            stroke_px = max(1, round(width_mm * scale))
            for line in lines:
                _stroke(draw, [(p.x, p.y) for p in line], stroke_px)
    return canvas


def build_raster_job(
    document: Document,
    layer_index: int,
    packed: bool = False,
    inverse: bool = False,
) -> RasterJob | None:
    """Rasterise one layer at its own DPI. Returns ``None`` if the layer holds nothing to burn.

    Images are turned into dots one by one (:func:`render_image`); paths are stroked at their own
    ``stroke_width_mm``, or at the layer's ``line_width_mm`` where they carry none, and filled where asked.
    A ``greyscale`` image keeps its greys, and so does the job (:attr:`RasterJob.greys`): everything else
    on the layer is 0 or 255 already. Such a raster can't be packed, one bit per pixel.
    """
    from PIL import ImageOps

    layer = document.layers[layer_index]
    greys = has_greys(layer)
    if greys and packed:
        raise ValueError(f"layer {layer.name!r} holds a greyscale image: its greys don't fit one bit per pixel")
    box = layer_box(layer)
    if box is None:
        return None
    canvas = layer_canvas(layer, box)
    width_px, height_px = canvas.size
    if not greys:
        canvas = canvas.point(lambda value: 0 if value < 128 else 255)
    if inverse:
        canvas = ImageOps.invert(canvas)
    pixels = list(canvas.tobytes())
    payload = pack_bits(pixels, width_px, height_px) if packed else bytes(pixels)
    return RasterJob(
        raster=Raster(width=width_px, height=height_px, payload=payload, packed=packed),
        x_mm=box.x,
        y_mm=box.y,
        dpi=layer.params.dpi,
        params=layer.params,
        greys=greys,
    )


def wants_raster(layer) -> bool:
    """Whether a layer has to be burnt as a bitmap where the machine offers both: it is set to raster
    (:attr:`LaserParams.burn_as`), or left to decide and holds an image, which has no outline to follow.

    A relief layer (:func:`is_relief`) is neither: it is cut in slices of traced lines."""
    if layer.params.burn_as == "auto":
        return any(isinstance(obj, ImageObject) for obj in layer.objects)
    return layer.params.burn_as == "raster"


def is_relief(layer) -> bool:
    """Whether ``layer`` is a deep engraving (:mod:`pyrograph.relief`)."""
    return layer.params.burn_as == "relief"


def has_greys(layer) -> bool:
    """Whether ``layer`` holds an image that keeps its greys (``greyscale`` mode) rather than turning them
    into dots."""
    return any(isinstance(obj, ImageObject) and obj.mode == "greyscale" for obj in layer.objects)


def _distance2(a: Point, b: Point) -> float:
    return (a.x - b.x) ** 2 + (a.y - b.y) ** 2


def _reversed(group: list[list[Point]]) -> list[list[Point]]:
    return [list(reversed(line)) for line in reversed(group)]


def order_groups(groups: list[list[list[Point]]], start: Point = Point(0.0, 0.0)) -> list[list[Point]]:
    """Put groups of polylines in an order that keeps the laser-off jumps short, and flatten them.

    Greedy nearest neighbour: from where the spot is, take the group whose start or end is closest, run
    it forwards or backwards accordingly, and go on from its end. A group stays together and in its own
    order, because a hatch is already a back-and-forth sweep that only needs entering from the near side.
    The vendor software orders its paths too; without it the head criss-crosses the bed between shapes.
    """
    remaining = [group for group in groups if group and group[0]]
    ordered: list[list[Point]] = []
    here = start
    while remaining:
        best, flip, best_d = 0, False, float("inf")
        for index, group in enumerate(remaining):
            d_start = _distance2(here, group[0][0])
            d_end = _distance2(here, group[-1][-1])
            if d_start < best_d:
                best, flip, best_d = index, False, d_start
            if d_end < best_d:
                best, flip, best_d = index, True, d_end
        group = remaining.pop(best)
        if flip:
            group = _reversed(group)
        ordered.extend(group)
        here = group[-1][-1]
    return ordered


def frame_outlines(document: Document, steps: int = 16) -> list[list[Point]]:
    """What an outline frame traces: every object in a visible layer as it is drawn — a shape or a text
    along its outline, an image (raster or relief) as its box, turned with it — in device millimetres.

    The same layers :meth:`Document.bounds` counts, so an outline frame shows what a box frame boxes. Fills
    are not hatched: a frame shows where the edges land. Ordered to keep the jumps between them short.
    """
    groups = []
    for layer in document.layers:
        if not layer.visible:
            continue
        for obj in layer.objects:
            lines = obj.local_path().transformed(obj.transform).polylines(steps)
            if lines:
                groups.append(lines)
    return order_groups(groups)


def build_vector_job(document: Document, layer_index: int, steps: int = 16) -> VectorJob | None:
    """Flatten one layer to outlines. Returns ``None`` if the layer holds nothing a vector device can run.

    A filled shape is swept with hatch lines (:mod:`pyrograph.hatch`), because a vector machine cannot
    darken an area — it can only run the spot across it. The outline is burnt as well where the object
    has one.

    One thing a document can express has no vector equivalent at all: a **bitmap**, which has no outline
    to follow. It is named in :attr:`VectorJob.skipped` rather than dropped in silence.
    """
    layer = document.layers[layer_index]
    groups: list[list[list[Point]]] = []
    skipped: list[str] = []
    box = None
    for obj in layer.objects:
        label = obj.name or type(obj).__name__
        if isinstance(obj, ImageObject):
            skipped.append(f"{label} (bitmap)")
            continue
        lines = obj.local_path().transformed(obj.transform).polylines(steps)
        if not lines:
            continue
        filled = obj.fill and layer.params.hatch_mm > 0
        if obj.fill and not filled:
            # Hatching switched off leaves the shape hollow. Burning its outline is better than burning
            # nothing at all, but it is not what the document says, so it is reported.
            skipped.append(f"{label} (fill, outline only — hatch spacing is zero)")
        if filled:
            groups.append(hatch(lines, layer.params.hatch_mm, layer.params.hatch_angle))
        if not filled or _stroke_width_mm(obj, layer) > 0:
            # A hatched shape without a stroke of its own is not outlined, the same rule the rasteriser
            # follows — otherwise every QR module grows by a line width.
            groups.extend([line] for line in lines)
        box = obj.bounds() if box is None else box.union(obj.bounds())

    polylines = order_groups(groups)
    if not polylines or box is None:
        return None
    return VectorJob(polylines=polylines, bounds=box, params=layer.params, skipped=skipped)
