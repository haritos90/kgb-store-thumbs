# kgb-store-thumbs

Opt-in, Ed25519-signed companion thumbnail icon atlases (`KGI1`) for KGB. Packs downscaled `48x48` icons for Nintendo 3DS SMDH titles and the All-Systems Discovery Hub, plus `32x32` box-art thumbnails for all 25 Retro platforms using deterministic 128-color RGB565 palettes compressed with RFC 1950 zlib level 9 (`pal8_rgb565_zlib`).

## Opt-in philosophy

- **Zero ROMs, CIAs, BIOS files, or keys**: This repository distributes only downscaled `32x32` and `48x48` catalog thumbnails, manifests, and deterministic build/verification tooling.
- **Strictly user-controlled**: Thumbnail packs are disabled by default and fetched only when a user opts in via KGB Settings.
- **Signed integrity chain**: Every published pack is pinned by SHA-256, dimensions, codec, entry count, and byte length inside `thumbs.index.tsv`, which is signed with Ed25519 (`thumbs.index.tsv.sig`) and verified against `thumbs.pub`.

## Repository layout

| Path | Holds |
| --- | --- |
| [`schemas/kgi1.md`](schemas/kgi1.md) | Byte-level `KGI1` v1 container format, canonical key rules, hub input schema, and `thumbs.index.tsv` specification |
| [`scripts/common.py`](scripts/common.py) | Shared constants, 25 retro platform specs, `table.jq` filename sanitization, base-title normalization, and strict zlib/TSV helpers |
| [`scripts/png_codec.py`](scripts/png_codec.py) | Pure-Python RGB565 math and RFC 2083 PNG decode, encode, and chunk-CRC verification |
| [`scripts/img_quant.py`](scripts/img_quant.py) | Aspect-preserving Lanczos framing (Pillow + pure-Python fallback) and deterministic median-cut RGB565 quantizer |
| [`scripts/build_kgi1.py`](scripts/build_kgi1.py) | Deterministic `KGI1` pack compiler (Pillow Lanczos + median-cut with pure-Python fallback) and pure-Python binary verifier |
| [`scripts/fetch_sources.py`](scripts/fetch_sources.py) | Hardened upstream fetcher pinning `3ds-games-info` and `retro-games-info` Ed25519 keys, sparse `ghost-land/3dsdb`, and `libretro-thumbnails` |
| [`scripts/source_resolvers.py`](scripts/source_resolvers.py) | Hardened `3dsdb`, `libretro-thumbnails`, and `kgb-hub` icon source indexers with component-wise symlink/root containment checks |
| [`scripts/build_all.py`](scripts/build_all.py) | Offline multi-platform compiler emitting `packs/3ds.kgi1`, `packs/hub.kgi1`, and all 25 retro `packs/<sys>.kgi1` atlases |
| [`scripts/build_thumbs_index.py`](scripts/build_thumbs_index.py) | Deterministic `thumbs.index.tsv` generator and strict end-to-end validator |
| [`tests/`](tests/) | Offline synthetic unit, determinism, corruption, workflow-security, and repository-hygiene tests |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | Pull-request and push test workflow running `ruff` and unit tests with both Pillow and pure-Python verifiers |
| [`.github/workflows/update.yml`](.github/workflows/update.yml) | Hardened monthly 4-job (`test` -> `build` -> `sign` -> `publish`) signed atlas pipeline |

## Building and verifying locally

All build and verification scripts accept explicit CLI paths and keep build execution completely offline once upstream sources are fetched.

```sh
python3 -I -B scripts/fetch_sources.py --out-dir sources

SOURCE_DATE_EPOCH=1700000000 python3 -I -B scripts/build_all.py \
  --sources-dir sources \
  --out-dir out

python3 -I -B scripts/build_thumbs_index.py \
  --verify out/thumbs.index.tsv \
  --root-dir out
```

Verify a single `.kgi1` atlas in pure Python (no Pillow required):

