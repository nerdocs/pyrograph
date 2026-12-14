"""Undo/redo.

Every change to a document is a command with ``do()`` and ``undo()``, and the document is only ever
changed through one. That rule is cheap now and painful to retrofit: as soon as one code path mutates the
document directly, undo silently loses steps.

A command records the state it needs for ``undo()`` when it runs, not when it is constructed.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from .document import Document
from .geometry import Transform
from .layer import LaserParams, Layer
from .objects import DocumentObject


class Command(ABC):
    """One reversible change."""

    @abstractmethod
    def do(self, document: Document) -> None: ...

    @abstractmethod
    def undo(self, document: Document) -> None: ...


class UndoStack:
    """Executes commands against one document and keeps the history.

    The stack also knows how far back the last save was, so undoing every change since it reports the
    document as unmodified again — counting edits instead would keep claiming unsaved work after the user
    has taken all of it back.
    """

    def __init__(self, document: Document) -> None:
        self.document = document
        self._done: list[Command] = []
        self._undone: list[Command] = []
        self._clean: int | None = 0

    def execute(self, command: Command) -> None:
        command.do(self.document)
        if self._clean is not None and self._clean > len(self._done):
            # The saved state lives in the redo branch this edit has just thrown away; there is no
            # sequence of undos that reaches it any more.
            self._clean = None
        self._done.append(command)
        self._undone.clear()

    def mark_clean(self) -> None:
        """The document now matches what is on disk."""
        self._clean = len(self._done)

    def mark_dirty(self) -> None:
        """The document differs from disk for a reason the history cannot see — an import, say."""
        self._clean = None

    @property
    def is_clean(self) -> bool:
        return self._clean == len(self._done)

    @property
    def can_undo(self) -> bool:
        return bool(self._done)

    @property
    def can_redo(self) -> bool:
        return bool(self._undone)

    def undo(self) -> None:
        if not self._done:
            return
        command = self._done.pop()
        command.undo(self.document)
        self._undone.append(command)

    def redo(self) -> None:
        if not self._undone:
            return
        command = self._undone.pop()
        command.do(self.document)
        self._done.append(command)


@dataclass
class AddObject(Command):
    """Insert an object into a layer, at the top of its z-order unless ``index`` says otherwise."""

    layer_index: int
    obj: DocumentObject
    index: int | None = None

    def do(self, document: Document) -> None:
        objects = document.layers[self.layer_index].objects
        if self.index is None:
            self.index = len(objects)
        objects.insert(self.index, self.obj)

    def undo(self, document: Document) -> None:
        document.layers[self.layer_index].objects.pop(self.index)


@dataclass
class RemoveObject(Command):
    """Take an object out of the document, remembering where it was."""

    object_id: str
    _position: tuple[int, int] = field(default=(0, 0), init=False)
    _obj: DocumentObject | None = field(default=None, init=False)

    def do(self, document: Document) -> None:
        li, oi = document.find(self.object_id)
        self._position = (li, oi)
        self._obj = document.layers[li].objects.pop(oi)

    def undo(self, document: Document) -> None:
        li, oi = self._position
        document.layers[li].objects.insert(oi, self._obj)


@dataclass
class TransformObject(Command):
    """Move, scale, rotate or mirror an object by applying ``transform`` on top of its own.

    The stroke width stays as it is. It is how wide the laser burns the line, a setting rather than part
    of the shape, so resizing a shape does not change it. Design Space does the same (fabric's
    ``strokeUniform``). Changing it is :class:`SetObjectFields`' job.
    """

    object_id: str
    transform: Transform
    _previous: Transform | None = field(default=None, init=False)

    def do(self, document: Document) -> None:
        obj = document.object(self.object_id)
        self._previous = obj.transform
        obj.transform = obj.transform.then(self.transform)

    def undo(self, document: Document) -> None:
        document.object(self.object_id).transform = self._previous


@dataclass
class CommandGroup(Command):
    """Several changes that undo as one step.

    Moving a selection of three objects is one edit to whoever made it, and pressing undo three times to
    take it back is not what anybody means.
    """

    commands: list[Command]

    def do(self, document: Document) -> None:
        for command in self.commands:
            command.do(document)

    def undo(self, document: Document) -> None:
        for command in reversed(self.commands):
            command.undo(document)


@dataclass
class MoveObject(Command):
    """Move an object to another layer or another position in the z-order. Geometry is untouched."""

    object_id: str
    to_layer: int
    to_index: int | None = None
    _from: tuple[int, int] = field(default=(0, 0), init=False)

    def do(self, document: Document) -> None:
        li, oi = document.find(self.object_id)
        self._from = (li, oi)
        obj = document.layers[li].objects.pop(oi)
        target = document.layers[self.to_layer].objects
        if self.to_index is None:
            self.to_index = len(target)
        target.insert(self.to_index, obj)

    def undo(self, document: Document) -> None:
        obj = document.layers[self.to_layer].objects.pop(self.to_index)
        li, oi = self._from
        document.layers[li].objects.insert(oi, obj)


@dataclass
class SetLayerVisible(Command):
    """Show or hide a layer. Undoable like everything else — a hidden layer is not engraved."""

    layer_index: int
    visible: bool
    _previous: bool = field(default=True, init=False)

    def do(self, document: Document) -> None:
        layer = document.layers[self.layer_index]
        self._previous = layer.visible
        layer.visible = self.visible

    def undo(self, document: Document) -> None:
        document.layers[self.layer_index].visible = self._previous


@dataclass
class SetLayerParams(Command):
    """Replace a layer's laser parameters."""

    layer_index: int
    params: LaserParams
    _previous: LaserParams | None = field(default=None, init=False)

    def do(self, document: Document) -> None:
        layer = document.layers[self.layer_index]
        self._previous = layer.params
        layer.params = self.params

    def undo(self, document: Document) -> None:
        document.layers[self.layer_index].params = self._previous


