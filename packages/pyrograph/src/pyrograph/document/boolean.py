"""Union, subtract, intersect and exclude: shapes combined into one, as in a drawing program.

The four operations of Inkscape's Path menu, done by Skia (:mod:`pyrograph.document.skia`), which keeps
curves as curves. They exist for what the laser should do where shapes overlap, and that is the designer's
call: two filled squares that overlap burn the overlap twice when left as they are, once after a union.
Knockout text is a subtraction: a filled plate minus the text on it leaves the letters unburnt.

The objects are combined in their stacking order, bottom first, which only matters for subtracting: the
bottom-most object is the one cut, everything above it is the cutter. The result is a single path that
takes the bottom object's place, layer and settings; the originals go, all as one undo step.

Each object is read with the document's own fill rule (even-odd), so the counter of an "o" is already a
hole going in. Only areas can be combined: a bitmap has no outline, and an open line encloses nothing, so
both are refused rather than silently dropped.
"""

from __future__ import annotations

from enum import Enum

from .commands import AddObject, Command, CommandGroup, RemoveObject
from .document import Document
from .geometry import Close, MoveTo, Path
from .objects import DocumentObject, ImageObject, PathObject, TextObject
from .skia import from_skia, to_skia


class Operation(Enum):
    UNION = "union"
    SUBTRACT = "subtract"
    INTERSECT = "intersect"
    EXCLUDE = "exclude"


LABELS = {
    Operation.UNION: "Union",
    Operation.SUBTRACT: "Subtract",
    Operation.INTERSECT: "Intersect",
    Operation.EXCLUDE: "Exclude",
}


class CombineError(ValueError):
    """The selection cannot be combined; the message says why, in words for the user."""


def _is_closed(path: Path) -> bool:
    """Whether every subpath is closed. An open one (a line, a polyline) has no inside to combine."""
    open_subpath = False
    for segment in path.segments:
        if isinstance(segment, MoveTo):
            if open_subpath:
                return False
            open_subpath = True
        elif isinstance(segment, Close):
            open_subpath = False
    return not open_subpath


def check(objects: list[DocumentObject]) -> None:
    """Raise :class:`CombineError` unless these objects can be combined."""
    if len(objects) < 2:
        raise CombineError("Select at least two shapes to combine.")
    for obj in objects:
        label = obj.name or type(obj).__name__
        if isinstance(obj, ImageObject):
            raise CombineError(f"{label} is a bitmap, which has no outline to combine.")
        if not _is_closed(obj.local_path()):
            raise CombineError(f"{label} is an open line, which encloses no area. Close it or leave it out.")


def stacking_order(document: Document, ids: list[str]) -> list[str]:
    """``ids`` from the bottom of the stack to the top: by layer, then by position in the layer."""
    return sorted(ids, key=document.find)


def combine(document: Document, ids: list[str], operation: Operation) -> tuple[Command, PathObject]:
    """The command that replaces the objects ``ids`` by their combination, and the new object.

    Raises :class:`CombineError` when the selection cannot be combined. The result can be empty (two shapes
    that do not meet, intersected); it is returned all the same, and the caller decides what to say.
    """
    import pathops

    ordered = stacking_order(document, ids)
    objects = [document.object(i) for i in ordered]
    check(objects)

    shapes = [to_skia(obj.local_path().transformed(obj.transform).segments) for obj in objects]
    op = {
        Operation.UNION: pathops.PathOp.UNION,
        Operation.SUBTRACT: pathops.PathOp.DIFFERENCE,
        Operation.INTERSECT: pathops.PathOp.INTERSECTION,
        Operation.EXCLUDE: pathops.PathOp.XOR,
    }[operation]
    if operation is Operation.SUBTRACT:
        # The bottom shape minus the union of everything above it.
        cutter = shapes[1]
        for shape in shapes[2:]:
            cutter = pathops.op(cutter, shape, pathops.PathOp.UNION)
        result = pathops.op(shapes[0], cutter, op)
    else:
        result = shapes[0]
        for shape in shapes[1:]:
            result = pathops.op(result, shape, op)

    base = objects[0]
    combined = PathObject(
        name=base.name or LABELS[operation],
        path=Path(from_skia(result)),
        stroke_width_mm=base.stroke_width_mm,
        fill=base.fill,
    )

    # The result takes the bottom object's place. Everything else selected sits above it, so removing
    # the others does not move that place.
    layer_index, index = document.find(base.id)
    command = CommandGroup([RemoveObject(i) for i in ordered] + [AddObject(layer_index, combined, index)])
    return command, combined


def converts_text(document: Document, ids: list[str]) -> bool:
    """Whether combining would turn a text into outlines, which can no longer be edited as text."""
    return any(isinstance(document.object(i), TextObject) for i in ids)