```sh
python3 -I -B scripts/build_kgi1.py --verify out/packs/3ds.kgi1
```

Verify a published manifest signature against `thumbs.pub` with OpenSSL 3+ (or `ed25519-compact` on 3DS):

```sh
openssl pkeyutl -verify -pubin -inkey thumbs.pub -rawin -in thumbs.index.tsv -sigfile thumbs.index.tsv.sig
```

Run the full offline test suite and linter:

```sh
python3 -m unittest discover -s tests
ruff check scripts tests
bash tests/run.sh
```

## Automated updates and 4-job signing security

[`.github/workflows/update.yml`](.github/workflows/update.yml) runs on the 1st of every month (`17 4 1 * *`) and supports manual `workflow_dispatch` runs with `publish=false` as the safe dry-run default.

1. **`test`**: Calls [`.github/workflows/ci.yml`](.github/workflows/ci.yml) to run `ruff` and unit tests without any secrets or write scopes.
2. **`build`** (`contents: read`): Verifies `thumbs.pub` when publishing, fetches pinned upstream metadata and artwork over hardened HTTPS git clones, compiles all `.kgi1` atlases and `thumbs.index.tsv`, detects no-op builds (`changed=false`) to skip signing when pack hashes are unchanged, and uploads the unsigned bundle artifact.
3. **`sign`** (`environment: release`, `contents: read`, `refs/heads/main` only): Sparse-checkouts only `/thumbs.pub` with zero build scripts present, downloads the artifact bundle, validates every `.kgi1` header, IEEE CRC32, index order, offset bounds, zlib payload, RGB565 round-trip, and `thumbs.index.tsv` SHA-256 in pure Python before touching `THUMBS_SIGNING_KEY`, signs `thumbs.index.tsv` into a 64-byte `thumbs.index.tsv.sig`, verifies against `thumbs.pub`, and uploads the signature artifact.
4. **`publish`** (`contents: write`, `refs/heads/main` only): Checks out with `persist-credentials: false`, verifies the signature and every file under `out/` against `thumbs.index.tsv` without running `pip install`, installs `packs/`, `thumbs.index.tsv`, and `thumbs.index.tsv.sig`, runs offline verification tests, and pushes to `main` using an ephemeral per-command auth header only when staged artifacts differ.

To enable signing and publishing, commit the Ed25519 public key as `thumbs.pub` at the repository root and store the matching private PEM in the `THUMBS_SIGNING_KEY` secret of the repository's `release` environment.

## Upstream attribution

- **3dsdb** (<https://github.com/ghost-land/3dsdb>, GPL-3.0) — Native `48x48` Nintendo 3DS and DSiWare eShop icons pinned by exact commit SHA.
- **libretro-thumbnails** (<https://github.com/libretro-thumbnails>) — Retro platform box art (`Named_Boxarts`), title screens (`Named_Titles`), and in-game snaps (`Named_Snaps`) downscaled to `32x32` (and `48x48` for hub spotlights).
- **GameTDB** (<https://www.gametdb.com>) — Catalog cross-reference metadata and artwork attribution across Nintendo DS, DSi, and 3DS catalogs; submit corrections upstream at GameTDB.
- **3ds-games-info** (<https://github.com/haritos90/3ds-games-info>, GPL-3.0) — Signed canonical 3DS Title ID and product-code catalog used for `(kind, 3-char stem)` regional icon deduplication.
- **retro-games-info** (<https://github.com/haritos90/retro-games-info>, GPL-3.0) — Signed retro catalog tables, `systems.tsv` repository mappings, and thumbnail filename sanitization rules.

Game titles, logos, and box artwork remain the property of their respective copyright holders and are used solely as low-resolution catalog identifiers for informational display.

## License

Build, packing, validation, and test scripts in this repository are licensed under the GNU General Public License v3.0 or later ([`LICENSE`](LICENSE)). Derived thumbnail assets remain subject to the attribution and licensing terms of their upstream sources listed above.
