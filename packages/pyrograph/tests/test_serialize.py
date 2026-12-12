"""The ``.pyg`` container: lossless round trip, and an SVG that stands on its own."""

import zipfile
from xml.etree import ElementTree as ET

import pytest

from pyrograph.document import (
    Document,
    LaserParams,
    Layer,
    Path,
    PathObject,
    TextObject,
    Transform,
    load_pyg,
    save_pyg,
)
from pyrograph.document.serialize import SVG_NS


def test_round_trip_keeps_paths_and_images_identical(tmp_path, sample_objects):
    document = Document(
        layers=[
            Layer(name="cut", params=LaserParams(power=80, dpi=508.0), objects=list(sample_objects)),
            Layer(name="hidden", visible=False),
        ],
    )
    path = tmp_path / "project.pyg"
    save_pyg(document, path)
    assert load_pyg(path).document == document


def test_round_trip_keeps_text_editable(tmp_path, font_path):
    text = TextObject(id="otext", text="Hallo", font_path=font_path, size_mm=8.0)
    document = Document(layers=[Layer(objects=[text])])
    path = tmp_path / "text.pyg"
    save_pyg(document, path)

    loaded = load_pyg(path).document
    assert loaded == document
    assert loaded.object("otext").text == "Hallo"


def test_document_svg_parses_on_its_own(tmp_path, sample_objects):
    document = Document(layers=[Layer(objects=sample_objects)])
    path = tmp_path / "project.pyg"
    save_pyg(document, path)

    with zipfile.ZipFile(path) as archive:
        assert "images/oimage.png" in archive.namelist()
        root = ET.fromstring(archive.read("document.svg"))

    assert root.tag == f"{{{SVG_NS}}}svg"
    # From the machine's origin to the farthest object: the image ends at (50, 15).
    assert root.get("viewBox") == "0 0 50.0 15.0"
    # Nothing of ours leaks into the geometry: no foreign namespace beyond SVG and xlink.
    tags = {element.tag for element in root.iter()}
    assert all(tag.startswith(f"{{{SVG_NS}}}") for tag in tags)


def test_transforms_are_written_only_when_they_do_something(tmp_path):
    document = Document(
        layers=[
            Layer(
                objects=[
                    PathObject(id="oplain", path=Path.rect(0, 0, 1, 1)),
                    PathObject(id="omoved", path=Path.rect(0, 0, 1, 1), transform=Transform.translate(5, 5)),
                ]
            )
        ]
    )
    path = tmp_path / "project.pyg"
    save_pyg(document, path)

    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("document.svg"))
    elements = {e.get("id"): e for e in root.iter() if e.get("id")}
    assert elements["oplain"].get("transform") is None
    assert elements["omoved"].get("transform") == "matrix(1.0 0.0 0.0 1.0 5.0 5.0)"


def test_an_objects_own_stroke_width_survives_the_round_trip(tmp_path):
    thick = PathObject(id="othick", path=Path.rect(0, 0, 10, 10), stroke_width_mm=0.53)
    thin = PathObject(id="othin", path=Path.rect(0, 0, 5, 5))
    document = Document(layers=[Layer(objects=[thick, thin])])
    path = tmp_path / "widths.pyg"
    save_pyg(document, path)

    loaded = load_pyg(path).document
    assert loaded == document
    assert loaded.object("othick").stroke_width_mm == 0.53
    assert loaded.object("othin").stroke_width_mm is None


def test_the_svg_shows_the_width_that_will_burn(tmp_path):
    document = Document(
        layers=[
            Layer(
                params=LaserParams(line_width_mm=0.2),
                objects=[
                    PathObject(id="oown", path=Path.rect(0, 0, 1, 1), stroke_width_mm=0.5),
                    PathObject(id="olayer", path=Path.rect(0, 0, 1, 1)),
                ],
            )
        ]
    )
    path = tmp_path / "widths.pyg"
    save_pyg(document, path)

    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("document.svg"))
    elements = {e.get("id"): e for e in root.iter() if e.get("id")}
    assert elements["oown"].get("stroke-width") == "0.5"
    assert elements["olayer"].get("stroke-width") == "0.2"


