#!/usr/bin/env python3
"""Security regression tests for path traversal, symlink containment, and atomic writes."""

import os
import tempfile
import unittest
from pathlib import Path

if __package__:
    from . import synth
else:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import synth  # type: ignore[no-redef]

common = synth.load_script("common")
build_all = synth.load_script("build_all")


class TestPathAndSymlinkHardening(unittest.TestCase):
    def test_hub_icon_path_rejects_traversal_absolute_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_dir = root / "hub"
            hub_dir.mkdir()
            outside_dir = root / "outside"
            outside_dir.mkdir()
            outside_png = synth.write_png(outside_dir / "secret.png", synth.make_solid_png(48, 48, (200, 10, 10, 255)))
            safe_png = synth.write_png(hub_dir / "icons" / "custom.png", synth.make_solid_png(48, 48, (10, 200, 10, 255)))

            # Positive: safe relative icon_path resolves under hub_dir.
            good_hub = hub_dir / "good.tsv"
            good_hub.write_text("platform\tkey\ticon_path\n3ds\t00040000FFF00100\ticons/custom.png\n", encoding="utf-8")
            got = build_all.resolve_hub_icon_sources(good_hub)
            self.assertEqual(got, {"3DS:00040000FFF00100": safe_png})

            # Prepare symlinked dir and symlinked file attacks.
            (hub_dir / "symdir").symlink_to(outside_dir)
            (hub_dir / "symfile.png").symlink_to(outside_png)
            (hub_dir / "dangling.png").symlink_to(outside_dir / "missing.png")

            bad_paths = (
                ("absolute path", str(outside_png)),
                ("root absolute", "/etc/hosts"),
                ("dotdot escape", "../outside/secret.png"),
                ("nested dotdot", "icons/../../outside/secret.png"),
                ("dot segment", "./icons/custom.png"),
                ("backslash", "icons\\custom.png"),
                ("symlink dir", "symdir/secret.png"),
                ("symlink leaf", "symfile.png"),
                ("dangling symlink", "dangling.png"),
                ("directory leaf", "icons"),
            )
            for label, bad_icon in bad_paths:
                hub_p = hub_dir / "bad.tsv"
                hub_p.write_text(f"platform\tkey\ticon_path\n3ds\t00040000FFF00100\t{bad_icon}\n", encoding="utf-8")
                with self.subTest(case=label), self.assertRaises(ValueError):
                    build_all.resolve_hub_icon_sources(hub_p)

            # NUL byte in icon_path rejected by LF/NUL validation.
            nul_hub = hub_dir / "nul.tsv"
            nul_hub.write_bytes(b"platform\tkey\ticon_path\n3ds\t00040000FFF00100\ticons/a\x00.png\n")
            with self.assertRaises(ValueError):
                build_all.resolve_hub_icon_sources(nul_hub)

    def test_systems_tsv_and_libretro_repo_reject_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, bad_repo in (
                ("dotdot traversal", "../../outside_repo"),
                ("absolute path", "/tmp/outside_repo"),
                ("nested slash", "foo/bar"),
                ("backslash", "foo\\bar"),
                ("embedded dotdot", "foo..bar"),
            ):
                sys_tsv = root / "systems.tsv"
                sys_tsv.write_text(f"key\tlist\tthumbnails\ttitle\ngba\tGBA\t{bad_repo}\tGBA\n", encoding="utf-8")
                with self.subTest(parse_case=label), self.assertRaises(ValueError):
                    common.parse_systems_tsv(sys_tsv)
                with self.subTest(resolve_case=label), self.assertRaises(ValueError):
                    common.resolve_thumb_repo("gba", {"gba": bad_repo})

            # Symlinked repo roots and escaping repos must fail.
            lr = root / "libretro"
            lr.mkdir()
            outside = root / "outside_repo"
            synth.write_png(outside / "Named_Boxarts" / "Cobalt (USA).png", synth.make_solid_png(32, 32, (20, 40, 80, 255)))
            sym_repo = lr / "Nintendo_-_Game_Boy_Advance"
            sym_repo.symlink_to(outside)
            dangling_repo = lr / "Sega_-_Game_Gear"
            dangling_repo.symlink_to(root / "nonexistent_repo")

            with self.assertRaises(ValueError):
                build_all.index_libretro_repo(sym_repo)
            with self.assertRaises(ValueError):
                build_all.index_libretro_repo(sym_repo, libretro_root=lr)
            with self.assertRaises(ValueError):
                build_all.index_libretro_repo(dangling_repo, libretro_root=lr)
            with self.assertRaises(ValueError):
                build_all.index_libretro_repo(outside, libretro_root=lr)

            # build_all_packs must reject symlinked repo roots too.
            tables = root / "tables"
            tables.mkdir()
            (tables / "gba.tsv").write_text("crc\tname\tregion\n010035a8\tCobalt (USA)\tUSA\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_all.build_all_packs(
                    out_dir=root / "out",
                    retro_tables_dir=tables,
                    libretro_dir=lr,
                    platforms=["gba"],
                    updated_at=1700000000,
                )

    def test_dsdb_rejects_intermediate_directory_symlinks(self):
        tid = "00040000FFF00100"
        icon_bytes = synth.make_solid_png(48, 48, (30, 120, 210, 255))

        for layer in ("db", "3ds", "base", "tid"):
            with self.subTest(layer=layer), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                games = root / "games.tsv"
                games.write_text(f"title\tkind\tname\tproduct\n{tid}\tgame\tStarlight\tCTR-P-S01E\n", encoding="utf-8")
                outside = root / "outside"
                dsdb = root / "dsdb"
                dsdb.mkdir()

                if layer == "db":
                    synth.write_png(outside / "3ds" / "base" / tid / "icon.png", icon_bytes)
                    (dsdb / "db").symlink_to(outside)
                elif layer == "3ds":
                    synth.write_png(outside / "base" / tid / "icon.png", icon_bytes)
                    (dsdb / "db").mkdir()
                    (dsdb / "db" / "3ds").symlink_to(outside)
                elif layer == "base":
                    synth.write_png(outside / tid / "icon.png", icon_bytes)
                    (dsdb / "db" / "3ds").mkdir(parents=True)
                    (dsdb / "db" / "3ds" / "base").symlink_to(outside)
                else:
                    synth.write_png(outside / "icon.png", icon_bytes)
                    (dsdb / "db" / "3ds" / "base").mkdir(parents=True)
                    (dsdb / "db" / "3ds" / "base" / tid).symlink_to(outside)

                # Reject during direct directory walk (no tree list).
                with self.assertRaises(ValueError):
                    build_all.resolve_3ds_icon_sources(games, dsdb)

                # Reject when tree_list supplies the relative path.
                tree = root / "tree.txt"
                tree.write_bytes(f"db/3ds/base/{tid}/icon.png\x00".encode())
                with self.assertRaises(ValueError):
                    build_all.resolve_3ds_icon_sources(games, dsdb, tree_list=tree)

    def test_write_bytes_atomic_avoids_predictable_temp_symlink_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "out.bin"
            sentinel = root / "sentinel.txt"
            sentinel.write_bytes(b"untouched")
            # Pre-plant old predictable temp symlink name.
            decoy = root / f".{target.name}.tmp.{os.getpid()}"
            decoy.symlink_to(sentinel)

            common.write_bytes_atomic(target, b"fresh-payload")
            self.assertEqual(target.read_bytes(), b"fresh-payload")
            self.assertEqual(sentinel.read_bytes(), b"untouched")

    def test_verify_store_extras_hub_enforces_packed_and_raw_hashes(self):
        import gzip
        import hashlib

        fetch_sources = common.load_sibling(str(Path(__file__).resolve().parent.parent / "scripts" / "fetch_sources.py"), "fetch_sources")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = b"kgb-hub\t1\nG\tgba\tgba-1\tCobalt Drift\t0\t0\t0\t0\t\t\t\t\t0000000000000000\n"
            packed = gzip.compress(raw, mtime=0)
            hub_path = root / "discovery.hub.tsv.gz"
            hub_path.write_bytes(packed)
            raw_sha = hashlib.sha256(raw).hexdigest()
            packed_sha = hashlib.sha256(packed).hexdigest()
            idx = root / "store.index.v2.tsv"
            idx.write_text(
                "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra\n"
                f"hub\tall\t{raw_sha}\t{len(raw)}\t{len(packed)}\t1\tpacked_sha256={packed_sha};path=discovery.hub.tsv.gz\n",
                encoding="utf-8",
            )
            self.assertEqual(fetch_sources.verify_store_extras_hub(idx, hub_path), raw_sha)

            # Tampered packed payload fails closed.
            bad_packed = gzip.compress(raw + b"#", mtime=0)
            hub_path.write_bytes(bad_packed)
            with self.assertRaises(ValueError):
                fetch_sources.verify_store_extras_hub(idx, hub_path)


if __name__ == "__main__":
    unittest.main()
