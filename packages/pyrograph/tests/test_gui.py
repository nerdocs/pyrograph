"""The GUI, without a display.

Qt's ``offscreen`` platform runs the real widgets and the real worker thread, so these tests cover what a
screenshot would otherwise have to prove: the canvas builds items from the document, an edit lands on the
undo stack, and a job reaches the device — here the mock one — and comes back.
"""

import os
import sys
import time

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from pyrograph.document import (  # noqa: E402
    AddObject,
    Document,
    ImageObject,
    LaserParams,
    Layer,
    Path,
    PathObject,
    Point,
    Rect,
    SetLayerParams,
    SetObjectFields,
    Transform,
)
from pyrograph.gui import arrange  # noqa: E402
from pyrograph.gui.device import DevicePanel  # noqa: E402
from pyrograph.gui.tools import SelectTool, ShapeTool  # noqa: E402
from pyrograph.gui.window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def stored(tmp_path, monkeypatch):
    """Settings in a file of our own, so a test never reads or writes the real ones."""
    from PySide6.QtCore import QSettings

    from pyrograph.gui import settings as gui_settings

    path = str(tmp_path / "settings.ini")
    monkeypatch.setattr(gui_settings, "settings", lambda: QSettings(path, QSettings.Format.IniFormat))
    return gui_settings.settings()


@pytest.fixture
def window(app, png_bytes):
    document = Document(
        layers=[
            Layer(
                objects=[
                    PathObject(path=Path.rect(10, 10, 30, 20)),
                    ImageObject(data=png_bytes, width_mm=20.0, height_mm=10.0),
                ]
            )
        ],
    )
    window = MainWindow()
    window._set_document(document, None)
    yield window
    window.device.shutdown()


def _pump(app, until, timeout: float = 30.0) -> bool:
    """Run the event loop until ``until()`` holds, so the worker thread's replies get delivered."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if until():
            return True
        time.sleep(0.02)
    return False


def test_canvas_draws_the_bed_and_every_object(window):
    # the work area rectangle, its grid, and one item per object
    assert len(window.canvas.scene().items()) == 4


def test_hidden_layer_is_not_drawn(window):
    window.document.layers[0].visible = False
    window.canvas.rebuild()
    assert len(window.canvas.scene().items()) == 2


def test_layer_edit_goes_through_the_undo_stack(window):
    window.layers.power.setValue(42)
    window.layers._apply_params()
    assert window.document.layers[0].params.power == 42
    assert window.dirty
    window.undo()
    assert window.document.layers[0].params.power == 60


def test_visibility_toggle_is_undoable(window):
    window.layers.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
    assert window.document.layers[0].visible is False
    window.undo()
    assert window.document.layers[0].visible is True
    assert window.layers.tree.topLevelItem(0).checkState(0) is Qt.CheckState.Checked


def test_engraving_runs_against_the_mock_device(app, window):
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel._connected), "the mock device never connected"

    panel.engrave_requested.emit(window.document, "test", 1)
    assert _pump(app, lambda: panel._busy), "the job never started"
    # Wait for the panel, not for the worker's own flag: the two are a queued signal apart, and what is
    # being asserted below is what the panel shows.
    assert _pump(app, lambda: not panel._busy), "the job never finished"
    assert panel.engrave_button.isEnabled()

    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)


def _event(view, kind, point_mm, modifiers=Qt.KeyboardModifier.NoModifier):
    """A mouse event at a position given in document millimetres."""
    position = QPointF(view.mapFromScene(QPointF(*point_mm)))
    return QMouseEvent(
        kind,
        position,
        view.viewport().mapToGlobal(position.toPoint()),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        modifiers,
    )


def _drag(view, start_mm, end_mm, modifiers=Qt.KeyboardModifier.NoModifier):
    view.mousePressEvent(_event(view, QEvent.Type.MouseButtonPress, start_mm, modifiers))
    view.mouseMoveEvent(_event(view, QEvent.Type.MouseMove, end_mm, modifiers))
    view.mouseReleaseEvent(_event(view, QEvent.Type.MouseButtonRelease, end_mm, modifiers))


@pytest.fixture
def drawing(app):
    """A window on an empty document and an LP2's 100 × 100 mm bed, sized so millimetres map to pixels
    sensibly."""
    window = MainWindow()
    window.resize(1200, 800)
    window.show()
    window._set_document(Document(), None)
    app.processEvents()
    yield window
    window.device.shutdown()


def test_the_rectangle_tool_adds_an_object(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (20, 20), (60, 40))

    objects = drawing.document.layers[0].objects
    assert len(objects) == 1
    assert objects[0].bounds().width == pytest.approx(40.0, abs=0.5)
    assert drawing.dirty
    drawing.undo()
    assert not drawing.document.layers[0].objects


def test_dragging_an_object_moves_it_and_undoes_as_one_step(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (20, 20), (40, 40))
    before = drawing.document.layers[0].objects[0].bounds()

    drawing.canvas.set_tool(SelectTool())
    _drag(drawing.canvas, (20, 30), (40, 30))  # an empty rectangle is picked by its edge
    after = drawing.document.layers[0].objects[0].bounds()
    assert after.x == pytest.approx(before.x + 20.0, abs=0.5)
    assert after.y == pytest.approx(before.y, abs=0.5)

    drawing.undo()
    assert drawing.document.layers[0].objects[0].bounds().x == pytest.approx(before.x)


def test_a_handle_scales_the_selection_but_not_its_stroke(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (20, 20), (40, 40))
    obj = drawing.document.layers[0].objects[0]
    obj.stroke_width_mm = 0.4
    drawing.canvas.set_tool(SelectTool())
    drawing.canvas.set_selection([obj.id])

    box = drawing.canvas.selection_bounds()
    _drag(drawing.canvas, (box.right, box.bottom), (box.right + 20, box.bottom + 20))
    assert obj.bounds().width == pytest.approx(40.0, abs=1.0)
    assert obj.stroke_width_mm == pytest.approx(0.4)


def test_dragging_the_background_selects_what_it_covers(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (10, 10), (30, 30))
    _drag(drawing.canvas, (60, 60), (80, 80))

    drawing.canvas.set_tool(SelectTool())
    _drag(drawing.canvas, (5, 5), (40, 40))
    assert len(drawing.canvas.selection) == 1
    _drag(drawing.canvas, (2, 2), (95, 95))
    assert len(drawing.canvas.selection) == 2


def test_copy_and_paste_add_an_offset_duplicate(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (20, 20), (40, 40))
    original = drawing.document.layers[0].objects[0]
    drawing.canvas.set_selection([original.id])

    drawing.copy()
    drawing.paste()
    objects = drawing.document.layers[0].objects
    assert len(objects) == 2
    assert objects[1].id != original.id
    assert objects[1].bounds().x == pytest.approx(original.bounds().x + 2.0)

    drawing.undo()
    assert len(drawing.document.layers[0].objects) == 1


def test_delete_removes_the_selection_in_one_step(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (10, 10), (30, 30))
    _drag(drawing.canvas, (60, 60), (80, 80))
    drawing.canvas.select_all()

    drawing.delete()
    assert not drawing.document.layers[0].objects
    drawing.undo()
    assert len(drawing.document.layers[0].objects) == 2


def test_align_moves_everything_onto_one_edge(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (10, 10), (30, 30))
    _drag(drawing.canvas, (60, 60), (80, 80))
    drawing.canvas.select_all()

    drawing._align("left")
    lefts = {round(o.bounds().x, 3) for o in drawing.document.layers[0].objects}
    assert len(lefts) == 1


def test_an_array_copies_into_a_grid(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (10, 10), (20, 20))
    drawing.canvas.select_all()

    drawing.apply(arrange.array(drawing.document, drawing.canvas.selection, 3, 2, 15.0, 15.0))
    assert len(drawing.document.layers[0].objects) == 6
    drawing.undo()
    assert len(drawing.document.layers[0].objects) == 1


def test_snapping_pulls_a_drawn_corner_onto_the_grid(drawing):
    drawing.canvas.grid_mm = 10.0
    drawing.canvas.snap_to_grid = True
    assert drawing.canvas.snap_point(Point(20.4, 39.6)) == Point(20.0, 40.0)

    drawing.canvas.snap_to_grid = False
    assert drawing.canvas.snap_point(Point(20.4, 39.6)) == Point(20.4, 39.6)


def test_the_place_dialogs_hand_back_a_positioned_object(app, monkeypatch):
    """The dialogs are accepted without a screen, so the wiring from click to object is covered."""
    from PySide6.QtWidgets import QDialog, QLineEdit

    from pyrograph.gui import dialogs

    # Patch our own dialog class, not QDialog: a C++ slot does not take a Python override reliably.
    monkeypatch.setattr(dialogs._Dialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QLineEdit, "text", lambda self: "PYRO-1")

    for kind in ("qr", "barcode", "text"):
        obj = dialogs.ASK[kind](None, Point(12.0, 34.0))
        assert obj is not None, kind
        assert obj.fill, kind
        assert obj.bounds().x == pytest.approx(12.0, abs=1.0), kind


def test_a_dialog_opens_with_the_cursor_in_its_first_field(app, monkeypatch):
    """The button box exists before the form is filled, so without help the OK button takes the keyboard."""
    from PySide6.QtWidgets import QDialog, QLineEdit

    from pyrograph.gui import dialogs

    focused = []

    def show_and_look(self):
        """Read the focus off a visible dialog, then close it. The widgets die with the dialog, so
        everything worth asserting has to be read out here."""
        self.show()
        self.activateWindow()
        app.processEvents()
        widget = self.focusWidget()
        # A spin box keeps its text in a line edit of its own.
        line = widget if isinstance(widget, QLineEdit) else widget.findChild(QLineEdit)
        focused.append((type(widget).__name__, line.selectedText()))
        self.hide()
        return QDialog.DialogCode.Rejected

    # Here QDialog is the right patch point: it is what _Dialog.exec calls once it has set the focus.
    monkeypatch.setattr(QDialog, "exec", show_and_look)
    dialogs.ask_text(None, Point(0.0, 0.0))
    dialogs.ask_qr(None, Point(0.0, 0.0))
    dialogs.ask_array(None, 10.0)

    assert [name for name, _ in focused] == ["QLineEdit", "QLineEdit", "QSpinBox"]
    selected = [text for _, text in focused]
    assert selected == ["Text", "", "2"], "a default value must be typed over, not cleared by hand"


def test_framing_runs_until_it_is_stopped(app, window):
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel._connected)
    assert not panel.stop_button.isEnabled(), "nothing to stop yet"

    panel.frame()
    assert _pump(app, lambda: panel._framing), "framing never started"
    assert panel.stop_button.isEnabled()
    assert not panel.frame_button.isEnabled(), "the machine is already tracing"
    assert not panel.engrave_button.isEnabled(), "the head is moving"
    assert panel.state_text.text() == "framing"

    panel.stop_frame()
    assert _pump(app, lambda: not panel._framing), "framing never stopped"
    assert panel.frame_button.isEnabled()
    assert not panel.stop_button.isEnabled()


def test_the_frame_shape_is_the_box_until_another_is_chosen(app, window):
    from laserpecker.protocol import Func, PreviewState

    from pyrograph.devices import FrameShape

    panel = window.device
    shapes = panel.frame_shape_button
    assert shapes.shape is FrameShape.BOX
    assert all(action.isEnabled() for action in shapes.shape_actions.values()), "any, before connecting"

    shapes.choose(FrameShape.CIRCLE)
    panel.open_requested.emit("laserpecker", "mock", "")  # the mock is an LP2, which has no circle
    assert _pump(app, lambda: panel._connected)
    assert not shapes.shape_actions[FrameShape.CIRCLE].isEnabled()
    assert shapes.shape is FrameShape.BOX, "a shape the machine can't trace falls back to the box"

    shapes.shape_actions[FrameShape.CENTRE].trigger()
    assert shapes.shape is FrameShape.CENTRE
    panel.frame()
    assert _pump(app, lambda: panel._framing)
    assert not shapes.isEnabled(), "not while tracing"
    sent = [frame for frame in panel.worker.device.driver.transport.commands if frame[3] == Func.PREVIEW]
    body = sent[-1][4:]
    assert body[0] == PreviewState.RECTANGLE and body[1:5] == bytes([0, 1, 0, 1]), "a 0.1 mm dot"

    panel.stop_frame()
    assert _pump(app, lambda: not panel._framing)
    assert shapes.isEnabled()


def test_disconnecting_stops_the_machine_first(app, window):
    """Closing the port leaves the device tracing with nobody left to tell it otherwise."""
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel._connected)
    panel.frame()
    assert _pump(app, lambda: panel._framing)

    stopped = []
    device = panel.worker.device
    device.stop_frame = lambda: stopped.append(True)

    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)
    assert stopped == [True]
    assert not panel._framing


def test_a_job_is_not_over_before_the_machine_has_started(app):
    """A device still reports itself idle for a moment after it has been handed a job.

    Reading that first reply as "finished" frees the panel while the head is moving and uploads the next
    layer on top of one that is still burning. A paused machine has not finished either.
    """
    from pyrograph.devices import DeviceState, DeviceStatus
    from pyrograph.gui.device import DeviceWorker

    class Slow:
        """Idle twice, then running, with a pause in the middle."""

        def __init__(self):
            self.polls = 0

        def status(self):
            self.polls += 1
            if self.polls <= 2:
                return DeviceStatus(DeviceState.IDLE)
            if self.polls == 4:
                return DeviceStatus(DeviceState.PAUSED)
            if self.polls <= 8:
                return DeviceStatus(DeviceState.RUNNING, progress=self.polls * 10)
            return DeviceStatus(DeviceState.IDLE)

    worker = DeviceWorker()
    worker.device = Slow()
    worker._wait("Layer")
    assert worker.device.polls == 9, "the wait ended before the device did"


def test_a_streaming_machine_is_not_polled_after_the_job(app, png_bytes):
    """A galvo executes its command list while the list is still being sent, so run() returns done.

    Polling such a machine finds it idle, which the wait loop cannot tell from "has not started yet" —
    it would sit out the full start timeout after every layer before moving on.
    """
    from pyrograph.devices import DeviceProfile, DeviceState, DeviceStatus
    from pyrograph.gui.device import DeviceWorker

    class Streaming:
        profile = DeviceProfile(
            name="Galvo", width_mm=110.0, height_mm=110.0, dpi_steps=(254.0,), streams=True
        )

        def __init__(self):
            self.ran = 0
            self.polls = 0

        def run(self, job, name="pyrograph", progress=None):
            self.ran += 1

        def status(self):
            # The safety check asks once before the layer starts; only asking afterwards is waiting.
            if self.ran:
                self.polls += 1
            return DeviceStatus(DeviceState.IDLE)

    document = Document(
        layers=[
            Layer(
                params=LaserParams(dpi=254.0),
                objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)],
            )
        ]
    )
    worker = DeviceWorker()
    worker.device = Streaming()
    worker.engrave(document, "test")

    assert worker.device.ran == 1, "the layer never reached the device"
    assert worker.device.polls == 0, "a job that was already over was waited on anyway"


def test_a_machine_without_a_percentage_reports_a_busy_bar(app):
    """Not every controller counts its way to a hundred; a galvo only knows busy from ready.

    The absence of a number has to travel as one, or the bar sits at 0% for the whole burn and reads
    like a machine that never started.
    """
    from pyrograph.devices import DeviceState, DeviceStatus
    from pyrograph.gui.device import UNKNOWN, DeviceWorker

    class Vague:
        def __init__(self):
            self.polls = 0

        def status(self):
            self.polls += 1
            return DeviceStatus(DeviceState.RUNNING if self.polls < 3 else DeviceState.IDLE)

    seen = []
    worker = DeviceWorker()
    worker.device = Vague()
    worker.progress.connect(lambda label, percent: seen.append(percent))
    worker._wait("Layer")

    assert UNKNOWN in seen, "a missing percentage was reported as a real one"


def test_an_undecodable_image_does_not_break_the_redraw(drawing):
    """A rebuild that raises takes undo down with it — there is no way out of the document again."""
    drawing.apply(AddObject(0, ImageObject(data=b"not an image", width_mm=10.0, height_mm=10.0)))
    assert len(drawing.canvas.scene().items()) == 3, "the broken image is marked, not skipped"
    drawing.undo()
    assert not drawing.document.layers[0].objects


def test_a_locked_object_cannot_be_selected(drawing):
    locked = PathObject(path=Path.rect(10, 10, 20, 20), locked=True)
    drawing.apply(AddObject(0, locked))
    drawing.canvas.select_all()
    assert locked.id not in drawing.canvas.selection
    drawing.canvas.set_selection([locked.id])
    assert drawing.canvas.selection == []


def test_shift_extends_a_band_selection(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (10, 10), (30, 30))
    _drag(drawing.canvas, (60, 60), (80, 80))
    first, second = drawing.document.layers[0].objects

    drawing.canvas.set_tool(SelectTool())
    _drag(drawing.canvas, (5, 5), (40, 40))
    assert drawing.canvas.selection == [first.id]
    _drag(drawing.canvas, (50, 50), (90, 90), Qt.KeyboardModifier.ShiftModifier)
    assert set(drawing.canvas.selection) == {first.id, second.id}


def test_undoing_every_change_makes_the_document_clean_again(drawing):
    drawing.canvas.set_tool(ShapeTool("rect", "Rectangle"))
    _drag(drawing.canvas, (20, 20), (40, 40))
    assert drawing.dirty
    drawing.undo()
    assert not drawing.dirty, "there is nothing left to save"
    assert "*" not in drawing.windowTitle()


def test_frame_and_engrave_follow_the_connection(app, window):
    """The panel's buttons know when a job may start; the menu and the toolbar have to be told."""
    panel = window.device
    assert not window.act_frame.isEnabled()
    assert not window.act_engrave.isEnabled()

    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: window.act_engrave.isEnabled()), "still greyed out while connected"

    panel.close_requested.emit()
    assert _pump(app, lambda: not window.act_engrave.isEnabled())


