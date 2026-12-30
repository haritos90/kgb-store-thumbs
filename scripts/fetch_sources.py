#!/usr/bin/env python3
"""Hardened upstream fetcher for 3DS, Hub, and 25 Retro thumbnail sources."""

import argparse
import gzip
import importlib.util
import os
import re
import shutil
import stat
import subprocess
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

GIT_SAFE_OPTS = (
    "-c",
    "core.symlinks=false",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
)
REPO_NAME_RE = common.REPO_NAME_RE
TABLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

URL_3DS_GAMES_INFO = "https://github.com/haritos90/3ds-games-info.git"
URL_RETRO_GAMES_INFO = "https://github.com/haritos90/retro-games-info.git"
URL_STORE_EXTRAS = "https://github.com/haritos90/kgb-store-extras.git"
URL_3DSDB = "https://github.com/ghost-land/3dsdb.git"
URL_LIBRETRO_THUMBS = "https://github.com/libretro-thumbnails/{repo}.git"

validate_repo_name = common.validate_repo_name


def _strip_git_dir(repo_dir: Path) -> None:
    git_dir = repo_dir / ".git"
    try:
        st = os.lstat(git_dir)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        git_dir.unlink()
    else:
        shutil.rmtree(git_dir)


def build_safe_git_cmd(*args: str) -> list[str]:
    """Construct a hardened git command disabling symlinks and non-HTTPS protocols."""
    return ["git", *GIT_SAFE_OPTS, *args]


def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, check=True, text=True, capture_output=True)


def _assert_regular(path: Path) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        raise ValueError(f"expected non-empty regular file: {path}")


def _verify_openssl_ed25519(pub_path: Path, expected_pub_sha: str, data_path: Path, sig_path: Path) -> None:
    _assert_regular(pub_path)
    _assert_regular(data_path)
    _assert_regular(sig_path)
    actual_pub_sha = common.sha256_file(pub_path)
    if actual_pub_sha != expected_pub_sha:
        raise ValueError(f"{pub_path}: public key fingerprint {actual_pub_sha} != {expected_pub_sha}")
    _run_cmd(
        [
            "openssl",
            "pkeyutl",
            "-verify",
            "-pubin",
            "-inkey",
            str(pub_path),
            "-rawin",
            "-in",
            str(data_path),
            "-sigfile",
            str(sig_path),
        ]
    )


def verify_3ds_games_tsv_hash(games_sha_path: Path, games_tsv_path: Path) -> str:
    """Verify `games.tsv` SHA-256 against the signed `games.sha256` manifest."""
    first_line = common.safe_read_regular_file(games_sha_path, max_bytes=4_096).decode("utf-8").splitlines()[0]
    expected_sha = first_line.split()[0]
    if not common.SHA256_HEX_RE.match(expected_sha):
        raise ValueError(f"{games_sha_path}: invalid SHA-256 entry {expected_sha!r}")
    actual_sha = common.sha256_file(games_tsv_path)
    if actual_sha != expected_sha:
        raise ValueError(f"{games_tsv_path}: sha256 {actual_sha} != {expected_sha}")
    return actual_sha


def verify_retro_tables_against_index(tables_dir: Path, required_tables: set[str] | None = None) -> int:
    """Verify every checked-out `tables/*.tsv` file against signed `tables/index.tsv`."""
    index_path = tables_dir / "index.tsv"
    raw = common.safe_read_regular_file(index_path, max_bytes=common.MAX_INDEX_BYTES).decode("utf-8")
    lines = common.split_lf_lines(raw, context=str(index_path))
    if not lines or lines[0] != "table\trows\tsha256\tbytes\tpacked":
        raise ValueError(f"{index_path}: unexpected header {lines[:1]!r}")

    expected: dict[str, tuple[str, int]] = {}
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != 5:
            raise ValueError(f"{index_path}:{lineno}: expected 5 columns")
        tbl, _rows, sha, raw_bytes_s, _packed = cols
        if not TABLE_NAME_RE.match(tbl) or not common.SHA256_HEX_RE.match(sha):
            raise ValueError(f"{index_path}:{lineno}: invalid row {line!r}")
        raw_bytes = common.parse_canon_uint(raw_bytes_s, min_val=1, context=f"{index_path}:{lineno} bytes")
        if tbl in expected:
            raise ValueError(f"{index_path}:{lineno}: duplicate table {tbl!r}")
        expected[tbl] = (sha, raw_bytes)

    checked = 0
    seen_tables: set[str] = set()
    for entry in sorted(tables_dir.iterdir(), key=lambda p: p.name):
        if entry.name in ("index.tsv", "index.tsv.sig"):
            continue
        st = os.lstat(entry)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular entry under retro tables/: {entry.name!r}")
        if not entry.name.endswith(".tsv"):
            raise ValueError(f"unexpected non-.tsv file under retro tables/: {entry.name!r}")
        tbl = entry.name[:-4]
        if tbl not in expected:
            raise ValueError(f"unlisted table under retro tables/: {entry.name!r}")
        want_sha, want_bytes = expected[tbl]
        data = common.safe_read_regular_file(entry, max_bytes=common.MAX_RAW_TSV_BYTES)
        if len(data) != want_bytes:
            raise ValueError(f"{entry.name}: size {len(data)} != {want_bytes}")
        got_sha = common.sha256_bytes(data)
        if got_sha != want_sha:
            raise ValueError(f"{entry.name}: sha256 {got_sha} != {want_sha}")
        seen_tables.add(tbl)
        checked += 1

    if required_tables:
        missing = sorted(t for t in required_tables if t in expected and t not in seen_tables)
        if missing:
            raise ValueError(f"missing required retro tables: {missing!r}")
    return checked


