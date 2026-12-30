#!/usr/bin/env python3
"""Offline multi-platform compiler for 3DS, Hub, and all 25 Retro KGI1 atlases."""

import argparse
import importlib.util
import json
import os
import stat
import sys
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
build_thumbs_index = _load("build_thumbs_index")
source_resolvers = _load("source_resolvers")

index_libretro_repo = source_resolvers.index_libretro_repo
parse_hub_manifest_rows = source_resolvers.parse_hub_manifest_rows
resolve_3ds_icon_sources = source_resolvers.resolve_3ds_icon_sources
resolve_hub_icon_sources = source_resolvers.resolve_hub_icon_sources
resolve_retro_icon_sources = source_resolvers.resolve_retro_icon_sources


def _assert_real_dir(path: Path, label: str) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"refusing symlink or non-directory {label}: {path}")


def build_all_packs(
    *,
    out_dir: Path,
    games_tsv: Path | None = None,
    dsdb_dir: Path | None = None,
    dsdb_tree: Path | None = None,
    retro_tables_dir: Path | None = None,
    systems_tsv: Path | None = None,
    libretro_dir: Path | None = None,
    hub_tsv: Path | None = None,
    platforms: list[str] | None = None,
    codec: int = common.CODEC_PAL8_RGB565_ZLIB,
    max_colors: int = common.DEFAULT_MAX_COLORS,
    updated_at: int | None = None,
    prev_index: Path | None = None,
    use_pil: bool | None = None,
) -> dict[str, build_kgi1.Kgi1Info]:
    """Compile all requested KGI1 atlases and emit verified `thumbs.index.tsv`."""
    packs_dir = out_dir / "packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    systems_map = common.parse_systems_tsv(systems_tsv) if (systems_tsv and systems_tsv.is_file()) else {}

    selected = platforms if platforms is not None else ["3ds", *sorted(common.RETRO_PLATFORM_TABLES), "hub"]
    results: dict[str, build_kgi1.Kgi1Info] = {}
    resolved_3ds: dict[str, Path] = {}
    resolved_retro: dict[str, dict[str, Path]] = {}

    if ("3ds" in selected or "hub" in selected) and games_tsv and games_tsv.is_file() and dsdb_dir and dsdb_dir.is_dir():
        resolved_3ds = resolve_3ds_icon_sources(games_tsv, dsdb_dir, tree_list=dsdb_tree)
        if "3ds" in selected and resolved_3ds:
            results["3ds"] = build_kgi1.compile_kgi1_from_sources(
                resolved_3ds,
                packs_dir / "3ds.kgi1",
                width=48,
                height=48,
                codec=codec,
                max_colors=max_colors,
                use_pil=use_pil,
                skip_corrupt=True,
            )

    retro_wanted = [p for p in selected if p not in ("3ds", "hub")]
    if "hub" in selected and not retro_wanted:
        retro_wanted = sorted(common.RETRO_PLATFORM_TABLES)

    if retro_tables_dir and retro_tables_dir.is_dir() and libretro_dir and libretro_dir.is_dir():
        _assert_real_dir(retro_tables_dir, "retro tables dir")
        _assert_real_dir(libretro_dir, "libretro dir")
        for plat in sorted(set(retro_wanted)):
            common.validate_slug_ascii(plat, context="retro platform")
            specs = [
                (tbl, retro_tables_dir / f"{tbl}.tsv", (libretro_dir / repo) if (repo := common.resolve_thumb_repo(tbl, systems_map)) else None)
                for tbl in common.RETRO_PLATFORM_TABLES.get(plat, (plat,))
                if (retro_tables_dir / f"{tbl}.tsv").is_file()
            ]
            if not specs:
                continue
            mapping = resolve_retro_icon_sources(specs, dedup_base_title=True, libretro_root=libretro_dir)
            resolved_retro[plat] = mapping
            if plat in selected and mapping:
                results[plat] = build_kgi1.compile_kgi1_from_sources(
                    mapping,
                    packs_dir / f"{plat}.kgi1",
                    width=32,
                    height=32,
                    codec=codec,
                    max_colors=max_colors,
                    use_pil=use_pil,
                    skip_corrupt=True,
                )

    if "hub" in selected and hub_tsv is not None and hub_tsv.is_file():
        hub_map = resolve_hub_icon_sources(
            hub_tsv, resolved_3ds=resolved_3ds, resolved_retro=resolved_retro, systems_map=systems_map, libretro_dir=libretro_dir
        )
        if hub_map:
            results["hub"] = build_kgi1.compile_kgi1_from_sources(
                hub_map,
                packs_dir / "hub.kgi1",
                width=48,
                height=48,
                codec=codec,
                max_colors=max_colors,
                use_pil=use_pil,
                skip_corrupt=True,
            )

    if not results:
        raise ValueError("build_all produced zero KGI1 packs from provided inputs")
    build_thumbs_index.build_thumbs_index(packs_dir, out_dir / "thumbs.index.tsv", updated_at=updated_at, prev_index=prev_index)
    build_thumbs_index.validate_thumbs_index(out_dir / "thumbs.index.tsv", root_dir=out_dir, verify_packs=True)
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build KGI1 icon atlases and thumbs.index.tsv offline.")
    parser.add_argument("--sources-dir", type=Path, help="Workspace created by fetch_sources.py")
    parser.add_argument("--games-tsv", type=Path, help="Override path to 3ds-games-info games.tsv")
    parser.add_argument("--3dsdb-dir", dest="dsdb_dir", type=Path, help="Override path to ghost-land/3dsdb checkout")
    parser.add_argument("--3dsdb-tree", dest="dsdb_tree", type=Path, help="Optional NUL-delimited 3dsdb tree file")
    parser.add_argument("--retro-dir", type=Path, help="Override path to retro-games-info/tables")
    parser.add_argument("--systems-tsv", type=Path, help="Override path to retro-games-info/systems.tsv")
    parser.add_argument("--libretro-dir", type=Path, help="Override directory containing libretro-thumbnails repos")
    parser.add_argument("--hub-tsv", type=Path, help="Optional discovery.hub.tsv.gz spotlight manifest")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for packs/ and thumbs.index.tsv")
    parser.add_argument("--prev-index", type=Path, help="Previous thumbs.index.tsv to reuse unchanged timestamps")
    parser.add_argument("--platforms", default="all", help="Comma-separated platform list or 'all'")
    parser.add_argument("--codec", choices=tuple(common.NAME_TO_CODEC), default="pal8_rgb565_zlib")
    parser.add_argument("--max-colors", type=int, default=common.DEFAULT_MAX_COLORS)
    parser.add_argument("--report-json", type=Path, help="Optional JSON summary report output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    src = args.sources_dir
    games_tsv = args.games_tsv or (src / "3ds-games-info" / "games.tsv" if src else None)
    dsdb_dir = args.dsdb_dir or (src / "3dsdb" if src else None)
    dsdb_tree = args.dsdb_tree or (src / "3dsdb-tree.txt" if src and (src / "3dsdb-tree.txt").is_file() else None)
    retro_dir = args.retro_dir or (src / "retro-games-info" / "tables" if src else None)
    systems_tsv = args.systems_tsv or (src / "retro-games-info" / "systems.tsv" if src else None)
    libretro_dir = args.libretro_dir or (src / "libretro-thumbnails" if src else None)
    hub_tsv = args.hub_tsv
    if hub_tsv is None and src is not None:
        cand = src / "discovery.hub.tsv.gz"
        if cand.is_file():
            hub_tsv = cand

    platforms = None if args.platforms == "all" else [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
    results = build_all_packs(
        out_dir=args.out_dir,
        games_tsv=games_tsv,
        dsdb_dir=dsdb_dir,
        dsdb_tree=dsdb_tree,
        retro_tables_dir=retro_dir,
        systems_tsv=systems_tsv,
        libretro_dir=libretro_dir,
        hub_tsv=hub_tsv,
        platforms=platforms,
        codec=common.NAME_TO_CODEC[args.codec],
        max_colors=args.max_colors,
        prev_index=args.prev_index,
    )

    summary = {
        plat: {
            "codec": info.codec_name,
            "width": info.width,
            "height": info.height,
            "entries": info.entry_count,
            "blobs": info.blob_count,
            "bytes": info.file_bytes,
            "avg_blob_bytes": round(info.avg_blob_bytes, 2),
            "sha256": info.sha256,
        }
        for plat, info in sorted(results.items())
    }
    if args.report_json is not None:
        common.write_bytes_atomic(args.report_json, (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    total_entries = sum(info.entry_count for info in results.values())
    total_blobs = sum(info.blob_count for info in results.values())
    total_bytes = sum(info.file_bytes for info in results.values())
    print(f"built {len(results)} packs: entries={total_entries} blobs={total_blobs} bytes={total_bytes}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
