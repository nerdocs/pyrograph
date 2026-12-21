# The GUI

Qt Widgets (PySide6), started with `pyrograph-gui [file.pyg]`.

```
┌──────────────────────────────────────────────────────────────────────┐
│ File  Edit  Modify  Device  View                                     │
│ Open Save │ Cut Copy Paste Delete │ Undo Redo │ Frame Engrave        │
├───┬───────────────┬──────────────────────────────┬───────────────────┤
│ ▶ │ Layers        │  0    20    40    60    80   │ Device            │
│ ✋│ ☑ Codes (5)   │ ┌────────────────────────┐   │  machine, link    │
│ ╱ │ ☑ Photo (1)   │0│  ▣▣  ▌▌▌▌▌▌▌▌         │   │ ───────────────── │
│ ▭ │               │ │                       │   │ Job               │
│ ○ │ Laser params  │2│  ┌──▫────▫──┐         │   │  ● idle           │
│ ∿ │  power, depth │0│  ▫  selected ▫        │   │  Frame ⬚▾  Stop   │
│ ⬠ │  passes,speed │ │  └──▫────▫──┘         │   │  Engrave          │
│ T │  dpi, line w. │4│                       │   │  Pause     Abort  │
│ ▩ │               │0└────────────────────────┘   │                   │
│ ▌▌│               │                              │                   │
├───┴───────────────┴──────────────────────────────┴───────────────────┤
│                                    24.5  18.0 mm │ 1 selected 40 × 24 mm │
└──────────────────────────────────────────────────────────────────────┘
```

## Where things live

| Module | Does |
| --- | --- |
| `gui/window.py` | Owns the document, the undo stack and the clipboard; menus, toolbars, files |
| `gui/canvas.py` | The work area as a `QGraphicsScene`, the selection, snapping |
| `gui/tools.py` | What a press and a drag mean — one class per mouse mode |
| `gui/rulers.py` | Millimetre scales, and the widget that puts them around the canvas |
| `gui/layers.py` | Layer stack with each layer's objects (add, delete, reorder, drag between layers, rename, colour) and the laser parameters of the selected layer |
| `gui/properties.py` | Exact position, size, layer, fill and outline of the selection; text content, font and spacing |
| `gui/device.py` | Connecting, framing, engraving — on a worker thread |
| `gui/arrange.py` | Align, distribute, mirror, rotate, array — each returns a command |
| `document/boolean.py` | Union, subtract, intersect, exclude of the selection (Skia); the window's Modify menu calls it |
| `gui/dialogs.py` | Text, QR code, barcode, array |
| `gui/icons.py` | The tool pictograms, drawn rather than shipped |
| `gui/fonts.py` | Family name → font file, which Qt does not tell us |

Qt is confined to `pyrograph.gui`. Everything below it (`document`, `job`, `devices`, `codes`) stays
importable without a display, which is what keeps the chain scriptable from the CLI and testable without
hardware.

## One way in

Every change to the document is a `Command` and goes through `MainWindow.apply`. The canvas does not write
to the model — it emits `edit_requested`, and the window executes, redraws and marks the file unsaved in
one place. A canvas and a layer list that each edit the model on their own is how the two start disagreeing
about what is in the file.

That is also why a drag is *previewed* rather than applied: while the mouse is down, the Qt items are moved
about; on release, one `CommandGroup` describes the whole thing. Moving three objects is one undo step.

## Tools

| Tool | Key | What it does |
| --- | --- | --- |
| Select | V | Click to select, Shift-click to add, drag to move, a handle to scale, the background to band-select |
| Pan | H | Drag the view |
| Line, Rectangle, Ellipse | L, R, E | Drag out the shape |
| Polyline, Polygon | P, G | Click point after point; double-click or Enter finishes, Escape discards |
| Text | T | Click, then choose the content, family and height |
| QR code, Barcode | Q, B | Click, then enter the content and size |

