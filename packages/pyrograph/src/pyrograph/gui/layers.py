"""The layer panel — the layer stack and the laser parameters of the selected layer.

Parameters sit on the layer, not on the object (see :mod:`pyrograph.document.layer`), so this one panel is
where a document is told how it burns. Every edit goes through the undo stack; the panel itself never
writes to the document.

Edits are applied on ``editingFinished`` rather than on every keystroke, so typing "60" into a spin box
leaves one undo step behind instead of two.
"""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..devices import DeviceProfile, LaserOption
from ..document import Document, SetLayerParams, SetLayerVisible, UndoStack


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

        self.power = QSpinBox(minimum=1, maximum=100, suffix=" %")
        self.depth = QSpinBox(minimum=1, maximum=100)
        self.passes = QSpinBox(minimum=1, maximum=99)
        self.speed = QSpinBox(minimum=0, maximum=1000, suffix=" mm/s")
        self.speed.setSpecialValueText("device default")
        self.dpi = QDoubleSpinBox(minimum=1.0, maximum=4000.0, decimals=0, suffix=" dpi")
        self.line_width = QDoubleSpinBox(minimum=0.01, maximum=10.0, decimals=2, singleStep=0.05, suffix=" mm")
        self.hatch = QDoubleSpinBox(minimum=0.0, maximum=10.0, decimals=2, singleStep=0.05, suffix=" mm")
        self.hatch.setSpecialValueText("outline only")
        self.hatch.setToolTip(
            "How far apart the lines are that fill a solid area on a machine that cannot raster"
        )
        self.hatch_angle = QDoubleSpinBox(minimum=-90.0, maximum=90.0, decimals=0, suffix="°")
        self.hatch_angle.setToolTip("Which way those lines run; zero is horizontal")
        self.laser = QComboBox()
        self.laser.setToolTip("Which laser burns this layer")
        self.laser.currentIndexChanged.connect(self._laser_changed)
        self.frequency = QSpinBox(minimum=1, maximum=1000, suffix=" kHz")
        self.frequency.setToolTip("Pulse frequency of the laser")
        self.frequency.editingFinished.connect(self._apply_params)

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
        for field in self._fields:
            field.editingFinished.connect(self._apply_params)

        form = QFormLayout()
        self._form = form
        form.addRow("Laser", self.laser)
        form.addRow("Frequency", self.frequency)
        form.addRow("Power", self.power)
        form.addRow("Depth", self.depth)
        form.addRow("Passes", self.passes)
        form.addRow("Speed", self.speed)
        form.addRow("Resolution", resolution)
        form.addRow("Line width", self.line_width)
        form.addRow("Fill spacing", self.hatch)
        form.addRow("Fill angle", self.hatch_angle)
        box = QGroupBox("Laser parameters")
        box.setLayout(form)

        layout = QVBoxLayout(self)
        layout.addWidget(self._list)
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
        self._loading = True
        self._list.clear()
        for layer in self._document.layers:
            item = QListWidgetItem(f"{layer.name} ({len(layer.objects)})")
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if layer.visible else Qt.CheckState.Unchecked)
            self._list.addItem(item)
        self._loading = False
        self._list.setCurrentRow(min(max(row, 0), self._list.count() - 1))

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
        for field in (*self._fields, self.laser, self.frequency):
            field.setEnabled(on)
        for button, _dpi in self._presets:
            button.setEnabled(on)

    def _show_params(self, row: int) -> None:
        self._enable(row >= 0)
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
        index = self.laser.findData(params.laser_nm)
        if index >= 0:
            self.laser.setCurrentIndex(index)
        self._update_laser_rows()
        self.frequency.setValue(params.frequency_khz)
        self._mark_preset(params.dpi)
        self._loading = False

    def _apply_params(self) -> None:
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