def test_a_dead_link_is_reported_rather_than_raised(app, monkeypatch, window):
    """Left unhandled the poll raises out of its timer once a second, and the panel keeps saying idle."""
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel._connected)

    class Dead:
        def status(self):
            raise RuntimeError("cable pulled")

        def stop_frame(self):
            raise RuntimeError("cable pulled")

        def close(self):
            raise RuntimeError("cable pulled")

    said: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text: said.append(text))
    # Let the worker's own poll timer find it, on the worker's own thread — the path a pulled cable takes.
    panel.worker.device = Dead()
    assert _pump(app, lambda: not panel._connected), "a dead link left the panel connected"
    assert any("cable pulled" in text for text in said)


def test_a_malformed_svg_reports_itself_as_a_bad_import(tmp_path):
    """ElementTree's own exception would walk straight past the importer's error type."""
    from pyrograph.document import SvgImportError, import_svg

    broken = tmp_path / "broken.svg"
    broken.write_text("<svg><rect")
    with pytest.raises(SvgImportError):
        import_svg(broken)


@pytest.fixture
def panel_ports(app):
    """A device panel whose port list is ours.

    The machine running the tests may well have an engraver plugged in — the panel scans on construction,
    so its state has to be reset before a test can pretend anything about what is connected.
    """
    ports: list[str] = []
    boards = [0]
    panel = DevicePanel()
    panel.watcher.stop()
    panel.watcher._ports = lambda: list(ports)
    panel.watcher._galvos = lambda: boards[0]
    panel.watcher._seen = set()
    panel.watcher._galvo_seen = False
    panel.machine.setCurrentIndex(panel.machine.findData("laserpecker"))
    panel.mode.setCurrentIndex(panel.mode.findData("mock"))
    panel.address.clear()
    panel._picked = False
    yield panel, ports, boards
    panel.shutdown()


def test_a_plugged_in_engraver_is_offered(panel_ports):
    """Selected, not connected: opening the port stays the user's move."""
    panel, ports, _boards = panel_ports
    assert panel.mode.currentData() == "mock"

    ports.append("/dev/ttyUSB0")
    panel.watcher.scan()
    assert panel.mode.currentData() == "usb"
    assert panel.address.text() == "/dev/ttyUSB0"
    assert not panel._connected

    panel.state_text.setText("untouched")
    panel.watcher.scan()
    assert panel.state_text.text() == "untouched", "the same port must not report itself twice"

    ports.clear()
    panel.watcher.scan()
    ports.append("/dev/ttyACM0")
    panel.watcher.scan()
    assert panel.address.text() == "/dev/ttyACM0", "unplugging and replugging reports again"


def test_a_connection_chosen_by_hand_is_left_alone(panel_ports):
    panel, ports, _boards = panel_ports
    panel.mode.setCurrentIndex(panel.mode.findData("ble"))
    panel.address.setText("LaserPecker-1234")
    panel._chosen_by_hand()

    ports.append("/dev/ttyUSB0")
    panel.watcher.scan()
    assert panel.mode.currentData() == "ble"
    assert panel.address.text() == "LaserPecker-1234"


