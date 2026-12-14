"""Importing bitmap files, and how their mode, brightness and contrast reach the burn."""

import io
from dataclasses import replace

import pytest
from PIL import Image

from pyrograph.document import (
    AddObject,
    BitmapImportError,
    CommandGroup,
    Document,
    ImageObject,
    LaserParams,
    Layer,
    Path,
    PathObject,
    Rect,
    Transform,
    add_image,
    image_object,
    load_pyg,
    pixel_for_pixel,
    save_pyg,
)
from pyrograph.job import build_raster_job, grey_image, layer_box, render_image

AREA = Rect(20.0, 0.0, 120.0, 160.0)  # an LP5's best area


def _encode(image, fmt="PNG", **params) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **params)
    return buffer.getvalue()


def test_an_image_that_says_its_size_comes_in_at_that_size():
    data = _encode(Image.new("L", (300, 150), 128), dpi=(254, 254))  # 10 px per mm
    obj = image_object(data, AREA)
    assert (obj.width_mm, obj.height_mm) == pytest.approx((30.0, 15.0), abs=0.01)


def test_an_image_too_big_for_its_dpi_is_fitted_instead():
    """72 dpi is usually a default, not a size: a 2000 px web image would come in 70 cm wide."""
    data = _encode(Image.new("L", (2000, 1000), 128), dpi=(72, 72))
    obj = image_object(data, AREA)
    assert obj.width_mm == pytest.approx(50.0) and obj.height_mm == pytest.approx(25.0)


def test_an_imported_image_is_centred_in_the_area_and_keeps_its_bytes():
    data = _encode(Image.new("RGB", (100, 100), (200, 50, 50)), "JPEG")
    obj = image_object(data, AREA, name="photo")
    box = obj.bounds()
    assert (box.x + box.width / 2, box.y + box.height / 2) == pytest.approx((80.0, 80.0))
    assert obj.data == data and obj.name == "photo" and obj.file_extension() == "jpg"


def test_a_phone_photo_is_sized_the_way_it_is_turned():
    image = Image.new("L", (200, 100), 128)
    exif = image.getexif()
    exif[0x0112] = 6  # rotated 90°: the stored width is the photo's height
    obj = image_object(_encode(image, "JPEG", exif=exif), AREA)
    assert obj.height_mm > obj.width_mm
    assert grey_image(obj).size == (100, 200)


def test_a_file_that_is_not_an_image_is_refused():
    with pytest.raises(BitmapImportError):
        image_object(b"not an image at all", AREA)


def test_an_image_goes_on_a_layer_of_its_own_unless_the_current_one_is_free():
    """An image makes its layer a raster; outlines sharing it would stop being traced."""
    image = image_object(_encode(Image.new("L", (10, 10), 0)), AREA)
    empty = Document(layers=[Layer()])
    assert isinstance(add_image(empty, image, 0), AddObject)

    outlines = Document(layers=[Layer(params=LaserParams(power=33), objects=[PathObject(path=Path.rect(0, 0, 5, 5))])])
    command = add_image(outlines, image, 0, layer_name="photo")
    assert isinstance(command, CommandGroup)
    command.do(outlines)
    assert [layer.name for layer in outlines.layers] == ["Layer", "photo"]
    assert outlines.layers[1].objects == [image] and outlines.layers[1].params.power == 33
    assert outlines.layers[1].colour != outlines.layers[0].colour



def test_an_image_joins_a_layer_that_burns_the_same_with_it():
    """A layer set to raster or relief doesn't change with an image on it, so the image goes there."""
    for burn_as in ("raster", "relief"):
        params = LaserParams(burn_as=burn_as)
        document = Document(layers=[Layer(params=params, objects=[PathObject(path=Path.rect(0, 0, 5, 5))])])
        image = image_object(_encode(Image.new("L", (10, 10), 0)), AREA)
        assert isinstance(add_image(document, image, 0), AddObject), burn_as


def test_transparency_burns_nothing():
    """Transparent pixels are "not there", which for a laser means white, not the black under the alpha."""
    clear = Image.new("RGBA", (20, 20), (0, 0, 0, 0))
    obj = ImageObject(data=_encode(clear), width_mm=5.0, height_mm=5.0)
    document = Document(layers=[Layer(objects=[obj])])
    assert 0 not in build_raster_job(document, 0).raster.payload


