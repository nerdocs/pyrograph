"""Bringing a bitmap file into a document: a photo, a scan, a logo exported as PNG.

The file's bytes go into the :class:`~pyrograph.document.ImageObject` unchanged — a JPEG stays a JPEG — and
nothing processed is stored next to them. How it burns (resolution, brightness, contrast, dither) is
worked out from those bytes whenever it is needed, so it can be changed at any time without losing anything.
"""

from __future__ import annotations

import io
from dataclasses import replace

from .commands import AddLayer, AddObject, Command, CommandGroup
from .document import Document
from .geometry import Rect, Transform
from .layer import LAYER_COLOURS, Layer
from .objects import ImageObject

MM_PER_INCH = 25.4

DEFAULT_SIZE_MM = 50.0
"""How long the longer side of an imported image is when its file doesn't say how big it is meant to be."""

IMAGE_FILES = "Images (*.png *.jpg *.jpeg *.bmp *.webp *.gif *.tif *.tiff)"
"""What the import dialog offers: the formats Pillow reads that people actually have images in."""


class BitmapImportError(ValueError):
    """The file is not an image Pillow can read."""


def _size_mm(data: bytes, area: Rect) -> tuple[float, float]:
    """The size an image is placed at: as its file says, if it says and that fits ``area``; otherwise
    :data:`DEFAULT_SIZE_MM` along the longer side, shrunk to fit."""
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data)) as image:
            dpi = image.info.get("dpi")
            image = ImageOps.exif_transpose(image)  # a phone photo's width is its height until turned
            width_px, height_px = image.size
    except Exception as error:
        raise BitmapImportError(f"not an image that can be read: {error}") from error
    if width_px <= 0 or height_px <= 0:
        raise BitmapImportError("the image has no pixels")
    if dpi and dpi[0] and dpi[0] >= 30:
        # The file says how big it is. 72 or 96 dpi is often just a default, which is why it only counts
        # when the result fits; a web image at 72 dpi would otherwise come in a third of a metre wide.
        width_mm, height_mm = width_px / dpi[0] * 25.4, height_px / (dpi[1] or dpi[0]) * 25.4
        if width_mm <= area.width and height_mm <= area.height:
            return width_mm, height_mm
    longest = min(DEFAULT_SIZE_MM, area.width, area.height)
    factor = longest / max(width_px, height_px)
    return width_px * factor, height_px * factor


def image_object(data: bytes, area: Rect, name: str = "") -> ImageObject:
    """An image object for encoded image ``data``, sized as :func:`_size_mm` says and centred in ``area``."""
    width_mm, height_mm = _size_mm(data, area)
    x = area.x + (area.width - width_mm) / 2
    y = area.y + (area.height - height_mm) / 2
    return ImageObject(
        name=name, data=data, width_mm=width_mm, height_mm=height_mm, transform=Transform.translate(x, y)
    )


def source_size(obj: ImageObject) -> tuple[int, int]:
    """The image's size in pixels, turned as its EXIF data says — the way it is placed and burnt."""
    from PIL import ImageOps

    with obj.pil_image() as image:
        return ImageOps.exif_transpose(image).size


def pixel_for_pixel(obj: ImageObject, dpi: float) -> Transform | None:
    """The change that makes each of the image's pixels exactly one dot at ``dpi`` and lines them up with
    the dot grid, to apply on top of its placement (:class:`~pyrograph.document.TransformObject`).

    For an image whose dots were decided elsewhere — a pre-dithered picture, pixel art, a depth map — and
    meant to burn without being resampled. The grid is the device's own, counted from the bed's origin, so
    two images placed this way line up with each other too. The image keeps its top-left corner, to the
    nearest dot, and any mirroring or quarter turn. ``None`` for an image turned by any other angle: its
    pixels cannot sit on the grid.
    """
    width_px, height_px = source_size(obj)
    # Source pixels → document millimetres, as render_image places them.
    placed = Transform.scale(obj.width_mm / width_px, obj.height_mm / height_px).then(obj.transform)
    tolerance = 1e-9 * max(abs(placed.a), abs(placed.b), abs(placed.c), abs(placed.d))
    if abs(placed.b) <= tolerance and abs(placed.c) <= tolerance:
        across, down = abs(placed.a), abs(placed.d)  # pixel columns run along x
    elif abs(placed.a) <= tolerance and abs(placed.d) <= tolerance:
        across, down = abs(placed.c), abs(placed.b)  # a quarter turn: pixel rows run along x
    else:
        return None
    dot = MM_PER_INCH / dpi
    box = obj.bounds()
    x = round(box.x / dot) * dot
    y = round(box.y / dot) * dot
    return (
        Transform.translate(-box.x, -box.y)
        .then(Transform.scale(dot / across, dot / down))
        .then(Transform.translate(x, y))
    )


def add_image(document: Document, obj: ImageObject, layer_index: int, layer_name: str = "Image") -> Command:
    """The edit that puts ``obj`` into ``document``: on the layer at ``layer_index`` if that holds nothing
    or only images, otherwise on a new layer after it.

    An image makes its layer burn as a raster, so dropping one onto a layer of outlines would turn them
    into rasters too — on an LP5 they would stop being traced. A layer of its own avoids that, with the
    current layer's laser settings as a starting point.
    """
    layers = document.layers
    if layers and 0 <= layer_index < len(layers):
        current = layers[layer_index]
        if all(isinstance(other, ImageObject) for other in current.objects):
            return AddObject(layer_index, obj)
        params = replace(current.params)
    else:
        params = None
    used = {layer.colour for layer in layers}
    colour = next((c for c in LAYER_COLOURS if c not in used), LAYER_COLOURS[len(used) % len(LAYER_COLOURS)])
    layer = Layer(name=layer_name, colour=colour)
    if params is not None:
        layer.params = params
    index = layer_index + 1 if layers and 0 <= layer_index < len(layers) else len(layers)
    return CommandGroup([AddLayer(layer, index), AddObject(index, obj)])
