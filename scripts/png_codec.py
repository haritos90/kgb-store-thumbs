"""Pure-Python RGB565 math and RFC 2083 PNG decode, encode, and verification."""

import struct
import zlib

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_PNG_RAW_PIXELS = 4_096 * 4_096


def rgb888_to_rgb565(r: int, g: int, b: int) -> int:
    """Pack 8-bit RGB channels into rounded 16-bit RGB565."""
    r5 = (r * 31 + 127) // 255
    g6 = (g * 63 + 127) // 255
    b5 = (b * 31 + 127) // 255
    return (r5 << 11) | (g6 << 5) | b5


def rgb565_to_rgb888(val: int) -> tuple[int, int, int]:
    """Expand 16-bit RGB565 into 8-bit RGB channels."""
    r5 = (val >> 11) & 0x1F
    g6 = (val >> 5) & 0x3F
    b5 = val & 0x1F
    return (r5 << 3) | (r5 >> 2), (g6 << 2) | (g6 >> 4), (b5 << 3) | (b5 >> 2)


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload) & 0xFFFF_FFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def verify_png_bytes(data: bytes, expected_w: int, expected_h: int) -> None:
    """Strictly verify PNG signature, chunk CRCs, dimensions, and IEND."""
    if not data.startswith(PNG_SIG):
        raise ValueError("invalid PNG signature")
    pos = len(PNG_SIG)
    total = len(data)
    saw_ihdr = saw_idat = saw_iend = False
    while pos < total:
        if pos + 12 > total:
            raise ValueError("truncated PNG chunk header")
        length = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4 : pos + 8]
        end = pos + 8 + length
        if end + 4 > total:
            raise ValueError(f"truncated PNG chunk {kind!r}")
        payload = data[pos + 8 : end]
        stored_crc = struct.unpack_from(">I", data, end)[0]
        if stored_crc != (zlib.crc32(kind + payload) & 0xFFFF_FFFF):
            raise ValueError(f"PNG chunk {kind!r} CRC mismatch")
        if not saw_ihdr:
            if kind != b"IHDR" or length != 13:
                raise ValueError("PNG must start with 13-byte IHDR")
            w, h, depth, ctype, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if (w, h) != (expected_w, expected_h):
                raise ValueError(f"PNG dimensions {w}x{h} != {expected_w}x{expected_h}")
            if comp != 0 or filt != 0 or interlace not in (0, 1) or depth not in (1, 2, 4, 8, 16):
                raise ValueError("unsupported PNG IHDR parameters")
            if ctype not in (0, 2, 3, 4, 6):
                raise ValueError(f"unsupported PNG color type {ctype}")
            saw_ihdr = True
        elif kind == b"IDAT":
            saw_idat = True
        elif kind == b"IEND":
            if length != 0:
                raise ValueError("non-empty PNG IEND chunk")
            saw_iend = True
            if end + 4 != total:
                raise ValueError("trailing bytes after PNG IEND")
            break
        pos = end + 4
    if not (saw_ihdr and saw_idat and saw_iend):
        raise ValueError("incomplete PNG stream")


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter_scanlines(raw: bytes, height: int, bpp: int, stride: int) -> bytearray:
    expected = height * (1 + stride)
    if len(raw) != expected:
        raise ValueError(f"PNG scanline length {len(raw)} != {expected}")
    out = bytearray(height * stride)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        flt = raw[pos]
        pos += 1
        row = bytearray(raw[pos : pos + stride])
        pos += stride
        if flt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif flt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up_left = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth(left, prev[i], up_left)) & 0xFF
        elif flt != 0:
            raise ValueError(f"unsupported PNG filter {flt}")
        out[y * stride : (y + 1) * stride] = row
        prev = row
    return out


