"""High-level control of a LaserPecker engraver."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from . import models
from . import protocol as p
from .gcode import file_id_for_gcode, line_count
from .imaging import Raster, file_id_for_raster, image_to_raster
from .imaging import packed as to_packed
from .transport import SerialTransport, Transport, TransportError, write_bulk

#: How long to wait for the version reply when working out the model. Short, because a silent port must
#: not hold up opening the connection; the next status query reports it offline right after.
IDENTIFY_TIMEOUT_S = 1.5


@dataclass
class DeviceInfo:
    sw_version: int
    hw_version: int
    name: str | None = None
    mac: str | None = None


class LaserPecker:
    """Blocking control interface.

    ``transport`` defaults to the first CH340 serial port found. ``model`` is asked of the device the first
    time it is needed (:meth:`identify`) unless it is given here.
    """

    def __init__(self, transport: Transport | None = None, model: models.Model | None = None) -> None:
        self.transport = transport or SerialTransport()
        self._model = model
        self.sw_version: int | None = None
        """The firmware version the device reported, once :meth:`identify` has asked."""
        self.model_recognised = model is not None
        """Whether :attr:`model` is known to be right — given, or found by the reported firmware — rather
        than the LP2 assumed for a device that did not say or reported a version no model claims."""

    @property
    def model(self) -> models.Model:
        """The model, which decides work area, resolutions and lasers. Identified on first use."""
        if self._model is None:
            self.identify()
        return self._model

    def identify(self, timeout: float = IDENTIFY_TIMEOUT_S) -> models.Model:
        """Ask the device for its firmware version and look the model up, the way LDS does.

        A device that does not answer, or reports a version no model claims, gets the LP2 — the one the
        protocol was verified on — with :attr:`model_recognised` false, so the caller can say so.
        """
        try:
            self.sw_version = p.parse_version(self.request(p.query(p.Query.VERSION), timeout=timeout)).sw_version
        except (TransportError, p.ProtocolError):
            self.sw_version = None
        model = models.model_for_version(self.sw_version) if self.sw_version is not None else None
        self.model_recognised = model is not None
        self._model = model or models.LP2
        return self._model

    # ------------------------------------------------------------------ plumbing

    def request(self, frame: bytes, timeout: float = 3.0, expect_func: int | None = None) -> bytes:
        """Send a frame and wait for the device's reply.

        The device emits unsolicited acknowledgements (a finished upload, a print start), so a reply may be
        preceded by unrelated frames. ``expect_func`` skips those instead of mistaking one for the answer.
        """
        if hasattr(self.transport, "flush_input"):
            self.transport.flush_input()
        self.transport.write(frame)
        reply, skipped = self._read_reply(timeout, expect_func)
        if reply is None:
            raise TransportError("no matching reply from device" if skipped else "no reply from device")
        return reply

    def _read_reply(self, timeout: float, expect_func: int | None = None) -> tuple[bytes | None, list[bytes]]:
        """The first frame to arrive with ``expect_func`` (any frame if ``None``), or ``None`` if none came
        within ``timeout``; with the unrelated frames skipped on the way."""
        deadline = time.monotonic() + timeout
        skipped = []
        while True:
            reply = self.transport.read_frame(max(0.1, deadline - time.monotonic()))
            if reply is None:
                return None, skipped
            if expect_func is None or reply[3] == expect_func:
                return reply, skipped
            skipped.append(reply)
            if time.monotonic() >= deadline:
                return None, skipped

    def send(self, frame: bytes) -> None:
        """Fire and forget — used for preview updates that are not acknowledged."""
        self.transport.write(frame)

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "LaserPecker":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ queries

    def status(self) -> p.Status:
        return p.parse_status(self.request(p.query(p.Query.STATUS), expect_func=p.Func.QUERY))

    def info(self) -> DeviceInfo:
        version = p.parse_version(self.request(p.query(p.Query.VERSION)))
        info = DeviceInfo(sw_version=version.sw_version, hw_version=version.hw_version)
        try:
            info.mac = p.parse_mac(self.request(p.query(p.Query.MAC)))
        except (TransportError, p.ProtocolError):
            pass
        try:
            # LP2 firmware 3.16 does not answer this one; short timeout keeps info() responsive.
            info.name = p.parse_name(self.request(p.query(p.Query.NAME), timeout=1.0))
        except (TransportError, p.ProtocolError):
            pass
        return info

    def settings(self, timeout: float = 3.0) -> dict[str, int]:
        """The device's settings (free mode, buzzer, attachments, …), by LDS' names."""
        reply = self.request(p.query(p.Query.SETTINGS), timeout=timeout, expect_func=p.Func.QUERY)
        return p.parse_settings(reply)

    def write_settings(self, settings: dict[str, int]) -> bytes:
        """Write the full set of settings. Read them first and change only what you mean to."""
        return self.request(p.write_settings(settings), expect_func=p.Func.SETTINGS)

    def set_free_mode(self, on: bool) -> dict[str, int]:
        """Switch free mode, leaving every other setting as the device reports it. Returns what the
        device reports afterwards — check ``free`` there rather than assuming the write took."""
        settings = self.settings()
        settings["free"] = 1 if on else 0
        self.write_settings(settings)
        return self.settings()

    def set_outline_preview(self, on: bool) -> dict[str, int]:
        """Switch "Outline Preview" (``g_view``, inverted: 0 is on), leaving every other setting as the device
        reports it. With it on, a previewed file is traced as drawn rather than as its box. Returns what the
        device reports afterwards."""
        settings = self.settings()
        settings["g_view"] = 0 if on else 1
        self.write_settings(settings)
        return self.settings()

    def has_file(self, file_id: int) -> bool:
        """Whether the device already holds a file under ``file_id`` (query state 10, LDS' ``getIsFileCache``:
        reply byte 7 is 1). Answered by an LP5 (measured 2026-12-13), where it is the only way to ask: its
        file-ID query (:meth:`file_ids`) answers no IDs at all. An LP2 doesn't answer it."""
        return self.request(p.query_file_cached(file_id), expect_func=p.Func.QUERY)[7] == 1

    def delete_file(self, file_id: int) -> bool:
        """Delete the stored file ``file_id`` (``0x05`` state 6, ``mount`` 1). True if the device had it.

        Rarely worth doing on an LP5: it keeps at most 399 files as a ring, dropping the oldest as it takes
        a new one, and an upload that wouldn't fit evicts older files first (8.0.9, ``0x0802d970``,
        ``0x08018c98``). A hole left by a delete takes the next upload, and the file after the hole is then
        dropped, oldest or not; deleting the newest file is the exception, since the slot after it is the
        one already kept free."""
        reply = self.request(p.delete_file(file_id, state=6, mount=1), expect_func=p.Func.FILE)
        return p.parse_file_status(reply) == 1

    def file_ids(self) -> list[int]:
        return p.parse_file_ids(self.request(p.query(p.Query.FILE_IDS)))

    # ------------------------------------------------------------------ motion

    def stop(self) -> bytes:
        """Leave the current mode (preview, print, …)."""
        return self.request(p.stop())

    def preview(
        self,
        x_mm: float,
        y_mm: float,
        w_mm: float,
        h_mm: float,
        power: int = 1,
    ) -> None:
        """Trace the bounding box so the workpiece can be aligned."""
        self.send(p.preview_rect(x_mm, y_mm, w_mm, h_mm, power))

    def preview_rects(self, rects: list[tuple[float, float, float, float]], power: int = 1) -> None:
        """Trace several ``(x, y, w, h)`` rectangles at once (LDS' multi-range preview); see
        :attr:`Model.multi_preview <laserpecker.models.Model.multi_preview>` for which models take it."""
        self.send(p.preview_rects(rects, power))

    def preview_path(self, polylines: list[list[tuple[float, float]]], power: int = 1, name: str = "") -> int:
        """Trace ``polylines`` (device millimetres) as solid lines with the preview light, until stopped.

        Uploads them as a path file (``0x30``), the way LDS' vector preview does, then previews that file
        (``0x02`` state 1). A file the device already holds isn't sent again (:meth:`has_file`), as LDS
        skips it. Only traced as drawn while the "Outline Preview" setting is on (``g_view`` 0); see
        :func:`~laserpecker.protocol.preview_file`. Returns the file ID.
        """
        # A polyline counts its points in 2 bytes: a longer one goes as pieces sharing their ends.
        step = 0xFFFF - 1
        polylines = [
            line[start : start + step + 1]
            for line in polylines
            for start in range(0, max(1, len(line) - 1), step)
        ]
        xs = [x for line in polylines for x, _ in line]
        ys = [y for line in polylines for _, y in line]
        # The box in 0.1 mm, as LDS' getBound(…, 10) rounds it; the points are measured from its corner.
        # Rounded first: an edge computed as 0.1 + 0.2 would otherwise widen the box by a whole tenth.
        left, top, right, bottom = (round(edge * 10, 6) for edge in (min(xs), min(ys), max(xs), max(ys)))
        nx, ny = max(0, math.floor(left)), max(0, math.floor(top))
        width, height = math.ceil(right) - nx, math.ceil(bottom) - ny
        origin_x, origin_y = nx / 10, ny / 10
        payload = p.path_payload([[(x - origin_x, y - origin_y) for x, y in line] for line in polylines])
        file_id = p.file_id_for_path(payload, nx, ny, width, height)
        header = p.path_header(
            file_id=file_id,
            width=width,
            height=height,
            nx=nx,
            ny=ny,
            dpi=254,
            polylines=len(polylines),
            name=name,
        )
        if not self.has_file(file_id):
            self._upload(header, payload)
        self.send(p.preview_file(file_id, power))
        return file_id

    def preview_stop(self) -> bytes:
        return self.request(p.preview_stop())

    def focus(self, direction: int, height_mm: float = 0.0) -> bytes:
        """Move the stand — 0 down, 1 up, 2 stop."""
        return self.request(p.focus(direction, height_mm))

    def alarm_off(self) -> None:
        self.send(p.alarm_off())

    # ------------------------------------------------------------------ engraving

    def upload_raster(
        self,
        raster: Raster,
        x_mm: float,
        y_mm: float,
        dpi: float,
        name: str = "",
        progress=None,
        greys: bool = False,
    ) -> int:
        """Push an image to the device (steps 1–5 of docs/protocol.md §5).

        Returns the file ID to start the print with. The ID comes from the image itself
        (:func:`~laserpecker.imaging.file_id_for_raster`), because the device stores one file per ID and
        will keep the one it already has. ``dpi`` must be one of the model's resolutions. A model that needs
        packed rasters (:attr:`~laserpecker.models.Model.packed_rasters`) gets them packed, except a raster of
        ``greys``, which only fits one byte per pixel (``0x10``), as LDS sends its 2.5D images.
        """
        px = self.model.px_for(dpi)
        if self.model.packed_rasters and not greys:  # greys need their byte per pixel
            raster = to_packed(raster)
        scale = dpi / 25.4
        nx = max(0, int(x_mm * scale))
        ny = max(0, int(y_mm * scale))
        file_id = file_id_for_raster(raster, nx, ny, px, dpi)
        header = p.raster_header(
            file_id=file_id,
            width=raster.width,
            height=raster.height,
            nx=nx,
            ny=ny,
            px=px,
            dpi=int(dpi),
            name=name,
            packed=raster.packed,
        )
        self._upload(header, raster.payload, progress)
        return file_id

    def upload_gcode(
        self,
        gcode: str,
        x_mm: float,
        y_mm: float,
        width_mm: float,
        height_mm: float,
        dpi: float,
        name: str = "",
        progress=None,
    ) -> int:
        """Push a G-code file for a vector job (header tag ``0x20``), the way LDS' ``sendGcodeFile`` does.

        The box is the job's bounding box in device millimetres. It goes into the header in pixels at
        ``dpi``, as LDS computes it (origin rounded down, size rounded up); print start must then be given
        the same ``nx``/``ny`` (:meth:`gcode_origin`). Returns the file ID to start the print with.
        """
        nx, ny = self.gcode_origin(x_mm, y_mm, dpi)
        scale = dpi / 25.4
        payload = gcode.encode("utf-8")
        file_id = file_id_for_gcode(payload, nx, ny, dpi)
        header = p.gcode_header(
            file_id=file_id,
            width=math.ceil(width_mm * scale),
            height=math.ceil(height_mm * scale),
            nx=nx,
            ny=ny,
            dpi=int(dpi),
            lines=line_count(gcode),
            name=name,
        )
        self._upload(header, payload, progress)
        return file_id

    @staticmethod
    def gcode_origin(x_mm: float, y_mm: float, dpi: float) -> tuple[int, int]:
        """A vector job's origin in pixels at ``dpi``, as LDS' ``getBound`` rounds it."""
        scale = dpi / 25.4
        return max(0, math.floor(x_mm * scale)), max(0, math.floor(y_mm * scale))

    def _upload(self, header: bytes, payload: bytes, progress=None) -> None:
        """The transfer every upload shares: stop, announce the length, header, payload, acknowledgement."""
        self.request(p.stop())

        reply = self.request(p.open_file_transfer(len(payload)), timeout=60.0)
        if reply[3] != p.Func.FILE or p.parse_file_status(reply) != 1:
            # A 0xFF frame instead of 0x05 means the device is stuck; only a power cycle is
            # known to clear it (docs/protocol.md, "stuck refusing all file transfers").
            raise TransportError(
                f"device refused the file transfer (reply {reply.hex()}); "
                "power-cycle the device and try again"
            )

        self.transport.write(header)
        write_bulk(self.transport, payload, progress)

        # Do not send an exit here. The Android app does close its transfers with 0xFF, but that is
        # part of its packet protocol (0xD0); on this raw-upload path it makes the device discard the
        # file — measured: the upload is acknowledged but the ID never appears in the file list.
        # Only a file frame answers the upload: the device sends acknowledgements unprompted, and one
        # arriving while the payload goes out would otherwise be taken for the answer, failing an upload
        # that may have been fine. The error says which failure it was, and names anything else that came:
        # one upload on an LP5 failed here once (2026-12-13), and that left nothing to tell why.
        reply, skipped = self._read_reply(60.0, expect_func=p.Func.FILE)
        others = f"; other frames received: {' '.join(frame.hex() for frame in skipped)}" if skipped else ""
        if reply is None:
            raise TransportError(f"no acknowledgement from the device within 60 s of the upload{others}")
        if p.parse_file_status(reply) != 1:
            raise TransportError(f"device refused the upload at its end (reply {reply.hex()}){others}")

    def engrave_image(
        self,
        image,
        x_mm: float,
        y_mm: float,
        width_mm: float,
        power: int = 30,
        depth: int = 50,
        times: int = 1,
        dpi: float | None = None,
        packed: bool = False,
        brightness: float = 0.0,
        contrast: float = 0.0,
        name: str = "laserpecker",
        progress=None,
    ) -> int:
        """Dither, upload and start an engraving job. Returns the file ID.

        ``dpi`` defaults to the model's coarsest resolution.
        """
        dpi = dpi or min(self.model.dpi_px)
        raster = image_to_raster(image, width_mm, dpi, packed=packed, brightness=brightness, contrast=contrast)
        file_id = self.upload_raster(raster, x_mm, y_mm, dpi, name, progress)

        scale = dpi / 25.4
        self.send(
            p.print_start(
                file_id=file_id,
                power=power,
                depth=depth,
                nx=max(0, int(x_mm * scale)),
                ny=max(0, int(y_mm * scale)),
                times=times,
            )
        )
        return file_id

    def wait_until_done(self, on_progress=None, poll: float = 1.0) -> p.Status:
        """Poll the status until the job finishes or the device reports an error.

        A job the device holds while it reports an error is stopped and reported as that error: an LP5
        holds a job it refuses to start (guard open, fan unplugged) and never resumes it on its own, so
        waiting would never end.
        """
        while True:
            status = self.status()
            if on_progress:
                on_progress(status)
            if status.mode == p.WorkMode.ERROR:
                raise TransportError(f"device error: {status.error_text}")
            if status.held and status.error:
                self.abort()
                raise TransportError(f"device held the job and it was stopped: {status.error_text}")
            if status.finished:
                return status
            time.sleep(poll)

    def pause(self, paused: bool = True) -> None:
        self.send(p.print_pause(paused))

    def abort(self) -> bytes:
        return self.request(p.stop())
