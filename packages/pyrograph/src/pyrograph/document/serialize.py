"""Reading and writing ``.pyg``, pyrograph's native format.

A ``.pyg`` file is a ZIP container::

    project.pyg
    ├── document.svg     geometry — standard SVG, opens in Inkscape
    ├── project.json     layers, laser parameters, object metadata
    └── images/*         the original bitmaps (PNG, JPEG, …), byte for byte

The rule that keeps this useful: **``document.svg`` stays valid SVG on its own.** Nothing laser-specific
goes into it — no custom namespace, no foreign attributes. Everything of ours lives in ``project.json`` and
refers to SVG elements by their ``id``.

That leaves one duplication to be aware of: a ``TextObject`` appears in the SVG as its glyph outline, so
other tools render it correctly, while ``project.json`` keeps the editable text, font and size. On reading,
the JSON wins for text objects and the outline is regenerated.
"""

from __future__ import annotations

import dataclasses
import json
import os
import zipfile
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

from .document import Document
from .geometry import Path, Transform
from .layer import LAYER_COLOURS, LaserParams, Layer
from .objects import DocumentObject, ImageObject, PathObject, TextObject

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

FORMAT = "pyrograph-document"
VERSION = 1

_STROKE = {"fill": "none", "stroke": "#000000"}


@dataclass
class PygLoad:
    """The result of reading a ``.pyg`` file."""

    document: Document
    ignored: list[str] = field(default_factory=list)
    """Laser parameters the file carries but this version does not know, as ``"layer: field"``. The
    document burns without them, so whoever opens it has to be told."""


def _laser_params(data: dict, layer: str, ignored: list[str]) -> LaserParams:
    """Laser parameters from a file, leaving out — and listing in ``ignored`` — fields this version lacks.

    A file saved by a newer PyroGraph may carry parameters added since; leaving them out lets the document
    open instead of failing on the whole file. Fields the file lacks take their defaults, which is how older
    files open in newer versions.
    """
    data = dict(data)
    if data.pop("force_raster", False):  # before a layer could be a relief, raster was a switch
        data.setdefault("burn_as", "raster")
    known = {f.name for f in dataclasses.fields(LaserParams)}
    ignored.extend(f"{layer}: {key}" for key in data if key not in known)
    return LaserParams(**{key: value for key, value in data.items() if key in known})


def _svg_element(obj: DocumentObject, line_width_mm: float) -> ET.Element:
    """Render one object as the SVG element that represents its geometry.

    ``line_width_mm`` is the layer's width, used for objects that do not carry one of their own — the
    SVG has to show *some* width, and showing the one that will actually burn is the useful choice.
    """
    if isinstance(obj, ImageObject):
        element = ET.Element(
            f"{{{SVG_NS}}}image",
            {
                "id": obj.id,
                "x": "0",
                "y": "0",
                "width": repr(obj.width_mm),
                "height": repr(obj.height_mm),
                f"{{{XLINK_NS}}}href": f"images/{obj.id}.{obj.file_extension()}",
            },
        )
    else:
        paint = {"fill": "#000000", "stroke": "none"} if obj.fill else _STROKE
        element = ET.Element(
            f"{{{SVG_NS}}}path",
            {
                "id": obj.id,
                "d": obj.local_path().to_svg_d(),
                "stroke-width": repr(obj.stroke_width_mm or line_width_mm),
                **paint,
            },
        )
    if not obj.transform.is_identity:
        element.set("transform", obj.transform.to_svg())
    return element


def _build_svg(document: Document) -> bytes:
    """The geometry as SVG. The page reaches from the machine's origin to the farthest object, so positions
    stay the machine's own millimetres; the document has no size of its own."""
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    box = document.bounds(hidden=True)
    width, height = (max(box.right, 0.0), max(box.bottom, 0.0)) if box else (0.0, 0.0)
    root = ET.Element(
        f"{{{SVG_NS}}}svg",
        {"width": f"{width}mm", "height": f"{height}mm", "viewBox": f"0 0 {width} {height}"},
    )
    for index, layer in enumerate(document.layers):
        group = ET.SubElement(root, f"{{{SVG_NS}}}g", {"id": f"layer{index}"})
        if not layer.visible:
            group.set("display", "none")
        for obj in layer.objects:
            group.append(_svg_element(obj, layer.params.line_width_mm))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _object_json(obj: DocumentObject) -> dict:
    entry = {"id": obj.id, "name": obj.name, "locked": obj.locked, "fill": obj.fill}
    if obj.stroke_width_mm is not None:
        entry["stroke_width_mm"] = obj.stroke_width_mm
    if isinstance(obj, ImageObject):
        entry["type"] = "image"
        if obj.brightness:
            entry["brightness"] = obj.brightness
        if obj.contrast:
            entry["contrast"] = obj.contrast
        if obj.mode != "dither":
            entry["mode"] = obj.mode
        if obj.threshold != 128:
            entry["threshold"] = obj.threshold
    elif isinstance(obj, TextObject):
        entry.update(type="text", text=obj.text, font=obj.font_path, size_mm=obj.size_mm)
        if obj.letter_spacing_mm:
            entry["letter_spacing_mm"] = obj.letter_spacing_mm
        if obj.weight is not None:
            entry["weight"] = obj.weight
        if obj.slant_deg:
            entry["slant_deg"] = obj.slant_deg
    elif isinstance(obj, PathObject):
        entry["type"] = "path"
    else:
        raise TypeError(f"cannot serialise {type(obj).__name__}")
    return entry


