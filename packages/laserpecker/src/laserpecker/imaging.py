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


def packed(raster: Raster) -> Raster:
    """The same raster at one bit per pixel (``0x60``); a raster that is already packed comes back as it is."""
    if raster.packed:
        return raster
    return Raster(raster.width, raster.height, pack_bits(list(raster.payload), raster.width, raster.height), packed=True)


#: Dots whose output (``255 − pixel``) is this or less are skipped by an LP5 (``0x080284d2`` in 8.0.9).
SKIPPED_DOT_OUTPUT = 15


def dot_output(power: int) -> int:
    """The output level (0–255) a burnt dot gets for ``power`` percent; never so low that it is skipped."""
    return max(SKIPPED_DOT_OUTPUT + 1, min(255, round(power * 255 / 100)))


def with_dot_power(raster: Raster, power: int) -> Raster:
    """The raster with each pixel's darkness (``255 − pixel``) scaled to ``power`` percent: black fires at
    :func:`dot_output`, a grey at its share of that, white not at all.

    For a machine that fires each dot of an unpacked (``0x10``) raster at ``255 − pixel`` and ignores print
    start's power, as an LP5 does (``Model.pixel_power``; firmware 8.0.9, on the machine a grey ramp stepped
    lighter patch by patch with both lasers): the layer's power then means what it means on an LP2, where the
    firmware scales the greys by print start's power itself. Only for an unpacked raster: a packed one has
    one bit per pixel and no room for a level.
    """
    if raster.packed:
        raise ValueError("a packed raster has no grey levels to carry a power")
    full = dot_output(power)
    payload = bytes(255 - round((255 - pixel) * full / 255) for pixel in raster.payload)
    return Raster(raster.width, raster.height, payload, packed=False)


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


def dither_image(grey, inverse: bool = False):
    """Floyd-Steinberg dither a Pillow greyscale image to an ``L`` image of 0 (burn) / 255 (skip).

    Pillow's own dither, in C: fast enough to redraw on every slider move, and the one place every raster
    is dithered, so what the canvas shows is what burns. LDS' WASM dither differs from a textbook one too
    (``docs/protocol.md`` §5.3); the device only sees a black-and-white image either way.
    """
    from PIL import Image, ImageOps

    mono = grey.convert("L").convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    return ImageOps.invert(mono) if inverse else mono


def dither(pixels: list[int], width: int, height: int, inverse: bool = False) -> list[int]:
    """Floyd-Steinberg dither a grayscale buffer to 0 (burn) / 255 (skip). See :func:`dither_image`."""
    from PIL import Image

    grey = Image.frombytes("L", (width, height), bytes(pixels))
    return list(dither_image(grey, inverse).tobytes())


def levels_table(brightness: float = 0.0, contrast: float = 0.0) -> list[int]:
    """:func:`adjust_levels` as a 256-entry lookup table, for Pillow's ``Image.point``."""
    return adjust_levels(list(range(256)), brightness, contrast)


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
    if brightness or contrast:
        grey = grey.point(levels_table(brightness, contrast))
    mono = list(dither_image(grey, inverse).tobytes())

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
