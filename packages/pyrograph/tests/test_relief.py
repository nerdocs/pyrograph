"""Deep engraving: depth maps cut in slices, with the head stepping down between them."""

import io
import os

import numpy as np
import pytest
from PIL import Image

from laserpecker.device import LaserPecker
from laserpecker.gcode import lift_gcode
from laserpecker.transport import MockTransport
from pyrograph.devices import LaserPeckerDevice
from pyrograph.document import Document, ImageObject, LaserParams, Layer, PathObject, Path, Transform
from pyrograph.job import is_relief, render_image, wants_raster
from pyrograph.relief import build_relief_job, relief_depths, scan_runs



@pytest.fixture(scope="module")
def app():
    """For the device worker, a QObject that runs the job's wait loop through Qt's event processing."""
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _posterised(levels: int) -> list[int]:
    """The greys GIMP's Posterize gives for ``levels`` levels, white first: ``round(k × 255 / (levels − 1))``."""
    return [round(k * 255 / (levels - 1)) for k in range(levels - 1, -1, -1)]


def _png(pixels: list[list[int]]) -> bytes:
    image = Image.fromarray(np.array(pixels, dtype=np.uint8), "L")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _relief_document(pixels, dpi=254.0, at=(50.0, 50.0), **params) -> Document:
    """The image placed one pixel per dot, so its pixels are the job's pixels."""
    height, width = len(pixels), len(pixels[0])
    pitch = 25.4 / dpi
    image = ImageObject(
        data=_png(pixels),
        width_mm=width * pitch,
        height_mm=height * pitch,
        mode="greyscale",
        transform=Transform.translate(*at),
    )
    params = LaserParams(dpi=dpi, burn_as="relief", **params)
    return Document(layers=[Layer(name="relief", params=params, objects=[image])])


# ---------------------------------------------------------------- which pixels each slice cuts


def test_thresholds_are_spread_evenly_from_white_to_black():
    """LightBurn's rule: black is cut by every slice, mid grey by half, white by none."""
    depths = relief_depths(np.array([[255, 191, 128, 64, 0]]), slices=4)[0]
    assert list(depths) == [0, 1, 2, 3, 4]


@pytest.mark.parametrize("slices", [1, 2, 5, 8, 16, 100, 254])
def test_an_image_posterised_to_slices_plus_one_levels_gets_one_level_per_slice(slices):
    greys = _posterised(slices + 1)
    assert list(relief_depths(np.array([greys]), slices)[0]) == list(range(slices + 1))


def test_with_more_slices_than_grey_steps_each_step_gets_several():
    depths = relief_depths(np.array([[255, 254, 253, 0]]), slices=510)[0]
    assert list(depths) == [0, 2, 4, 510]


def test_slices_shrink_from_the_largest_so_each_cuts_at_the_focus():
    job = build_relief_job(_relief_document([_posterised(5)], relief_slices=4), 0)
    masks = [job.depths > index for index in range(job.count)]
    assert [int(mask.sum()) for mask in masks] == [4, 3, 2, 1]
    assert all((inner <= outer).all() for outer, inner in zip(masks, masks[1:])), "a slice reaches past the one before"


def test_slices_past_the_darkest_grey_are_left_out():
    """Ten slices, but the darkest grey here is only cut by four: the other six would be empty."""
    job = build_relief_job(_relief_document([[255, 230, 128]], relief_slices=10), 0)
    assert job.count == 5
    job = build_relief_job(_relief_document([[255, 204, 153]], relief_slices=10), 0)
    assert job.count == 4


def test_a_depth_map_keeps_its_greys_unless_its_levels_are_changed():
    """Brightness and contrast at 0 leave a prepared depth map exactly as it is; moved, they deepen or
    flatten it like any other image's tones."""
    greys = [[255, 230, 200, 128, 64, 0]]
    document = _relief_document(greys, relief_slices=10)
    assert (build_relief_job(document, 0).depths == relief_depths(np.array(greys), 10)).all()
    document.layers[0].objects[0].brightness = -40.0
    as_prepared = relief_depths(np.array(greys), 10)
    darker = build_relief_job(document, 0).depths
    assert (darker >= as_prepared).all() and darker.sum() > as_prepared.sum()