def test_a_bluetooth_scan_offers_what_it_found(app, monkeypatch, panel_ports):
    """The scan runs on the worker thread — the panel only shows what came back."""
    panel, _ports, _boards = panel_ports
    monkeypatch.setattr(
        "laserpecker.transport.scan_ble",
        lambda *_a, **_k: [("DD:0D:30:AA:BB:CC", "LaserPecker-IIAABBCC")],
    )
    panel.mode.setCurrentIndex(panel.mode.findData("ble"))
    assert not panel.scan_button.isHidden(), "Bluetooth is the mode that needs a scan"

    panel.scan()
    assert not panel.scan_button.isEnabled(), "a running scan must not be started twice"
    assert _pump(app, lambda: panel.address.text() == "DD:0D:30:AA:BB:CC")
    assert panel.scan_button.isEnabled()
    assert not panel._connected, "finding a device does not connect to it"


def test_an_empty_bluetooth_scan_says_so(app, monkeypatch, panel_ports):
    panel, _ports, _boards = panel_ports
    said: list[str] = []
    monkeypatch.setattr("laserpecker.transport.scan_ble", lambda *_a, **_k: [])
    monkeypatch.setattr(QMessageBox, "information", lambda _p, _t, text: said.append(text))

    panel.mode.setCurrentIndex(panel.mode.findData("ble"))
    panel.scan()
    assert _pump(app, lambda: bool(said)), "an empty scan left the user without an answer"
    assert "switched on" in said[0]
    assert panel.scan_button.isEnabled()


def test_the_picker_only_offers_links_a_machine_has(app):
    """A galvo has no Bluetooth; offering it is a dead end the user finds by trying."""
    panel = DevicePanel()
    try:
        assert panel.mode.findData("ble") >= 0, "a LaserPecker does have Bluetooth"

        panel.machine.setCurrentIndex(panel.machine.findData("galvo"))
        assert panel.mode.findData("ble") == -1
        assert panel.mode.findData("usb") >= 0
    finally:
        panel.shutdown()


def test_switching_machines_keeps_the_link_where_it_still_exists(app):
    panel = DevicePanel()
    try:
        panel.mode.setCurrentIndex(panel.mode.findData("usb"))
        panel.machine.setCurrentIndex(panel.machine.findData("galvo"))
        assert panel.mode.currentData() == "usb", "USB exists on both, so the choice should survive"

        panel.mode.setCurrentIndex(panel.mode.findData("mock"))
        panel.machine.setCurrentIndex(panel.machine.findData("laserpecker"))
        assert panel.mode.currentData() == "mock"
    finally:
        panel.shutdown()


def test_a_galvo_has_no_address_row_at_all(app):
    """The board is found by its USB identity, so an address field would be a question with no answer.

    Hidden rather than greyed out: whatever such a field said would be claiming something about hardware
    nobody has looked for yet — nothing is connected at the point this is on screen.
    """
    panel = DevicePanel()
    try:
        panel.machine.setCurrentIndex(panel.machine.findData("galvo"))
        panel.mode.setCurrentIndex(panel.mode.findData("usb"))
        assert panel.address.isHidden()
        assert panel.scan_button.isHidden()

        panel.machine.setCurrentIndex(panel.machine.findData("laserpecker"))
        assert not panel.address.isHidden(), "the row has to come back for a machine that needs it"
    finally:
        panel.shutdown()


def test_picking_the_galvo_connects_to_a_vector_device(app):
    """The whole point of the picker: what it selects is what the worker opens."""
    panel = DevicePanel()
    try:
        panel.open_requested.emit("galvo", "mock", "")
        assert _pump(app, lambda: panel._connected), "the mock galvo never connected"
        assert panel.worker.device.profile.paths
        assert not panel.worker.device.profile.raster

        panel.close_requested.emit()
        assert _pump(app, lambda: not panel._connected)
    finally:
        panel.shutdown()


def test_a_plugged_in_galvo_is_offered(panel_ports):
    """A galvo has no serial port, so it is found by its USB identity instead — same rule otherwise."""
    panel, _ports, boards = panel_ports
    assert panel.machine.currentData() == "laserpecker"

    boards[0] = 1
    panel.watcher.scan()
    assert panel.machine.currentData() == "galvo"
    assert panel.mode.currentData() == "usb"
    assert not panel._connected, "selected, not connected — opening the link stays the user's move"

    panel.state_text.setText("untouched")
    panel.watcher.scan()
    assert panel.state_text.text() == "untouched", "the same board must not report itself twice"


def test_a_galvo_does_not_override_a_choice_made_by_hand(panel_ports):
    panel, _ports, boards = panel_ports
    panel.machine.setCurrentIndex(panel.machine.findData("laserpecker"))
    panel.mode.setCurrentIndex(panel.mode.findData("ble"))
    panel._chosen_by_hand()

    boards[0] = 1
    panel.watcher.scan()
    assert panel.machine.currentData() == "laserpecker"
    assert panel.mode.currentData() == "ble"


def test_the_fill_spacing_is_editable_and_undoable(window):
    """Hatching is per layer, so it belongs next to the other laser parameters."""
    window.layers.hatch.setValue(0.3)
    window.layers.hatch_angle.setValue(45.0)
    window.layers._apply_params()

    assert window.document.layers[0].params.hatch_mm == pytest.approx(0.3)
    assert window.document.layers[0].params.hatch_angle == pytest.approx(45.0)

    window.undo()
    assert window.document.layers[0].params.hatch_mm == pytest.approx(0.1)


def test_zero_spacing_reads_as_outline_only(window):
    """A spacing of nothing is not a spacing — the box says what it means instead of showing 0.00 mm."""
    window.layers.hatch.setValue(0.0)
    assert window.layers.hatch.text() == "outline only"


def test_connecting_an_lp5_shows_its_bed_and_leaves_the_document_alone(app, window):
    """Framing an LP5 on a 100 mm bed traced 30 mm off: positions are the machine's own millimetres."""
    from pyrograph.devices import LP2, LP5

    before = [obj.bounds() for obj in window.document.objects()]
    window._machine_opened(LP5)
    assert window.canvas.bed == Rect(0, 0, 160, 160)
    assert window.canvas.best_area == LP5.best_area
    assert [obj.bounds() for obj in window.document.objects()] == before, "objects must not move"
    assert window.undo_stack.is_clean

    window._machine_opened(LP2)
    assert window.canvas.bed == Rect(0, 0, 100, 100)
    assert window.canvas.best_area is None


def test_the_last_machines_bed_is_shown_at_the_next_start(app, window):
    from pyrograph.devices import LP5

    window._machine_opened(LP5)
    later = MainWindow()
    try:
        assert later.canvas.bed == Rect(0, 0, 160, 160)
        assert later.canvas.best_area == LP5.best_area
    finally:
        later.device.shutdown()


def test_an_object_off_the_bed_is_marked_and_not_engraved(app, window):
    from pyrograph.devices import LP2, LaserPeckerDevice

    window.apply(AddObject(0, PathObject(path=Path.rect(120, 10, 20, 20))))
    window._machine_opened(LP2)
    assert "extends beyond the 100 × 100 mm bed" in window.statusBar().currentMessage()
    marks = [
        item for item in window.canvas.scene().items() if item.toolTip().startswith("Outside the bed")
    ]
    assert len(marks) == 1

    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock()
    failures = []
    worker.failed.connect(failures.append)
    worker.engrave(window.document, "test")
    assert failures and failures[0].startswith("Not engraving: the motif (0, 0) – (140, 30) mm extends beyond")
    assert not worker.device.driver.transport.uploads


def test_ctrl_c_closes_the_window_like_quit(app, window):
    """SIGINT used to surface as KeyboardInterrupt tracebacks from inside Qt slots, leaving the window up."""
    import signal

    from pyrograph.gui.interrupt import close_on_interrupt

    previous = signal.getsignal(signal.SIGINT)
    try:
        close_on_interrupt(window)
        window.show()
        assert _pump(app, window.isVisible)
        signal.raise_signal(signal.SIGINT)
        assert _pump(app, lambda: not window.isVisible()), "Ctrl+C left the window open"
    finally:
        signal.signal(signal.SIGINT, previous)


def test_the_layer_panel_offers_the_lp5_lasers_and_frequency_only_for_infrared(window):
    from pyrograph.devices import LP2, LP5

    panel = window.layers
    form = panel._form
    assert not form.isRowVisible(panel.laser), "no machine, no laser choice"

    window._machine_opened(LP5)
    assert form.isRowVisible(panel.laser)
    assert not form.isRowVisible(panel.frequency), "the blue laser takes no frequency"

    panel.laser.setCurrentIndex(panel.laser.findData(1064))
    assert form.isRowVisible(panel.frequency)
    assert window.document.layers[0].params.laser_nm == 1064
    panel.frequency.setValue(42)
    panel.frequency.editingFinished.emit()
    assert window.document.layers[0].params.frequency_khz == 42

    window._machine_opened(LP2)
    assert window.document.layers[0].params.laser_nm == 1064, "an LP2 must not rewrite the layer"
    # The layer asks for a laser the LP2 lacks: the picker shows that, so it can be switched there.
    assert form.isRowVisible(panel.laser) and panel.laser.currentIndex() == -1
    assert "not on this machine" in panel.laser.placeholderText()
    panel.power.setValue(33)
    panel.power.editingFinished.emit()
    assert window.document.layers[0].params.laser_nm == 1064, "another field must not pick a laser"
    panel.laser.setCurrentIndex(panel.laser.findData(450))
    assert window.document.layers[0].params.laser_nm == 450
    assert not form.isRowVisible(panel.laser), "one laser, and the layer uses it: nothing to choose"


def test_resolution_presets_jump_to_the_machines_steps(window):
    from pyrograph.devices import LP5

    window._machine_opened(LP5)
    buttons = {button.text(): button for button, _dpi in window.layers._presets}
    assert list(buttons) == ["1K", "2K", "4K", "8K"]

    buttons["2K"].click()
    assert window.document.layers[0].params.dpi == 508.0
    assert buttons["2K"].isChecked() and not buttons["1K"].isChecked()

    window.layers.dpi.setValue(300)  # free values stay possible; no preset lights up
    assert not any(button.isChecked() for button in buttons.values())
    window.undo()
    assert window.document.layers[0].params.dpi == 254.0


