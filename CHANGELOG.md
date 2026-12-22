# Changelog

## 0.3.0 — 2026-12-22

- Frame shapes: a small menu beside *Frame* chooses what it traces on the bounding box — the box (still the
  default, and not remembered between runs), its centre point (LDS' "Center point", a 0.1 mm dot), or the
  largest circle inside it, for lining up coins and other round work. The galvo draws all three with its
  pointer; on a LaserPecker the box and centre go as rectangle previews. The LP5 draws the circle as a
  solid line, uploaded as a path file (`0x30`) and previewed (`0x02` state 1), as LDS' own vector preview
  does. That needs the engraver's Outline Preview setting on, so a circle frame switches it on if it is
  off and says so. The LP2 has no circle. The CLI's `frame` takes `--shape box|centre|circle|outline`. A
  frame that leaves the bed is refused, in the window and on the command line, as Engrave refuses it.
- Outline frame: a fourth frame shape traces the design itself, every shape and text along its outline and
  every image as its box, as LDS' vector preview does, over the whole document. On the LP5 it is one path
  file, traced like the circle; the galvo draws it with its pointer. Not offered on the LP2. A design with
  nothing that has an outline is refused with "nothing to trace".
- LaserPecker driver: path files (`0x30`), byte-identical to LDS' `svg_to_points_wasm`
  (`protocol.path_payload`, `path_header`), file preview (`preview_file`, `LaserPecker.preview_path`),
  `LaserPecker.set_outline_preview`, and the multi-rectangle preview (`preview_rects`, traced on an LP5 but
  not used by the application).
- LaserPecker driver: `has_file` (query state 10, which an LP5 answers) and `delete_file` (`0x05` state 6),
  both run on an LP5. A previewed path file the device already holds isn't uploaded again. A file header's
  name has the characters FAT can't hold replaced, since an LP5 names the stored file after it. An LP5
  needs no cleaning up: it keeps its last 399 files and drops the oldest itself.
- LaserPecker driver: an upload waits for the device's file acknowledgement, skipping any other frame that
  arrives meanwhile instead of taking it for a refusal. A failed upload now says whether nothing came back
  in 60 s or the device refused the file at its end (with its reply), and names any other frames received.
- Layer management: add, delete, reorder, rename and recolour layers in the layer panel, all undoable. The
  list is the job, burned top to bottom; a new layer copies the selected layer's settings. Each layer has a
  colour the canvas draws its objects in (saved in `project.json`; the SVG stays black).
- Resizing a shape no longer changes its stroke width, with the handles or the properties panel, matching
  Design Space; the drag preview no longer thickens the line on screen either.
- An unfilled shape is picked by its outline (within a few pixels), so it no longer hides what lies under
  it; a selection can be dragged from anywhere inside its box. Filled areas are drawn see-through.
- Properties panel: the selection's position and size typed in millimetres (scaled about its top-left
  corner, proportions optional), its layer, fill and outline width. For a text: content, font, bold/italic
  (the family's real bold and italic files; the Weight slider below covers synthetic weights) and letter
  spacing (`TextObject.letter_spacing_mm`).
- Number fields in the layer and properties panels apply themselves half a second after the last change:
  the arrow buttons work without Enter, and a burst of clicks is one undo step.
- "Lock proportions" (properties panel, on by default) also governs the canvas scale handles, edge handles
  included; Shift while dragging a handle does the opposite for that drag.
- Text is shaped and drawn by HarfBuzz: kerning and ligatures now apply, so kerned pairs sit closer than
  before. A Weight slider (100–900) draws a variable font at its real weight and emboldens or thins any
  other font synthetically; a Slant field leans it. Glyph overlaps are merged (skia-pathops), so variable
  fonts and heavy weights no longer burn holes where a glyph's pieces overlap. New dependencies:
  `uharfbuzz`, `skia-pathops`.
- A middle-button drag pans the canvas in every tool. Each tool has a key: V select, H pan, L line,
  R rectangle, E ellipse, P polyline, G polygon, T text, Q QR code, B barcode (shown in the tooltips).
- Vector engraving on the LP5: a layer of shapes and text is traced, with fills hatched, and sent the way
  Design Space sends vectors, as a G-code file (`0x20`) plus print start. The G-code follows LDS' own
  `svg2gcode` output line for line, with a 0.01 mm grid added (`M3042`). A layer holding an image is
  raster, and any layer can be forced to raster; the layer list and panel say which each layer is.
  Paths are ordered nearest-neighbour. Verified on an LP5 with the blue laser: a 5 mm square lands
  exactly on its frame (a file's coordinates are the device's own, with no G-code offset), the outline
  of the best area and a centre mark burn where drawn, and print start's speed sets the burn speed.
- Laser alignment for machines with two lasers: where the IR spot lands relative to the blue frame, entered
  in mm in the device panel, remembered per machine (by the name it reports, e.g. `LP5-CE4B32`), and
  cancelled by shifting that laser's jobs, raster and vector alike. Framing is the reference and is not
  shifted. Measured on an LP5: IR 0.22 mm left of blue, the same across the bed; entering X −0.22 lines
  the two lasers up exactly.
- Union, Subtract, Intersect and Exclude in the Modify menu (Inkscape's keys), done with Skia so curves stay
  curves. Subtract cuts the bottom shape with everything above it: knockout text is a plate minus its text.
  The result takes the bottom shape's place and settings; text becomes outlines after a warning; bitmaps
  and open lines are refused. One undo step.
- Speed and depth say which one counts. On a vector layer, speed "from depth" (formerly "device default")
  lets the machine pick the speed from depth with its own curve, as Design Space does, and the LP5's curve
  is shown beside depth (≈ 3457 mm/s at depth 10); any other speed greys depth out. On an LP5 raster layer
  speed is not offered, because the firmware burns a bitmap dot by dot and only depth (the dwell on each
  dot, depth × 20 µs) counts. The LP2 does the same (firmware 3.16 never reads print start's speed), so it
  behaves identically. Speed goes up to 10 000 mm/s, the range the LP5's own curve covers.
- A layer burning more than one pass says which pass is running ("engraving Logo, pass 2 of 3"), and its
  progress bar covers the whole layer instead of filling up again every pass. From the LP5's status byte
  18, measured: the pass that is burning, counting from 1, while the percentage restarts each pass. The
  mock device counts passes the same way.
- Vector jobs always send their header at 1K (254 dpi). A layer switched back from raster kept its raster
  resolution, hidden on a vector layer, and an LP5 given the same job with an 8K (1270 dpi) header ran
  its passes without firing at all. Confirmed on the machine both ways.
- The wheel zooms around the pointer. It used Qt's anchor, which tracks the mouse only through Qt's own
  handling, which the tools bypass, so it zoomed around a stale point, usually a corner. The canvas now
  extends a bed's size beyond the bed so the view can always scroll to keep the pointer's spot in place,
  and Fit to window fits the bed itself.
- Layers open to list their objects. Selecting one there selects it on the canvas and the other way round;
  objects can be moved up and down their layer, dragged into another layer, renamed and deleted from the
  list, and layers can be dragged into a new order.
- LP5 safe zone: the canvas draws LDS' "optimal laser engraving area" (the best area with rounded
  corners, where the beam can't reach the bed) instead of the plain rectangle, and framing outside it
  says so in the status bar, as LDS does, without refusing.
- Vector jobs show the pass and the time elapsed instead of a percentage: on an LP5 the percentage of a
  G-code file is the firmware's place in the file, 87–93 % within half a second.
- A job the machine holds is shown as paused, with the pause button following it, as in LDS: an LP5 holds
  a job it refuses to start and never resumes it by itself. A block (guard open, fan out) must hold for
  three polls before a job is refused or stopped, since an LP5 reports a stale error 1 for a poll or two
  after a frame or a job. `wait_until_done` stops a held job with an error instead of waiting forever.
- Vector header comment corrected: an 8K header fails because the LP5 reads the box as 0.1 mm and refuses
  anything past 1600 (error 6), not for an unknown reason.
- Abort works: the button raised "native Qt signal instance 'abort_requested' is not callable" and never
  reached the worker (it was passed as `clicked=`, which PySide calls).
- Quitting during a job asks, then stops the job before closing. A watchdog process stops the engraver if
  PyroGraph crashes or is killed while connected over USB.
- Import Image: PNG, JPEG, BMP, WebP, GIF and TIFF, kept byte for byte in the `.pyg` in their own format.
  Sized from the file's DPI where that fits, otherwise 50 mm; centred in the best area; on a layer of its
  own unless the current one holds only images. EXIF rotation and transparency (as white) are respected.
- Brightness and contrast per image, in the properties panel, saved with the document and undoable.
- On a raster layer the canvas draws images as the dots they will burn, at the layer's resolution, using
  the job's own rendering: what the canvas shows is what is sent.
- Dithering is Pillow's Floyd–Steinberg everywhere (C instead of pure Python): fast enough to redraw live.
  Each image is dithered on its own before the layer's paths are drawn over it.
- Image mode Threshold, beside Dither: every pixel darker than the threshold (0–255, default 128 as in
  Design Space's "Black" mode) burns and nothing else, resampled nearest-neighbour so no grey is invented.
  For an image dithered in another program, or crisp line art.
- "1:1 pixels" in the properties panel sizes an image so each of its pixels is one dot at its layer's
  resolution and snaps it to the machine's dot grid; a pre-dithered image in Threshold mode then burns
  exactly as drawn. Mirroring and quarter turns are kept; an image at any other angle is left alone.
- Image mode Greyscale: the greys are kept as they are, resampled nearest-neighbour, for an image whose
  levels were prepared elsewhere. On a relief layer it is a depth map. On a raster layer each dot burns at
  its grey's share of the layer's power, sent one byte per pixel as LDS sends its 2.5D images: on an LP2
  (experimental, with a warning before it burns: from its firmware, not yet burnt on one), and on an LP5 with a known firmware fault — every
  right-to-left row burns at the level of its last pixel, as LDS' 2.5D does. Elsewhere such a layer is
  refused before anything burns.
- A layer's *Burn as* — Auto, Raster or Relief — replaces the "Force raster" switch. An image's mode and
  its layer's *Burn as* are independent: every combination burns, or is refused up front.
- Relief (deep engraving), on the LP5: a layer set to Relief is cut in slices with the head stepping down
  between them; a Greyscale image on it is a depth map. Greys become slices as in LightBurn's 3D Sliced mode,
  thresholds spread evenly from white to black: grey `g` is cut `(255 − g) / 255 × slices` times, so an image
  posterised to slices + 1 levels gets one level per slice and a smooth depth map works as it is. The slices
  are sent as Design Space sends its "3D Relief Engraving". Layer settings: slices (up to 999), slice height
  (0.01 mm steps, or 0 to keep the head still, which also allows passes), scan angle step (45°); resolution is
  the line spacing. Slices go largest first, each a G-code file ending with the lift's move (`M3021` down,
  `M3020` back up after the last), burnt one after another with the slice shown in the progress bar. A job
  aborted partway lifts the head back up. One stopped by a fault (an upload the device didn't acknowledge, a
  refusal, the guard) leaves the head where the next slice burns, and *Relief from slice* by the Engrave
  button, filled in by the stop, carries on from there. The canvas draws a relief layer's images as the depths they will be
  cut to. Burnt on an LP5 on plywood: 8 slices, each square cut by its slices, 45° between slices, the head
  down per slice and back up at the end.
- A job asking for something the machine can't do is refused before anything burns, from the window and
  the command line: a layer asking for a laser the machine doesn't have (an LP5 document's infrared layer
  on an LP2, which used to burn it with the blue laser at the infrared layer's power), or a relief layer
  without a lift. The layer panel shows the laser picker for such a layer, marked "not on this machine",
  so it can be switched. Vector layers on an LP2 still burn, as rasters.
- The job's progress text sits above the bar instead of inside it. On a vector or relief job the machine
  gives no percentage and the bar becomes a busy indicator, which most styles draw without text, so the
  label ("engraving Logo, pass 2 of 3 — 0:42", "slice 3 of 8") vanished for as long as the job burnt.
- A job's origin no longer lands one dot early when its position sits exactly on the dot grid (float
  noise in `int(x × dpi / 25.4)`).

## 0.2.0 — 2026-12-06

- LaserPecker 5 support, verified on an LP5 (firmware 8.0.0): the model is read from the firmware version
  and sets the work area (160 × 160 mm, best area 120 × 160 outlined), resolutions and lasers, from LDS'
  device table. An unknown model falls back to the LP2 and says so.
- Laser and pulse frequency per layer: 450 nm or 1064 nm on the LP5, 26–60 kHz for the 1064 nm laser, sent
  the way LDS sends them; a laser or frequency the machine lacks is refused before anything is uploaded.
- Resolution presets (1K / 2K / 4K / 8K) beside the DPI field, from the machine's own names.
- LP5 rasters are sent packed (`0x60`), as LDS sends them. The LP5's unpacked runner burns every
  right-to-left row wrongly (a line straight across, or nothing); the packed one burns both directions and
  applies the layer's power. The LP2 keeps unpacked rasters.
- On the LP5, engraving is blocked while the device reports "not in a safe state" (guard open or fan
  unplugged), re-checked at the start of every layer, and a running job is stopped when it appears. Framing
  stays allowed. Free mode is detected and not supported; PyroGraph offers to switch it back off. Per model
  (`Model.safety_interlock`): the LP2 reports the same error after boot and engraves regardless, so it is
  left as it was.
- Device settings read and write (`func 0x06`, byte-identical to LDS), verified by toggling free mode on an LP5.
- Ctrl+C in the terminal closes the window the way File → Quit does.
- An LP5 on standby (long press of its pause button) shows as "asleep" instead of idle: it ignores commands,
  so Frame and Engrave are off until it is woken on the machine, and a job it falls asleep in is reported
  as interrupted. No command found wakes it.
- Laser parameters a version does not know are left out when a `.pyg` opens, and named in a warning.
- The bed belongs to the machine, not the document: connecting changes nothing; objects off the bed are refused.
- `laserpecker` driver identifies its model itself; CLI takes `--resolution 1K` (and `dither --model`), not `--px`.
- Free mode is read again before every job, not only on connecting.

## 0.1.0 — 2026-09-08

- Protocol specification reverse engineered from LaserPecker Design Space 2.12.1 (`docs/protocol.md`).
- Frame encoder/decoder, command builders and reply parsers; frames verified byte-identical to the vendor encoder.
- Serial (CH340, 460800 baud) and Bluetooth LE transports with a shared blocking interface.
- Floyd-Steinberg dithering and 1-bit/8-bit raster packing for engraving jobs.
- High-level device API: status, version, preview, focus, raster upload, engrave, progress polling.
- `laserpecker` CLI with ports, info, status, files, preview, stop and engrave commands.
- Read path verified on an LP2 (firmware 3.16) over USB and BLE; captured replies kept as test fixtures.
- Status byte 24 identified as the active-link indicator (1 = Bluetooth, 2 = USB).
- Engraving verified end to end on hardware: dither, upload, print start, motif on the workpiece.
- Documented a device state where all file transfers are refused; cause unknown, cleared by a power cycle.
- Frame reader splits several frames arriving in one read instead of discarding the trailing ones.
- Replies are matched by function code, so unsolicited acknowledgements are no longer mistaken for answers.
- Two-package layout: `laserpecker` (driver) and `pyrograph` (GUI), architecture inspired by MeerK40t.
- Documented the Android app's alternative upload method (`0xD0` packet frames) and its extra function codes.
- Status mode 1 identified as "engraving"; engraving verified over Bluetooth as well as USB.
- BLE transport closes on garbage collection — a leaked connection stops the device from advertising.
- Document model in `pyrograph`: geometry, objects, layers with laser parameters — millimetres, no Qt, no device.
- Undo/redo through commands; the document is only ever changed through one.
- Native `.pyg` container: standard SVG for geometry, JSON for parameters, original bitmaps kept lossless.
- Job creation turns a layer into a dithered raster at its own DPI, with the origin in device pixels.
- `.lpb` identified as a baked USB-stick export, not a project format; the editable vendor format is `.lp2`.
- SVG import: shapes, full path grammar including arcs, nested transforms, units and inline images.
- Brightness and contrast before dithering, so a photograph can be brought into a burnable range.
- `laserpecker dither` writes the dithered result as a PNG, to judge the settings without a device.
- `MockTransport`: an in-memory device that answers queries, takes uploads and runs a job to completion.
- Device abstraction in `pyrograph.devices`: profile, normalised status, and the LaserPecker adapter.
- `pyrograph` CLI: import an SVG, show the device, frame a document and engrave it, with `--mock`.
- SVG import drops invisible elements, so an icon's bounding-box path is no longer engraved.
- Stroke width per layer (`line_width_mm`); a one-pixel hairline burns too faintly to see on paper.
- Engraving from a pyrograph document verified on hardware: SVG icon to marked workpiece.
- SVG `stroke-width` is imported per object, converted to millimetres and scaled with the transform.
- The raster covers the stroked ink instead of the bare path, so wide outlines are no longer clipped.
- Round joints and caps when stroking, so icon dots drawn as zero-length segments survive.
- GUI (`pyrograph-gui`): work-area canvas, layer panel with laser parameters, device panel on a worker thread.
- Canvas tools: select, move, scale by handle, rubber band, line, rectangle, ellipse, polyline, polygon.
- `TransformObject` and `CommandGroup`: a transform scales the stroke with it, a multi-object edit undoes as one.
- Filled paths (`DocumentObject.fill`), even-odd, so glyph counters and QR modules come out right.
- QR code and barcode generators producing filled geometry, not bitmaps (`pyrograph.codes`).
- Text tool with a family picker; the font file behind a family name is resolved by scanning the font dirs.
- Clipboard (cut/copy/paste), delete, select all, and a toolbar above the canvas.
- Align, distribute, mirror, rotate by 90° and duplicate as an n×m array.
- Millimetre rulers, a configurable grid, and snapping to the grid and to object edges.
- Stop button for framing; the device traces until told to stop, and disconnecting stops it too.
- An engraver plugged into USB is detected and preselected, by product ID rather than by bridge chip.
- Upload file IDs derive from the image, not the job name — the device kept the cached file and re-engraved it.
- `bleak` is a plain dependency now; as an optional extra every Bluetooth path failed on the import instead.
- BLE chunk size follows the negotiated ATT MTU, capped at the vendor's 179 — a longer write is rejected outright.
- Bluetooth scan in the device panel: it runs on the worker thread and offers what it found, without connecting.
- Dialogs open with the cursor in their first field; the OK button used to take the keyboard and swallow typing.
- A job waits for the machine to report itself running; the first idle reply used to count as "finished".
- A dead link is reported and the connection closed, instead of the status poll raising once a second.
- An image the platform cannot decode is marked on the canvas; it used to make every redraw, and undo, fail.
- Frame and Engrave follow the connection state, and live in a Device menu as well as on the toolbar.
- Locked objects can no longer be selected, moved, scaled or deleted.
- Shift extends a rubber-band selection instead of replacing it.
- New in the File menu, and opening or importing asks before it discards unsaved work.
- Undoing every change marks the document unmodified again; a malformed SVG reports itself as a bad import.
- Device facade serves streaming machines: `DeviceProfile.streams`, and `DeviceStatus.progress` may be `None`.
- A device that cannot report a percentage draws a busy bar instead of one stuck at zero.
- EZCAD2 / BJJCZ galvo protocol documented from balor and galvoplotter (`docs/galvo.md`); no adapter yet.
- New `ezcad2` package: driver for BJJCZ LMC galvo boards — USB, list buffering, `.cor` files. No hardware.
- `VectorJob` and `build_vector_job`: flattened outlines for devices with no raster format.
- Galvo adapter (`pyrograph.devices.ezcad2`): field-centred origin, flipped Y, red-light framing.
- The CLI picks raster or vector output from the device profile, and takes `--galvo`.
- A vector job names what it could not express — bitmaps, and fills that burn as outlines only.
- Device picker in the window: machine and connection are separate choices, and only working pairs show up.
- A galvo controller plugged in selects itself, the same way a LaserPecker's serial port already did.
- Galvo settings dialog: correction file, scale and laser source, kept across sessions.
- Loading a `.cor` file fills in the scale it was calibrated at, so the field size stops being a guess.
- Experimental host-side field correction from a measured grid, for lenses with no correction file.
- The window warns instead of staying quiet when a job leaves geometry out or the lens data is missing.
- `pyrograph --galvo` takes `--cor-file`, `--galvos-per-mm` and `--source`, and says when it is guessing.
- Cloned galvo boards (`0x9980`) are found and named instead of looking like nothing plugged in.
- Hatching: a filled shape is swept with parallel lines, so a QR code marks solid on a vector machine.
- Fill spacing and angle per layer, next to the other laser parameters.
- Fixed: a stray `0xAA` in the incoming bytes jammed the frame reader, losing every reply behind it.
- Fixed: a galvo job with more than one pass uploaded each pass but only ever marked the first.
- Fixed: a hidden SVG group was imported anyway, and `style="display:none"` — Inkscape's spelling — was ignored.
- Fixed: SVG arc flags written without a separator (`a5 5 0 0130 0`) made the import fail.
