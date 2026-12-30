#!/usr/bin/env python3
"""Deterministic KGI1 icon atlas compiler and pure-Python binary verifier."""

import argparse
import importlib.util
import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path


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
img_quant = _load("img_quant")

HAS_PIL = img_quant.HAS_PIL
prepare_thumbnail_rgba = img_quant.prepare_thumbnail_rgba


@dataclass(frozen=True)
class Kgi1Info:
    """Verified metadata summary for one KGI1 binary atlas."""

    version: int
    width: int
    height: int
    codec: int
    codec_name: str
    entry_count: int
    blob_count: int
    data_off: int
    file_bytes: int
    sha256: str
    min_blob_bytes: int
    max_blob_bytes: int
    avg_blob_bytes: float


def encode_rgba_to_blob(
    width: int,
    height: int,
    rgba: bytes,
    *,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
    max_colors: int = common.DEFAULT_MAX_COLORS,
    use_pil: bool | None = None,
) -> bytes:
    """Encode framed `width x height` RGBA8 bytes into one KGI1 blob payload."""
    if width not in common.ALLOWED_SIDES or height not in common.ALLOWED_SIDES:
        raise ValueError(f"unsupported dimensions {width}x{height}")
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA buffer size mismatch")

    if codec == common.CODEC_PNG:
        png_bytes = png_codec.encode_png_rgba(width, height, rgba)
        if len(png_bytes) > common.MAX_BLOB_BYTES:
            pal, indices = img_quant.quantize_rgb565(
                width, height, rgba, transparent_index_zero=False, max_colors=max_colors, use_pil=use_pil
            )
            q_rgba = bytearray(width * height * 4)
            for i, p_idx in enumerate(indices):
                r, g, b = png_codec.rgb565_to_rgb888(pal[p_idx])
                q_rgba[4 * i : 4 * i + 4] = bytes((r, g, b, 255))
            png_bytes = png_codec.encode_png_rgba(width, height, bytes(q_rgba))
        if len(png_bytes) > common.MAX_BLOB_BYTES:
            raise ValueError(f"PNG blob {len(png_bytes)}B exceeds {common.MAX_BLOB_BYTES}B")
        return png_bytes

    if codec not in (common.CODEC_PAL8_RGB565_ZLIB, common.CODEC_PAL8A1_RGB565_ZLIB):
        raise ValueError(f"unsupported codec {codec}")

    palette, indices = img_quant.quantize_rgb565(
        width,
        height,
        rgba,
        transparent_index_zero=(codec == common.CODEC_PAL8A1_RGB565_ZLIB),
        max_colors=max_colors,
        use_pil=use_pil,
    )
    if not (1 <= len(palette) <= 256):
        raise ValueError(f"invalid palette length {len(palette)}")
    raw_payload = bytes([len(palette) - 1]) + struct.pack(f"<{len(palette)}H", *palette) + indices
    blob = common.compress_zlib(raw_payload)
    if len(blob) > common.MAX_BLOB_BYTES:
        raise ValueError(f"compressed blob {len(blob)}B exceeds {common.MAX_BLOB_BYTES}B")
    return blob


def encode_image_to_blob(
    source: Path | bytes | tuple[int, int, bytes],
    width: int,
    height: int,
    *,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
    max_colors: int = common.DEFAULT_MAX_COLORS,
    crop_threshold: float = common.DEFAULT_CROP_THRESHOLD,
    use_pil: bool | None = None,
) -> bytes:
    """Decode, frame, quantize, and compress one thumbnail into a KGI1 blob."""
    rgba = prepare_thumbnail_rgba(
        source, width, height, codec=codec, crop_threshold=crop_threshold, use_pil=use_pil
    )
    return encode_rgba_to_blob(width, height, rgba, codec=codec, max_colors=max_colors, use_pil=use_pil)