def test_an_open_guard_turns_engrave_off_and_leaves_framing_on(app, monkeypatch, window):
    """Framing with the guard open is how an LP5 is lined up; only burning is stopped."""
    from pyrograph.devices.laserpecker import UNSAFE

    from pyrograph.devices import LaserPeckerDevice

    lp5 = LaserPeckerDevice.mock(sw_version=800)
    monkeypatch.setattr(LaserPeckerDevice, "mock", classmethod(lambda cls: lp5))
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: window.act_engrave.isEnabled())

    panel.worker.device.driver.transport.error = 1
    assert _pump(app, lambda: not window.act_engrave.isEnabled()), "guard open, engrave still on"
    assert not panel.engrave_button.isEnabled()
    assert panel.frame_button.isEnabled() and window.act_frame.isEnabled(), "framing must stay possible"
    assert panel.state_text.text() == UNSAFE

    panel.worker.device.driver.transport.error = 0
    assert _pump(app, lambda: window.act_engrave.isEnabled()), "guard closed, still off"
    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)


def test_framing_shows_the_guard_as_it_opens_and_closes(app, monkeypatch, window):
    """Framing stays framing (blue) with the guard open; the reason comes and goes in its label."""
    from pyrograph.devices.laserpecker import UNSAFE
    from pyrograph.gui.device import _COLOUR

    from pyrograph.devices import DeviceState, LaserPeckerDevice

    lp5 = LaserPeckerDevice.mock(sw_version=800)
    monkeypatch.setattr(LaserPeckerDevice, "mock", classmethod(lambda cls: lp5))
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel._connected)
    panel.frame()
    assert _pump(app, lambda: panel._framing)

    lp5.driver.transport.error = 1
    assert _pump(app, lambda: panel.state_text.text() == f"framing — {UNSAFE}"), panel.state_text.text()
    assert _COLOUR[DeviceState.RUNNING] in panel.state_dot.styleSheet()

    lp5.driver.transport.error = 0
    assert _pump(app, lambda: panel.state_text.text() == "framing"), "the guard closed, the label did not follow"
    assert _COLOUR[DeviceState.RUNNING] in panel.state_dot.styleSheet()

    panel.stop_frame()
    assert _pump(app, lambda: not panel._framing)
    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)


def test_framing_works_with_the_guard_open(app):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    worker.device.driver.transport.error = 1
    said: list[str] = []
    worker.failed.connect(said.append)
    from pyrograph.devices import Frame

    worker.frame(Frame(Rect(10, 10, 20, 20)), 1)
    assert not said
    assert any(frame[3] == 0x02 for frame in worker.device.driver.transport.commands), "no frame was sent"


def test_a_guard_opened_after_the_button_was_pressed_still_stops_the_engraving(app, png_bytes):
    """The worker asks again at the moment of starting; the enabled button is a second old."""
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    worker.device.driver.transport.error = 1
    said: list[str] = []
    worker.failed.connect(said.append)
    document = Document(layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])])
    worker.engrave(document, "test")
    assert said and "Not engraving" in said[0]
    assert worker.device.driver.transport.uploads == [], "something was sent to burn"


def test_a_guard_opened_mid_job_aborts_it(app, png_bytes):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    transport = worker.device.driver.transport
    said: list[str] = []
    worker.failed.connect(said.append)
    original = transport._status

    def guard_opens_once_running():
        reply = original()
        if transport._mode == 1:  # engraving
            transport.error = 1
        return reply

    transport._status = guard_opens_once_running
    document = Document(
        layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])]
    )
    worker.engrave(document, "test")
    assert any("Engraving stopped" in text for text in said), said
    from laserpecker.protocol import Func

    funcs = [frame[3] for frame in transport.commands]
    started = funcs.index(Func.PRINT)
    assert Func.STOP in funcs[started:], "the job was not aborted on the machine"


def test_free_mode_is_offered_back_to_safe_mode_on_connect(app, monkeypatch, window):
    from laserpecker.device import LaserPecker
    from laserpecker.transport import MockTransport

    from pyrograph.devices import LaserPeckerDevice

    transport = MockTransport(sw_version=800)
    transport.settings["free"] = 1
    monkeypatch.setattr(LaserPeckerDevice, "mock", classmethod(lambda cls: cls(LaserPecker(transport))))
    asked: list[str] = []

    def answer(_parent, title, text, *rest):
        asked.append(text)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", answer)
    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: bool(asked)), "free mode was not mentioned"
    assert "not supported" in asked[0]
    assert _pump(app, lambda: transport.settings["free"] == 0), "safe mode was not restored"
    assert _pump(app, lambda: window.act_engrave.isEnabled())
    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)


def test_the_best_area_outline_is_only_drawn_not_hovered(window):
    """Its tooltip used to show over the whole inside of the area, i.e. most of an LP5's bed."""
    from pyrograph.devices import LP5

    window._machine_opened(LP5)
    outlines = [
        item
        for item in window.canvas.scene().items()
        if hasattr(item, "pen") and item.pen().style() == Qt.PenStyle.DashLine
    ]
    assert outlines, "the best area is not drawn"
    for item in outlines:
        assert not item.toolTip()
        assert item.acceptedMouseButtons() == Qt.MouseButton.NoButton


def test_the_machine_list_names_the_connected_model(app, monkeypatch, window):
    from laserpecker.device import LaserPecker
    from laserpecker.transport import MockTransport

    from pyrograph.devices import LaserPeckerDevice

    class Lp5(MockTransport):
        VERSION_REPLY = bytes.fromhex("aabb0b00032001321e86000300fd")  # firmware 800

    monkeypatch.setattr(LaserPeckerDevice, "mock", classmethod(lambda cls: cls(LaserPecker(Lp5()))))
    panel = window.device
    assert panel.machine.currentText() == "LaserPecker"
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: panel.machine.currentText() == "LaserPecker 5"), panel.machine.currentText()
    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)
    assert panel.machine.currentText() == "LaserPecker", "the family name comes back on disconnect"


def test_an_asleep_machine_can_be_neither_framed_nor_engraved(app, window):
    from laserpecker.protocol import WorkMode

    panel = window.device
    panel.open_requested.emit("laserpecker", "mock", "")
    assert _pump(app, lambda: window.act_engrave.isEnabled())

    panel.worker.device.driver.transport._mode = WorkMode.ASLEEP
    assert _pump(app, lambda: not window.act_frame.isEnabled()), "asleep, frame still on"
    assert not window.act_engrave.isEnabled()
    assert "pause button" in panel.state_text.text()

    panel.worker.device.driver.transport._mode = WorkMode.IDLE
    assert _pump(app, lambda: window.act_frame.isEnabled() and window.act_engrave.isEnabled())
    panel.close_requested.emit()
    assert _pump(app, lambda: not panel._connected)


def test_falling_asleep_mid_job_reads_as_interrupted_not_finished(app, png_bytes):
    from laserpecker.protocol import WorkMode

    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock()
    transport = worker.device.driver.transport
    original = transport._status

    def falls_asleep_once_running():
        if transport._mode == WorkMode.ENGRAVING:
            transport._mode = WorkMode.ASLEEP
        return original()

    transport._status = falls_asleep_once_running
    said: list[str] = []
    worker.failed.connect(said.append)
    document = Document(layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])])
    worker.engrave(document, "test")
    assert any("interrupted" in text for text in said), said


# ---------------------------------------------------------------------- layer management


def _layer_names(window) -> list[str]:
    return [layer.name for layer in window.document.layers]


def test_a_new_layer_copies_the_selected_layers_settings_and_takes_new_objects(window):
    window.layers.power.setValue(33)
    window.layers._apply_params()
    window.layers.add_layer()

    assert _layer_names(window) == ["Layer", "Layer 2"]
    assert window.document.layers[1].params.power == 33
    assert window.document.layers[1].colour != window.document.layers[0].colour
    assert window.layers.current_index == 1
    assert window.canvas.target_layer == 1  # what is drawn next goes into the new layer
    window.undo()
    assert _layer_names(window) == ["Layer"]


def test_layers_reorder_rename_and_recolour_through_undo(window):
    window.layers.add_layer()
    window.layers.rename_layer("Outline")
    window.layers.move_layer(-1)
    assert _layer_names(window) == ["Outline", "Layer"]
    assert window.layers.current_index == 0  # the moved layer stays selected
    assert not window.layers.up_button.isEnabled()

    window.layers.pick_colour("#9c36b5")
    assert window.document.layers[0].colour == "#9c36b5"
    for _ in range(3):
        window.undo()
    assert _layer_names(window) == ["Layer", "Layer 2"]


def test_deleting_a_layer_takes_its_objects_and_the_last_one_stays(window):
    assert not window.layers.remove_button.isEnabled()  # only one layer
    window.layers.remove_layer(confirm=False)
    assert len(window.document.layers) == 1

    window.layers.add_layer()
    window.layers.select_layer(0)
    window.layers.remove_layer(confirm=False)
    assert _layer_names(window) == ["Layer 2"]
    assert not list(window.document.objects())
    window.undo()
    assert len(list(window.document.objects())) == 2


def test_objects_are_drawn_in_their_layers_colour(window):
    window.layers.pick_colour("#2f9e44")
    path_item = next(i for i in window.canvas.scene().items() if i.data(0) and hasattr(i, "pen"))
    assert path_item.pen().color().name() == "#2f9e44"


def _listed(window, row: int = 0) -> list[str]:
    item = window.layers.tree.topLevelItem(row)
    return [item.child(i).text(0) for i in range(item.childCount())]


def _ids(window, row: int = 0) -> list[str]:
    return [obj.id for obj in window.document.layers[row].objects]


def test_a_layer_opens_to_list_its_objects_and_stays_open(window):
    path_id, _image_id = _ids(window)
    assert _listed(window) == ["Path", "Image"]  # bottom of the stack first, as stored
    window.layers.expand_layer(0)
    window.apply(SetObjectFields(path_id, {"name": "Plate"}))
    assert _listed(window) == ["Plate", "Image"]
    assert window.layers.tree.topLevelItem(0).isExpanded()  # a rebuild keeps it open


def test_selecting_in_the_list_selects_on_the_canvas_and_back(window):
    path_id, image_id = _ids(window)
    window.layers.tree.topLevelItem(0).child(1).setSelected(True)
    assert window.canvas.selection == [image_id]
    window.canvas.set_selection([path_id])
    assert window.layers.selected_objects() == [path_id]
    window.canvas.set_selection([])
    assert window.layers.selected_objects() == []


def test_hidden_layers_objects_cannot_be_selected_in_the_list(window):
    window.layers.tree.topLevelItem(0).setCheckState(0, Qt.CheckState.Unchecked)
    child = window.layers.tree.topLevelItem(0).child(0)
    assert not child.flags() & Qt.ItemFlag.ItemIsSelectable