def test_a_dithered_image_on_a_relief_layer_is_cut_to_full_depth_where_it_has_dots():
    """Every image mode works on every kind of layer: dots are black, so they are cut by every slice."""
    document = _relief_document([[128] * 20] * 20, relief_slices=4)
    document.layers[0].objects[0].mode = "dither"
    depths = build_relief_job(document, 0).depths
    assert set(np.unique(depths)) == {0, 4}


def test_a_shape_on_a_relief_layer_is_cut_at_full_depth():
    document = _relief_document([[255] * 20] * 20, relief_slices=5)
    square = PathObject(path=Path.rect(0, 0, 1, 1), fill=True, transform=Transform.translate(50.5, 50.5))
    document.layers[0].objects.append(square)
    job = build_relief_job(document, 0)
    assert job.count == 5 and (job.depths[5:15, 5:15] == 5).all()


def test_a_relief_layer_is_neither_raster_nor_vector():
    layer = _relief_document([[0]]).layers[0]
    assert is_relief(layer) and not wants_raster(layer)
    layer.params.burn_as = "auto"
    assert not is_relief(layer) and wants_raster(layer), "the layer, not its image, makes it a relief"


def test_a_relief_image_is_resampled_without_inventing_depths():
    obj = _relief_document([[0, 255]]).layers[0].objects[0]
    obj.width_mm, obj.height_mm = 2.0, 0.1  # ten dots per source pixel
    _x, _y, grey = render_image(obj, obj.bounds(), 254.0)
    assert list(grey.tobytes()) == [0] * 10 + [255] * 10


# ---------------------------------------------------------------- scan lines


def _covered(runs, shape) -> np.ndarray:
    """Which pixels the runs pass through the centre of (for lines along the pixel grid)."""
    covered = np.zeros(shape, dtype=bool)
    for (x0, y0), (x1, y1) in runs:
        if abs(y0 - y1) < 1e-9:  # horizontal
            row = int(y0)
            covered[row, int(round(min(x0, x1))) : int(round(max(x0, x1)))] = True
        else:  # vertical
            column = int(x0)
            covered[int(round(min(y0, y1))) : int(round(max(y0, y1))), column] = True
    return covered


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
def test_scan_lines_along_the_grid_cover_exactly_the_mask(angle):
    rng = np.random.default_rng(3)
    mask = rng.random((9, 13)) > 0.5
    runs = scan_runs(mask, angle)
    assert (_covered(runs, mask.shape) == mask).all()


def test_scan_lines_run_to_and_fro():
    mask = np.ones((3, 4), dtype=bool)
    runs = scan_runs(mask, 0)
    assert runs == [((0.0, 0.5), (4.0, 0.5)), ((4.0, 1.5), (0.0, 1.5)), ((0.0, 2.5), (4.0, 2.5))]


def test_a_diagonal_scan_samples_every_pixel_of_a_filled_mask():
    """At 45° the samples fall between pixel centres; a solid block must still be burnt all over, with no
    line further than one pixel from the next."""
    mask = np.ones((20, 20), dtype=bool)
    runs = scan_runs(mask, 45)
    assert runs
    offsets = sorted({round(-x0 * np.sin(np.pi / 4) + y0 * np.cos(np.pi / 4), 6) for (x0, y0), _ in runs})
    assert max(b - a for a, b in zip(offsets, offsets[1:])) == pytest.approx(1.0)


@pytest.mark.parametrize("angle", [0, 30, 90, 200])
def test_scanning_a_band_of_lines_at_a_time_changes_nothing(angle, monkeypatch):
    """The lines are worked through in bands to keep memory down; where a band ends must not show, not
    even in which way the next line runs."""
    import pyrograph.relief as relief

    mask = np.random.default_rng(5).random((23, 17)) > 0.4
    whole = scan_runs(mask, angle)
    for band in (1, 7):
        monkeypatch.setattr(relief, "_BAND_SAMPLES", band)
        assert scan_runs(mask, angle) == whole


