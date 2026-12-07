"""Objects and layers: bounds per type, layer membership and z-order."""

import math

import pytest

from pyrograph.document import (
    Document,
    ImageObject,
    Layer,
    MoveObject,
    Path,
    PathObject,
    Rect,
    TextObject,
    Transform,
    UndoStack,
)


def test_image_bounds_follow_the_placement_not_the_pixels(png_bytes):
    # A 4×2 pixel image placed on 20 × 10 mm at (30, 5) — the pixel count never enters the geometry.
    image = ImageObject(data=png_bytes, width_mm=20.0, height_mm=10.0, transform=Transform.translate(30, 5))
    assert image.bounds() == Rect(30.0, 5.0, 20.0, 10.0)


def test_group_bounds_cover_every_transformed_object(sample_objects):
    document = Document(layers=[Layer(objects=sample_objects)])
    # Path 0,0 10×5 and image 30,5 20×10 → 0,0 to 50,15.
    assert document.bounds() == Rect(0.0, 0.0, 50.0, 15.0)


def test_hidden_layers_do_not_contribute_to_the_bounds(sample_objects):
    document = Document(
        layers=[Layer(objects=[sample_objects[0]]), Layer(visible=False, objects=[sample_objects[1]])]
    )
    assert document.bounds() == Rect(0.0, 0.0, 10.0, 5.0)


def test_moving_an_object_between_layers_keeps_its_geometry():
    obj = PathObject(id="omove", path=Path.rect(2, 3, 4, 5), transform=Transform.scale(2))
    document = Document(layers=[Layer(name="a", objects=[obj]), Layer(name="b")])
    before = obj.bounds()

    UndoStack(document).execute(MoveObject("omove", to_layer=1))

    assert document.layers[0].objects == []
    assert document.layers[1].objects[0] is obj
    assert obj.bounds() == before


def test_z_order_within_a_layer_is_the_list_order(sample_objects):
    layer = Layer(objects=sample_objects)
    document = Document(layers=[layer])
    UndoStack(document).execute(MoveObject("oimage", to_layer=0, to_index=0))
    assert [o.id for o in layer.objects] == ["oimage", "opath"]


def test_text_bounds_are_taken_from_the_glyph_outlines(font_path):
    text = TextObject(text="Hy", font_path=font_path, size_mm=10.0)
    box = text.bounds()
    # The baseline sits at y = 0 and the document's y grows downwards, so an ascender has a negative y.
    assert box.y < 0
    assert 0 < box.height <= 10.0
    assert box.width > 0
    # Twice the size means twice the outline.
    doubled = TextObject(text="Hy", font_path=font_path, size_mm=20.0).bounds()
    assert math.isclose(doubled.width, 2 * box.width, rel_tol=1e-9)


def test_letter_spacing_widens_the_text_between_letters_only(font_path):
    plain = TextObject(text="HHH", font_path=font_path, size_mm=10.0).bounds()
    spaced = TextObject(text="HHH", font_path=font_path, size_mm=10.0, letter_spacing_mm=2.0).bounds()
    assert spaced.x == pytest.approx(plain.x)  # the first letter stays where it was placed
    assert spaced.width == pytest.approx(plain.width + 4.0)  # two gaps between three letters


def _variable_font() -> str | None:
    """An installed font with a weight axis, if the system has one."""
    import glob

    from fontTools.ttLib import TTFont

    for path in sorted(glob.glob("/usr/share/fonts/**/*.[ot]tf", recursive=True)):
        try:
            font = TTFont(path, lazy=True)
            if "fvar" in font and any(axis.axisTag == "wght" for axis in font["fvar"].axes):
                return path
        except Exception:
            continue
    return None