def test_selected_objects_move_up_and_down_their_layer(window):
    path_id, image_id = _ids(window)
    window.canvas.set_selection([image_id])
    assert not window.layers.down_button.isEnabled()  # already at the end
    window.layers.up_button.click()
    assert _ids(window) == [image_id, path_id]
    assert window.canvas.selection == [image_id]  # still selected, in the list too
    assert window.layers.selected_objects() == [image_id]
    assert len(window.document.layers) == 1  # the layer did not move
    window.undo()
    assert _ids(window) == [path_id, image_id]


def test_objects_dropped_on_another_layer_move_into_it(window):
    from PySide6.QtWidgets import QAbstractItemView

    Position = QAbstractItemView.DropIndicatorPosition
    path_id, image_id = _ids(window)
    window.layers.add_layer()
    window.canvas.set_selection([path_id])
    window.layers.drop(window.layers.tree.topLevelItem(1), Position.OnItem)
    assert _ids(window, 0) == [image_id] and _ids(window, 1) == [path_id]
    assert window.canvas.selection == [path_id]
    assert window.layers.current_index == 1

    # Back, below the image: on top of it in the stack.
    window.canvas.set_selection([path_id])
    window.layers.drop(window.layers.tree.topLevelItem(0).child(0), Position.BelowItem)
    assert _ids(window, 0) == [image_id, path_id] and _ids(window, 1) == []
    window.undo()
    window.undo()
    assert _ids(window, 0) == [path_id, image_id]


def test_layers_dropped_above_another_move_before_it(window):
    from PySide6.QtWidgets import QAbstractItemView

    window.layers.add_layer()
    window.layers.rename_layer("Second")
    window.layers.tree.setCurrentItem(window.layers.tree.topLevelItem(1))  # the layer alone selected
    window.layers.drop(window.layers.tree.topLevelItem(0), QAbstractItemView.DropIndicatorPosition.AboveItem)
    assert _layer_names(window) == ["Second", "Layer"]
    assert window.layers.current_index == 0
    window.undo()
    assert _layer_names(window) == ["Layer", "Second"]


def test_rename_and_delete_work_on_the_selected_objects(window):
    path_id, image_id = _ids(window)
    window.canvas.set_selection([path_id])
    assert window.layers.remove_button.toolTip() == "Delete the selected objects"
    window.layers.rename_object(path_id, "Plate")
    assert window.document.object(path_id).name == "Plate"
    window.layers.remove()
    assert _ids(window) == [image_id]
    assert len(window.document.layers) == 1  # the layer stays


# ---------------------------------------------------------------------- properties


def _select_rect(window):
    rect = window.document.layers[0].objects[0]
    window.canvas.set_selection([rect.id])
    return rect


def test_typing_a_size_makes_the_shape_exactly_that_big(window):
    rect = _select_rect(window)  # 30 × 20 at (10, 10)
    panel = window.properties
    assert panel.width.value() == pytest.approx(30.0)

    panel.lock_proportions.setChecked(False)
    panel.width.setValue(5.0)
    panel.width.editingFinished.emit()
    panel.height.setValue(5.0)
    panel.height.editingFinished.emit()
    box = rect.bounds()
    assert (box.x, box.y, box.width, box.height) == pytest.approx((10.0, 10.0, 5.0, 5.0))

    window.undo()
    window.undo()
    assert rect.bounds().width == pytest.approx(30.0)


def test_keeping_proportions_scales_both_sides(window):
    rect = _select_rect(window)
    window.properties.width.setValue(15.0)
    window.properties.width.editingFinished.emit()
    assert (rect.bounds().width, rect.bounds().height) == pytest.approx((15.0, 10.0))


def test_typing_a_position_moves_the_selection(window):
    rect = _select_rect(window)
    window.properties.x.setValue(50.0)
    window.properties.x.editingFinished.emit()
    assert (rect.bounds().x, rect.bounds().y) == pytest.approx((50.0, 10.0))


def test_an_untouched_field_writes_nothing(window):
    _select_rect(window)
    window.properties.width.editingFinished.emit()  # focus passing through
    window.properties.outline.editingFinished.emit()
    assert not window.undo_stack.can_undo


def test_fill_and_outline_are_set_from_the_panel(window):
    rect = _select_rect(window)
    window.properties.fill.click()
    assert rect.fill is True
    window.properties.outline.setValue(0.3)
    window.properties.outline.editingFinished.emit()
    assert rect.stroke_width_mm == pytest.approx(0.3)
    window.properties.outline.setValue(0.0)  # "auto": back to the layer's width
    window.properties.outline.editingFinished.emit()
    assert rect.stroke_width_mm is None


def test_the_layer_box_moves_the_selection_to_another_layer(window):
    window.layers.add_layer()
    rect = _select_rect(window)
    assert window.properties.layer.currentIndex() == 0
    window.properties.layer.setCurrentIndex(1)
    window.properties.layer.activated.emit(1)
    assert window.document.find(rect.id)[0] == 1
    assert window.canvas.selection == [rect.id]  # still selected after the move


def test_text_properties_edit_the_text_object(window, font_path):
    from pyrograph.document import TextObject

    text = TextObject(name="t", text="Hi", font_path=font_path, size_mm=10.0)
    window.apply(AddObject(0, text))
    window.canvas.set_selection([text.id])
    panel = window.properties
    assert not panel._text_box.isHidden()

    panel.text.setText("Hello")
    panel.text.editingFinished.emit()
    panel.size.setValue(5.0)
    panel.size.editingFinished.emit()
    panel.spacing.setValue(1.0)
    panel.spacing.editingFinished.emit()
    assert (text.text, text.size_mm, text.letter_spacing_mm) == ("Hello", 5.0, 1.0)

    _select_rect(window)
    assert panel._text_box.isHidden()  # a shape has no text settings


# ---------------------------------------------------------------------- picking and drawing


def _two_layers(drawing):
    """A small filled square on the first layer, under an empty rectangle around it on a second."""
    from pyrograph.document import AddLayer

    small = PathObject(name="small", path=Path.rect(40, 40, 10, 10), fill=True)
    frame = PathObject(name="frame", path=Path.rect(20, 20, 50, 50))
    drawing.apply(AddObject(0, small))
    drawing.apply(AddLayer(Layer(name="top")))
    drawing.apply(AddObject(1, frame))
    drawing.canvas.set_tool(SelectTool())
    return small, frame


def _click(view, at_mm):
    _drag(view, at_mm, at_mm)


def test_an_empty_shape_does_not_hide_what_is_beneath_it(drawing):
    small, frame = _two_layers(drawing)
    _click(drawing.canvas, (45, 45))
    assert drawing.canvas.selection == [small.id]
    _click(drawing.canvas, (20, 35))  # on the frame's left edge
    assert drawing.canvas.selection == [frame.id]
    _click(drawing.canvas, (30, 30))  # inside the selected frame, on nothing: it stays selected
    assert drawing.canvas.selection == [frame.id]
    _click(drawing.canvas, (90, 90))  # the bare bed
    assert drawing.canvas.selection == []


def test_a_selection_is_dragged_from_anywhere_inside_its_box(drawing):
    _small, frame = _two_layers(drawing)
    drawing.canvas.set_selection([frame.id])
    _drag(drawing.canvas, (30, 30), (35, 30))
    assert frame.bounds().x == pytest.approx(25.0, abs=0.5)


def test_a_fill_is_drawn_see_through(drawing):
    small, _frame = _two_layers(drawing)
    item = drawing.canvas._items[small.id]
    assert 0 < item.brush().color().alpha() < 255


def test_dragging_a_handle_does_not_thicken_the_line_on_screen(drawing):
    _small, frame = _two_layers(drawing)
    drawing.canvas.set_selection([frame.id])
    drawing.canvas.begin_preview()
    drawing.canvas.preview(Transform.scale(3.0))
    item = drawing.canvas._items[frame.id]
    assert item.transform().isIdentity()  # the path is redrawn, so the pen keeps its width
    assert item.path().boundingRect().width() == pytest.approx(150.0)


def test_an_arrow_click_in_the_properties_applies_without_enter(app, window):
    rect = _select_rect(window)
    window.properties.lock_proportions.setChecked(False)
    for _ in range(3):
        window.properties.width.stepUp()  # three quick clicks
    assert _pump(app, lambda: rect.bounds().width == pytest.approx(33.0), timeout=3.0)
    window.undo()  # the burst was one edit
    assert rect.bounds().width == pytest.approx(30.0)


def test_an_arrow_click_in_the_layer_panel_applies_without_enter(app, window):
    window.layers.power.stepUp()
    window.layers.power.stepUp()
    assert _pump(app, lambda: window.document.layers[0].params.power == 62, timeout=3.0)
    window.undo()
    assert window.document.layers[0].params.power == 60


def _drag_handle_of_a_wide_rect(drawing, handle_at, to, modifiers=Qt.KeyboardModifier.NoModifier):
    rect = PathObject(path=Path.rect(20, 20, 40, 20))
    drawing.apply(AddObject(0, rect))
    drawing.canvas.set_tool(SelectTool())
    drawing.canvas.set_selection([rect.id])
    _drag(drawing.canvas, handle_at, to, modifiers)
    return rect.bounds()


def test_locked_proportions_hold_for_an_edge_handle_too(drawing):
    assert drawing.canvas.lock_proportions
    box = _drag_handle_of_a_wide_rect(drawing, (60, 30), (80, 30))  # right edge, 40 → 60 mm wide
    assert (box.width, box.height) == pytest.approx((60.0, 30.0), abs=0.5)


def test_shift_frees_locked_proportions_for_one_drag(drawing):
    box = _drag_handle_of_a_wide_rect(drawing, (60, 30), (80, 30), Qt.KeyboardModifier.ShiftModifier)
    assert (box.width, box.height) == pytest.approx((60.0, 20.0), abs=0.5)


def test_unticking_the_lock_frees_the_handles(drawing):
    drawing.properties.lock_proportions.setChecked(False)
    assert not drawing.canvas.lock_proportions
    box = _drag_handle_of_a_wide_rect(drawing, (60, 40), (80, 50))  # bottom-right corner
    assert (box.width, box.height) == pytest.approx((60.0, 30.0), abs=0.5)


