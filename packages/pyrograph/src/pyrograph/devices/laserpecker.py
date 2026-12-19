"""The LaserPecker adapter — the only place in the application that speaks LP vocabulary.

Everything device-specific is confined here: the ``px`` byte that selects a resolution, the inverted depth,
the work-mode numbers. Above this module a laser is a laser.
"""

from __future__ import annotations

from laserpecker import models
from laserpecker.device import IDENTIFY_TIMEOUT_S, LaserPecker
from laserpecker.gcode import lift_gcode, vector_gcode
from laserpecker.imaging import with_dot_power
from laserpecker.protocol import ProtocolError, Query, Status, WorkMode, parse_name, print_start, query
from laserpecker.transport import MockTransport, TransportError

from ..document import LaserParams, Point, Rect
from ..job import RasterJob, VectorJob
from ..relief import ReliefSlice
from .base import (
    CENTRE_DOT_MM,
    DeviceProfile,
    DeviceState,
    DeviceStatus,
    Frame,
    FrameShape,
    LaserOption,
)

CIRCLE_SEGMENTS = 180
"""How many straight pieces a circle frame is drawn with as a path file: 2° each, so a 100 mm circle strays
from the true one by under 0.04 mm."""

OUTLINE_PREVIEW_SWITCHED_ON = (
    "Switched on the engraver's Outline Preview setting, so it traces the frame as drawn rather than as its box"
)


def rounded_zone(area: Rect, ratio_w: float, ratio_h: float, steps: int = 16) -> tuple[Point, ...]:
    """LDS' "optimal laser engraving area" on ``area``, as a polygon.

    The same shape LDS' canvas draws (``__render``): each side keeps its middle ``ratio`` straight, centred,
    and each corner is a quadratic curve from the end of one straight to the start of the next, with the
    area's corner as its control point. The curves are flattened into ``steps`` segments each.
    """
    x0, y0, w, h = area.x, area.y, area.width, area.height
    half_w, half_h = w * ratio_w / 2, h * ratio_h / 2
    cx, cy = x0 + w / 2, y0 + h / 2
    x1, y1 = x0 + w, y0 + h
    corners = (  # (start, control, end) for each corner, going round clockwise on screen from the top
        ((x1 - (w / 2 - half_w), y0), (x1, y0), (x1, cy - half_h)),
        ((x1, cy + half_h), (x1, y1), (cx + half_w, y1)),
        ((cx - half_w, y1), (x0, y1), (x0, cy + half_h)),
        ((x0, cy - half_h), (x0, y0), (cx - half_w, y0)),
    )
    points: list[Point] = []
    for (sx, sy), (kx, ky), (ex, ey) in corners:
        for step in range(steps + 1):
            t = step / steps
            u = 1 - t
            points.append(Point(u * u * sx + 2 * u * t * kx + t * t * ex, u * u * sy + 2 * u * t * ky + t * t * ey))
    return tuple(points)


def profile_for_model(model: models.Model) -> DeviceProfile:
    """The application's view of a LaserPecker model: its work area, resolutions and capabilities."""
    best = model.best_area_rect()
    zone = rounded_zone(Rect(*best), *model.safe_zone_ratio) if best and model.safe_zone_ratio else ()
    return DeviceProfile(
        name=model.name,
        width_mm=model.area_mm[0],
        height_mm=model.area_mm[1],
        dpi_steps=tuple(sorted(model.dpi_px)),
        dpi_presets=tuple((model.dpi_names[dpi], dpi) for dpi in sorted(model.dpi_names)),
        # Listed on a one-laser machine too, so a layer asking for another laser can be refused; the layer
        # panel only offers a choice where there is one.
        lasers=tuple(
            LaserOption(laser.wavelength_nm, f"{laser.wavelength_nm} nm", laser.frequency_khz)
            for laser in model.lasers
        ),
        best_area=Rect(*best) if best else None,
        safe_zone=zone,
        raster=True,
        # Vector jobs go as G-code files (0x20) where the model runs them; the LP2's own line format
        # (0x40) is not decoded.
        paths=model.gcode_files,
        # Relief goes the same way, with the lift moving between slices (M3020/M3021 in the file).
        relief=model.gcode_files,
        grey_raster=model.grey_rasters,
        grey_raster_experimental=model.grey_rasters_experimental,
        rotary=True,
        autofocus=True,
        # The circle and the outline are uploaded path files, traced: only where the firmware traces files.
        frame_shapes=(FrameShape.BOX, FrameShape.CENTRE)
        + ((FrameShape.CIRCLE, FrameShape.OUTLINE) if model.vector_preview else ()),
        depth_speeds=model.depth_speed_mm_s,
        raster_speed=model.raster_speed,
        dot_dwell_us=model.dot_dwell_us,
    )


