"""Between the document's paths and Skia's path operations (``skia-pathops``).

Skia does the geometry the document cannot do on its own: merging the overlapping pieces of a glyph into
one clean outline (:func:`solid`), and the union, difference, intersection and exclusion of shapes that the
editor offers (:mod:`pyrograph.document.boolean`). Both keep curves as curves.

The document fills even-odd everywhere. Skia's results are simplified with their winding fixed, so their
contours never overlap and even-odd and non-zero read them the same.
"""

from __future__ import annotations

from .geometry import Close, CubicTo, LineTo, MoveTo, Path, Point


class SegmentPen:
    """Collects an outline as path segments, from a fontTools-style pen's calls (HarfBuzz's, Skia's).

    Scales by ``scale`` and moves by ``(dx, dy)``; with ``flip`` it also turns a font's y-up axis into
    the document's y-down one. TrueType's quadratic curves become cubics on the way, since the document's
    paths only hold cubics.
    """

    def __init__(self, scale: float = 1.0, dx: float = 0.0, dy: float = 0.0, flip: bool = False) -> None:
        self.segments: list = []
        self._scale, self._dx, self._dy = scale, dx, dy
        self._flip = -1.0 if flip else 1.0
        self._current = (0.0, 0.0)

    def _p(self, x: float, y: float) -> Point:
        return Point(x * self._scale + self._dx, self._flip * y * self._scale + self._dy)

    def moveTo(self, pt) -> None:
        self.segments.append(MoveTo(self._p(*pt)))
        self._current = pt

    def lineTo(self, pt) -> None:
        self.segments.append(LineTo(self._p(*pt)))
        self._current = pt

    def qCurveTo(self, *points) -> None:
        """One or more quadratic curves, TrueType style: several control points in a row have an implied
        on-curve point halfway between each pair, and the last point is on the curve."""
        *controls, end = points
        for index, (qx, qy) in enumerate(controls):
            if index + 1 < len(controls):
                nx, ny = controls[index + 1]
                x, y = (qx + nx) / 2, (qy + ny) / 2
            else:
                x, y = end
            x0, y0 = self._current
            c1 = (x0 + 2 / 3 * (qx - x0), y0 + 2 / 3 * (qy - y0))
            c2 = (x + 2 / 3 * (qx - x), y + 2 / 3 * (qy - y))
            self.segments.append(CubicTo(self._p(*c1), self._p(*c2), self._p(x, y)))
            self._current = (x, y)
        if not controls:
            self.lineTo(end)

    def curveTo(self, c1, c2, pt) -> None:
        self.segments.append(CubicTo(self._p(*c1), self._p(*c2), self._p(*pt)))
        self._current = pt

    def closePath(self) -> None:
        self.segments.append(Close())

    def endPath(self) -> None:
        pass


def to_skia(segments, even_odd: bool = True):
    """A Skia path from the document's segments. ``even_odd`` picks the fill rule the shape is read with:
    the document's own, or non-zero for a font's outlines."""
    import pathops

    fill = pathops.FillType.EVEN_ODD if even_odd else pathops.FillType.WINDING
    result = pathops.Path(fillType=fill)
    pen = result.getPen()
    open_contour = False
    for segment in segments:
        if isinstance(segment, MoveTo):
            if open_contour:
                pen.closePath()
            pen.moveTo((segment.point.x, segment.point.y))
            open_contour = True
        elif isinstance(segment, LineTo):
            pen.lineTo((segment.point.x, segment.point.y))
        elif isinstance(segment, CubicTo):
            pen.curveTo(
                (segment.control1.x, segment.control1.y),
                (segment.control2.x, segment.control2.y),
                (segment.point.x, segment.point.y),
            )
        elif isinstance(segment, Close):
            pen.closePath()
            open_contour = False
    if open_contour:
        pen.closePath()
    return result


def from_skia(skia_path) -> list:
    """The document's segments for a Skia path, simplified first so its contours do not overlap."""
    skia_path.simplify(fix_winding=True)
    collected = SegmentPen()
    skia_path.draw(collected)
    return collected.segments


def solid(segments: list) -> list:
    """The area ``segments`` cover under the non-zero rule, as clean outlines that read the same even-odd.

    Fonts are drawn to be filled non-zero, and many build a glyph from overlapping pieces: a variable font
    nearly always, and a synthetic weight makes sharp joins overlap themselves. The document fills even-odd
    everywhere (the rasteriser, hatching, the SVG), which turns each overlap into a hole. Merging the
    pieces with Skia removes the overlaps and keeps the curves. The same goes for letters that touch,
    under a heavy weight or a tight letter spacing: they become one shape.
    """
    if not segments:
        return segments
    return from_skia(to_skia(segments, even_odd=False))