def test_the_weight_slider_sets_and_resets_a_texts_weight(app, window, font_path):
    from pyrograph.document import TextObject, font_weights

    text = TextObject(name="t", text="Hi", font_path=font_path, size_mm=10.0)
    window.apply(AddObject(0, text))
    window.canvas.set_selection([text.id])
    panel = window.properties
    assert panel.weight.value() == font_weights(font_path).own  # shows the file's own weight
    assert not panel.weight_reset.isEnabled()

    target = 300 if font_weights(font_path).own > 500 else 700
    panel.weight_slider.setValue(target)
    assert _pump(app, lambda: text.weight == target, timeout=3.0)  # applied once the slider rests
    assert panel.weight_reset.isEnabled()
    panel.weight_reset.click()
    assert text.weight is None


# ---------------------------------------------------------------------- navigation and shortcuts


def _press(view, kind, at, button):
    position = QPointF(*at)
    return QMouseEvent(kind, position, view.viewport().mapToGlobal(position.toPoint()), button, button,
                       Qt.KeyboardModifier.NoModifier)


def _middle_drag(view, start, end):
    view.mousePressEvent(_press(view, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.MiddleButton))
    view.mouseMoveEvent(_press(view, QEvent.Type.MouseMove, end, Qt.MouseButton.MiddleButton))
    view.mouseReleaseEvent(_press(view, QEvent.Type.MouseButtonRelease, end, Qt.MouseButton.MiddleButton))


def test_a_middle_drag_pans_in_any_tool_without_disturbing_it(app, drawing):
    from pyrograph.gui.tools import PolylineTool

    view = drawing.canvas
    view.scale(8, 8)  # zoomed in, so there is somewhere to scroll to
    app.processEvents()
    tool = PolylineTool(close=False)
    view.set_tool(tool)
    _drag(view, (20, 20), (20, 20))  # the first point of a polyline
    before = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())

    _middle_drag(view, (300, 300), (200, 250))
    after = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
    assert after == (before[0] + 100, before[1] + 50)
    assert len(tool._points) == 1  # the polyline is still being drawn, untouched by the pan
    assert not drawing.document.layers[0].objects


def test_each_tool_has_a_key_and_says_so(drawing):
    from PySide6.QtTest import QTest

    actions = {name: action for action, name in drawing._tool_actions}
    keys = [action.shortcut().toString() for action in actions.values()]
    assert all(keys) and len(set(keys)) == len(keys)  # every tool has one, and no two share it
    assert "(R)" in actions["rect"].toolTip()

    drawing.canvas.setFocus()
    QTest.keyClick(drawing.canvas, Qt.Key.Key_R)
    assert drawing.canvas.tool.name == "rect" and actions["rect"].isChecked()
    QTest.keyClick(drawing.canvas, Qt.Key.Key_V)
    assert drawing.canvas.tool.name == "select"


def test_typing_in_a_field_does_not_switch_tools(app, drawing, font_path):
    from PySide6.QtTest import QTest

    from pyrograph.document import TextObject

    text = TextObject(name="t", text="Hi", font_path=font_path)
    drawing.apply(AddObject(0, text))
    drawing.canvas.set_selection([text.id])
    field = drawing.properties.text
    field.setFocus()
    field.selectAll()
    QTest.keyClicks(field, "rEv")
    assert field.text() == "rEv"
    assert drawing.canvas.tool.name == "select"

    box = drawing.properties.size  # a number box takes no letters, but must not pass them on either
    box.setFocus()
    QTest.keyClicks(box, "rl")
    assert drawing.canvas.tool.name == "select"


# ---------------------------------------------------------------------- raster or vector


def test_a_layer_says_how_it_will_burn_and_can_be_forced_to_raster(window):
    from pyrograph.devices import LP5

    window.layers.set_machine(LP5)
    window.layers.add_layer()  # empty: traced
    panel = window.layers
    assert panel.tree.topLevelItem(1).text(0).endswith("· vector")
    assert panel.mode.text().startswith("Vector")
    assert panel._form.isRowVisible(panel.hatch) and not panel._form.isRowVisible(panel.line_width)

    panel.burn_as.setCurrentIndex(panel.burn_as.findData("raster"))
    panel.burn_as.activated.emit(panel.burn_as.currentIndex())
    assert window.document.layers[1].params.burn_as == "raster"
    assert panel.tree.topLevelItem(1).text(0).endswith("· raster")
    assert panel.mode.text() == "Raster: set above"
    assert panel._form.isRowVisible(panel.line_width) and not panel._form.isRowVisible(panel.hatch)

    panel.burn_as.setCurrentIndex(panel.burn_as.findData("relief"))
    panel.burn_as.activated.emit(panel.burn_as.currentIndex())
    assert panel.tree.topLevelItem(1).text(0).endswith("· relief")
    assert panel.mode.text().startswith("Relief: up to 10 slices")
    assert panel._form.isRowVisible(panel.relief_slices) and not panel._form.isRowVisible(panel.hatch)
    window.undo()
    window.undo()
    assert window.document.layers[1].params.burn_as == "auto"


def test_a_layer_with_an_image_is_raster_and_says_why(window):
    from pyrograph.devices import LP5

    window.layers.set_machine(LP5)  # the fixture's layer holds a bitmap
    assert window.layers.mode.text() == "Raster: the layer holds an image"


def test_a_raster_only_machine_hides_the_switch(window):
    from pyrograph.devices import LP2

    window.layers.set_machine(LP2)  # raster only, and no lift: nothing to choose
    assert not window.layers._form.isRowVisible(window.layers.burn_as)
    assert window.layers.mode.text() == "Raster: vector engraving is not supported on the LaserPecker 2 yet"
    assert "cannot send vector jobs to the LaserPecker 2 yet" in window.layers.mode.toolTip()


# ---------------------------------------------------------------------- laser alignment


def test_each_laser_is_shifted_by_its_own_offset(app):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    worker.set_laser_offsets({1064: (-0.2, 0.1)})  # IR lands 0.2 mm left and 0.1 mm low
    square = Path.rect(60, 80, 5, 5)
    document = Document(
        layers=[
            Layer(name="blue", params=LaserParams(laser_nm=450), objects=[PathObject(path=square)]),
            Layer(name="ir", params=LaserParams(laser_nm=1064), objects=[PathObject(path=square)]),
        ],
    )
    worker.engrave(document, "test")
    blue, ir = (upload[64:].decode() for upload in worker.device.driver.transport.uploads)
    assert "G0 X60.000 Y80.000" in blue  # the framing laser is the reference: untouched
    assert "G0 X60.200 Y79.900" in ir  # shifted the other way, to cancel the offset


def test_a_job_its_laser_offset_pushes_off_the_bed_is_refused_before_anything_burns(app):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    worker.set_laser_offsets({1064: (0.5, 0.0)})  # IR lands 0.5 mm right: its jobs move 0.5 mm left
    failures: list[str] = []
    worker.failed.connect(failures.append)
    document = Document(
        layers=[
            Layer(name="blue", params=LaserParams(laser_nm=450), objects=[PathObject(path=Path.rect(60, 80, 5, 5))]),
            Layer(name="ir", params=LaserParams(laser_nm=1064), objects=[PathObject(path=Path.rect(0, 80, 5, 5))]),
        ],
    )
    worker.engrave(document, "test")
    assert failures and failures[0].startswith("Not engraving: layer 'ir', shifted by its laser's alignment")
    assert worker.device.driver.transport.uploads == [], "the blue layer must not burn either"


def test_the_alignment_is_kept_per_machine(app):
    from pyrograph.devices import LP2, LP5
    from pyrograph.gui import settings as gui_settings

    panel = DevicePanel()
    try:
        sent: list[dict] = []
        panel.laser_offsets_changed.connect(sent.append)
        panel._opened(LP5)
        panel._identified("LP5-TEST1")
        assert not panel.alignment_box.isHidden()
        assert sent[-1] == {1064: (0.0, 0.0)}  # nothing measured yet

        x, y = panel._offset_fields[1064]
        x.setValue(-0.2)
        assert gui_settings.laser_offset("LP5-TEST1", 1064) == (-0.2, 0.0)
        assert sent[-1] == {1064: (-0.2, 0.0)}

        panel._identified("LP5-OTHER")  # another unit starts from zero
        assert panel._offset_fields[1064][0].value() == 0.0
        panel._identified("LP5-TEST1")  # and the first one is remembered
        assert panel._offset_fields[1064][0].value() == pytest.approx(-0.2)

        panel._opened(LP2)
        panel._identified("LaserPecker 2")  # one laser: nothing to align
        assert panel.alignment_box.isHidden()
    finally:
        panel.shutdown()


# ---------------------------------------------------------------------- combining shapes


def test_combining_from_the_menu_replaces_the_selection_with_one_shape(window):
    from pyrograph.document.boolean import Operation

    rect = window.document.layers[0].objects[0]
    other = PathObject(path=Path.rect(25, 15, 30, 20), fill=True)
    window.apply(AddObject(0, other))
    window.canvas.set_selection([rect.id])
    assert not window.combine_actions[Operation.UNION].isEnabled()  # one shape is not enough
    window.canvas.set_selection([rect.id, other.id])
    assert window.combine_actions[Operation.UNION].isEnabled()

    window.combine_actions[Operation.UNION].trigger()
    shapes = [obj for obj in window.document.objects() if isinstance(obj, PathObject)]
    assert len(shapes) == 1 and window.canvas.selection == [shapes[0].id]
    window.undo()
    assert rect.id in [obj.id for obj in window.document.objects()]


def test_shift_clicking_away_the_last_selected_shape_starts_no_drag(drawing):
    """Shift-click on the only selected shape deselects it; dragging on from there has nothing to move.
    It used to go into move mode anyway and fail on every mouse move until the button came up."""
    rect = PathObject(path=Path.rect(20, 20, 30, 20), fill=True)
    drawing.apply(AddObject(0, rect))
    drawing.canvas.set_tool(SelectTool())
    drawing.canvas.set_selection([rect.id])
    before = rect.bounds()

    errors: list[BaseException] = []
    hook, sys.excepthook = sys.excepthook, lambda kind, value, trace: errors.append(value)
    try:
        _drag(drawing.canvas, (30, 30), (40, 35), Qt.KeyboardModifier.ShiftModifier)
    finally:
        sys.excepthook = hook
    assert not errors, errors
    assert drawing.canvas.selection == []
    assert rect.bounds() == before


# ---------------------------------------------------------------------- speed and depth