def _burnt(brightness=0.0, contrast=0.0) -> int:
    grey = Image.linear_gradient("L").resize((64, 64))
    obj = ImageObject(data=_encode(grey), width_mm=10.0, height_mm=10.0, brightness=brightness, contrast=contrast)
    document = Document(layers=[Layer(objects=[obj])])
    return build_raster_job(document, 0).raster.payload.count(0)


def test_brightness_decides_how_many_dots_burn():
    assert _burnt(brightness=50) < _burnt() < _burnt(brightness=-50)


def test_contrast_pushes_a_gradient_towards_black_and_white():
    grey = Image.linear_gradient("L").resize((64, 64))
    flat = ImageObject(data=_encode(grey), width_mm=10.0, height_mm=10.0, contrast=-90)
    steep = ImageObject(data=_encode(grey), width_mm=10.0, height_mm=10.0, contrast=90)

    # Flattened towards mid grey, the dither scatters dots everywhere; steepened, rows go solid.
    def solid_rows(obj):
        job = build_raster_job(Document(layers=[Layer(objects=[obj])]), 0)
        rows = [job.raster.payload[y * job.raster.width : (y + 1) * job.raster.width] for y in range(job.raster.height)]
        return sum(1 for row in rows if len(set(row)) == 1)

    assert solid_rows(steep) > solid_rows(flat)


def test_the_canvas_and_the_job_dither_an_image_to_the_same_pixels():
    """What the canvas shows (render_image) must be exactly what burns, even with other objects in the layer."""
    grey = Image.linear_gradient("L").resize((40, 40))
    obj = ImageObject(data=_encode(grey), width_mm=8.0, height_mm=8.0, transform=Transform.translate(30.3, 40.7))
    outline = PathObject(path=Path.rect(10.0, 10.0, 5.0, 5.0))
    layer = Layer(params=LaserParams(dpi=508.0), objects=[outline, obj])
    job = build_raster_job(Document(layers=[layer]), 0)
    x0, y0, dots = render_image(obj, layer_box(layer), 508.0)
    width = job.raster.width
    region = b"".join(
        job.raster.payload[(y0 + y) * width + x0 : (y0 + y) * width + x0 + dots.width] for y in range(dots.height)
    )
    assert region == dots.tobytes()


def test_brightness_contrast_and_the_original_format_survive_saving(tmp_path):
    data = _encode(Image.new("RGB", (16, 16), (90, 90, 90)), "JPEG")
    obj = ImageObject(data=data, width_mm=4.0, height_mm=4.0, brightness=12.0, contrast=-30.0)
    path = tmp_path / "photo.pyg"
    save_pyg(Document(layers=[Layer(objects=[obj])]), path)
    import zipfile

    assert f"images/{obj.id}.jpg" in zipfile.ZipFile(path).namelist()
    loaded = load_pyg(path).document.layers[0].objects[0]
    assert loaded.data == data and (loaded.brightness, loaded.contrast) == (12.0, -30.0)


# ---------------------------------------------------------------- threshold mode and 1:1 placement


def _noise(width: int, height: int, seed: int = 1):
    """A pre-dithered image: every pixel black or white, no two neighbours predictable."""
    import random

    rng = random.Random(seed)
    image = Image.new("L", (width, height))
    image.putdata([rng.choice((0, 255)) for _ in range(width * height)])
    return image


def test_threshold_burns_exactly_the_pixels_darker_than_it():
    ramp = Image.new("L", (256, 1))
    ramp.putdata(list(range(256)))
    obj = ImageObject(data=_encode(ramp), width_mm=25.6, height_mm=0.1, mode="threshold", threshold=100)
    _x, _y, dots = render_image(obj, obj.bounds(), 254.0)  # one source pixel per dot
    assert list(dots.tobytes()) == [0] * 100 + [255] * 156


