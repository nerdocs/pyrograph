"""The in-memory device: enough of a device that the whole driver runs against it."""

import pytest
from PIL import Image

from laserpecker import protocol as p
from laserpecker.device import LaserPecker
from laserpecker.transport import MockTransport, TransportError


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


def test_an_lp5_says_whether_it_holds_a_file_and_deletes_it():
    device = LaserPecker(MockTransport(sw_version=800))
    file_id = device.preview_path([[(10.0, 10.0), (20.0, 10.0), (20.0, 20.0)]])
    assert device.has_file(file_id)
    uploads = len(device.transport.uploads)

    device.preview_path([[(10.0, 10.0), (20.0, 10.0), (20.0, 20.0)]])
    assert len(device.transport.uploads) == uploads, "a file it holds isn't sent again"

    assert device.delete_file(file_id)
    assert not device.has_file(file_id)
    assert not device.delete_file(file_id), "nothing left to delete"


def test_a_path_file_box_is_not_widened_by_float_noise():
    """An edge at 0.1 + 0.2 mm used to be ceiled to 0.4, a box a tenth too wide."""
    device = LaserPecker(MockTransport(sw_version=800))
    device.preview_path([[(0.0, 0.0), (0.1 + 0.2, 0.1 + 0.2)]])
    header = device.transport.uploads[-1][:64]
    assert (int.from_bytes(header[1:3], "big"), int.from_bytes(header[3:5], "big")) == (3, 3)


def _upload_with(transport: MockTransport, stray: bytes | None = None, end_reply: bytes | None = None) -> None:
    """Upload a small raster, with ``stray`` arriving while the payload goes out, and the device's answer at
    the end replaced by ``end_reply`` (``b""`` for none at all)."""
    write = transport.write

    def write_and_meddle(data: bytes) -> None:
        receiving = transport._expect_payload
        if receiving and stray is not None and stray not in transport._replies:
            transport._replies.append(stray)
        write(data)
        if receiving and not transport._expect_payload and end_reply is not None:
            transport._replies.pop()  # the acknowledgement
            if end_reply:
                transport._replies.append(end_reply)

    transport.write = write_and_meddle
    LaserPecker(transport).engrave_image(Image.new("L", (8, 8)), 10.0, 10.0, 2.0)


def test_an_upload_is_answered_by_a_file_frame_not_by_a_stray_one():
    transport = MockTransport()
    _upload_with(transport, stray=p.build_frame(p.Func.PRINT, [(0, 1), (0, 1)]))
    assert any(frame[3] == p.Func.PRINT for frame in transport.commands), "the job never started"


def test_an_upload_that_goes_unanswered_says_so_and_names_what_else_came():
    stray = p.build_frame(p.Func.PRINT, [(0, 1), (0, 1)])
    with pytest.raises(TransportError, match=f"no acknowledgement .*other frames received: {stray.hex()}"):
        _upload_with(MockTransport(), stray=stray, end_reply=b"")


def test_an_upload_refused_at_its_end_gives_the_reply():
    refused = p.build_frame(p.Func.FILE, [(2, 1), (0, 1), (0, 1)])
    with pytest.raises(TransportError, match=f"refused the upload at its end \\(reply {refused.hex()}\\)$"):
        _upload_with(MockTransport(), end_reply=refused)