def build_kgi1_bytes(
    entries: dict[str, bytes],
    *,
    width: int,
    height: int,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
) -> bytes:
    """Pack `{canonical_key: blob_bytes}` into a deterministic KGI1 binary atlas."""
    if width not in common.ALLOWED_SIDES or height not in common.ALLOWED_SIDES:
        raise ValueError(f"unsupported dimensions {width}x{height}")
    if codec not in common.CODEC_TO_NAME:
        raise ValueError(f"unsupported codec {codec}")

    hashed: dict[int, tuple[str, bytes]] = {}
    for raw_key, blob in entries.items():
        canon = common.canonicalize_key(raw_key)
        if not blob or len(blob) > common.MAX_BLOB_BYTES:
            raise ValueError(f"blob for {canon!r} size {len(blob)} out of 1..={common.MAX_BLOB_BYTES}")
        kh = common.key_hash_u64(canon)
        existing = hashed.get(kh)
        if existing is not None:
            if existing[0] == canon:
                if existing[1] != blob:
                    raise ValueError(f"conflicting blobs for canonical key {canon!r}")
                continue
            raise ValueError(f"64-bit key_hash collision between {existing[0]!r} and {canon!r}")
        hashed[kh] = (canon, blob)

    entry_count = len(hashed)
    if entry_count > common.MAX_ENTRIES:
        raise ValueError(f"entry_count {entry_count} exceeds {common.MAX_ENTRIES}")

    data_off = common.KGI1_HEADER_BYTES + entry_count * common.KGI1_ENTRY_BYTES
    blob_offsets: dict[bytes, int] = {}
    unique_blobs: list[bytes] = []
    cursor = data_off
    index_parts: list[bytes] = []

    for kh, (_, blob) in sorted(hashed.items(), key=lambda item: item[0]):
        off = blob_offsets.get(blob)
        if off is None:
            off = cursor
            blob_offsets[blob] = off
            unique_blobs.append(blob)
            cursor += len(blob)
        index_parts.append(struct.pack("<QII", kh, off, len(blob)))

    if cursor > common.MAX_FILE_BYTES:
        raise ValueError(f"KGI1 file size {cursor} exceeds {common.MAX_FILE_BYTES}")

    head20 = struct.pack(
        "<4sBBBBIII",
        common.KGI1_MAGIC,
        common.KGI1_VERSION,
        width,
        height,
        codec,
        entry_count,
        len(unique_blobs),
        data_off,
    )
    header_crc = zlib.crc32(head20) & 0xFFFF_FFFF
    return b"".join([head20, struct.pack("<I", header_crc), *index_parts, *unique_blobs])


def decode_kgi1_blob(blob: bytes, width: int, height: int, codec: int) -> bytes:
    """Decode and round-trip verify one KGI1 blob into RGBA8 bytes."""
    if codec == common.CODEC_PNG:
        png_codec.verify_png_bytes(blob, width, height)
        w, h, rgba = png_codec.decode_png_rgba(blob)
        if (w, h) != (width, height):
            raise ValueError(f"decoded PNG {w}x{h} != {width}x{height}")
        return rgba

    if codec not in (common.CODEC_PAL8_RGB565_ZLIB, common.CODEC_PAL8A1_RGB565_ZLIB):
        raise ValueError(f"unsupported codec {codec}")

    max_raw = 1 + 2 * 256 + width * height
    raw = common.verify_zlib_stream(blob, max_packed=common.MAX_BLOB_BYTES, max_raw=max_raw, context="KGI1 blob")
    if len(raw) < 1:
        raise ValueError("KGI1 blob missing pal_len_m1 byte")
    pal_len = raw[0] + 1
    expected_len = 1 + 2 * pal_len + width * height
    if len(raw) != expected_len:
        raise ValueError(f"KGI1 blob raw len {len(raw)} != expected {expected_len}")

    pal = struct.unpack_from(f"<{pal_len}H", raw, 1)
    indices = raw[1 + 2 * pal_len :]
    transparent_zero = codec == common.CODEC_PAL8A1_RGB565_ZLIB

    pal_rgba: list[bytes] = []
    for p_idx, val in enumerate(pal):
        if transparent_zero and p_idx == 0:
            pal_rgba.append(b"\x00\x00\x00\x00")
            continue
        r, g, b = png_codec.rgb565_to_rgb888(val)
        if png_codec.rgb888_to_rgb565(r, g, b) != val:
            raise ValueError(f"RGB565 round-trip failed for 0x{val:04x}")
        pal_rgba.append(bytes((r, g, b, 255)))

    out = bytearray(width * height * 4)
    for pix_i, p_idx in enumerate(indices):
        if p_idx >= pal_len:
            raise ValueError(f"pixel index {p_idx} >= palette length {pal_len}")
        out[4 * pix_i : 4 * pix_i + 4] = pal_rgba[p_idx]
    return bytes(out)


