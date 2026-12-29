#!/usr/bin/env python3
"""Offline multi-platform compiler for 3DS, Hub, and all 25 Retro KGI1 atlases."""

import argparse
import collections
import importlib.util
import json
import os
import re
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

DSDB_ICON_RE = re.compile(r"^db/3ds/([^/]+)/([0-9A-F]{16})/icon\.(png|jpg)$")
MAX_META_JSON_BYTES = 262_144
REGION_SUFFIX_RANK = {"E": 0, "P": 1, "A": 2, "W": 3, "Z": 4, "J": 5, "K": 6, "C": 7, "T": 8}
RETRO_KEY_COLUMNS = ("key", "id", "crc", "serial", "romset", "md5")
HUB_KEY_COLUMNS = ("key", "title_id_or_key", "title", "id")
UNPREFERRED_TAG_RE = re.compile(r"\((?:Alt|Beta|Proto|Demo|Sample|Unl|Pirate|Virtual Console)[^)]*\)", re.IGNORECASE)
DISC_OTHER_RE = re.compile(r"\((?:Disc|Disk)\s+(?!1\b)[0-9A-Za-z]+\)", re.IGNORECASE)
REV_TAG_RE = re.compile(r"\((?:Rev\s+[0-9A-Za-z]+|v[0-9][0-9A-Za-z.]*)\)", re.IGNORECASE)


def _iter_dsdb_paths(dsdb_dir: Path, tree_list: Path | None) -> list[str]:
    if tree_list is not None:
        raw = common.safe_read_regular_file(tree_list, max_bytes=common.MAX_FILE_BYTES)
        if b"\x00" in raw:
            return [entry.decode("utf-8", errors="surrogateescape") for entry in raw.split(b"\x00") if entry]
        return [line.strip() for line in common.split_lf_lines(raw.decode("utf-8"), context=str(tree_list)) if line.strip()]
    db_root = dsdb_dir / "db" / "3ds"
    if not db_root.is_dir():
        return []
    found: list[str] = []
    for p in sorted(db_root.rglob("*")):
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing symlink in 3dsdb: {p}")
        if stat.S_ISREG(st.st_mode):
            found.append(p.relative_to(dsdb_dir).as_posix())
    return found


def _read_dsdb_meta_product(dsdb_dir: Path, dsdb_real: Path, folder: str, tid: str) -> str | None:
    cur = dsdb_dir
    for part in ("db", "3ds", folder, tid, "meta.json"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing symlink in 3dsdb meta path: {cur}")
    if not Path(os.path.realpath(cur)).is_relative_to(dsdb_real):
        raise ValueError(f"3dsdb meta.json escapes root: {cur}")
    raw = common.safe_read_regular_file(cur, max_bytes=MAX_META_JSON_BYTES)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    prod = obj.get("product_code")
    return prod.strip() if isinstance(prod, str) else None


def resolve_3ds_icon_sources(
    games_tsv: Path,
    dsdb_dir: Path,
    *,
    tree_list: Path | None = None,
) -> dict[str, Path]:
    """Map listed 3DS Title IDs to deduplicated `(kind, 3-char stem)` icon files."""
    _, all_rows = common.read_tsv_dicts(games_tsv)
    listed = [row for row in all_rows if row.get("kind") in common.LISTED_3DS_KINDS]
    dsdb_real = Path(os.path.realpath(dsdb_dir))

    # Index icon files by Title ID, folder, and format.
    icon_candidates: dict[str, list[tuple[int, int, str, Path]]] = collections.defaultdict(list)
    for rel in _iter_dsdb_paths(dsdb_dir, tree_list):
        m = DSDB_ICON_RE.match(rel)
        if not m:
            continue
        folder, tid, ext = m.group(1), m.group(2), m.group(3)
        if folder not in common.DSDB_FOLDER_RANK:
            continue
        full = dsdb_dir / rel
        if not full.exists():
            continue
        st = os.lstat(full)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular 3dsdb icon: {full}")
        if not Path(os.path.realpath(full)).is_relative_to(dsdb_real):
            raise ValueError(f"3dsdb icon escapes root: {full}")
        ext_rank = 0 if ext == "png" else 1
        icon_candidates[tid].append((common.DSDB_FOLDER_RANK[folder], ext_rank, folder, full))

    own_icon: dict[str, tuple[int, int, Path]] = {}
    stem_groups: dict[tuple[str, str], list[dict[str, str]]] = collections.defaultdict(list)

    for row in sorted(listed, key=lambda r: r["title"]):
        tid = common.canonicalize_key(row["title"])
        kind = row["kind"]
        tsv_product = (row.get("product") or "").strip()
        tsv_stem = common.lending_stem_3ds(tsv_product)
        if tsv_stem:
            stem_groups[(kind, tsv_stem)].append(row)

        cands = icon_candidates.get(tid)
        if not cands:
            continue
        folder_rank, ext_rank, folder, icon_path = min(cands, key=lambda c: (c[0], c[1]))
        meta_prod = _read_dsdb_meta_product(dsdb_dir, dsdb_real, folder, tid)
        meta_stem = common.lending_stem_3ds(meta_prod)
        # Drop 3dsdb icons whose meta.json product stem disagrees.
        if tsv_stem and meta_stem and tsv_stem != meta_stem:
            continue
        own_icon[tid] = (folder_rank, ext_rank, icon_path)

    # Pick one canonical icon per `(kind, 3-char stem)`.
    stem_canonical: dict[tuple[str, str], Path] = {}
    for group_key, group_rows in sorted(stem_groups.items()):
        ranked: list[tuple[int, int, int, str, Path]] = []
        for row in group_rows:
            tid = common.canonicalize_key(row["title"])
            found = own_icon.get(tid)
            if found is None:
                continue
            code = (row.get("product") or "").split("-")[-1]
            reg_char = code[-1:].upper() if len(code) == 4 else ""
            reg_rank = REGION_SUFFIX_RANK.get(reg_char, 99)
            folder_rank, ext_rank, icon_path = found
            ranked.append((reg_rank, folder_rank, ext_rank, tid, icon_path))
        if ranked:
            ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
            stem_canonical[group_key] = ranked[0][4]

    resolved: dict[str, Path] = {}
    for row in sorted(listed, key=lambda r: r["title"]):
        tid = common.canonicalize_key(row["title"])
        tsv_stem = common.lending_stem_3ds(row.get("product"))
        if tsv_stem and (row["kind"], tsv_stem) in stem_canonical:
            resolved[tid] = stem_canonical[(row["kind"], tsv_stem)]
        elif tid in own_icon:
            resolved[tid] = own_icon[tid][2]
    return resolved


def index_libretro_repo(repo_dir: Path) -> dict[str, tuple[int, Path]]:
    """Index PNG thumbnails in a `libretro-thumbnails` repo preferring Boxarts > Titles > Snaps."""
    if not repo_dir.is_dir():
        return {}
    repo_real = Path(os.path.realpath(repo_dir))
    index: dict[str, tuple[int, Path]] = {}
    for tier, folder in enumerate(common.LIBRETRO_FOLDERS):
        folder_dir = repo_dir / folder
        if not folder_dir.exists():
            continue
        st_dir = os.lstat(folder_dir)
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
            raise ValueError(f"refusing non-directory libretro folder: {folder_dir}")
        for entry in sorted(folder_dir.iterdir(), key=lambda p: p.name):
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"refusing symlink in libretro repo: {entry}")
            if not stat.S_ISREG(st.st_mode) or not entry.name.endswith(".png"):
                continue
            if not Path(os.path.realpath(entry)).is_relative_to(repo_real):
                raise ValueError(f"libretro file escapes repo root: {entry}")
            stem = entry.name[:-4]
            if stem not in index:
                index[stem] = (tier, entry)
    return index


