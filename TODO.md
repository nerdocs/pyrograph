# TODO

## Protocol — open questions

- **`0xD0` packet upload.** The Android app uploads via numbered 216-byte packets instead of raw data
  (`docs/protocol.md`). Not implemented. Worth having as a fallback: per-packet checksum, sequence number and
  flow control. It is also the best probe if the device ever refuses transfers again — if packets get through
  while the raw path is refused, that is a real lead instead of a guess.
- **The stuck state.** Once the device refused all file transfers for hours; only a power cycle helped. Cause
  unknown, never reproduced. Preview, `w_state 255`, BLE sessions and transport switching were all ruled out.
- **Line/fill format (`0x40`)** — 6 bytes per line, undecoded. The LP2's way to vector jobs; the LP5 uses
  G-code files (`0x20`) instead.
- **`w_state` semantics** beyond "1 while engraving, 255 after a job, 0 on a fresh boot".
- **Settings write (`0x06`)** is implemented from the LDS code but never sent to a device. Untested.
- **Focus / Z-axis (`0x02` state 6, 11)** untested — moves hardware, so test with care. Relief doesn't need it:
  it moves the lift with `M3020`/`M3021` inside its G-code files, which is confirmed.
- **Firmware update (`0xDD`)** documented, deliberately not implemented.

## Driver

- `adjust_levels` uses the conventional brightness/contrast formula; the vendor's arithmetic sits in WASM
  and could not be read, so the two will not match pixel for pixel.
- Dithering is Pillow's Floyd–Steinberg, which differs from the vendor WASM's pixel by pixel (same
  packing, different threshold decisions). Cosmetic: the device only sees black and white either way.
- **Unverified on hardware:** the content-derived upload file ID (`file_id_for_raster`). It explains the
  observed failure — the device re-engraved the previous motif because the ID came from the job name and
  the device keeps the file it already has — but the fix itself has only been reasoned about, not run
  against a machine. First engraving of a changed image after a previous one is the test.
- **BLE unverified since the chunk-size fix.** `bleak` was an optional extra and simply not installed, so
  every Bluetooth path died on the import; it is a plain dependency now. The transport also caps its chunk
  at the negotiated ATT MTU instead of always writing 179 bytes — reasoned about, not run against a
  machine. A scan, a `status` and one upload over BLE is the test.
- **No disconnect handling on BLE.** If the link drops, nothing notices: every call waits out its timeout
  and there is no reconnect. `BleakClient` takes a `disconnected_callback` that would make it visible.
- CLI lacks `delete` (file removal) and a way to engrave an already uploaded file ID. `delete_file` is
  built but never sent to a device.
- **Uploaded files accumulate.** Every distinct image leaves a file on the device, and nothing removes it.
  The file-ID query answers in a single 133-byte frame, which holds 31 IDs — the captured reply had exactly
  31, so what happens beyond that, and what the device does when its storage is full, is unknown. Deleting
  the previous upload before sending the next one is the obvious next step, but the delete command is
  untested.
- `MockTransport` answers only what the driver asks for; it is no firmware simulator.
- Only LP2 and LP5 device data is present (`laserpecker.models`); LP3, LP4 and the rest of LDS' device table
  are not filled in.