@pytest.mark.parametrize("lines_before", [0, 1])
def test_a_band_turns_every_other_burning_line_round(lines_before):
    """Lines 0, 2 and 5 of the band burn; which of them run backwards carries on from the bands before, and
    a backward line takes its runs last to first, each end to beginning."""
    from pyrograph.relief import _to_and_fro

    rows = np.array([0, 0, 2, 5, 5])
    first, last = np.array([0.0, 4.0, 1.0, 0.0, 6.0]), np.array([2.0, 5.0, 3.0, 1.0, 8.0])
    rows, first, last, lines = _to_and_fro(rows, first, last, lines_before)
    assert lines == 3
    runs = list(zip(rows.tolist(), first.tolist(), last.tolist()))
    if lines_before == 0:
        assert runs == [(0, 0.0, 2.0), (0, 4.0, 5.0), (2, 3.0, 1.0), (5, 0.0, 1.0), (5, 6.0, 8.0)]
    else:
        assert runs == [(0, 5.0, 4.0), (0, 2.0, 0.0), (2, 1.0, 3.0), (5, 8.0, 6.0), (5, 1.0, 0.0)]


@pytest.mark.parametrize("angle", [0, 30, 45, 90, 135, 200, 315])
def test_no_scan_line_leaves_the_mask_box(angle):
    """The job's header claims the image's box; the machine checks the bed against that alone."""
    mask = np.ones((7, 11), dtype=bool)
    for (x0, y0), (x1, y1) in scan_runs(mask, angle):
        for x, y in ((x0, y0), (x1, y1)):
            assert -1e-9 <= x <= 11 + 1e-9 and -1e-9 <= y <= 7 + 1e-9


def test_the_scan_turns_by_the_angle_step_from_slice_to_slice():
    job = build_relief_job(_relief_document([[0] * 10] * 10, relief_slices=3, slice_angle_step=90), 0)
    first, second = job.slice(0).polylines[0], job.slice(1).polylines[0]
    assert first[0].y == pytest.approx(first[1].y), "slice 1 runs along x"
    assert second[0].x == pytest.approx(second[1].x), "slice 2 runs along y"


def test_slices_are_placed_where_the_image_is():
    job = build_relief_job(_relief_document([[0, 0], [0, 0]], dpi=254.0, at=(30.0, 40.0)), 0)
    points = [p for line in job.slice(0).polylines for p in line]
    assert min(p.x for p in points) == pytest.approx(30.0) and max(p.x for p in points) == pytest.approx(30.2)
    assert {round(p.y, 6) for p in points} == {40.05, 40.15}


# ---------------------------------------------------------------- the head's moves


def test_the_head_steps_down_after_each_slice_and_back_up_after_the_last():
    job = build_relief_job(_relief_document([_posterised(4)], relief_slices=3, slice_height_mm=0.05), 0)
    assert [job.slice(index).z_after_mm for index in range(job.count)] == [-0.05, -0.05, 0.1]
    assert [job.lowered_mm(done) for done in range(job.count + 1)] == [0.0, 0.05, 0.1, 0.0]


def test_at_slice_height_zero_the_head_stays_where_it_is():
    job = build_relief_job(_relief_document([_posterised(4)], relief_slices=3, slice_height_mm=0.0), 0)
    assert [job.slice(index).z_after_mm for index in range(job.count)] == [0.0, 0.0, 0.0]
    assert [job.lowered_mm(done) for done in range(job.count + 1)] == [0.0] * 4
    device = _lp5()
    device.run(job.slice(2), name="relief")
    assert device.driver.transport.uploads[-1][64:].decode().endswith("M05\nM5 S0\nM2\n"), "no lift move"


