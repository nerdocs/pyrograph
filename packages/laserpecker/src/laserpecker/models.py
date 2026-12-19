"""What each LaserPecker model is, keyed by the firmware version it reports.

The numbers come from LaserPecker Design Space's own device table, ``pc_device_config_v15.json``
(``https://laserpecker-prod.oss-accelerate.aliyuncs.com/config/``). The model is recognised the way LDS does
it: by which ``softwareVersionRange`` the version query's ``SW_Version`` falls into.

Coordinates on the wire are millimetres from the top-left corner of the model's full area
(``widthPhys`` × ``heightPhys``). LDS draws its canvas at that size and sends an object's bounding box
unchanged, so the host must use the same area or every position comes out shifted.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LaserSource:
    """One laser in the head. ``type`` is the ``ltype`` byte of print start.

    LDS' engrave dialog offers exactly ``{0: "450nm", 1: "1064nm"}`` and sends the choice as ``ltype``.
    (A source comment in LDS has it the other way round; the dialog is what runs.)
    """

    type: int
    wavelength_nm: int
    watts: float
    frequency_khz: tuple[int, int] | None = None
    """Range of the pulse frequency this laser takes, or ``None`` if it takes none. LDS shows the field
    only for the 1064 nm laser, 26–60 kHz, starting at 26."""


LP5_DEPTH_SPEED_MM_S = (
    9949.69, 9214.78, 8291.26, 7430.21, 6476.44, 5605.92, 4941.45, 4330.13, 3877.93, 3457.31, 3114.32,
    2793.96, 2578.58, 2374.10, 2180.27, 2014.70, 1874.43, 1740.52, 1628.45, 1521.05, 1418.23, 1333.67,
    1252.36, 1174.23, 1111.51, 1050.93, 981.01, 936.05, 881.69, 829.33, 788.86, 740.03, 702.35, 665.87,
    630.58, 596.46, 563.51, 531.69, 504.77, 478.70, 453.46, 429.05, 408.78, 385.87, 363.76, 345.43,
    327.67, 310.46, 293.81, 277.71, 262.14, 247.11, 232.60, 220.90, 207.34, 196.42, 183.77, 173.60,
    163.77, 154.28, 145.11, 136.27, 127.75, 119.54, 111.65, 104.06, 98.21, 91.17, 84.43, 79.24, 73.02,
    68.24, 63.65, 58.16, 53.97, 49.94, 45.62, 41.52, 38.04, 34.73, 31.59, 28.60, 25.77, 23.10, 20.58,
    18.21, 16.26, 14.42, 12.46, 10.64, 9.17, 7.80, 6.36, 5.22, 4.18, 3.24, 2.40, 1.65, 1.01, 0.46,
)
"""What an LP5 makes of depth 1–100 (index = depth − 1) when print start's speed is 0: its firmware's curve
(``0x08030e30`` in 8.0.9), run under emulation for every depth (``scripts/fwemu_speed.py --table`` in the
laserpecker-lp5 notes). Used for vector (G-code) jobs; a bitmap job does not move at a speed at all."""


@dataclass(frozen=True)
class Model:
    name: str
    key: str
    """Short name for the command line: ``lp2``, ``lp5``."""

    versions: tuple[tuple[int, int], ...]
    """Inclusive ``SW_Version`` ranges."""

    area_mm: tuple[float, float]
    """Full coordinate space, width × height (LDS ``widthPhys`` × ``heightPhys``)."""

    dpi_px: dict[float, int]
    """Resolution in DPI → the ``px`` byte of the raster header and preview."""

    dpi_names: dict[float, str] = field(default_factory=dict)
    """What LDS calls each resolution: "1K", "2K", …"""

    best_area_mm: tuple[float, float] | None = None
    """Where the laser does its best work, centred in :attr:`area_mm` (LDS ``bestWidthPhys`` ×
    ``bestHeightPhys``). ``None`` where the whole area is equally good."""

    lasers: tuple[LaserSource, ...] = field(default_factory=tuple)

    safe_zone_ratio: tuple[float, float] | None = None
    """How much of each side of the best area is straight in LDS' "optimal laser engraving area" (its
    ``validWidthRatio``, ``validHeightRatio``): a rectangle with curved corners drawn on the best area, outside
    which LDS warns when framing. ``None`` where LDS draws none.

    On an LP5 the beam can't reach the bed in the outer corners of the best area: a burnt outline of it faded
    there. The firmware only clamps to the rectangle, so the corners are the client's to keep away from."""

    packed_versions: tuple[tuple[int, int], ...] = ()
    """``SW_Version`` ranges that accept 1-bit packed rasters (LDS ``supportDitheringRange``)."""

    packed_rasters: bool = False
    """Send every raster packed (``0x60``, one bit per pixel) rather than one byte per pixel (``0x10``).

    LDS does this for the LP5, whose device entry lists no ``supportDitheringRange`` (its
    ``getVersionKey`` then answers "compress"). It matters: the LP5's ``0x10`` runner (firmware 8.0.9,
    ``0x080283cc``) scans rows back and forth but, on every right-to-left row, fires each dot at the level
    of the row's *last* pixel. So half the rows burn a line or nothing. The ``0x60`` runner reads both
    directions correctly and applies print start's power. Measured on an LP5: packed squares burnt in both
    directions and at the power asked for. The LP2 keeps its unpacked rasters, which work."""
    grey_rasters: bool = False
    """Burns each dot of an unpacked (``0x10``) raster at its own strength, so a raster can carry greys.

    The LP2 (firmware 3.16, ``0x0800d026``, emulated in the laserpecker-lp5 notes, not yet burnt): print
    start's power becomes a level, ``trunc((power − 1) × 250 / 99 + 5)``, and each dot fires at
    ``trunc(level × (255 − pixel) / 255)`` for the usual dwell, skipped at 40 or less, in both directions.
    So a grey is a share of the layer's power, black the whole of it — and at power 15 or less nothing
    burns.

    The LP5 fires each dot at ``255 − pixel`` (:attr:`pixel_power`), as LDS' 2.5D mode uses it, but its
    runner is broken on right-to-left rows: every dot of such a row fires at the level of the row's *last*
    pixel (8.0.9, ``0x0802856c``; burnt with LDS' 2.5D: rows ending in white burnt nothing). Sent anyway, as
    LDS sends it, since no other format it takes from a file carries a power per dot
    (``docs/protocol.md`` §5.3, §7)."""

    grey_rasters_experimental: bool = False
    """:attr:`grey_rasters` is worked out from the firmware and emulated, but has never been burnt on the
    machine: the LP2. A job using it is sent, with a warning, until someone has tried it on real hardware."""

    pixel_power: bool = False
    """Fires each dot of an unpacked raster at ``255 − pixel`` and ignores print start's power, as an LP5
    does, so the layer's power has to be written into the pixels (:func:`~laserpecker.imaging.with_dot_power`)."""
    safety_interlock: bool = False
    """Status error 1 ("not in a safe state") is known to mean an interlock is open, so no job may start.

    Measured on the LP5: its front guard and its USB fan raise it. Not set for the LP2, where the same
    error turns up right after boot and engraving works regardless — blocking there would stop machines
    that are fine. Free-mode handling follows the same flag. Set it for a model once its meaning has been
    checked on one."""

    depth_speed_mm_s: tuple[float, ...] = ()
    """The speed each depth stands for on a vector job, where it is known (index = depth − 1)."""

    raster_speed: bool = True
    """Whether a bitmap job uses print start's speed. Neither the LP2 nor the LP5 does: both burn a bitmap
    dot by dot and dwell on each for a time set by depth alone (:attr:`dot_dwell_us`). Left on where nobody
    has looked."""

    dot_dwell_us: float = 0.0
    """How long a bitmap dot burns per step of depth, in µs, where it is known: 20 on both the LP2 (3.16,
    ``0x0800c8fc``) and the LP5 (8.0.9, ``0x080283cc``), so depth 10 is 200 µs a dot."""

    gcode_files: bool = False
    """Runs uploaded G-code files (header tag ``0x20``): vector jobs, each line a move of the galvo.

    LDS uses these on an LP5 for relief and metal cutting, and for every vector job on firmware without
    its newer ``0x30`` point format. Set once a model has run one."""

    multi_preview: bool = False
    """Takes a multi-rectangle preview (``0x02`` state 12): LDS' setting config lists ``multi_preview`` for
    firmware 800–899 and 8000–8499 (the LP5) and newer models, not the LP2. LDS offers it as an
    experimental setting. An LP5 traces 24 dots sent this way, repeating until stopped (2026-12-13)."""

    vector_preview: bool = False
    """Traces a stored path (``0x30``) or G-code file with the preview light (``0x02`` state 1), as drawn,
    while its "Outline Preview" setting is on (``g_view`` 0). Read from the LP5's firmware (8.0.9, runner
    ``0x080272e0``) and traced on one (2026-12-13). LDS previews this way (its editor's ``LPVectorPreview``)
    when Outline Preview is on, on firmware 800–899, 8000–8499 and newer, in plane mode."""

    @property
    def has_frequency(self) -> bool:
        """Some laser on this model takes a pulse frequency (LDS ``hasFrequency``)."""
        return any(laser.frequency_khz for laser in self.lasers)

    def laser(self, wavelength_nm: int) -> LaserSource | None:
        return next((laser for laser in self.lasers if laser.wavelength_nm == wavelength_nm), None)

    def matches(self, sw_version: int) -> bool:
        return any(lo <= sw_version <= hi for lo, hi in self.versions)

    def dpi_for(self, resolution: str) -> float:
        """The DPI behind one of the model's resolution names ("1K", "2K", …)."""
        for dpi, name in self.dpi_names.items():
            if name.lower() == resolution.lower():
                return dpi
        raise ValueError(
            f"{self.name} has no resolution {resolution!r}; use one of {', '.join(self.dpi_names.values())}"
        )

    def px_for(self, dpi: float) -> int:
        """The ``px`` byte that selects ``dpi`` in the raster header and print start."""
        px = self.dpi_px.get(dpi)
        if px is None:
            steps = ", ".join(f"{step:g}" for step in sorted(self.dpi_px))
            raise ValueError(f"{self.name} cannot engrave at {dpi:g} dpi; use one of {steps}")
        return px

    def best_area_rect(self) -> tuple[float, float, float, float] | None:
        """The best-work area as ``(x, y, width, height)`` in device millimetres."""
        if self.best_area_mm is None:
            return None
        (w, h), (bw, bh) = self.area_mm, self.best_area_mm
        return ((w - bw) / 2, (h - bh) / 2, bw, bh)


