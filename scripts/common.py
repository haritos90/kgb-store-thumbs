"""Shared KGI1 constants, platform specs, key hashing, sanitization, and TSV/zlib helpers."""

import gzip
import hashlib
import importlib.util
import io
import os
import re
import stat
import struct
import sys
import tempfile
import unicodedata
import zlib
from pathlib import Path

KGI1_MAGIC = b"KGI1"
KGI1_VERSION = 1
KGI1_HEADER_BYTES = 24
KGI1_ENTRY_BYTES = 16
MAX_ENTRIES = 65_536
MAX_BLOB_BYTES = 8_192
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_INDEX_BYTES = 65_536
MAX_GZIP_BYTES = 4 * 1024 * 1024
MAX_RAW_TSV_BYTES = 16 * 1024 * 1024

ALLOWED_SIDES = frozenset({32, 48})
CODEC_PNG = 0
CODEC_PAL8_RGB565_ZLIB = 1
CODEC_PAL8A1_RGB565_ZLIB = 2
CODEC_TO_NAME = {
    CODEC_PNG: "png",
    CODEC_PAL8_RGB565_ZLIB: "pal8_rgb565_zlib",
    CODEC_PAL8A1_RGB565_ZLIB: "pal8a1_rgb565_zlib",
}
NAME_TO_CODEC = {name: code for code, name in CODEC_TO_NAME.items()}

DARK_MAT_RGBA = (18, 20, 26, 255)
DEFAULT_MAX_COLORS = 128
DEFAULT_CROP_THRESHOLD = 1.40

THUMBS_INDEX_COLUMNS = (
    "platform",
    "codec",
    "width",
    "height",
    "entries",
    "blobs",
    "bytes",
    "sha256",
    "updated_at",
    "path",
)
THUMBS_INDEX_HEADER = "\t".join(THUMBS_INDEX_COLUMNS)

U32_MAX = 0xFFFF_FFFF
U64_MAX = 0xFFFF_FFFF_FFFF_FFFF

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ICON_HASH_HEX_RE = re.compile(r"^[0-9a-f]{16}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TITLE_ID_RE = re.compile(r"^[0-9A-F]{16}$")
STEM3_RE = re.compile(r"^[A-Z0-9]{3}$")
# Matches retro-games-info/table.jq `def clean`.
THUMB_UNSAFE_RE = re.compile(r'[&*/:`"<>?\\|]')
PAREN_TAG_RE = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])")

OWN_FORM = "H"
ALONE_CODES = frozenset({"AT8J"})
LISTED_3DS_KINDS = frozenset({"game", "virtual_console", "demo", "dsiware"})
DSDB_FOLDER_PRIORITY = (
    "base",
    "virtual-console",
    "dsiware",
    "digital-demos",
    "kiosk-demos",
    "region-free",
    "unknown-other",
)
DSDB_FOLDER_RANK = {folder: idx for idx, folder in enumerate(DSDB_FOLDER_PRIORITY)}
LIBRETRO_FOLDERS = ("Named_Boxarts", "Named_Titles", "Named_Snaps")

# Exact 25 KGB Store retro platforms and their retro-games-info tables.
RETRO_PLATFORM_TABLES: dict[str, tuple[str, ...]] = {
    "ds": ("nds", "dsi"),
    "gba": ("gba",),
    "gb": ("gb",),
    "gbc": ("gbc",),
    "nes": ("nes", "fds"),
    "snes": ("snes",),
    "md": ("md",),
    "sms": ("sms",),
    "gg": ("gg",),
    "pce": ("pce",),
    "psx": ("psx",),
    "arcade": ("fbneo", "mame2003", "mame2000"),
    "vb": ("vb",),
    "fds": ("fds",),
    "ngp": ("ngp",),
    "ngpc": ("ngpc",),
    "ws": ("ws",),
    "wsc": ("wsc",),
    "a2600": ("a2600",),
    "a7800": ("a7800",),
    "lynx": ("lynx",),
    "32x": ("32x",),
    "megacd": ("megacd",),
    "sg1000": ("sg1000",),
    "n64": ("n64",),
}

