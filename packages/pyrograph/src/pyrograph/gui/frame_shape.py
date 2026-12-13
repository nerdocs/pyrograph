"""Choosing what Frame traces on the bounding box: the small menu beside the Frame button.

Out of the way, since the box is nearly always right. Its icon is the shape chosen, so a frame that will
trace a circle says so before it is pressed. Not remembered between runs: the box is where every session
starts.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QMenu, QToolButton

from ..devices import DeviceProfile, FrameShape
from . import icons

SHAPES = {
    FrameShape.BOX: ("Box", "Trace the bounding box of everything that burns"),
    FrameShape.CENTRE: (
        "Centre point",
        "A dot on the centre of the bounding box, to line up a mark on the work",
    ),
    FrameShape.CIRCLE: (
        "Circle",
        "The largest circle inside the bounding box: it sits on the rim of a coin or other round piece "
        "as wide as the design",
    ),
    FrameShape.OUTLINE: (
        "Outline",
        "The design itself: every shape and text along its outline, every image as its box",
    ),
}
"""What the menu offers, as ``shape: (label, tooltip)``, the default first."""


class FrameShapeButton(QToolButton):
    """A button whose menu chooses the frame's :class:`~pyrograph.devices.FrameShape` (:attr:`shape`)."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent, autoRaise=True)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        group = QActionGroup(menu)
        self.shape_actions = {}
        for shape, (label, tip) in SHAPES.items():
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setToolTip(tip)
            action.triggered.connect(lambda _checked=False, shape=shape: self.choose(shape))
            group.addAction(action)
            self.shape_actions[shape] = action
        self.setMenu(menu)
        self.shape = FrameShape.BOX
        self._draw_icons()
        self.choose(FrameShape.BOX)

    def choose(self, shape: FrameShape) -> None:
        """Make ``shape`` what Frame traces."""
        self.shape = shape
        self.shape_actions[shape].setChecked(True)
        self.setIcon(self.shape_actions[shape].icon())
        self.setToolTip(f"What Frame traces: {SHAPES[shape][0].lower()}")

    def offer(self, profile: DeviceProfile | None) -> None:
        """Grey out the shapes ``profile``'s machine can't trace. With no machine every shape is offered, so
        one can be picked before connecting. A shape the machine can't trace falls back to the box."""
        for shape, action in self.shape_actions.items():
            supported = profile is None or shape in profile.frame_shapes
            action.setEnabled(supported)
            action.setToolTip(SHAPES[shape][1] if supported else f"The {profile.name} can't trace this")
        if profile is not None and self.shape not in profile.frame_shapes:
            self.choose(FrameShape.BOX)

    def _draw_icons(self) -> None:
        """Draw the shapes' pictograms in the text colour; again when the theme changes."""
        colour = self.palette().text().color()
        for shape, action in self.shape_actions.items():
            action.setIcon(icons.tool_icon(f"frame-{shape.value}", colour))
        self.setIcon(self.shape_actions[self.shape].icon())

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() is QEvent.Type.PaletteChange:
            self._draw_icons()
