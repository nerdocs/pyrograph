"""Turn an image into the raster payload the device expects.

The engraver only understands pure black/white, so a grayscale image is Floyd-Steinberg dithered first —
the same approach LDS takes in its ``image_to_dither_stream`` WASM routine. Two payload encodings exist:
one byte per pixel (``0x10``) or one bit per pixel (``0x60``), see ``docs/protocol.md`` §5.3.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Raster:
    """A dithered image ready for upload."""

    width: int
    height: int
    payload: bytes
    packed: bool


def unpack_bits(packed: bytes, width: int, height: int) -> list[int]:
    """The inverse of :func:`pack_bits`: one value per pixel, 0 = burn, 255 = skip."""
    stride = (width + 7) // 8
    return [
        255 if packed[y * stride + (x >> 3)] & (0x80 >> (x & 7)) else 0
        for y in range(height)
        for x in range(width)
    ]


def pad_columns(raster: Raster, left: int = 1, right: int = 1) -> Raster:
    """Add blank (non-burning) columns to the sides of a raster, packed or not. See :func:`pad_for_upload`."""
    width = raster.width + left + right
    pixels = unpack_bits(raster.payload, raster.width, raster.height) if raster.packed else raster.payload
    padded = bytearray()
    for y in range(raster.height):
        padded += b"\xff" * left
        padded += bytes(pixels[y * raster.width : (y + 1) * raster.width])
        padded += b"\xff" * right
    if raster.packed:
        return Raster(width, raster.height, pack_bits(list(padded), width, raster.height), packed=True)
    return Raster(width, raster.height, bytes(padded), packed=False)


def pad_for_upload(raster: Raster, x_mm: float, dpi: float) -> tuple[Raster, float]:
    """The raster with a blank column on each side, and the X origin that keeps the motif in place.

    An LP5 burns a stray horizontal line across every row whose first *and* last pixel both burn
    (measured on firmware 8.0.0, at every resolution, and gone with this padding). Every raster gets it:
    blank columns cost nothing on any model. The origin moves one pixel left to make room; at the left
    edge of the bed there is none, so only the right side is padded — one blank end is enough.

    Returns the padded raster and the new ``x_mm``, which truncates to exactly one device pixel less.
    """
    scale = dpi / 25.4
    nx = max(0, int(x_mm * scale))
    left = 1 if nx > 0 else 0
    # Half a pixel in, so the truncation to device pixels lands on nx - left and not one short.
    return pad_columns(raster, left=left, right=1), (nx - left + 0.5) / scale


def adjust_levels(pixels: list[int], brightness: float = 0.0, contrast: float = 0.0) -> list[int]:
    """Shift brightness and stretch contrast before dithering. Both range from -100 to 100, 0 = unchanged.

    A photograph almost never dithers well as it comes: the dither only decides black or white per pixel,
    so everything depends on where the midtones sit beforehand. The vendor pipeline takes the same two
    knobs (``image_to_dither_stream``); its arithmetic lives in WASM and is not readable, so this is the
    conventional formula — contrast pivots around mid grey, brightness is a plain offset.
    """
    offset = brightness * 2.55
    c = contrast * 2.55
    factor = (259.0 * (c + 255.0)) / (255.0 * (259.0 - c))
    return [min(255, max(0, round(factor * (p - 128) + 128 + offset))) for p in pixels]


def dither(pixels: list[int], width: int, height: int, inverse: bool = False) -> list[int]:
    """Floyd-Steinberg dither a grayscale buffer to 0 (burn) / 255 (skip)."""
    buf = [float(p) for p in pixels]
    for y in range(height):
        for x in range(width):
            i = y * width + x
            old = buf[i]
            new = 255.0 if old >= 128 else 0.0
            buf[i] = new
            err = old - new
            if x + 1 < width:
                buf[i + 1] += err * 7 / 16
            if y + 1 < height:
                if x > 0:
                    buf[i + width - 1] += err * 3 / 16
                buf[i + width] += err * 5 / 16
                if x + 1 < width:
                    buf[i + width + 1] += err * 1 / 16
    out = [0 if v < 128 else 255 for v in buf]
    if inverse:
        out = [255 - v for v in out]
    return out


def pack_bits(mono: list[int], width: int, height: int) -> bytes:
    """One bit per pixel, MSB first, each row padded to a full byte. 0 = burn."""
    stride = (width + 7) // 8
    out = bytearray(stride * height)
    for y in range(height):
        row = y * stride
        for x in range(width):
            if mono[y * width + x]:  # 255 = skip → bit set
                out[row + (x >> 3)] |= 0x80 >> (x & 7)
    return bytes(out)


def image_to_raster(
    image,
    width_mm: float,
    dpi: float,
    packed: bool = False,
    inverse: bool = False,
    brightness: float = 0.0,
    contrast: float = 0.0,
) -> Raster:
    """Scale a Pillow image to the requested physical width at ``dpi``, adjust levels and dither it.

    The height follows from the image's aspect ratio. Pair this with :func:`raster_to_image` to judge
    ``brightness`` and ``contrast`` on screen before burning them into a workpiece.
    """
    from PIL import Image

    scale = dpi / 25.4  # pixels per millimetre
    target_w = max(1, round(width_mm * scale))
    target_h = max(1, round(target_w * image.height / image.width))
    grey = image.convert("L").resize((target_w, target_h), Image.LANCZOS)
    pixels = list(grey.tobytes())
    if brightness or contrast:
        pixels = adjust_levels(pixels, brightness, contrast)
    mono = dither(pixels, target_w, target_h, inverse)

    if packed:
        payload = pack_bits(mono, target_w, target_h)
    else:
        payload = bytes(mono)
    return Raster(width=target_w, height=target_h, payload=payload, packed=packed)


def raster_to_image(raster: Raster):
    """Turn a raster back into a Pillow image — what the device will actually burn, as a preview."""
    from PIL import Image

    if not raster.packed:
        return Image.frombytes("L", (raster.width, raster.height), raster.payload)
    image = Image.frombytes("1", (raster.width, raster.height), raster.payload)
    return image.convert("L")


def file_id_from_name(name: str) -> int:
    """Derive the 32-bit file ID from a name, mirroring LDS' MD5-based scheme.

    This is the vendor's scheme and what "start by name" would need. It is **not** what an upload should
    use — see :func:`file_id_for_raster` for why.
    """
    import hashlib

    return int.from_bytes(hashlib.md5(name.encode("utf-8")).digest()[:4], "big")


def file_id_for_raster(raster: Raster, nx: int, ny: int, px: int, dpi: float) -> int:
    """The file ID an upload should carry: derived from what will be burnt, not from the job's name.

    The device keeps a file per ID and treats the ID as the identity of its content — LDS queries whether
    an ID is already stored and skips the upload if it is. A host that names its jobs after the layer, or
    anything else that stays the same between runs, therefore uploads a new image under an ID the device
    already has, and the next print starts the *old* file. Measured on hardware: the previous motif was
    engraved a second time and the new one never appeared.

    Hashing the payload and the geometry that goes into the header makes the ID change exactly when the
    result changes. Sending the same image twice stays idempotent, which is what the vendor's cache
    expects; sending a different one cannot collide.
    """
    import hashlib
    import struct

    digest = hashlib.md5()
    digest.update(
        struct.pack(">HHHHBH?", raster.width, raster.height, nx, ny, px, int(dpi), raster.packed)
    )
    digest.update(raster.payload)
    return int.from_bytes(digest.digest()[:4], "big")