# Fallback repo names when a platform is absent from systems.tsv.
FALLBACK_THUMB_REPOS: dict[str, str] = {
    "nds": "Nintendo_-_Nintendo_DS",
    "dsi": "Nintendo_-_Nintendo_DSi",
    "gba": "Nintendo_-_Game_Boy_Advance",
    "gb": "Nintendo_-_Game_Boy",
    "gbc": "Nintendo_-_Game_Boy_Color",
    "nes": "Nintendo_-_Nintendo_Entertainment_System",
    "snes": "Nintendo_-_Super_Nintendo_Entertainment_System",
    "md": "Sega_-_Mega_Drive_-_Genesis",
    "sms": "Sega_-_Master_System_-_Mark_III",
    "gg": "Sega_-_Game_Gear",
    "pce": "NEC_-_PC_Engine_-_TurboGrafx_16",
    "psx": "Sony_-_PlayStation",
    "fbneo": "FBNeo_-_Arcade_Games",
    "mame2003": "MAME",
    "mame2000": "MAME",
    "vb": "Nintendo_-_Virtual_Boy",
    "fds": "Nintendo_-_Family_Computer_Disk_System",
    "ngp": "SNK_-_Neo_Geo_Pocket",
    "ngpc": "SNK_-_Neo_Geo_Pocket_Color",
    "ws": "Bandai_-_WonderSwan",
    "wsc": "Bandai_-_WonderSwan_Color",
    "a2600": "Atari_-_2600",
    "a7800": "Atari_-_7800",
    "lynx": "Atari_-_Lynx",
    "32x": "Sega_-_32X",
    "megacd": "Sega_-_Mega-CD_-_Sega_CD",
    "sg1000": "Sega_-_SG-1000",
    "n64": "Nintendo_-_Nintendo_64",
}

PLATFORM_ALIASES: dict[str, str] = {
    "nds": "ds",
    "dsi": "ds",
    "fbneo": "arcade",
    "mame2003": "arcade",
    "mame2000": "arcade",
    "sg": "sg1000",
}

PINNED_3DS_INFO_PUB_SHA256 = "a3347aed64aa5d051fee6520345872684f2b8a0690cc07987092feb32ab6a256"
PINNED_RETRO_INFO_PUB_SHA256 = "927747891373c22b4ab3ba764554bd97dc6270d03c35a121858248b64769bf55"
PINNED_STORE_EXTRAS_PUB_SHA256 = "7fb118b57e5f23e42b137bc095c7f1360b5d669192ce6e510c29332b74625fca"


def load_sibling(caller_file: str, name: str):
    """Load a sibling script module safely under `python3 -I`."""
    mod_name = f"scripts.{name}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    path = Path(caller_file).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load sibling module {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def sha256_bytes(data: bytes) -> str:
    """Return lowercase 64-hex SHA-256 digest."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Return lowercase 64-hex SHA-256 digest of a regular file."""
    return sha256_bytes(safe_read_regular_file(path, max_bytes=MAX_FILE_BYTES))


def canonicalize_key(raw_key: str) -> str:
    """Normalize a lookup key to trimmed uppercase ASCII."""
    clean = raw_key.strip().upper()
    if not clean:
        raise ValueError("canonical_key must be non-empty")
    if not clean.isascii():
        raise ValueError(f"canonical_key must be ASCII: {raw_key!r}")
    return clean


def key_hash_u64(canonical_key: str) -> int:
    """Compute big-endian u64 of `SHA-256(upper(canonical_key))[0..8]`."""
    upper = canonicalize_key(canonical_key).encode("utf-8")
    digest = hashlib.sha256(upper).digest()
    return int.from_bytes(digest[:8], "big")


def canonical_platform_key(raw: str) -> str:
    """Normalize a platform key or alias to its canonical store slug."""
    low = raw.strip().lower()
    return PLATFORM_ALIASES.get(low, low)


def sanitize_thumbnail_name(name: str) -> str:
    """Sanitize a libretro thumbnail filename matching `retro-games-info/table.jq`."""
    return THUMB_UNSAFE_RE.sub("_", name.strip())


def normalize_base_title(name: str) -> str:
    """Normalize game title without regional, revision, or disc tags."""
    stripped = PAREN_TAG_RE.sub("", name).strip()
    folded = unicodedata.normalize("NFKC", stripped).lower()
    folded = re.sub(r"[™®©℠]|\(tm\)|\btm\b", "", folded)
    no_marks = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", folded)
        if not unicodedata.combining(ch) or ch in "\u3099\u309a"
    )
    cleaned = unicodedata.normalize("NFKC", no_marks)
    cleaned = re.sub(r"[&＆]", " and ", cleaned)
    return re.sub(r"[\W_]+", "", cleaned)


def lending_stem_3ds(product: str | None) -> str | None:
    """Return 3-char regional product stem matching `3ds-games-info` rules."""
    if not product or product.count("-") != 2:
        return None
    _, form, code = product.strip().upper().split("-")
    if len(code) != 4 or form == OWN_FORM or code in ALONE_CODES:
        return None
    prefix = code[:3]
    return prefix if STEM3_RE.match(prefix) else None