def test_passes_are_passes_when_the_head_stays():
    from laserpecker.protocol import Func

    device = _lp5()
    job = build_relief_job(_relief_document([[0]], passes=3, slice_height_mm=0.0, relief_slices=2), 0)
    device.run(job.slice(0))
    start = [frame for frame in device.driver.transport.commands if frame[3] == Func.PRINT][-1]
    assert start[4:][12] == 3, "print start's repeat count"


def test_the_slice_height_is_whole_lift_steps():
    job = build_relief_job(_relief_document([[0]], slice_height_mm=0.004, relief_slices=2), 0)
    assert job.step_mm == pytest.approx(0.01)


def test_lift_lines_match_design_space():
    assert lift_gcode(-0.01) == "M3021 S0.01\nM5 S0\n"
    assert lift_gcode(2.55, end=True) == "M3020 S2.55\nM5 S0\nM2\n"
    assert lift_gcode(0.0, end=True) == "M5 S0\nM2\n", "one slice: nothing to lift"


# ---------------------------------------------------------------- on the machine


def _lp5() -> LaserPeckerDevice:
    return LaserPeckerDevice(LaserPecker(MockTransport(sw_version=800)))


def test_a_slice_goes_as_a_g_code_file_ending_with_the_lift_move():
    device = _lp5()
    job = build_relief_job(_relief_document([[0, 0], [0, 0]], relief_slices=2, slice_height_mm=0.02), 0)
    device.run(job.slice(0), name="relief")
    upload = device.driver.transport.uploads[-1]
    assert upload[0] == 0x20
    text = upload[64:].decode()
    assert "M3042 S0.01" in text and text.endswith("M05\nM3021 S0.02\nM5 S0\n")
    device.run(job.slice(1), name="relief")
    assert device.driver.transport.uploads[-1][64:].decode().endswith("M3020 S0.02\nM5 S0\nM2\n")


def test_a_relief_slice_is_burnt_once():
    """Print start's repeat count repeats the whole file, lift move included: a second pass would step down
    twice."""
    device = _lp5()
    job = build_relief_job(_relief_document([[0]], passes=2), 0)
    with pytest.raises(ValueError, match="passes to 1, or its slice height to 0"):
        device.run(job.slice(0))


def test_an_lp2_cannot_engrave_in_relief():
    device = LaserPeckerDevice(LaserPecker(MockTransport()))
    assert not device.profile.relief
    with pytest.raises(ValueError, match="relief"):
        device.run(build_relief_job(_relief_document([[0]]), 0).slice(0))


def test_the_worker_burns_every_slice_in_turn(app):
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = _lp5()
    labels: list[str] = []
    worker.progress.connect(lambda label, _percent: labels.append(label))
    worker.failed.connect(lambda message: pytest.fail(message))
    worker.engrave(_relief_document([_posterised(3)], relief_slices=2, slice_height_mm=0.01), "test")
    uploads = [upload[64:].decode() for upload in worker.device.driver.transport.uploads]
    assert len(uploads) == 2
    assert uploads[0].endswith("M3021 S0.01\nM5 S0\n") and uploads[1].endswith("M3020 S0.01\nM5 S0\nM2\n")
    for slice_label in ("engraving relief, slice 1 of 2", "engraving relief, slice 2 of 2"):
        assert any(label.startswith(slice_label) for label in labels), labels


def _relief_worker(fail_on: int | None = None, abort_on: int | None = None):
    """A worker on a mock LP5 whose ``fail_on``-th upload fails, or whose ``abort_on``-th is aborted from the
    panel as it goes out; with what it warns of, and the slice it says to start at next."""
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = _lp5()
    worker.warnings, worker.resumes = [], []
    worker.warned.connect(worker.warnings.append)
    worker.resume_slice.connect(worker.resumes.append)
    run = worker.device.run
    calls = {"n": 0}

    def run_once(job, name="", progress=None):
        calls["n"] += 1
        if calls["n"] == fail_on:
            raise RuntimeError("device did not acknowledge the upload")
        run(job, name=name, progress=progress)
        if calls["n"] == abort_on:
            worker.abort()

    worker.device.run = run_once
    return worker


