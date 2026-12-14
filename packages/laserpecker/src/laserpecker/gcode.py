"""G-code files for a LaserPecker's vector jobs, written the way Design Space writes them.

Design Space (LDS) turns a vector job into G-code with its ``svg2gcode`` (a WebAssembly module), uploads it as
a file with header tag ``0x20`` and starts it like any other job. Running that module on a 5 mm square gives:

```
G90
G21
M8F10920M5S0
G1S255
F12000
M05S0
G0 X60.000 Y80.000
M03S255
G1 X65.000 Y80.000
...
M05S0
M05
```

Coordinates are the device's own millimetres, the same space a raster's origin is given in, with three
decimals. Each path is a jump (``G0``), laser on, straight moves, laser off.

``F`` and ``S`` only mean "move" and "laser on" in a file: the firmware replaces them with print start's
speed and power (``docs/relief-and-gcode-files.md`` in the laserpecker-lp5 notes). The header's ``F``
follows LDS' formula all the same, so a file reads like one of theirs.

One addition: ``M3042 S0.01``, which LDS sends in its relief files, sets the galvo's grid to 0.01 mm instead
of 0.04. Without it every coordinate is rounded to the nearest 0.04 mm.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterable, Sequence

Point = tuple[float, float]


def _number(value: float) -> str:
    text = f"{value:.3f}"
    return "0.000" if text == "-0.000" else text


def vector_gcode(paths: Iterable[Sequence[Point]], depth: int = 10, fine_grid: bool = True) -> str:
    """G-code for ``paths``, each a polyline in device millimetres, burnt in the order given.

    ``depth`` only fills in the header's ``F`` the way LDS does (``12120 − depth × 120``); the speed that
    counts comes from print start. A path of fewer than two points burns nothing and is left out.
    """
    lines = ["G90", "G21"]
    if fine_grid:
        lines.append("M3042 S0.01")
    lines += [f"M8F{int(12120 - depth / 100 * 12000)}M5S0", "G1S255", "F12000", "M05S0"]
    for path in paths:
        if len(path) < 2:
            continue
        x, y = path[0]
        lines.append(f"G0 X{_number(x)} Y{_number(y)}")
        lines.append("M03S255")
        for x, y in path[1:]:
            lines.append(f"G1 X{_number(x)} Y{_number(y)}")
        lines.append("M05S0")
    lines.append("M05")
    return "\n".join(lines) + "\n"


def lift_gcode(change_mm: float, end: bool = False) -> str:
    """The lines that move the head ``change_mm`` up (positive) or down (negative), then switch the laser
    off, and end the program if ``end``: what LDS puts after each slice of a relief.

    ``M3020 S<mm>`` lifts and ``M3021 S<mm>`` lowers, each by ``ceil(S × 100)`` hundredths of a millimetre
    (firmware 8.0.9, confirmed on the machine), so the distance is written in whole hundredths. A change
    of zero moves nothing and writes no move.
    """
    hundredths = round(abs(change_mm) * 100)
    lines = []
    if hundredths:
        lines.append(f"{'M3020' if change_mm > 0 else 'M3021'} S{hundredths / 100:.2f}")
    lines.append("M5 S0")
    if end:
        lines.append("M2")
    return "\n".join(lines) + "\n"


def line_count(gcode: str) -> int:
    """The header's line count, counted as LDS counts it: ``gcode.split("\\n").length``."""
    return len(gcode.split("\n"))


def file_id_for_gcode(gcode: bytes, nx: int, ny: int, dpi: float) -> int:
    """The file ID to upload under, derived from the content like a raster's
    (:func:`~laserpecker.imaging.file_id_for_raster` says why it must not come from the name)."""
    digest = hashlib.md5()
    digest.update(b"gcode" + struct.pack(">HHH", nx, ny, int(dpi)))
    digest.update(gcode)
    return int.from_bytes(digest.digest()[:4], "big")