def test_the_laser_and_its_frequency_are_saved(tmp_path):
    document = Document(layers=[Layer(params=LaserParams(laser_nm=1064, frequency_khz=45))])
    path = tmp_path / "ir.pyg"
    save_pyg(document, path)
    assert load_pyg(path).document.layers[0].params == document.layers[0].params


def test_a_file_from_before_laser_choice_opens_on_the_blue_laser(tmp_path):
    """Older files have no laser fields; they were all burnt with the 450 nm laser."""
    import json
    import zipfile

    path = tmp_path / "old.pyg"
    save_pyg(Document(), path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    project = json.loads(entries["project.json"])
    for layer in project["layers"]:
        del layer["params"]["laser_nm"], layer["params"]["frequency_khz"]
    entries["project.json"] = json.dumps(project).encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)

    params = load_pyg(path).document.layers[0].params
    assert (params.laser_nm, params.frequency_khz) == (450, 26)


def test_a_file_from_a_newer_version_still_opens(tmp_path):
    """Parameters added after this version are dropped and named, not a reason to refuse the document."""
    import json
    import zipfile

    path = tmp_path / "newer.pyg"
    save_pyg(Document(layers=[Layer(params=LaserParams(power=42))]), path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    project = json.loads(entries["project.json"])
    project["layers"][0]["params"]["air_assist"] = True  # something this version has never heard of
    entries["project.json"] = json.dumps(project).encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)

    result = load_pyg(path)
    assert result.document.layers[0].params.power == 42
    assert result.ignored == ["Layer: air_assist"]



def test_a_layer_forced_to_raster_before_burn_as_opens_as_raster(tmp_path):
    """``force_raster`` became ``burn_as``: an older file's switch is kept, not dropped as unknown."""
    import json
    import zipfile

    path = tmp_path / "older.pyg"
    save_pyg(Document(layers=[Layer(), Layer(name="Forced")]), path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    project = json.loads(entries["project.json"])
    for layer, forced in zip(project["layers"], (False, True)):
        del layer["params"]["burn_as"]
        layer["params"]["force_raster"] = forced
    entries["project.json"] = json.dumps(project).encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)

    result = load_pyg(path)
    assert [layer.params.burn_as for layer in result.document.layers] == ["auto", "raster"]
    assert result.ignored == []

def test_round_trip_keeps_layer_colours_and_letter_spacing(tmp_path, font_path):
    text = TextObject(id="otext", text="Hi", font_path=font_path, letter_spacing_mm=1.5)
    document = Document(layers=[Layer(name="a", objects=[text]), Layer(name="b", colour="#2f9e44")])
    save_pyg(document, tmp_path / "c.pyg")
    loaded = load_pyg(tmp_path / "c.pyg").document
    assert [layer.colour for layer in loaded.layers] == ["#101010", "#2f9e44"]
    assert loaded.object("otext").letter_spacing_mm == 1.5


def test_round_trip_keeps_text_weight_and_slant(tmp_path, font_path):
    heavy = TextObject(id="oheavy", text="Hi", font_path=font_path, weight=650.0, slant_deg=-8.0)
    plain = TextObject(id="oplain", text="Hi", font_path=font_path)
    save_pyg(Document(layers=[Layer(objects=[heavy, plain])]), tmp_path / "w.pyg")
    loaded = load_pyg(tmp_path / "w.pyg").document
    assert (loaded.object("oheavy").weight, loaded.object("oheavy").slant_deg) == (650.0, -8.0)
    assert (loaded.object("oplain").weight, loaded.object("oplain").slant_deg) == (None, 0.0)


def test_missing_image_file_names_object_and_path(tmp_path, sample_objects):
    path = tmp_path / "broken.pyg"
    save_pyg(Document(layers=[Layer(objects=list(sample_objects))]), path)
    broken = tmp_path / "without-image.pyg"
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(broken, "w") as target:
        for item in source.infolist():
            if not item.filename.startswith("images/"):
                target.writestr(item, source.read(item))

    with pytest.raises(ValueError, match=r"image 'oimage' is missing: .*'images/oimage\.png'"):
        load_pyg(broken)
