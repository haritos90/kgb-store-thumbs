# KGI1 Binary Atlas & Manifest Specification

This document specifies the `KGI1` packed icon atlas binary format, canonical lookup keys, `discovery.hub.tsv.gz` spotlight input schema, and the Ed25519-signed `thumbs.index.tsv` manifest emitted by `kgb-store-thumbs`. Every numeric field on disk is little-endian and bounded so embedded Nintendo 3DS readers can parse and decode icons with fixed memory and zero panics.

## 1. `KGI1` binary layout (`packs/<platform>.kgi1`)

Every `.kgi1` file consists of three contiguous regions with zero unreferenced gaps or trailing bytes: a 24-byte header, a sorted index table (`entry_count * 16` bytes), and a deduplicated blob payload region starting at `data_off`.

### 1.1 Header (`24` bytes, little-endian `<4sBBBBIIII`)

| Offset | Size | Field | Type | Constraint |
| --- | --- | --- | --- | --- |
| `0..4` | 4 | `magic` | `[u8; 4]` | Exact ASCII bytes `b"KGI1"` |
| `4` | 1 | `version` | `u8` | Must equal `1` |
| `5` | 1 | `width` | `u8` | `32` or `48` pixels |
| `6` | 1 | `height` | `u8` | `32` or `48` pixels |
| `7` | 1 | `codec` | `u8` | `0` = PNG, `1` = `PAL8_RGB565_ZLIB` opaque, `2` = `PAL8A1_RGB565_ZLIB` (index `0` transparent) |
| `8..12` | 4 | `entry_count` | `u32` LE | `0..=65536` |
| `12..16` | 4 | `blob_count` | `u32` LE | `0..=entry_count`; must be `0` iff `entry_count == 0` |
| `16..20` | 4 | `data_off` | `u32` LE | Must equal `24 + entry_count * 16` |
| `20..24` | 4 | `header_crc32` | `u32` LE | IEEE CRC32 of header bytes `0..20` |

### 1.2 Sorted index (`entry_count * 16` bytes, little-endian `<QII`)

The index begins at byte offset `24` and stores `entry_count` fixed 16-byte records sorted strictly ascending by numeric `key_hash` (`entry[i].key_hash < entry[i + 1].key_hash`), enabling `O(log N)` binary search without heap allocation.

| Offset | Size | Field | Type | Constraint |
| --- | --- | --- | --- | --- |
| `0..8` | 8 | `key_hash` | `u64` LE | Big-endian `u64` of `SHA-256(key.strip().upper())[0..8]`, stored little-endian `<Q` on disk |
| `8..12` | 4 | `blob_off` | `u32` LE | Absolute file offset (`>= data_off` and `blob_off + blob_len <= file_size`) |
| `12..16` | 4 | `blob_len` | `u32` LE | `1..=8192` bytes |

Multiple distinct `key_hash` entries may share the exact same `(blob_off, blob_len)` pair so regional copies, multi-disc releases, and identical covers store only one compressed blob. The set of unique `(blob_off, blob_len)` spans must have cardinality `blob_count` and partition `[data_off, file_size)` contiguously with zero overlaps or unreferenced gaps.

Concrete `key_hash` test vectors (after `key.strip().upper()`):

| Raw input | Canonical ASCII | `SHA-256[0..8]` | `key_hash` (`u64`) | On-disk `<Q` bytes |
| --- | --- | --- | --- | --- |
| `00040000FFF00100` | `00040000FFF00100` | `81bf9a5eff304ad3` | `0x81bf9a5eff304ad3` | `d34a30ff5e9abf81` |
| `010035a8` | `010035A8` | `fc5729fcee386ccf` | `0xfc5729fcee386ccf` | `cf6c38eefc2957fc` |
| `3ds:00040000FFF00100` | `3DS:00040000FFF00100` | `bb0a6a4261822b0e` | `0xbb0a6a4261822b0e` | `0e2b8261426a0abb` |

### 1.3 Blob payload codecs