@pytest.mark.parametrize("dpi", [254.0, 508.0, 846.66666, 1270.0])
@pytest.mark.parametrize("turn", ["none", "mirrored", "quarter turn"])
def test_a_pre_dithered_image_placed_one_pixel_per_dot_burns_exactly_as_drawn(dpi, turn):
    source = _noise(37, 23)
    extra = {"none": Transform(), "mirrored": Transform.scale(-1, 1), "quarter turn": Transform.rotate(90)}[turn]
    obj = ImageObject(
        data=_encode(source),
        width_mm=13.7,  # deliberately not 1:1, and off the grid
        height_mm=9.1,
        mode="threshold",
        transform=extra.then(Transform.translate(31.234, 47.891)),
    )
    obj.transform = obj.transform.then(pixel_for_pixel(obj, dpi))

    expected = {"none": source, "mirrored": source.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
                "quarter turn": source.rotate(-90, expand=True)}[turn]
    job = build_raster_job(Document(layers=[Layer(params=LaserParams(dpi=dpi), objects=[obj])]), 0)
    assert (job.raster.width, job.raster.height) == expected.size
    assert job.raster.payload == expected.tobytes()
    dot = 25.4 / dpi
    assert job.x_px == pytest.approx(obj.bounds().x / dot), "not on the device's dot grid"
    assert job.x_px * dot == pytest.approx(obj.bounds().x)


def test_one_pixel_per_dot_keeps_the_top_left_corner_to_the_nearest_dot():
    obj = ImageObject(
        data=_encode(_noise(10, 10)), width_mm=7.0, height_mm=7.0, transform=Transform.translate(30.03, 40)
    )
    obj.transform = obj.transform.then(pixel_for_pixel(obj, 254.0))
    box = obj.bounds()
    assert (box.x, box.y, box.width, box.height) == pytest.approx((30.0, 40.0, 1.0, 1.0))


def test_one_pixel_per_dot_refuses_an_image_turned_at_an_angle():
    obj = ImageObject(data=_encode(_noise(10, 10)), width_mm=5.0, height_mm=5.0, transform=Transform.rotate(30))
    assert pixel_for_pixel(obj, 254.0) is None


def test_threshold_resamples_without_inventing_greys():
    """Scaled up, a hard edge stays hard: nearest-neighbour, not smoothing the threshold then cuts unevenly."""
    halves = Image.new("L", (2, 1))
    halves.putdata([0, 255])
    obj = ImageObject(data=_encode(halves), width_mm=2.0, height_mm=0.1, mode="threshold", threshold=250)
    _x, _y, dots = render_image(obj, obj.bounds(), 254.0)
    assert list(dots.tobytes()) == [0] * 10 + [255] * 10



def test_greyscale_keeps_the_greys_exactly():
    """For an image whose levels were prepared elsewhere: nearest-neighbour, no dither, no threshold."""
    ramp = Image.new("L", (4, 1))
    ramp.putdata([0, 100, 200, 255])
    obj = ImageObject(data=_encode(ramp), width_mm=0.4, height_mm=0.1, mode="greyscale")  # a dot per pixel
    _x, _y, greys = render_image(obj, obj.bounds(), 254.0)
    assert list(greys.tobytes()) == [0, 100, 200, 255]


def test_a_greyscale_image_keeps_its_greys_in_a_raster_job():
    """Thresholding them would quietly ruin an image prepared elsewhere; they can't be packed either."""
    obj = ImageObject(data=_encode(Image.new("L", (4, 4), 100)), width_mm=4.0, height_mm=4.0, mode="greyscale")
    document = Document(layers=[Layer(objects=[obj])])
    job = build_raster_job(document, 0)
    assert job.greys and set(job.raster.payload) == {100}
    assert not build_raster_job(Document(layers=[Layer(objects=[replace(obj, mode="dither")])]), 0).greys
    with pytest.raises(ValueError, match="one bit per pixel"):
        build_raster_job(document, 0, packed=True)

def test_mode_and_threshold_survive_saving(tmp_path):
    obj = ImageObject(data=_encode(_noise(4, 4)), width_mm=4.0, height_mm=4.0, mode="threshold", threshold=90)
    path = tmp_path / "t.pyg"
    save_pyg(Document(layers=[Layer(objects=[obj])]), path)
    loaded = load_pyg(path).document.layers[0].objects[0]
    assert (loaded.mode, loaded.threshold) == ("threshold", 90)
