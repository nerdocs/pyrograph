"""The layer panel — the layer stack and the laser parameters of the selected layer.

Parameters sit on the layer, not on the object (see :mod:`pyrograph.document.layer`), so this one panel is
where a document is told how it burns. Every edit goes through the undo stack; the panel itself never
writes to the document.

A changed field applies itself once it has been still for a moment (:data:`SETTLE_MS`), so the arrow
buttons work without pressing Enter, and typing "60" or clicking an arrow five times still leaves one undo
step behind. Enter or leaving the field applies it at once.

The layer list is also the job: engraving burns every visible layer in order, top of the list first, each
as its own run on the machine. Reordering the list reorders the job.
"""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..devices import DeviceProfile, LaserOption
from ..job import wants_raster
from ..document import (
    LAYER_COLOURS,
    AddLayer,
    Document,
    ImageObject,
    Layer,
    MoveLayer,
    RemoveLayer,
    SetLayerFields,
    SetLayerParams,
    SetLayerVisible,
    UndoStack,
)

SWATCH_PX = 12

SETTLE_MS = 500
"""How long a field has to stay unchanged before its value is applied."""


def _speed_text(mm_s: float) -> str:
    """A speed for a hint: whole mm/s down to 10, two significant figures below (depth 100 is 0.46 mm/s,
    which rounds to a misleading 0)."""
    return f"{mm_s:.0f} mm/s" if mm_s >= 10 else f"{mm_s:.2g} mm/s"


def _swatch(colour: str) -> QIcon:
    pixmap = QPixmap(SWATCH_PX, SWATCH_PX)
    pixmap.fill(QColor(colour))
    return QIcon(pixmap)