def _retro_row_key(header: list[str], row: dict[str, str]) -> str | None:
    for col in RETRO_KEY_COLUMNS:
        if col in header:
            val = (row.get(col) or "").strip()
            if val:
                return common.canonicalize_key(val)
    return None


def _retro_region_rank(name: str, region: str) -> int:
    hay = f"{region} {name}".lower()
    if "world" in hay:
        return 0
    if "usa" in hay:
        return 1
    if "europe" in hay:
        return 2
    if "japan" in hay:
        return 3
    return 4


def _retro_release_rank(name: str) -> tuple[int, int, int]:
    return (
        1 if UNPREFERRED_TAG_RE.search(name) else 0,
        1 if DISC_OTHER_RE.search(name) else 0,
        1 if REV_TAG_RE.search(name) else 0,
    )


def resolve_retro_icon_sources(
    table_specs: list[tuple[str, Path, Path | None]],
    *,
    dedup_base_title: bool = True,
) -> dict[str, Path]:
    """Resolve canonical retro keys to `libretro-thumbnails` PNGs with base-title dedup."""
    repo_cache: dict[Path, dict[str, tuple[int, Path]]] = {}
    records: list[tuple[str, str, str, str, tuple[int, Path] | None]] = []
    seen_keys: set[str] = set()

    for _table_key, tsv_path, repo_dir in table_specs:
        if not tsv_path.is_file():
            continue
        thumb_index: dict[str, tuple[int, Path]] = {}
        if repo_dir is not None and repo_dir.is_dir():
            if repo_dir not in repo_cache:
                repo_cache[repo_dir] = index_libretro_repo(repo_dir)
            thumb_index = repo_cache[repo_dir]

        header, rows = common.read_tsv_dicts(tsv_path)
        for row in rows:
            key = _retro_row_key(header, row)
            name = (row.get("name") or "").strip()
            if not key or not name or key in seen_keys:
                continue
            seen_keys.add(key)
            clean_name = common.sanitize_thumbnail_name(name)
            direct = thumb_index.get(clean_name)
            region = (row.get("region") or "").strip()
            base = common.normalize_base_title(name)
            records.append((key, name, region, base, direct))

    base_best: dict[str, tuple[tuple, Path]] = {}
    if dedup_base_title:
        for key, name, region, base, direct in records:
            if direct is None or len(base) < 3:
                continue
            tier, path = direct
            rank = (tier, _retro_region_rank(name, region), _retro_release_rank(name), key)
            prev = base_best.get(base)
            if prev is None or rank < prev[0]:
                base_best[base] = (rank, path)

    resolved: dict[str, Path] = {}
    for key, _name, _region, base, direct in records:
        if dedup_base_title and len(base) >= 3 and base in base_best:
            resolved[key] = base_best[base][1]
        elif direct is not None:
            resolved[key] = direct[1]
    return resolved