The keys are V and H for select and pan, as in Illustrator, Figma and the editors that followed them, and
the tool's initial for the rest (polyGon, since P is taken). They are plain letters, so they only act when
no text field has the keyboard: typing "r" into the text box types an r.

A middle-button drag pans the view in every tool and leaves the tool alone, so a half-drawn polyline keeps
its points. The wheel zooms around the pointer, keeping the point under it in place; the canvas reaches a
bed's size beyond the bed on every side so there is always room to scroll for that.

With "Lock proportions" ticked in the properties panel (the default), the scale handles keep the
selection's proportions, edge handles included; Shift while dragging a handle does the opposite for that
drag. Shift while dragging out a rubber band extends the selection instead of replacing it, the same as
Shift-clicking does.

A locked object is filtered out of the selection in one place, `CanvasView.set_selection`, and the mouse
looks straight through it. Nothing that cannot be selected can be moved, scaled, aligned or deleted either,
which is the whole of what locking is supposed to mean — spreading the check over each of those is how one
of them ends up forgotten.

Adding a tool is a class in `gui/tools.py` and one line in `build_tools()` — the canvas has no branch per
tool. A tool only receives millimetres and asks the canvas for a preview, a ghost outline or an edit.

## Scaling leaves the stroke alone

Resizing a shape, with the handles or the properties panel, changes its geometry and nothing else. The
stroke width is how wide the laser burns the outline, a setting like power, so it stays what it was set
to. Design Space behaves the same way (fabric's `strokeUniform`). The drag preview redraws the path rather
than stretching the item, so the line does not appear to thicken while the handle is held either.

## Snapping

Snapping pulls to whatever is closer, within six screen pixels: the drawn grid, or another object's left,
centre and right edge (top, middle, bottom vertically). Both can be switched off in the View menu, and the
grid spacing is the same number that is drawn — what you see is what you snap to.

When a selection is dragged, it is the selection's *corner* that snaps, not the pointer: the corner is what
has to sit on the line, and the pointer grabbed the object somewhere in the middle.

## Filled areas

`DocumentObject.fill` burns the enclosed area instead of the outline, combining subpaths with the even-odd
rule — that is what puts the hole into an "o" and the light modules into a QR code. A filled object with no
stroke width of its own is not stroked at all, the same as SVG's `stroke: none`; adding the layer's outline
to a code would fatten every module by a line width.

The rasteriser draws each subpath in its own bounding box and XORs it into a mask, so a symbol made of four
hundred small squares does not cost four hundred full-size images.

## Codes

`pyrograph.codes` turns text into a filled path, not a bitmap: a code is rectangles, and keeping it as
geometry means it stays sharp at any size and any resolution. Adjacent dark modules are merged into runs.

Neither generator draws a quiet zone. A code needs light margin — four module widths for a QR code, ten for
a barcode — and on a workpiece that margin is simply unburnt material.

## Text needs a file, Qt has none

`TextObject` converts text to outlines with HarfBuzz and therefore needs a font *file*. Neither
`QFontDatabase` nor `QRawFont` exposes a path, so `gui/fonts.py` scans the platform's font directories once
and reads each file's family name. The scan is lazy and cached — about a second, and nothing at all until
the text tool is used. Alias families ("Sans Serif") are resolved through Qt's own matching first.

## Combining shapes

Modify → Union, Subtract, Intersect, Exclude (Ctrl++, Ctrl+−, Ctrl+*, Ctrl+^, as in Inkscape's Path menu)
replace two or more selected shapes with one, computed by Skia (`pyrograph.document.boolean`), curves kept.
They decide what happens where shapes overlap, which otherwise is nothing: two filled squares that overlap
are hatched separately on a vector layer and burn the overlap twice.

Subtract cuts the bottom-most selected shape with everything above it, whatever order they were picked in,
so knockout text is a filled plate with the text placed on top, both selected, Subtract. The result takes the
bottom shape's place, layer, fill and outline, and the whole change is one undo step. Text becomes outlines
(it asks first); bitmaps and open lines have no area and are refused with a message.

## Images

*File → Import Image…* takes a PNG, JPEG, BMP, WebP, GIF or TIFF and keeps the file's bytes as they are. It
comes in at the size its file states, if it states one and that fits; otherwise 50 mm along its longer side
(72 dpi is usually a default, not a size). It is centred in the machine's best area, or on the bed. An image
makes a layer left on *Auto* burn as a raster, so it goes on the current layer only if that holds nothing or
only images, or is set to Raster or Relief; otherwise it gets a new layer after it, with the current layer's
settings and the file's name.

On a layer the machine burns as a raster or a relief, the canvas draws an image as it will burn: placed,
brightness and contrast applied, turned into dots (or kept as greys) at the layer's resolution
(`job.render_image`, the same function the job uses). Changing the resolution, the size or a slider
redraws it. A dithered image is cached by
everything that decides its pixels, so other edits don't dither it again; a 50 mm image at 8K takes about a
tenth of a second. Where the layer is traced instead (a galvo), the image is drawn as it is.

The properties panel's *Image* box has brightness and contrast, −100…100, as a slider and a number. Like
the other fields, a change applies once it has settled, or when the slider is let go, so a drag is one undo
step.

Its *Mode* is Dither, Threshold or Greyscale; what each burns as depends on the layer (*Burn as*, below).
Greyscale keeps the image's greys, resampled nearest-neighbour, for an image whose levels were prepared
elsewhere. Dither resamples bicubic and spreads dots to imitate greys, for photographs. Threshold burns
every pixel darker than its threshold (0–255, shown only in that mode) and nothing else, and resamples
nearest-neighbour, as Design Space does for every image: no pixel is invented, so an image dithered in
another program keeps its dots. *1:1 pixels* sizes the selected images so each source pixel is one dot at
its own layer's resolution, and moves the top-left corner to the nearest dot of the machine's grid, counted
from the bed's origin (`document.bitmap.pixel_for_pixel`). Placed that way, a Threshold image burns pixel
for pixel as drawn. Mirroring and quarter turns are kept; an image turned by any other angle has no way onto
the grid and is left as it is. Changing the layer's resolution afterwards undoes the fit, so press it again.

## Burn as

The layer panel's *Burn as* is how the layer burns. *Auto* burns as *vectors* where the machine can,
tracing outlines and hatching fills. Any layers holding an image are rasterised.

*Raster* burns all shapes and text as a raster.

*Relief* makes the layer a deep engraving. It is shown where the machine offers a choice, and on a relief
layer the machine can't cut, so it can be switched back. Nothing about the layer changes an image's mode,
or the other way round: every combination burns, or is refused before anything burns.

### Raster

A raster layer is burnt dot by dot at its resolution. Shapes and text are drawn in black over the images,
and each image's *Mode* decides what its dots are:

* **Dither** and **Threshold** make every dot on or off. A burnt dot fires at the layer's power, with depth
  setting how long it dwells; the image's greys only decide which dots burn.
* **Greyscale** keeps the greys and burns each dot at its own power: a grey is that share of the layer's
  power, black all of it, white nothing (`DeviceProfile.grey_raster`). It goes as one byte per pixel
  (`0x10`), the way LDS sends its 2.5D images. On a machine without it (a galvo) such a layer is refused
  before anything burns.
  * **LP2: experimental.** Its firmware scales the greys by the layer's power and reads every row correctly
    — worked out from the firmware and emulated, but not yet burnt on one. It burns, with a warning before
    it starts (`DeviceProfile.grey_raster_experimental`), until someone has tried it on real hardware.
  * **LP5: known firmware fault.** It burns left-to-right rows as they should be, but every right-to-left
    row fires all its dots at the level of that row's *last* pixel (firmware 8.0.9; LDS' own 2.5D mode does
    the same). So every other row is wrong: an image whose rows end in white loses every other row, one
    whose rows end in a grey gets every other row burnt flat at that grey. A white margin on the right is
    the gentler of the two. No file format the LP5 takes avoids it (`docs/protocol.md` §5.3). Its firmware
    also ignores the print start's power on these rasters, so pyrograph writes the layer's power into the
    pixels instead.

The LP2 has a floor, which pyrograph leaves alone: it skips any dot whose share of the layer's power works
out at about 15 % or less (`docs/protocol.md` §5.3). So on an LP2 a raster layer at power 15 or less burns
nothing at all, dithered images and shapes included, and on a greyscale image the lighter greys drop out:
at power 50, everything lighter than about grey 174. The LP5 skips its faintest dots too: at power 50,
greys lighter than about 226.

### Relief (deep engraving)

A layer set to *Relief* is a deep engraving, cut in slices with the head stepping down between them:
LightBurn's "3D Sliced" mode for how greys become slices, Design Space's "3D Relief Engraving" for how the
slices are sent (`pyrograph.relief`). The layer list marks the layer *relief*.

It is meant for a depth map: an image in *Greyscale* mode, prepared elsewhere, the darker the deeper and
white never cut. Its greys are kept as they are, resampled nearest-neighbour, so placed with *1:1 pixels*
every source pixel is one scan line's dot. Brightness and contrast at 0 leave the greys exactly as
prepared; moved, they deepen or flatten the whole map. Anything else on the layer is cut to full depth
where it is black: shapes, text, and a dithered or thresholded image's dots.

The layer panel shows the slices instead of fill spacing:

* *Slices* is how many times black is cut. The slices' thresholds are spread evenly from white to black,
  as in LightBurn: a pixel of grey `g` is cut `(255 − g) / 255 × slices` times, rounded, so white is never
  cut and mid grey about half the time. An image posterised to *Slices* + 1 levels (GIMP's Posterize)
  gets exactly one level per slice; a smooth depth map works as it is, terraced into that many steps.
  Slices beyond the image's darkest grey are left out. (Design Space differs: one slice per grey step
  below white, so its images keep their greys just under 255.)
* *Slice height* is how far the head goes down after each slice, in whole 0.01 mm, up to 1 mm. The top
  line says how deep all the slices go. At 0 ("head stays") the head doesn't move at all, as LightBurn
  does on a galvo, and the depth comes from the slices alone.
* *Angle step* turns the scan direction from one slice to the next (45° as in Design Space).
* *Resolution* is the distance between scan lines, one per dot, as in Design Space.
* Power and speed are the same for every slice. *Passes* repeats each slice, but only at slice height 0:
  the machine repeats a whole file, the lift's move included, so with a slice height a second pass would
  also step down a second time, and that is refused.

On the canvas each image is drawn as the depths it will be cut to, from untouched white to full-depth
black in as many steps as there are slices.

Engraving sends one slice at a time, the largest first, as Design Space does: its lines as a G-code file
ending with `M3021` (down a slice height), started and waited for, then the next; the last slice ends
with `M3020`, back up by everything. At slice height 0 neither is written. The progress bar says which
slice is burning. Only a machine with G-code files and a lift (the LP5) can do this; the command line
refuses relief layers.

If the job stops in between, the head is down by the slices that finished. Aborted from the panel, the job
is given up: the head is brought back up with a file holding only the `M3020`, and the panel says so (or,
if even that fails, how far down the head is). Stopped by anything else (an upload the device didn't
take, a refusal, the guard opening), the head is left where it is, which is where the next slice burns,
and the panel says which slice that is. While the document has a visible relief layer, the Job box offers
*Relief from slice* above Engrave: a stop like that sets it to the next slice, and Engrave (named *Engrave
from slice N* while it is above 1) carries on from there, skipping the layers burnt before the relief layer.
It goes back to 1 once a job finishes, or another document is opened. It belongs to the run, not the layer,
so it is never saved. Starting at slice N takes the head to be N − 1 slices down, as the stop left it; the
last slice's `M3020` then brings it back to where the job first started.

## The layer list

Each layer opens to list its objects, in the document's order: the first is the bottom of the stack, the
same way the first layer is drawn under the others. So the list reads the way Subtract does: of the objects
selected, the highest in the list is the one cut. Selection is shared with the canvas both ways.

The panel's buttons act on the selected objects when there are any and on the current layer otherwise:
▲ ▼ move objects one place within their layer, − deletes them, Rename names one. Dragging moves objects
anywhere: above or below another object, onto a layer (to the top of its list), or into another layer
entirely, which changes the settings they burn with. Dragging a layer row reorders the layers. Every move
is a `MoveObject` or `MoveLayer` command; the tree never moves its own items, it is rebuilt from the
document. Objects on a hidden layer, and locked ones, are listed greyed out and cannot be selected, as on
the canvas.

## What a machine can't do

Before anything burns, the worker asks the machine's profile whether it can burn the document at all
(`DeviceProfile.cannot_engrave`), and refuses the whole job if not, the way it refuses a motif off the
bed: a relief layer on a machine without a lift, or a layer asking for a laser the machine doesn't have
(an LP5 document's infrared layer on an LP2). Found only when the job reached that layer, the layers
above it would already be burnt. The command line asks the same.

What a machine does another way is no reason to refuse: an LP2 burns a vector layer as a raster. A
machine that doesn't report its lasers (a galvo) takes any layer's.

The layer panel offers a laser picker where there is a choice, and also where the layer asks for a laser
the connected machine lacks: it then shows "1064 nm — not on this machine" with nothing picked, so the
layer can be switched to one of the machine's lasers there. Until one is picked, editing the layer's other
settings leaves its laser alone.

## Laser alignment

A machine with two lasers frames with one of them (the LP5 frames in blue), and the other need not land in
exactly the same place: on the LP5 measured here, the IR spot sits 0.22 mm left of the blue one, the same
everywhere on the bed. The device panel's "Laser alignment" box takes that offset per laser, as a vernier
test reads it (right and down positive), and the worker shifts each job on that laser by the opposite
before sending it. Raster and vector jobs alike; the framing laser is the reference and is never shifted.

The values belong to one unit's optics, so they are kept per machine in the settings file, keyed by the
name the machine reports (`LP5-CE4B32`), or the model's name where it reports none. They are not part of
the document. Tests never see the real settings: `conftest.py` points every test at a file of its own.

## The safe zone

An LP5 takes coordinates over its 120 × 160 mm best area, but in that rectangle's outer corners its beam
can't reach the bed (a burnt outline faded out there), and its firmware only clamps to the rectangle. So
where a profile has a `safe_zone`, the canvas draws it instead of the plain best-area rectangle: LDS'
"optimal laser engraving area", straight along the middle 60 % of each side with curved corners
(`devices.laserpecker.rounded_zone`). Framing a box whose corners leave it (or a centre or circle whose
points do) puts LDS' note in the status bar
for a while and frames anyway, as LDS does; nothing refuses. Whether LDS' curves are tight enough is still
to be tested on the machine.

## The device, off the GUI thread

Every driver call blocks: connecting waits for a handshake, an upload runs for minutes. They all run on
`DeviceWorker`, which lives on its own `QThread`; the panel only emits signals at it and displays what
comes back.

The worker stays a *single* thread on purpose — a serial port or a BLE session tolerates exactly one
writer. While a job runs, the worker's wait loop calls `processEvents()` between two status polls, so
*pause* and *abort* are handled on that same thread instead of racing the transport from the GUI thread.

Engraving hands the worker a deep copy of the document. Rasterising a large image takes seconds, and this
way it happens on the worker thread while the document stays editable.

An idle device is polled once a second; while a job runs, the wait loop reports the state instead. If a poll
raises — a pulled cable, a dropped BLE session — the panel says so and closes the connection, rather than
letting the timer raise again a second later while still claiming the machine is fine.

**A job is not over before it has started.** A machine that has just been handed a job still reports itself
idle for a moment, so the wait loop waits for the first *running* before an idle reply is allowed to mean
"finished" — otherwise the panel frees its buttons while the head is moving, and a two-layer document
uploads its second layer on top of one that is still burning. A pause does not end the wait either: a
paused machine has not finished, it is waiting. A device that never starts at all is given five seconds.

**Nothing keeps burning after PyroGraph has gone.** A job runs on the engraver by itself once started, so
quitting must stop it. Quitting during a job asks first ("stop it and quit?"), and closing the device sends
the stop before the port is let go. A crash, a `kill -9` or a closed terminal runs none of that, so a USB
connection also gets a watchdog (`laserpecker.watchdog`): a small process of its own session, holding a
pipe to PyroGraph. A clean close tells it "bye"; if the pipe closes without that, PyroGraph died, and the
watchdog opens the port and sends stop (harmless if nothing was running). If the stop on closing fails, the
watchdog is left armed and sends one as PyroGraph exits. Bluetooth gets no watchdog: another process can't
take over the link.

**The pause button follows the machine.** A job can be paused without anyone pressing Pause here: an LP5
holds a job it refuses to start (guard open, fan out) and never resumes it by itself. While a job runs, the
toggle is set from the machine's state, as LDS does, so Resume is one press away and Stop clears it.

**A block has to hold before it counts.** An LP5 reports a stale error 1 for a poll or two right after a
frame or a job, with the guard shut. Read once, that would refuse a job at the start or stop one mid-burn
for nothing, so the worker needs three replies in a row saying blocked, a few hundred milliseconds apart at
the start. The machine itself refuses to start a job while error 1 holds, so the wait costs no safety.

**No percentage where there isn't one.** On an LP5 vector job the status percentage is the firmware's place
in the G-code file, 87–93 % within half a second, so the adapter reports none. The bar turns into a busy
one and its label carries what is known: "engraving Logo, pass 2 of 3 — 1:15".

**One question before unsaved work is discarded.** New, Open and Import all replace the whole document, so
all three ask the same question closing does. Whether there is anything to ask about comes from the undo
stack, which remembers how far back the last save was: undoing every change since it makes the document
unmodified again, and the title loses its star.

**Plugging in selects the machine.** The device list is polled every two seconds — reading it is a look at
the operating system's device table, no traffic on any port — and an engraver that was not there a moment
ago is put into the fields above, machine and connection both.

The two kinds announce themselves differently. A LaserPecker turns up as a serial port, and only the two
USB product IDs it ships qualify: the bridge chip's vendor alone is not evidence, because the same WCH chip
sits in half the hobby electronics ever made. A galvo has no serial port at all — its board is found by the
USB identity only LMC controllers carry, and there is no address to fill in afterwards.

It selects, it does not connect: opening the link stays the user's move, and it keeps out of the way once
the choice has been made by hand or a connection established.

**Two questions, not one list.** *Machine* says what is attached, *Connection* says how to reach it. They
stay separate because they multiply: a LaserPecker answers over serial or Bluetooth, a galvo only over USB,
and either can be pretended. One list of every working pair would grow with each machine and ask two things
at once. Picking a machine rebuilds the link list rather than greying entries out — a Bluetooth option that
can never be chosen on a galvo is a dead end found by trying it. A galvo also loses the address field: an
LMC board is found by its USB identity, so there is nothing to type.

Which machines exist, and what each can be reached over, is the `_MACHINES` table in `gui/device.py`. A
third one is an entry there plus an adapter in `pyrograph.devices` — no new branches in the panel.

**Bluetooth has to be asked.** There is nothing to poll — a BLE device is found by listening for its
advertisements, which takes seconds — so that mode gets a *Scan* button instead. It runs on the worker
thread like everything else that blocks, and what it finds goes into the address field; more than one
device and the user picks. Same rule as USB: it selects, it does not connect. A scan while a device is
connected is out of reach, because the worker has one thread and the scan would sit in front of the next
status poll.

**Framing has to be stopped.** Tracing the outline is not a one-shot command — the device repeats it until
told otherwise, which is the point: the outline stays visible while the workpiece is moved into place. So
*Frame* is paired with *Stop*, and while it runs everything else is out of reach, because the head is
moving. Disconnecting stays available and sends the stop on the way out; closing the port on its own would
leave the machine tracing with nobody left to tell it otherwise.

**What a frame traces.** The small icon between *Frame* and *Stop* chooses it (`devices.FrameShape`), always
on the bounding box of what will burn:

* **Box** — the default, and where every session starts: the choice is not remembered.
* **Centre point** — LDS' "Center point": a dot on the box's centre. On a LaserPecker it is a rectangle
  preview of a 0.1 mm square, exactly what LDS sends.
* **Circle** — the largest circle inside the box, for round work: a coin as wide as the design sits with its
  rim on it, where a box's corners would hang off the piece. LDS has no such mode. The galvo draws it with
  its pointer like any outline. A LaserPecker has no circle command, so on the LP5 the circle (180 straight
  pieces) is uploaded as a path file and previewed (`0x02` state 1), which traces it as a solid line. That
  needs the engraver's "Outline Preview" setting on (`g_view` 0), without which the firmware traces the
  file's box: it is asked at each circle frame and switched on if it is off, with a word in the status bar.
  Nothing else changes with it — it only decides how a previewed file is traced. Only machines whose
  firmware traces files (`Model.vector_preview`) offer the circle, so the LP2 has none.
* **Outline** — the design itself, as LDS' vector preview shows it: every shape and text in a visible layer
  along its outline, every image (raster or relief) as its box, turned with it (`job.frame_outlines`).
  Fills aren't hatched, since a frame is about where the edges land. Like the others it covers the whole
  document, not the selection. The LP5 uploads it as one path file and traces it like the circle; a design
  it already holds isn't sent again, and the device keeps its last 399 files itself, so framing often
  costs nothing. The galvo draws it with its pointer, which can't be switched off between two outlines,
  so the jumps between them show. A busy design makes a long loop, redrawn more slowly.

A shape the connected machine can't trace is greyed out, and a choice of one falls back to the box on
connecting. The safe-zone note checks the points the chosen shape passes through (every point of an
outline), so a circle that keeps clear of the LP5's corners frames without one. The icon shows the shape
chosen, so a frame that will trace a circle says so before it is pressed. A frame that leaves the bed is
refused, as Engrave refuses it: it would show where nothing can burn (`DeviceProfile.cannot_frame`, which
the command line's `frame` asks too). So is an outline frame of a design with nothing that has an outline.

## Not there yet

Node editing, rotation from the canvas, grouping, a spooler, device settings, merging an import into the
open document. See `TODO.md` for the gaps and `docs/ideas.md` for what could come.

**Some settings are not preferences.** A LaserPecker works out of the box; a galvo does not. Its scale and
the shape of its field belong to the lens screwed onto it, no protocol reveals either, and without them
every job is marked at a guessed size. So *Settings…* sits next to the machine picker, appears only for
the machine that needs it, and the dialog leads with the correction file and says what happens without
one. Values live in `QSettings` — a file under `~/.config` on Linux.

**Warnings are not failures.** `DeviceWorker.warned` carries what went wrong when the work continues
anyway: a correction file that has moved since it was chosen, or geometry a job could not express — a
bitmap or a fill on a vector machine. `failed` ends what was being attempted; a warning that stopped the
job would be a failure, and a failure reported quietly would be a lie. Burning less than the document
shows, silently, is the one outcome nobody can check afterwards: the workpiece looks finished either way.
