"""The device abstraction: LP vocabulary in, normalised state out."""

import pytest
from laserpecker.device import LaserPecker
from laserpecker.protocol import PreviewState
from laserpecker.transport import MockTransport

from pyrograph.devices import LP2, LP5, DeviceState, Frame, FrameShape, LaserPeckerDevice, frame_points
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
    # 64-byte header plus one byte per pixel.
    assert len(device.driver.transport.uploads[0]) == 64 + job.raster.width * job.raster.height


def test_an_unsupported_resolution_is_refused(device, job):
    from dataclasses import replace

    with pytest.raises(ValueError, match="dpi"):
        device.run(replace(job, dpi=300.0))


def test_the_profile_snaps_a_layer_dpi_to_a_supported_step():
    assert LP2.nearest_dpi(280.0) == 254.0  # 26 below 254, 59 below 338.67
    assert LP2.nearest_dpi(320.0) == 338.66666
    assert LP2.nearest_dpi(600.0) == 508.0


def test_framing_sends_the_box_in_tenths_of_a_millimetre(device):
    device.frame(Frame(Rect(5.0, 2.0, 20.0, 10.0)))

    body = device.driver.transport.commands[-1][4:]
    assert body[0] == PreviewState.RECTANGLE
    assert body[1:3] == (200).to_bytes(2, "big")  # width 20 mm
    assert body[3:5] == (100).to_bytes(2, "big")  # height 10 mm
    assert body[5:7] == (50).to_bytes(2, "big")  # x 5 mm
    assert body[7:9] == (20).to_bytes(2, "big")  # y 2 mm


def test_a_centre_frame_is_a_tenth_of_a_millimetre_on_the_centre(device):
    device.frame(Frame(Rect(5.0, 2.0, 20.0, 10.0), FrameShape.CENTRE))

    body = device.driver.transport.commands[-1][4:]
    assert body[0] == PreviewState.RECTANGLE
    assert body[1:3] == body[3:5] == (1).to_bytes(2, "big")  # 0.1 mm square, as LDS' centre point
    assert body[5:7] == (149).to_bytes(2, "big")  # x 14.95 mm, so the dot's middle is at 15
    assert body[7:9] == (69).to_bytes(2, "big")  # y 6.95 mm


def test_an_lp5_frames_a_circle_as_a_traced_path_file():
    """With Outline Preview on (g_view 0), the circle goes up as a path file and is previewed as drawn."""
    import struct

    from laserpecker.protocol import DataTag, Func

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.driver.transport.settings["g_view"] = 0
    assert device.frame(Frame(Rect(40.0, 50.0, 30.0, 30.0), FrameShape.CIRCLE)) == ""

    (upload,) = device.driver.transport.uploads
    header, payload = upload[:64], upload[64:]
    assert header[0] == DataTag.PATH
    nx, ny = struct.unpack(">HH", header[11:15])
    assert (nx, ny) == (400, 500), "the box's corner in 0.1 mm"
    assert struct.unpack(">I", header[18:22])[0] == 1, "one polyline"
    assert payload[:2] == b"\x7f\xfe" and payload[-2:] == b"\x7f\xfa"
    count = struct.unpack(">H", payload[2:4])[0]
    points = [struct.unpack(">HH", payload[4 + 4 * i : 8 + 4 * i]) for i in range(count)]
    assert points[0] == points[-1], "closed"
    for x, y in points:
        radius = ((nx / 10 + x / 100 - 55.0) ** 2 + (ny / 10 + y / 100 - 65.0) ** 2) ** 0.5
        assert radius == pytest.approx(15.0, abs=0.01)

    preview = device.driver.transport.commands[-1]
    assert preview[3] == Func.PREVIEW and preview[4] == PreviewState.VECTOR
    assert preview[5:9] == header[5:9], "previews the file just uploaded"