class LayerPanel(QWidget):
    """Layer list with visibility checkboxes, plus the parameter form for the selected layer."""

    changed = Signal()
    """A layer was edited — the document needs redrawing and the window needs marking dirty."""

    current_changed = Signal(int)
    """Another layer was selected. New objects go into it."""

    def __init__(self) -> None:
        super().__init__()
        self._document: Document | None = None
        self._undo: UndoStack | None = None
        self._loading = False

        self._list = QListWidget()
        self._list.currentRowChanged.connect(self._show_params)
        self._list.currentRowChanged.connect(self.current_changed)
        self._list.itemChanged.connect(self._toggle_visible)
        self._list.itemDoubleClicked.connect(lambda _item: self.rename_layer())
        self._list.setToolTip("Layers burn from the top of the list down. Double-click to rename.")

        def button(text: str, tip: str, slot) -> QToolButton:
            widget = QToolButton(text=text, autoRaise=True)
            widget.setToolTip(tip)
            widget.clicked.connect(lambda _checked=False: slot())
            return widget

        self.add_button = button("+", "Add a layer below the selected one", self.add_layer)
        self.remove_button = button("−", "Delete the selected layer and everything on it", self.remove_layer)
        self.up_button = button("▲", "Burn this layer earlier", lambda: self.move_layer(-1))
        self.down_button = button("▼", "Burn this layer later", lambda: self.move_layer(1))
        self.rename_button = button("Rename", "Rename the selected layer", self.rename_layer)
        self.colour_button = button("Colour", "The colour the layer is drawn in on the canvas", self.pick_colour)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(2)
        for widget in (
            self.add_button,
            self.remove_button,
            self.up_button,
            self.down_button,
            self.rename_button,
            self.colour_button,
        ):
            buttons.addWidget(widget)
        buttons.addStretch()
        order = QLabel("Burns top to bottom")
        order.setEnabled(False)  # a hint, drawn greyed out

        self.power = QSpinBox(minimum=1, maximum=100, suffix=" %")
        self.depth = QSpinBox(minimum=1, maximum=100)
        self.passes = QSpinBox(minimum=1, maximum=99)
        # Up to what the LP5's own depth curve reaches (about 9950 mm/s at depth 1).
        self.speed = QSpinBox(minimum=0, maximum=10000, singleStep=10, suffix=" mm/s")
        self.speed.setSpecialValueText("from depth")
        self.depth_hint = QLabel()
        self.depth_hint.setEnabled(False)  # a hint, drawn greyed out
        depth_row = QHBoxLayout()
        depth_row.setContentsMargins(0, 0, 0, 0)
        depth_row.addWidget(self.depth, 1)
        depth_row.addWidget(self.depth_hint)
        self._depth_row = QWidget()
        self._depth_row.setLayout(depth_row)
        self.speed.valueChanged.connect(lambda _value: self._update_speed_rows())
        self.depth.valueChanged.connect(lambda _value: self._update_speed_rows())
        self.dpi = QDoubleSpinBox(minimum=1.0, maximum=4000.0, decimals=0, suffix=" dpi")
        self.line_width = QDoubleSpinBox(minimum=0.01, maximum=10.0, decimals=2, singleStep=0.05, suffix=" mm")
        self.hatch = QDoubleSpinBox(minimum=0.0, maximum=10.0, decimals=2, singleStep=0.05, suffix=" mm")
        self.hatch.setSpecialValueText("outline only")
        self.hatch.setToolTip(
            "How far apart the lines are that fill a solid area on a machine that cannot raster"
        )
        self.hatch_angle = QDoubleSpinBox(minimum=-90.0, maximum=90.0, decimals=0, suffix="°")
        self.hatch_angle.setToolTip("Which way those lines run; zero is horizontal")
        self.mode = QLabel()
        self.mode.setWordWrap(True)
        self.force_raster = QCheckBox("Force raster")
        self.force_raster.setToolTip(
            "Burn this layer as a bitmap, darkening pixels, instead of tracing its outlines and hatching "
            "its fills. A layer holding an image is always raster."
        )
        self.force_raster.toggled.connect(lambda _on: self._apply_params())
        self.laser = QComboBox()
        self.laser.setToolTip("Which laser burns this layer")
        self.laser.currentIndexChanged.connect(self._laser_changed)
        self.frequency = QSpinBox(minimum=1, maximum=1000, suffix=" kHz")
        self.frequency.setToolTip("Pulse frequency of the laser")

        self._machine: DeviceProfile | None = None
        self._presets: list[tuple[QToolButton, float]] = []
        self._preset_row = QHBoxLayout()
        self._preset_row.setContentsMargins(0, 0, 0, 0)
        self._preset_row.setSpacing(2)
        resolution = QWidget()
        resolution_row = QVBoxLayout(resolution)
        resolution_row.setContentsMargins(0, 0, 0, 0)
        resolution_row.addWidget(self.dpi)
        resolution_row.addLayout(self._preset_row)
        self.dpi.valueChanged.connect(self._mark_preset)
        self._fields = (
            self.power,
            self.depth,
            self.passes,
            self.speed,
            self.dpi,
            self.line_width,
            self.hatch,
            self.hatch_angle,
        )
        self._settle = QTimer(self, singleShot=True, interval=SETTLE_MS)
        self._settle.timeout.connect(self._apply_params)
        for field in (*self._fields, self.frequency):
            field.editingFinished.connect(self._apply_params)
            field.valueChanged.connect(self._field_changed)

        form = QFormLayout()
        self._form = form
        form.addRow("Engraved as", self.mode)
        form.addRow("", self.force_raster)
        form.addRow("Laser", self.laser)
        form.addRow("Frequency", self.frequency)
        form.addRow("Power", self.power)
        # Speed first: it decides whether depth is used at all.
        form.addRow("Speed", self.speed)
        form.addRow("Depth", self._depth_row)
        form.addRow("Passes", self.passes)
        form.addRow("Resolution", resolution)
        self._resolution = resolution
        form.addRow("Line width", self.line_width)
        form.addRow("Fill spacing", self.hatch)
        form.addRow("Fill angle", self.hatch_angle)
        box = QGroupBox("Laser parameters")
        box.setLayout(form)

        layout = QVBoxLayout(self)
        layout.addWidget(order)
        layout.addWidget(self._list)
        layout.addLayout(buttons)
        layout.addWidget(box)
        self._enable(False)
        self._update_laser_rows()

    def set_document(self, document: Document, undo: UndoStack) -> None:
        self._document = document
        self._undo = undo
        self.reload()

    def reload(self) -> None:
        """Rebuild the list from the document — after loading, importing, undo or redo."""
        if self._document is None:
            return
        row = self._list.currentRow()
        # Silenced while rebuilding: clearing the list walks the current row across items that are about
        # to go, and announcing those rows would show the parameters of a layer that no longer exists.
        self._list.blockSignals(True)
        try:
            self._list.clear()
            for layer in self._document.layers:
                kind = "raster" if self.is_raster(layer) else "vector"
                item = QListWidgetItem(_swatch(layer.colour), f"{layer.name} ({len(layer.objects)}) · {kind}")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if layer.visible else Qt.CheckState.Unchecked)
                self._list.addItem(item)
            row = min(max(row, 0), self._list.count() - 1)
            self._list.setCurrentRow(row)
        finally:
            self._list.blockSignals(False)
        self._show_params(row)
        self.current_changed.emit(row)

    # ------------------------------------------------------------------ the layer stack

    def _update_buttons(self) -> None:
        row, count = self.current_index, self._list.count()
        self.add_button.setEnabled(self._document is not None)
        self.remove_button.setEnabled(row >= 0 and count > 1)
        self.up_button.setEnabled(row > 0)
        self.down_button.setEnabled(0 <= row < count - 1)
        self.rename_button.setEnabled(row >= 0)
        self.colour_button.setEnabled(row >= 0)

    def _execute(self, command, select: int | None = None) -> None:
        self._undo.execute(command)
        self.changed.emit()  # the window redraws and reloads this list
        if select is not None:
            self.reload()  # harmless if the window already did; needed when nobody listens
            self._list.setCurrentRow(select)

    def _new_name(self) -> str:
        taken = {layer.name for layer in self._document.layers}
        number = len(self._document.layers) + 1
        while f"Layer {number}" in taken:
            number += 1
        return f"Layer {number}"

    def add_layer(self) -> None:
        """A new, empty layer below the selected one, with the selected layer's settings.

        Copying the settings rather than starting from defaults is what a second layer is usually for: the
        same laser with one value changed.
        """
        if self._document is None:
            return
        row = self.current_index
        params = replace(self._document.layers[row].params) if row >= 0 else None
        used = {layer.colour for layer in self._document.layers}
        colour = next((c for c in LAYER_COLOURS if c not in used), LAYER_COLOURS[len(used) % len(LAYER_COLOURS)])
        layer = Layer(name=self._new_name(), colour=colour)
        if params is not None:
            layer.params = params
        index = row + 1 if row >= 0 else len(self._document.layers)
        self._execute(AddLayer(layer, index), select=index)

    def remove_layer(self, confirm: bool = True) -> None:
        """Delete the selected layer. One holding objects is asked about first, although undo brings it back."""
        row = self.current_index
        if self._document is None or row < 0 or len(self._document.layers) <= 1:
            return
        layer = self._document.layers[row]
        if confirm and layer.objects:
            answer = QMessageBox.question(
                self,
                "Delete layer",
                f"Delete {layer.name!r} and the {len(layer.objects)} object(s) on it?",
            )
            if answer is not QMessageBox.StandardButton.Yes:
                return
        self._execute(RemoveLayer(row), select=min(row, len(self._document.layers) - 2))

    def move_layer(self, step: int) -> None:
        """Move the selected layer ``step`` places down the list (negative: up), and keep it selected."""
        row = self.current_index
        target = row + step
        if self._document is None or row < 0 or not 0 <= target < len(self._document.layers):
            return
        self._execute(MoveLayer(row, target), select=target)

    def rename_layer(self, name: str | None = None) -> None:
        """Rename the selected layer; without ``name``, ask for one."""
        row = self.current_index
        if self._document is None or row < 0:
            return
        current = self._document.layers[row].name
        if name is None:
            name, ok = QInputDialog.getText(self, "Rename layer", "Name", text=current)
            if not ok:
                return
        name = name.strip()
        if name and name != current:
            self._execute(SetLayerFields(row, {"name": name}), select=row)

    def pick_colour(self, colour: str | None = None) -> None:
        """Change the colour the selected layer is drawn in; without ``colour``, ask for one."""
        row = self.current_index
        if self._document is None or row < 0:
            return
        current = self._document.layers[row].colour
        if colour is None:
            chosen = QColorDialog.getColor(QColor(current), self, "Layer colour")
            if not chosen.isValid():
                return
            colour = chosen.name()
        if colour != current:
            self._execute(SetLayerFields(row, {"colour": colour}), select=row)

    def set_machine(self, profile: DeviceProfile | None) -> None:
        """Offer what the connected machine can do: its lasers, and its named resolutions as presets.

        The resolution field stays free — a vector machine takes any value, and the job snaps to the
        nearest step a raster machine has. The presets are shortcuts to those steps.
        """
        self._machine = profile
        self._loading = True
        self.laser.clear()
        for option in profile.lasers if profile else ():
            self.laser.addItem(option.label, option.wavelength_nm)
        self._loading = False

        while self._preset_row.count():
            widget = self._preset_row.takeAt(0).widget()
            if widget is not None:
                widget.deleteLater()
        self._presets = []
        for name, dpi in profile.dpi_presets if profile else ():
            button = QToolButton(text=name, checkable=True, autoRaise=True)
            button.setToolTip(f"{dpi:g} dpi")
            button.clicked.connect(lambda _checked=False, value=dpi: self._pick_preset(value))
            self._preset_row.addWidget(button)
            self._presets.append((button, dpi))
        self._preset_row.addStretch()

        self._update_laser_rows()
        self._show_params(self.current_index)

    def _pick_preset(self, dpi: float) -> None:
        self.dpi.setValue(dpi)
        self._apply_params()

    def _mark_preset(self, value: float) -> None:
        """Light the preset the resolution field is on, so a typed 508 shows as "2K"."""
        for button, dpi in self._presets:
            button.setChecked(round(dpi) == round(value))

    def _selected_laser(self) -> LaserOption | None:
        if self._machine is None or self.laser.currentIndex() < 0:
            return None
        return self._machine.laser(self.laser.currentData())

    def _update_laser_rows(self) -> None:
        """Show the laser picker only where there is a choice, and frequency only for a laser that takes one."""
        self._form.setRowVisible(self.laser, self.laser.count() > 1)
        laser = self._selected_laser()
        takes_frequency = laser is not None and laser.frequency_khz is not None
        if takes_frequency:
            self.frequency.setRange(*laser.frequency_khz)
        self._form.setRowVisible(self.frequency, takes_frequency)

    def _laser_changed(self, _index: int) -> None:
        self._update_laser_rows()
        self._apply_params()

    @property
    def current_index(self) -> int:
        return self._list.currentRow()

    def _enable(self, on: bool) -> None:
        for field in (*self._fields, self.laser, self.frequency, self.force_raster):
            field.setEnabled(on)
        for button, _dpi in self._presets:
            button.setEnabled(on)

    def _show_params(self, row: int) -> None:
        self._enable(row >= 0)
        self._update_buttons()
        if self._document is None or row < 0:
            return
        params = self._document.layers[row].params
        self._loading = True
        self.power.setValue(params.power)
        self.depth.setValue(params.depth)
        self.passes.setValue(params.passes)
        self.speed.setValue(params.speed_mm_s)
        self.dpi.setValue(params.dpi)
        self.line_width.setValue(params.line_width_mm)
        self.hatch.setValue(params.hatch_mm)
        self.hatch_angle.setValue(params.hatch_angle)
        self.force_raster.setChecked(params.force_raster)
        self._update_mode_rows(self._document.layers[row])
        index = self.laser.findData(params.laser_nm)
        if index >= 0:
            self.laser.setCurrentIndex(index)
        self._update_laser_rows()
        self.frequency.setValue(params.frequency_khz)
        self._mark_preset(params.dpi)
        self._loading = False

    # ------------------------------------------------------------------ raster or vector

    def is_raster(self, layer) -> bool:
        """How ``layer`` will burn on the connected machine; without one, as on a machine that does both."""
        if self._machine is not None:
            return self._machine.runs_raster(layer)
        return wants_raster(layer)

    def _mode_text(self, layer) -> str:
        machine = self._machine
        if machine is not None and not machine.paths:
            return f"Raster: vector engraving is not supported on the {machine.name} yet"
        if machine is not None and not machine.raster:
            return "Vector: outlines traced, fills hatched (this machine has no raster mode)"
        if layer.params.force_raster:
            return "Raster: switched on below"
        if any(isinstance(obj, ImageObject) for obj in layer.objects):
            return "Raster: the layer holds an image"
        return "Vector: outlines traced, fills hatched"

    def _update_mode_rows(self, layer) -> None:
        """Say how the layer burns and why, and show only the settings that mode uses: resolution and line
        width for a bitmap, fill spacing and angle for traced outlines."""
        raster = self.is_raster(layer)
        self.mode.setText(self._mode_text(layer))
        if self._machine is not None and not self._machine.paths:
            self.mode.setToolTip(
                f"PyroGraph cannot send vector jobs to the {self._machine.name} yet: its vector formats "
                "are not decoded, so every layer is burnt as a bitmap. Shapes and text still engrave, "
                "rasterised at the layer's resolution."
            )
        else:
            self.mode.setToolTip(
                "Vector: outlines are traced and fills hatched. Raster: the layer is burnt as a bitmap, "
                "dot by dot. A layer holding an image is always raster."
            )
        both = self._machine is None or (self._machine.paths and self._machine.raster)
        self._form.setRowVisible(self.force_raster, both)
        self._form.setRowVisible(self._resolution, raster)
        self._form.setRowVisible(self.line_width, raster)
        self._form.setRowVisible(self.hatch, not raster)
        self._form.setRowVisible(self.hatch_angle, not raster)
        self._update_speed_rows()

    def _current_layer(self):
        if self._document is None or not 0 <= self.current_index < len(self._document.layers):
            return None
        return self._document.layers[self.current_index]

    def _update_speed_rows(self) -> None:
        """Show which of speed and depth will be used, and what depth means on this layer.

        A vector job runs at the speed when one is set, and at the speed the machine's own curve gives
        for the depth when it is not, the way Design Space drives it. A bitmap is burnt dot by dot: depth
        is how long each dot burns, and on an LP5 the speed is not read at all, so it is not offered.
        """
        layer = self._current_layer()
        if layer is None:
            return
        raster = self.is_raster(layer)
        machine = self._machine
        speed_counts = not raster or machine is None or machine.raster_speed
        self._form.setRowVisible(self.speed, speed_counts)
        low, high = self.depth.minimum(), self.depth.maximum()
        depth_range = f"Range {low}–{high}."
        speed_range = f"Range 0–{self.speed.maximum():,} mm/s".replace(",", " ")
        if raster:
            self.depth.setVisible(True)
            self.depth.setEnabled(True)
            self.depth_hint.setText("")
            dwell = machine.dot_dwell_us if machine is not None else 0.0
            per_dot = (
                f" Each dot dwells depth × {dwell:g} µs on this machine: {low * dwell:g} µs to "
                f"{high * dwell / 1000:g} ms."
                if dwell
                else ""
            )
            self.depth.setToolTip(
                "How long the laser burns each dot of the bitmap: deeper is darker.\n\n"
                f"{depth_range}{per_dot}"
            )
            self.speed.setToolTip(
                f"How fast the laser moves while burning, where the machine uses it.\n\n{speed_range}."
            )
            return
        from_depth = self.speed.value() == 0
        # With a speed set, depth is not used. Its old value stays in the layer, ready for when the speed
        # goes back to "from depth", but showing it greyed out reads as if it still counted.
        self.depth.setVisible(from_depth)
        self.depth.setEnabled(from_depth)
        curve = machine.depth_speeds if machine is not None else ()
        if not from_depth:
            self.depth_hint.setText("not used: the speed is set")
        elif curve:
            self.depth_hint.setText(f"≈ {_speed_text(curve[self.depth.value() - 1])}")
        else:
            self.depth_hint.setText("")
        self.speed.setToolTip(
            "How fast the laser moves while burning. Set it to 0 (shown as \"from depth\") to have the "
            "machine pick the speed from the depth below with its own curve, as Design Space does; any "
            f"other value is used as it is.\n\n{speed_range}, 0 meaning \"from depth\"."
        )
        if curve:
            depth_range += (
                f" On this machine that is {_speed_text(curve[low - 1])} at {low} down to "
                f"{_speed_text(curve[high - 1])} at {high}."
            )
        self.depth.setToolTip(
            "Used only while the speed is \"from depth\": the machine turns it into a speed with its own "
            f"curve, as Design Space does. Deeper is slower.\n\n{depth_range}"
            if from_depth
            else "Not used: the speed above is set. Set the speed to \"from depth\" to use the machine's "
            f"depth curve instead, as Design Space does.\n\n{depth_range}"
        )

    def _field_changed(self, _value) -> None:
        if not self._loading:
            self._settle.start()  # restarts: applied once the field has been still for a moment

    def _apply_params(self) -> None:
        self._settle.stop()
        if self._loading or self._document is None or self.current_index < 0:
            return
        current = self._document.layers[self.current_index].params
        params = replace(
            current,
            power=self.power.value(),
            depth=self.depth.value(),
            passes=self.passes.value(),
            speed_mm_s=self.speed.value(),
            dpi=self.dpi.value(),
            line_width_mm=self.line_width.value(),
            hatch_mm=self.hatch.value(),
            hatch_angle=self.hatch_angle.value(),
            force_raster=self.force_raster.isChecked(),
        )
        # Laser and frequency are only read where the machine offers them; otherwise the layer keeps
        # what it had, so connecting a one-laser machine does not quietly rewrite an LP5 document.
        if self._form.isRowVisible(self.laser):
            params = replace(params, laser_nm=self.laser.currentData())
        if self._form.isRowVisible(self.frequency):
            params = replace(params, frequency_khz=self.frequency.value())
        if params == current:
            return  # focus left a spin box nobody touched
        self._undo.execute(SetLayerParams(self.current_index, params))
        self.changed.emit()

    def _toggle_visible(self, item: QListWidgetItem) -> None:
        if self._loading or self._undo is None:
            return
        visible = item.checkState() is Qt.CheckState.Checked
        self._undo.execute(SetLayerVisible(self._list.row(item), visible))
        self.changed.emit()