def test_on_a_vector_layer_a_set_speed_greys_out_depth(window):
    from pyrograph.devices import LP5

    window.layers.set_machine(LP5)
    window.layers.add_layer()  # empty, so a vector layer
    panel = window.layers
    assert panel.speed.text() == "from depth"
    assert panel.depth.isEnabled()
    panel.depth.setValue(10)
    assert panel.depth_hint.text() == "≈ 3457 mm/s"  # the LP5's own curve

    panel.depth.setValue(100)
    assert panel.depth_hint.text() == "≈ 0.46 mm/s"  # slow, but not zero
    panel._apply_params()  # what the settle timer does half a second later

    panel.speed.setValue(200)
    panel._apply_params()
    assert panel.depth.isHidden()  # no stale value left on show
    assert panel.depth_hint.text() == "not used: the speed is set"
    assert window.document.layers[1].params.depth == 100  # kept for when the speed goes back to 0
    panel.speed.setValue(0)
    assert not panel.depth.isHidden() and panel.depth.value() == 100
    assert "Set it to 0" in panel.speed.toolTip()


def test_on_an_lp5_raster_layer_speed_is_not_offered(window):
    from pyrograph.devices import LP2, LP5

    window.layers.set_machine(LP5)  # the fixture's layer holds a bitmap: raster
    panel = window.layers
    assert not panel._form.isRowVisible(panel.speed)
    assert panel.depth.isEnabled() and "dot" in panel.depth.toolTip()

    window.layers.set_machine(LP2)  # its firmware does not read the speed either (3.16, checked)
    assert not panel._form.isRowVisible(panel.speed)
    assert "depth × 20 µs" in panel.depth.toolTip()


def test_the_lp5_curve_covers_every_depth():
    from laserpecker.models import LP5

    curve = LP5.depth_speed_mm_s
    assert len(curve) == 100
    assert curve[0] == pytest.approx(9949.69) and curve[9] == pytest.approx(3457.31)
    assert all(a > b for a, b in zip(curve, curve[1:]))  # deeper is always slower


def test_speed_and_depth_tooltips_give_their_ranges(window):
    from pyrograph.devices import LP5

    window.layers.set_machine(LP5)
    window.layers.add_layer()  # vector
    panel = window.layers
    assert "Range 0–10 000 mm/s" in panel.speed.toolTip()
    assert "Range 1–100" in panel.depth.toolTip()
    assert "9950 mm/s at 1 down to 0.46 mm/s at 100" in panel.depth.toolTip()

    panel.select_layer(0)  # the fixture's bitmap layer: raster
    assert "20 µs to 2 ms" in panel.depth.toolTip()


# ---------------------------------------------------------------------- passes in the progress bar


def test_progress_names_the_pass_and_covers_the_whole_layer():
    from pyrograph.devices import DeviceState, DeviceStatus
    from pyrograph.gui.device import job_progress

    def running(rate, current):
        return DeviceStatus(DeviceState.RUNNING, progress=rate, current_pass=current)

    assert job_progress("Logo", 3, running(52, 1)) == ("engraving Logo, pass 1 of 3", 17)
    assert job_progress("Logo", 3, running(40, 2)) == ("engraving Logo, pass 2 of 3", 46)
    assert job_progress("Logo", 3, running(98, 3)) == ("engraving Logo, pass 3 of 3", 99)
    assert job_progress("Logo", 1, running(40, 1)) == ("engraving Logo", 40)  # one pass: nothing to count
    # Right after a start the LP5 repeats the previous job's numbers once (measured: pass 20 at 99 %).
    assert job_progress("Logo", 3, running(99, 20)) == ("engraving Logo", 0)
    assert job_progress("Logo", 3, running(40, None)) == ("engraving Logo", 40)  # a machine that does not say


def test_without_a_percentage_the_label_says_the_pass_and_the_time():
    from pyrograph.devices import DeviceState, DeviceStatus
    from pyrograph.gui.device import UNKNOWN, job_progress

    vector = DeviceStatus(DeviceState.RUNNING, progress=None, current_pass=2)
    assert job_progress("Logo", 3, vector, 75.4) == ("engraving Logo, pass 2 of 3 — 1:15", UNKNOWN)
    assert job_progress("Logo", 1, vector, 5) == ("engraving Logo — 0:05", UNKNOWN)
    stale = DeviceStatus(DeviceState.RUNNING, progress=None, current_pass=20)
    assert job_progress("Logo", 3, stale, 0) == ("engraving Logo — 0:00", UNKNOWN)
    assert job_progress("Logo", 3, vector) == ("engraving Logo, pass 2 of 3", UNKNOWN)


def test_a_three_pass_job_counts_its_passes_and_the_bar_only_goes_up(app, png_bytes):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    seen: list[tuple[str, int]] = []
    worker.progress.connect(lambda label, percent: seen.append((label, percent)))
    document = Document(
        layers=[
            Layer(
                name="logo",
                params=LaserParams(passes=3),
                objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)],
            )
        ]
    )
    worker.engrave(document, "test")
    burning = [(label, percent) for label, percent in seen if label.startswith("engraving")]
    labels = {label for label, _ in burning}
    assert {"engraving logo, pass 1 of 3", "engraving logo, pass 2 of 3", "engraving logo, pass 3 of 3"} <= labels
    percents = [percent for _, percent in burning]
    assert percents == sorted(percents), percents


@pytest.mark.parametrize("start", ["fitted", "zoomed in"])
def test_the_wheel_zooms_around_the_pointer(app, drawing, start):
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QWheelEvent

    view = drawing.canvas
    view.fit()
    if start == "zoomed in":
        view.scale(4, 4)
    app.processEvents()
    before_scale = view.transform().m11()
    at = QPoint(view.viewport().width() // 3, view.viewport().height() // 3)
    under = view.mapToScene(at)
    for _ in range(3):
        event = QWheelEvent(
            QPointF(at), QPointF(view.viewport().mapToGlobal(at)), QPoint(), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
        )
        view.wheelEvent(event)
    after = view.mapToScene(at)
    assert view.transform().m11() > before_scale * 1.5  # it did zoom
    assert (after.x(), after.y()) == pytest.approx((under.x(), under.y()), abs=0.5)


def _flaky_error(transport, bad_polls):
    """Make the transport report error 1 on the given status polls only (counting from 0)."""
    original = transport._status
    count = {"n": 0}

    def status():
        transport.error = 1 if count["n"] in bad_polls else 0
        count["n"] += 1
        return original()

    transport._status = status


def test_a_stale_error_for_one_poll_does_not_refuse_the_job(app, png_bytes):
    """An LP5 can report error 1 for a poll right after a frame or a job; asking again must clear it."""
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    _flaky_error(worker.device.driver.transport, bad_polls={0})
    said: list[str] = []
    worker.failed.connect(said.append)
    document = Document(layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])])
    worker.engrave(document, "test")
    assert not said, said
    assert worker.device.driver.transport.uploads, "the job was refused"


def test_a_stale_error_for_one_poll_mid_job_does_not_abort_it(app, png_bytes):
    from laserpecker.protocol import Func

    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    transport = worker.device.driver.transport
    _flaky_error(transport, bad_polls={2})
    said: list[str] = []
    worker.failed.connect(said.append)
    document = Document(layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])])
    worker.engrave(document, "test")
    assert not said, said
    assert Func.STOP not in [frame[3] for frame in transport.commands[-3:]], "the job was aborted"


def test_a_job_the_machine_refuses_is_stopped_and_reported(app, png_bytes):
    """Error 1 that holds: the LP5 holds the job without burning; the worker must stop it and say why."""
    from laserpecker.protocol import Func

    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    transport = worker.device.driver.transport
    transport.holds_unsafe_jobs = True
    original = transport._status

    def guard_opens_after_the_start_check():
        reply = original()
        transport.error = 1  # the check saw it shut; it is open by the time the job starts
        return reply

    transport._status = guard_opens_after_the_start_check
    said: list[str] = []
    worker.failed.connect(said.append)
    document = Document(layers=[Layer(objects=[ImageObject(data=png_bytes, width_mm=10.0, height_mm=10.0)])])
    worker.engrave(document, "test")
    assert any("Engraving stopped" in text for text in said), said
    assert Func.STOP in [frame[3] for frame in transport.commands[-3:]]


def test_the_pause_button_follows_a_job_the_machine_holds(app):
    from pyrograph.devices import DeviceState, DeviceStatus
    from pyrograph.gui.device import DevicePanel

    panel = DevicePanel()
    panel._busy = True
    panel._show_status(DeviceStatus(DeviceState.PAUSED))
    assert panel.pause_button.isChecked(), "held by the machine, but Pause still offered"
    panel._show_status(DeviceStatus(DeviceState.RUNNING))
    assert not panel.pause_button.isChecked()
    panel.shutdown()


def _square(x, y, size):
    from pyrograph.document import Path, PathObject

    return PathObject(path=Path.rect(x, y, size, size))


def test_framing_outside_the_safe_zone_says_so_but_still_frames(app):
    """LDS' note when a frame leaves the optimal area: a word in passing, not a refusal."""
    from pyrograph.devices import LP5
    from pyrograph.gui.device import OUTSIDE_SAFE_ZONE, DevicePanel

    panel = DevicePanel()
    panel._profile = LP5
    notes: list[str] = []
    frames: list = []
    panel.notice.connect(notes.append)
    panel.frame_requested.connect(lambda bounds, power: frames.append(bounds))
    corner = Document(layers=[Layer(objects=[_square(21, 1, 5)])])
    panel.set_document(corner)
    panel.frame()
    assert notes == [OUTSIDE_SAFE_ZONE] and len(frames) == 1
    centre = Document(layers=[Layer(objects=[_square(78, 78, 5)])])
    panel.set_document(centre)
    panel.frame()
    assert notes == [OUTSIDE_SAFE_ZONE] and len(frames) == 2, "the centre is fine"
    panel.shutdown()


def test_framing_off_the_bed_is_refused(app, monkeypatch):
    """As Engrave refuses it: a frame off the bed shows where nothing can burn."""
    from pyrograph.devices import LP5
    from pyrograph.gui.device import DevicePanel

    said: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text: said.append(text))
    panel = DevicePanel()
    panel._profile = LP5
    frames: list = []
    panel.frame_requested.connect(lambda frame, power: frames.append(frame))
    panel.set_document(Document(layers=[Layer(objects=[_square(-5, 50, 20)])]))
    panel.frame()
    assert not frames
    assert said and said[0].startswith("Not framing: the motif (-5, 50) – (15, 70) mm extends beyond")
    panel.shutdown()


def test_the_abort_button_reaches_the_worker(app):
    """It used to raise "native Qt signal instance 'abort_requested' is not callable" and abort nothing."""
    panel = DevicePanel()
    heard: list[bool] = []
    panel.abort_requested.connect(lambda: heard.append(True))
    panel.abort_button.setEnabled(True)
    panel.abort_button.click()
    assert heard == [True]
    panel.shutdown()