- **Burn vector layers from `0x30` path files.** The format is decoded (`protocol.path_payload`, the same
  bytes as LDS' `svg_to_points_wasm`) and the LP5 traces such a file as a frame; burning one is untried. It
  is what LDS sends both an LP5 and an LP2 (firmware 3.14+, `data_format_30`) for vectors, and would give
  the LP2 vectors too (its firmware has no G-code). The LP5 keeps `0x20` as default.
- LP5 vector jobs go as G-code files (`0x20`), verified on the machine (2026-12-05). LDS itself sends
  vectors to an LP5 as `0x30` point files (WebAssembly `svg_to_points_wasm`, decoded since) and uses `0x20`
  for relief and metal cutting. Not yet tried: the IR laser on a vector job,
  hatched fills on the machine, large files.
- The file-ID query lists no files on an LP5, before or after an acknowledged upload; on the LP2 it lists
  them. Either the LP5 answers it differently or keeps no files.
- **Material data, paper, 20 mm motif at 254 dpi:** power 15 / depth 30 leaves nothing at all; power 30 /
  depth 50 marks a filled area solidly, a 0.1 mm outline barely, a 0.3 mm outline clearly. No other
  material has been measured.

## Application (PyroGraph)

- Document model done: geometry, objects, layers, undo, `.pyg` container, job creation
  (`docs/document-model.md`).
- **Vendor formats.** The plan assumed `.lpb` was the editable project format; it is not. `.lpb` is a baked
  USB-stick export with no importer in the vendor software, and the editable format is `.lp2` (ZIP with
  fabric.js objects). Neither is implemented. `.lpb` export is worth having, `.lp2` import needs a sample
  file to work against. Layout of both is in `docs/document-model.md`.
- SVG import handles shapes, arcs, nested transforms, units and fill/stroke inheritance; `text`, `use`,
  clipping, masks and gradients are skipped and reported. Rounded rectangle corners are ignored.
- **SVG `fill` is not imported.** The model can fill an area now (`DocumentObject.fill`), but the importer
  still turns every shape into an outline. A filled logo therefore comes in hollow.
- No DXF import.
- `stroke-linecap` and `stroke-linejoin` are not read; the rasteriser always draws them round. The
  difference to a butt cap is half a line width, and round is what keeps icon dots alive.
- Filling uses the even-odd rule for every object; SVG's `fill-rule: nonzero` is not honoured. It differs
  only where a path overlaps itself.
- **LP5 safe zone: the shape is LDS', unverified.** The canvas draws LDS' rounded rectangle and framing
  outside it gives LDS' note, nothing more. Whether its corner curves keep the beam on the bed is still to
  test (an LDS outline burn, laserpecker-lp5 `docs/test-plan.md`); a tighter shape or a refusal before
  engraving may follow from that. Only the frame's four corners are checked, as in LDS (the centre and
  circle frames check the points they trace).
- **Circle frames leave files on the LP5.** Each one uploads a path file (a new ID whenever the circle
  moves or changes size); the device's file list holds 400 and nothing deletes them yet. The delete
  command (`0x05` state 6) is untested.
- **An outline frame** — tracing the job's own vector outlines, images as their boxes, as LDS' vector
  preview does — is now a path file away on the LP5 and a polyline away on the galvo.
- **No spooler.** `LaserDevice.run()` blocks until the job is handed over and the caller polls
  `status()`. A queue with priorities (`docs/architecture.md`) is only worth building once the GUI
  needs to stay responsive.
- **The galvo adapter has never touched hardware.** `packages/ezcad2` and `pyrograph.devices.ezcad2` are
  built from balor and galvoplotter (`docs/galvo.md`), tested against a mock and nothing else. The USB
  transport has never opened a real board, and marking moves a laser — first contact needs the red-light
  framing tried before anything is fired.
- **Hatching is one direction only.** No cross-hatch, no offset between passes, and every pass retraces
  the same lines — two passes burn the same grooves twice instead of crossing them. A second angle per
  layer would cover most of it.
- **Hatching does not know the spot size.** The spacing is whatever the layer says; nothing checks it
  against what the machine actually burns, so too wide leaves visible stripes and too narrow overheats.
- **No way to produce a `.cor` file.** One has to come with the machine; nothing open source can make one
  (`docs/galvo.md`). Worth knowing that MeerK40t got most of the way — test pattern and measurement UI in
  `balormk/gui/corscene.py` — and stopped at the export, so the format is the only part left.
- **The host-side field correction is unproven.** Bilinear inversion of a measured grid, tested against a
  synthetic distortion and never against a real lens. It is off by default and marked experimental.
- **Cloned boards still need MeerK40t once.** `0x9980` boards are found and named, and the failing read
  explains itself, but loading their FPGA would mean shipping vendor firmware or reading a Windows `.sys`
  file. Neither belongs here, so `clone_init` remains a prerequisite for those machines.
- The CLI and the window keep their galvo settings apart: `--cor-file` for one, `QSettings` for the other.
  Fine while there is one setting each way, worth merging once there are more.
- **A galvo cannot engrave a bitmap at all.** No dot-pattern output exists, so an image is skipped.
- The LP2 still has no vector path — its line/fill command (`0x40`) is undecoded, so `paths=False` there.
- `TextObject` needs a font file path; no lookup by family name.
- Everything else: editor, spooler.

## Relief (deep engraving)

- **Run on an LP5 (2026-12-10, plywood, blue):** a 30 mm stepped pyramid, 8 slices of 0.1 mm. Every slice
  burnt, each square was cut by exactly its slices, successive slices turned 45°, and the head stepped
  down and came back up. Still to check: the depths measured against slice count × slice height; slice
  height 0 (no lift moves, passes allowed); and a job stopped partway, to see the lift file (`M3020` alone
  in a `0x20` file) bring the head back.
