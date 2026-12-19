"""Talking to the laser without freezing the window.

Every call into the driver blocks — connecting waits for a handshake, an upload runs for minutes. All of
them therefore live on :class:`DeviceWorker`, which sits on its own thread; the panel only sends signals to
it and displays what comes back.

The worker stays on one thread on purpose: a serial port or a BLE session tolerates exactly one writer.
While a job runs, the worker's wait loop pumps its own event queue, so *pause* and *abort* still reach the
device — they are handled between two status polls, on the same thread, instead of racing the transport
from the GUI thread.
"""

from __future__ import annotations

import copy
import time

from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..devices import (
    DeviceProfile,
    DeviceState,
    DeviceStatus,
    Frame,
    GalvoAdapter,
    LaserDevice,
    LaserPeckerDevice,
)
from ..document import Document, Rect
from ..job import build_raster_job, build_vector_job, is_relief
from ..relief import build_relief_job
from .discovery import PortWatcher
from .frame_shape import FrameShapeButton

POLL_MS = 1000
"""How often an idle device is asked how it is doing."""

WAIT_STEP_MS = 200
"""How often a running job is asked how far it has come."""

START_TIMEOUT_MS = 5000
"""How long a device may take to report itself running after it has been handed a job."""

BLOCK_CONFIRMATIONS = 3
"""How many replies in a row must say a job is blocked before it is refused or stopped.

An LP5 reports a stale error 1 for a poll or two right after a frame or a job (measured), and a block
read from one of those would refuse or kill a job for nothing. The machine itself refuses to start a job
while error 1 holds, so a short wait here costs no safety."""

BLOCK_RECHECK_MS = 400
"""The pause between those replies when a job is about to start."""

_ACTIVE = (DeviceState.RUNNING, DeviceState.PAUSED)
"""States that mean the job is not over — a paused machine has not finished, it is waiting."""

OUTSIDE_SAFE_ZONE = "Out of the optimal laser engraving area — the beam may not reach the bed in the corners"
"""Said when a frame's corners leave the machine's safe zone; LDS' words, plus why it matters."""

UNKNOWN = -1
"""Percentage stand-in for a device that cannot say how far it has come; drawn as a busy bar."""

_LINKS = {"mock": "Demo — no machine", "usb": "USB cable", "ble": "Bluetooth"}
"""What the user picks between. "Mock" is what the code calls it; nobody outside the code says that."""

_MACHINES = {
    "laserpecker": ("LaserPecker", ("mock", "usb", "ble")),
    "galvo": ("Galvo (EZCad2)", ("mock", "usb")),
}
"""What can be attached, and how each one can be reached.

Kept as data because the two questions multiply: every machine would otherwise need its own branch in the
panel. A galvo has no Bluetooth, so offering it would be a dead end the user only discovers by trying.
"""

_COLOUR = {
    DeviceState.OFFLINE: "#808080",
    DeviceState.IDLE: "#2e9e4f",
    DeviceState.RUNNING: "#1c7ed6",
    DeviceState.PAUSED: "#d9a406",
    DeviceState.ERROR: "#d63939",
    DeviceState.ASLEEP: "#808080",
}


def job_progress(label: str, passes: int, state: DeviceStatus, elapsed_s: float | None = None) -> tuple[str, int]:
    """The progress bar's label and percentage for a layer burning ``passes`` times.

    A machine that says which pass is running gets "pass 2 of 3" in the label, and the bar covers the
    whole layer rather than restarting at every pass: (pass − 1 + that pass's percentage) ÷ passes. A pass
    number outside 1..passes is ignored; an LP5 repeats the previous job's once right after the start.

    Where the machine has no percentage the bar is a busy one, and the label says what is known instead:
    the pass, where the machine says, and how long the layer has been burning (``elapsed_s``).
    """
    current = state.current_pass
    if state.progress is None:
        text = f"engraving {label}"
        if passes > 1 and current is not None and 1 <= current <= passes:
            text += f", pass {current} of {passes}"
        if elapsed_s is not None:
            minutes, seconds = divmod(int(elapsed_s), 60)
            text += f" — {minutes}:{seconds:02d}"
        return text, UNKNOWN
    if current is not None and current > passes:
        return f"engraving {label}", 0  # the previous job's numbers, repeated once after the start
    if passes > 1 and current is not None and current >= 1:
        overall = ((current - 1) * 100 + min(state.progress, 100)) // passes
        return f"engraving {label}, pass {current} of {passes}", overall
    return f"engraving {label}", state.progress