def test_text_is_kerned():
    """Shaped by HarfBuzz: in a kerned pair the second letter sits closer than the first one's advance."""
    import glob

    found = sorted(glob.glob("/usr/share/fonts/**/LiberationSans-Regular.ttf", recursive=True))
    if not found:
        pytest.skip("Liberation Sans, whose kerning this checks, is not installed")

    def start_of_second(pair: str) -> float:
        # Where the second glyph's outline ends in the pair, less where it ends on its own: its origin.
        both = TextObject(text=pair, font_path=found[0], size_mm=10.0).bounds()
        alone = TextObject(text=pair[1], font_path=found[0], size_mm=10.0).bounds()
        return both.right - alone.right

    assert start_of_second("AV") < start_of_second("AH") - 0.3  # A–V is kerned, A–H is not


def test_synthetic_weight_grows_and_thins_a_static_font(font_path):
    from pyrograph.document import font_weights

    own = font_weights(font_path).own
    if font_weights(font_path).axis is not None:
        pytest.skip("the test font is variable")
    plain = TextObject(text="Hl", font_path=font_path, size_mm=10.0).bounds()
    same = TextObject(text="Hl", font_path=font_path, size_mm=10.0, weight=own).bounds()
    heavy = TextObject(text="Hl", font_path=font_path, size_mm=10.0, weight=own + 300).bounds()
    light = TextObject(text="Hl", font_path=font_path, size_mm=10.0, weight=own - 200).bounds()
    assert same.width == pytest.approx(plain.width)  # the file's own weight changes nothing
    assert light.width < plain.width < heavy.width
    # Growing the outline grows the height too, but by half as much as the width.
    assert heavy.height - plain.height == pytest.approx((heavy.width - plain.width) / 4, rel=0.2)


def test_slant_leans_the_text_right(font_path):
    upright = TextObject(text="H", font_path=font_path, size_mm=10.0).bounds()
    leaning = TextObject(text="H", font_path=font_path, size_mm=10.0, slant_deg=12.0).bounds()
    assert leaning.height == pytest.approx(upright.height)
    assert leaning.width == pytest.approx(upright.width + upright.height * math.tan(math.radians(12)), rel=0.05)


def test_a_variable_font_is_drawn_at_its_real_weight_and_clamped_to_its_axis():
    from pyrograph.document import font_weights

    path = _variable_font()
    if path is None:
        pytest.skip("no variable font installed")
    low, high = font_weights(path).axis
    thin = TextObject(text="Hello", font_path=path, size_mm=10.0, weight=low).bounds()
    black = TextObject(text="Hello", font_path=path, size_mm=10.0, weight=high).bounds()
    beyond = TextObject(text="Hello", font_path=path, size_mm=10.0, weight=high + 500).bounds()
    assert black.width > thin.width
    assert beyond.width == pytest.approx(black.width)


def _area_differing_between_fill_rules(path) -> float:
    """How much area even-odd and non-zero disagree on. Zero for an outline without overlaps, which is
    what the document needs: it fills even-odd everywhere, and every overlap would burn as a hole."""
    import pathops

    from pyrograph.document import Close, CubicTo, LineTo, MoveTo

    def skia(fill_type):
        result = pathops.Path(fillType=fill_type)
        pen = result.getPen()
        for segment in path.segments:
            if isinstance(segment, MoveTo):
                pen.moveTo((segment.point.x, segment.point.y))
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
        return result

    even_odd, non_zero = skia(pathops.FillType.EVEN_ODD), skia(pathops.FillType.WINDING)
    return pathops.op(even_odd, non_zero, pathops.PathOp.XOR).area


@pytest.mark.parametrize("weight", [None, 900])
def test_heavy_text_has_no_overlaps_to_burn_as_holes(font_path, weight):
    text = TextObject(text="Wegfa", font_path=font_path, size_mm=10.0, weight=weight, letter_spacing_mm=-0.8)
    assert _area_differing_between_fill_rules(text.to_path()) == pytest.approx(0.0, abs=1e-3)


def test_a_variable_fonts_overlapping_pieces_are_merged():
    path = _variable_font()
    if path is None:
        pytest.skip("no variable font installed")
    text = TextObject(text="Wegfa", font_path=path, size_mm=10.0, weight=900)
    assert _area_differing_between_fill_rules(text.to_path()) == pytest.approx(0.0, abs=1e-3)