- **The lift after a stop counts finished slices only.** A slice stopped after its `M3021` ran but before the
  machine reported idle would leave the head one slice height low.
- **Passes are refused while the head moves** (allowed at slice height 0): print start's `times` repeats the
  whole file, lift move included.
  A slice could be burnt more than once with an `M3040`/`M3041` loop around its lines (firmware-decoded,
  untested), or by starting a file without the lift's move several times.
- **Every slice waits out the start timeout if it finishes before the first poll sees it running.** Fine
  for real slices, which take seconds; a slice of a few dots would cost five seconds each.
- **LDS' own scan (`binImageToGcode`) isn't copied line for line.** pyrograph scans one line per dot at the
  layer's resolution, to and fro, burning each run of dots edge to edge with `M03`/`M05`, through the same
  writer as vector jobs. LDS' WASM could be run on a test mask to compare (its line spacing, run ends, and
  whether it uses `M4`).
- Rotating a depth map by anything but quarter turns resamples it nearest-neighbour: depths stay exact,
  edges stair-step.

## GUI (`pyrograph-gui`)

- Done: canvas with tools (select/move/scale, line, rectangle, ellipse, polyline, polygon, text, QR,
  barcode), clipboard, align/distribute/mirror/rotate/array, rulers, grid and snapping, layer panel,
  device panel on a worker thread (`docs/gui.md`). Headless tests run on Qt's `offscreen` platform.
- **Never run on hardware:** the wait loop now waits for the device to report *running* before an idle
  reply ends a job. The five-second grace period is a guess — measure how long an LP2 actually takes to
  switch modes after `print_start` and set it from that. A multi-layer document is the test.
- Warnings go through `DeviceWorker.warned` — a missing correction file, geometry a job left out. Only
  the device panel raises them; nothing else in the window has a use for it yet.
- **Settings exist only for the galvo.** `QSettings` now holds the lens data, but nothing else in the
  program is configurable, and there is no general preferences dialog to hang the next thing on.
- **No rotation from the canvas.** Only the menu's 90° steps; there is no rotation handle and no free
  angle. `Transform.rotate` is there, the interaction is not.
- **No node editing** — a path's points cannot be moved once it is drawn. Together with grouping, the
  biggest thing still missing from "editor".
- **Import replaces the document** instead of merging into the open one. Also drops the undo history.
- Objects are drawn but not listed; there is no object tree next to the layer list, and an object's name
  is only visible in the file.
- A shape entirely under a **filled** one cannot be clicked; it has to be band-selected. A modifier-click
  that steps down through the stack would cover it (Alt is taken by most Linux window managers).
- On a vector layer an outline is one pass, one spot wide, whatever its width says (the tooltip tells).
  A real width would stroke the path into its band (Skia can) and fill that with passes along it.
- Properties: no rotation angle field, and the size fields act on the bounding box, so resizing a rotated
  object along one axis shears it (the same as the scale handles do).
- Bold/italic only switch between font files that exist; the Weight slider and Slant cover the rest. A
  variable font's other axes (width, optical size) are left at their defaults.
- Text is one line; no line breaks, alignment or text on a path.
- Frame runs at power 1, hard-coded, and always traces the whole document, never the selection.
- No focus/Z control, no rotary UI, no device settings dialog — the declarative settings from
  `docs/architecture.md` are not built.
- Engraving hands the worker a deep copy; a second job cannot be queued while one runs (no spooler).
- Autodetection covers USB only — LaserPecker serial ports and galvo boards; Bluetooth has a Scan button,
  because there is nothing to poll.
- Autodetection only offers what it found; there is no setting for connecting to it straight away.
- Objects can be locked in the model and the GUI honours it, but nothing can *set* the flag — it only
  arrives through a file. A lock toggle needs the object list that does not exist yet.
- The font scan reads every file in the font directories (~2 s on a full desktop) and is only cached for
  the session. A missing family reports itself, but there is no way to pick a file by hand.
- Barcodes carry no human-readable digits underneath, and neither generator draws its quiet zone —
  the clearance has to be kept free by placing the code with room around it.
- Undo/redo have no visible history, and the window has no "revert to saved".
- An image the platform cannot decode is drawn as a red dashed outline, and engraving such a document
  fails the whole job with Pillow's `UnidentifiedImageError` reported as a device error. Refusing the one
  object and burning the rest would be friendlier, but silently dropping geometry from a job needs more
  thought than a `try` around the decode.