def test_an_lp5_with_outline_preview_off_has_it_switched_on_to_frame_a_circle():
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.driver.transport.settings["g_view"] = 1
    device.driver.transport.settings["buzzer"] = 1

    note = device.frame(Frame(Rect(40.0, 50.0, 30.0, 30.0), FrameShape.CIRCLE))

    assert "Outline Preview" in note
    assert device.driver.transport.settings["g_view"] == 0
    assert device.driver.transport.settings["buzzer"] == 1, "every other setting is left alone"
    assert device.driver.transport.uploads, "and the circle is traced as a file"
    assert device.frame(Frame(Rect(40.0, 50.0, 30.0, 30.0), FrameShape.CIRCLE)) == "", "said once"


def test_an_lp5_frames_the_outline_as_one_path_file_of_every_line():
    import struct

    from pyrograph.document import Point, Transform
    from pyrograph.document import Path as DocPath
    from pyrograph.document import PathObject
    from pyrograph.job import frame_outlines

    square = PathObject(path=DocPath.rect(0, 0, 10, 10), transform=Transform.translate(40, 50))
    hidden = PathObject(path=DocPath.rect(0, 0, 5, 5))
    image = ImageObject(data=b"", width_mm=20.0, height_mm=10.0, transform=Transform.translate(60, 60))
    document = Document(layers=[Layer(objects=[square, image]), Layer(objects=[hidden], visible=False)])
    outlines = frame_outlines(document)
    assert len(outlines) == 2, "the square and the image's box; nothing from the hidden layer"
    assert [Point(60, 60), Point(80, 60), Point(80, 70), Point(60, 70), Point(60, 60)] in outlines

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    frame = Frame.of(document, FrameShape.OUTLINE)
    assert frame.lines() == outlines
    device.frame(frame)
    (upload,) = device.driver.transport.uploads
    assert struct.unpack(">I", upload[18:22])[0] == 2, "one polyline each"
    assert struct.unpack(">HH", upload[11:15]) == (400, 500), "the box's corner in 0.1 mm"
    assert device.driver.transport.commands[-1][4] == PreviewState.VECTOR


def test_an_outline_frame_of_nothing_with_an_outline_is_refused():
    nothing = Frame(Rect(0, 0, 10, 10), FrameShape.OUTLINE)
    assert LP5.cannot_frame(nothing) == "nothing to trace — no visible object has an outline"
    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    with pytest.raises(ValueError, match="nothing to trace"):
        device.frame(nothing)
    assert not device.driver.transport.uploads


def test_the_safe_zone_check_follows_the_outline():
    from pyrograph.document import Point

    inside = ((Point(60.0, 60.0), Point(100.0, 100.0)),)
    corner = ((Point(60.0, 60.0), Point(21.0, 1.0)),)
    assert LP5.frame_in_safe_zone(Frame(Rect(60, 60, 40, 40), FrameShape.OUTLINE, inside))
    assert not LP5.frame_in_safe_zone(Frame(Rect(21, 1, 39, 59), FrameShape.OUTLINE, corner))


def test_an_lp2_cannot_frame_a_circle(device):
    assert FrameShape.CIRCLE not in LP2.frame_shapes
    assert FrameShape.OUTLINE not in LP2.frame_shapes
    sent = len(device.driver.transport.commands)
    with pytest.raises(ValueError, match="circle"):
        device.frame(Frame(Rect(5.0, 2.0, 20.0, 10.0), FrameShape.CIRCLE))
    assert len(device.driver.transport.commands) == sent, "nothing reaches the machine"


def test_the_circle_frame_is_the_largest_inside_the_box():
    points = frame_points(Rect(10.0, 0.0, 40.0, 20.0), FrameShape.CIRCLE)
    assert points[0] == points[-1], "closed"
    for point in points:
        assert ((point.x - 30.0) ** 2 + (point.y - 10.0) ** 2) ** 0.5 == pytest.approx(10.0)
    assert min(p.y for p in points) == pytest.approx(0.0) and max(p.y for p in points) == pytest.approx(20.0)


