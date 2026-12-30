"""Aspect-preserving Lanczos framing and deterministic RGB565 median-cut quantization."""

import importlib.util
import io
import math
import sys
from collections import Counter
from pathlib import Path

try:
    from PIL import Image, ImageOps

    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_PIL = False


def _load(name: str):
    mod_name = f"scripts.{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).resolve().with_name(f"{name}.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


common = _load("common")
png_codec = _load("png_codec")

CLEAR_RGBA = (0, 0, 0, 0)


def want_pil(use_pil: bool | None) -> bool:
    """Resolve whether to execute the Pillow image backend."""
    if use_pil is None:
        return HAS_PIL
    if use_pil and not HAS_PIL:
        raise RuntimeError("Pillow requested but PIL is not installed")
    return use_pil


def compute_fit_plan(src_w: int, src_h: int, dst_w: int, dst_h: int, *, crop_threshold: float = 1.40) -> tuple:
    """Choose exact passthrough, smart center-crop, or clean dark-mat fit."""
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        raise ValueError("image dimensions must be positive")
    if (src_w, src_h) == (dst_w, dst_h):
        return ("exact",)
    src_ratio, dst_ratio = src_w / src_h, dst_w / dst_h
    if max(src_ratio / dst_ratio, dst_ratio / src_ratio) <= crop_threshold:
        if src_ratio > dst_ratio:
            crop_w = max(1, round(src_h * dst_ratio))
            left = (src_w - crop_w) // 2
            return ("crop", left, 0, left + crop_w, src_h)
        crop_h = max(1, round(src_w / dst_ratio))
        # Slight upward bias keeps top box-art titles framed.
        top = int((src_h - crop_h) * 0.40)
        return ("crop", 0, top, src_w, top + crop_h)
    scale = min(dst_w / src_w, dst_h / src_h)
    fit_w = max(1, min(dst_w, round(src_w * scale)))
    fit_h = max(1, min(dst_h, round(src_h * scale)))
    return ("mat", fit_w, fit_h, (dst_w - fit_w) // 2, (dst_h - fit_h) // 2)


def _crop_rgba(src_w: int, rgba: bytes, box: tuple[int, int, int, int]) -> tuple[int, int, bytes]:
    left, top, right, bottom = box
    out_w, out_h = right - left, bottom - top
    out = bytearray(out_w * out_h * 4)
    for y in range(out_h):
        s0, d0 = ((top + y) * src_w + left) * 4, y * out_w * 4
        out[d0 : d0 + out_w * 4] = rgba[s0 : s0 + out_w * 4]
    return out_w, out_h, bytes(out)


def _lanczos3(x: float) -> float:
    ax = abs(x)
    if ax < 1e-12:
        return 1.0
    if ax >= 3.0:
        return 0.0
    px = math.pi * ax
    return (math.sin(px) / px) * (math.sin(px / 3.0) / (px / 3.0))


def _resample_weights(src_len: int, dst_len: int) -> list[list[tuple[int, float]]]:
    scale = src_len / dst_len
    filt_scale = max(1.0, scale)
    radius = 3.0 * filt_scale
    table: list[list[tuple[int, float]]] = []
    for dst_i in range(dst_len):
        center = (dst_i + 0.5) * scale - 0.5
        lo = max(0, math.floor(center - radius))
        hi = min(src_len - 1, math.ceil(center + radius))
        weights = [(i, _lanczos3((i - center) / filt_scale)) for i in range(lo, hi + 1)]
        total = sum(w for _, w in weights)
        if total == 0.0:
            table.append([(max(0, min(src_len - 1, round(center))), 1.0)])
        else:
            table.append([(i, w / total) for i, w in weights if abs(w) > 1e-9])
    return table


def _clamp_u8(val: float) -> int:
    return max(0, min(255, round(val)))


def resize_lanczos3_rgba(src_w: int, src_h: int, rgba: bytes, dst_w: int, dst_h: int) -> bytes:
    """Resize RGBA8 buffer with separable 2-pass Lanczos-3 filtering."""
    if (src_w, src_h) == (dst_w, dst_h):
        return rgba
    x_weights = _resample_weights(src_w, dst_w)
    y_weights = _resample_weights(src_h, dst_h)
    horiz = [0.0] * (src_h * dst_w * 4)
    for y in range(src_h):
        row_base, dst_row = y * src_w * 4, y * dst_w * 4
        for dx, contrib in enumerate(x_weights):
            r = g = b = a = 0.0
            for sx, w in contrib:
                idx = row_base + sx * 4
                wa = w * (rgba[idx + 3] / 255.0)
                r += rgba[idx] * wa
                g += rgba[idx + 1] * wa
                b += rgba[idx + 2] * wa
                a += rgba[idx + 3] * w
            o = dst_row + dx * 4
            horiz[o], horiz[o + 1], horiz[o + 2], horiz[o + 3] = r, g, b, a

    out = bytearray(dst_w * dst_h * 4)
    for dy, contrib in enumerate(y_weights):
        dst_row = dy * dst_w * 4
        for dx in range(dst_w):
            r = g = b = a = 0.0
            for sy, w in contrib:
                idx = (sy * dst_w + dx) * 4
                r += horiz[idx] * w
                g += horiz[idx + 1] * w
                b += horiz[idx + 2] * w
                a += horiz[idx + 3] * w
            alpha = _clamp_u8(a)
            o = dst_row + dx * 4
            if alpha == 0:
                out[o : o + 4] = b"\x00\x00\x00\x00"
            else:
                inv = 255.0 / alpha
                out[o : o + 4] = bytes((_clamp_u8(r * inv), _clamp_u8(g * inv), _clamp_u8(b * inv), alpha))
    return bytes(out)


def _composite_on_mat(
    dst_w: int,
    dst_h: int,
    fg_w: int,
    fg_h: int,
    fg_rgba: bytes,
    off_x: int,
    off_y: int,
    mat_rgba: tuple[int, int, int, int],
) -> bytes:
    mr, mg, mb, ma = mat_rgba
    out = bytearray(bytes(mat_rgba) * (dst_w * dst_h))
    for y in range(fg_h):
        for x in range(fg_w):
            si, di = (y * fg_w + x) * 4, ((off_y + y) * dst_w + (off_x + x)) * 4
            r, g, b, a = fg_rgba[si], fg_rgba[si + 1], fg_rgba[si + 2], fg_rgba[si + 3]
            if ma == 0:
                out[di : di + 4] = bytes((r, g, b, a))
            elif a == 255:
                out[di : di + 4] = bytes((r, g, b, 255))
            elif a > 0:
                inv = 255 - a
                out[di : di + 4] = bytes(
                    (
                        (r * a + mr * inv + 127) // 255,
                        (g * a + mg * inv + 127) // 255,
                        (b * a + mb * inv + 127) // 255,
                        255,
                    )
                )
    return bytes(out)


def prepare_thumbnail_rgba(
    source: Path | bytes | tuple[int, int, bytes],
    width: int,
    height: int,
    *,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
    crop_threshold: float = common.DEFAULT_CROP_THRESHOLD,
    use_pil: bool | None = None,
) -> bytes:
    """Decode and frame an image into exact `width x height` RGBA8 bytes."""
    if width not in common.ALLOWED_SIDES or height not in common.ALLOWED_SIDES:
        raise ValueError(f"unsupported dimensions {width}x{height}")
    if codec not in common.CODEC_TO_NAME:
        raise ValueError(f"unsupported codec {codec}")
    mat_color = CLEAR_RGBA if codec == common.CODEC_PAL8A1_RGB565_ZLIB else common.DARK_MAT_RGBA

    if want_pil(use_pil):
        assert Image is not None and ImageOps is not None
        if isinstance(source, tuple):
            im = Image.frombytes("RGBA", (source[0], source[1]), source[2])
        else:
            raw_bytes = source if isinstance(source, bytes) else common.safe_read_regular_file(source, max_bytes=common.MAX_FILE_BYTES)
            try:
                with Image.open(io.BytesIO(raw_bytes)) as opened:
                    im = ImageOps.exif_transpose(opened).convert("RGBA")
            except Image.DecompressionBombError as err:
                raise ValueError(f"oversized source image: {err}") from None
        plan = compute_fit_plan(im.width, im.height, width, height, crop_threshold=crop_threshold)
        if plan[0] == "exact":
            fitted = im
        elif plan[0] == "crop":
            fitted = im.crop(plan[1:5]).resize((width, height), Image.Resampling.LANCZOS)
        else:
            _, fw, fh, ox, oy = plan
            canvas = Image.new("RGBA", (width, height), mat_color)
            canvas.alpha_composite(im.resize((fw, fh), Image.Resampling.LANCZOS), (ox, oy))
            fitted = canvas
        if codec == common.CODEC_PAL8_RGB565_ZLIB:
            bg = Image.new("RGBA", (width, height), common.DARK_MAT_RGBA)
            bg.alpha_composite(fitted)
            fitted = bg
        return fitted.tobytes("raw", "RGBA")

    if isinstance(source, tuple):
        sw, sh, raw = source
    else:
        raw_bytes = source if isinstance(source, bytes) else common.safe_read_regular_file(source, max_bytes=common.MAX_FILE_BYTES)
        sw, sh, raw = png_codec.decode_png_rgba(raw_bytes)
    plan = compute_fit_plan(sw, sh, width, height, crop_threshold=crop_threshold)
    if plan[0] == "exact":
        return _composite_on_mat(width, height, sw, sh, raw, 0, 0, common.DARK_MAT_RGBA) if codec == 1 else raw
    if plan[0] == "crop":
        cw, ch, cropped = _crop_rgba(sw, raw, plan[1:5])
        resized = resize_lanczos3_rgba(cw, ch, cropped, width, height)
        return _composite_on_mat(width, height, width, height, resized, 0, 0, common.DARK_MAT_RGBA) if codec == 1 else resized
    _, fw, fh, ox, oy = plan
    return _composite_on_mat(width, height, fw, fh, resize_lanczos3_rgba(sw, sh, raw, fw, fh), ox, oy, mat_color)


def _box_split_key(box: list[tuple[tuple[int, int, int], int]]) -> tuple[int, int, int, tuple[int, int, int]]:
    spans = [max(c[ch] for c, _ in box) - min(c[ch] for c, _ in box) for ch in range(3)]
    best_span = max(spans)
    return best_span, sum(cnt for _, cnt in box), -spans.index(best_span), min(c for c, _ in box)


def quantize_rgb565(
    width: int,
    height: int,
    rgba: bytes,
    *,
    transparent_index_zero: bool,
    max_colors: int = 128,
    use_pil: bool | None = None,
) -> tuple[list[int], bytes]:
    """Quantize RGBA8 image into canonical RGB565 palette and u8 indices."""
    if not (1 <= max_colors <= 256):
        raise ValueError(f"max_colors must be 1..=256, got {max_colors}")
    pixel_count = width * height
    if len(rgba) != pixel_count * 4:
        raise ValueError("RGBA buffer size mismatch")
    max_opaque = max_colors - 1 if transparent_index_zero else max_colors
    if max_opaque < 1:
        raise ValueError("max_colors must allow at least one opaque entry")

    mr, mg, mb, _ = common.DARK_MAT_RGBA
    opaque_pos: list[int] = []
    opaque_rgb: list[tuple[int, int, int]] = []
    hist: Counter[tuple[int, int, int]] = Counter()
    for idx in range(pixel_count):
        b0 = idx * 4
        r, g, b, a = rgba[b0], rgba[b0 + 1], rgba[b0 + 2], rgba[b0 + 3]
        if transparent_index_zero and a < 128:
            continue
        if a < 255:
            inv = 255 - a
            r = (r * a + mr * inv + 127) // 255
            g = (g * a + mg * inv + 127) // 255
            b = (b * a + mb * inv + 127) // 255
        rgb = (r, g, b)
        opaque_pos.append(idx)
        opaque_rgb.append(rgb)
        hist[rgb] += 1

    if not hist:
        return [0], bytes(pixel_count)

    # Keep exact lossless RGB565 palette when unique colors already fit.
    unique_565 = sorted({png_codec.rgb888_to_rgb565(*rgb) for rgb in hist})
    offset = 1 if transparent_index_zero else 0
    if len(unique_565) <= max_opaque:
        palette = ([0] + unique_565) if transparent_index_zero else unique_565
        lut = {val: i + offset for i, val in enumerate(unique_565)}
        indices = bytearray(pixel_count)
        for pix_i, rgb in zip(opaque_pos, opaque_rgb):
            indices[pix_i] = lut[png_codec.rgb888_to_rgb565(*rgb)]
        return palette, bytes(indices)

    if want_pil(use_pil):
        assert Image is not None
        strip_bytes = b"".join(bytes(rgb) for rgb in opaque_rgb)
        quant = Image.frombytes("RGB", (len(opaque_rgb), 1), strip_bytes).quantize(
            colors=max_opaque, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE
        )
        raw_pal = quant.getpalette() or []
        raw_idx = list(quant.getdata())
        raw_to_565 = {
            ri: png_codec.rgb888_to_rgb565(raw_pal[3 * ri], raw_pal[3 * ri + 1], raw_pal[3 * ri + 2])
            for ri in set(raw_idx)
        }
        opaque_pal = sorted(set(raw_to_565.values()))
        palette = ([0] + opaque_pal) if transparent_index_zero else opaque_pal
        lut = {val: i + offset for i, val in enumerate(opaque_pal)}
        indices = bytearray(pixel_count)
        for pix_i, ri in zip(opaque_pos, raw_idx):
            indices[pix_i] = lut[raw_to_565[ri]]
        return palette, bytes(indices)

    # Pure-Python deterministic median-cut fallback.
    boxes: list[list[tuple[tuple[int, int, int], int]]] = [sorted(hist.items())]
    while len(boxes) < max_opaque:
        splittable = [i for i, b in enumerate(boxes) if len(b) > 1]
        if not splittable:
            break
        box = boxes.pop(max(splittable, key=lambda i: _box_split_key(boxes[i])))
        spans = [max(c[ch] for c, _ in box) - min(c[ch] for c, _ in box) for ch in range(3)]
        ch = spans.index(max(spans))
        box.sort(key=lambda item: (item[0][ch], item[0][0], item[0][1], item[0][2]))
        half, acc, cut = sum(cnt for _, cnt in box) / 2.0, 0, 1
        for i, (_, cnt) in enumerate(box[:-1], start=1):
            acc += cnt
            cut = i
            if acc >= half:
                break
        boxes.extend((box[:cut], box[cut:]))

    opaque_pal = sorted(
        {
            png_codec.rgb888_to_rgb565(
                sum(c[0] * cnt for c, cnt in b) // sum(cnt for _, cnt in b),
                sum(c[1] * cnt for c, cnt in b) // sum(cnt for _, cnt in b),
                sum(c[2] * cnt for c, cnt in b) // sum(cnt for _, cnt in b),
            )
            for b in boxes
        }
    )
    palette = ([0] + opaque_pal) if transparent_index_zero else opaque_pal
    expanded = [png_codec.rgb565_to_rgb888(val) for val in opaque_pal]
    nearest: dict[tuple[int, int, int], int] = {}
    for rgb in hist:
        r, g, b = rgb
        best_i, best_d = 0, 1 << 30
        for p_i, (pr, pg, pb) in enumerate(expanded):
            d = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
            if d < best_d:
                best_d, best_i = d, p_i
                if d == 0:
                    break
        nearest[rgb] = best_i + offset

    indices = bytearray(pixel_count)
    for pix_i, rgb in zip(opaque_pos, opaque_rgb):
        indices[pix_i] = nearest[rgb]
    return palette, bytes(indices)
