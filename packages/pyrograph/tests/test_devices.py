"""The device abstraction: LP vocabulary in, normalised state out."""

import pytest
from laserpecker.device import LaserPecker
from laserpecker.protocol import PreviewState
from laserpecker.transport import MockTransport

from pyrograph.devices import LP2, LP5, DeviceState, LaserPeckerDevice
from pyrograph.document import Document, ImageObject, LaserParams, Layer, Rect
from pyrograph.job import build_raster_job


@pytest.fixture
def device() -> LaserPeckerDevice:
    return LaserPeckerDevice.mock()


@pytest.fixture
def job(png_bytes):
    document = Document(
        layers=[
            Layer(
                params=LaserParams(power=42, depth=7, passes=2, dpi=254.0),
                objects=[ImageObject(data=png_bytes, width_mm=15.0, height_mm=15.0)],
            )
        ]
    )
    return build_raster_job(document, 0)


def test_an_idle_device_reports_idle(device):
    assert device.status().state is DeviceState.IDLE


def test_a_running_job_reports_progress(device, job):
    device.run(job)

    first = device.status()
    assert first.state is DeviceState.RUNNING
    assert 0 < first.progress < 100

    while device.status().state is DeviceState.RUNNING:
        pass
    assert device.status().state is DeviceState.IDLE


def test_pause_and_resume_are_visible_in_the_state(device, job):
    device.run(job)
    device.pause()
    assert device.status().state is DeviceState.PAUSED

    device.resume()
    assert device.status().state is DeviceState.RUNNING


def test_abort_returns_the_device_to_idle(device, job):
    device.run(job)
    device.abort()
    assert device.status().state is DeviceState.IDLE


def test_a_silent_device_is_offline():
    class Silent(MockTransport):
        def read_frame(self, timeout: float = 3.0) -> None:
            return None

    device = LaserPeckerDevice(LaserPecker(Silent()))
    status = device.status()
    assert status.state is DeviceState.OFFLINE
    assert status.message


def test_the_upload_carries_the_whole_raster(device, job):
    device.run(job)
    # 64-byte header plus one byte per pixel, including the blank column(s) added at the sides.
    width, height, _nx, _rows = _uploaded(device)
    assert len(device.driver.transport.uploads[0]) == 64 + width * height
    assert height == job.raster.height


def test_an_unsupported_resolution_is_refused(device, job):
    from dataclasses import replace

    with pytest.raises(ValueError, match="dpi"):
        device.run(replace(job, dpi=300.0))


def test_the_profile_snaps_a_layer_dpi_to_a_supported_step():
    assert LP2.nearest_dpi(280.0) == 254.0  # 26 below 254, 59 below 338.67
    assert LP2.nearest_dpi(320.0) == 338.66666
    assert LP2.nearest_dpi(600.0) == 508.0


def test_framing_sends_the_box_in_tenths_of_a_millimetre(device):
    device.frame(Rect(5.0, 2.0, 20.0, 10.0))

    body = device.driver.transport.commands[-1][4:]
    assert body[0] == PreviewState.RECTANGLE
    assert body[1:3] == (200).to_bytes(2, "big")  # width 20 mm
    assert body[3:5] == (100).to_bytes(2, "big")  # height 10 mm
    assert body[5:7] == (50).to_bytes(2, "big")  # x 5 mm
    assert body[7:9] == (20).to_bytes(2, "big")  # y 2 mm


def _reporting_version(sw_version: int):
    """A mock engraver whose version query answers ``sw_version``."""
    reply = bytearray(MockTransport.VERSION_REPLY)
    reply[4:6] = sw_version.to_bytes(2, "big")
    checksum = sum(reply[3:-2]) & 0xFFFF
    reply[-2:] = checksum.to_bytes(2, "big")

    class Reporting(MockTransport):
        VERSION_REPLY = bytes(reply)

    return Reporting()


def test_the_model_is_read_from_the_device():
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    assert device.sw_version == 800
    assert device.profile == LP5
    assert (LP5.width_mm, LP5.height_mm) == (160.0, 160.0)
    assert LP5.best_area == Rect(20.0, 0.0, 120.0, 160.0)


def test_the_mock_engraver_is_an_lp2(device):
    assert device.profile == LP2


