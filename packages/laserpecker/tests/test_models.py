"""Model lookup from the firmware version, with numbers from LDS' device table."""

from laserpecker.models import LP2, LP5, model_for_version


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
