"""The document model — geometry, objects, layers, undo and the ``.pyg`` file format.

Nothing in here imports Qt or talks to a device. That is deliberate: the model stays testable without
hardware, and a later GUI change touches nothing below it.
"""

from .commands import (
    AddLayer,
    AddObject,
    Command,
    CommandGroup,
    MoveLayer,
    MoveObject,
    RemoveLayer,
    RemoveObject,
    SetLayerFields,
    SetLayerParams,
    SetLayerVisible,
    SetObjectFields,
    TransformObject,
    UndoStack,
)
from .bitmap import IMAGE_FILES, BitmapImportError, add_image, image_object, pixel_for_pixel, source_size
from .document import Document
from .geometry import Close, CubicTo, LineTo, MoveTo, Path, Point, Rect, Transform
from .layer import BURN_AS, LAYER_COLOURS, LaserParams, Layer
from .objects import IMAGE_MODES, DocumentObject, FontWeights, ImageObject, PathObject, TextObject, font_weights, new_id
from .serialize import PygLoad, load_pyg, save_pyg
from .svg import SvgImport, SvgImportError, import_svg

__all__ = [
    "BURN_AS",
    "IMAGE_FILES",
    "IMAGE_MODES",
    "LAYER_COLOURS",
    "BitmapImportError",
    "add_image",
    "image_object",
    "pixel_for_pixel",
    "source_size",
    "AddLayer",
    "AddObject",
    "Close",
    "Command",
    "CommandGroup",
    "CubicTo",
    "Document",
    "DocumentObject",
    "FontWeights",
    "ImageObject",
    "LaserParams",
    "Layer",
    "LineTo",
    "MoveLayer",
    "MoveObject",
    "MoveTo",
    "Path",
    "PathObject",
    "Point",
    "PygLoad",
    "Rect",
    "RemoveLayer",
    "RemoveObject",
    "SetLayerFields",
    "SetLayerParams",
    "SetLayerVisible",
    "SetObjectFields",
    "SvgImport",
    "SvgImportError",
    "TextObject",
    "Transform",
    "TransformObject",
    "UndoStack",
    "font_weights",
    "import_svg",
    "load_pyg",
    "new_id",
    "save_pyg",
]