def test_the_safe_zone_check_follows_the_frame_shape():
    # A circle in the whole best area keeps clear of the corners its box would reach.
    best = Rect(20.0, 0.0, 120.0, 160.0)
    circle = Rect(20.0, 20.0, 120.0, 120.0)
    assert not LP5.frame_in_safe_zone(Frame(best))
    assert LP5.frame_in_safe_zone(Frame(circle, FrameShape.CIRCLE))
    assert not LP5.frame_in_safe_zone(Frame(circle, FrameShape.BOX))
    assert LP5.frame_in_safe_zone(Frame(best, FrameShape.CENTRE))


def test_a_frame_is_refused_off_the_bed_or_in_a_shape_the_machine_cannot_trace():
    assert LP2.cannot_frame(Frame(Rect(5.0, 2.0, 20.0, 10.0))) == ""
    assert "extends beyond the 100 × 100 mm bed" in LP2.cannot_frame(Frame(Rect(-5.0, 2.0, 20.0, 10.0)))
    circle = Frame(Rect(5.0, 2.0, 20.0, 10.0), FrameShape.CIRCLE)
    assert LP2.cannot_frame(circle) == "the LaserPecker 2 has no circle frame"


def test_the_cli_refuses_a_frame_off_the_bed(tmp_path, capsys):
    from argparse import Namespace

    from pyrograph.__main__ import cmd_frame
    from pyrograph.document import Document, Layer, Path, PathObject
    from pyrograph.document.serialize import save_pyg

    off = tmp_path / "off.pyg"
    save_pyg(Document(layers=[Layer(objects=[PathObject(path=Path.rect(-5, 20, 10, 10))])]), off)
    args = Namespace(file=str(off), shape="box", power=1, mock=True, galvo=False, ble=None)
    with pytest.raises(SystemExit, match="^not framing: the motif .* extends beyond"):
        cmd_frame(args)
    assert "tracing" not in capsys.readouterr().out


def test_the_cli_says_when_a_frame_switched_outline_preview_on(tmp_path, capsys, monkeypatch):
    from argparse import Namespace

    from pyrograph import __main__ as cli
    from pyrograph.devices.laserpecker import OUTLINE_PREVIEW_SWITCHED_ON
    from pyrograph.document import Document, Layer, Path, PathObject
    from pyrograph.document.serialize import save_pyg

    device = LaserPeckerDevice.mock(sw_version=800)
    device.driver.transport.settings["g_view"] = 1
    monkeypatch.setattr(cli, "_open_device", lambda args: device)
    design = tmp_path / "design.pyg"
    save_pyg(Document(layers=[Layer(objects=[PathObject(path=Path.rect(40, 50, 30, 30))])]), design)
    cli.main(["frame", str(design), "--shape", "circle"])
    assert OUTLINE_PREVIEW_SWITCHED_ON in capsys.readouterr().out


def test_an_lp5_refuses_a_circle_off_the_bed_before_sending_anything():
    """It used to fail encoding the path file, as struct's "'H' format requires 0 <= number <= 65535"."""
    device = LaserPeckerDevice.mock(sw_version=800)
    sent = len(device.driver.transport.commands)
    with pytest.raises(ValueError, match="^Not framing: the motif .* extends beyond"):
        device.frame(Frame(Rect(-10.0, 50.0, 30.0, 30.0), FrameShape.CIRCLE))
    assert len(device.driver.transport.commands) == sent


def test_a_frame_is_of_what_is_visible():
    from pyrograph.document import Document, Layer, Path, PathObject

    assert Frame.of(Document(layers=[Layer()])) is None
    hidden = Layer(visible=False, objects=[PathObject(path=Path.rect(0, 0, 90, 90))])
    shown = Layer(objects=[PathObject(path=Path.rect(10, 20, 30, 40))])
    frame = Frame.of(Document(layers=[hidden, shown]), FrameShape.CIRCLE)
    assert frame == Frame(Rect(10, 20, 30, 40), FrameShape.CIRCLE)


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
    assert device.driver.sw_version == 800
    assert device.driver.model_recognised
    assert device.profile == LP5
    assert (LP5.width_mm, LP5.height_mm) == (160.0, 160.0)
    assert LP5.best_area == Rect(20.0, 0.0, 120.0, 160.0)