| Header `codec` | Manifest name | Payload definition |
| --- | --- | --- |
| `0` | `png` | Standard PNG image of exact dimensions `width x height` (`<= 8192` bytes) |
| `1` | `pal8_rgb565_zlib` | RFC 1950 zlib level-9 stream of `[pal_len_m1: u8][pal: (pal_len_m1 + 1) * u16 LE RGB565][indices: width * height * u8]`, all pixels opaque |
| `2` | `pal8a1_rgb565_zlib` | Same layout as `pal8_rgb565_zlib`, except palette index `0` decodes to transparent RGBA `(0, 0, 0, 0)` and palette entries `1..pal_len` decode as opaque RGB565 |

For codecs `1` and `2`, `pal_len = pal_len_m1 + 1` (`1..=256`; the standard compiler targets at most `128` entries via median-cut quantization). The decompressed byte length must equal `1 + 2 * pal_len + width * height` exactly, and every pixel index must be strictly less than `pal_len`.

RGB565 conversion rules (exact round-trip across all 65,536 values):

- Packing RGB888 to RGB565: `r5 = (r * 31 + 127) // 255`, `g6 = (g * 63 + 127) // 255`, `b5 = (b * 31 + 127) // 255`, `rgb565 = (r5 << 11) | (g6 << 5) | b5`.
- Expanding RGB565 to RGB888: `r8 = (r5 << 3) | (r5 >> 2)`, `g8 = (g6 << 2) | (g6 >> 4)`, `b8 = (b5 << 3) | (b5 >> 2)`.

### 1.4 Thumbnail framing and quantization pipeline

1. Native size matches (`src_w == width` and `src_h == height`, such as `48x48` 3DS SMDH icons) pass through without resampling blur.
2. Moderate aspect ratios (`max(src_w / src_h, src_h / src_w) <= 1.40`) use smart center-crop to match target aspect ratio (centered horizontally, 40% top bias vertically on portrait covers so top title logos remain framed) followed by Lanczos resampling.
3. Extreme portrait or landscape covers (`ratio > 1.40`, such as wide horizontal SNES/N64 boxes or tall Super Famicom/WonderSwan boxes) use proportional Lanczos fit centered on a clean dark mat `(18, 20, 26, 255)` for `codec=1` or transparent `(0, 0, 0, 0)` for `codec=2`.
4. Quantization produces at most `128` canonical ascending RGB565 palette entries (or `127` opaque entries plus transparent index `0` for `codec=2`) via deterministic median-cut without dithering, then compresses with RFC 1950 zlib level 9.

## 2. Canonical keys and deduplication rules

| Pack | Dimensions | Canonical key | Upstream source & dedup |
| --- | --- | --- | --- |
| `3ds` | `48x48` | 16-hex uppercase Title ID (`00040000FFF00100`) | Native `48x48` icons from pinned `ghost-land/3dsdb`; regional copies sharing `(kind, 3-char product stem)` map to one shared `blob_off` |
| `hub` | `48x48` | Uppercased `<PLATFORM>:<KEY>` (`3DS:00040000FFF00100`, `GBA:010035A8`) | Spotlight entries listed in `discovery.hub.tsv.gz`, sourced from `3dsdb` and `libretro-thumbnails` |
| 25 retro packs | `32x32` | Uppercased primary catalog key from `retro-games-info` (`crc`, `serial`, or `romset`) | `libretro-thumbnails` mapped via `retro-games-info/systems.tsv` (`Named_Boxarts` -> `Named_Titles` -> `Named_Snaps`); sanitized with `&*/:\`"<>?\|` -> `_`; deduplicated by normalized base title (`len >= 3`) and content hash |

The 25 retro platform packs match KGB's Store catalog keys: `ds` (`nds` + `dsi`), `gba`, `gb`, `gbc`, `nes` (`nes` + `fds`), `snes`, `md`, `sms`, `gg`, `pce`, `psx`, `arcade` (`fbneo` + `mame2003` + `mame2000`), `vb`, `fds`, `ngp`, `ngpc`, `ws`, `wsc`, `a2600`, `a7800`, `lynx`, `32x`, `megacd`, `sg1000`, and `n64`.