def decode_png_rgba(data: bytes) -> tuple[int, int, bytes]:
    """Decode non-interlaced PNG bytes into `(width, height, rgba_bytes)`."""
    if not data.startswith(PNG_SIG):
        raise ValueError("invalid PNG signature")
    pos, total = len(PNG_SIG), len(data)
    w = h = depth = ctype = 0
    plte = trns = b""
    idat_parts: list[bytes] = []
    saw_ihdr = False
    while pos < total:
        if pos + 12 > total:
            raise ValueError("truncated PNG chunk")
        length = struct.unpack_from(">I", data, pos)[0]
        kind = data[pos + 4 : pos + 8]
        end = pos + 8 + length
        if end + 4 > total:
            raise ValueError(f"truncated PNG chunk {kind!r}")
        payload = data[pos + 8 : end]
        if struct.unpack_from(">I", data, end)[0] != (zlib.crc32(kind + payload) & 0xFFFF_FFFF):
            raise ValueError(f"PNG chunk {kind!r} CRC mismatch")
        if kind == b"IHDR":
            if saw_ihdr or length != 13:
                raise ValueError("invalid PNG IHDR")
            w, h, depth, ctype, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if w <= 0 or h <= 0 or w * h > MAX_PNG_RAW_PIXELS:
                raise ValueError(f"PNG dimensions out of bounds: {w}x{h}")
            if comp != 0 or filt != 0 or interlace != 0:
                raise ValueError("only standard non-interlaced PNG supported without Pillow")
            saw_ihdr = True
        elif kind == b"PLTE":
            plte = payload
        elif kind == b"tRNS":
            trns = payload
        elif kind == b"IDAT":
            idat_parts.append(payload)
        elif kind == b"IEND":
            break
        pos = end + 4

    if not saw_ihdr or not idat_parts:
        raise ValueError("incomplete PNG image")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if channels is None:
        raise ValueError(f"unsupported PNG color type {ctype}")
    bits_per_pixel = channels * depth
    stride = (w * bits_per_pixel + 7) // 8
    pixels = _unfilter_scanlines(zlib.decompress(b"".join(idat_parts)), h, max(1, bits_per_pixel // 8), stride)

    if ctype == 6 and depth == 8:
        return w, h, bytes(pixels)
    rgba = bytearray(w * h * 4)
    if ctype == 2 and depth == 8:
        tr_rgb = struct.unpack(">HHH", trns) if len(trns) == 6 else None
        for i in range(w * h):
            r, g, b = pixels[3 * i], pixels[3 * i + 1], pixels[3 * i + 2]
            rgba[4 * i : 4 * i + 4] = bytes((r, g, b, 0 if tr_rgb == (r, g, b) else 255))
        return w, h, bytes(rgba)
    if ctype == 3:
        if not plte or len(plte) % 3 != 0:
            raise ValueError("missing or malformed PLTE chunk")
        n_pal = len(plte) // 3
        pal_rgba = [bytes((plte[3 * i], plte[3 * i + 1], plte[3 * i + 2], trns[i] if i < len(trns) else 255)) for i in range(n_pal)]
        mask, per_byte = (1 << depth) - 1, 8 // depth
        for y in range(h):
            row_off = y * stride
            for x in range(w):
                idx = (pixels[row_off + x // per_byte] >> (8 - depth * (1 + (x % per_byte)))) & mask
                if idx >= n_pal:
                    raise ValueError(f"PNG palette index {idx} out of range")
                rgba[4 * (y * w + x) : 4 * (y * w + x) + 4] = pal_rgba[idx]
        return w, h, bytes(rgba)
    if ctype == 0:
        max_val, tr_gray = (1 << depth) - 1, struct.unpack(">H", trns)[0] if len(trns) == 2 else None
        for y in range(h):
            row_off = y * stride
            for x in range(w):
                if depth == 16:
                    raw_g = struct.unpack_from(">H", pixels, row_off + 2 * x)[0]
                    v = raw_g >> 8
                elif depth == 8:
                    raw_g = v = pixels[row_off + x]
                else:
                    per_byte = 8 // depth
                    raw_g = (pixels[row_off + x // per_byte] >> (8 - depth * (1 + (x % per_byte)))) & max_val
                    v = (raw_g * 255 + max_val // 2) // max_val
                rgba[4 * (y * w + x) : 4 * (y * w + x) + 4] = bytes((v, v, v, 0 if raw_g == tr_gray else 255))
        return w, h, bytes(rgba)
    if ctype == 4 and depth in (8, 16):
        step = 2 if depth == 8 else 4
        for i in range(w * h):
            v, a = pixels[step * i], pixels[step * i + (1 if depth == 8 else 2)]
            rgba[4 * i : 4 * i + 4] = bytes((v, v, v, a))
        return w, h, bytes(rgba)
    if ctype in (2, 6) and depth == 16:
        step = 6 if ctype == 2 else 8
        for i in range(w * h):
            b0 = step * i
            rgba[4 * i : 4 * i + 4] = bytes((pixels[b0], pixels[b0 + 2], pixels[b0 + 4], pixels[b0 + 6] if ctype == 6 else 255))
        return w, h, bytes(rgba)
    raise ValueError(f"unsupported PNG color_type={ctype} bit_depth={depth}")


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Encode RGBA8 buffer as deterministic level-9 PNG."""
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA buffer length mismatch")
    pixels = [(rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]) for i in range(0, len(rgba), 4)]
    colors = sorted(set(pixels), key=lambda p: (p[3], p))
    has_alpha = any(c[3] < 255 for c in colors)
    extra: list[bytes] = []
    if len(colors) <= 256:
        depth, ctype = 8, 3
        extra.append(_png_chunk(b"PLTE", b"".join(bytes(c[:3]) for c in colors)))
        if has_alpha:
            extra.append(_png_chunk(b"tRNS", bytes(c[3] for c in colors if c[3] < 255)))
        place = {c: idx for idx, c in enumerate(colors)}
        scanlines = b"".join(b"\x00" + bytes(place[pixels[y * width + x]] for x in range(width)) for y in range(height))
    elif has_alpha:
        depth, ctype = 8, 6
        row_len = width * 4
        scanlines = b"".join(b"\x00" + rgba[y * row_len : (y + 1) * row_len] for y in range(height))
    else:
        depth, ctype = 8, 2
        scanlines = b"".join(b"\x00" + b"".join(bytes(pixels[y * width + x][:3]) for x in range(width)) for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, depth, ctype, 0, 0, 0)
    return b"".join([PNG_SIG, _png_chunk(b"IHDR", ihdr), *extra, _png_chunk(b"IDAT", zlib.compress(scanlines, 9)), _png_chunk(b"IEND", b"")])