def test_the_mock_engraver_is_an_lp2(device):
    assert device.profile == LP2


def test_an_unknown_firmware_falls_back_to_the_lp2_and_says_why():
    device = LaserPeckerDevice(LaserPecker(_reporting_version(5515)))
    assert device.profile == LP2
    assert device.driver.sw_version == 5515
    assert not device.driver.model_recognised


def test_a_silent_device_still_opens_as_an_lp2():
    class Silent(MockTransport):
        def read_frame(self, timeout: float = 3.0) -> None:
            return None

    device = LaserPeckerDevice(LaserPecker(Silent()))
    assert device.profile == LP2
    assert device.driver.sw_version is None
    assert not device.driver.model_recognised


def test_an_lp5_engraves_at_4k_with_its_own_resolution_code(png_bytes):
    from laserpecker.protocol import Func

    document = Document(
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


def test_a_one_laser_machine_refuses_a_layer_asking_for_another_laser(device, job):
    """An LP5 infrared layer carries infrared settings; an LP2 must not fire them with its blue laser."""
    from dataclasses import replace

    with pytest.raises(ValueError, match="no 1064 nm laser; it has 450 nm"):
        device.run(replace(job, params=replace(job.params, laser_nm=1064)))
    assert device.driver.transport.uploads == [], "nothing may reach the machine"


def test_the_lp5_profile_offers_both_lasers_and_named_resolutions():
    assert [laser.wavelength_nm for laser in LP5.lasers] == [450, 1064]
    assert LP5.laser(1064).frequency_khz == (26, 60)
    assert LP5.laser(450).frequency_khz is None
    assert [name for name, _dpi in LP5.dpi_presets] == ["1K", "2K", "4K", "8K"]
    assert [laser.wavelength_nm for laser in LP2.lasers] == [450], "listed, so other lasers can be refused"


def test_an_lp5_gets_its_rasters_packed_and_an_lp2_does_not(png_bytes, job):
    """The LP5's unpacked (0x10) runner burns every right-to-left row wrongly; LDS sends it 0x60."""
    lp5 = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    lp5_job = _lp5_job(png_bytes)
    lp5.run(lp5_job)
    upload = lp5.driver.transport.uploads[-1]
    stride = (lp5_job.raster.width + 7) // 8
    assert upload[0] == 0x60 and len(upload) == 64 + stride * lp5_job.raster.height

    lp2 = LaserPeckerDevice.mock()
    lp2.run(job)
    upload = lp2.driver.transport.uploads[-1]
    assert upload[0] == 0x10 and len(upload) == 64 + job.raster.width * job.raster.height


def _grey_job(greys=(0, 64, 128, 192, 255)):
    import io

    from PIL import Image

    ramp = Image.new("L", (len(greys), 1))
    ramp.putdata(list(greys))
    buffer = io.BytesIO()
    ramp.save(buffer, format="PNG")
    pitch = 25.4 / 254.0  # one source pixel per dot
    image = ImageObject(data=buffer.getvalue(), width_mm=len(greys) * pitch, height_mm=pitch, mode="greyscale")
    return build_raster_job(Document(layers=[Layer(objects=[image])]), 0)


def test_an_lp2_gets_a_greyscale_image_as_its_greys():
    """Firmware 3.16 fires each dot of a 0x10 raster at its grey's share of print start's power."""
    job = _grey_job()
    assert job.greys and list(job.raster.payload) == [0, 64, 128, 192, 255]
    lp2 = LaserPeckerDevice.mock()
    lp2.run(job)
    upload = lp2.driver.transport.uploads[-1]
    assert upload[0] == 0x10 and list(upload[64:]) == [0, 64, 128, 192, 255]


def test_an_lp5_gets_greys_unpacked_with_the_layers_power_in_the_pixels():
    """As LDS sends its 2.5D images: 0x10, whose greys an LP5 fires at 255 − pixel, ignoring print start's power."""
    lp5 = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    job = _grey_job()
    job.params.power = 50  # black fires at output 128 of 255, a grey at its share of that
    lp5.run(job)
    upload = lp5.driver.transport.uploads[-1]
    assert upload[0] == 0x10 and list(upload[64:]) == [127, 159, 191, 223, 255]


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


def test_a_motif_off_the_bed_is_named_with_the_machines_size():
    assert LP2.outside(Rect(10, 10, 50, 50)) == ""
    assert LP2.outside(None) == ""
    assert LP2.outside(Rect(80, 10, 50, 50)) == (
        "the motif (80, 10) – (130, 60) mm extends beyond the 100 × 100 mm bed of the LaserPecker 2; move it inside"
    )


# ---------------------------------------------------------------------- vector jobs


def _shapes_document(**params):
    from pyrograph.document import Path, PathObject

    return Document(
        layers=[Layer(params=LaserParams(**params), objects=[PathObject(path=Path.rect(60, 80, 5, 5))])],
    )


def test_the_lp5_runs_vectors_and_the_lp2_does_not():
    assert LP5.paths and LP5.raster
    assert LP2.raster and not LP2.paths


def test_a_layer_is_traced_unless_it_holds_an_image_or_is_forced_to_raster(png_bytes):
    shapes = _shapes_document().layers[0]
    assert not LP5.runs_raster(shapes)
    assert LP2.runs_raster(shapes)  # no vector mode at all
    shapes.params.burn_as = "raster"
    assert LP5.runs_raster(shapes)
    image = Layer(objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)])
    assert LP5.runs_raster(image)