def test_closing_the_device_mid_job_stops_the_engraver(app):
    """The program is closing while a job burns: the job must not carry on with nobody to stop it."""
    from laserpecker.protocol import Func

    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock(sw_version=800)
    transport = worker.device.driver.transport
    worker._busy = True
    worker.close_device()
    assert Func.STOP in [frame[3] for frame in transport.commands]
    assert worker._stop, "the wait loop must end too"


def test_only_a_usb_connection_gets_a_watchdog(app):
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker._arm_watchdog(LaserPeckerDevice.mock(sw_version=800))
    assert worker._watchdog is None, "the demo device has no port to reopen"


class _FailingDevice:
    def stop_frame(self):
        raise OSError("link gone")


class _Watchdog:
    disarmed = False

    def disarm(self):
        self.disarmed = True


def test_a_failed_close_disarms_the_watchdog_when_nothing_runs(app):
    """It would otherwise stop a job another program starts on the port later."""
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device, worker._watchdog = _FailingDevice(), (watchdog := _Watchdog())
    worker.close_device()
    assert watchdog.disarmed


def test_a_failed_close_keeps_the_watchdog_while_framing(app):
    """The stop may not have got through: the watchdog sends one when the program exits."""
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device, worker._watchdog = _FailingDevice(), (watchdog := _Watchdog())
    worker._framing = True
    worker.close_device()
    assert not watchdog.disarmed


def test_quitting_during_a_job_asks_first(window, monkeypatch):
    asked: list[str] = []

    def answer(_parent, _title, text, *rest):
        asked.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer)
    window.device._busy = True
    from PySide6.QtGui import QCloseEvent

    event = QCloseEvent()
    window.closeEvent(event)
    assert asked and "job is running" in asked[0]
    assert not event.isAccepted(), "said no, but the window closed anyway"
    window.device._busy = False


def _grey_png(size=(40, 40)) -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.linear_gradient("L").resize(size).save(buffer, format="PNG")
    return buffer.getvalue()


def test_an_image_on_a_raster_layer_is_drawn_as_the_dots_it_will_burn(window):
    """The canvas shows the dithered result at the layer's resolution, the same pixels the job sends."""
    from pyrograph.job import layer_box, render_image

    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0, transform=Transform.translate(50, 50))
    window.document.layers[0].objects = [image]
    window.canvas.rebuild()
    item = window.canvas._items[image.id]
    shown = item.pixmap().toImage().convertToFormat(item.pixmap().toImage().Format.Format_Grayscale8)
    layer = window.document.layers[0]
    _x, _y, dots = render_image(image, layer_box(layer), layer.params.dpi)
    assert (shown.width(), shown.height()) == dots.size
    values = {shown.pixelColor(x, y).value() for x in range(shown.width()) for y in range(shown.height())}
    assert values <= {0, 255}, "not dithered"
    assert item.sceneBoundingRect().width() == pytest.approx(10.0, abs=0.2), "not placed at its real size"




def test_a_relief_layer_on_a_machine_without_a_lift_can_be_switched_back(window):
    from dataclasses import replace

    from pyrograph.devices import LP2

    window.layers.set_machine(LP2)
    window.apply(SetLayerParams(0, replace(window.document.layers[0].params, burn_as="relief")))
    assert window.layers._form.isRowVisible(window.layers.burn_as)
    assert window.layers.mode.text() == "Relief: the LaserPecker 2 cannot engrave in relief"


def test_the_relief_start_slice_is_offered_with_a_relief_layer_and_set_after_a_stop(window):
    """Shown only for a relief layer; a stop fills it in, the button names it, and Engrave sends it. A
    document opened afterwards starts at the top again."""
    from dataclasses import replace

    panel = window.device
    assert panel._start_slice_row.isHidden(), "nothing to start partway with no relief layer"
    window.apply(SetLayerParams(0, replace(window.document.layers[0].params, burn_as="relief", relief_slices=8)))
    assert not panel._start_slice_row.isHidden() and panel.start_slice.maximum() == 8

    panel._resume_slice(4)
    assert panel.start_slice.value() == 4 and panel.engrave_button.text() == "Engrave from slice 4"
    sent = []
    panel.engrave_requested.disconnect()
    panel.engrave_requested.connect(lambda _document, _name, start: sent.append(start))
    panel.engrave()
    assert sent == [4]

    panel._resume_slice(1)
    assert panel.engrave_button.text() == "Engrave", "a finished job starts the next at the top"
    panel._resume_slice(4)
    window._set_document(Document(), None)
    assert panel.start_slice.value() == 1 and panel._start_slice_row.isHidden()


def test_a_greyscale_image_is_drawn_as_its_greys_and_on_a_relief_layer_as_its_depths(window):
    """Greys stay greys on a raster layer; on a relief layer they show in as many steps as there are slices."""
    from dataclasses import replace

    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0, mode="greyscale")
    window.document.layers[0].objects = [image]
    window.canvas.rebuild()

    def shades():
        shown = window.canvas._items[image.id].pixmap().toImage()
        return {shown.pixelColor(x, y).value() for x in range(shown.width()) for y in range(shown.height())}

    assert len(shades()) > 20, "not greys"
    params = replace(window.document.layers[0].params, burn_as="relief", relief_slices=4)
    window.apply(SetLayerParams(0, params))
    assert len(shades()) <= 5, "not in slice steps"

def test_an_image_drawn_as_dots_off_the_bed_is_still_marked(window):
    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0, transform=Transform.translate(-5, 50))
    window.document.layers[0].objects = [image]
    window.canvas.rebuild()
    marks = [item for item in window.canvas.scene().items() if item.toolTip().startswith("Outside the bed")]
    assert len(marks) == 1

def test_an_image_on_a_layer_that_does_not_burn_as_a_raster_is_drawn_as_it_is(window):
    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0)
    window.document.layers[0].objects = [image]
    window.canvas.set_raster_rule(lambda layer: False)
    item = window.canvas._items[image.id]
    assert (item.pixmap().width(), item.pixmap().height()) == (40, 40), "the original, not a dithered raster"


def test_brightness_in_the_properties_panel_is_one_undoable_edit(window):
    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0)
    window.document.layers[0].objects = [image]
    window.canvas.rebuild()
    window.canvas.set_selection([image.id])
    panel = window.properties
    assert panel._image_box.isVisibleTo(panel)
    panel.brightness.setValue(40)
    panel._apply_settled()
    assert window.document.object(image.id).brightness == 40
    window.undo()
    assert window.document.object(image.id).brightness == 0


def test_threshold_mode_from_the_properties_panel_redraws_the_dots(window):
    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0)
    window.document.layers[0].objects = [image]
    window.canvas.rebuild()
    window.canvas.set_selection([image.id])
    panel = window.properties
    assert not panel._image_form.isRowVisible(panel._threshold_row), "a threshold only matters in its mode"
    panel.mode.setCurrentIndex(panel.mode.findData("threshold"))
    panel.mode.activated.emit(panel.mode.currentIndex())
    assert window.document.object(image.id).mode == "threshold"
    assert panel._image_form.isRowVisible(panel._threshold_row)

    def dark_rows() -> int:
        """How many rows of the drawn image burn. The image is a top-to-bottom gradient, so a threshold
        cuts it into whole rows, where dithering would scatter dots through every row."""
        shown = window.canvas._items[image.id].pixmap().toImage()
        rows = [{shown.pixelColor(x, y).value() for x in range(shown.width())} for y in range(shown.height())]
        assert all(len(row) == 1 for row in rows), "dithered, not thresholded"
        return sum(row == {0} for row in rows)

    at_middle = dark_rows()
    assert 0 < at_middle < window.canvas._items[image.id].pixmap().height()
    panel.threshold.setValue(10)
    panel._apply_settled()
    assert window.document.object(image.id).threshold == 10
    assert dark_rows() < at_middle, "the canvas did not redraw for the new threshold"
    window.undo()
    window.undo()
    assert window.document.object(image.id).mode == "dither"


def test_one_to_one_pixels_sizes_the_image_to_its_layer_resolution(window):
    image = ImageObject(data=_grey_png(), width_mm=10.0, height_mm=10.0, transform=Transform.translate(50.01, 50))
    window.document.layers[0].objects = [image]
    window.document.layers[0].params.dpi = 508.0
    window.canvas.rebuild()
    window.canvas.set_selection([image.id])
    window.properties.pixel_for_pixel.click()
    box = window.document.object(image.id).bounds()
    dot = 25.4 / 508.0
    assert (box.width, box.height) == pytest.approx((40 * dot, 40 * dot)), "40 source pixels, one dot each"
    assert box.x / dot == pytest.approx(round(box.x / dot))
    window.undo()
    assert window.document.object(image.id).bounds().width == pytest.approx(10.0)


def test_the_job_label_stays_readable_while_the_bar_is_busy(window):
    """A G-code job has no percentage, so the bar turns into a busy indicator, which most styles draw
    without text; the label must not live in it."""
    from pyrograph.gui.device import UNKNOWN

    panel = window.device
    panel._show_progress("engraving relief, slice 3 of 8 — 0:12", UNKNOWN)
    assert panel.progress_text.isVisibleTo(panel) and panel.progress.isVisibleTo(panel)
    assert panel.progress_text.text() == "engraving relief, slice 3 of 8 — 0:12"
    assert panel.progress.maximum() == 0, "busy"
    panel._show_progress("uploading", 40)
    assert panel.progress_text.text() == "uploading" and panel.progress.value() == 40
    panel._show_progress("", 0)
    assert not panel.progress_text.isVisibleTo(panel) and not panel.progress.isVisibleTo(panel)


def test_a_layer_asking_for_a_missing_laser_refuses_the_whole_job_up_front(app, png_bytes):
    """An LP5 document with an infrared layer, on an LP2: nothing burns, not even the layers above it."""
    from pyrograph.devices import LaserPeckerDevice
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice.mock()  # an LP2
    failures: list[str] = []
    worker.failed.connect(failures.append)
    document = Document(
        layers=[
            Layer(name="blue", objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)]),
            Layer(
                name="Metal",
                params=LaserParams(laser_nm=1064, power=100),
                objects=[ImageObject(data=png_bytes, width_mm=5.0, height_mm=5.0)],
            ),
        ]
    )
    worker.engrave(document, "test")
    assert worker.device.driver.transport.uploads == []
    assert failures == [
        "Not engraving: layer 'Metal' asks for the 1064 nm laser, and the LaserPecker 2 has 450 nm; pick one "
        "of its lasers for that layer"
    ]
