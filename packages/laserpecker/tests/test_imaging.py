"""Image pre-processing and the round trip back to a viewable preview."""

from PIL import Image

from laserpecker.imaging import (
    Raster,
    adjust_levels,
    file_id_for_raster,
    image_to_raster,
    raster_to_image,
)


def test_neutral_settings_change_nothing():
    ramp = list(range(0, 256, 8))
    assert adjust_levels(ramp, 0, 0) == ramp


def test_brightness_shifts_and_clamps():
    assert adjust_levels([100], brightness=10) == [126]  # +10 % of 255
    assert adjust_levels([250], brightness=100) == [255]
    assert adjust_levels([5], brightness=-100) == [0]


def test_contrast_pivots_around_mid_grey():
    assert adjust_levels([128], contrast=50) == [128]
    dark, bright = adjust_levels([64, 192], contrast=50)
    assert dark < 64 and bright > 192


def test_negative_contrast_pulls_towards_mid_grey():
    dark, bright = adjust_levels([64, 192], contrast=-50)
    assert dark > 64 and bright < 192


def test_pre_processing_shifts_how_much_of_the_image_burns():
    # The dither only decides black or white per pixel, so the burnt area is set before it runs.
    flat = Image.new("L", (16, 16), 120)

    def burnt(**settings) -> int:
        return image_to_raster(flat, width_mm=1.6, dpi=254.0, **settings).payload.count(0)

    assert burnt(brightness=40) < burnt() < burnt(brightness=-40)


def test_preview_returns_an_image_of_the_raster_size():
    source = Image.new("L", (20, 10), 128)

    raster = image_to_raster(source, width_mm=2.0, dpi=254.0)
    preview = raster_to_image(raster)

    assert preview.size == (raster.width, raster.height)
    assert preview.mode == "L"


def test_packed_and_plain_previews_agree():
    source = Image.linear_gradient("L").resize((32, 32))

    plain = raster_to_image(image_to_raster(source, width_mm=3.2, dpi=254.0))
    packed = raster_to_image(image_to_raster(source, width_mm=3.2, dpi=254.0, packed=True))

    assert plain.tobytes() == packed.tobytes()


def test_the_file_id_follows_the_content_not_the_name():
    """The bug this guards: the device keeps one file per ID and burns the one it already has.

    A host that derives the ID from a job name uploads every new image under the same ID, and the print
    starts the previous motif instead. Measured on hardware.
    """
    first = Raster(width=2, height=2, payload=bytes([0, 255, 255, 0]), packed=False)
    second = Raster(width=2, height=2, payload=bytes([255, 0, 0, 255]), packed=False)

    assert file_id_for_raster(first, 0, 0, 4, 254.0) != file_id_for_raster(second, 0, 0, 4, 254.0)
    assert file_id_for_raster(first, 0, 0, 4, 254.0) == file_id_for_raster(first, 0, 0, 4, 254.0)


def test_moving_or_rescaling_an_image_changes_the_file_id():
    """Position and resolution go into the stored header, so they are part of the file's identity."""
    raster = Raster(width=2, height=2, payload=bytes([0, 255, 255, 0]), packed=False)
    at_origin = file_id_for_raster(raster, 0, 0, 4, 254.0)

    assert file_id_for_raster(raster, 100, 0, 4, 254.0) != at_origin
    assert file_id_for_raster(raster, 0, 100, 4, 254.0) != at_origin
    assert file_id_for_raster(raster, 0, 0, 2, 508.0) != at_origin


def test_packing_a_raster_keeps_every_pixel():
    from laserpecker.imaging import Raster, packed

    raster = Raster(5, 2, bytes([0, 255, 0, 0, 255, 255, 0, 255, 255, 0]), packed=False)
    out = packed(raster)
    # MSB first, 1 = skip, each row padded to a whole byte (docs/protocol.md §5.3).
    assert out.packed and out.payload == bytes([0b01001000, 0b10110000])
    assert packed(out) is out


def test_dot_power_writes_burnt_pixels_as_the_grey_that_fires_at_that_power():
    from laserpecker.imaging import Raster, with_dot_power

    raster = Raster(4, 1, bytes([0, 255, 0, 255]), packed=False)
    assert with_dot_power(raster, 100).payload == bytes([0, 255, 0, 255]), "full power is plain black"
    assert with_dot_power(raster, 50).payload == bytes([127, 255, 127, 255]), "output 128 of 255"
    assert with_dot_power(raster, 1).payload[0] == 255 - 16, "never so faint that the LP5 skips the dot"


def test_dot_power_needs_room_for_a_level():
    import pytest

    from laserpecker.imaging import Raster, with_dot_power

    with pytest.raises(ValueError):
        with_dot_power(Raster(8, 1, bytes([0]), packed=True), 50)