def _build_json(document: Document) -> bytes:
    data = {
        "format": FORMAT,
        "version": VERSION,
        "layers": [
            {
                "name": layer.name,
                "visible": layer.visible,
                "colour": layer.colour,
                "params": vars(layer.params),
                "objects": [_object_json(obj) for obj in layer.objects],
            }
            for layer in document.layers
        ],
    }
    return json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")


def save_pyg(document: Document, path: str | os.PathLike) -> None:
    """Write ``document`` to a ``.pyg`` container."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("document.svg", _build_svg(document))
        archive.writestr("project.json", _build_json(document))
        for obj in document.objects():
            if isinstance(obj, ImageObject):
                archive.writestr(f"images/{obj.id}.{obj.file_extension()}", obj.data)


def _read_object(entry: dict, element: ET.Element, archive: zipfile.ZipFile) -> DocumentObject:
    transform = Transform.from_svg(element.get("transform", "matrix(1 0 0 1 0 0)"))
    common = {
        "id": entry["id"],
        "name": entry.get("name", ""),
        "locked": entry.get("locked", False),
        "transform": transform,
        "stroke_width_mm": entry.get("stroke_width_mm"),
        "fill": entry.get("fill", False),
    }
    kind = entry["type"]
    if kind == "image":
        # Older files always used .png; newer ones keep the image's own format and say so in the SVG.
        href = element.get(f"{{{XLINK_NS}}}href") or f"images/{entry['id']}.png"
        try:
            data = archive.read(href)
        except KeyError:
            raise ValueError(
                f"image {entry['id']!r} is missing: the document refers to {href!r}, which is not in the file"
            ) from None
        return ImageObject(
            **common,
            data=data,
            width_mm=float(element.get("width", "0")),
            height_mm=float(element.get("height", "0")),
            brightness=entry.get("brightness", 0.0),
            contrast=entry.get("contrast", 0.0),
            mode=entry.get("mode", "dither"),
            threshold=entry.get("threshold", 128),
        )
    if kind == "text":
        # The SVG holds the outline for other tools; the editable source comes from the JSON.
        return TextObject(
            **common,
            text=entry["text"],
            font_path=entry["font"],
            size_mm=entry["size_mm"],
            letter_spacing_mm=entry.get("letter_spacing_mm", 0.0),
            weight=entry.get("weight"),
            slant_deg=entry.get("slant_deg", 0.0),
        )
    if kind == "path":
        return PathObject(**common, path=Path.from_svg_d(element.get("d", "")))
    raise ValueError(f"unknown object type: {kind!r}")


def load_pyg(path: str | os.PathLike) -> PygLoad:
    """Read a ``.pyg`` container back into a document."""
    with zipfile.ZipFile(path) as archive:
        data = json.loads(archive.read("project.json"))
        if data.get("format") != FORMAT:
            raise ValueError("not a PyroGraph document")
        if data.get("version") != VERSION:
            raise ValueError(f"unsupported document version: {data.get('version')}")
        root = ET.fromstring(archive.read("document.svg"))
        elements = {e.get("id"): e for e in root.iter() if e.get("id")}

        ignored: list[str] = []
        layers = [
            Layer(
                name=layer["name"],
                visible=layer["visible"],
                colour=layer.get("colour", LAYER_COLOURS[0]),
                params=_laser_params(layer["params"], layer["name"], ignored),
                objects=[_read_object(entry, elements[entry["id"]], archive) for entry in layer["objects"]],
            )
            for layer in data["layers"]
        ]
    return PygLoad(Document(layers=layers), ignored)
