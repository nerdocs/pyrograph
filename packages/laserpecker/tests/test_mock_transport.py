"""The in-memory device: enough of a device that the whole driver runs against it."""

from PIL import Image

from laserpecker import protocol as p
from laserpecker.device import LaserPecker
from laserpecker.transport import MockTransport


def _device() -> LaserPecker:
    return LaserPecker(MockTransport())


def test_queries_are_answered_with_the_captured_replies():
    device = _device()
    info = device.info()
    assert info.sw_version == 316
    assert info.mac == "DC:0D:30:AA:BB:CC"


def test_a_fresh_device_is_idle():
    status = _device().status()
    assert status.mode == p.WorkMode.IDLE
    assert status.rate == 0


def test_an_engraving_run_progresses_and_finishes():
    device = _device()
    device.engrave_image(Image.linear_gradient("L"), x_mm=40, y_mm=40, width_mm=15)

    assert device.status().mode == p.WorkMode.ENGRAVING
    final = device.wait_until_done(poll=0.0)
    assert final.rate == 100
    assert final.finished


def test_the_upload_arrives_whole_and_the_file_is_listed():
    device = _device()
    file_id = device.engrave_image(Image.linear_gradient("L"), x_mm=40, y_mm=40, width_mm=15)
    device.wait_until_done(poll=0.0)

    # 15 mm at 254 dpi is 150 px square, preceded by the 64-byte header.
    assert len(device.transport.uploads) == 1
    assert len(device.transport.uploads[0]) == 64 + 150 * 150
    assert device.file_ids() == [file_id]


def test_pausing_stops_the_progress():
    device = _device()
    device.engrave_image(Image.linear_gradient("L"), x_mm=0, y_mm=0, width_mm=5)
    device.status()

    device.pause()
    held = device.status().rate
    assert device.status().rate == held  # no further progress while held

    device.pause(False)
    assert device.status().rate > held


def test_stop_returns_the_device_to_idle():
    device = _device()
    device.engrave_image(Image.linear_gradient("L"), x_mm=0, y_mm=0, width_mm=5)

    device.abort()
    assert device.status().mode == p.WorkMode.IDLE


def test_free_mode_round_trip_changes_nothing_else():
    device = _device()
    before = device.settings()
    assert device.set_free_mode(True)["free"] == 1
    after = device.set_free_mode(False)
    assert after == before


def test_the_driver_identifies_its_model_on_first_use():
    device = LaserPecker(MockTransport(sw_version=800))
    assert device.model.name == "LaserPecker 5"
    assert device.sw_version == 800
    assert device.model_recognised


def test_a_given_model_is_taken_without_asking():
    from laserpecker.models import LP5

    device = LaserPecker(MockTransport(), model=LP5)
    assert device.model is LP5
    assert device.model_recognised
    assert device.transport.commands == []


def test_an_lp5_gets_its_rasters_packed_and_at_its_own_resolution():
    device = LaserPecker(MockTransport(sw_version=800))
    device.engrave_image(Image.linear_gradient("L"), x_mm=0, y_mm=0, width_mm=10, dpi=846.66666)

    header = device.transport.uploads[0][:64]
    assert header[0] == p.DataTag.RASTER_PACKED
    assert header[9] == 1  # px for 4K on an LP5


def test_a_held_job_with_an_error_is_stopped_instead_of_waited_for():
    """An LP5 holds a job it refuses to start and never resumes it; waiting would never end."""
    import pytest

    from laserpecker.transport import TransportError

    device = _device()
    device.transport.holds_unsafe_jobs = True
    device.transport.error = 1
    device.engrave_image(Image.linear_gradient("L"), x_mm=0, y_mm=0, width_mm=5)
    assert device.status().held
    with pytest.raises(TransportError, match="held the job"):
        device.wait_until_done(poll=0)
    assert device.status().finished, "the held job was not stopped"
