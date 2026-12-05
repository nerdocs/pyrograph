"""Vector jobs as G-code files: the text LDS would write, its header, and the upload."""

import struct

from laserpecker.device import LaserPecker
from laserpecker.gcode import line_count, vector_gcode
from laserpecker.protocol import DataTag, gcode_header
from laserpecker.transport import MockTransport

SQUARE = [[(60.0, 80.0), (65.0, 80.0), (65.0, 85.0), (60.0, 85.0), (60.0, 80.0)]]


def test_the_g_code_reads_like_design_spaces():
    """LDS' own svg2gcode, run on a 5 mm square at depth 10, gives exactly these lines, apart from the
    finer grid (M3042) we add."""
    assert vector_gcode(SQUARE, depth=10).split("\n") == [
        "G90",
        "G21",
        "M3042 S0.01",
        "M8F10920M5S0",
        "G1S255",
        "F12000",
        "M05S0",
        "G0 X60.000 Y80.000",
        "M03S255",
        "G1 X65.000 Y80.000",
        "G1 X65.000 Y85.000",
        "G1 X60.000 Y85.000",
        "G1 X60.000 Y80.000",
        "M05S0",
        "M05",
        "",
    ]


def test_the_finer_grid_can_be_left_out_and_empty_paths_are():
    text = vector_gcode([[(1.0, 2.0)], *SQUARE], fine_grid=False)
    assert "M3042" not in text
    assert text.count("M03S255") == 1  # a single point burns nothing


def test_the_line_count_is_lds_split_length():
    assert line_count("G90\nM05\n") == 3


def test_the_header_lays_out_like_gen_gcode_data_command():
    header = gcode_header(file_id=0x01020304, width=50, height=60, nx=600, ny=800, dpi=254, lines=17, name="sq")
    assert len(header) == 64 and header[0] == DataTag.GCODE == 0x20
    assert struct.unpack_from(">HHIIHHH", header, 1) == (50, 60, 0x01020304, 17, 600, 800, 254)
    assert header[34:36] == b"sq"


def test_a_g_code_file_is_uploaded_with_its_header():
    device = LaserPecker(MockTransport(sw_version=800))
    text = vector_gcode(SQUARE)
    file_id = device.upload_gcode(text, 60.0, 80.0, 5.0, 5.0, dpi=254.0, name="square")
    upload = device.transport.uploads[-1]
    assert upload[0] == 0x20
    assert struct.unpack_from(">I", upload, 5)[0] == file_id
    # 60 mm at 10 px/mm, rounded down; 5 mm rounded up
    assert struct.unpack_from(">HH", upload, 1) == (50, 50)
    assert struct.unpack_from(">HH", upload, 13) == (600, 800)
    assert upload[64:].decode() == text
    assert device.gcode_origin(60.0, 80.0, 254.0) == (600, 800)


def test_changing_the_g_code_changes_the_file_id():
    device = LaserPecker(MockTransport(sw_version=800))
    first = device.upload_gcode(vector_gcode(SQUARE), 60, 80, 5, 5, dpi=254.0)
    moved = [[(x + 1, y) for x, y in SQUARE[0]]]
    second = device.upload_gcode(vector_gcode(moved), 61, 80, 5, 5, dpi=254.0)
    assert first != second
