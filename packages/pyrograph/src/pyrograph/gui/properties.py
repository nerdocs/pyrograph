"""The properties panel — exact numbers for what is selected.

Dragging gets a shape roughly right; a test square has to be 5 mm, not 4.97. This panel shows the
selection's position and size in millimetres and takes typed values, plus the object's own settings: which
layer it sits on, whether it is filled, how wide its outline burns, and for text the content, font, style,
height and letter spacing.

Like the canvas it never writes to the document. Every edit becomes a command and leaves through
:attr:`PropertiesPanel.edit_requested`, so the window applies it in its one place and undo sees it. A field
only sends an edit once it has actually been changed: focus leaving an untouched box with a multiple
selection must not write the first object's value into all the others.

A changed field applies itself shortly after the last change (:data:`SETTLE_MS`), so the arrow buttons work
without pressing Enter, and a run of clicks or keystrokes still makes one undo step. Enter or leaving the
field applies it at once.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFontComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..document import (
    CommandGroup,
    Document,
    ImageObject,
    MoveObject,
    Rect,
    SetObjectFields,
    TextObject,
    Transform,
    TransformObject,
    font_weights,
    pixel_for_pixel,
)
from . import fonts

SETTLE_MS = 500
"""How long a field has to stay unchanged before its value is applied."""

MIN_SIZE_MM = 0.01
"""The smallest width or height a field accepts. Zero would collapse the shape for good: no scale gets it back."""


def _spin(minimum: float, maximum: float, suffix: str = " mm", decimals: int = 2, step: float = 1.0):
    return QDoubleSpinBox(minimum=minimum, maximum=maximum, decimals=decimals, singleStep=step, suffix=suffix)


class PropertiesPanel(QWidget):
    """Position, size and settings of the selection, editable as numbers."""

    edit_requested = Signal(object)
    """A command the window should apply."""

    def __init__(self) -> None:
        super().__init__()
        self._document: Document | None = None
        self._ids: list[str] = []
        self._loading = False
        self._touched: set[QWidget] = set()
        self._settle = QTimer(self, singleShot=True, interval=SETTLE_MS)
        self._settle.timeout.connect(self._apply_settled)

        self.summary = QLabel("Nothing selected")
        self.layer = QComboBox()
        self.layer.setToolTip("The layer decides how the object burns. Pick another to move it there.")
        self.layer.activated.connect(self._apply_layer)

        self.x = _spin(-1000.0, 1000.0)
        self.y = _spin(-1000.0, 1000.0)
        self.width = _spin(MIN_SIZE_MM, 1000.0)
        self.height = _spin(MIN_SIZE_MM, 1000.0)
        for box in (self.width, self.height):
            box.setToolTip("Of the geometry, not counting the width of the outline")
        self.lock_proportions = QCheckBox("Lock proportions", checked=True)
        self.lock_proportions.setToolTip(
            "Change width and height together, here and with the handles on the canvas. "
            "Hold Shift while dragging a handle to do the opposite."
        )

        self.fill = QCheckBox("Fill the area")
        self.fill.setToolTip(
            "Burn the enclosed area, not just the outline. A raster layer darkens it; a vector layer hatches it."
        )
        self.fill.clicked.connect(self._apply_fill)
        self.outline = _spin(0.0, 10.0, decimals=2, step=0.05)
        self.outline.setSpecialValueText("auto")
        self.outline.setToolTip(
            "How wide the outline burns. Auto: an unfilled shape uses its layer's line width, "
            "a filled one gets no outline.\n\n"
            "On a vector layer the width is not used: the outline burns as a single path, one spot wide. "
            "Any width other than auto just means a filled shape is outlined as well."
        )

        geometry = QFormLayout()
        geometry.addRow("Layer", self.layer)
        geometry.addRow("X", self.x)
        geometry.addRow("Y", self.y)
        geometry.addRow("Width", self.width)
        geometry.addRow("Height", self.height)
        geometry.addRow("", self.lock_proportions)
        geometry.addRow("", self.fill)
        geometry.addRow("Outline", self.outline)
        self._geometry = QGroupBox("Selection")
        self._geometry.setLayout(geometry)

        self.text = QLineEdit()
        self.text.editingFinished.connect(self._apply_text)
        self.family = QFontComboBox()
        self.family.currentFontChanged.connect(lambda _font: self._apply_font())
        self.bold = QToolButton(text="B", checkable=True)
        self.bold.setFont(QFont("", -1, QFont.Weight.Bold))
        self.italic = QToolButton(text="I", checkable=True)
        italic_font = QFont()
        italic_font.setItalic(True)
        self.italic.setFont(italic_font)
        self.bold.clicked.connect(lambda _checked: self._apply_font())
        self.italic.clicked.connect(lambda _checked: self._apply_font())
        style = QHBoxLayout()
        style.setContentsMargins(0, 0, 0, 0)
        style.addWidget(self.bold)
        style.addWidget(self.italic)
        style.addStretch()
        style_row = QWidget()
        style_row.setLayout(style)
        self.size = _spin(0.5, 500.0, decimals=2, step=0.5)
        self.size.setToolTip("Font size: one em, roughly the height from the lowest descender to the top of the accents")
        self.spacing = _spin(-50.0, 50.0, decimals=2, step=0.1)
        self.spacing.setToolTip("Extra room between neighbouring letters; negative pulls them together")

        # Weight: a slider for feel, a number for exactness, and a way back to the file as it is.
        self.weight = _spin(100.0, 900.0, suffix="", decimals=0, step=10.0)
        self.weight_slider = QSlider(Qt.Orientation.Horizontal, minimum=100, maximum=900, singleStep=10, pageStep=100)
        self.weight_slider.valueChanged.connect(lambda value: self.weight.setValue(value))
        self.weight.valueChanged.connect(self._sync_weight_slider)
        self.weight_slider.sliderReleased.connect(lambda: self._apply_text_field(self.weight, "weight"))
        self.weight_reset = QToolButton(text="↺", autoRaise=True)
        self.weight_reset.setToolTip("Back to the font file's own weight")
        self.weight_reset.clicked.connect(self._reset_weight)
        weight = QHBoxLayout()
        weight.setContentsMargins(0, 0, 0, 0)
        weight.addWidget(self.weight_slider, 1)
        weight.addWidget(self.weight)
        weight.addWidget(self.weight_reset)
        weight_row = QWidget()
        weight_row.setLayout(weight)
        self.weight_kind = QLabel()
        self.weight_kind.setEnabled(False)  # a hint, drawn greyed out
        self.weight_kind.setWordWrap(True)
        self.slant = _spin(-30.0, 30.0, suffix="°", decimals=0, step=1.0)
        self.slant.setToolTip("Lean the letters synthetically; positive leans right. For a family without an italic.")

        text_form = QFormLayout()
        text_form.addRow("Text", self.text)
        text_form.addRow("Font", self.family)
        text_form.addRow("Style", style_row)
        text_form.addRow("Weight", weight_row)
        text_form.addRow("", self.weight_kind)
        text_form.addRow("Slant", self.slant)
        text_form.addRow("Height", self.size)
        text_form.addRow("Letter spacing", self.spacing)
        self._text_box = QGroupBox("Text")
        self._text_box.setLayout(text_form)

        # How the greys reach the layer, and brightness and contrast before that: on a raster or relief layer
        # the canvas redraws the result as they change. A slider for feel and a number for exactness, as for
        # the text weight.
        self.mode = QComboBox()
        self.mode.addItem("Dither", "dither")
        self.mode.addItem("Threshold", "threshold")
        self.mode.addItem("Greyscale", "greyscale")
        self.mode.setPlaceholderText("several")  # shown when the selected images' modes differ
        self.mode.setToolTip(
            "Dither: spread dots to imitate the greys, for photographs.\n"
            "Threshold: burn every pixel darker than the threshold, for an image already dithered elsewhere"
            " or crisp line art. Resampled without smoothing, so no pixel is invented.\n"
            "Greyscale: keep the greys as they are, for an image whose levels were prepared elsewhere. On a"
            " relief layer it is a depth map: the darker, the deeper. On a raster layer each dot burns at its"
            " grey's share of the layer's power (LaserPeckers only; experimental on the LP2)."
        )
        self.mode.activated.connect(self._apply_mode)
        self.threshold, self._threshold_row = self._level_control(
            "Pixels darker than this burn, lighter ones don't (0–255)", minimum=0, maximum=255, step=1
        )
        self.brightness, self._brightness_row = self._level_control(
            "Lighter (+) or darker (−) before the dots are made: more or fewer burn"
        )
        self.contrast, self._contrast_row = self._level_control(
            "Spread (+) or flatten (−) the tones around mid grey before the dots are made"
        )
        self.pixel_for_pixel = QPushButton("1:1 pixels")
        self.pixel_for_pixel.setToolTip(
            "Size the image so each of its pixels is one dot at its layer's resolution, and line it up with"
            " the machine's dot grid. For an image whose dots were decided elsewhere: it then burns exactly"
            " as drawn. Not for an image turned by anything but quarter turns."
        )
        self.pixel_for_pixel.clicked.connect(self._apply_pixel_for_pixel)
        self._image_form = image_form = QFormLayout()
        image_form.addRow("Mode", self.mode)
        image_form.addRow("Threshold", self._threshold_row)
        image_form.addRow("Brightness", self._brightness_row)
        image_form.addRow("Contrast", self._contrast_row)
        image_form.addRow("", self.pixel_for_pixel)
        self._image_box = QGroupBox("Image")
        self._image_box.setLayout(image_form)

        self._appliers = {
            self.x: self._apply_position,
            self.y: self._apply_position,
            self.width: lambda: self._apply_size(self.width),
            self.height: lambda: self._apply_size(self.height),
            self.outline: self._apply_outline,
            self.size: lambda: self._apply_text_field(self.size, "size_mm"),
            self.spacing: lambda: self._apply_text_field(self.spacing, "letter_spacing_mm"),
            self.weight: lambda: self._apply_text_field(self.weight, "weight"),
            self.slant: lambda: self._apply_text_field(self.slant, "slant_deg"),
            self.brightness: lambda: self._apply_image_field(self.brightness, "brightness"),
            self.contrast: lambda: self._apply_image_field(self.contrast, "contrast"),
            self.threshold: lambda: self._apply_image_field(self.threshold, "threshold", int),
        }
        for box, apply in self._appliers.items():
            box.valueChanged.connect(lambda _value, b=box: self._touch(b))
            box.editingFinished.connect(apply)

        layout = QVBoxLayout(self)
        layout.addWidget(self.summary)
        layout.addWidget(self._geometry)
        layout.addWidget(self._text_box)
        layout.addWidget(self._image_box)
        layout.addStretch()
        self.show_selection([])

    # ------------------------------------------------------------------ showing

    def set_document(self, document: Document) -> None:
        self._document = document
        self.show_selection([])

    def _objects(self) -> list:
        return [self._document.object(i) for i in self._ids] if self._document else []

    def _bounds(self) -> Rect | None:
        box = None
        for obj in self._objects():
            box = obj.bounds() if box is None else box.union(obj.bounds())
        return box

    def _level_control(self, tip: str, minimum: int = -100, maximum: int = 100, step: int = 5):
        """A whole number from ``minimum`` to ``maximum`` with a slider beside it, kept in step, and the row
        that holds both."""
        box = _spin(float(minimum), float(maximum), suffix="", decimals=0, step=float(step))
        slider = QSlider(
            Qt.Orientation.Horizontal, minimum=minimum, maximum=maximum, singleStep=step, pageStep=4 * step
        )
        for widget in (box, slider):
            widget.setToolTip(tip)

        def from_box(value: float) -> None:
            slider.blockSignals(True)
            slider.setValue(round(value))
            slider.blockSignals(False)

        slider.valueChanged.connect(box.setValue)
        box.valueChanged.connect(from_box)
        # Released means done: apply at once rather than waiting for the field to settle.
        slider.sliderReleased.connect(lambda: self._appliers[box]())
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(slider, 1)
        row.addWidget(box)
        holder = QWidget()
        holder.setLayout(row)
        return box, holder

    def _images(self) -> list:
        return [obj for obj in self._objects() if isinstance(obj, ImageObject)]

    def _single_text(self) -> TextObject | None:
        objects = self._objects()
        if len(objects) == 1 and isinstance(objects[0], TextObject):
            return objects[0]
        return None

    def show_selection(self, ids: list[str]) -> None:
        """Show these objects. Called whenever the selection or the document changes."""
        if self._document is not None:
            live = {obj.id for obj in self._document.objects()}
            ids = [i for i in ids if i in live]
        else:
            ids = []
        self._ids = list(ids)
        self._touched.clear()
        self._settle.stop()
        objects = self._objects()
        self._geometry.setVisible(bool(objects))
        self._text_box.setVisible(self._single_text() is not None)
        self._image_box.setVisible(bool(self._images()))
        if not objects:
            self.summary.setText("Nothing selected")
            return

        self._loading = True
        try:
            if len(objects) == 1:
                self.summary.setText(objects[0].name or type(objects[0]).__name__)
            else:
                self.summary.setText(f"{len(objects)} objects")
            self._show_layer()
            box = self._bounds()
            self._put(self.x, box.x)
            self._put(self.y, box.y)
            self._put(self.width, box.width)
            self._put(self.height, box.height)
            # A straight line has no height to scale; typing one in would divide by zero.
            self.width.setEnabled(box.width > 0)
            self.height.setEnabled(box.height > 0)

            shapes = [obj for obj in objects if not isinstance(obj, ImageObject)]
            self.fill.setEnabled(bool(shapes))
            self.outline.setEnabled(bool(shapes))
            fills = {obj.fill for obj in shapes}
            self.fill.setTristate(len(fills) > 1)
            if len(fills) > 1:
                self.fill.setCheckState(Qt.CheckState.PartiallyChecked)
            else:
                self.fill.setChecked(bool(shapes) and shapes[0].fill)
            self._put(self.outline, (shapes[0].stroke_width_mm or 0.0) if shapes else 0.0)

            text = self._single_text()
            if text is not None:
                self._show_text(text)
            images = self._images()
            if images:
                # Several images with different settings show the first one's; only a change is applied.
                self._show_mode(images)
                self._put(self.threshold, images[0].threshold)
                self._put(self.brightness, images[0].brightness)
                self._put(self.contrast, images[0].contrast)
        finally:
            self._loading = False

    def _show_layer(self) -> None:
        self.layer.clear()
        for layer in self._document.layers:
            self.layer.addItem(layer.name)
        indices = {self._document.find(i)[0] for i in self._ids}
        self.layer.setCurrentIndex(indices.pop() if len(indices) == 1 else -1)
        self.layer.setPlaceholderText("several")

    def _show_text(self, text: TextObject) -> None:
        self.text.setText(text.text)
        self._put(self.size, text.size_mm)
        self._put(self.spacing, text.letter_spacing_mm)
        self._put(self.slant, text.slant_deg)
        self._show_weight(text)
        face = fonts.face_of(text.font_path)
        if face is None:
            # A file from another machine, or a cut other than the four basic ones: shown, not offered.
            self.family.setToolTip(f"{text.font_path} (not among the installed fonts)")
            self.bold.setChecked(False)
            self.italic.setChecked(False)
            self.bold.setEnabled(False)
            self.italic.setEnabled(False)
            return
        family, bold, italic = face
        self.family.setToolTip(text.font_path)
        self.family.setCurrentFont(QFont(family))
        cuts = fonts.faces().get(family, {})
        self.bold.setChecked(bold)
        self.italic.setChecked(italic)
        # Offer a switch only where the font has a file for where it leads.
        self.bold.setEnabled((not bold, italic) in cuts)
        self.italic.setEnabled((bold, not italic) in cuts)
        for button, name, on in ((self.bold, "bold", bold), (self.italic, "italic", italic)):
            button.setToolTip("" if button.isEnabled() else f"{family} has no {'regular' if on else name} cut installed")

    def _show_weight(self, text: TextObject) -> None:
        """The weight range the font really has, or the synthetic one, and what dragging will do."""
        try:
            weights = font_weights(text.font_path)
        except Exception:  # a file that has gone missing; the canvas already says so
            for widget in (self.weight, self.weight_slider, self.weight_reset):
                widget.setEnabled(False)
            self.weight_kind.setText("")
            return
        low, high = weights.axis or (100.0, 900.0)
        for widget in (self.weight, self.weight_slider):
            widget.setEnabled(True)
        self.weight.setRange(low, high)
        self.weight_slider.blockSignals(True)
        self.weight_slider.setRange(int(low), int(high))
        self.weight_slider.blockSignals(False)
        self._put(self.weight, text.weight if text.weight is not None else weights.own)
        self._sync_weight_slider(self.weight.value())
        self.weight_reset.setEnabled(text.weight is not None)
        if weights.axis is not None:
            self.weight_kind.setText(f"Variable font: real weights {low:g}–{high:g}")
        else:
            self.weight_kind.setText(f"Synthetic: outlines grown or thinned from the file's {weights.own:g}")

    def _sync_weight_slider(self, value: float) -> None:
        self.weight_slider.blockSignals(True)
        self.weight_slider.setValue(round(value))
        self.weight_slider.blockSignals(False)

    def _reset_weight(self) -> None:
        text = self._single_text()
        if text is not None and text.weight is not None:
            self._emit([SetObjectFields(text.id, {"weight": None})])

    # ------------------------------------------------------------------ editing

    def _touch(self, box: QWidget) -> None:
        if not self._loading:
            self._touched.add(box)
            self._settle.start()  # restarts: applied once the field has been still for a moment

    def _apply_settled(self) -> None:
        for box in [box for box in self._appliers if box in self._touched]:
            self._appliers[box]()

    def _put(self, box: QDoubleSpinBox, value: float) -> None:
        """Show ``value``, unless the field is being typed in and already holds it: rewriting it would
        reformat the text under the cursor ("5" becoming "5.00 mm" mid-word)."""
        if box.hasFocus() and abs(box.value() - value) < 10 ** -box.decimals():
            return
        box.setValue(value)

    def _take(self, box: QWidget) -> bool:
        """Whether ``box`` holds an edit to apply, consuming it."""
        if box in self._touched:
            self._touched.discard(box)
            return True
        return False

    def _emit(self, commands: list) -> None:
        if commands:
            self.edit_requested.emit(commands[0] if len(commands) == 1 else CommandGroup(commands))

    def _transform_all(self, transform: Transform) -> None:
        self._emit([TransformObject(i, transform) for i in self._ids])

    def _apply_position(self) -> None:
        moved_x, moved_y = self._take(self.x), self._take(self.y)
        box = self._bounds()
        if box is None or not (moved_x or moved_y):
            return
        dx = self.x.value() - box.x if moved_x else 0.0
        dy = self.y.value() - box.y if moved_y else 0.0
        if dx or dy:
            self._transform_all(Transform.translate(dx, dy))

    def _apply_size(self, edited: QDoubleSpinBox) -> None:
        """Scale the selection about its top-left corner, so it stays where it was placed."""
        if not self._take(edited):
            return
        box = self._bounds()
        if box is None:
            return
        sx = self.width.value() / box.width if box.width > 0 else 1.0
        sy = self.height.value() / box.height if box.height > 0 else 1.0
        if self.lock_proportions.isChecked():
            sx = sy = sx if edited is self.width else sy
        elif edited is self.width:
            sy = 1.0
        else:
            sx = 1.0
        if sx == 1.0 and sy == 1.0:
            return
        self._transform_all(
            Transform.translate(-box.x, -box.y).then(Transform.scale(sx, sy)).then(Transform.translate(box.x, box.y))
        )

    def _shapes(self) -> list:
        return [obj for obj in self._objects() if not isinstance(obj, ImageObject)]

    def _apply_fill(self) -> None:
        if self._loading:
            return
        on = self.fill.checkState() is not Qt.CheckState.Unchecked
        self.fill.setTristate(False)
        self._emit([SetObjectFields(obj.id, {"fill": on}) for obj in self._shapes() if obj.fill != on])

    def _apply_outline(self) -> None:
        if not self._take(self.outline):
            return
        width = self.outline.value() or None
        self._emit(
            [SetObjectFields(obj.id, {"stroke_width_mm": width}) for obj in self._shapes() if obj.stroke_width_mm != width]
        )

    def _apply_layer(self, index: int) -> None:
        if self._loading or index < 0:
            return
        self._emit([MoveObject(i, index) for i in self._ids if self._document.find(i)[0] != index])

    def _apply_text(self) -> None:
        text = self._single_text()
        if self._loading or text is None:
            return
        content = self.text.text()
        if not content.strip():
            self.text.setText(text.text)  # empty text would leave an object nothing can select or see
            return
        if content != text.text:
            self._emit([SetObjectFields(text.id, {"text": content})])

    def _apply_text_field(self, box: QDoubleSpinBox, name: str) -> None:
        text = self._single_text()
        if not self._take(box) or text is None:
            return
        if box.value() != getattr(text, name):
            self._emit([SetObjectFields(text.id, {name: box.value()})])

    def _apply_image_field(self, box: QDoubleSpinBox, name: str, kind=float) -> None:
        if not self._take(box):
            return
        value = kind(box.value())
        self._emit([SetObjectFields(obj.id, {name: value}) for obj in self._images() if getattr(obj, name) != value])

    def _show_mode(self, images: list) -> None:
        """The images' mode, or none picked when they differ; the threshold only where it counts."""
        modes = {obj.mode for obj in images}
        self.mode.setCurrentIndex(self.mode.findData(modes.pop()) if len(modes) == 1 else -1)
        self._image_form.setRowVisible(self._threshold_row, any(obj.mode == "threshold" for obj in images))

    def _apply_mode(self) -> None:
        mode = self.mode.currentData()
        if self._loading or mode is None:
            return
        self._emit([SetObjectFields(obj.id, {"mode": mode}) for obj in self._images() if obj.mode != mode])

    def _apply_pixel_for_pixel(self) -> None:
        """Place each selected image one source pixel per dot at its own layer's resolution. An image that
        can't be decoded, or is turned by other than quarter turns, is left where it is."""
        commands = []
        for obj in self._images():
            layer = self._document.layers[self._document.find(obj.id)[0]]
            try:
                change = pixel_for_pixel(obj, layer.params.dpi)
            except Exception:  # not an image Pillow can read; the canvas already marks it as broken
                continue
            if change is not None and not change.is_identity:
                commands.append(TransformObject(obj.id, change))
        self._emit(commands)

    def _apply_font(self) -> None:
        """Switch to the file for the chosen family and style, falling back to the nearest cut it has."""
        text = self._single_text()
        if self._loading or text is None:
            return
        family = fonts.resolve(self.family.currentFont().family())
        if family is None:
            self._show_text(text)  # nothing on disk to switch to; show what the object still uses
            return
        cuts = fonts.faces().get(family, {})
        bold, italic = self.bold.isChecked(), self.italic.isChecked()
        for face in ((bold, italic), (bold, False), (False, italic), (False, False)):
            if face in cuts:
                path = cuts[face]
                break
        else:
            return
        if path != text.font_path:
            self._emit([SetObjectFields(text.id, {"font_path": path})])
        else:
            self._show_text(text)
