"""The work area — what the document looks like on the machine bed, and where it is edited.

One scene unit is one millimetre and y grows downwards, exactly like the document model. Nothing is
converted on the way in, so the view's scale is the only zoom factor and a 0.1 mm stroke is drawn 0.1
units wide — the same width it will burn.

The canvas owns the scene, the selection and the snapping, and it never writes to the document: an edit
leaves as a :class:`~pyrograph.document.Command` on :attr:`CanvasView.edit_requested`, and the window
decides when it goes on the undo stack. What a press and a drag *mean* belongs to the active tool
(:mod:`pyrograph.gui.tools`).

The scene is rebuilt wholesale from the document. That is cheap for the object counts an engraving
document has, and it keeps the canvas free of any state that could drift away from the model.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPixmap,
    QTransform,
)
from PySide6.QtWidgets import QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsView

from ..document import (
    AddObject,
    Close,
    CommandGroup,
    CubicTo,
    Document,
    DocumentObject,
    ImageObject,
    LineTo,
    MoveTo,
    Path,
    Point,
    Rect,
    TransformObject,
)
from ..document import Transform as DocTransform
from ..job import MM_PER_INCH, is_relief, layer_box, render_image
from .tools import SelectTool, Tool, handle_points

DOTS_CACHE = 32
"""How many images drawn as dots the canvas keeps before it starts over."""

HANDLE_PX = 8
"""Edge length of a scale handle, in screen pixels — it must not grow when the view zooms in."""

SNAP_PX = 6
"""How close the pointer has to come to a snap candidate, in screen pixels."""

HIT_PX = 4
"""How close the pointer has to come to an unfilled shape's outline to pick it, in screen pixels."""

FILL_ALPHA = 110
"""How opaque a filled area is drawn, out of 255: enough to read as filled, little enough to show what is
underneath, on this layer or another."""

_BED = QColor("#ffffff")
_BED_EDGE = QColor("#606060")
_GRID = QColor("#d8d8d8")
_BEST_AREA = QColor("#4dabf7")
_OFF_BED = QColor("#d63939")
_INK = QColor("#101010")
_OUTSIDE = QColor("#3a3a3a")
_MARK = QColor("#1c7ed6")
_BROKEN = QColor("#d63939")


def _painter_path(path: Path) -> QPainterPath:
    """Convert a document path to Qt's, curve for curve — no flattening."""
    out = QPainterPath()
    for seg in path.segments:
        if isinstance(seg, MoveTo):
            out.moveTo(seg.point.x, seg.point.y)
        elif isinstance(seg, LineTo):
            out.lineTo(seg.point.x, seg.point.y)
        elif isinstance(seg, CubicTo):
            out.cubicTo(
                seg.control1.x,
                seg.control1.y,
                seg.control2.x,
                seg.control2.y,
                seg.point.x,
                seg.point.y,
            )
        elif isinstance(seg, Close):
            out.closeSubpath()
    return out