LP2 = profile_for_model(models.LP2)
LP5 = profile_for_model(models.LP5)

VECTOR_HEADER_DPI = 254.0
"""The resolution a vector job's header is given at (1K), as LDS always sends it: 10 px per mm."""


def query_name(driver: LaserPecker) -> str:
    """The name the device reports for itself. Short timeout: an LP2 does not answer this one."""
    return parse_name(driver.request(query(Query.NAME), timeout=IDENTIFY_TIMEOUT_S)) or ""


#: Shown while the device reports error 1, LDS' "not in a safe state and free mode is off". On an LP5 both
#: an open front guard and an unplugged fan raise it, and it clears as soon as the cause is gone (measured,
#: idle and framing alike). The fan also drops ``cover_conn`` to 0, so the two can be told apart; anything
#: else that might raise it gets the guard's wording, the likelier cause.
UNSAFE = "Not in a safe state — is the guard open?"
UNSAFE_FAN = "Not in a safe state — is the fan plugged in?"
FREE_MODE = "Free mode is on, which PyroGraph does not support"


def blocked_reason(raw: Status, free_mode: bool | None, model: models.Model) -> str:
    """Why a LaserPecker in this status must not engrave, or empty when it may.

    Only for a model whose interlock has been checked (:attr:`~laserpecker.models.Model.safety_interlock`);
    any other gets nothing here, as before this check existed.
    """
    if not model.safety_interlock:
        return ""
    if raw.error == 1:
        return UNSAFE_FAN if raw.cover_conn == 0 else UNSAFE
    return FREE_MODE if free_mode else ""


#: What an LP5 on standby says: nothing sent from here wakes it (stop, alarm off, continue and G-code all
#: tried), only its own button.
ASLEEP = "asleep — wake it with the pause button on the machine"


_STATE = {
    WorkMode.IDLE: DeviceState.IDLE,
    WorkMode.ENGRAVING: DeviceState.RUNNING,
    WorkMode.PREVIEW: DeviceState.RUNNING,
    WorkMode.ERROR: DeviceState.ERROR,
    WorkMode.ASLEEP: DeviceState.ASLEEP,
}