def _sent(worker) -> list[str]:
    return [upload[64:].decode() for upload in worker.device.driver.transport.uploads]


def test_a_relief_stopped_by_a_fault_leaves_the_head_where_the_next_slice_burns(app):
    worker = _relief_worker(fail_on=3)
    worker.engrave(_relief_document([_posterised(5)], relief_slices=4, slice_height_mm=0.03), "test")
    assert len(_sent(worker)) == 2 and not any("M3020" in text for text in _sent(worker)), "no lift"
    assert any("2 of 4 slices" in warning and "0.06 mm below" in warning for warning in worker.warnings)
    assert worker.resumes == [3]


def test_a_relief_aborted_from_the_panel_brings_the_head_back_up(app):
    worker = _relief_worker(abort_on=2)
    worker.engrave(_relief_document([_posterised(5)], relief_slices=4, slice_height_mm=0.03), "test")
    assert _sent(worker)[-1] == "G90\nG21\nM3020 S0.03\nM5 S0\nM2\n", "one slice went down 0.03 mm"
    assert any("1 of 4 slices" in warning and "brought back up 0.03" in warning for warning in worker.warnings)
    assert worker.resumes == [1], "the head is back at the top: a new run starts at the top"


def test_a_relief_carries_on_from_the_slice_it_stopped_at(app):
    """Only the slices left go, and the last still lifts the head by every slice, since it starts that far
    down. A flat layer burnt before the relief layer burnt the first time, so it is skipped."""
    worker = _relief_worker()
    worker.failed.connect(lambda message: pytest.fail(message))
    document = _relief_document([_posterised(5)], relief_slices=4, slice_height_mm=0.03)
    flat = PathObject(path=Path.rect(0, 0, 5, 5), fill=True, transform=Transform.translate(20, 20))
    document.layers.insert(0, Layer(name="flat", objects=[flat]))
    worker.engrave(document, "test", 3)
    sent = _sent(worker)
    assert len(sent) == 2, "slices 3 and 4 only, and not the flat layer"
    assert sent[0].endswith("M3021 S0.03\nM5 S0\n") and sent[1].endswith("M3020 S0.09\nM5 S0\nM2\n")
    assert worker.resumes == [1]


def test_a_relief_carried_on_that_stops_again_counts_every_slice_done(app):
    worker = _relief_worker(fail_on=2)
    worker.engrave(_relief_document([_posterised(5)], relief_slices=4, slice_height_mm=0.03), "test", 2)
    assert any("2 of 4 slices" in warning and "0.06 mm below" in warning for warning in worker.warnings)
    assert worker.resumes == [3]


def test_a_start_slice_past_the_last_is_refused_before_anything_burns(app):
    worker = _relief_worker()
    failures = []
    worker.failed.connect(failures.append)
    worker.engrave(_relief_document([_posterised(5)], relief_slices=4), "test", 5)
    assert _sent(worker) == [] and failures == ["relief has 4 slices: it cannot start at slice 5"]


def test_a_machine_without_relief_refuses_the_whole_job_before_anything_burns(app):
    """A flat layer above the relief layer must not burn first and leave the job half done."""
    from pyrograph.gui.device import DeviceWorker

    worker = DeviceWorker()
    worker.device = LaserPeckerDevice(LaserPecker(MockTransport()))  # an LP2: no G-code files, no lift
    failures: list[str] = []
    worker.failed.connect(failures.append)
    document = _relief_document([[0, 128]])
    flat = PathObject(path=Path.rect(0, 0, 5, 5), fill=True, transform=Transform.translate(20, 20))
    document.layers.insert(0, Layer(name="flat", objects=[flat]))
    worker.engrave(document, "test")
    assert worker.device.driver.transport.uploads == [], "nothing may reach the machine"
    assert failures == ["Not engraving: the LaserPecker 2 cannot engrave in relief, and 'relief' is a relief layer"]
