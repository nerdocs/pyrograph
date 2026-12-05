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
    safety_interlock: bool = False
    """Status error 1 ("not in a safe state") is known to mean an interlock is open, so no job may start.

    Measured on the LP5: its front guard and its USB fan raise it. Not set for the LP2, where the same
    error turns up right after boot and engraving works regardless — blocking there would stop machines
    that are fine. Free-mode handling follows the same flag. Set it for a model once its meaning has been
    checked on one."""

    gcode_files: bool = False
    """Runs uploaded G-code files (header tag ``0x20``): vector jobs, each line a move of the galvo.

    LDS uses these on an LP5 for relief and metal cutting, and for every vector job on firmware without
    its newer ``0x30`` point format. Set once a model has run one."""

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
)

LP5 = Model(
    name="LaserPecker 5",
    key="lp5",
    versions=((800, 899), (8000, 8499)),
    area_mm=(160.0, 160.0),
    best_area_mm=(120.0, 160.0),
    # 4K and 8K share px 1 in LDS; the header's DPI field tells them apart.
    dpi_px={254.0: 4, 508.0: 2, 846.66666: 1, 1270.0: 1},
    dpi_names={254.0: "1K", 508.0: "2K", 846.66666: "4K", 1270.0: "8K"},
    lasers=(LaserSource(0, 450, 20), LaserSource(1, 1064, 20, frequency_khz=(26, 60))),
    packed_rasters=True,
    safety_interlock=True,
    gcode_files=True,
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