## 3. Spotlight hub input (`discovery.hub.tsv.gz`)

`scripts/build_all.py --hub-tsv` reads either gzipped or plain UTF-8 LF-only spotlight manifests in the `kgb-hub\t1` multi-record wire format, and also supports flat TSV override manifests with strict header and path validation.

### 3.1 `kgb-hub\t1` multi-record wire format

Line 1 must equal `kgb-hub\t1`, followed by LF-delimited typed records whose column counts and cross-references are strictly validated:

| Record | Columns | Layout |
| --- | --- | --- |
| `S` | `8` | `S\t<slug>\t<kind>\t<title>\t<subtitle>\t<platform_filter>\t<mood_mask>\t<item_count>` |
| `G` | `14` | `G\t<idx>\t<platform>\t<key>\t<name>\t<year>\t<publisher>\t<genre>\t<col8>\t<col9>\t<col10>\t<flags>\t<score>\t<icon_hash_hex>` |
| `R` | `5` | `R\t<shelf_slug>\t<rank>\t<game_idx>\t<blurb>` |

`G` records must carry sequential 0-based `<idx>` values, non-empty `<platform>` and `<key>` fields, and an optional 16-hex `<icon_hash_hex>` matching `SHA-256(key.strip().upper())[0..8]`. Every `R` record must reference an existing `S` `<shelf_slug>` and valid `G` `<game_idx>`.

### 3.2 Flat-TSV override format and platform normalization

Flat TSV override inputs must provide a `platform` header column and a key column (`key`, `title_id_or_key`, `title`, or `id`), plus optional `name` and `icon_path` columns. Any `icon_path` must be a safe relative POSIX path under the manifest directory with no `.`, `..`, NUL, `\`, symlinks, or root escapes.

Platform aliases (`nds`/`dsi` -> `ds`, `fbneo`/`mame2003`/`mame2000` -> `arcade`, `sg` -> `sg1000`) normalize to canonical store platform keys for the `<platform>:<key>` hub index while retaining table hints for upstream artwork lookup.

## 4. Signed master manifest (`thumbs.index.tsv`)

`thumbs.index.tsv` is a UTF-8 LF-only 10-column TSV (`<= 65536` bytes) sorted strictly ascending by `platform` and accompanied by a 64-byte raw Ed25519 signature `thumbs.index.tsv.sig` verified against the repository's committed `thumbs.pub` public key.

```tsv
platform	codec	width	height	entries	blobs	bytes	sha256	updated_at	path
```

| Column | Format | Semantics |
| --- | --- | --- |
| `platform` | `^[a-z0-9][a-z0-9_-]{0,23}$` | Pack identifier (`3ds`, `hub`, or one of the 25 retro platform keys), strictly ascending |
| `codec` | `png`, `pal8_rgb565_zlib`, or `pal8a1_rgb565_zlib` | Matches header `codec` (`0`, `1`, or `2`) |
| `width` | `32` or `48` | Matches header `width` |
| `height` | `32` or `48` | Matches header `height` |
| `entries` | `0..=65536` | Matches header `entry_count` |
| `blobs` | `0..=entries` | Matches header `blob_count` |
| `bytes` | `24..=33554432` | Exact file byte length of `path` |
| `sha256` | 64 lowercase hex chars | Exact SHA-256 digest of `path` |
| `updated_at` | Positive base-10 integer | UTC Unix epoch timestamp (`SOURCE_DATE_EPOCH`); preserved when a pack's `sha256` is unchanged |
| `path` | `packs/<platform>.kgi1` | Exact safe relative path to the `.kgi1` atlas |

Verification command with OpenSSL 3+:

```sh
openssl pkeyutl -verify -pubin -inkey thumbs.pub -rawin -in thumbs.index.tsv -sigfile thumbs.index.tsv.sig
```
