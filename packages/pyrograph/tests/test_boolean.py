"""Union, subtract, intersect, exclude: areas, stacking order, placement, undo, and what is refused."""

import pytest

from pyrograph.document import (
    Document,
    ImageObject,
    Layer,
    Path,
    PathObject,
    Point,
    TextObject,
    Transform,
    UndoStack,
)
from pyrograph.document.boolean import CombineError, Operation, combine
from pyrograph.document.skia import to_skia


def _area(obj) -> float:
    return abs(to_skia(obj.local_path().transformed(obj.transform).segments).area)


def _two_squares():
    """2 × 2 mm squares overlapping by 1 × 1 mm; the second is placed by its transform, not its geometry."""
    a = PathObject(id="oa", name="a", path=Path.rect(0, 0, 2, 2), fill=True)
    b = PathObject(id="ob", name="b", path=Path.rect(0, 0, 2, 2), transform=Transform.translate(1, 1))
    return Document(layers=[Layer(objects=[a, b])]), a, b


@pytest.mark.parametrize(
    ("operation", "area"),
    [
        (Operation.UNION, 7.0),
        (Operation.SUBTRACT, 3.0),
        (Operation.INTERSECT, 1.0),
        (Operation.EXCLUDE, 6.0),
    ],
)
def test_each_operation_leaves_the_right_area(operation, area):
    document, _a, _b = _two_squares()
    command, result = combine(document, ["oa", "ob"], operation)
    assert _area(result) == pytest.approx(area)
    UndoStack(document).execute(command)
    assert [obj.id for obj in document.objects()] == [result.id]


def test_subtract_cuts_the_bottom_shape_whatever_the_selection_order():
    document, _a, _b = _two_squares()
    _command, result = combine(document, ["ob", "oa"], Operation.SUBTRACT)  # top one picked first
    box = result.bounds()
    assert (box.x, box.y, box.width, box.height) == pytest.approx((0, 0, 2, 2))  # what is left of the bottom


def test_the_result_takes_the_bottom_shapes_place_and_settings_and_undoes():
    a = PathObject(id="oa", path=Path.rect(0, 0, 2, 2), fill=True, stroke_width_mm=0.3)
    b = PathObject(id="ob", path=Path.rect(1, 1, 2, 2))
    keep = PathObject(id="okeep", path=Path.rect(10, 10, 1, 1))
    document = Document(layers=[Layer(objects=[keep]), Layer(objects=[PathObject(id="ox"), a, b])])
    document.layers[1].objects[0].path = Path.rect(20, 20, 1, 1)
    stack = UndoStack(document)
    command, result = combine(document, ["ob", "oa"], Operation.UNION)
    stack.execute(command)
    assert document.find(result.id) == (1, 1)  # where "a" was
    assert result.fill and result.stroke_width_mm == 0.3
    stack.undo()
    assert [obj.id for obj in document.layers[1].objects] == ["ox", "oa", "ob"]


def test_knockout_text_leaves_the_letters_unburnt(font_path):
    plate = PathObject(id="oplate", path=Path.rect(0, -12, 60, 16), fill=True)
    text = TextObject(id="otext", text="HOLE", font_path=font_path, size_mm=10.0)
    document = Document(layers=[Layer(objects=[plate, text])])
    _command, result = combine(document, ["oplate", "otext"], Operation.SUBTRACT)
    letters = _area(text)
    assert letters > 10  # the text has real area
    assert _area(result) == pytest.approx(60 * 16 - letters, rel=1e-3)
    # The counter of the O was a hole in the text, so it is plate again: still burnt.
    o = text.local_path().transformed(text.transform).bounds()
    assert _area(result) > 60 * 16 - o.width * o.height


@pytest.mark.parametrize(
    "other",
    [
        ImageObject(id="oother", data=b"", width_mm=2.0, height_mm=2.0),
        PathObject(id="oother", path=Path.polyline([Point(0, 0), Point(3, 3)])),
    ],
    ids=["bitmap", "open line"],
)
def test_shapes_without_an_area_are_refused(other):
    document = Document(layers=[Layer(objects=[PathObject(id="oa", path=Path.rect(0, 0, 2, 2)), other])])
    with pytest.raises(CombineError):
        combine(document, ["oa", "oother"], Operation.UNION)


def test_one_shape_is_not_enough():
    document, _a, _b = _two_squares()
    with pytest.raises(CombineError):
        combine(document, ["oa"], Operation.UNION)
