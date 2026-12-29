"""Upstream icon source resolvers for 3dsdb, libretro-thumbnails, and kgb-hub."""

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

DSDB_ICON_RE = re.compile(r"^db/3ds/([^/]+)/([0-9A-F]{16})/icon\.(png|jpg)$")
MAX_META_JSON_BYTES = 262_144
REGION_SUFFIX_RANK = {"E": 0, "P": 1, "A": 2, "W": 3, "Z": 4, "J": 5, "K": 6, "C": 7, "T": 8}
RETRO_KEY_COLUMNS = ("key", "id", "crc", "serial", "romset", "md5")
HUB_KEY_COLUMNS = ("key", "title_id_or_key", "title", "id")
UNPREFERRED_TAG_RE = re.compile(r"\((?:Alt|Beta|Proto|Demo|Sample|Unl|Pirate|Virtual Console)[^)]*\)", re.IGNORECASE)
DISC_OTHER_RE = re.compile(r"\((?:Disc|Disk)\s+(?!1\b)[0-9A-Za-z]+\)", re.IGNORECASE)
REV_TAG_RE = re.compile(r"\((?:Rev\s+[0-9A-Za-z]+|v[0-9][0-9A-Za-z.]*)\)", re.IGNORECASE)


def _iter_dsdb_paths(dsdb_dir: Path, dsdb_real: Path, tree_list: Path | None) -> list[str]:
    if tree_list is not None:
        raw = common.safe_read_regular_file(tree_list, max_bytes=common.MAX_FILE_BYTES)
        if b"\x00" in raw:
            return [entry.decode("utf-8", errors="surrogateescape") for entry in raw.split(b"\x00") if entry]
        return [line.strip() for line in common.split_lf_lines(raw.decode("utf-8"), context=str(tree_list)) if line.strip()]
    db_root = common.safe_child_path(dsdb_dir, ("db", "3ds"), expect="dir", missing_ok=True, root_real=dsdb_real, context="3dsdb")
    if db_root is None:
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(db_root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur = Path(dirpath)
        for name in dirnames:
            p = cur / name
            if stat.S_ISLNK(os.lstat(p).st_mode):
                raise ValueError(f"refusing symlink in 3dsdb: {p}")
        for name in filenames:
            p = cur / name
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"refusing symlink in 3dsdb: {p}")
            if stat.S_ISREG(st.st_mode):
                found.append(p.relative_to(dsdb_dir).as_posix())
    return sorted(found)


def _read_dsdb_meta_product(dsdb_dir: Path, dsdb_real: Path, folder: str, tid: str) -> str | None:
    meta = common.safe_child_path(
        dsdb_dir, ("db", "3ds", folder, tid, "meta.json"), expect="file", missing_ok=True, root_real=dsdb_real, context="3dsdb meta"
    )
    if meta is None:
        return None
    raw = common.safe_read_regular_file(meta, max_bytes=MAX_META_JSON_BYTES)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    prod = obj.get("product_code") if isinstance(obj, dict) else None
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
    st_dsdb = os.lstat(dsdb_dir)
    if stat.S_ISLNK(st_dsdb.st_mode) or not stat.S_ISDIR(st_dsdb.st_mode):
        raise ValueError(f"refusing symlink or non-directory 3dsdb root: {dsdb_dir}")
    dsdb_real = Path(os.path.realpath(dsdb_dir))

    # Index icon files by Title ID, folder, and format.
    icon_candidates: dict[str, list[tuple[int, int, str, Path]]] = collections.defaultdict(list)
    for rel in _iter_dsdb_paths(dsdb_dir, dsdb_real, tree_list):
        m = DSDB_ICON_RE.match(rel)
        if not m:
            continue
        folder, tid, ext = m.group(1), m.group(2), m.group(3)
        if folder not in common.DSDB_FOLDER_RANK:
            continue
        full = common.safe_child_path(
            dsdb_dir, ("db", "3ds", folder, tid, f"icon.{ext}"), expect="file", missing_ok=True, root_real=dsdb_real, context="3dsdb icon"
        )
        if full is None:
            continue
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


def index_libretro_repo(repo_dir: Path, *, libretro_root: Path | None = None) -> dict[str, tuple[int, Path]]:
    """Index PNG thumbnails in a `libretro-thumbnails` repo preferring Boxarts > Titles > Snaps."""
    if libretro_root is not None:
        try:
            rel_parts = repo_dir.relative_to(libretro_root).parts
        except ValueError:
            raise ValueError(f"libretro repo escapes root: {repo_dir}") from None
        checked = common.safe_child_path(libretro_root, rel_parts, expect="dir", missing_ok=True, context="libretro repo")
        if checked is None:
            return {}
        repo_dir = checked
    else:
        try:
            st_repo = os.lstat(repo_dir)
        except FileNotFoundError:
            return {}
        if stat.S_ISLNK(st_repo.st_mode) or not stat.S_ISDIR(st_repo.st_mode):
            raise ValueError(f"refusing symlink or non-directory libretro repo: {repo_dir}")
    repo_real = Path(os.path.realpath(repo_dir))
    index: dict[str, tuple[int, Path]] = {}
    for tier, folder in enumerate(common.LIBRETRO_FOLDERS):
        folder_dir = common.safe_child_path(
            repo_dir, (folder,), expect="dir", missing_ok=True, root_real=repo_real, context="libretro folder"
        )
        if folder_dir is None:
            continue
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
    libretro_root: Path | None = None,
) -> dict[str, Path]:
    """Resolve canonical retro keys to `libretro-thumbnails` PNGs with base-title dedup."""
    repo_cache: dict[Path, dict[str, tuple[int, Path]]] = {}
    records: list[tuple[str, str, str, str, tuple[int, Path] | None]] = []
    seen_keys: set[str] = set()

    for _table_key, tsv_path, repo_dir in table_specs:
        if not tsv_path.is_file():
            continue
        thumb_index: dict[str, tuple[int, Path]] = {}
        if repo_dir is not None:
            if repo_dir not in repo_cache:
                repo_cache[repo_dir] = index_libretro_repo(repo_dir, libretro_root=libretro_root)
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


