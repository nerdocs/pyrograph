"""The layer panel — the layer stack and the laser parameters of the selected layer.

Parameters sit on the layer, not on the object (see :mod:`pyrograph.document.layer`), so this one panel is
where a document is told how it burns. Every edit goes through the undo stack; the panel itself never
writes to the document.

A changed field applies itself once it has been still for a moment (:data:`SETTLE_MS`), so the arrow
buttons work without pressing Enter, and typing "60" or clicking an arrow five times still leaves one undo
step behind. Enter or leaving the field applies it at once.

The layer list is also the job: engraving burns every visible layer in order, top of the list first, each
as its own run on the machine. Reordering the list reorders the job.

Each layer opens to show its objects, in the document's own order: the first is at the bottom of the
stack, drawn under the others, like the first layer. That is the order a subtraction reads too (see
:mod:`pyrograph.document.boolean`): the object highest in the list is the one cut. Selecting objects here
selects them on the canvas and the other way round. They can be moved up and down the list, or dragged
into another layer, which changes how they burn.
"""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QSpinBox,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..devices import DeviceProfile, LaserOption
from ..job import is_relief, wants_raster
from ..document import (
    AddLayer,
    CommandGroup,
    Document,
    DocumentObject,
    ImageObject,
    Layer,
    MoveLayer,
    MoveObject,
    RemoveLayer,
    RemoveObject,
    SetLayerFields,
    SetLayerParams,
    SetLayerVisible,
    SetObjectFields,
    TextObject,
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


ROLE = Qt.ItemDataRole.UserRole
"""Where an item keeps what it stands for: a layer's index, or an object's id."""

LABEL_CHARS = 24


def object_label(obj: DocumentObject) -> str:
    """How an object is listed: its name, or for a text without one, the text itself."""
    if obj.name:
        label = obj.name
    elif isinstance(obj, TextObject):
        text = " ".join(obj.text.split())
        label = f"“{text[:LABEL_CHARS]}{'…' if len(text) > LABEL_CHARS else ''}”"
    elif isinstance(obj, ImageObject):
        label = "Image"
    else:
        label = "Path"
    return f"{label} (locked)" if obj.locked else label


def _reordered(order: list, chosen: set, step: int) -> list:
    """``order`` with every chosen entry moved one place (``step`` -1: towards the front of the list),
    hopping over the entries that are not chosen. Chosen entries already at the end stay put, and so do
    the ones queued up behind them."""
    order = list(order)
    indices = range(1, len(order)) if step < 0 else range(len(order) - 2, -1, -1)
    for i in indices:
        j = i + step
        if order[i] in chosen and order[j] not in chosen:
            order[i], order[j] = order[j], order[i]
    return order


def _layer_moves(current: list, wanted: list) -> list[MoveLayer]:
    """The :class:`MoveLayer` steps that turn the order ``current`` into ``wanted``."""
    moves, order = [], list(current)
    for i, entry in enumerate(wanted):
        j = order.index(entry)
        if j != i:
            moves.append(MoveLayer(j, i))
            order.insert(i, order.pop(j))
    return moves


class LayerTree(QTreeWidget):
    """The layer list, each layer with its objects under it.

    Drag and drop is the panel's to carry out, as commands: a drop only reports where it landed. Qt never
    moves an item itself, so the tree can only ever show what the document holds.
    """

    dropped = Signal(object, object)
    """Something was dropped here: the item it landed on (``None`` for empty space), and where on it."""

    def __init__(self) -> None:
        super().__init__()
        self.setHeaderHidden(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def dropEvent(self, event) -> None:
        target = self.itemAt(event.position().toPoint())
        position = self.dropIndicatorPosition()
        # Ignored as far as Qt is concerned, so it removes nothing from where the drag began.
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        # Later, not now: the panel rebuilds the tree after the move, which must not happen while Qt is
        # still in the middle of the drop.
        QTimer.singleShot(0, lambda: self.dropped.emit(target, position))


class LayerPanel(QWidget):
    """Layer list with visibility checkboxes, plus the parameter form for the selected layer."""

    changed = Signal()
    """A layer was edited — the document needs redrawing and the window needs marking dirty."""

    current_changed = Signal(int)
    """Another layer was selected. New objects go into it."""

    objects_selected = Signal(list)
    """Objects were selected in the list: the canvas should select the same."""

    def __init__(self) -> None:
        super().__init__()
        self._document: Document | None = None
        self._undo: UndoStack | None = None
        self._loading = False
        self._syncing = False
        """Set while the tree is being changed from here, so its signals are not taken for the user's."""
        self._row = -1
        self._selected: list[str] = []
        """The ids of the objects selected, as last told by the canvas or picked here."""
        self._expanded: set[int] = set()
        """The layers shown open, by identity: the same layer keeps it after moving or undo."""

        self.tree = LayerTree()
        self.tree.currentItemChanged.connect(self._current_item_changed)
        self.tree.itemSelectionChanged.connect(self._tree_selection_changed)
        self.tree.itemChanged.connect(self._toggle_visible)
        self.tree.itemDoubleClicked.connect(self._double_clicked)
        self.tree.itemExpanded.connect(lambda item: self._remember_expanded(item, True))
        self.tree.itemCollapsed.connect(lambda item: self._remember_expanded(item, False))
        self.tree.dropped.connect(self.drop)
        self.tree.setToolTip(
            "Layers burn from the top of the list down. Open one to see its objects, listed bottom of the "
            "stack first: in a subtraction, the highest one selected is the one cut.\n\n"
            "Drag objects to reorder them or move them to another layer. Double-click to rename."
        )

        def button(text: str, tip: str, slot) -> QToolButton:
            widget = QToolButton(text=text, autoRaise=True)
            widget.setToolTip(tip)
            widget.clicked.connect(lambda _checked=False: slot())
            return widget

        self.add_button = button("+", "Add a layer below the selected one", self.add_layer)
        self.remove_button = button("−", "Delete the selected layer and everything on it", self.remove)
        self.up_button = button("▲", "Burn this layer earlier", lambda: self.move_up_or_down(-1))
        self.down_button = button("▼", "Burn this layer later", lambda: self.move_up_or_down(1))
        self.rename_button = button("Rename", "Rename the selected layer", self.rename)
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
        self.relief_slices = QSpinBox(minimum=1, maximum=999)
        self.relief_slices.setToolTip(
            "How many slices, so how many times black is cut. The slices' thresholds are spread evenly from "
            "white to black, as in LightBurn: white is never cut, mid grey about half the time. An image "
            "posterised to slices + 1 levels gets one level per slice. Slices past the darkest grey in the "
            "image are left out."
        )
        self.slice_height = QDoubleSpinBox(minimum=0.0, maximum=1.0, decimals=2, singleStep=0.01, suffix=" mm")
        self.slice_height.setSpecialValueText("head stays")
        self.slice_height.setToolTip(
            "How far the head moves down after each slice, in whole 0.01 mm, the lift's smallest step. At 0 "
            "it stays where it is and the depth comes from the slices alone; passes are then allowed."
        )
        self.slice_angle_step = QDoubleSpinBox(minimum=0.0, maximum=180.0, decimals=0, suffix="°")
        self.slice_angle_step.setToolTip(
            "How far the scan direction turns from one slice to the next, so their lines cross instead of "
            "digging grooves. Design Space turns 45°."
        )
        self.mode = QLabel()
        self.mode.setWordWrap(True)
        self.burn_as = QComboBox()
        self.burn_as.addItem("Auto", "auto")
        self.burn_as.addItem("Raster", "raster")
        self.burn_as.addItem("Relief", "relief")
        self.burn_as.setToolTip(
            "Auto: outlines traced and fills hatched where the machine can; a layer holding an image is a "
            "raster.\n"
            "Raster: burnt as a bitmap, darkening pixels, shapes and text too.\n"
            "Relief: a deep engraving, cut in slices with the head stepping down between them; the darker, "
            "the deeper. A greyscale image is a depth map; anything else black is cut to full depth."
        )
        self.burn_as.activated.connect(lambda _index: self._apply_params())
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
            self.relief_slices,
            self.slice_height,
            self.slice_angle_step,
        )
        self._settle = QTimer(self, singleShot=True, interval=SETTLE_MS)
        self._settle.timeout.connect(self._apply_params)
        for field in (*self._fields, self.frequency):
            field.editingFinished.connect(self._apply_params)
            field.valueChanged.connect(self._field_changed)

        form = QFormLayout()
        self._form = form
        form.addRow("Burn as", self.burn_as)
        form.addRow("", self.mode)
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
        form.addRow("Slices", self.relief_slices)
        form.addRow("Slice height", self.slice_height)
        form.addRow("Angle step", self.slice_angle_step)
        box = QGroupBox("Laser parameters")
        box.setLayout(form)

        layout = QVBoxLayout(self)
        layout.addWidget(order)
        layout.addWidget(self.tree)
        layout.addLayout(buttons)
        layout.addWidget(box)
        self._enable(False)
        self._update_laser_rows()

    def set_document(self, document: Document, undo: UndoStack) -> None:
        self._document = document
        self._undo = undo
        self.reload()

    def reload(self) -> None:
        """Rebuild the tree from the document — after loading, importing, undo or redo.

        What was open stays open, and the selected layer and objects stay selected, as long as they are
        still there.
        """
        if self._document is None:
            return
        row = self.current_index
        current = self.tree.currentItem()
        current_id = current.data(0, ROLE) if current is not None and current.parent() is not None else None
        self._syncing = True
        try:
            self.tree.clear()
            alive = set()
            for index, layer in enumerate(self._document.layers):
                alive.add(id(layer))
                self.tree.addTopLevelItem(self._layer_item(index, layer))
            self._expanded &= alive
            for index, layer in enumerate(self._document.layers):
                if id(layer) in self._expanded:
                    self.tree.topLevelItem(index).setExpanded(True)
            row = min(max(row, 0), self.tree.topLevelItemCount() - 1)
            item = self._object_item(current_id) if current_id else None
            if item is None and row >= 0:
                item = self.tree.topLevelItem(row)
            if item is not None:
                self.tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            self._select_objects(self._selected)
            if not self._selected and item is not None and item.parent() is None:
                item.setSelected(True)
        finally:
            self._syncing = False
        self._row = row
        self._show_params(row)
        self.current_changed.emit(row)

    def _layer_item(self, index: int, layer: Layer) -> QTreeWidgetItem:
        kind = "relief" if is_relief(layer) else "raster" if self.is_raster(layer) else "vector"
        item = QTreeWidgetItem([f"{layer.name} ({len(layer.objects)}) · {kind}"])
        item.setIcon(0, _swatch(layer.colour))
        item.setData(0, ROLE, index)
        flags = Qt.ItemFlag
        item.setFlags(
            flags.ItemIsEnabled
            | flags.ItemIsSelectable
            | flags.ItemIsUserCheckable
            | flags.ItemIsDragEnabled
            | flags.ItemIsDropEnabled
        )
        item.setCheckState(0, Qt.CheckState.Checked if layer.visible else Qt.CheckState.Unchecked)
        greyed = self.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        for obj in layer.objects:
            child = QTreeWidgetItem([object_label(obj)])
            child.setData(0, ROLE, obj.id)
            # What the canvas cannot select, the list cannot either: an object on a hidden layer, or a
            # locked one. Selecting it here would select nothing there.
            if layer.visible and not obj.locked:
                child.setFlags(flags.ItemIsEnabled | flags.ItemIsSelectable | flags.ItemIsDragEnabled)
            else:
                child.setFlags(flags.ItemIsEnabled)
                child.setForeground(0, greyed)
            item.addChild(child)
        return item

    def _object_item(self, object_id: str) -> QTreeWidgetItem | None:
        for row in range(self.tree.topLevelItemCount()):
            layer = self.tree.topLevelItem(row)
            for i in range(layer.childCount()):
                if layer.child(i).data(0, ROLE) == object_id:
                    return layer.child(i)
        return None

    def _remember_expanded(self, item: QTreeWidgetItem, expanded: bool) -> None:
        if self._syncing or item.parent() is not None or self._document is None:
            return
        layer = self._document.layers[self.tree.indexOfTopLevelItem(item)]
        if expanded:
            self._expanded.add(id(layer))
        else:
            self._expanded.discard(id(layer))

    def expand_layer(self, index: int, expanded: bool = True) -> None:
        self.tree.topLevelItem(index).setExpanded(expanded)

    # ------------------------------------------------------------------ selection

    def select_layer(self, index: int) -> None:
        """Make ``index`` the current layer, the one whose settings are shown and that new objects go
        into. Selected objects stay selected."""
        item = self.tree.topLevelItem(index)
        if item is not None:
            self.tree.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)

    def _current_item_changed(self, current: QTreeWidgetItem | None, _previous) -> None:
        if current is None:
            row = -1
        else:
            layer = current.parent() or current
            row = self.tree.indexOfTopLevelItem(layer)
        if row != self._row and not self._syncing:
            self._row = row
            self._show_params(row)
            self.current_changed.emit(row)
        self._update_buttons()

    def _tree_selection_changed(self) -> None:
        if self._syncing:
            return
        self._selected = self.selected_objects()
        self.objects_selected.emit(list(self._selected))
        self._update_buttons()

    def selected_objects(self) -> list[str]:
        """The ids of the objects selected in the tree, in document order."""
        return [item.data(0, ROLE) for item in self._items_in_order() if item.parent() is not None]

    def _items_in_order(self) -> list[QTreeWidgetItem]:
        """The selected items, top of the tree first (Qt hands them over in the order they were clicked)."""
        chosen = set(map(id, self.tree.selectedItems()))
        found = []
        for row in range(self.tree.topLevelItemCount()):
            layer = self.tree.topLevelItem(row)
            if id(layer) in chosen:
                found.append(layer)
            found += [layer.child(i) for i in range(layer.childCount()) if id(layer.child(i)) in chosen]
        return found

    def show_selection(self, ids: list[str]) -> None:
        """Select these objects in the tree, as the canvas has. Layers keep their open or closed state."""
        self._selected = list(ids)
        self._syncing = True
        try:
            self._select_objects(ids)
        finally:
            self._syncing = False
        self._update_buttons()

    def _select_objects(self, ids: list[str]) -> None:
        wanted = set(ids)
        for row in range(self.tree.topLevelItemCount()):
            layer = self.tree.topLevelItem(row)
            if wanted:
                layer.setSelected(False)
            for i in range(layer.childCount()):
                child = layer.child(i)
                child.setSelected(child.data(0, ROLE) in wanted)

    # ------------------------------------------------------------------ the layer stack

    def _update_buttons(self) -> None:
        """The buttons work on the selected objects when there are any, on the current layer otherwise."""
        row, count = self.current_index, self.tree.topLevelItemCount()
        objects = self.selected_objects() if self._document is not None else []
        self.add_button.setEnabled(self._document is not None)
        self.colour_button.setEnabled(row >= 0)
        if objects:
            self.remove_button.setEnabled(True)
            self.up_button.setEnabled(bool(self._object_moves(objects, -1)))
            self.down_button.setEnabled(bool(self._object_moves(objects, 1)))
            self.rename_button.setEnabled(len(objects) == 1)
            self.remove_button.setToolTip("Delete the selected objects")
            self.up_button.setToolTip("Move the selected objects up the list: further back in the stack")
            self.down_button.setToolTip("Move the selected objects down the list: further forward in the stack")
            self.rename_button.setToolTip("Rename the selected object")
        else:
            self.remove_button.setEnabled(row >= 0 and count > 1)
            self.up_button.setEnabled(row > 0)
            self.down_button.setEnabled(0 <= row < count - 1)
            self.rename_button.setEnabled(row >= 0)
            self.remove_button.setToolTip("Delete the selected layer and everything on it")
            self.up_button.setToolTip("Burn this layer earlier")
            self.down_button.setToolTip("Burn this layer later")
            self.rename_button.setToolTip("Rename the selected layer")

    def _execute(self, command, select: int | None = None) -> None:
        self._undo.execute(command)
        self.changed.emit()  # the window redraws and reloads this list
        if select is not None:
            self.reload()  # harmless if the window already did; needed when nobody listens
            self.select_layer(select)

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
        layer = self._document.new_layer(self._new_name(), like=row)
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

    def move_up_or_down(self, step: int) -> None:
        """What the arrow buttons do: move the selected objects if there are any, else the layer."""
        if self.selected_objects():
            self.move_objects(step)
        else:
            self.move_layer(step)

    def _object_moves(self, ids: list[str], step: int) -> list[MoveObject]:
        """The moves that shift the objects ``ids`` one place up (``step`` -1) or down their layers."""
        moves = []
        chosen = set(ids)
        for index, layer in enumerate(self._document.layers):
            order = [obj.id for obj in layer.objects]
            if not chosen & set(order):
                continue
            wanted = _reordered(order, chosen, step)
            for i, object_id in enumerate(wanted):
                if order[i] != object_id:
                    moves.append(MoveObject(object_id, index, i))
                    order.insert(i, order.pop(order.index(object_id)))
        return moves

    def move_objects(self, step: int) -> None:
        """Move the selected objects one place up (``step`` -1) or down their layers' lists, together."""
        if self._document is None:
            return
        moves = self._object_moves(self.selected_objects(), step)
        if moves:
            self._execute(CommandGroup(moves))

    def drop(self, target: QTreeWidgetItem | None, position) -> None:
        """Carry out a drag that ended on ``target``, above, on or below it as ``position`` says.

        Layers dropped go before or after the layer they land on. Objects go before or after the object
        they land on; dropped on a layer, they go to the top of its list, and dropped on empty space, to
        the end of the last layer.
        """
        if self._document is None:
            return
        Position = QAbstractItemView.DropIndicatorPosition
        items = self._items_in_order()
        layer_items = [item for item in items if item.parent() is None]
        object_items = [item for item in items if item.parent() is not None]
        if not items or (layer_items and object_items):
            return
        layers = self._document.layers
        if target is not None and target.parent() is not None:
            target_layer = self.tree.indexOfTopLevelItem(target.parent())
            target_row = target.parent().indexOfChild(target)
        elif target is not None:
            target_layer, target_row = self.tree.indexOfTopLevelItem(target), None
        else:
            target_layer, target_row = len(layers) - 1, None

        if layer_items:
            moving = [layers[self.tree.indexOfTopLevelItem(item)] for item in layer_items]
            if target is None:
                at = len(layers)
            elif target_row is None and position == Position.AboveItem:
                at = target_layer
            else:
                at = target_layer + 1
            rest = [layer for layer in layers if all(layer is not m for m in moving)]
            before = sum(1 for layer in layers[:at] if all(layer is not m for m in moving))
            wanted = rest[:before] + moving + rest[before:]
            moves = _layer_moves(list(layers), wanted)
            current = self._current_layer()
            if moves:
                select = next(i for i, layer in enumerate(wanted) if layer is current)
                self._execute(CommandGroup(moves), select=select)
            return

        ids = [item.data(0, ROLE) for item in object_items]
        if target is None:
            at = len(layers[target_layer].objects)
        elif target_row is not None:
            at = target_row + (1 if position == Position.BelowItem else 0)
        elif position == Position.AboveItem and target_layer > 0:
            # Above a layer's row is the end of the layer before it.
            target_layer -= 1
            at = len(layers[target_layer].objects)
        else:
            at = 0
        objects = layers[target_layer].objects
        rest = [obj.id for obj in objects if obj.id not in ids]
        before = sum(1 for obj in objects[:at] if obj.id not in ids)
        if rest[:before] + ids + rest[before:] == [obj.id for obj in objects]:
            return  # dropped where they already were
        # All of them to the end of the target layer first, in order, then each into its place: the
        # positions are then easy to work out, whichever layers they came from.
        moves = [MoveObject(object_id, target_layer) for object_id in ids]
        moves += [MoveObject(object_id, target_layer, before + n) for n, object_id in enumerate(ids)]
        self._execute(CommandGroup(moves), select=target_layer)

    def remove(self) -> None:
        """What the minus button does: delete the selected objects if there are any, else the layer."""
        ids = self.selected_objects()
        if ids:
            self._execute(CommandGroup([RemoveObject(i) for i in ids]))
        else:
            self.remove_layer()

    def rename(self) -> None:
        """What the rename button does: rename the selected object if there is one, else the layer."""
        ids = self.selected_objects()
        if len(ids) == 1:
            self.rename_object(ids[0])
        else:
            self.rename_layer()

    def _double_clicked(self, item: QTreeWidgetItem, _column: int) -> None:
        if item.parent() is None:
            self.rename_layer()
        else:
            self.rename_object(item.data(0, ROLE))

    def rename_object(self, object_id: str, name: str | None = None) -> None:
        """Name an object; without ``name``, ask for one. An empty name goes back to the default label."""
        if self._document is None:
            return
        obj = self._document.object(object_id)
        if name is None:
            name, ok = QInputDialog.getText(self, "Rename object", "Name", text=obj.name)
            if not ok:
                return
        name = name.strip()
        if name != obj.name:
            self._execute(SetObjectFields(object_id, {"name": name}))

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
        """Show the laser picker where there is a choice, or where the layer asks for a laser the machine
        doesn't have, so it can be switched; frequency only for a laser that takes one."""
        layer = self._current_layer()
        missing = (
            layer is not None and self.laser.count() > 0 and self.laser.findData(layer.params.laser_nm) < 0
        )
        if missing:
            self.laser.setPlaceholderText(f"{layer.params.laser_nm} nm — not on this machine")
        self._form.setRowVisible(self.laser, self.laser.count() > 1 or missing)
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
        """The current layer: the one selected, or the one holding the object selected."""
        item = self.tree.currentItem()
        if item is None:
            return -1
        return self.tree.indexOfTopLevelItem(item.parent() or item)

    def _enable(self, on: bool) -> None:
        for field in (*self._fields, self.laser, self.frequency, self.burn_as):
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
        self.relief_slices.setValue(params.relief_slices)
        self.slice_height.setValue(params.slice_height_mm)
        self.slice_angle_step.setValue(params.slice_angle_step)
        self.burn_as.setCurrentIndex(self.burn_as.findData(params.burn_as))
        self._update_mode_rows(self._document.layers[row])
        # −1 where the machine lacks the layer's laser: the picker then shows that, not another layer's pick.
        self.laser.setCurrentIndex(self.laser.findData(params.laser_nm))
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
        if is_relief(layer):
            if machine is not None and not machine.relief:
                return f"Relief: the {machine.name} cannot engrave in relief"
            params = layer.params
            if params.slice_height_mm <= 0:
                return (
                    f"Relief: up to {params.relief_slices} slices, the head staying where it is, one scan "
                    "line per dot at the resolution below"
                )
            deepest = params.relief_slices * params.slice_height_mm
            return (
                f"Relief: up to {params.relief_slices} slices of {params.slice_height_mm:g} mm, "
                f"{deepest:g} mm deep, one scan line per dot at the resolution below"
            )
        if machine is not None and not machine.paths:
            return f"Raster: vector engraving is not supported on the {machine.name} yet"
        if machine is not None and not machine.raster:
            return "Vector: outlines traced, fills hatched (this machine has no raster mode)"
        if layer.params.burn_as == "raster":
            return "Raster: set above"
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
                "dot by dot. A layer holding an image is a raster unless it is a relief."
            )
        relief = is_relief(layer)
        machine = self._machine
        choice = machine is None or (machine.paths and machine.raster) or machine.relief
        # Like the laser picker: shown where there is a choice, or where the layer asks for a relief this
        # machine can't cut, so it can be switched back.
        self._form.setRowVisible(self.burn_as, choice or relief)
        # A relief is scanned on the layer's pixel grid: the resolution is the distance between its lines.
        self._form.setRowVisible(self._resolution, raster or relief)
        self._form.setRowVisible(self.line_width, raster or relief)
        self._form.setRowVisible(self.hatch, not raster and not relief)
        self._form.setRowVisible(self.hatch_angle, not raster and not relief)
        for row in (self.relief_slices, self.slice_height, self.slice_angle_step):
            self._form.setRowVisible(row, relief)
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
            relief_slices=self.relief_slices.value(),
            slice_height_mm=self.slice_height.value(),
            slice_angle_step=self.slice_angle_step.value(),
            burn_as=self.burn_as.currentData(),
        )
        # Laser and frequency are only read where the machine offers them; otherwise the layer keeps
        # what it had, so connecting a one-laser machine does not quietly rewrite an LP5 document.
        # Nothing picked means the layer's laser isn't on this machine: it stays until one is chosen.
        if self._form.isRowVisible(self.laser) and self.laser.currentIndex() >= 0:
            params = replace(params, laser_nm=self.laser.currentData())
        if self._form.isRowVisible(self.frequency):
            params = replace(params, frequency_khz=self.frequency.value())
        if params == current:
            return  # focus left a spin box nobody touched
        self._undo.execute(SetLayerParams(self.current_index, params))
        self.changed.emit()

    def _toggle_visible(self, item: QTreeWidgetItem, _column: int = 0) -> None:
        if self._loading or self._syncing or self._undo is None or item.parent() is not None:
            return
        index = self.tree.indexOfTopLevelItem(item)
        visible = item.checkState(0) is Qt.CheckState.Checked
        if visible == self._document.layers[index].visible:
            return  # something else about the item changed
        self._undo.execute(SetLayerVisible(index, visible))
        self.changed.emit()