def test_an_unknown_firmware_falls_back_to_the_lp2_and_says_why():
    device = LaserPeckerDevice(LaserPecker(_reporting_version(5515)))
    assert device.profile == LP2
    assert device.sw_version == 5515
    assert not device.model.matches(device.sw_version)


def test_a_silent_device_still_opens_as_an_lp2():
    class Silent(MockTransport):
        def read_frame(self, timeout: float = 3.0) -> None:
            return None

    device = LaserPeckerDevice(LaserPecker(Silent()))
    assert device.profile == LP2
    assert device.sw_version is None


def test_an_lp5_engraves_at_4k_with_its_own_resolution_code(png_bytes):
    from laserpecker.protocol import Func

    document = Document(
        width_mm=160.0,
        height_mm=160.0,
        layers=[
            Layer(
                params=LaserParams(dpi=846.66666),
                objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)],
            )
        ],
    )
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(build_raster_job(document, 0))
    header = device.driver.transport.uploads[0][:64]
    assert header[9] == 1  # px for 4K
    assert any(frame[3] == Func.PRINT for frame in device.driver.transport.commands)


def _print_start(device):
    from laserpecker.protocol import Func

    frames = [frame for frame in device.driver.transport.commands if frame[3] == Func.PRINT]
    assert frames, "no print start was sent"
    # Data starts at byte 4: ltype is data[13], frequency data[18] (docs/protocol.md §3.2).
    return frames[-1][4 + 13], frames[-1][4 + 18]


def _lp5_job(png_bytes, **params):
    document = Document(
        width_mm=160.0,
        height_mm=160.0,
        layers=[
            Layer(
                params=LaserParams(dpi=254.0, **params),
                objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)],
            )
        ],
    )
    return build_raster_job(document, 0)


def test_the_infrared_laser_goes_out_with_its_frequency(png_bytes):
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(_lp5_job(png_bytes, laser_nm=1064, frequency_khz=40))
    assert _print_start(device) == (1, 40)


def test_the_blue_laser_goes_out_with_lds_default_frequency(png_bytes):
    """LDS leaves frequency unset for the 450 nm laser, and its print start then sends 60."""
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(_lp5_job(png_bytes, laser_nm=450, frequency_khz=40))
    assert _print_start(device) == (0, 60)


def test_a_laser_or_frequency_the_machine_lacks_is_refused_before_uploading(png_bytes):
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    with pytest.raises(ValueError, match="532 nm"):
        device.run(_lp5_job(png_bytes, laser_nm=532))
    with pytest.raises(ValueError, match="26–60 kHz"):
        device.run(_lp5_job(png_bytes, laser_nm=1064, frequency_khz=70))
    assert device.driver.transport.uploads == [], "nothing may reach the machine"


def test_a_one_laser_machine_fires_its_laser_whatever_the_layer_says(device, job):
    from dataclasses import replace

    device.run(replace(job, params=replace(job.params, laser_nm=1064)))
    assert _print_start(device) == (0, 60)


def test_the_lp5_profile_offers_both_lasers_and_named_resolutions():
    assert [laser.wavelength_nm for laser in LP5.lasers] == [450, 1064]
    assert LP5.laser(1064).frequency_khz == (26, 60)
    assert LP5.laser(450).frequency_khz is None
    assert [name for name, _dpi in LP5.dpi_presets] == ["1K", "2K", "4K", "8K"]
    assert LP2.lasers == (), "nothing to choose on a one-laser machine"


def _uploaded(device):
    """Width, height, nx and pixel rows of the raster the device received."""
    upload = device.driver.transport.uploads[-1]
    header, payload = upload[:64], upload[64:]
    width, height = int.from_bytes(header[1:3], "big"), int.from_bytes(header[3:5], "big")
    nx = int.from_bytes(header[10:12], "big")
    rows = [payload[y * width : (y + 1) * width] for y in range(height)]
    return width, height, nx, rows