def verify_kgi1_bytes(data: bytes, *, context: str = "KGI1") -> Kgi1Info:
    """Strictly verify a KGI1 binary buffer in pure Python."""
    file_bytes = len(data)
    if file_bytes < common.KGI1_HEADER_BYTES:
        raise ValueError(f"{context}: file too small ({file_bytes} bytes)")
    if file_bytes > common.MAX_FILE_BYTES:
        raise ValueError(f"{context}: file size {file_bytes} exceeds {common.MAX_FILE_BYTES}")

    magic, version, width, height, codec, entry_count, blob_count, data_off, stored_crc = struct.unpack_from(
        "<4sBBBBIIII", data, 0
    )
    if magic != common.KGI1_MAGIC:
        raise ValueError(f"{context}: invalid magic {magic!r}")
    if version != common.KGI1_VERSION:
        raise ValueError(f"{context}: unsupported version {version}")
    if width not in common.ALLOWED_SIDES or height not in common.ALLOWED_SIDES:
        raise ValueError(f"{context}: invalid dimensions {width}x{height}")
    if codec not in common.CODEC_TO_NAME:
        raise ValueError(f"{context}: invalid codec {codec}")
    if entry_count > common.MAX_ENTRIES:
        raise ValueError(f"{context}: entry_count {entry_count} exceeds {common.MAX_ENTRIES}")
    if blob_count > entry_count or (entry_count == 0) != (blob_count == 0):
        raise ValueError(f"{context}: inconsistent blob_count {blob_count} for entry_count {entry_count}")

    expected_data_off = common.KGI1_HEADER_BYTES + entry_count * common.KGI1_ENTRY_BYTES
    if data_off != expected_data_off or data_off > file_bytes:
        raise ValueError(f"{context}: invalid data_off {data_off} (expected {expected_data_off})")

    actual_crc = zlib.crc32(data[0:20]) & 0xFFFF_FFFF
    if stored_crc != actual_crc:
        raise ValueError(f"{context}: header CRC32 mismatch (0x{stored_crc:08x} != 0x{actual_crc:08x})")

    prev_hash = -1
    spans: set[tuple[int, int]] = set()
    for i in range(entry_count):
        kh, blob_off, blob_len = struct.unpack_from("<QII", data, common.KGI1_HEADER_BYTES + i * common.KGI1_ENTRY_BYTES)
        if i > 0 and kh <= prev_hash:
            raise ValueError(f"{context}: index not strictly ascending at entry {i}")
        prev_hash = kh
        if blob_off < data_off:
            raise ValueError(f"{context}: entry {i} blob_off {blob_off} < data_off {data_off}")
        if blob_len == 0 or blob_len > common.MAX_BLOB_BYTES:
            raise ValueError(f"{context}: entry {i} blob_len {blob_len} out of 1..={common.MAX_BLOB_BYTES}")
        if blob_off + blob_len > file_bytes:
            raise ValueError(f"{context}: entry {i} blob exceeds EOF")
        spans.add((blob_off, blob_len))

    if len(spans) != blob_count:
        raise ValueError(f"{context}: unique blob spans {len(spans)} != header blob_count {blob_count}")

    cursor = data_off
    min_blob = max_blob = total_blob = 0
    for blob_off, blob_len in sorted(spans, key=lambda s: s[0]):
        if blob_off != cursor:
            raise ValueError(f"{context}: non-contiguous blob region at {blob_off} (expected {cursor})")
        decode_kgi1_blob(data[blob_off : blob_off + blob_len], width, height, codec)
        min_blob = blob_len if min_blob == 0 else min(min_blob, blob_len)
        max_blob = max(max_blob, blob_len)
        total_blob += blob_len
        cursor += blob_len

    if cursor != file_bytes:
        raise ValueError(f"{context}: trailing unreferenced bytes ({file_bytes - cursor}B)")

    return Kgi1Info(
        version=version,
        width=width,
        height=height,
        codec=codec,
        codec_name=common.CODEC_TO_NAME[codec],
        entry_count=entry_count,
        blob_count=blob_count,
        data_off=data_off,
        file_bytes=file_bytes,
        sha256=common.sha256_bytes(data),
        min_blob_bytes=min_blob,
        max_blob_bytes=max_blob,
        avg_blob_bytes=(total_blob / blob_count) if blob_count else 0.0,
    )


def verify_kgi1(path: Path) -> Kgi1Info:
    """Read and strictly verify a `.kgi1` file on disk in pure Python."""
    return verify_kgi1_bytes(common.safe_read_regular_file(path, max_bytes=common.MAX_FILE_BYTES), context=str(path))