class LaserPeckerDevice:
    """Adapts the ``laserpecker`` driver to :class:`~pyrograph.devices.base.LaserDevice`."""

    def __init__(self, driver: LaserPecker | None = None) -> None:
        """Wrap ``driver``, whose model — asked of the device unless the driver was given one — decides the
        work area and resolutions. Guessing wrong shifts every position on the bed, so whether the model
        was recognised is :attr:`LaserPecker.model_recognised <laserpecker.device.LaserPecker.model_recognised>`."""
        self.driver = driver or LaserPecker()
        self.model = self.driver.model
        self.profile = profile_for_model(self.model)
        self.identity = self._read_identity()
        """Which unit this is, for settings that belong to one machine rather than a model: the name it
        reports (an LP5 says ``LP5-CE4B32``), or the model's name where it reports none."""
        self.free_mode = self._read_free_mode() if self.model.safety_interlock else None
        """Whether the device is in free mode (engraving allowed without the guard). PyroGraph does not
        support it on a model with a checked interlock: while it is on, no job may start. ``None`` if the
        device did not say, or on a model where it is not looked at."""
        self._vector_job = False
        """Whether the job last started is a vector (G-code file) job, whose percentage means nothing: for
        those the status byte is the firmware's place in the file, not how far the burn has come (an LP5
        reads 87–93 % within half a second, and ends at 93 %)."""

    def _read_identity(self) -> str:
        try:
            name = query_name(self.driver)
        except (TransportError, ProtocolError):
            name = ""
        return name or self.model.name

    def _read_free_mode(self) -> bool | None:
        try:
            return bool(self.driver.settings(timeout=IDENTIFY_TIMEOUT_S).get("free", 0))
        except (TransportError, ProtocolError):
            return None

    def leave_free_mode(self) -> bool:
        """Switch free mode off, leaving every other setting as it is. True once the device confirms it."""
        self.free_mode = bool(self.driver.set_free_mode(False).get("free", 1))
        return not self.free_mode

    @classmethod
    def mock(cls, sw_version: int | None = None) -> "LaserPeckerDevice":
        """A device that only exists in memory — for development without hardware. An LP2 unless
        ``sw_version`` says otherwise (800 for an LP5)."""
        return cls(LaserPecker(MockTransport(sw_version=sw_version)))

    def status(self) -> DeviceStatus:
        try:
            raw = self.driver.status()
        except TransportError as error:
            return DeviceStatus(DeviceState.OFFLINE, message=str(error))
        blocked = blocked_reason(raw, self.free_mode, self.model)
        progress = None if self._vector_job else raw.rate
        if raw.held:  # paused, or a job the machine refused to start and holds
            return DeviceStatus(DeviceState.PAUSED, progress=progress, blocked=blocked, current_pass=raw.print_times)
        state = _STATE.get(raw.mode, DeviceState.IDLE)
        message = raw.error_text if state is DeviceState.ERROR else ASLEEP if state is DeviceState.ASLEEP else ""
        # Status byte 18 is the pass that is burning, from 1 (measured on an LP5 over three passes).
        current_pass = raw.print_times if state is DeviceState.RUNNING else None
        return DeviceStatus(
            state, progress=progress, message=message, blocked=blocked, current_pass=current_pass
        )

    def frame(self, frame: Frame, power: int = 1) -> str:
        """The box is a rectangle preview. The centre is LDS' "Center point": a rectangle preview of a
        0.1 mm square, there. The circle and the outline are uploaded as a path file and previewed, which
        traces them as solid lines — once the machine's Outline Preview setting is on, which this switches
        on if it isn't (and says so in the note returned)."""
        problem = self.profile.cannot_frame(frame)
        if problem:
            raise ValueError(f"Not framing: {problem}")
        if frame.shape is FrameShape.BOX:
            bounds = frame.bounds
            self.driver.preview(bounds.x, bounds.y, bounds.width, bounds.height, power)
            return ""
        if frame.shape is FrameShape.CENTRE:
            ((centre,),) = frame.lines()
            half = CENTRE_DOT_MM / 2
            self.driver.preview(centre.x - half, centre.y - half, CENTRE_DOT_MM, CENTRE_DOT_MM, power)
            return ""
        note = self._switch_on_outline_preview()
        lines = [[(point.x, point.y) for point in line] for line in frame.lines(CIRCLE_SEGMENTS)]
        self.driver.preview_path(lines, power, name="pyrograph frame")
        return note

    def _switch_on_outline_preview(self) -> str:
        """Make sure the machine's "Outline Preview" setting is on (``g_view`` 0): with it off the firmware
        traces a previewed file as its box (8.0.9, status bit ``0x8``, filled at ``0x080373ca``). Asked each
        time, since it can be switched in the vendor app while connected; the setting only changes how a
        file is previewed. A note if it was switched, empty if it was already on."""
        if self.driver.settings(timeout=IDENTIFY_TIMEOUT_S).get("g_view", 1) == 0:
            return ""
        if self.driver.set_outline_preview(True).get("g_view", 1) != 0:
            raise ValueError(
                "The engraver did not take the Outline Preview setting, so it can't trace the frame as drawn"
            )
        return OUTLINE_PREVIEW_SWITCHED_ON

    def stop_frame(self) -> None:
        self.driver.preview_stop()

    def run(self, job: RasterJob | VectorJob, name: str = "pyrograph", progress=None) -> None:
        """Upload the job and start engraving. Returns once the device has taken the job.

        Free mode is asked again first: it can be switched on at the machine or in the vendor app after
        connecting, and the status poll only knows what was read then.
        """
        if self.model.safety_interlock:
            self.free_mode = self._read_free_mode()
            if self.free_mode:
                raise ValueError(f"Not engraving: {FREE_MODE} — switch it off in the vendor app or reconnect")
        self._vector_job = isinstance(job, (VectorJob, ReliefSlice))
        if isinstance(job, VectorJob):
            self._run_vector(job, name, progress)
            return
        if isinstance(job, ReliefSlice):
            self._run_relief_slice(job, name, progress)
            return
        raster = job.raster
        if job.greys:
            if not self.model.grey_rasters:
                raise ValueError(f"{self.profile.name} cannot burn greys on a raster layer")
            if self.model.pixel_power:  # print start's power is ignored: it goes into the pixels
                raster = with_dot_power(raster, job.params.power)
        ltype, frequency = self._laser_settings(job.params.laser_nm, job.params.frequency_khz)
        file_id = self.driver.upload_raster(raster, job.x_mm, job.y_mm, job.dpi, name, progress, greys=job.greys)
        self.driver.send(
            print_start(
                file_id=file_id,
                power=job.params.power,
                depth=job.params.depth,
                nx=job.x_px,
                ny=job.y_px,
                times=job.params.passes,
                speed=job.params.speed_mm_s,
                ltype=ltype,
                frequency=frequency,
            )
        )

    def _run_vector(self, job: VectorJob, name: str, progress) -> None:
        """A vector job, the way LDS sends one: a G-code file (``0x20``), then print start.

        The file carries the outlines in device millimetres, ``nx``/``ny`` the bounding box's corner in
        pixels, which is all print start learns of where the job is. Speed and power come from print start
        as for a raster; the file's own ``F`` and ``S`` are overridden.

        The header's box is always given at :data:`VECTOR_HEADER_DPI`, not at the layer's resolution. An
        LP5 reads the box and origin as 0.1 mm whatever the header's dpi field says, and refuses the job
        (error 6, one beep, nothing burns) when ``nx + w`` or ``ny + h`` passes 1600 (firmware 8.0.9
        ``0x0802beb4``, and measured): at 8K most positions on the bed do. LDS offers no resolution for a
        vector layer either, so it always sends 1K.
        """
        if not self.model.gcode_files:
            raise ValueError(f"{self.profile.name} cannot run vector jobs; switch the layer to raster")
        gcode = vector_gcode(([(p.x, p.y) for p in line] for line in job.polylines), depth=job.params.depth)
        self._send_gcode(gcode, job.bounds, job.params, job.params.passes, name, progress)

    def _run_relief_slice(self, job: ReliefSlice, name: str, progress) -> None:
        """One slice of a deep engraving, the way LDS sends each: its lines as a G-code file, ending with
        the lift's move — one slice height down, or after the last slice back up by all of them.

        Burnt ``passes`` times only where the head doesn't move. Print start's ``times`` repeats the whole
        file, the lift's move included, so with a slice height a second pass would also step down a second
        time; that is refused. At slice height zero the file holds no move and the passes are just passes.
        """
        if not self.profile.relief:
            raise ValueError(f"{self.profile.name} cannot engrave in relief")
        passes = job.params.passes
        if passes != 1 and job.z_after_mm:
            raise ValueError(
                "a relief layer that moves the head burns each slice once; set its passes to 1, or its slice "
                "height to 0"
            )
        gcode = vector_gcode(([(p.x, p.y) for p in line] for line in job.polylines), depth=job.params.depth)
        gcode += lift_gcode(job.z_after_mm, end=job.index == job.count - 1)
        self._send_gcode(gcode, job.bounds, job.params, passes, name, progress)

    def lift(self, mm: float, box: Rect, name: str = "pyrograph-lift") -> None:
        """Move the head up by ``mm`` — to bring it back after a relief job stopped partway down.

        Sent as a G-code file holding nothing but the move, started like any job at the lowest power: the
        lift is only reachable from inside a file. ``box`` is where the file claims to be, which has to be
        on the bed; the job's own box is. Returns once the device has taken the file.
        """
        if mm <= 0:
            return
        gcode = "G90\nG21\n" + lift_gcode(mm, end=True)
        self._vector_job = True
        lowest = LaserParams(power=1, depth=1, passes=1)
        self._send_gcode(gcode, box, lowest, 1, name, None)

    def _send_gcode(self, gcode: str, box: Rect, params, times: int, name: str, progress) -> None:
        """Upload ``gcode`` as a G-code file (``0x20``) claiming ``box``, and start it with ``params``."""
        ltype, frequency = self._laser_settings(params.laser_nm, params.frequency_khz)
        dpi = VECTOR_HEADER_DPI
        file_id = self.driver.upload_gcode(gcode, box.x, box.y, box.width, box.height, dpi, name, progress)
        nx, ny = self.driver.gcode_origin(box.x, box.y, dpi)
        self.driver.send(
            print_start(
                file_id=file_id,
                power=params.power,
                depth=params.depth,
                nx=nx,
                ny=ny,
                times=times,
                speed=params.speed_mm_s,
                ltype=ltype,
                frequency=frequency,
            )
        )

    def _laser_settings(self, laser_nm: int, frequency_khz: int) -> tuple[int, int]:
        """The print start's laser type and frequency bytes for a layer, the way LDS fills them in.

        Checked before anything is uploaded: a job must not start on a laser the layer did not ask for, on
        a one-laser machine too. An LP5 layer set to the infrared laser carries infrared settings, often
        full power for metal, which an LP2 would otherwise fire with its blue laser. A document without a
        laser setting loads as 450 nm, so an LP2's own documents are unaffected.
        """
        laser = self.model.laser(laser_nm)
        if laser is None:
            have = ", ".join(f"{source.wavelength_nm} nm" for source in self.model.lasers)
            raise ValueError(f"{self.profile.name} has no {laser_nm} nm laser; it has {have}")
        if laser.frequency_khz is None:
            return laser.type, models.DEFAULT_FREQUENCY_KHZ
        low, high = laser.frequency_khz
        if not low <= frequency_khz <= high:
            raise ValueError(f"the {laser.wavelength_nm} nm laser takes {low}–{high} kHz, not {frequency_khz}")
        return laser.type, frequency_khz

    def pause(self) -> None:
        self.driver.pause(True)

    def resume(self) -> None:
        self.driver.pause(False)

    def abort(self) -> None:
        self.driver.abort()

    def close(self) -> None:
        self.driver.close()