def validate_repo_name(repo: str, *, context: str = "libretro-thumbnails repo") -> str:
    """Ensure a libretro-thumbnails repository leaf is safe."""
    if not REPO_NAME_RE.match(repo) or ".." in repo or "/" in repo or "\\" in repo:
        raise ValueError(f"{context}: unsafe repo name {repo!r}")
    return repo


def parse_systems_tsv(path: Path) -> dict[str, str]:
    """Parse `retro-games-info/systems.tsv` into `{table_key: libretro_repo}`."""
    _, rows = read_tsv_dicts(path)
    mapping: dict[str, str] = {}
    for row in rows:
        key = (row.get("key") or "").strip()
        repo = (row.get("thumbnails") or "").strip()
        if key and repo and repo != "-":
            mapping[key] = validate_repo_name(repo, context=f"{path} thumbnails")
    return mapping


def resolve_thumb_repo(table_key: str, systems_map: dict[str, str] | None = None) -> str | None:
    """Resolve exact `libretro-thumbnails` repo name for one table key."""
    if systems_map and table_key in systems_map:
        return validate_repo_name(systems_map[table_key], context=f"systems_map[{table_key!r}]")
    repo = FALLBACK_THUMB_REPOS.get(table_key)
    return validate_repo_name(repo, context=f"fallback[{table_key!r}]") if repo is not None else None


def compress_zlib(raw: bytes) -> bytes:
    """Compress bytes deterministically with RFC 1950 zlib level 9."""
    return zlib.compress(raw, 9)


def verify_zlib_stream(
    packed: bytes,
    *,
    max_packed: int = MAX_BLOB_BYTES,
    max_raw: int = 4_096,
    context: str = "zlib stream",
) -> bytes:
    """Verify strict RFC 1950 zlib framing, Adler-32 trailer, and size bounds."""
    if len(packed) > max_packed:
        raise ValueError(f"{context}: compressed size {len(packed)} exceeds {max_packed}")
    if len(packed) < 6:
        raise ValueError(f"{context}: truncated zlib stream ({len(packed)} bytes)")
    cmf, flg = packed[0], packed[1]
    if (cmf & 0x0F) != 8 or (cmf >> 4) > 7:
        raise ValueError(f"{context}: invalid zlib CMF 0x{cmf:02x}")
    if ((cmf << 8) + flg) % 31 != 0:
        raise ValueError(f"{context}: invalid zlib header check bits")
    if flg & 0x20:
        raise ValueError(f"{context}: preset dictionary FDICT forbidden")

    dec = zlib.decompressobj(wbits=zlib.MAX_WBITS)
    try:
        raw = dec.decompress(packed, max_raw + 1)
    except zlib.error as err:
        raise ValueError(f"{context}: corrupt zlib stream: {err}") from None
    if len(raw) > max_raw or dec.unconsumed_tail:
        raise ValueError(f"{context}: decompressed size exceeds {max_raw}")
    if not dec.eof:
        try:
            raw += dec.flush()
        except zlib.error as err:
            raise ValueError(f"{context}: corrupt zlib stream: {err}") from None
    if len(raw) > max_raw:
        raise ValueError(f"{context}: decompressed size exceeds {max_raw}")
    if not dec.eof:
        raise ValueError(f"{context}: truncated zlib stream before EOF")
    if dec.unused_data:
        raise ValueError(f"{context}: trailing bytes ({len(dec.unused_data)}B) after trailer")
    expected_adler = struct.pack(">I", zlib.adler32(raw) & 0xFFFF_FFFF)
    if packed[-4:] != expected_adler:
        raise ValueError(f"{context}: Adler-32 trailer mismatch")
    return raw


def parse_safe_rel_parts(rel_path: str, *, context: str = "path") -> tuple[str, ...]:
    """Split a safe relative POSIX path rejecting absolutes, `.`, `..`, NUL, and `\\`."""
    if not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise ValueError(f"{context}: unsafe relative path {rel_path!r}")
    if rel_path.startswith("/") or (len(rel_path) >= 2 and rel_path[1] == ":") or Path(rel_path).is_absolute():
        raise ValueError(f"{context}: absolute path forbidden {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{context}: invalid path segment in {rel_path!r}")
    return tuple(parts)