class DeviceWorker(QObject):
    """The driver, one thread away from the GUI. Every slot here blocks and that is fine."""

    opened = Signal(object)
    """The connection is up; carries the machine's :class:`~pyrograph.devices.DeviceProfile`."""

    closed = Signal()
    status = Signal(object)
    progress = Signal(str, int)
    failed = Signal(str)
    noted = Signal(str)
    """A passing word that needs no answer, for the status bar: how a frame was traced, where it differs
    from what was asked."""
    warned = Signal(str)
    """Something is wrong but the work goes on — a missing correction file, geometry left out of a job.

    Distinct from ``failed``, which ends what was being attempted. A warning that stopped the job would
    be a failure; a failure reported quietly would be a lie."""

    busy = Signal(bool)
    resume_slice = Signal(int)
    """Sent as every engraving ends: the relief slice to start from next time, counting from 1. Above 1 after
    a relief layer stopped partway on a fault, with the head left down where that slice burns; 1 otherwise."""
    framing = Signal(bool)
    """The device started or stopped tracing the outline."""

    found = Signal(list)
    """Result of a Bluetooth scan: ``(address, name)`` pairs, possibly empty."""

    free_mode_found = Signal()
    """The engraver just connected is in free mode, which PyroGraph does not support."""

    identified = Signal(str)
    """Which unit just connected (:attr:`LaserDevice.identity`), for the settings kept per machine."""

    def __init__(self) -> None:
        super().__init__()
        self.device: LaserPeckerDevice | None = None
        self._timer: QTimer | None = None
        self._busy = False
        self._stop = False
        self._aborted = False
        """The running job was aborted from the panel, rather than stopped by a fault."""
        self._resume_at = 1
        """What :attr:`resume_slice` will say once the running job ends."""
        self._framing = False
        self._watchdog = None
        """Stops the engraver if this program dies while connected over USB (:mod:`laserpecker.watchdog`)."""
        self._traced = False
        """Whether the device has reported itself running since framing started — see :meth:`_poll`."""
        self.laser_offsets: dict[int, tuple[float, float]] = {}
        """Where each laser lands relative to the framing one, by wavelength, in mm. A job is shifted by
        the opposite, so it burns where the frame showed it."""

    @Slot()
    def start(self) -> None:
        """Create the poll timer on the worker's own thread — a QTimer belongs to the thread it runs in."""
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._poll)

    @Slot(str, str, str)
    def open_device(self, machine: str, mode: str, address: str) -> None:
        try:
            self.device = self._connect(machine, mode, address)
        except Exception as error:  # a driver mishap must not take the window down with it
            self.failed.emit(str(error))
            return
        self._arm_watchdog(self.device)
        self._warn_if_guessed(self.device)
        self.opened.emit(self.device.profile)
        self.identified.emit(getattr(self.device, "identity", "") or self.device.profile.name)
        if isinstance(self.device, LaserPeckerDevice) and self.device.free_mode:
            self.free_mode_found.emit()
        self._poll()
        self._timer.start()

    @Slot(object)
    def set_laser_offsets(self, offsets: dict) -> None:
        self.laser_offsets = dict(offsets)

    @Slot()
    def leave_free_mode(self) -> None:
        """Switch the engraver back to safe mode — the one free-mode change PyroGraph makes."""
        if self.device is None:
            return
        try:
            if not self.device.leave_free_mode():
                self.failed.emit("The engraver did not leave free mode. Switch it off in the vendor app.")
        except Exception as error:
            self.failed.emit(f"Could not switch free mode off: {error}")
        self._poll()

    def _blocked(self) -> str:
        """Ask the device whether a job may start right now; the reason if not, empty if it may.

        Asked again at the moment of starting, not taken from the last poll: a guard opened a second ago
        must stop the job, and the button the user pressed was enabled before that. A block is asked about
        a few times before it counts: an LP5 can report a stale error 1 for a poll or two right after a
        frame or a job, with the guard shut and the fan in (measured).
        """
        for attempt in range(BLOCK_CONFIRMATIONS):
            if attempt:
                QThread.msleep(BLOCK_RECHECK_MS)
            status = self.device.status()
            self.status.emit(status)
            if not status.blocked:
                return ""
        return status.blocked

    def _warn_if_guessed(self, device: LaserDevice) -> None:
        """Say so when a LaserPecker's model was assumed rather than recognised.

        The work area follows the model, and a wrong one shifts every position on the bed — that must not
        happen silently.
        """
        if not isinstance(device, LaserPeckerDevice) or device.driver.model_recognised:
            return
        version = device.driver.sw_version
        if version is None:
            reason = "it did not report a firmware version"
        else:
            reason = f"firmware {version} is not one PyroGraph knows"
        self.warned.emit(
            f"Could not tell which LaserPecker this is ({reason}); using the {device.profile.name} work "
            f"area of {device.profile.width_mm:g} × {device.profile.height_mm:g} mm. Positions may be off."
        )

    def _connect(self, machine: str, mode: str, address: str) -> LaserDevice:
        """Open the machine the user picked, over the link they picked.

        The two are separate questions: a LaserPecker is reachable over serial or Bluetooth, a galvo only
        over USB, and either can be pretended. Which combinations exist is the panel's business — by the
        time it gets here, the choice has been made.
        """
        if machine == "galvo":
            from ezcad2 import GalvoDevice, MockTransport

            from .settings import galvo_lens, galvo_source

            lens, problems = galvo_lens()
            for problem in problems:
                # The lens is wrong, not the link. A stale path in a settings file should not stop the
                # machine from opening — but the user has to hear that the field will be off.
                self.warned.emit(problem)
            transport = MockTransport() if mode == "mock" else None
            return GalvoAdapter(GalvoDevice(transport, source=galvo_source(), lens=lens))
        if mode == "mock":
            return LaserPeckerDevice.mock()
        from laserpecker.device import LaserPecker
        from laserpecker.transport import BleTransport, SerialTransport

        if mode == "ble":
            return LaserPeckerDevice(LaserPecker(BleTransport(address)))
        return LaserPeckerDevice(LaserPecker(SerialTransport(address or None)))

    @Slot()
    def scan(self) -> None:
        """Look for engravers on Bluetooth. Takes seconds — which is why it belongs on this thread."""
        from laserpecker.transport import scan_ble

        try:
            self.found.emit(scan_ble())
        except Exception as error:
            self.failed.emit(str(error))

    @Slot()
    def close_device(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        stopped = True
        if self.device is not None:
            try:
                # Closing the port does not stop the machine: it would keep burning a job, or tracing the
                # outline, with nobody left to tell it otherwise. Reached mid-job only when the program
                # is closing (the panel keeps Disconnect off while a job runs).
                if self._busy:
                    self._stop = True
                    self.device.abort()
                self.device.stop_frame()
                self.device.close()
            except Exception:
                # A link that has already gone cannot be closed cleanly, and saying so twice — once for
                # what broke it, once for the tidying up — tells the user nothing new.
                stopped = False
            self.device = None
        if stopped or not (self._busy or self._framing):
            self._disarm_watchdog()
        # Otherwise the watchdog stays armed: a job or frame may still be running, and if the stop didn't
        # get through, it sends one as the program exits. With nothing running it stands down, so it can't
        # stop a job another program starts on the port later.
        self._set_framing(False)
        self.closed.emit()

    def _arm_watchdog(self, device) -> None:
        """Start a watchdog for a USB connection, so a crash or a kill still stops the engraver."""
        from laserpecker.transport import SerialTransport
        from laserpecker.watchdog import Watchdog

        self._disarm_watchdog()
        transport = getattr(getattr(device, "driver", None), "transport", None)
        if not isinstance(transport, SerialTransport):
            return  # Bluetooth can't be reopened by another process; the demo device needs nothing
        try:
            self._watchdog = Watchdog(transport.port)
        except OSError as error:
            self.warned.emit(f"Could not start the watchdog that stops the engraver if PyroGraph crashes: {error}")

    def _disarm_watchdog(self) -> None:
        if self._watchdog is not None:
            self._watchdog.disarm()
            self._watchdog = None

    @Slot(object, int)
    def frame(self, frame: Frame, power: int) -> None:
        if self.device is None:
            return
        # Not checked against ``blocked``: that is about burning. Framing at the lowest power with the
        # guard open is how an LP5 is meant to be lined up, and LDS allows it too.
        self._framing, self._traced = True, False
        self.framing.emit(True)
        try:
            note = self.device.frame(frame, power)
            if note:
                self.noted.emit(note)
        except Exception as error:
            self._set_framing(False)
            self.failed.emit(str(error))

    @Slot()
    def stop_frame(self) -> None:
        if self.device is None:
            return
        try:
            self.device.stop_frame()
        except Exception as error:
            self.failed.emit(str(error))
        finally:
            self._set_framing(False)

    def _set_framing(self, framing: bool) -> None:
        if self._framing != framing:
            self._framing = framing
            self.framing.emit(framing)

    @Slot(object, str, int)
    def engrave(self, document: Document, name: str, start_slice: int = 1) -> None:
        """Rasterise every visible layer and burn it, one layer after another.

        ``document`` is the caller's private copy, so building the rasters here — which takes seconds on a
        large image — does not block the window either.

        ``start_slice`` above 1 carries on a relief job that stopped partway: the first visible relief layer
        starts at that slice (counting from 1), with the head taken to be where the stop left it, and the
        layers burnt before it are skipped, since they burnt the first time.
        """
        if self.device is None or self._busy:
            return
        resume_layer = None
        if start_slice > 1:
            resume_layer = next(
                (index for index, layer in enumerate(document.layers) if layer.visible and is_relief(layer)), None
            )
            if resume_layer is None:
                self.failed.emit(f"Not engraving: there is no relief layer to start at slice {start_slice}")
                return
        problem = (
            self.device.profile.outside(document.bounds())
            or self._off_bed_when_aligned(document)
            or self.device.profile.cannot_engrave(document)
        )
        if problem:
            self.failed.emit(f"Not engraving: {problem}")
            return
        for note in self.device.profile.experimental(document):
            self.warned.emit(note)
        self._busy, self._stop, self._aborted = True, False, False
        self._resume_at = 1
        self.busy.emit(True)
        try:
            for index, layer in enumerate(document.layers):
                if not layer.visible or self._stop or (resume_layer is not None and index < resume_layer):
                    continue
                blocked = self._blocked()
                if blocked:
                    self._stop = True
                    self.failed.emit(f"Not engraving: {blocked}")
                    break
                layer.params.dpi = self.device.profile.nearest_dpi(layer.params.dpi)
                self.progress.emit(f"preparing {layer.name}", 0)
                if is_relief(layer):
                    self._engrave_relief(document, index, name, start_slice if index == resume_layer else 1)
                    continue
                job = self._build_job(document, index)
                if job is None:
                    continue
                dx, dy = self.laser_offsets.get(layer.params.laser_nm, (0.0, 0.0))
                if dx or dy:
                    job = job.shifted(-dx, -dy)
                if getattr(job, "skipped", None):
                    # Burning less than the document shows, without saying so, is the one outcome nobody
                    # can check afterwards — the workpiece looks finished either way.
                    self.warned.emit(
                        f"{layer.name}: not everything can be engraved on this machine — "
                        + "; ".join(job.skipped)
                    )
                self.device.run(
                    job,
                    name=f"{name}-{index}",
                    progress=lambda done, total: self.progress.emit("uploading", done * 100 // total),
                )
                if not self.device.profile.streams:
                    # A machine that streams has already finished by the time run() returns; waiting for
                    # it to report itself running would only burn the start timeout once per layer.
                    self._wait(layer.name, layer.params.passes)
        except Exception as error:
            self.failed.emit(str(error))
        finally:
            self._busy = False
            self.resume_slice.emit(self._resume_at)
            self.busy.emit(False)
            self.progress.emit("", 0)

    def _engrave_relief(self, document: Document, index: int, name: str, start_slice: int = 1) -> None:
        """Burn a relief layer slice by slice (:mod:`pyrograph.relief`): each one uploaded, started and
        waited for, the way Design Space does it, so the panel can say which slice is burning.

        Each slice's file ends by moving the head down a slice height, and the last brings it back up. A
        job that stops in between leaves the head down by the slices that finished; the one that was
        interrupted is assumed not to have reached its move.

        Aborted from the panel, the job is given up, so the head is lifted back here. Stopped by anything
        else — an upload the device didn't take, a refusal, the guard — it is left where it is, which is
        where the next slice burns, and :attr:`resume_slice` says which slice that is: engraving again from
        there carries on. Lifting it instead would leave that to be undone by hand before carrying on.

        ``start_slice`` (from 1) carries on such a job, with the head where it was left.
        """
        layer = document.layers[index]
        job = build_relief_job(document, index)
        if job is None:
            return
        if start_slice > job.count:
            raise ValueError(
                f"{layer.name} has {job.count} slice{'s' if job.count != 1 else ''}: it cannot start at slice "
                f"{start_slice}"
            )
        dx, dy = self.laser_offsets.get(layer.params.laser_nm, (0.0, 0.0))
        if dx or dy:
            job = job.shifted(-dx, -dy)
        done = start_slice - 1
        try:
            for slice_index in range(done, job.count):
                if self._stop:
                    break
                blocked = self._blocked()
                if blocked:
                    self._stop = True
                    self.failed.emit(f"Not engraving: {blocked}")
                    break
                label = f"{layer.name}, slice {slice_index + 1} of {job.count}"
                self.progress.emit(f"preparing {label}", 0)
                self.device.run(
                    job.slice(slice_index),
                    name=f"{name}-{index}-{slice_index}",
                    progress=lambda sent, total: self.progress.emit("uploading", sent * 100 // total),
                )
                self._wait(label, layer.params.passes)
                if self._stop:
                    break
                done = slice_index + 1
        finally:
            if done < job.count:
                self._stopped_partway(layer.name, job, done)

    def _stopped_partway(self, layer_name: str, job, done: int) -> None:
        """Say where a relief job that stopped after ``done`` slices left the head, and lift it if the job
        was aborted (:meth:`_engrave_relief` says why only then)."""
        stopped = f"{layer_name}: stopped after {done} of {job.count} slices"
        lowered = job.lowered_mm(done)
        if self._aborted:
            if not lowered:
                return
            try:
                self.device.lift(lowered, job.bounds)
                self.warned.emit(f"{stopped}; the head was brought back up {lowered:g} mm")
                return
            except Exception as error:
                stopped += f", and the head could not be brought back up ({error})"
        self._resume_at = done + 1
        where = f"The head is {lowered:g} mm below where it started, " if lowered else "The head didn't move, "
        self.warned.emit(
            f"{stopped}. {where}ready for slice {done + 1}: Engrave again to carry on from there, as the panel "
            "is now set to. To start over instead, set it back to 1"
            + (", and raise the head first." if lowered else ".")
        )

    def _off_bed_when_aligned(self, document: Document) -> str:
        """Why a layer would leave the bed once shifted by its laser's alignment offset, or empty if none does.

        Checked before the first layer burns, so a later layer can't fail halfway through the job. Without
        it, a shift past the bed's left or top edge would be clamped to 0 by the driver and burn misplaced.
        """
        for layer in document.layers:
            dx, dy = self.laser_offsets.get(layer.params.laser_nm, (0.0, 0.0))
            if not layer.visible or not layer.objects or not (dx or dy):
                continue
            box = layer.objects[0].bounds()
            for obj in layer.objects[1:]:
                box = box.union(obj.bounds())
            problem = self.device.profile.outside(Rect(box.x - dx, box.y - dy, box.width, box.height))
            if problem:
                return f"layer {layer.name!r}, shifted by its laser's alignment ({dx:g}, {dy:g} mm): {problem}"
        return ""

    def _build_job(self, document: Document, index: int):
        """A raster or a set of outlines, depending on the layer and what the attached machine runs."""
        if self.device.profile.runs_raster(document.layers[index]):
            return build_raster_job(document, index)
        return build_vector_job(document, index)

    def _wait(self, label: str, passes: int = 1) -> None:
        """Poll until the device stops running, letting queued pause/abort calls through in between.

        A machine that has just been handed a job still reports itself idle for a moment, so the first
        reply is not an answer yet — waiting for it to say *running* once is what keeps that gap from
        reading as "already finished". Without it a two-layer document uploads its second layer on top of
        a job that is still burning, and the panel frees its buttons while the head is moving.

        A paused device has not finished either; only idle, offline or an error end the wait.
        """
        started = False
        waited_ms = 0
        blocked_polls = 0
        began = time.monotonic()
        while not self._stop:
            state = self.device.status()
            self.status.emit(state)
            blocked_polls = blocked_polls + 1 if state.blocked else 0
            if state.state is DeviceState.ASLEEP:
                # Put to sleep mid-job: it ignores commands now, an abort included, and the job did not
                # finish. Say so rather than letting the wait read it as done.
                self._stop = True
                self.failed.emit(f"Engraving interrupted: the machine is {state.message or 'asleep'}")
                return
            if blocked_polls >= BLOCK_CONFIRMATIONS:
                # The guard opened mid-job, say. Whatever the machine does on its own, the job ends here.
                # An LP5 holds a job it refuses (paused, nothing burns) and never resumes it by itself, so
                # stopping is also what clears that.
                self._stop = True
                self.device.abort()
                self.failed.emit(f"Engraving stopped: {state.blocked}")
                return
            if state.state in _ACTIVE:
                started = True
            elif started or waited_ms >= START_TIMEOUT_MS:
                return
            self.progress.emit(*job_progress(label, passes, state, time.monotonic() - began))
            QCoreApplication.processEvents()
            QThread.msleep(WAIT_STEP_MS)
            waited_ms += WAIT_STEP_MS

    @Slot(bool)
    def pause(self, paused: bool) -> None:
        if self.device is not None:
            self.device.pause() if paused else self.device.resume()

    @Slot()
    def abort(self) -> None:
        self._stop = self._aborted = True
        if self.device is not None:
            self.device.abort()

    def _poll(self) -> None:
        if self.device is None or self._busy:
            return  # while a job runs, the wait loop reports the state
        try:
            status = self.device.status()
        except Exception as error:
            # The link died — a cable was pulled, a BLE session dropped. Left unhandled this raises out
            # of the timer's slot once a second while the panel keeps claiming the device is fine.
            self.failed.emit(str(error))
            self.close_device()
            return
        self.status.emit(status)
        if not self._framing:
            return
        # Framing ends when the device says it stopped — but only once it has said it started. The first
        # poll after the command can still arrive before the machine has begun to move.
        if status.state is DeviceState.RUNNING:
            self._traced = True
        elif self._traced:
            self._set_framing(False)


class DevicePanel(QWidget):
    """Connect, align, engrave. Holds the worker thread and knows nothing about the protocol."""

    open_requested = Signal(str, str, str)
    close_requested = Signal()
    scan_requested = Signal()
    frame_requested = Signal(object, int)
    """The :class:`~pyrograph.devices.Frame` and the power to trace it at."""
    stop_frame_requested = Signal()
    engrave_requested = Signal(object, str, int)
    pause_requested = Signal(bool)
    abort_requested = Signal()

    ready_changed = Signal(bool, bool)
    """Whether framing, and whether engraving, may start right now — the window's actions follow them.

    Separate because the safety interlock only stops engraving: an open guard is how a workpiece is
    lined up by framing."""

    machine_opened = Signal(object)
    """A machine is connected; carries its :class:`~pyrograph.devices.DeviceProfile` so the window can
    size the work area to it."""

    leave_free_mode_requested = Signal()

    notice = Signal(str)
    """Something worth a passing word that needs no answer, like LDS' toasts: the window shows it in its
    status bar."""

    laser_offsets_changed = Signal(object)
    """The alignment of the lasers was loaded or edited: ``{wavelength: (dx, dy)}`` in mm."""

    def __init__(self) -> None:
        super().__init__()
        self._document: Document | None = None
        self._connected = False
        self._framing = False
        self._busy = False
        self._blocked = ""
        """Why the device says no job may start (guard open, free mode), or empty."""
        self._asleep = False
        """The device is on standby and ignores commands: neither framing nor engraving."""
        self._picked = False
        """Whether the connection was chosen by hand. Autodetection then keeps out of the way."""

        self.machine = QComboBox()
        for value, (label, _links) in _MACHINES.items():
            self.machine.addItem(label, value)
        self.machine.setToolTip("Which engraver is attached")
        self.machine.currentIndexChanged.connect(self._machine_changed)
        self.machine.activated.connect(self._chosen_by_hand)
        self.settings_button = QPushButton("Settings…", clicked=self._open_settings)
        self.settings_button.setToolTip("Which lens is fitted, and how to correct for it")
        machine_row = QHBoxLayout()
        machine_row.setContentsMargins(0, 0, 0, 0)
        machine_row.addWidget(self.machine, 1)
        machine_row.addWidget(self.settings_button)

        self.mode = QComboBox()
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.mode.activated.connect(self._chosen_by_hand)
        self.address = QLineEdit(placeholderText="auto")
        self.address.setEnabled(False)
        self.address.textEdited.connect(self._chosen_by_hand)
        # USB enumerates itself; Bluetooth has to be asked, so that mode gets a button of its own.
        self.scan_button = QPushButton("Scan", clicked=self.scan)
        self.scan_button.setToolTip("Search for engravers on Bluetooth")
        self.scan_button.hide()
        self.connect_button = QPushButton("Connect", clicked=self._toggle_connection)

        self.state_dot = QLabel("●")
        self.state_text = QLabel("not connected")

        self.frame_button = QPushButton("Frame", clicked=self.frame)
        self.frame_button.setToolTip("Trace the outline at low power so the workpiece can be lined up")
        self.frame_shape_button = FrameShapeButton()
        self.stop_button = QPushButton("Stop", clicked=self.stop_frame)
        self.stop_button.setToolTip("Stop tracing")
        self.engrave_button = QPushButton("Engrave", clicked=self.engrave)
        # Which slice a relief layer starts at: a setting of this run, not of the layer, so that it can't be
        # saved with the document and quietly leave out the top of the next job.
        self.start_slice = QSpinBox(minimum=1, maximum=1)
        self.start_slice.setToolTip(
            "Start the relief layer at this slice, to carry on a job that stopped partway. The head must be "
            "where that slice burns, as the stop left it; layers burnt before the relief layer are skipped. "
            "Set by itself after a stop, and back to 1 once a job finishes"
        )
        self.start_slice.valueChanged.connect(self._start_slice_changed)
        self._start_slice_row = QWidget()
        start_slice_row = QHBoxLayout(self._start_slice_row)
        start_slice_row.setContentsMargins(0, 0, 0, 0)
        start_slice_row.addWidget(QLabel("Relief from slice"))
        start_slice_row.addWidget(self.start_slice, 1)
        self._start_slice_row.hide()
        self._relief_shown = False
        """Whether the document has a visible relief layer, so the start slice applies."""
        self.pause_button = QPushButton("Pause", checkable=True)
        self.pause_button.toggled.connect(self.pause_requested)
        self.abort_button = QPushButton("Abort")
        # Connected, not passed as clicked=: PySide calls whatever clicked= is given, and a signal can't be
        # called, so the button raised a TypeError and the abort never left the panel.
        self.abort_button.clicked.connect(lambda: self.abort_requested.emit())
        self.progress = QProgressBar(textVisible=True)
        self.progress.setFormat("%p%")
        self.progress.hide()
        # What is happening, on its own line: a busy bar (no percentage, as on every G-code job) draws no
        # text in most styles, so a label kept in the bar vanished for as long as the job burnt.
        self.progress_text = QLabel()
        self.progress_text.setWordWrap(True)
        self.progress_text.hide()

        address_row = QHBoxLayout()
        address_row.setContentsMargins(0, 0, 0, 0)
        address_row.addWidget(self.address, 1)
        address_row.addWidget(self.scan_button)

        self._connection_form = connection = QFormLayout()
        self._address_row = address_row
        # Machine first: it decides which links exist below it, and it is what the user starts from.
        connection.addRow("Machine", machine_row)
        connection.addRow("Connection", self.mode)
        connection.addRow("Address", address_row)
        connection.addRow(self.connect_button)
        # "Device", not "Connection": the box holds the machine as well as the link to it, and a group
        # titled the same as a row inside it reads like a mistake.
        connection_box = QGroupBox("Device")
        connection_box.setLayout(connection)
        self._machine_changed()  # fills the link list, now that the form it hides a row in exists

        state = QHBoxLayout()
        state.addWidget(self.state_dot)
        state.addWidget(self.state_text, 1)

        job = QVBoxLayout()
        job.addLayout(state)
        # Each action next to the control that ends it: framing above, engraving below.
        framing = QHBoxLayout()
        framing.addWidget(self.frame_button, 1)
        framing.addWidget(self.frame_shape_button)
        framing.addWidget(self.stop_button, 1)
        job.addLayout(framing)
        job.addWidget(self._start_slice_row)
        job.addWidget(self.engrave_button)
        buttons = QHBoxLayout()
        buttons.addWidget(self.pause_button)
        buttons.addWidget(self.abort_button)
        job.addLayout(buttons)
        job.addWidget(self.progress_text)
        job.addWidget(self.progress)
        job_box = QGroupBox("Job")
        job_box.setLayout(job)

        # Laser alignment: only for a machine with more than one laser, filled in once it is known.
        self._identity = ""
        self._profile: DeviceProfile | None = None
        self._offset_fields: dict[int, tuple[QDoubleSpinBox, QDoubleSpinBox]] = {}
        self._alignment_form = QFormLayout()
        self.alignment_box = QGroupBox("Laser alignment")
        self.alignment_box.setLayout(self._alignment_form)
        self.alignment_box.hide()

        layout = QVBoxLayout(self)
        layout.addWidget(connection_box)
        layout.addWidget(job_box)
        layout.addWidget(self.alignment_box)
        layout.addStretch(1)

        self._thread = QThread(self)
        self.worker = DeviceWorker()
        self.worker.moveToThread(self._thread)
        self._thread.started.connect(self.worker.start)
        self.open_requested.connect(self.worker.open_device)
        self.close_requested.connect(self.worker.close_device)
        self.scan_requested.connect(self.worker.scan)
        self.frame_requested.connect(self.worker.frame)
        self.stop_frame_requested.connect(self.worker.stop_frame)
        self.engrave_requested.connect(self.worker.engrave)
        self.pause_requested.connect(self.worker.pause)
        self.abort_requested.connect(self.worker.abort)
        self.worker.opened.connect(self._opened)
        self.worker.closed.connect(self._closed)
        self.worker.status.connect(self._show_status)
        self.worker.progress.connect(self._show_progress)
        self.worker.failed.connect(self._show_error)
        self.worker.warned.connect(self._show_warning)
        self.worker.noted.connect(self.notice)
        self.worker.busy.connect(self._set_busy)
        self.worker.resume_slice.connect(self._resume_slice)
        self.worker.framing.connect(self._set_framing)
        self.worker.found.connect(self._found)
        self.worker.free_mode_found.connect(self._offer_safe_mode)
        self.leave_free_mode_requested.connect(self.worker.leave_free_mode)
        self.worker.identified.connect(self._identified)
        self.laser_offsets_changed.connect(self.worker.set_laser_offsets)
        self._thread.start()
        self._update_buttons()

        self.watcher = PortWatcher(parent=self)
        self.watcher.appeared.connect(self._port_appeared)
        self.watcher.galvo_appeared.connect(self._galvo_appeared)
        self.watcher.start()

    def set_document(self, document: Document) -> None:
        """Engrave ``document`` from now on: another document, so a start slice set for the last one goes."""
        self._document = document
        self.start_slice.setValue(1)
        self.document_changed()

    def document_changed(self) -> None:
        """Offer the start slice while the document has a visible relief layer, up to its slice count."""
        layers = self._document.layers if self._document else []
        relief = next((layer for layer in layers if layer.visible and is_relief(layer)), None)
        self._relief_shown = relief is not None
        self._start_slice_row.setVisible(self._relief_shown)
        if relief is not None:
            self.start_slice.setMaximum(max(relief.params.relief_slices, self.start_slice.value()))
        self._start_slice_changed()

    @property
    def busy(self) -> bool:
        """A job is being sent or burnt."""
        return self._busy

    def shutdown(self) -> None:
        """Stop the worker thread. The window calls this before it closes; a running job is stopped first."""
        self.watcher.stop()
        if self._connected:
            self.close_requested.emit()
        self._thread.quit()
        self._thread.wait(5000)

    # ------------------------------------------------------------------ user actions

    def _chosen_by_hand(self, *_) -> None:
        self._picked = True

    def _port_appeared(self, port: str) -> None:
        """An engraver was plugged in. Offer it, unless the choice has already been made.

        Selecting, not connecting: opening the port is the user's move. Nothing here reaches the machine,
        and a connection that established itself while somebody was working on another one would be a
        surprise, not a convenience.
        """
        if self._connected or self._picked:
            return
        self.machine.setCurrentIndex(self.machine.findData("laserpecker"))
        self.mode.setCurrentIndex(self.mode.findData("usb"))
        self.address.setText(port)
        self.state_text.setText("LaserPecker found — press Connect")

    def _galvo_appeared(self) -> None:
        """A galvo controller was plugged in. Same rule as a serial port: it selects, it does not connect.

        There is no address to fill in — the board is found by its USB identity when the link opens.
        """
        if self._connected or self._picked:
            return
        from ezcad2 import find_boards
        from ezcad2.transport import CLONE_PRODUCT

        self.machine.setCurrentIndex(self.machine.findData("galvo"))
        self.mode.setCurrentIndex(self.mode.findData("usb"))
        # A cloned board turns up here but will not answer until its FPGA has been loaded, which this
        # program cannot do — better said now than as a failure to connect.
        clone = CLONE_PRODUCT in find_boards()
        self.state_text.setText(
            "Galvo clone found — needs initialising" if clone else "Galvo found — press Connect"
        )

    def _open_settings(self) -> None:
        """Only the galvo has anything to configure, so only it gets the dialog.

        Its settings are not preferences: without the lens data the machine marks at a guessed size, so
        this is closer to a required setup step than to a tweak.
        """
        from .settings import GalvoSettings

        GalvoSettings(self).exec()

    def _machine_changed(self) -> None:
        """Offer the links this machine actually has, keeping the current one where it still exists.

        Rebuilding rather than disabling: a Bluetooth entry that can never be picked on a galvo is a
        question the user has to answer twice.
        """
        _label, links = _MACHINES[self.machine.currentData()]
        previous = self.mode.currentData()
        self.mode.blockSignals(True)
        self.mode.clear()
        for link in links:
            self.mode.addItem(_LINKS[link], link)
        self.mode.setCurrentIndex(max(0, self.mode.findData(previous)))
        self.mode.blockSignals(False)
        self._mode_changed()

    def _mode_changed(self) -> None:
        machine, mode = self.machine.currentData(), self.mode.currentData()
        # A galvo board is found by its USB identity, so the row goes away rather than sitting there
        # greyed out — a disabled field whose only content explains why it is disabled is not a field.
        self._connection_form.setRowVisible(self._address_row, machine != "galvo")
        # A LaserPecker needs no lens data; the button would open a dialog with nothing in it.
        self.settings_button.setVisible(machine == "galvo")
        self.address.setEnabled(mode != "mock")
        # Short enough to fit the field: an elided hint is worse than a terse one.
        self.address.setPlaceholderText("automatic" if mode == "usb" else "name or MAC")
        self.scan_button.setVisible(mode == "ble")

    def scan(self) -> None:
        """Ask the worker to look for engravers on Bluetooth.

        Nothing here reaches a machine — a scan only listens for advertisements — but it takes seconds, so
        the button stays disabled until the result comes back.
        """
        self._chosen_by_hand()
        self.scan_button.setEnabled(False)
        self.state_text.setText("scanning…")
        self.scan_requested.emit()

    def _found(self, devices: list) -> None:
        """Put the scan result into the address field, asking which one if there is a choice."""
        self.scan_button.setEnabled(True)
        self.state_text.setText("not connected")
        if not devices:
            QMessageBox.information(
                self,
                "Bluetooth",
                "No engraver found. The device only advertises while it is switched on.",
            )
            return
        address, name = devices[0]
        if len(devices) > 1:
            labels = [f"{name or 'unnamed'} — {address}" for address, name in devices]
            choice, confirmed = QInputDialog.getItem(
                self, "Bluetooth", "Engraver", labels, 0, False
            )
            if not confirmed:
                return
            address, name = devices[labels.index(choice)]
        self.address.setText(address)
        self.state_text.setText(f"{name or address} found")

    def _toggle_connection(self) -> None:
        if self._connected:
            self.close_requested.emit()
        else:
            self.connect_button.setEnabled(False)
            self.state_text.setText("connecting…")
            self.open_requested.emit(
                self.machine.currentData(), self.mode.currentData(), self.address.text().strip()
            )

    def frame(self) -> None:
        """Trace the shape chosen on the document's bounding box, so the workpiece can be aligned."""
        frame = Frame.of(self._document, self.frame_shape_button.shape) if self._document else None
        if frame is None:
            QMessageBox.information(self, "Frame", "Nothing to frame — the document is empty.")
            return
        if self._profile is not None:
            problem = self._profile.cannot_frame(frame)
            if problem:
                QMessageBox.warning(self, "Frame", f"Not framing: {problem}.")
                return
            if not self._profile.frame_in_safe_zone(frame):
                # LDS' check and wording: a note, not a refusal — the frame still runs.
                self.notice.emit(OUTSIDE_SAFE_ZONE)
        self.frame_requested.emit(frame, 1)

    def stop_frame(self) -> None:
        """Stop tracing. The device keeps going otherwise — the outline is meant to stay visible."""
        self.stop_frame_requested.emit()

    def engrave(self) -> None:
        """Send every visible layer to the device."""
        if self._document is None or self._document.bounds() is None:
            QMessageBox.information(self, "Engrave", "Nothing to engrave — the document is empty.")
            return
        # The worker gets its own copy: it rasterises on its thread while the document stays editable.
        self.engrave_requested.emit(copy.deepcopy(self._document), "pyrograph", self._start_at())

    def _start_at(self) -> int:
        return self.start_slice.value() if self._relief_shown else 1

    def _start_slice_changed(self, *_) -> None:
        """Name the start slice on the button too, so a run that leaves out the top slices can't look like
        an ordinary one."""
        start = self._start_at()
        self.engrave_button.setText(f"Engrave from slice {start}" if start > 1 else "Engrave")

    def _resume_slice(self, start: int) -> None:
        """The worker's word on where the next run starts, as a job ends (:attr:`DeviceWorker.resume_slice`)."""
        self.start_slice.setMaximum(max(self.start_slice.maximum(), start))
        self.start_slice.setValue(start)

    # ------------------------------------------------------------------ worker replies

    def _identified(self, identity: str) -> None:
        """The connected unit has said who it is: offer its laser alignment, loaded from its settings.

        Every laser but the first is measured against the first, because the first is the one that frames
        (an LP5 frames in blue). A machine with one laser has nothing to align.
        """
        from .settings import laser_offset

        self._identity = identity
        while self._alignment_form.rowCount():
            self._alignment_form.removeRow(0)
        self._offset_fields = {}
        lasers = self._profile.lasers if self._profile else ()
        if len(lasers) < 2:
            self.alignment_box.hide()
            self.laser_offsets_changed.emit({})
            return
        reference = lasers[0]
        note = QLabel(
            f"Where each laser lands relative to the {reference.label} frame on {identity}, as the alignment "
            "test reads it: right and down are positive. Jobs on that laser are shifted the other way."
        )
        note.setWordWrap(True)
        note.setEnabled(False)  # a hint, drawn greyed out
        self._alignment_form.addRow(note)
        offsets = {}
        for laser in lasers[1:]:
            dx, dy = laser_offset(identity, laser.wavelength_nm)
            offsets[laser.wavelength_nm] = (dx, dy)
            fields = []
            for axis, value in (("X", dx), ("Y", dy)):
                box = QDoubleSpinBox(minimum=-5.0, maximum=5.0, decimals=2, singleStep=0.05, suffix=" mm")
                box.setValue(value)
                box.setToolTip(f"How far the {laser.label} spot lands from the {reference.label} one in {axis}")
                box.valueChanged.connect(lambda _value, nm=laser.wavelength_nm: self._offset_edited(nm))
                fields.append(box)
            self._offset_fields[laser.wavelength_nm] = (fields[0], fields[1])
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            for axis, box in zip("XY", fields):
                row.addWidget(QLabel(axis))
                row.addWidget(box, 1)
            holder = QWidget()
            holder.setLayout(row)
            self._alignment_form.addRow(laser.label, holder)
        self.alignment_box.show()
        self.laser_offsets_changed.emit(offsets)

    def _offset_edited(self, wavelength_nm: int) -> None:
        """Save an edited offset for this machine and hand the new set to the worker."""
        from .settings import set_laser_offset

        x, y = self._offset_fields[wavelength_nm]
        set_laser_offset(self._identity, wavelength_nm, x.value(), y.value())
        self.laser_offsets_changed.emit(
            {nm: (bx.value(), by.value()) for nm, (bx, by) in self._offset_fields.items()}
        )

    def _opened(self, profile: DeviceProfile) -> None:
        self._profile = profile
        name = profile.name
        # The list names machine families; once connected the model is known, so say which one. The
        # combo is locked while connected, so the entry cannot be picked under its borrowed name.
        self.machine.setItemText(self.machine.currentIndex(), name)
        self._connected = True
        self.connect_button.setText("Disconnect")
        self.connect_button.setEnabled(True)
        self.machine.setEnabled(False)
        self.mode.setEnabled(False)
        self.address.setEnabled(False)
        self.state_text.setText(f"{name}: connected")
        self.frame_shape_button.offer(profile)
        self._update_buttons()
        self.machine_opened.emit(profile)

    def _closed(self) -> None:
        self.alignment_box.hide()
        for index in range(self.machine.count()):
            self.machine.setItemText(index, _MACHINES[self.machine.itemData(index)][0])
        self._connected = False
        self._framing = False
        self._blocked = ""
        self._asleep = False
        self.connect_button.setText("Connect")
        self.connect_button.setEnabled(True)
        self.machine.setEnabled(True)
        self.mode.setEnabled(True)
        self._mode_changed()
        self.frame_shape_button.offer(None)
        self._show_status(DeviceStatus(DeviceState.OFFLINE, message="not connected"))
        self._update_buttons()

    def _offer_safe_mode(self) -> None:
        answer = QMessageBox.question(
            self,
            "Free mode",
            "This engraver is in free mode, which lets it engrave with the guard open.\n\n"
            "Free mode is currently not supported with PyroGraph, so Engrave stays off while it is on.\n\n"
            "Switch the engraver back to safe mode?",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.leave_free_mode_requested.emit()

    def _show_status(self, status: DeviceStatus) -> None:
        asleep = status.state is DeviceState.ASLEEP
        if status.blocked != self._blocked or asleep != self._asleep:
            self._blocked, self._asleep = status.blocked, asleep
            self._update_buttons()
        if self._busy and status.state in _ACTIVE:
            # The toggle follows the machine, as LDS' does: a job can be held without anyone here pressing
            # Pause — an LP5 holds one it refuses to start, and the machine has a pause button — and Resume must
            # then be one press away, not two. Set without emitting, or it would send the state back.
            self.pause_button.blockSignals(True)
            self.pause_button.setChecked(status.state is DeviceState.PAUSED)
            self.pause_button.blockSignals(False)
        if self._framing and status.state is not DeviceState.ERROR:
            # The panel names what was started; the device only ever knows it is "running" — and for the
            # first poll after the command, not even that. An error is the one thing worth interrupting
            # the label for. A block is not: framing with the guard open is allowed, so it rides along in
            # the label and goes again when the guard is closed.
            self._show_framing()
            return
        # Asleep says more than any block: its fan is off, so it would read as "fan unplugged" otherwise.
        if status.blocked and status.state not in (DeviceState.OFFLINE, DeviceState.ASLEEP):
            # Said in so many words, whatever else is going on: it is why Engrave is off.
            self.state_dot.setStyleSheet(f"color: {_COLOUR[DeviceState.ERROR]}")
            self.state_text.setText(status.blocked)
            return
        self.state_dot.setStyleSheet(f"color: {_COLOUR[status.state]}")
        self.state_text.setText(f"{status.state.value} {status.message}".strip())

    def _show_progress(self, label: str, percent: int) -> None:
        """What the job is doing, above the bar, and how far it has come, in the bar where known."""
        self.progress.setVisible(bool(label))
        self.progress_text.setVisible(bool(label))
        self.progress_text.setText(label)
        if percent == UNKNOWN:
            # A range of 0..0 is Qt's busy indicator: the machine is working, it just cannot say how far.
            self.progress.setRange(0, 0)
            return
        self.progress.setRange(0, 100)
        self.progress.setValue(percent)

    def _show_warning(self, message: str) -> None:
        """Say what went wrong without taking anything down — the job or the connection carries on."""
        QMessageBox.warning(self, "Device", message)

    def _show_error(self, message: str) -> None:
        self.connect_button.setEnabled(True)
        self.scan_button.setEnabled(not self._connected)
        if not self._connected:
            self.state_text.setText("not connected")
        QMessageBox.warning(self, "Device", message)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_buttons()
        if not busy:
            # Reset without emitting: the toggle would otherwise send a resume to a machine that has
            # just finished, which is not the no-op it looks like.
            self.pause_button.blockSignals(True)
            self.pause_button.setChecked(False)
            self.pause_button.blockSignals(False)

    def _set_framing(self, framing: bool) -> None:
        self._framing = framing
        self._update_buttons()
        if framing:
            self._show_framing()

    def _show_framing(self) -> None:
        """Name the state after what was started — the device only knows it is "running" — with the reason
        Engrave is off, if there is one, since that is still worth knowing before the frame is stopped."""
        self.state_dot.setStyleSheet(f"color: {_COLOUR[DeviceState.RUNNING]}")
        self.state_text.setText(f"framing — {self._blocked}" if self._blocked else "framing")

    def _update_buttons(self) -> None:
        idle = self._connected and not self._busy and not self._framing and not self._asleep
        may_engrave = idle and not self._blocked
        self.frame_button.setEnabled(idle)
        # Choosing is harmless at any time, but a change mid-trace would not reach the machine until the
        # next Frame — so it waits, as the button does.
        self.frame_shape_button.setEnabled(not self._framing)
        self.engrave_button.setEnabled(may_engrave)
        self.stop_button.setEnabled(self._connected and self._framing)
        self.pause_button.setEnabled(self._connected and self._busy)
        self.abort_button.setEnabled(self._connected and self._busy)
        # Disconnecting stays available while framing: it stops the machine on the way out, and a moving
        # head is the moment you least want the button greyed.
        self.connect_button.setEnabled(not self._busy)
        # One writer per link: a scan on the worker thread would sit in front of the next status poll.
        self.scan_button.setEnabled(not self._connected)
        # The window's toolbar has the same two actions and no way of knowing any of this.
        self.ready_changed.emit(idle, may_engrave)
