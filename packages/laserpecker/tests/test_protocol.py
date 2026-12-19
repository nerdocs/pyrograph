"""Protocol tests.

The expected byte strings were derived from LDS 2.12.1's own encoder (``LaserpeckerBuffer``), the payload
encodings from executing its ``image_bg.wasm`` on synthetic images.
"""

import pytest

from laserpecker import protocol as p
from laserpecker.imaging import pack_bits
from laserpecker.transport import _FrameAssembler


def test_frame_layout_and_checksum():
    frame = p.build_frame(0x02, [(2, 1), (0x0100, 2)])
    assert frame == bytes([0xAA, 0xBB, 6, 0x02, 0x02, 0x01, 0x00, 0x00, 0x05])
    assert p.frame_complete(frame)


def test_checksum_covers_func_and_data_only():
    frame = p.build_frame(0xFF, [(0, 1)] * 5)
    assert frame[:4] == bytes([0xAA, 0xBB, 8, 0xFF])
    assert frame[-2:] == bytes([0x00, 0xFF])


def test_status_query_is_eleven_bytes():
    assert p.query(p.Query.STATUS) == bytes([0xAA, 0xBB, 8, 0, 0, 0, 0, 0, 0, 0, 0])


def test_print_start_inverts_depth():
    frame = p.print_start(file_id=1, power=30, depth=40, nx=0, ny=0)
    assert frame[4] == p.PrintState.START
    assert frame[5] == 30
    assert frame[6] == 101 - 40


def test_preview_uses_tenths_of_a_millimetre():
    frame = p.preview_rect(x_mm=5.0, y_mm=2.5, w_mm=10.0, h_mm=20.0, power=3)
    body = frame[4:]
    assert body[1:3] == (100).to_bytes(2, "big")  # width 10 mm
    assert body[3:5] == (200).to_bytes(2, "big")  # height 20 mm
    assert body[5:7] == (50).to_bytes(2, "big")  # x 5 mm
    assert body[7:9] == (25).to_bytes(2, "big")  # y 2.5 mm


def test_a_multi_rectangle_preview_lists_each_rectangle_in_tenths():
    frame = p.preview_rects([(5.0, 2.5, 0.1, 0.1), (60.0, 80.0, 10.0, 20.0)], power=3)
    body = frame[4:]
    assert body[:3] == bytes([p.PreviewState.MULTI_RECTANGLE, 3, 2])  # state, power, count
    assert body[3:11] == b"".join(v.to_bytes(2, "big") for v in (50, 25, 1, 1))
    assert body[11:19] == b"".join(v.to_bytes(2, "big") for v in (600, 800, 100, 200))
    assert len(body) == 19 + 2  # and the checksum


def test_a_multi_rectangle_preview_fits_one_frame():
    p.preview_rects([(0.0, 0.0, 0.1, 0.1)] * p.MAX_PREVIEW_RECTS)
    with pytest.raises(p.ProtocolError):
        p.preview_rects([(0.0, 0.0, 0.1, 0.1)] * (p.MAX_PREVIEW_RECTS + 1))
    with pytest.raises(p.ProtocolError):
        p.preview_rects([])


def test_a_file_preview_names_the_file_and_the_light_level():
    body = p.preview_file(0x01020304, power=3)[4:-2]
    # state, file id, X, Y (unread by the firmware), custom, px, pwr, obj_d, mount — LDS' layout
    assert body == bytes([1, 1, 2, 3, 4, 0, 0, 0, 0, 0, 4, 3, 0, 0, 1])


def test_a_path_file_matches_lds_point_encoder():
    # svg_to_points_wasm on "M 50 40 L 70 40 L 70 60" with the origin at (40, 30) mm.
    payload = p.path_payload([[(10.0, 10.0), (30.0, 10.0), (30.0, 30.0)]])
    assert payload == bytes.fromhex("7ffe000303e803e80bb803e80bb80bb87ffa")


@pytest.mark.parametrize("point", [(-0.5, 1.0), (1.0, -0.5), (700.0, 1.0)])
def test_a_path_point_off_the_file_says_so(point):
    """It used to fail as struct's "'H' format requires 0 <= number <= 65535"."""
    with pytest.raises(p.ProtocolError, match="off the bed"):
        p.path_payload([[(1.0, 1.0), point]])


def test_a_path_header_lays_out_the_box_and_polyline_count():
    header = p.path_header(
        file_id=0x01020304, width=300, height=200, nx=400, ny=500, dpi=254, polylines=2, name="x"
    )
    assert header[0] == p.DataTag.PATH
    assert header[1:5] == bytes.fromhex("012c00c8")  # w, h
    assert header[5:9] == bytes.fromhex("01020304")
    assert header[11:15] == bytes.fromhex("019001f4")  # nx, ny
    assert header[16:18] == (254).to_bytes(2, "big")
    assert header[18:22] == (2).to_bytes(4, "big")
    assert header[34:35] == b"x" and len(header) == 64


def test_a_header_name_drops_what_a_fat_file_name_cannot_hold():
    assert p.header_name('a/b:c*d?"e<f>g|h\\i\nj') == b"a_b_c_d__e_f_g_h_i_j"
    assert p.header_name("Münze (1)") == "Münze (1)".encode()


