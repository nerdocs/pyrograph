"""Finding the file behind a font family.

:class:`~pyrograph.document.TextObject` converts text to outlines with fontTools and therefore needs a font
*file*. Qt only ever hands out family names — neither ``QFontDatabase`` nor ``QRawFont`` exposes a path —
so the mapping is built here: scan the platform's font directories once and read each file's family name.

The scan is lazy and cached: it costs about a second on a full desktop system, and nothing at all until
somebody uses the text tool.
"""

from __future__ import annotations

import functools
import glob
import os

from PySide6.QtCore import QStandardPaths
from PySide6.QtGui import QFont, QFontInfo

_SUFFIXES = ("ttf", "otf", "ttc")

_REGULAR = ("regular", "book", "normal", "roman", "")
"""What a font calls its upright basic cut. Not every family says "Regular" — DejaVu says "Book"."""

_STYLED = ("bold", "italic", "oblique", "light", "thin", "black", "condensed", "narrow", "semi", "extra")


def _rank(style: str) -> int:
    """Lower is more "the plain cut of this family"."""
    lowered = style.strip().lower()
    if lowered in _REGULAR:
        return 0
    return 2 if any(word in lowered for word in _STYLED) else 1


@functools.cache
def _scan() -> tuple[tuple[str, str, str], ...]:
    """``(family, style, path)`` for every readable font file, in a stable order."""
    from fontTools.ttLib import TTFont

    found = []
    for directory in QStandardPaths.standardLocations(QStandardPaths.StandardLocation.FontsLocation):
        for suffix in _SUFFIXES:
            for path in sorted(glob.iglob(os.path.join(directory, "**", f"*.{suffix}"), recursive=True)):
                try:
                    font = TTFont(path, fontNumber=0, lazy=True)
                    name = font["name"]
                    family = name.getDebugName(1)
                    style = name.getDebugName(2) or ""
                    font.close()
                except Exception:  # a font directory collects broken and exotic files over the years
                    continue
                if family:
                    found.append((family, style, path))
    return tuple(found)


@functools.cache
def families() -> dict[str, str]:
    """Every installed family, mapped to the file holding its regular cut.

    A family usually spans several files (regular, bold, italic). Only the upright regular one is kept
    here; :func:`faces` has the others.
    """
    found: dict[str, tuple[int, str]] = {}
    for family, style, path in _scan():
        rank = _rank(style)
        if family not in found or rank < found[family][0]:
            found[family] = (rank, path)
    return {family: path for family, (_, path) in sorted(found.items())}


def _face(style: str) -> tuple[bool, bool] | None:
    """``(bold, italic)`` for one of the four basic cuts, ``None`` for anything else (light, condensed…)."""
    words = style.lower().replace("bolditalic", "bold italic").replace("-", " ").split()
    italic = any(word in ("italic", "oblique") for word in words)
    rest = [word for word in words if word not in ("italic", "oblique")]
    if not rest or (len(rest) == 1 and rest[0] in _REGULAR):
        return False, italic
    if rest == ["bold"]:
        return True, italic
    return None


@functools.cache
def faces() -> dict[str, dict[tuple[bool, bool], str]]:
    """Every installed family, mapped from ``(bold, italic)`` to the file holding that cut.

    Only real files: a family without a bold file has no bold here, and nothing is emboldened by hand. A
    synthetic bold would burn differently from what the font's designer drew, and the vendor software
    does not make one either.
    """
    table: dict[str, dict[tuple[bool, bool], str]] = {}
    regular = families()
    for family, style, path in _scan():
        face = _face(style)
        if face is not None:
            table.setdefault(family, {}).setdefault(face, path)
    for family, path in regular.items():
        # The regular cut is the one families() chose, so both tables agree on what "the font" is.
        table.setdefault(family, {})[(False, False)] = path
    return table


def face_of(path: str) -> tuple[str, bool, bool] | None:
    """``(family, bold, italic)`` of a font file, or ``None`` if it is not one of the cuts :func:`faces` knows."""
    for family, cuts in faces().items():
        for (bold, italic), candidate in cuts.items():
            if candidate == path:
                return family, bold, italic
    return None


def resolve(family: str) -> str | None:
    """The family name :func:`faces` files ``family`` under, resolving Qt's alias families."""
    table = families()
    if family in table:
        return family
    real = QFontInfo(QFont(family)).family()
    return real if real in table else None


def path_for(family: str) -> str | None:
    """The font file for ``family``, or ``None`` if the system has no file we could read.

    Qt hands out alias families — a font selector starts on "Sans Serif", which is not a font but a
    promise. Those are resolved through Qt's own matching, otherwise the text tool refuses to work on
    exactly the family it offered by default.
    """
    real = resolve(family)
    return None if real is None else families()[real]