@dataclass
class AddLayer(Command):
    """Insert a layer, at the end of the stack unless ``index`` says otherwise.

    The end is the last layer to burn: engraving runs the layers in order, first to last.
    """

    layer: Layer
    index: int | None = None

    def do(self, document: Document) -> None:
        if self.index is None:
            self.index = len(document.layers)
        document.layers.insert(self.index, self.layer)

    def undo(self, document: Document) -> None:
        document.layers.pop(self.index)


@dataclass
class RemoveLayer(Command):
    """Delete a layer together with its objects.

    The last layer cannot go: every new object is put into a layer, and a document without one would
    have nowhere to put it.
    """

    layer_index: int
    _layer: Layer | None = field(default=None, init=False)

    def do(self, document: Document) -> None:
        if len(document.layers) <= 1:
            raise ValueError("a document keeps at least one layer")
        self._layer = document.layers.pop(self.layer_index)

    def undo(self, document: Document) -> None:
        document.layers.insert(self.layer_index, self._layer)


@dataclass
class MoveLayer(Command):
    """Move a layer to another place in the stack, which changes when it burns and what it is drawn over."""

    from_index: int
    to_index: int

    def do(self, document: Document) -> None:
        document.layers.insert(self.to_index, document.layers.pop(self.from_index))

    def undo(self, document: Document) -> None:
        document.layers.insert(self.from_index, document.layers.pop(self.to_index))


def _swap_fields(target, fields: dict) -> dict:
    """Set the given attributes on ``target`` and return what they were. Unknown names are an error:
    a misspelt field would otherwise become a new attribute that nothing ever reads."""
    previous = {}
    for name, value in fields.items():
        if not hasattr(target, name):
            raise AttributeError(f"{type(target).__name__} has no field {name!r}")
        previous[name] = getattr(target, name)
        setattr(target, name, value)
    return previous


@dataclass
class SetLayerFields(Command):
    """Change a layer's name or colour. Its parameters have :class:`SetLayerParams`, its visibility
    :class:`SetLayerVisible`."""

    layer_index: int
    fields: dict
    _previous: dict = field(default_factory=dict, init=False)

    def do(self, document: Document) -> None:
        self._previous = _swap_fields(document.layers[self.layer_index], self.fields)

    def undo(self, document: Document) -> None:
        _swap_fields(document.layers[self.layer_index], self._previous)


@dataclass
class SetObjectFields(Command):
    """Change an object's own settings: fill, stroke width, a text's content, font and spacing, or an
    image's mode, threshold, brightness and contrast.

    Placement is not among them. Moving and resizing go through :class:`TransformObject`, which also
    keeps the stroke width in step with the size.
    """

    object_id: str
    fields: dict
    _previous: dict = field(default_factory=dict, init=False)

    def do(self, document: Document) -> None:
        if "transform" in self.fields:
            raise ValueError("placement changes go through TransformObject")
        self._previous = _swap_fields(document.object(self.object_id), self.fields)

    def undo(self, document: Document) -> None:
        _swap_fields(document.object(self.object_id), self._previous)