def resolve_hub_icon_sources(
    hub_tsv: Path,
    *,
    resolved_3ds: dict[str, Path] | None = None,
    resolved_retro: dict[str, dict[str, Path]] | None = None,
    systems_map: dict[str, str] | None = None,
    libretro_dir: Path | None = None,
) -> dict[str, Path]:
    """Resolve `discovery.hub.tsv.gz` spotlight rows to `<PLATFORM>:<KEY>` icon paths."""
    header, rows = common.read_tsv_maybe_gz(hub_tsv)
    if "platform" not in header:
        raise ValueError(f"{hub_tsv}: missing required 'platform' column")
    key_col = next((c for c in HUB_KEY_COLUMNS if c in header), None)
    if key_col is None:
        raise ValueError(f"{hub_tsv}: missing key column (expected one of {HUB_KEY_COLUMNS})")

    repo_cache: dict[str, dict[str, tuple[int, Path]]] = {}
    resolved: dict[str, Path] = {}

    for row in rows:
        raw_plat = (row.get("platform") or "").strip().lower()
        raw_key = (row.get(key_col) or "").strip()
        if not raw_plat or not raw_key:
            continue
        canon_plat = common.canonical_platform_key(raw_plat)
        common.validate_slug_ascii(canon_plat, context=f"{hub_tsv} platform")
        canon_item = common.canonicalize_key(raw_key)
        hub_key = common.canonicalize_key(f"{canon_plat}:{canon_item}")

        override = (row.get("icon_path") or "").strip()
        if override:
            cand = Path(override)
            if not cand.is_absolute():
                cand = hub_tsv.parent / cand
            if cand.is_file():
                resolved[hub_key] = cand
                continue

        if canon_plat == "3ds":
            if resolved_3ds and canon_item in resolved_3ds:
                resolved[hub_key] = resolved_3ds[canon_item]
            continue

        if resolved_retro and canon_plat in resolved_retro and canon_item in resolved_retro[canon_plat]:
            resolved[hub_key] = resolved_retro[canon_plat][canon_item]
            continue

        # Fallback: direct name match against libretro-thumbnails repo.
        name = (row.get("name") or "").strip()
        if name and libretro_dir is not None:
            hint_tables = (raw_plat,) if raw_plat != canon_plat else common.RETRO_PLATFORM_TABLES.get(canon_plat, (canon_plat,))
            clean = common.sanitize_thumbnail_name(name)
            for tbl in hint_tables:
                repo_name = common.resolve_thumb_repo(tbl, systems_map)
                if not repo_name:
                    continue
                if repo_name not in repo_cache:
                    repo_cache[repo_name] = index_libretro_repo(libretro_dir / repo_name)
                hit = repo_cache[repo_name].get(clean)
                if hit is not None:
                    resolved[hub_key] = hit[1]
                    break
    return resolved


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
                resolved_3ds, packs_dir / "3ds.kgi1", width=48, height=48, codec=codec, max_colors=max_colors, use_pil=use_pil
            )

    retro_wanted = [p for p in selected if p not in ("3ds", "hub")]
    if "hub" in selected and not retro_wanted:
        retro_wanted = sorted(common.RETRO_PLATFORM_TABLES)

    if retro_tables_dir and retro_tables_dir.is_dir() and libretro_dir and libretro_dir.is_dir():
        for plat in sorted(set(retro_wanted)):
            common.validate_slug_ascii(plat, context="retro platform")
            specs = [
                (tbl, retro_tables_dir / f"{tbl}.tsv", (libretro_dir / repo) if (repo := common.resolve_thumb_repo(tbl, systems_map)) else None)
                for tbl in common.RETRO_PLATFORM_TABLES.get(plat, (plat,))
                if (retro_tables_dir / f"{tbl}.tsv").is_file()
            ]
            if not specs:
                continue
            mapping = resolve_retro_icon_sources(specs, dedup_base_title=True)
            resolved_retro[plat] = mapping
            if plat in selected and mapping:
                results[plat] = build_kgi1.compile_kgi1_from_sources(
                    mapping, packs_dir / f"{plat}.kgi1", width=32, height=32, codec=codec, max_colors=max_colors, use_pil=use_pil
                )

    if "hub" in selected and hub_tsv is not None and hub_tsv.is_file():
        hub_map = resolve_hub_icon_sources(
            hub_tsv, resolved_3ds=resolved_3ds, resolved_retro=resolved_retro, systems_map=systems_map, libretro_dir=libretro_dir
        )
        if hub_map:
            results["hub"] = build_kgi1.compile_kgi1_from_sources(
                hub_map, packs_dir / "hub.kgi1", width=48, height=48, codec=codec, max_colors=max_colors, use_pil=use_pil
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