LP2 = Model(
    name="LaserPecker 2",
    key="lp2",
    versions=((300, 399), (3000, 3099), (3500, 3599), (3700, 3799)),
    area_mm=(100.0, 100.0),
    dpi_px={254.0: 4, 338.66666: 3, 508.0: 2},
    dpi_names={254.0: "1K", 338.66666: "1.3K", 508.0: "2K"},
    lasers=(LaserSource(0, 450, 5),),
    packed_versions=((315, 349), (359, 369), (374, 399)),
    grey_rasters=True,
    grey_rasters_experimental=True,
    raster_speed=False,
    dot_dwell_us=20.0,
)

LP5 = Model(
    name="LaserPecker 5",
    key="lp5",
    versions=((800, 899), (8000, 8499)),
    area_mm=(160.0, 160.0),
    best_area_mm=(120.0, 160.0),
    safe_zone_ratio=(0.6, 0.6),
    # 4K and 8K share px 1 in LDS; the header's DPI field tells them apart.
    dpi_px={254.0: 4, 508.0: 2, 846.66666: 1, 1270.0: 1},
    dpi_names={254.0: "1K", 508.0: "2K", 846.66666: "4K", 1270.0: "8K"},
    lasers=(LaserSource(0, 450, 20), LaserSource(1, 1064, 20, frequency_khz=(26, 60))),
    packed_rasters=True,
    grey_rasters=True,
    pixel_power=True,
    safety_interlock=True,
    gcode_files=True,
    multi_preview=True,
    vector_preview=True,
    depth_speed_mm_s=LP5_DEPTH_SPEED_MM_S,
    raster_speed=False,
    dot_dwell_us=20.0,
)

#: What print start's frequency byte carries when the laser takes none — LDS' default.
DEFAULT_FREQUENCY_KHZ = 60

MODELS = (LP2, LP5)


def model_for_version(sw_version: int) -> Model | None:
    """The model whose firmware range contains ``sw_version``, or ``None`` if it is not known."""
    return next((m for m in MODELS if m.matches(sw_version)), None)


def model_for_key(key: str) -> Model:
    """The model with this :attr:`Model.key`."""
    for model in MODELS:
        if model.key == key.lower():
            return model
    raise ValueError(f"unknown LaserPecker model {key!r}; use one of {', '.join(m.key for m in MODELS)}")
