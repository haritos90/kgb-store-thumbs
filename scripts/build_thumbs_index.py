#!/usr/bin/env python3
"""Deterministic `thumbs.index.tsv` generator and strict pure-Python validator."""

import argparse
import importlib.util
import os
import stat
import sys
import time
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
build_kgi1 = _load("build_kgi1")


@dataclass(frozen=True)
class IndexRow:
    """One validated row in `thumbs.index.tsv`."""

    platform: str
    codec: str
    width: int
    height: int
    entries: int
    blobs: int
    file_bytes: int
    sha256: str
    updated_at: int
    path: str

    def to_tsv(self) -> str:
        return "\t".join(
            (
                self.platform,
                self.codec,
                str(self.width),
                str(self.height),
                str(self.entries),
                str(self.blobs),
                str(self.file_bytes),
                self.sha256,
                str(self.updated_at),
                self.path,
            )
        )


def parse_thumbs_index_bytes(raw: bytes, *, context: str = "thumbs.index.tsv") -> list[IndexRow]:
    """Strictly parse and validate `thumbs.index.tsv` bytes without disk I/O."""
    if len(raw) < 1 or len(raw) > common.MAX_INDEX_BYTES:
        raise ValueError(f"{context}: size {len(raw)} out of bounds 1..={common.MAX_INDEX_BYTES}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{context}: invalid UTF-8: {err}") from None
    if "\r" in text or "\x00" in text or not text.endswith("\n"):
        raise ValueError(f"{context}: must be LF-only without NUL bytes")

    lines = text.split("\n")[:-1]
    if not lines or lines[0] != common.THUMBS_INDEX_HEADER:
        raise ValueError(f"{context}: invalid header {lines[:1]!r}")

    rows: list[IndexRow] = []
    prev_plat = ""
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != len(common.THUMBS_INDEX_COLUMNS):
            raise ValueError(f"{context}:{lineno}: expected {len(common.THUMBS_INDEX_COLUMNS)} cols, got {len(cols)}")
        plat, codec, w_s, h_s, ent_s, blob_s, bytes_s, sha, upd_s, rel_path = cols
        common.validate_slug_ascii(plat, context=f"{context}:{lineno} platform")
        if prev_plat and plat <= prev_plat:
            raise ValueError(f"{context}:{lineno}: platform {plat!r} not strictly ascending after {prev_plat!r}")
        prev_plat = plat

        if codec not in common.NAME_TO_CODEC:
            raise ValueError(f"{context}:{lineno}: unsupported codec {codec!r}")
        width = common.parse_canon_uint(w_s, min_val=32, max_val=48, context=f"{context}:{lineno} width")
        height = common.parse_canon_uint(h_s, min_val=32, max_val=48, context=f"{context}:{lineno} height")
        if width not in common.ALLOWED_SIDES or height not in common.ALLOWED_SIDES:
            raise ValueError(f"{context}:{lineno}: unsupported dimensions {width}x{height}")

        entries = common.parse_canon_uint(ent_s, min_val=0, max_val=common.MAX_ENTRIES, context=f"{context}:{lineno} entries")
        blobs = common.parse_canon_uint(blob_s, min_val=0, max_val=entries, context=f"{context}:{lineno} blobs")
        if (entries == 0) != (blobs == 0):
            raise ValueError(f"{context}:{lineno}: blobs={blobs} inconsistent with entries={entries}")

        min_bytes = common.KGI1_HEADER_BYTES + entries * common.KGI1_ENTRY_BYTES
        file_bytes = common.parse_canon_uint(
            bytes_s, min_val=min_bytes, max_val=common.MAX_FILE_BYTES, context=f"{context}:{lineno} bytes"
        )
        if not common.SHA256_HEX_RE.match(sha):
            raise ValueError(f"{context}:{lineno}: invalid sha256 {sha!r}")
        updated_at = common.parse_canon_uint(
            upd_s, min_val=1, max_val=common.U64_MAX, context=f"{context}:{lineno} updated_at"
        )
        expected_path = f"packs/{plat}.kgi1"
        if rel_path != expected_path:
            raise ValueError(f"{context}:{lineno}: path {rel_path!r} != {expected_path!r}")

        rows.append(
            IndexRow(
                platform=plat,
                codec=codec,
                width=width,
                height=height,
                entries=entries,
                blobs=blobs,
                file_bytes=file_bytes,
                sha256=sha,
                updated_at=updated_at,
                path=rel_path,
            )
        )

    if not rows:
        raise ValueError(f"{context}: manifest contains zero platform packs")
    return rows