def verified_retro_table_names(tables_dir: Path) -> set[str]:
    """Return table keys present as regular `*.tsv` files in verified `tables/`."""
    found: set[str] = set()
    for entry in sorted(tables_dir.iterdir(), key=lambda p: p.name):
        if entry.name in ("index.tsv", "index.tsv.sig"):
            continue
        st = os.lstat(entry)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular entry under retro tables/: {entry.name!r}")
        if entry.name.endswith(".tsv"):
            found.add(entry.name[:-4])
    return found


def select_required_tables_and_repos(
    platforms: list[str],
    systems_map: dict[str, str],
    *,
    available_tables: set[str] | frozenset[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Resolve sorted retro table keys and deduplicated `{table_key: repo}` map."""
    tables: set[str] = set()
    for plat in platforms:
        if plat in ("3ds", "hub"):
            continue
        if plat in common.RETRO_PLATFORM_TABLES:
            tables.update(common.RETRO_PLATFORM_TABLES[plat])
        else:
            tables.add(plat)
    if available_tables is not None:
        tables &= set(available_tables)
    sorted_tables = sorted(tables)
    repos: dict[str, str] = {}
    for tbl in sorted_tables:
        repo = common.resolve_thumb_repo(tbl, systems_map)
        if repo is not None:
            repos[tbl] = validate_repo_name(repo)
    return sorted_tables, repos


def dsdb_sparse_patterns() -> list[str]:
    """Return sparse-checkout patterns covering 3dsdb metadata and icon files."""
    patterns: list[str] = []
    for folder in common.DSDB_FOLDER_PRIORITY:
        patterns.append(f"/db/3ds/{folder}/*/meta.json")
        patterns.append(f"/db/3ds/{folder}/*/icon.png")
        patterns.append(f"/db/3ds/{folder}/*/icon.jpg")
    return patterns


def verify_store_extras_hub(index_path: Path, hub_gz_path: Path) -> str:
    """Verify `discovery.hub.tsv.gz` packed and raw hashes against signed `store.index.v2.tsv`."""
    _assert_regular(index_path)
    _assert_regular(hub_gz_path)
    _, rows = common.read_tsv_dicts(index_path)
    hub_row = next((r for r in rows if r.get("kind") == "hub" and r.get("key") == "all"), None)
    if hub_row is None:
        raise ValueError(f"{index_path}: missing hub/all entry")
    expected_raw_sha = hub_row.get("sha256", "").strip().lower()
    expected_raw_bytes = int(hub_row.get("raw_bytes", "0"))
    expected_packed_bytes = int(hub_row.get("packed_bytes", "0"))
    extra = dict(part.split("=", 1) for part in hub_row.get("extra", "").split(";") if "=" in part)
    expected_packed_sha = extra.get("packed_sha256", "").strip().lower()
    if not common.SHA256_HEX_RE.match(expected_raw_sha) or not common.SHA256_HEX_RE.match(expected_packed_sha):
        raise ValueError(f"{index_path}: invalid hub SHA-256 fields")
    packed = common.safe_read_regular_file(hub_gz_path, max_bytes=common.MAX_FILE_BYTES)
    if len(packed) != expected_packed_bytes:
        raise ValueError(f"{hub_gz_path}: packed size {len(packed)} != {expected_packed_bytes}")
    actual_packed_sha = common.sha256_bytes(packed)
    if actual_packed_sha != expected_packed_sha:
        raise ValueError(f"{hub_gz_path}: packed SHA-256 mismatch")
    raw = gzip.decompress(packed)
    if len(raw) != expected_raw_bytes:
        raise ValueError(f"{hub_gz_path}: raw size {len(raw)} != {expected_raw_bytes}")
    if common.sha256_bytes(raw) != expected_raw_sha:
        raise ValueError(f"{hub_gz_path}: raw SHA-256 mismatch")
    return expected_raw_sha


def fetch_store_extras_hub(dest: Path, out_hub_path: Path) -> str:
    """Sparse-clone and verify `discovery.hub.tsv.gz` from `haritos90/kgb-store-extras`."""
    if dest.exists():
        shutil.rmtree(dest)
    _run_cmd(
        build_safe_git_cmd(
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            URL_STORE_EXTRAS,
            str(dest),
        )
    )
    sparse_paths = ["/store.pub", "/store.index.v2.tsv", "/store.index.v2.tsv.sig", "/discovery.hub.tsv.gz"]
    _run_cmd(["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *sparse_paths])
    _run_cmd(build_safe_git_cmd("-C", str(dest), "checkout", "--quiet", "HEAD"))
    _verify_openssl_ed25519(
        dest / "store.pub",
        common.PINNED_STORE_EXTRAS_PUB_SHA256,
        dest / "store.index.v2.tsv",
        dest / "store.index.v2.tsv.sig",
    )
    hub_sha = verify_store_extras_hub(dest / "store.index.v2.tsv", dest / "discovery.hub.tsv.gz")
    common.write_bytes_atomic(out_hub_path, common.safe_read_regular_file(dest / "discovery.hub.tsv.gz", max_bytes=common.MAX_FILE_BYTES))
    _strip_git_dir(dest)
    return hub_sha


def fetch_3ds_games_info(dest: Path) -> None:
    """Clone and cryptographically verify `haritos90/3ds-games-info`."""
    if dest.exists():
        shutil.rmtree(dest)
    _run_cmd(build_safe_git_cmd("clone", "--quiet", "--depth", "1", "--single-branch", URL_3DS_GAMES_INFO, str(dest)))
    _verify_openssl_ed25519(
        dest / "table.pub",
        common.PINNED_3DS_INFO_PUB_SHA256,
        dest / "games.sha256",
        dest / "games.sha256.sig",
    )
    verify_3ds_games_tsv_hash(dest / "games.sha256", dest / "games.tsv")


def fetch_retro_games_info(dest: Path, platforms: list[str]) -> dict[str, str]:
    """Sparse-clone and verify `haritos90/retro-games-info` tables and `systems.tsv`."""
    if dest.exists():
        shutil.rmtree(dest)
    _run_cmd(
        build_safe_git_cmd(
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            URL_RETRO_GAMES_INFO,
            str(dest),
        )
    )
    tables, _ = select_required_tables_and_repos(platforms, {})
    sparse_paths = ["/table.pub", "/systems.tsv", "/tables/index.tsv", "/tables/index.tsv.sig"]
    sparse_paths.extend(f"/tables/{tbl}.tsv" for tbl in tables)
    _run_cmd(["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *sparse_paths])
    _run_cmd(build_safe_git_cmd("-C", str(dest), "checkout", "--quiet", "HEAD"))
    _verify_openssl_ed25519(
        dest / "table.pub",
        common.PINNED_RETRO_INFO_PUB_SHA256,
        dest / "tables" / "index.tsv",
        dest / "tables" / "index.tsv.sig",
    )
    verify_retro_tables_against_index(dest / "tables", set(tables))
    return common.parse_systems_tsv(dest / "systems.tsv")


def fetch_3dsdb(dest: Path, commit_file: Path, tree_file: Path, *, pinned_commit: str | None = None) -> str:
    """Sparse-clone `ghost-land/3dsdb` icons and `meta.json` and pin exact commit SHA."""
    if dest.exists():
        shutil.rmtree(dest)
    _run_cmd(
        build_safe_git_cmd(
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            URL_3DSDB,
            str(dest),
        )
    )
    if pinned_commit:
        if not common.COMMIT_RE.match(pinned_commit):
            raise ValueError(f"invalid --3dsdb-commit: {pinned_commit!r}")
        _run_cmd(build_safe_git_cmd("-C", str(dest), "fetch", "--quiet", "--depth", "1", "origin", pinned_commit))
        target_ref = pinned_commit
    else:
        target_ref = "HEAD"

    commit = _run_cmd(["git", "-C", str(dest), "rev-parse", target_ref]).stdout.strip()
    if not common.COMMIT_RE.match(commit):
        raise ValueError(f"unexpected 3dsdb commit SHA: {commit!r}")
    common.write_bytes_atomic(commit_file, f"{commit}\n".encode("ascii"))

    tree_proc = subprocess.run(
        ["git", "-C", str(dest), "-c", "core.quotepath=false", "ls-tree", "-r", "-z", "--name-only", commit, "--", "db/3ds"],
        check=True,
        capture_output=True,
    )
    common.write_bytes_atomic(tree_file, tree_proc.stdout)

    _run_cmd(["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *dsdb_sparse_patterns()])
    _run_cmd(build_safe_git_cmd("-C", str(dest), "checkout", "--quiet", commit))
    _strip_git_dir(dest)
    return commit


def fetch_libretro_repo(repo: str, dest: Path) -> None:
    """Shallow sparse-clone one `libretro-thumbnails` repository."""
    safe_repo = validate_repo_name(repo)
    if dest.exists():
        shutil.rmtree(dest)
    url = URL_LIBRETRO_THUMBS.format(repo=safe_repo)
    _run_cmd(
        build_safe_git_cmd(
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "--no-checkout",
            "--single-branch",
            url,
            str(dest),
        )
    )
    patterns = [f"/{folder}/" for folder in common.LIBRETRO_FOLDERS]
    _run_cmd(["git", "-C", str(dest), "sparse-checkout", "set", "--no-cone", *patterns])
    _run_cmd(build_safe_git_cmd("-C", str(dest), "checkout", "--quiet", "HEAD"))
    _strip_git_dir(dest)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch verified upstream thumbnail sources.")
    parser.add_argument("--out-dir", type=Path, required=True, help="Destination workspace for fetched sources")
    parser.add_argument(
        "--platforms",
        default="all",
        help="Comma-separated platforms or 'all' (3ds + all 25 retro platforms)",
    )
    parser.add_argument("--3dsdb-commit", dest="dsdb_commit", help="Optional pinned 40-hex ghost-land/3dsdb commit")
    parser.add_argument("--skip-3ds", action="store_true", help="Skip fetching 3ds-games-info and ghost-land/3dsdb")
    parser.add_argument("--skip-retro", action="store_true", help="Skip fetching retro-games-info and libretro-thumbnails")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.platforms == "all":
        platforms = ["3ds", *sorted(common.RETRO_PLATFORM_TABLES), "hub"]
    else:
        platforms = [p.strip().lower() for p in args.platforms.split(",") if p.strip()]
        for p in platforms:
            common.validate_slug_ascii(p, context="--platforms")

    if not args.skip_3ds and ("3ds" in platforms or "hub" in platforms):
        fetch_3ds_games_info(out_dir / "3ds-games-info")
        commit = fetch_3dsdb(
            out_dir / "3dsdb",
            out_dir / "3dsdb.commit",
            out_dir / "3dsdb-tree.txt",
            pinned_commit=args.dsdb_commit,
        )
        print(f"fetched: 3ds-games-info + 3dsdb ({commit})")

    retro_selected = [p for p in platforms if p not in ("3ds", "hub")]
    if not args.skip_retro and (retro_selected or "hub" in platforms):
        target_retro = retro_selected or sorted(common.RETRO_PLATFORM_TABLES)
        retro_dir = out_dir / "retro-games-info"
        systems_map = fetch_retro_games_info(retro_dir, target_retro)
        present_tables = verified_retro_table_names(retro_dir / "tables")
        _, table_to_repo = select_required_tables_and_repos(
            target_retro, systems_map, available_tables=present_tables
        )
        libretro_root = out_dir / "libretro-thumbnails"
        libretro_root.mkdir(parents=True, exist_ok=True)
        unique_repos = sorted(set(table_to_repo.values()))
        for repo in unique_repos:
            print(f"fetching: libretro-thumbnails/{repo}")
            fetch_libretro_repo(repo, libretro_root / repo)
        print(f"fetched: retro-games-info + {len(unique_repos)} libretro-thumbnails repos")

    if "hub" in platforms:
        hub_sha = fetch_store_extras_hub(out_dir / "kgb-store-extras", out_dir / "discovery.hub.tsv.gz")
        print(f"fetched: kgb-store-extras discovery.hub.tsv.gz ({hub_sha[:12]})")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
