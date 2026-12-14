"""The document: layers of objects, positioned in millimetres from the machine's top-left corner.

The document has no size of its own. The bed it is drawn on belongs to the machine
(:attr:`pyrograph.devices.DeviceProfile.area`), so one document burns on any machine it fits, and
connecting another machine changes nothing in it.

The document is plain data with read-only helpers. Every mutation goes through a command
(:mod:`pyrograph.document.commands`) so that undo works everywhere without each caller remembering to
record what it did.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from .geometry import Rect
from .layer import LAYER_COLOURS, Layer
from .objects import DocumentObject


@dataclass
class Document:
    """The layer stack. Layer 0 is the bottom of the z-order."""

    layers: list[Layer] = field(default_factory=lambda: [Layer()])

    def objects(self):
        """Every object in the document, bottom layer first."""
        for layer in self.layers:
            yield from layer.objects

    def find(self, object_id: str) -> tuple[int, int]:
        """Locate an object as ``(layer index, position in the layer)``."""
        for li, layer in enumerate(self.layers):
            for oi, obj in enumerate(layer.objects):
                if obj.id == object_id:
                    return li, oi
        raise KeyError(object_id)

    def object(self, object_id: str) -> DocumentObject:
        li, oi = self.find(object_id)
        return self.layers[li].objects[oi]

    def bounds(self, hidden: bool = False) -> Rect | None:
        """The bounding box of all objects in visible layers — in every layer with ``hidden`` — or ``None``
        if there are none."""
        box: Rect | None = None
        for layer in self.layers:
            if not layer.visible and not hidden:
                continue
            for obj in layer.objects:
                box = obj.bounds() if box is None else box.union(obj.bounds())
        return box

    def new_layer(self, name: str, like: int = -1) -> Layer:
        """A layer ready to add: called ``name``, in a colour no layer has yet (the palette again from the
        start once every one is taken), with the laser settings of the layer at ``like`` if there is one —
        a second layer is usually the same laser with one value changed."""
        used = {layer.colour for layer in self.layers}
        colour = next((c for c in LAYER_COLOURS if c not in used), LAYER_COLOURS[len(used) % len(LAYER_COLOURS)])
        layer = Layer(name=name, colour=colour)
        if 0 <= like < len(self.layers):
            layer.params = replace(self.layers[like].params)
        return layer