def validate_thumbs_index(
    index_path: Path,
    *,
    root_dir: Path | None = None,
    verify_packs: bool = True,
) -> list[IndexRow]:
    """Validate `thumbs.index.tsv` and optionally verify every `.kgi1` pack on disk."""
    raw = common.safe_read_regular_file(index_path, max_bytes=common.MAX_INDEX_BYTES)
    rows = parse_thumbs_index_bytes(raw, context=str(index_path))
    if not verify_packs:
        return rows

    base = root_dir if root_dir is not None else index_path.parent
    packs_dir = base / "packs"
    st_packs = os.lstat(packs_dir)
    if stat.S_ISLNK(st_packs.st_mode) or not stat.S_ISDIR(st_packs.st_mode):
        raise ValueError(f"{packs_dir}: missing or non-directory packs/")

    expected_files: set[str] = set()
    for row in rows:
        pack_path = base / row.path
        info = build_kgi1.verify_kgi1(pack_path)
        if info.codec_name != row.codec:
            raise ValueError(f"{pack_path}: codec {info.codec_name!r} != index {row.codec!r}")
        if (info.width, info.height) != (row.width, row.height):
            raise ValueError(f"{pack_path}: dims {info.width}x{info.height} != index {row.width}x{row.height}")
        if info.entry_count != row.entries:
            raise ValueError(f"{pack_path}: entries {info.entry_count} != index {row.entries}")
        if info.blob_count != row.blobs:
            raise ValueError(f"{pack_path}: blobs {info.blob_count} != index {row.blobs}")
        if info.file_bytes != row.file_bytes:
            raise ValueError(f"{pack_path}: bytes {info.file_bytes} != index {row.file_bytes}")
        if info.sha256 != row.sha256:
            raise ValueError(f"{pack_path}: sha256 {info.sha256} != index {row.sha256}")
        expected_files.add(pack_path.name)

    actual_files: set[str] = set()
    for entry in sorted(packs_dir.iterdir(), key=lambda p: p.name):
        st = os.lstat(entry)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{entry}: non-regular or symlink entry in packs/")
        actual_files.add(entry.name)

    if actual_files != expected_files:
        extra = sorted(actual_files - expected_files)
        missing = sorted(expected_files - actual_files)
        raise ValueError(f"{packs_dir}: file set mismatch (extra={extra!r}, missing={missing!r})")
    return rows


def _load_prev_timestamps(prev_index: Path | None) -> dict[str, tuple[str, int]]:
    if prev_index is None or not prev_index.exists():
        return {}
    rows = validate_thumbs_index(prev_index, verify_packs=False)
    return {row.platform: (row.sha256, row.updated_at) for row in rows}


def build_thumbs_index(
    packs_dir: Path,
    out_path: Path,
    *,
    updated_at: int | None = None,
    prev_index: Path | None = None,
) -> list[IndexRow]:
    """Scan and verify `packs/*.kgi1`, then emit deterministic `thumbs.index.tsv`."""
    st = os.lstat(packs_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{packs_dir}: must be a regular directory")

    if updated_at is None:
        env_epoch = os.environ.get("SOURCE_DATE_EPOCH")
        if env_epoch:
            updated_at = common.parse_canon_uint(env_epoch, min_val=1, max_val=common.U64_MAX, context="SOURCE_DATE_EPOCH")
        else:
            updated_at = int(time.time())
    if updated_at < 1 or updated_at > common.U64_MAX:
        raise ValueError(f"updated_at {updated_at} out of bounds")

    prev_map = _load_prev_timestamps(prev_index)
    pack_files: list[tuple[str, Path]] = []
    for entry in sorted(packs_dir.iterdir(), key=lambda p: p.name):
        entry_st = os.lstat(entry)
        if stat.S_ISLNK(entry_st.st_mode) or not stat.S_ISREG(entry_st.st_mode):
            raise ValueError(f"{entry}: unexpected non-regular entry in packs/")
        if not entry.name.endswith(".kgi1"):
            raise ValueError(f"{entry}: unexpected non-.kgi1 file in packs/")
        plat = entry.name[:-5]
        common.validate_slug_ascii(plat, context=f"{entry} platform")
        pack_files.append((plat, entry))

    if not pack_files:
        raise ValueError(f"{packs_dir}: no .kgi1 packs found")

    rows: list[IndexRow] = []
    for plat, pack_path in sorted(pack_files, key=lambda item: item[0]):
        info = build_kgi1.verify_kgi1(pack_path)
        prev = prev_map.get(plat)
        row_ts = prev[1] if (prev is not None and prev[0] == info.sha256) else updated_at
        rows.append(
            IndexRow(
                platform=plat,
                codec=info.codec_name,
                width=info.width,
                height=info.height,
                entries=info.entry_count,
                blobs=info.blob_count,
                file_bytes=info.file_bytes,
                sha256=info.sha256,
                updated_at=row_ts,
                path=f"packs/{plat}.kgi1",
            )
        )

    body = "\n".join([common.THUMBS_INDEX_HEADER, *(row.to_tsv() for row in rows)]) + "\n"
    raw = body.encode("utf-8")
    parse_thumbs_index_bytes(raw, context=str(out_path))
    common.write_bytes_atomic(out_path, raw)
    return rows


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build or strictly verify thumbs.index.tsv.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--packs-dir", type=Path, help="Directory holding packs/*.kgi1 to index")
    mode.add_argument("--verify", type=Path, help="Validate an existing thumbs.index.tsv and its packs")
    parser.add_argument("--out", type=Path, help="Output thumbs.index.tsv path (with --packs-dir)")
    parser.add_argument("--prev-index", type=Path, help="Previous thumbs.index.tsv for unchanged updated_at reuse")
    parser.add_argument("--root-dir", type=Path, help="Root directory containing packs/ (with --verify)")
    parser.add_argument("--index-only", action="store_true", help="Validate TSV schema without reading packs/")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verify is not None:
        rows = validate_thumbs_index(args.verify, root_dir=args.root_dir, verify_packs=not args.index_only)
        total_entries = sum(r.entries for r in rows)
        total_blobs = sum(r.blobs for r in rows)
        total_bytes = sum(r.file_bytes for r in rows)
        print(
            f"verified: {args.verify} platforms={len(rows)} entries={total_entries} "
            f"blobs={total_blobs} bytes={total_bytes}"
        )
        return 0
    if args.out is None:
        raise ValueError("--out is required with --packs-dir")
    rows = build_thumbs_index(args.packs_dir, args.out, prev_index=args.prev_index)
    print(f"wrote: {args.out} ({len(rows)} platforms)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
