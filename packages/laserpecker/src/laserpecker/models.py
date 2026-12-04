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
    """One laser in the head. ``type`` is the ``ltype`` byte of print start."""

    type: int
    wavelength_nm: int
    watts: float


@dataclass(frozen=True)
class Model:
    name: str
    versions: tuple[tuple[int, int], ...]
    """Inclusive ``SW_Version`` ranges."""

    area_mm: tuple[float, float]
    """Full coordinate space, width × height (LDS ``widthPhys`` × ``heightPhys``)."""

    dpi_px: dict[float, int]
    """Resolution in DPI → the ``px`` byte of the raster header and preview."""

    best_area_mm: tuple[float, float] | None = None
    """Where the laser does its best work, centred in :attr:`area_mm` (LDS ``bestWidthPhys`` ×
    ``bestHeightPhys``). ``None`` where the whole area is equally good."""

    lasers: tuple[LaserSource, ...] = field(default_factory=tuple)
    has_frequency: bool = False
    """Print start's ``frequency`` byte (26–60 kHz) means something on this model."""

    packed_versions: tuple[tuple[int, int], ...] = ()
    """``SW_Version`` ranges that accept 1-bit packed rasters (LDS ``supportDitheringRange``)."""

    def matches(self, sw_version: int) -> bool:
        return any(lo <= sw_version <= hi for lo, hi in self.versions)

    def best_area_rect(self) -> tuple[float, float, float, float] | None:
        """The best-work area as ``(x, y, width, height)`` in device millimetres."""
        if self.best_area_mm is None:
            return None
        (w, h), (bw, bh) = self.area_mm, self.best_area_mm
        return ((w - bw) / 2, (h - bh) / 2, bw, bh)


LP2 = Model(
    name="LaserPecker 2",
    versions=((300, 399), (3000, 3099), (3500, 3599), (3700, 3799)),
    area_mm=(100.0, 100.0),
    dpi_px={254.0: 4, 338.66666: 3, 508.0: 2},
    lasers=(LaserSource(0, 450, 5),),
    packed_versions=((315, 349), (359, 369), (374, 399)),
)

LP5 = Model(
    name="LaserPecker 5",
    versions=((800, 899), (8000, 8499)),
    area_mm=(160.0, 160.0),
    best_area_mm=(120.0, 160.0),
    # 4K and 8K share px 1 in LDS; the header's DPI field tells them apart.
    dpi_px={254.0: 4, 508.0: 2, 846.66666: 1, 1270.0: 1},
    lasers=(LaserSource(0, 450, 20), LaserSource(1, 1064, 20)),
    has_frequency=True,
)

MODELS = (LP2, LP5)


def model_for_version(sw_version: int) -> Model | None:
    """The model whose firmware range contains ``sw_version``, or ``None`` if it is not known."""
    return next((m for m in MODELS if m.matches(sw_version)), None)