def lookup_kgi1(data: bytes, raw_key: str) -> bytes | None:
    """Binary-search `raw_key` in a verified KGI1 buffer and decode RGBA8."""
    magic, version, width, height, codec, entry_count, _, _, _ = struct.unpack_from("<4sBBBBIIII", data, 0)
    if magic != common.KGI1_MAGIC or version != common.KGI1_VERSION:
        raise ValueError("invalid KGI1 header")
    target = common.key_hash_u64(raw_key)
    lo, hi = 0, entry_count
    while lo < hi:
        mid = (lo + hi) // 2
        kh, blob_off, blob_len = struct.unpack_from("<QII", data, common.KGI1_HEADER_BYTES + mid * common.KGI1_ENTRY_BYTES)
        if kh == target:
            return decode_kgi1_blob(data[blob_off : blob_off + blob_len], width, height, codec)
        if kh < target:
            lo = mid + 1
        else:
            hi = mid
    return None


def compile_kgi1_from_sources(
    key_to_source: dict[str, Path | bytes | tuple[int, int, bytes]],
    out_path: Path,
    *,
    width: int,
    height: int,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
    max_colors: int = common.DEFAULT_MAX_COLORS,
    use_pil: bool | None = None,
    skip_corrupt: bool = False,
) -> Kgi1Info:
    """Encode keys to images, deduplicate blobs, write atomically, and verify."""
    encoded_by_src: dict[Path | bytes, bytes] = {}
    failed_src: set[Path | bytes] = set()
    entries: dict[str, bytes] = {}
    skipped = 0
    for raw_key in sorted(key_to_source):
        src = key_to_source[raw_key]
        cache_key = src if isinstance(src, (Path, bytes)) else None
        if cache_key is not None and cache_key in failed_src:
            skipped += 1
            continue
        blob = encoded_by_src.get(cache_key) if cache_key is not None else None
        if blob is None:
            try:
                blob = encode_image_to_blob(src, width, height, codec=codec, max_colors=max_colors, use_pil=use_pil)
            except (OSError, ValueError, SyntaxError, RuntimeError) as err:
                if not skip_corrupt:
                    raise
                if cache_key is not None:
                    failed_src.add(cache_key)
                skipped += 1
                label = src if isinstance(src, Path) else raw_key
                print(f"warning: skipping unreadable image {label}: {err}", file=sys.stderr)
                continue
            if cache_key is not None:
                encoded_by_src[cache_key] = blob
        entries[raw_key] = blob
    if key_to_source and not entries:
        raise ValueError(f"all {len(key_to_source)} source images failed to decode for {out_path.name}")
    if skipped:
        print(f"note: skipped {skipped} unreadable image entries while building {out_path.name}", file=sys.stderr)
    packed = build_kgi1_bytes(entries, width=width, height=height, codec=codec)
    info = verify_kgi1_bytes(packed, context=str(out_path))
    common.write_bytes_atomic(out_path, packed)
    return info


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compile or verify deterministic KGI1 icon atlases.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify", type=Path, help="Verify an existing .kgi1 file in pure Python")
    mode.add_argument("--manifest", type=Path, help="TSV file with `key\\tpath` columns to pack")
    parser.add_argument("--out", type=Path, help="Output .kgi1 path (required with --manifest)")
    parser.add_argument("--size", type=int, choices=(32, 48), default=48, help="Square icon side (32 or 48)")
    parser.add_argument("--codec", choices=tuple(common.NAME_TO_CODEC), default="pal8_rgb565_zlib")
    parser.add_argument("--max-colors", type=int, default=common.DEFAULT_MAX_COLORS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verify is not None:
        info = verify_kgi1(args.verify)
        print(
            f"ok: {args.verify} {info.width}x{info.height} codec={info.codec_name} "
            f"entries={info.entry_count} blobs={info.blob_count} bytes={info.file_bytes} "
            f"avg_blob={info.avg_blob_bytes:.1f}B sha256={info.sha256}"
        )
        return 0
    if args.out is None:
        raise ValueError("--out is required with --manifest")
    _, rows = common.read_tsv_dicts(args.manifest)
    info = compile_kgi1_from_sources(
        {row["key"]: Path(row["path"]) for row in rows},
        args.out,
        width=args.size,
        height=args.size,
        codec=common.NAME_TO_CODEC[args.codec],
        max_colors=args.max_colors,
    )
    print(
        f"packed: {args.out} {info.width}x{info.height} codec={info.codec_name} "
        f"entries={info.entry_count} blobs={info.blob_count} bytes={info.file_bytes}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
