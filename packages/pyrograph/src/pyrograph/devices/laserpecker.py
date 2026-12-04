"""The LaserPecker adapter — the only place in the application that speaks LP vocabulary.

Everything device-specific is confined here: the ``px`` byte that selects a resolution, the inverted depth,
the work-mode numbers. Above this module a laser is a laser.
"""

from __future__ import annotations

from laserpecker import models
from laserpecker.device import LaserPecker
from laserpecker.protocol import (
    ProtocolError,
    Query,
    WorkMode,
    parse_version,
    print_start,
    query,
)
from laserpecker.transport import MockTransport, TransportError

from ..document import Rect
from ..job import RasterJob
from .base import DeviceProfile, DeviceState, DeviceStatus


def profile_for_model(model: models.Model) -> DeviceProfile:
    """The application's view of a LaserPecker model: its work area, resolutions and capabilities."""
    best = model.best_area_rect()
    return DeviceProfile(
        name=model.name,
        width_mm=model.area_mm[0],
        height_mm=model.area_mm[1],
        dpi_steps=tuple(sorted(model.dpi_px)),
        best_area=Rect(*best) if best else None,
        raster=True,
        paths=False,  # the line/fill command (0x40) is not decoded yet
        rotary=True,
        autofocus=True,
    )


LP2 = profile_for_model(models.LP2)
LP5 = profile_for_model(models.LP5)

#: How long to wait for the version reply when working out the model. Short, because a silent port
#: must not hold up opening the connection; the status poll reports it offline right after.
DETECT_TIMEOUT_S = 1.5


def detect_model(driver: LaserPecker) -> tuple[models.Model, int | None]:
    """Ask the device for its firmware version and look the model up.

    Returns the model and the version it reported. A device that does not answer, or reports a version
    no model claims, gets the LP2 — the one the protocol was verified on — and the caller can tell from the
    version (``None``, or one :func:`~laserpecker.models.model_for_version` does not know) why.
    """
    try:
        reply = driver.request(query(Query.VERSION), timeout=DETECT_TIMEOUT_S)
        version = parse_version(reply).sw_version
    except (TransportError, ProtocolError):
        return models.LP2, None
    return models.model_for_version(version) or models.LP2, version


_STATE = {
    WorkMode.IDLE: DeviceState.IDLE,
    WorkMode.ENGRAVING: DeviceState.RUNNING,
    WorkMode.PREVIEW: DeviceState.RUNNING,
    WorkMode.ERROR: DeviceState.ERROR,
}


class LaserPeckerDevice:
    """Adapts the ``laserpecker`` driver to :class:`~pyrograph.devices.base.LaserDevice`."""

    def __init__(self, driver: LaserPecker | None = None, model: models.Model | None = None) -> None:
        """Wrap ``driver``. Without ``model``, the device is asked for its firmware version and the model
        follows from that — the work area and resolutions differ between models, and guessing wrong
        shifts every position on the bed."""
        self.driver = driver or LaserPecker()
        self.sw_version: int | None = None
        if model is None:
            model, self.sw_version = detect_model(self.driver)
        self.model = model
        self.profile = profile_for_model(model)

    @classmethod
    def mock(cls) -> "LaserPeckerDevice":
        """A device that only exists in memory — for development without hardware."""
        return cls(LaserPecker(MockTransport()))

    def status(self) -> DeviceStatus:
        try:
            raw = self.driver.status()
        except TransportError as error:
            return DeviceStatus(DeviceState.OFFLINE, message=str(error))
        if raw.w_state == 4:  # held — the same value the driver's status uses to mean "not finished"
            return DeviceStatus(DeviceState.PAUSED, progress=raw.rate)
        state = _STATE.get(raw.mode, DeviceState.IDLE)
        message = raw.error_text if state is DeviceState.ERROR else ""
        return DeviceStatus(state, progress=raw.rate, message=message)

    def frame(self, bounds: Rect, power: int = 1) -> None:
        self.driver.preview(bounds.x, bounds.y, bounds.width, bounds.height, power)

    def stop_frame(self) -> None:
        self.driver.preview_stop()

    def run(self, job: RasterJob, name: str = "pyrograph", progress=None) -> None:
        """Upload the raster and start engraving. Returns once the device has taken the job."""
        px = self.model.dpi_px.get(job.dpi)
        if px is None:
            raise ValueError(
                f"{self.profile.name} cannot engrave at {job.dpi} dpi; "
                f"use one of {', '.join(str(d) for d in self.profile.dpi_steps)}"
            )
        file_id = self.driver.upload_raster(
            job.raster, job.x_mm, job.y_mm, job.dpi, px, name, progress
        )
        self.driver.send(
            print_start(
                file_id=file_id,
                power=job.params.power,
                depth=job.params.depth,
                nx=job.x_px,
                ny=job.y_px,
                times=job.params.passes,
                speed=job.params.speed_mm_s,
            )
        )

    def pause(self) -> None:
        self.driver.pause(True)

    def resume(self) -> None:
        self.driver.pause(False)

    def abort(self) -> None:
        self.driver.abort()

    def close(self) -> None:
        self.driver.close()