def safe_child_path(
    root: Path,
    rel_parts: tuple[str, ...] | list[str] | str,
    *,
    expect: str = "file",
    missing_ok: bool = False,
    root_real: Path | None = None,
    context: str = "path",
) -> Path | None:
    """Resolve child under `root`, checking every component via `os.lstat` and `realpath`."""
    if expect not in ("file", "dir"):
        raise ValueError(f"{context}: invalid expect mode {expect!r}")
    parts = parse_safe_rel_parts(rel_parts, context=context) if isinstance(rel_parts, str) else tuple(rel_parts)
    if not parts or any(not p or p in (".", "..") or "/" in p or "\\" in p or "\x00" in p for p in parts):
        raise ValueError(f"{context}: unsafe relative parts {parts!r}")
    try:
        st_root = os.lstat(root)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ValueError(f"{context}: missing root {root}") from None
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise ValueError(f"{context}: refusing symlink or non-directory root {root}")
    base_real = root_real if root_real is not None else Path(os.path.realpath(root))
    cur = root
    for idx, part in enumerate(parts):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise ValueError(f"{context}: missing path {cur}") from None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"{context}: refusing symlink {cur}")
        if idx < len(parts) - 1:
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"{context}: non-directory component {cur}")
        elif expect == "file" and not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{context}: refusing non-regular file {cur}")
        elif expect == "dir" and not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{context}: refusing non-directory {cur}")
    if not Path(os.path.realpath(cur)).is_relative_to(base_real):
        raise ValueError(f"{context}: path escapes root {cur}")
    return cur


def safe_read_regular_file(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular non-symlink file within `max_bytes`."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path}: must be a regular non-symlink file")
    if st.st_size > max_bytes:
        raise ValueError(f"{path}: size {st.st_size} exceeds limit {max_bytes}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        fh = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    with fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{path}: size exceeds limit {max_bytes}")
    return data


def validate_slug_ascii(text: str, *, context: str = "slug") -> str:
    """Validate lowercase ASCII platform/pack slug."""
    if not SLUG_RE.match(text):
        raise ValueError(f"{context}: invalid slug {text!r}")
    return text


def parse_canon_uint(
    text: str,
    *,
    min_val: int = 0,
    max_val: int | None = None,
    context: str = "integer",
) -> int:
    """Parse canonical base-10 non-negative integer without leading zeros."""
    if not text or not text.isascii() or not text.isdigit():
        raise ValueError(f"{context}: invalid canonical integer {text!r}")
    if len(text) > 1 and text.startswith("0"):
        raise ValueError(f"{context}: leading zero forbidden in {text!r}")
    val = int(text)
    if val < min_val or (max_val is not None and val > max_val):
        raise ValueError(f"{context}: value {val} out of allowed bounds")
    return val


def split_lf_lines(text: str, *, context: str = "TSV") -> list[str]:
    """Split LF-only text while forbidding CR and NUL bytes."""
    if "\r" in text or "\x00" in text:
        raise ValueError(f"{context}: CR and NUL bytes are forbidden")
    if not text:
        return []
    return text.removesuffix("\n").split("\n")


def read_tsv_dicts(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a UTF-8 LF-only TSV file preserving exact column counts."""
    raw = safe_read_regular_file(path, max_bytes=MAX_RAW_TSV_BYTES).decode("utf-8")
    return parse_tsv_text(raw, context=str(path))


def read_text_maybe_gz(path: Path) -> str:
    """Read a plain or gzipped UTF-8 file with strict size bounds."""
    data = safe_read_regular_file(path, max_bytes=MAX_RAW_TSV_BYTES)
    if data.startswith(b"\x1f\x8b"):
        if len(data) > MAX_GZIP_BYTES:
            raise ValueError(f"{path}: gzip file exceeds {MAX_GZIP_BYTES} bytes")
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
            raw_bytes = gz.read(MAX_RAW_TSV_BYTES + 1)
        if len(raw_bytes) > MAX_RAW_TSV_BYTES:
            raise ValueError(f"{path}: decompressed TSV exceeds {MAX_RAW_TSV_BYTES} bytes")
        return raw_bytes.decode("utf-8")
    return data.decode("utf-8")


def read_tsv_maybe_gz(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a plain or gzipped UTF-8 LF-only TSV file with size bounds."""
    return parse_tsv_text(read_text_maybe_gz(path), context=str(path))


def parse_tsv_text(text: str, *, context: str = "TSV") -> tuple[list[str], list[dict[str, str]]]:
    """Parse UTF-8 LF-only TSV text into `(header, rows)`."""
    if not text:
        raise ValueError(f"{context}: empty TSV")
    lines = split_lf_lines(text, context=context)
    header = lines[0].split("\t")
    rows: list[dict[str, str]] = []
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != len(header):
            raise ValueError(f"{context}:{lineno}: expected {len(header)} cols, got {len(cols)}")
        rows.append(dict(zip(header, cols)))
    return header, rows


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Create parent directories and atomically replace `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