def test_the_lp5_gets_a_blank_column_on_each_side_and_the_motif_stays_put(png_bytes):
    """The LP5 draws a line across rows that burn at both ends; no uploaded row may do that."""
    from dataclasses import replace

    job = replace(_lp5_job(png_bytes), x_mm=50.0, y_mm=40.0)
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(job)
    width, height, nx, rows = _uploaded(device)
    assert (width, height) == (job.raster.width + 2, job.raster.height)
    assert nx == job.x_px - 1, "shifted one pixel left so the motif lands where it did"
    assert all(row[0] == 255 and row[-1] == 255 for row in rows)
    assert b"".join(row[1:-1] for row in rows) == job.raster.payload
    ltype_and_frequency = _print_start(device)
    assert ltype_and_frequency == (0, 60)
    from laserpecker.protocol import Func

    frame = [f for f in device.driver.transport.commands if f[3] == Func.PRINT][-1]
    assert int.from_bytes(frame[4 + 7 : 4 + 9], "big") == job.x_px - 1, "print start agrees with the header"


def test_at_the_bed_edge_only_the_right_side_is_padded(png_bytes):
    from dataclasses import replace

    job = replace(_lp5_job(png_bytes), x_mm=0.0)
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(job)
    width, _height, nx, rows = _uploaded(device)
    assert (width, nx) == (job.raster.width + 1, 0)
    assert all(row[-1] == 255 for row in rows)


def test_every_machine_gets_the_padding(device, job):
    """Blank columns cost nothing anywhere, so the LP2 gets them as well."""
    device.run(job)
    width, _height, _nx, rows = _uploaded(device)
    assert width > job.raster.width
    assert all(row[-1] == 255 for row in rows)


def test_an_open_guard_blocks_jobs_without_reading_as_an_error():
    from pyrograph.devices.laserpecker import UNSAFE

    device = LaserPeckerDevice.mock(sw_version=800)
    device.driver.transport.error = 1  # what an LP5 reports with its front guard open
    status = device.status()
    assert status.state is DeviceState.IDLE
    assert status.blocked == UNSAFE
    device.driver.transport.error = 0
    assert device.status().blocked == ""


def test_free_mode_is_noticed_and_can_be_left():
    from pyrograph.devices.laserpecker import FREE_MODE

    transport = MockTransport(sw_version=800)
    transport.settings["free"] = 1
    device = LaserPeckerDevice(LaserPecker(transport))
    assert device.free_mode is True
    assert device.status().blocked == FREE_MODE
    assert device.leave_free_mode()
    assert transport.settings["free"] == 0
    assert device.status().blocked == ""


def test_an_unplugged_fan_is_named_as_the_cause():
    """Measured on an LP5: unplugging the USB fan raises error 1 and drops cover_conn to 0."""
    from laserpecker import models
    from laserpecker.protocol import Status

    from pyrograph.devices.laserpecker import UNSAFE, UNSAFE_FAN, blocked_reason

    fan_out = Status(mode=6, w_state=255, rate=0, laser=0, speed=0, error=1, file_id=0, temp=25,
                     z_connect=0, print_times=0, angle=0, m_state=0, r_conn=0, s_conn=0, car_conn=0,
                     u_b_conn=2)  # fmt: skip
    fan_out.cover_conn = 0
    assert blocked_reason(fan_out, False, models.LP5) == UNSAFE_FAN
    fan_out.cover_conn = 1
    assert blocked_reason(fan_out, False, models.LP5) == UNSAFE
    fan_out.cover_conn = None
    assert blocked_reason(fan_out, False, models.LP5) == UNSAFE


def test_an_lp2_is_not_blocked_by_error_1_or_free_mode(device):
    """An LP2 reports error 1 right after boot and engraves regardless; the interlock is the LP5's."""
    device.driver.transport.error = 1
    assert device.status().blocked == ""

    transport = MockTransport()
    transport.settings["free"] = 1
    lp2 = LaserPeckerDevice(LaserPecker(transport))
    assert lp2.free_mode is None, "free mode is not looked at on an LP2"
    assert lp2.status().blocked == ""


def test_an_lp5_on_standby_reports_asleep(device):
    """Mode 7, measured on an LP5 after a long press of its pause button."""
    from laserpecker.protocol import WorkMode

    device.driver.transport._mode = WorkMode.ASLEEP
    status = device.status()
    assert status.state is DeviceState.ASLEEP
    assert "pause button" in status.message