def test_file_transfer_adds_header_length():
    frame = p.open_file_transfer(1000)
    assert int.from_bytes(frame[5:9], "big") == 1064


def test_raster_header():
    header = p.raster_header(
        file_id=0xDEADBEEF, width=320, height=240, nx=10, ny=20, px=4, dpi=254, name="test"
    )
    assert len(header) == 64
    assert header[0] == p.DataTag.RASTER
    assert header[1:3] == (320).to_bytes(2, "big")
    assert header[3:5] == (240).to_bytes(2, "big")
    assert header[5:9] == bytes.fromhex("deadbeef")
    assert header[9] == 4
    assert header[10:12] == (10).to_bytes(2, "big")
    assert header[12:14] == (20).to_bytes(2, "big")
    assert header[14:16] == (254).to_bytes(2, "big")
    assert header[34:38] == b"test"


def test_packed_header_uses_compressed_tag():
    assert p.raster_header(1, 8, 8, 0, 0, 4, 254, packed=True)[0] == p.DataTag.RASTER_PACKED


def test_a_long_name_is_cut_at_a_character_boundary():
    name = "x" * 28 + "ü"  # the "ü" is two bytes and only one fits
    for header in (p.raster_header(1, 8, 8, 0, 0, 4, 254, name=name), p.gcode_header(1, 8, 8, 0, 0, 254, 3, name=name)):
        field = header[34:63].rstrip(b"\0")
        assert field == b"x" * 28
        field.decode("utf-8")


def test_bit_packing_matches_wasm_output():
    # LDS' image_to_dither_stream with compress=1 on a 16x8 image with a single black pixel
    # at (0,0) returns 7f ff ff … — MSB first, 0 = burn.
    mono = [255] * (16 * 8)
    mono[0] = 0
    packed = pack_bits(mono, 16, 8)
    assert packed[:2] == bytes([0x7F, 0xFF])
    assert len(packed) == 16


def test_bit_packing_pads_rows_to_byte_boundary():
    mono = [0] * (12 * 4)
    assert len(pack_bits(mono, 12, 4)) == 8  # ceil(12/8) * 4


def test_status_parser():
    body = bytes(
        [0x00, 0x06, 0x04, 0x2A, 0x1E, 0x32, 0x00]  # func, mode, w_state, rate, laser, speed, error
        + [0x00, 0x00, 0x00, 0x00, 0x01]  # padding + file id
        + [0x19, 0x00, 0x01, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]
    )
    frame = bytes([0xAA, 0xBB, len(body) + 2]) + body + b"\x00\x00"
    status = p.parse_status(frame)
    assert status.mode == p.WorkMode.IDLE
    assert status.rate == 42
    assert status.laser == 30
    assert status.file_id == 1
    assert status.error_text == "no error"
    assert not status.finished  # w_state == 4 means still running


def test_version_parser():
    frame = bytes([0xAA, 0xBB, 0x0A, 0x00, 0x01, 0x72, 0x01, 0x02, 0x03, 0x04, 0x00, 0x00])
    version = p.parse_version(frame)
    assert version.sw_version == 370  # 0x0172 → LP2 range 370~399
    assert version.hw_version == 0x1234


def test_frames_are_cut_apart_when_they_arrive_together():
    assembler = _FrameAssembler()
    assembler.feed(p.query(p.Query.STATUS) + p.stop())
    assert assembler.get(0.0) == p.query(p.Query.STATUS)
    assert assembler.get(0.0) == p.stop()


def test_a_stray_header_byte_does_not_swallow_the_frames_behind_it():
    """0xAA turns up in payload noise. Waiting for it to become a frame would never end."""
    assembler = _FrameAssembler()
    assembler.feed(b"\xaa\x00\x11\x22" + p.stop())
    assert assembler.get(0.0) == p.stop()


# Captured from an LP5 on firmware 8.0.0 (2026-12-04): settings reply, and the two writes that toggled free
# mode on and back off — the device acknowledged both and only ``free`` changed.
LP5_SETTINGS = bytes.fromhex("aabb1800000100010100000001000000000000000000000002 0006".replace(" ", ""))
LP5_FREE_ON = "aa bb 17 06 01 01 01 00 01 00 00 00 01 00 00 00 00 00 00 00 00 00 00 00 00 0b"
LP5_FREE_OFF = "aa bb 17 06 01 00 01 00 01 00 00 00 01 00 00 00 00 00 00 00 00 00 00 00 00 0a"


def test_settings_reply_from_an_lp5():
    settings = p.parse_settings(LP5_SETTINGS)
    assert settings["free"] == 0 and settings["safe"] == 1 and settings["buzzer"] == 1
    assert settings["g_view"] == 1 and settings["key_view"] == 1 and settings["led_level"] == 2
    assert "fan_level" not in settings, "the LP5 reply ends before it"


def test_settings_write_matches_the_frames_that_worked_on_the_lp5():
    settings = p.parse_settings(LP5_SETTINGS)
    assert p.write_settings({**settings, "free": 1}).hex(" ") == LP5_FREE_ON
    assert p.write_settings(settings).hex(" ") == LP5_FREE_OFF
    assert p.write_settings({**settings, "z_dir": 2})[4 + 7] == 0, "LDS sends z_dir 2 as 0"
