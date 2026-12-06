"""Model lookup from the firmware version, with numbers from LDS' device table."""

import pytest

from laserpecker.models import LP2, LP5, model_for_key, model_for_version


def test_the_firmware_version_names_the_model():
    assert model_for_version(316) is LP2
    assert model_for_version(800) is LP5  # a real LP5, 2026-12
    assert model_for_version(8100) is LP5
    assert model_for_version(5515) is None  # an LP3; not described here yet


def test_the_lp5_takes_coordinates_across_160_mm_but_works_best_in_the_middle():
    assert LP5.area_mm == (160.0, 160.0)
    assert LP5.best_area_rect() == (20.0, 0.0, 120.0, 160.0)
    assert LP2.best_area_rect() is None


def test_lp5_resolutions_and_lasers():
    assert LP5.dpi_px[254.0] == 4
    assert LP5.dpi_px[508.0] == 2
    assert LP5.dpi_px[846.66666] == 1
    assert [laser.wavelength_nm for laser in LP5.lasers] == [450, 1064]
    assert LP5.has_frequency and not LP2.has_frequency


def test_only_the_lp5_has_a_checked_safety_interlock():
    assert LP5.safety_interlock and not LP2.safety_interlock


def test_resolutions_are_named_the_way_the_maker_names_them():
    assert LP5.dpi_for("4K") == 846.66666
    assert LP2.dpi_for("2k") == 508.0
    with pytest.raises(ValueError, match="LaserPecker 2 has no resolution '8K'; use one of 1K, 1.3K, 2K"):
        LP2.dpi_for("8K")


def test_a_resolution_the_model_lacks_is_refused_with_the_ones_it_has():
    assert LP2.px_for(254.0) == 4
    with pytest.raises(ValueError, match="LaserPecker 2 cannot engrave at 1270 dpi; use one of 254, 338.667, 508"):
        LP2.px_for(1270.0)


def test_models_are_found_by_their_short_name():
    assert model_for_key("LP5") is LP5
    with pytest.raises(ValueError, match="unknown LaserPecker model 'lp9'"):
        model_for_key("lp9")