def _depth_view(grey, params):
    """An image's greys on a relief layer as the depths they will be cut to: untouched white to full-depth black, in
    as many steps as there are slices."""
    import numpy as np
    from PIL import Image

    from ..relief import relief_depths

    slices = params.relief_slices
    depths = relief_depths(np.asarray(grey), slices)
    return Image.fromarray((255 - depths * 255 // slices).astype(np.uint8), "L")


def _qt_transform(transform: DocTransform) -> QTransform:
    """``matrix(a b c d e f)`` means the same thing in both libraries."""
    return QTransform(transform.a, transform.b, transform.c, transform.d, transform.e, transform.f)


def _intersects(a: Rect, b: Rect) -> bool:
    return a.x < b.right and b.x < a.right and a.y < b.bottom and b.y < a.bottom


class CanvasView(QGraphicsView):
    """Shows the work area, holds the selection, and hands the mouse to the active tool."""

    edit_requested = Signal(object)
    """A :class:`~pyrograph.document.Command` the window should execute."""

    selection_changed = Signal()
    cursor_moved = Signal(object)
    """The pointer's position in millimetres, or ``None`` when it left the canvas."""

    place_requested = Signal(str, object)
    """A place tool was clicked: the kind (``text``, ``qr``, ``barcode``) and where."""

    view_changed = Signal()
    """The view was scrolled, zoomed or resized — the rulers have to follow."""

    def __init__(self) -> None:
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(_OUTSIDE)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)

        self._document: Document | None = None
        self._items: dict[str, object] = {}
        self._bounds: dict[str, Rect] = {}
        self._locked: set[str] = set()
        self._hollow: set[str] = set()
        self._overlay: list = []
        self._ghost = None
        self._band = None
        self._band_origin = Point()
        self._preview_base: dict[str, QTransform] = {}
        self._preview_bounds: Rect | None = None
        self.bed = Rect(0.0, 0.0, 100.0, 100.0)
        """The machine's whole coordinate space. Set with :meth:`set_bed`."""
        self.best_area: Rect | None = None
        """Where the machine does its best work, if it says. Set with :meth:`set_bed`."""
        self._safe_zone: tuple = ()
        self._runs_raster = lambda layer: True
        """Whether the connected machine burns a layer as a raster — then its images are drawn as dots.
        Without a machine, as a LaserPecker would: every image is a raster."""
        self._dots: dict = {}
        """Images already drawn as dots, by everything that decides their pixels, so a rebuild for an
        unrelated edit does not dither them again."""

        self._pan_from = None
        """Where a middle-button pan last was, in view pixels, while one is under way."""

        self.selection: list[str] = []
        self.target_layer = 0
        self.grid_mm = 10.0
        self.snap_to_grid = True
        self.snap_to_objects = True
        self.lock_proportions = True
        """Whether the scale handles keep the selection's proportions (Shift does the opposite while held).
        Mirrors the properties panel's "Lock proportions", so a typed size and a dragged one agree."""
        self.tool: Tool = SelectTool()
        self.setCursor(self.tool.cursor)

    # ------------------------------------------------------------------ document and drawing

    def set_document(self, document: Document) -> None:
        self._document = document
        self.selection = []
        self.rebuild()
        self.fit()
        self.selection_changed.emit()

    def set_bed(self, bed: Rect, best_area: Rect | None = None, safe_zone: tuple = ()) -> None:
        """Draw the machine's bed, outlining where it does its best work (``best_area``) if it says.

        Where the machine has a safe zone (:attr:`~pyrograph.devices.DeviceProfile.safe_zone`) that is drawn
        instead of the plain rectangle, as LDS does: its corners are where the beam can't reach the bed.
        A property of the machine, not of the document, so it is not saved and not undone.
        """
        self.bed, self.best_area = bed, best_area
        self._safe_zone = tuple(safe_zone)
        self.rebuild()
        self.fit()

    def set_raster_rule(self, runs_raster) -> None:
        """Tell the canvas which layers the machine burns as rasters (``DeviceProfile.runs_raster``)."""
        self._runs_raster = runs_raster
        self.rebuild()

    def rebuild(self) -> None:
        """Redraw everything from the document. Call after any change to it."""
        scene = self.scene()
        scene.clear()
        self._items, self._bounds, self._overlay, self._ghost, self._band = {}, {}, [], None, None
        self._locked, self._hollow = set(), set()
        if self._document is None:
            return
        self._draw_bed()
        live = set()
        for layer in self._document.layers:
            if not layer.visible:
                continue
            # On a layer burnt as a raster or a relief, an image is drawn as it burns, on the layer's pixel grid.
            relief = is_relief(layer)
            box = layer_box(layer) if relief or self._runs_raster(layer) else None
            for obj in layer.objects:
                live.add(obj.id)
                image = box is not None and isinstance(obj, ImageObject)
                if not (image and self._draw_dots(obj, box, layer.params, relief)):
                    self._draw_object(obj, layer.params.line_width_mm, QColor(layer.colour))
                self._mark_off_bed(obj.bounds())
        self.selection = [object_id for object_id in self.selection if object_id in live]
        # Room around the bed, a bed's size on every side: the view can only scroll as far as the scene
        # reaches, and zooming around the pointer needs to scroll, even from a view fitted to the bed.
        room = max(self.bed.width, self.bed.height)
        scene.setSceneRect(scene.itemsBoundingRect().adjusted(-room, -room, room, room))
        self._update_overlay()

    def fit(self) -> None:
        """Scale so that the whole work area is visible, with a small margin."""
        if self._document is not None:
            margin = max(self.bed.width, self.bed.height) * 0.05
            bed = QRectF(self.bed.x, self.bed.y, self.bed.width, self.bed.height)
            self.fitInView(bed.adjusted(-margin, -margin, margin, margin), Qt.AspectRatioMode.KeepAspectRatio)
            self.view_changed.emit()

    def _draw_bed(self) -> None:
        scene = self.scene()
        bed = self.bed
        edge = QPen(_BED_EDGE)
        edge.setCosmetic(True)
        scene.addRect(bed.x, bed.y, bed.width, bed.height, edge, _BED)

        step = self.grid_mm
        if step <= 0:
            return  # a step of zero would advance the loops below by nothing at all
        grid = QPainterPath()
        x = step
        while x < bed.width:
            grid.moveTo(x, 0)
            grid.lineTo(x, bed.height)
            x += step
        y = step
        while y < bed.height:
            grid.moveTo(0, y)
            grid.lineTo(bed.width, y)
            y += step
        pen = QPen(_GRID)
        pen.setCosmetic(True)
        scene.addPath(grid, pen)
        self._draw_best_area()

    def _draw_best_area(self) -> None:
        if self.best_area is None:
            return
        area = self.best_area
        pen = QPen(_BEST_AREA)
        pen.setCosmetic(True)
        pen.setWidth(2)
        pen.setStyle(Qt.PenStyle.DashLine)
        if self._safe_zone:
            outline = QPainterPath()
            outline.moveTo(self._safe_zone[0].x, self._safe_zone[0].y)
            for point in self._safe_zone[1:]:
                outline.lineTo(point.x, point.y)
            outline.closeSubpath()
            item = self.scene().addPath(outline, pen)
        else:
            item = self.scene().addRect(area.x, area.y, area.width, area.height, pen)
        # Only a guide to look at. A rectangle item counts its whole inside as hit, so a tooltip here
        # popped up over most of an LP5's bed; it takes no mouse input at all.
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        item.setAcceptHoverEvents(False)

    def _mark_off_bed(self, bounds: Rect) -> None:
        """Frame an object that leaves the bed in red: the machine cannot burn it, and Engrave refuses."""
        if self.bed.contains(bounds):
            return
        pen = QPen(_OFF_BED)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        item = self.scene().addRect(bounds.x, bounds.y, bounds.width, bounds.height, pen)
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        item.setToolTip("Outside the bed of the machine — it cannot be engraved there")

    def _draw_object(self, obj: DocumentObject, line_width_mm: float, ink: QColor = _INK) -> None:
        if isinstance(obj, ImageObject):
            pixmap = QPixmap.fromImage(QImage.fromData(obj.data))
            if pixmap.isNull():
                # Data no image library here can decode. Marking the place it claims beats letting the
                # redraw fail: a rebuild that raises takes undo down with it, and there is no way back
                # out of a document that cannot be drawn.
                item = self._draw_broken(obj)
            else:
                item = self.scene().addPixmap(pixmap)
                item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
                pixels_to_mm = DocTransform.scale(
                    obj.width_mm / pixmap.width(), obj.height_mm / pixmap.height()
                )
                item.setTransform(_qt_transform(pixels_to_mm.then(obj.transform)))
        else:
            path = _painter_path(obj.local_path().transformed(obj.transform))
            width = obj.stroke_width_mm if obj.stroke_width_mm is not None else line_width_mm
            if obj.fill and obj.stroke_width_mm is None:
                pen = QPen(Qt.PenStyle.NoPen)  # filled and unstroked, like the rasteriser draws it
            else:
                pen = QPen(ink, width)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)  # as the rasteriser strokes it
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            if obj.fill:
                translucent = QColor(ink)
                translucent.setAlpha(FILL_ALPHA)
                brush = QBrush(translucent)
            else:
                brush = QBrush(Qt.BrushStyle.NoBrush)
                self._hollow.add(obj.id)
            item = self.scene().addPath(path, pen, brush)
        self._register(obj, item)

    def _register(self, obj: DocumentObject, item) -> None:
        """Make ``item`` the one that stands for ``obj``: what a click on it picks, and what selection and
        dragging move."""
        item.setData(0, obj.id)
        self._items[obj.id] = item
        self._bounds[obj.id] = obj.bounds()
        if obj.locked:
            self._locked.add(obj.id)

    def _draw_dots(self, obj: ImageObject, box: Rect, params, relief: bool) -> bool:
        """Draw an image as it will burn — :func:`~pyrograph.job.render_image`, the job's own pixels, at the
        layer's resolution: dots, or greys for a ``greyscale`` image. False if the image can't be decoded;
        the caller then draws it the plain way, which marks it as broken.

        On a relief layer the image is drawn as the depths it will be cut to: each pixel as dark as its
        share of the slices (:func:`~pyrograph.relief.relief_depths`), so the steps show as they will be cut."""
        dpi = params.dpi
        depth_key = params.relief_slices if relief else None
        key = (obj.id, hash(obj.data), obj.transform, obj.width_mm, obj.height_mm, obj.brightness, obj.contrast,
               obj.mode, obj.threshold, depth_key, box.x, box.y, dpi)
        cached = self._dots.get(key)
        if cached is None:
            try:
                x0, y0, dots = render_image(obj, box, dpi)
            except Exception:
                return False
            if relief:
                dots = _depth_view(dots, params)
            image = QImage(dots.tobytes(), dots.width, dots.height, dots.width, QImage.Format.Format_Grayscale8).copy()
            scale = dpi / MM_PER_INCH
            placement = DocTransform.scale(1 / scale).then(DocTransform.translate(box.x + x0 / scale, box.y + y0 / scale))
            cached = (QPixmap.fromImage(image), placement)
            if len(self._dots) > DOTS_CACHE:
                self._dots.clear()
            self._dots[key] = cached
        pixmap, placement = cached
        item = self.scene().addPixmap(pixmap)
        # Smooth: zoomed out, neighbouring dots blend into the tone they will make; zoomed in, each dot shows.
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        item.setTransform(_qt_transform(placement))
        self._register(obj, item)
        return True

    def _draw_broken(self, obj: ImageObject):
        """The outline an undecodable image would have occupied, so it can still be found and removed."""
        pen = QPen(_BROKEN)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        item = self.scene().addRect(QRectF(0, 0, obj.width_mm, obj.height_mm), pen)
        item.setTransform(_qt_transform(obj.transform))
        return item

    # ------------------------------------------------------------------ selection

    def set_selection(self, ids: list[str]) -> None:
        # Locked objects are filtered here rather than at every call site: nothing that cannot be
        # selected can be moved, scaled, aligned or deleted either, which is the whole of what locking
        # is supposed to mean.
        ids = [i for i in ids if i not in self._locked]
        if ids != self.selection:
            self.selection = ids
            self._update_overlay()
            self.selection_changed.emit()

    def toggle_selection(self, object_id: str) -> None:
        selection = [i for i in self.selection if i != object_id]
        if len(selection) == len(self.selection):
            selection.append(object_id)
        self.set_selection(selection)

    def select_all(self) -> None:
        self.set_selection(list(self._items))

    def select_in(self, rect: Rect, add: bool = False) -> None:
        """Select what the rectangle covers, adding to the selection instead of replacing it if asked."""
        found = [i for i, box in self._bounds.items() if _intersects(box, rect)]
        if add:
            found = self.selection + [i for i in found if i not in self.selection]
        self.set_selection(found)

    def selection_bounds(self) -> Rect | None:
        """The bounding box of everything selected, in millimetres."""
        box = None
        for object_id in self.selection:
            other = self._bounds[object_id]
            box = other if box is None else box.union(other)
        return box

    def object_at(self, position) -> str | None:
        """The topmost object under the pointer. A locked one is not there as far as the mouse cares —
        otherwise it would swallow the click and block the band select that was meant to go around it.

        An unfilled shape is only its outline, picked within :data:`HIT_PX` of it. Qt counts the inside of
        a closed path as part of the item even without a brush, which made an empty rectangle a lid over
        everything drawn beneath it. The tolerance is what makes a 0.1 mm line clickable at all.
        """
        centre = position.toPoint()
        near = QRect(centre.x() - HIT_PX, centre.y() - HIT_PX, 2 * HIT_PX + 1, 2 * HIT_PX + 1)
        scene_point = self.mapToScene(centre)
        tolerance = HIT_PX / max(self.transform().m11(), 1e-6)
        for item in self.items(near):
            object_id = item.data(0)
            if not object_id or object_id in self._locked:
                continue
            if object_id in self._hollow:
                if not self._on_outline(item, scene_point, tolerance):
                    continue
            elif not item.contains(item.mapFromScene(scene_point)):
                continue
            return object_id
        return None

    @staticmethod
    def _on_outline(item, point, tolerance: float) -> bool:
        stroker = QPainterPathStroker()
        stroker.setWidth(item.pen().widthF() + 2 * tolerance)
        return stroker.createStroke(item.path()).contains(item.mapFromScene(point))

    def in_selection(self, point: Point) -> bool:
        """Whether ``point`` lies inside the selection's bounding box — where a drag moves it."""
        box = self.selection_bounds()
        return box is not None and box.x <= point.x <= box.right and box.y <= point.y <= box.bottom

    def handle_at(self, position) -> int | None:
        for item in self.items(position.toPoint()):
            if item.data(1) is not None:
                return item.data(1)
        return None

    def _update_overlay(self) -> None:
        for item in self._overlay:
            self.scene().removeItem(item)
        self._overlay = []
        bounds = self.selection_bounds()
        if bounds is None:
            return
        self._draw_overlay(bounds)

    def _draw_overlay(self, bounds: Rect) -> None:
        pen = QPen(_MARK)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        frame = self.scene().addRect(QRectF(bounds.x, bounds.y, bounds.width, bounds.height), pen)
        frame.setZValue(10)
        self._overlay.append(frame)

        solid = QPen(_MARK)
        solid.setCosmetic(True)
        for index, point in enumerate(handle_points(bounds)):
            handle = self.scene().addRect(
                QRectF(-HANDLE_PX / 2, -HANDLE_PX / 2, HANDLE_PX, HANDLE_PX), solid, _BED
            )
            handle.setPos(point.x, point.y)
            handle.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            handle.setZValue(11)
            handle.setData(1, index)
            self._overlay.append(handle)

    # ------------------------------------------------------------------ what tools ask for

    def snap_point(self, point: Point) -> Point:
        """The nearest grid line or object edge, if one is within :data:`SNAP_PX` of ``point``."""
        tolerance = SNAP_PX / max(self.transform().m11(), 1e-6)
        others = [box for i, box in self._bounds.items() if i not in self.selection]
        xs = [v for box in others for v in (box.x, box.x + box.width / 2, box.right)]
        ys = [v for box in others for v in (box.y, box.y + box.height / 2, box.bottom)]
        return Point(self._snap(point.x, tolerance, xs), self._snap(point.y, tolerance, ys))

    def _snap(self, value: float, tolerance: float, edges: list[float]) -> float:
        best, distance = value, tolerance
        if self.snap_to_grid and self.grid_mm > 0:
            grid = round(value / self.grid_mm) * self.grid_mm
            if abs(grid - value) < distance:
                best, distance = grid, abs(grid - value)
        if self.snap_to_objects:
            for edge in edges:
                if abs(edge - value) < distance:
                    best, distance = edge, abs(edge - value)
        return best

    def begin_preview(self) -> None:
        """Remember where the selected items sit, so a drag can show the result before committing."""
        # A path is previewed by redrawing it, not by transforming the item: a transformed item scales its
        # pen too, and the outline would seem to thicken while a handle is dragged. Bitmaps have no pen.
        self._preview_base = {}
        for object_id in self.selection:
            item = self._items.get(object_id)
            if item is None:
                continue
            is_path = isinstance(item, QGraphicsPathItem) and item.transform().isIdentity()
            self._preview_base[object_id] = QPainterPath(item.path()) if is_path else item.transform()
        self._preview_bounds = self.selection_bounds()

    def preview(self, transform: DocTransform) -> None:
        matrix = _qt_transform(transform)
        for object_id, base in self._preview_base.items():
            if isinstance(base, QPainterPath):
                self._items[object_id].setPath(matrix.map(base))
            else:
                self._items[object_id].setTransform(base * matrix)
        if self._preview_bounds is not None:
            for item in self._overlay:
                self.scene().removeItem(item)
            self._overlay = []
            self._draw_overlay(_transformed_rect(self._preview_bounds, transform))

    def commit_preview(self, transform: DocTransform) -> None:
        """Turn the previewed drag into one undoable change."""
        ids, self._preview_base, self._preview_bounds = list(self._preview_base), {}, None
        if transform.is_identity or not ids:
            self.rebuild()
            return
        self.edit_requested.emit(CommandGroup([TransformObject(i, transform) for i in ids]))

    def set_ghost(self, path: Path) -> None:
        """Show the shape a drawing tool is about to create."""
        self.clear_ghost()
        pen = QPen(_MARK)
        pen.setCosmetic(True)
        self._ghost = self.scene().addPath(_painter_path(path), pen)
        self._ghost.setZValue(9)

    def clear_ghost(self) -> None:
        if self._ghost is not None:
            self.scene().removeItem(self._ghost)
            self._ghost = None

    def begin_band(self, point: Point) -> None:
        pen = QPen(_MARK)
        pen.setCosmetic(True)
        pen.setStyle(Qt.PenStyle.DashLine)
        self._band_origin = point
        self._band = self.scene().addRect(QRectF(point.x, point.y, 0, 0), pen)
        self._band.setZValue(9)

    def update_band(self, point: Point) -> None:
        if self._band is not None:
            origin = self._band_origin
            self._band.setRect(
                QRectF(
                    min(origin.x, point.x),
                    min(origin.y, point.y),
                    abs(point.x - origin.x),
                    abs(point.y - origin.y),
                )
            )

    def end_band(self) -> Rect:
        rect = self._band.rect()
        self.scene().removeItem(self._band)
        self._band = None
        return Rect(rect.x(), rect.y(), rect.width(), rect.height())

    def add_object(self, obj: DocumentObject) -> None:
        """Put a newly drawn object into the layer the layer panel has selected."""
        self.edit_requested.emit(AddObject(self.target_layer, obj))

    # ------------------------------------------------------------------ input

    def set_tool(self, tool: Tool) -> None:
        self.tool.deactivate(self)
        self.tool = tool
        self.setDragMode(
            QGraphicsView.DragMode.ScrollHandDrag
            if tool.name == "pan"
            else QGraphicsView.DragMode.NoDrag
        )
        self.setCursor(tool.cursor)
        tool.activate(self)

    def _mm(self, position) -> Point:
        scene = self.mapToScene(position.toPoint())
        return Point(scene.x(), scene.y())

    def _pan_by(self, position) -> None:
        delta = position - self._pan_from
        self._pan_from = position
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - round(delta.x()))
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() - round(delta.y()))

    def mousePressEvent(self, event) -> None:
        if event.button() is Qt.MouseButton.MiddleButton:
            # Middle drag pans in every tool, without disturbing it: a half-drawn polyline keeps its points.
            self._pan_from = event.position()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if self._pan_from is not None:
            return
        if self.tool.name == "pan":
            super().mousePressEvent(event)
            return
        if event.button() is Qt.MouseButton.LeftButton:
            self.tool.press(self, self._mm(event.position()), event)

    def mouseMoveEvent(self, event) -> None:
        point = self._mm(event.position())
        self.cursor_moved.emit(point)
        if self._pan_from is not None:
            self._pan_by(event.position())
            return
        if self.tool.name == "pan":
            super().mouseMoveEvent(event)
            return
        self.tool.move(self, point, event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() is Qt.MouseButton.MiddleButton and self._pan_from is not None:
            self._pan_from = None
            self.viewport().unsetCursor()  # back to the tool's, which the view carries
            return
        if self.tool.name == "pan":
            super().mouseReleaseEvent(event)
            return
        if event.button() is Qt.MouseButton.LeftButton:
            self.tool.release(self, self._mm(event.position()), event)

    def mouseDoubleClickEvent(self, event) -> None:
        if self.tool.name != "pan" and event.button() is Qt.MouseButton.LeftButton:
            self.tool.double_click(self, self._mm(event.position()), event)

    def leaveEvent(self, event) -> None:
        self.cursor_moved.emit(None)
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.tool.cancel(self)
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and hasattr(self.tool, "finish"):
            self.tool.finish(self)
        else:
            super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        """Zoom on the wheel, keeping the point under the pointer where it is; panning is a middle drag,
        the pan tool's or the scrollbars' job.

        Done by hand rather than with Qt's ``AnchorUnderMouse``: that anchor uses the last position Qt's
        own mouse handling saw, and the tools take the mouse moves before Qt does, so it zoomed around a
        stale point, usually a corner of the view.
        """
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        scale = self.transform().m11() * factor
        if not 0.05 < scale < 200:
            return
        at = event.position().toPoint()
        under = self.mapToScene(at)
        anchor = self.transformationAnchor()
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.scale(factor, factor)
        self.setTransformationAnchor(anchor)
        # Scroll so the same point of the drawing is back under the pointer. Where the view cannot scroll
        # that far (zoomed out past the drawing's edge), Qt centres it instead.
        moved = self.mapFromScene(under) - at
        self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() + moved.x())
        self.verticalScrollBar().setValue(self.verticalScrollBar().value() + moved.y())
        self.view_changed.emit()

    def scrollContentsBy(self, dx: int, dy: int) -> None:
        super().scrollContentsBy(dx, dy)
        self.view_changed.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.view_changed.emit()


def _transformed_rect(rect: Rect, transform: DocTransform) -> Rect:
    """The bounding box of ``rect`` after ``transform`` — used to keep the handles on a dragged selection."""
    corners = [
        transform.apply(Point(rect.x, rect.y)),
        transform.apply(Point(rect.right, rect.y)),
        transform.apply(Point(rect.right, rect.bottom)),
        transform.apply(Point(rect.x, rect.bottom)),
    ]
    return Rect.from_points(corners)