def test_an_lp5_vector_job_goes_as_a_g_code_file_with_print_start():
    from laserpecker.protocol import Func

    from pyrograph.job import build_vector_job

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    job = build_vector_job(_shapes_document(power=12, depth=40, laser_nm=1064, frequency_khz=30), 0)
    device.run(job, name="square")

    upload = device.driver.transport.uploads[-1]
    assert upload[0] == 0x20
    text = upload[64:].decode()
    assert "G0 X60.000 Y80.000" in text and text.count("M03S255") == 1
    start = [frame for frame in device.driver.transport.commands if frame[3] == Func.PRINT][-1]
    data = start[4:]
    assert (data[1], 101 - data[2]) == (12, 40)  # power and depth
    assert int.from_bytes(data[7:9], "big") == 600  # nx: 60 mm at 254 dpi
    assert (data[13], data[18]) == (1, 30)  # the IR laser at 30 kHz


def test_a_vector_header_is_always_at_1k_whatever_the_layer_resolution():
    """An 8K header made an LP5 run the passes without firing; the layer's raster resolution must not leak."""
    import struct

    from pyrograph.job import build_vector_job

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(build_vector_job(_shapes_document(dpi=1270.0), 0))
    header = device.driver.transport.uploads[-1][:64]
    assert struct.unpack_from(">H", header, 17)[0] == 254
    assert struct.unpack_from(">HH", header, 13) == (600, 800)  # 60 mm, 80 mm at 10 px/mm


def test_a_vector_job_reports_its_pass_but_no_percentage():
    """An LP5's percentage on a G-code file is its place in the file (87–93 % at once), not the burn."""
    from pyrograph.job import build_vector_job

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(build_vector_job(_shapes_document(passes=2), 0), name="square")
    status = device.status()
    assert status.state is DeviceState.RUNNING
    assert status.progress is None and status.current_pass == 1