def parse_hub_manifest_rows(hub_tsv: Path) -> list[dict[str, str]]:
    """Parse `kgb-hub\\t1` multi-record or flat TSV hub spotlight manifest."""
    text = common.read_text_maybe_gz(hub_tsv)
    if not text:
        raise ValueError(f"{hub_tsv}: empty hub manifest")
    lines = common.split_lf_lines(text, context=str(hub_tsv))
    first = lines[0]
    if first == "kgb-hub\t1":
        shelves: set[str] = set()
        rows: list[dict[str, str]] = []
        refs: list[tuple[int, str, int]] = []
        for lineno, line in enumerate(lines[1:], start=2):
            cols = line.split("\t")
            kind = cols[0]
            if kind == "S":
                slug = cols[1].strip() if len(cols) == 8 else ""
                if len(cols) != 8 or not slug or slug in shelves:
                    raise ValueError(f"{hub_tsv}:{lineno}: invalid S record")
                shelves.add(slug)
            elif kind == "G":
                if len(cols) != 14 or not cols[2].strip() or not cols[3].strip():
                    raise ValueError(f"{hub_tsv}:{lineno}: invalid G record")
                idx = common.parse_canon_uint(cols[1], min_val=0, max_val=common.MAX_ENTRIES, context=f"{hub_tsv}:{lineno} idx")
                if idx != len(rows):
                    raise ValueError(f"{hub_tsv}:{lineno}: expected G idx {len(rows)}, got {idx}")
                icon_hex = cols[13].strip()
                if icon_hex and (not common.ICON_HASH_HEX_RE.match(icon_hex) or int(icon_hex, 16) != common.key_hash_u64(cols[3])):
                    raise ValueError(f"{hub_tsv}:{lineno}: invalid G icon_hash_hex {icon_hex!r}")
                rows.append({"platform": cols[2], "key": cols[3], "name": cols[4]})
            elif kind == "R":
                if len(cols) != 5 or not cols[1].strip():
                    raise ValueError(f"{hub_tsv}:{lineno}: invalid R record")
                common.parse_canon_uint(cols[2], min_val=1, max_val=common.MAX_ENTRIES, context=f"{hub_tsv}:{lineno} rank")
                g_idx = common.parse_canon_uint(cols[3], min_val=0, max_val=common.MAX_ENTRIES, context=f"{hub_tsv}:{lineno} game_idx")
                refs.append((lineno, cols[1].strip(), g_idx))
            else:
                raise ValueError(f"{hub_tsv}:{lineno}: unknown kgb-hub record kind {kind!r}")
        for lineno, shelf, g_idx in refs:
            if shelf not in shelves or g_idx >= len(rows):
                raise ValueError(f"{hub_tsv}:{lineno}: invalid R reference ({shelf!r}, {g_idx})")
        return rows
    if first.startswith("kgb-hub\t"):
        raise ValueError(f"{hub_tsv}: unsupported kgb-hub header {first!r}")
    header, flat_rows = common.parse_tsv_text(text, context=str(hub_tsv))
    if "platform" not in header:
        raise ValueError(f"{hub_tsv}: missing required 'platform' column")
    key_col = next((c for c in HUB_KEY_COLUMNS if c in header), None)
    if key_col is None:
        raise ValueError(f"{hub_tsv}: missing key column (expected one of {HUB_KEY_COLUMNS})")
    return [
        {"platform": r.get("platform", ""), "key": r.get(key_col, ""), "name": r.get("name", ""), "icon_path": r.get("icon_path", "")}
        for r in flat_rows
    ]


def resolve_hub_icon_sources(
    hub_tsv: Path,
    *,
    resolved_3ds: dict[str, Path] | None = None,
    resolved_retro: dict[str, dict[str, Path]] | None = None,
    systems_map: dict[str, str] | None = None,
    libretro_dir: Path | None = None,
) -> dict[str, Path]:
    """Resolve `discovery.hub.tsv.gz` spotlight rows to `<PLATFORM>:<KEY>` icon paths."""
    rows = parse_hub_manifest_rows(hub_tsv)
    hub_root_real = Path(os.path.realpath(hub_tsv.parent))
    repo_cache: dict[str, dict[str, tuple[int, Path]]] = {}
    resolved: dict[str, Path] = {}

    for row in rows:
        raw_plat = (row.get("platform") or "").strip().lower()
        raw_key = (row.get("key") or "").strip()
        if not raw_plat or not raw_key:
            continue
        common.validate_slug_ascii(raw_plat, context=f"{hub_tsv} platform")
        canon_plat = common.canonical_platform_key(raw_plat)
        common.validate_slug_ascii(canon_plat, context=f"{hub_tsv} platform")
        canon_item = common.canonicalize_key(raw_key)
        hub_key = common.canonicalize_key(f"{canon_plat}:{canon_item}")

        override = (row.get("icon_path") or "").strip()
        if override:
            cand = common.safe_child_path(
                hub_tsv.parent, override, expect="file", missing_ok=True, root_real=hub_root_real, context=f"{hub_tsv} icon_path"
            )
            if cand is not None:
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
                    repo_cache[repo_name] = index_libretro_repo(libretro_dir / repo_name, libretro_root=libretro_dir)
                hit = repo_cache[repo_name].get(clean)
                if hit is not None:
                    resolved[hub_key] = hit[1]
                    break
    return resolved