def test_a_raster_after_a_vector_job_has_its_percentage_back(png_bytes):
    from pyrograph.job import build_vector_job

    device = LaserPeckerDevice(LaserPecker(_reporting_version(800)))
    device.run(build_vector_job(_shapes_document(), 0), name="square")
    device.abort()
    device.run(_lp5_job(png_bytes))
    assert device.status().progress is not None


def test_the_lp5_safe_zone_is_lds_rounded_rectangle():
    """Straight on the middle 60 % of each side of the best area, curved corners through (26, 8)."""
    from pyrograph.document import Point

    inside = [(80, 80), (20, 80), (140, 80), (80, 0), (80, 160), (44, 0), (116, 160), (26, 8), (20, 40)]
    outside = [(19.9, 80), (25, 5), (20, 10), (140, 150), (135, 2), (10, 80)]
    assert all(LP5.in_safe_zone(Point(*p)) for p in inside)
    assert not any(LP5.in_safe_zone(Point(*p)) for p in outside)
    assert LP2.safe_zone == () and LP2.in_safe_zone(Point(0, 0)), "no zone, nothing outside it"


def test_a_box_is_in_the_safe_zone_only_if_all_four_corners_are():
    assert LP5.box_in_safe_zone(Rect(60, 80, 5, 5))
    assert not LP5.box_in_safe_zone(Rect(20, 0, 120, 160)), "the whole best area reaches the corners"


def test_what_a_machine_cannot_engrave_is_found_before_anything_burns():
    from dataclasses import replace

    from pyrograph.document import ImageObject

    def document(laser_nm=450, mode="dither", **params):
        image = ImageObject(data=b"", width_mm=5.0, height_mm=5.0, mode=mode)
        return Document(layers=[Layer(name="L", params=LaserParams(laser_nm=laser_nm, **params), objects=[image])])

    assert LP5.cannot_engrave(document(1064)) == ""
    assert LP5.cannot_engrave(document(burn_as="relief")) == ""
    assert "1064 nm laser" in LP2.cannot_engrave(document(1064))
    assert "cannot engrave in relief" in LP2.cannot_engrave(document(burn_as="relief"))
    assert "set its passes to 1" in LP5.cannot_engrave(document(burn_as="relief", passes=2))
    assert LP5.cannot_engrave(document(burn_as="relief", passes=2, slice_height_mm=0.0)) == "", "the head stays"
    assert LP5.cannot_engrave(document(passes=2)) == "", "passes are passes on a raster"
    assert LP5.cannot_engrave(document(mode="greyscale", burn_as="relief")) == "", "a depth map"
    assert LP5.cannot_engrave(document(mode="greyscale")) == "", "greys as power, as LDS' 2.5D sends them"
    assert LP2.cannot_engrave(document(mode="greyscale")) == "", "the LP2 burns greys as power"
    assert "cannot burn greys on a raster layer" in replace(LP5, grey_raster=False).cannot_engrave(
        document(mode="greyscale")
    )
    hidden = document(1064)
    hidden.layers[0].visible = False
    assert LP2.cannot_engrave(hidden) == "", "a hidden layer doesn't burn"
    unknown = replace(LP2, lasers=())
    assert unknown.cannot_engrave(document(1064)) == "", "a machine that doesn't say takes any laser"


def test_greyscale_raster_on_the_lp2_burns_with_a_warning_until_tried_on_one():
    from pyrograph.document import ImageObject

    def document(mode="greyscale", **params):
        image = ImageObject(data=b"", width_mm=5.0, height_mm=5.0, mode=mode)
        return Document(layers=[Layer(name="L", params=LaserParams(**params), objects=[image])])

    assert LP2.cannot_engrave(document()) == "", "allowed"
    assert "experimental" in " ".join(LP2.experimental(document()))
    assert LP2.experimental(document(mode="dither")) == []
    assert LP5.experimental(document()) == [], "burnt on an LP5, its fault documented"
