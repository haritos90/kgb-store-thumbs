#!/usr/bin/env python3
"""Unit and offline integration tests for fetch_sources and build_all pipelines."""

import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from . import synth
else:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import synth  # type: ignore[no-redef]

common = synth.load_script("common")
build_kgi1 = synth.load_script("build_kgi1")
build_all = synth.load_script("build_all")
build_thumbs_index = synth.load_script("build_thumbs_index")
fetch_sources = synth.load_script("fetch_sources")


class TestSanitizationAndMetadata(unittest.TestCase):
    def test_sanitize_thumbnail_name_matches_retro_table_jq(self):
        # Every character in retro-games-info/table.jq `def clean` maps to `_`.
        raw = 'Cobalt & Drift* / Quest: `A` "B" <C> ? \\ | Zero (USA)'
        want = "Cobalt _ Drift_ _ Quest_ _A_ _B_ _C_ _ _ _ Zero (USA)"
        self.assertEqual(common.sanitize_thumbnail_name(raw), want)
        self.assertEqual(common.sanitize_thumbnail_name("  Lantern Forge (Europe)  "), "Lantern Forge (Europe)")

    def test_normalize_base_title_strips_region_rev_and_disc(self):
        a = common.normalize_base_title("Harbor Odyssey (USA) (Disc 1) (Rev 1)")
        b = common.normalize_base_title("Harbor Odyssey (USA) (Disc 2)")
        c = common.normalize_base_title("Harbor Odyssey (Europe) (En,Fr,De) [!]")
        self.assertEqual(a, "harborodyssey")
        self.assertEqual(a, b)
        self.assertEqual(a, c)

    def test_lending_stem_3ds_rules(self):
        self.assertEqual(common.lending_stem_3ds("CTR-P-S01E"), "S01")
        self.assertEqual(common.lending_stem_3ds("KTR-P-S01J"), "S01")
        self.assertIsNone(common.lending_stem_3ds("CTR-H-S01E"))
        self.assertIsNone(common.lending_stem_3ds("CTR-P-AT8J"))
        self.assertIsNone(common.lending_stem_3ds(""))

    def test_all_25_retro_platforms_resolve_cleanly(self):
        self.assertEqual(len(common.RETRO_PLATFORM_TABLES), 25)
        self.assertEqual(common.RETRO_PLATFORM_TABLES["nes"], ("nes", "fds"))
        self.assertEqual(common.RETRO_PLATFORM_TABLES["fds"], ("fds",))
        nes_tables, nes_repos = fetch_sources.select_required_tables_and_repos(["nes"], {})
        self.assertEqual(nes_tables, ["fds", "nes"])
        self.assertEqual(sorted(nes_repos), ["fds", "nes"])

        tables, repos = fetch_sources.select_required_tables_and_repos(sorted(common.RETRO_PLATFORM_TABLES), {})
        self.assertGreaterEqual(len(tables), 25)
        for tbl in tables:
            self.assertIn(tbl, repos, msg=f"missing thumbnail repo for {tbl}")
            self.assertEqual(fetch_sources.validate_repo_name(repos[tbl]), repos[tbl])

        # Absent retro tables (such as megacd) are skipped.
        present = set(tables) - {"megacd"}
        filtered_tables, filtered_repos = fetch_sources.select_required_tables_and_repos(
            sorted(common.RETRO_PLATFORM_TABLES), {}, available_tables=present
        )
        self.assertNotIn("megacd", filtered_tables)
        self.assertNotIn("megacd", filtered_repos)

        with self.assertRaises(ValueError):
            fetch_sources.validate_repo_name("../evil")
        with self.assertRaises(ValueError):
            fetch_sources.validate_repo_name("bad/slash")

    def test_fetch_libretro_repo_strips_git_dir_after_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Nintendo_-_Game_Boy"

            def fake_run(cmd: list[str], *, cwd: Path | None = None):
                if "clone" in cmd:
                    (dest / ".git" / "objects" / "pack").mkdir(parents=True, exist_ok=True)
                    (dest / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
                elif "checkout" in cmd:
                    (dest / "Named_Boxarts").mkdir(parents=True, exist_ok=True)
                    (dest / "Named_Boxarts" / "Sample.png").write_bytes(b"png")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with mock.patch.object(fetch_sources, "_run_cmd", side_effect=fake_run):
                fetch_sources.fetch_libretro_repo("Nintendo_-_Game_Boy", dest)
            self.assertFalse((dest / ".git").exists())
            self.assertTrue((dest / "Named_Boxarts" / "Sample.png").is_file())

    def test_safe_git_command_and_table_hash_verifiers(self):
        cmd = fetch_sources.build_safe_git_cmd("clone", "https://example.org/repo.git")
        self.assertIn("core.symlinks=false", cmd)
        self.assertIn("protocol.allow=never", cmd)
        self.assertIn("protocol.https.allow=always", cmd)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_tsv = root / "games.tsv"
            games_tsv.write_text("title\tkind\tname\tproduct\n", encoding="utf-8")
            sha = hashlib.sha256(games_tsv.read_bytes()).hexdigest()
            sha_file = root / "games.sha256"
            sha_file.write_text(f"{sha}  games.tsv\n", encoding="utf-8")
            self.assertEqual(fetch_sources.verify_3ds_games_tsv_hash(sha_file, games_tsv), sha)

            games_tsv.write_text("tampered\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                fetch_sources.verify_3ds_games_tsv_hash(sha_file, games_tsv)

            tables_dir = root / "tables"
            tables_dir.mkdir()
            gba_data = b"crc\tname\n010035a8\tCobalt Drift (USA)\n"
            (tables_dir / "gba.tsv").write_bytes(gba_data)
            gba_sha = hashlib.sha256(gba_data).hexdigest()
            (tables_dir / "index.tsv").write_text(
                f"table\trows\tsha256\tbytes\tpacked\ngba\t1\t{gba_sha}\t{len(gba_data)}\t40\n",
                encoding="utf-8",
            )
            self.assertEqual(fetch_sources.verify_retro_tables_against_index(tables_dir, {"gba"}), 1)
            self.assertEqual(fetch_sources.verified_retro_table_names(tables_dir), {"gba"})

            # Smuggled extra file under tables/ must fail.
            (tables_dir / "rogue.tsv").write_text("x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                fetch_sources.verify_retro_tables_against_index(tables_dir, {"gba"})


class TestEndToEndOfflineBuild(unittest.TestCase):
    def _build_synthetic_workspace(self, root: Path) -> None:
        # 1. Synthetic 3ds-games-info + ghost-land/3dsdb.
        games_tsv = root / "3ds-games-info" / "games.tsv"
        games_tsv.parent.mkdir(parents=True)
        games_tsv.write_text(
            "title\tkind\tname\tproduct\n"
            "00040000FFF00100\tgame\tStarlight Quest\tCTR-P-S01E\n"
            "00040000FFF00101\tgame\tStarlight Quest\tCTR-P-S01P\n"
            "00040000FFF00102\tgame\tStarlight Quest JP\tCTR-P-S01J\n"
            "00040000FFF00200\tgame\tMismatched Serial\tCTR-P-M02E\n"
            "00040000FFF00300\tgame\tLantern Forge\tCTR-P-L03E\n",
            encoding="utf-8",
        )
        dsdb = root / "3dsdb" / "db" / "3ds" / "base"
        synth.write_png(dsdb / "00040000FFF00100" / "icon.png", synth.make_gradient_png(48, 48, seed=11))
        (dsdb / "00040000FFF00100" / "meta.json").write_text(json.dumps({"product_code": "CTR-P-S01E"}), encoding="utf-8")
        # Regional sibling differs; stem dedup picks canonical E icon.
        synth.write_png(dsdb / "00040000FFF00102" / "icon.png", synth.make_gradient_png(48, 48, seed=12))
        (dsdb / "00040000FFF00102" / "meta.json").write_text(json.dumps({"product_code": "CTR-P-S01J"}), encoding="utf-8")
        # Mismatched meta.json stem must be rejected.
        synth.write_png(dsdb / "00040000FFF00200" / "icon.png", synth.make_solid_png(48, 48, (250, 0, 0, 255)))
        (dsdb / "00040000FFF00200" / "meta.json").write_text(json.dumps({"product_code": "CTR-P-ZZ9E"}), encoding="utf-8")
        # Distinct title with own icon.
        synth.write_png(dsdb / "00040000FFF00300" / "icon.png", synth.make_gradient_png(48, 48, seed=13))
        (dsdb / "00040000FFF00300" / "meta.json").write_text(json.dumps({"product_code": "CTR-P-L03E"}), encoding="utf-8")

        # 2. Synthetic retro-games-info systems.tsv + tables.
        retro_root = root / "retro-games-info"
        tables_dir = retro_root / "tables"
        tables_dir.mkdir(parents=True)
        (retro_root / "systems.tsv").write_text(
            "key\tlist\tthumbnails\ttitle\n"
            "gba\tGBA\tNintendo_-_Game_Boy_Advance\tGBA\n"
            "psx\tPSX\tSony_-_PlayStation\tPSX\n"
            "nds\tNDS\tNintendo_-_Nintendo_DS\tNDS\n"
            "dsi\tDSi\tNintendo_-_Nintendo_DSi\tDSi\n"
            "fbneo\tFBNeo\tFBNeo_-_Arcade_Games\tFBNeo\n"
            "mame2003\tMAME\tMAME\tMAME\n"
            "nes\tNES\tNintendo_-_Nintendo_Entertainment_System\tNES\n"
            "fds\tFDS\tNintendo_-_Family_Computer_Disk_System\tFDS\n",
            encoding="utf-8",
        )
        (tables_dir / "gba.tsv").write_text(
            "code\tcrc\tsize\tname\tregion\n"
            "CBDE\t010035a8\t4096\tCobalt & Drift: Zero? (USA)\tUSA\n"
            "CBDP\t010035a9\t4096\tCobalt & Drift: Zero? (Europe)\tEurope\n"
            "PBRE\t010035aa\t4096\tPebble Rally (USA)\tUSA\n"
            "PVCE\t010035ab\t4096\tPrism Vector (USA)\tUSA\n",
            encoding="utf-8",
        )
        (tables_dir / "psx.tsv").write_text(
            "serial\tdisc\tname\tregion\n"
            "SLUS-90001\t1\tHarbor Odyssey (USA) (Disc 1)\tUSA\n"
            "SLUS-90001-d2\t2\tHarbor Odyssey (USA) (Disc 2)\tUSA\n"
            "SLES-90001\t\tHarbor Odyssey (Europe)\tEurope\n",
            encoding="utf-8",
        )
        (tables_dir / "nds.tsv").write_text(
            "code\tcrc\tsize\tname\tregion\n"
            "SKYE\ta1b2c3d4\t8192\tSkyward Loom (USA)\tUSA\n",
            encoding="utf-8",
        )
        (tables_dir / "dsi.tsv").write_text(
            "code\tcrc\tsize\tname\tregion\n"
            "KPZE\tb2c3d4e5\t2048\tKite Puzzle (USA)\tUSA\n",
            encoding="utf-8",
        )
        (tables_dir / "fbneo.tsv").write_text(
            "romset\tname\tyear\tpublisher\tkinds\n"
            "astrop\tAstro Pulse (World)\t1991\tHarbor Soft\tbts\n",
            encoding="utf-8",
        )
        (tables_dir / "nes.tsv").write_text(
            "crc\tname\tregion\n"
            "11223344\tCopper Castle (USA)\tUSA\n",
            encoding="utf-8",
        )
        (tables_dir / "fds.tsv").write_text(
            "crc\tname\tregion\n"
            "55667788\tAmber Disk Saga (Japan)\tJapan\n",
            encoding="utf-8",
        )

        # 3. Synthetic libretro repos testing folder priority and sanitization.
        lr = root / "libretro-thumbnails"
        gba_repo = lr / "Nintendo_-_Game_Boy_Advance"
        synth.write_png(
            gba_repo / "Named_Boxarts" / "Cobalt _ Drift_ Zero_ (USA).png",
            synth.make_cover_png(120, 120, accent=(220, 60, 40)),
        )
        synth.write_png(
            gba_repo / "Named_Titles" / "Pebble Rally (USA).png",
            synth.make_cover_png(120, 260, accent=(50, 200, 90)),
        )
        synth.write_png(
            gba_repo / "Named_Snaps" / "Prism Vector (USA).png",
            synth.make_cover_png(260, 120, accent=(90, 90, 230)),
        )
        synth.write_png(
            lr / "Sony_-_PlayStation" / "Named_Boxarts" / "Harbor Odyssey (USA) (Disc 1).png",
            synth.make_cover_png(128, 128, accent=(180, 110, 40)),
        )
        synth.write_png(
            lr / "Nintendo_-_Nintendo_DS" / "Named_Boxarts" / "Skyward Loom (USA).png",
            synth.make_cover_png(120, 110, accent=(40, 160, 220)),
        )
        synth.write_png(
            lr / "Nintendo_-_Nintendo_DSi" / "Named_Titles" / "Kite Puzzle (USA).png",
            synth.make_cover_png(96, 96, accent=(220, 180, 40)),
        )
        synth.write_png(
            lr / "FBNeo_-_Arcade_Games" / "Named_Boxarts" / "Astro Pulse (World).png",
            synth.make_cover_png(100, 140, accent=(200, 40, 180)),
        )
        synth.write_png(
            lr / "Nintendo_-_Nintendo_Entertainment_System" / "Named_Boxarts" / "Copper Castle (USA).png",
            synth.make_cover_png(110, 150, accent=(220, 120, 30)),
        )
        synth.write_png(
            lr / "Nintendo_-_Family_Computer_Disk_System" / "Named_Boxarts" / "Amber Disk Saga (Japan).png",
            synth.make_cover_png(120, 120, accent=(180, 190, 40)),
        )

        # 4. Synthetic discovery.hub.tsv.gz spotlight manifest.
        hub_text = (
            "platform\tkey\tname\n"
            "3ds\t00040000FFF00100\tStarlight Quest\n"
            "gba\t010035a8\tCobalt & Drift: Zero? (USA)\n"
            "nds\ta1b2c3d4\tSkyward Loom (USA)\n"
            "fbneo\tastrop\tAstro Pulse (World)\n"
        )
        (root / "discovery.hub.tsv.gz").write_bytes(gzip.compress(hub_text.encode("utf-8"), compresslevel=9, mtime=0))

    def test_build_all_3ds_retro_hub_dedup_and_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_synthetic_workspace(root)
            out1 = root / "out1"
            out2 = root / "out2"
            kwargs = {
                "games_tsv": root / "3ds-games-info" / "games.tsv",
                "dsdb_dir": root / "3dsdb",
                "retro_tables_dir": root / "retro-games-info" / "tables",
                "systems_tsv": root / "retro-games-info" / "systems.tsv",
                "libretro_dir": root / "libretro-thumbnails",
                "hub_tsv": root / "discovery.hub.tsv.gz",
                "platforms": ["3ds", "gba", "psx", "ds", "arcade", "nes", "fds", "hub"],
                "updated_at": 1700000000,
            }
            res1 = build_all.build_all_packs(out_dir=out1, **kwargs)
            res2 = build_all.build_all_packs(out_dir=out2, **kwargs)

            self.assertEqual(sorted(res1), ["3ds", "arcade", "ds", "fds", "gba", "hub", "nes", "psx"])
            # 3DS: 4 entries, 2 deduped blobs; mismatched M02 excluded.
            self.assertEqual((res1["3ds"].width, res1["3ds"].height), (48, 48))
            self.assertEqual((res1["3ds"].entry_count, res1["3ds"].blob_count), (4, 2))
            self.assertIsNone(build_kgi1.lookup_kgi1((out1 / "packs" / "3ds.kgi1").read_bytes(), "00040000FFF00200"))

            # GBA: 4 rows deduplicate to 3 blobs at 32x32.
            self.assertEqual((res1["gba"].width, res1["gba"].height), (32, 32))
            self.assertEqual((res1["gba"].entry_count, res1["gba"].blob_count), (4, 3))

            # PSX: multi-disc and Europe copies share 1 blob.
            self.assertEqual((res1["psx"].entry_count, res1["psx"].blob_count), (3, 1))

            # DS merges nds + dsi; arcade builds fbneo.
            self.assertEqual((res1["ds"].entry_count, res1["ds"].blob_count), (2, 2))
            self.assertEqual((res1["arcade"].entry_count, res1["arcade"].blob_count), (1, 1))

            # NES merges nes + fds; secondary fds pack holds fds.
            self.assertEqual((res1["nes"].entry_count, res1["nes"].blob_count), (2, 2))
            self.assertEqual((res1["fds"].entry_count, res1["fds"].blob_count), (1, 1))
            nes_bytes = (out1 / "packs" / "nes.kgi1").read_bytes()
            self.assertIsNotNone(build_kgi1.lookup_kgi1(nes_bytes, "11223344"))
            self.assertIsNotNone(build_kgi1.lookup_kgi1(nes_bytes, "55667788"))
            self.assertIsNotNone(build_kgi1.lookup_kgi1((out1 / "packs" / "fds.kgi1").read_bytes(), "55667788"))

            # Hub packs all 4 cross-platform spotlight keys at 48x48.
            self.assertEqual((res1["hub"].width, res1["hub"].height), (48, 48))
            self.assertEqual(res1["hub"].entry_count, 4)
            hub_bytes = (out1 / "packs" / "hub.kgi1").read_bytes()
            for hub_key in ("3DS:00040000FFF00100", "GBA:010035A8", "DS:A1B2C3D4", "ARCADE:ASTROP"):
                self.assertIsNotNone(build_kgi1.lookup_kgi1(hub_bytes, hub_key), msg=f"missing hub key {hub_key}")

            # Determinism: every pack and thumbs.index.tsv must be byte-identical across runs.
            self.assertEqual(
                (out1 / "thumbs.index.tsv").read_bytes(),
                (out2 / "thumbs.index.tsv").read_bytes(),
            )
            for plat in res1:
                self.assertEqual(
                    (out1 / "packs" / f"{plat}.kgi1").read_bytes(),
                    (out2 / "packs" / f"{plat}.kgi1").read_bytes(),
                )
            self.assertEqual(res1["3ds"].sha256, res2["3ds"].sha256)

    def test_hub_kgi1_packs_from_kgb_hub_v1_wire_format(self):
        def g_row(idx: int, plat: str, key: str, name: str) -> str:
            h = f"{common.key_hash_u64(key):016x}"
            return f"G\t{idx}\t{plat}\t{key}\t{name}\t1995\tHarbor Soft\taction\t\t\t\t4\t100\t{h}"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_synthetic_workspace(root)
            hub_v1 = "\n".join(
                (
                    "kgb-hub\t1",
                    "S\tessentials\tspotlight\tEssentials\tTop picks\t\t0\t5",
                    g_row(0, "3ds", "00040000FFF00100", "Starlight Quest"),
                    g_row(1, "gba", "010035a8", "Cobalt & Drift: Zero?"),
                    g_row(2, "nds", "a1b2c3d4", "Skyward Loom"),
                    g_row(3, "fbneo", "astrop", "Astro Pulse"),
                    g_row(4, "fds", "55667788", "Amber Disk Saga"),
                    "R\tessentials\t1\t0\tStandout adventure.",
                    "R\tessentials\t2\t4\tClassic disk quest.",
                )
            ) + "\n"
            hub_gz = root / "discovery.hub.tsv.gz"
            hub_gz.write_bytes(gzip.compress(hub_v1.encode("utf-8"), compresslevel=9, mtime=0))

            out = root / "out_v1"
            res = build_all.build_all_packs(
                out_dir=out,
                games_tsv=root / "3ds-games-info" / "games.tsv",
                dsdb_dir=root / "3dsdb",
                retro_tables_dir=root / "retro-games-info" / "tables",
                systems_tsv=root / "retro-games-info" / "systems.tsv",
                libretro_dir=root / "libretro-thumbnails",
                hub_tsv=hub_gz,
                platforms=["3ds", "gba", "ds", "arcade", "fds", "hub"],
                updated_at=1700000000,
            )
            self.assertEqual(res["hub"].entry_count, 5)
            hub_bytes = (out / "packs" / "hub.kgi1").read_bytes()
            for hub_key in ("3DS:00040000FFF00100", "GBA:010035A8", "DS:A1B2C3D4", "ARCADE:ASTROP", "FDS:55667788"):
                self.assertIsNotNone(build_kgi1.lookup_kgi1(hub_bytes, hub_key), msg=f"missing {hub_key}")

            # Malformed kgb-hub v1 manifests must be rejected.
            bad_cases = (
                ("bad version", "kgb-hub\t2\n"),
                ("bad S cols", "kgb-hub\t1\nS\tslug\tonly_three\n"),
                ("bad G cols", "kgb-hub\t1\nG\t0\t3ds\t00040000FFF00100\n"),
                ("bad G idx", "kgb-hub\t1\n" + g_row(1, "3ds", "00040000FFF00100", "X") + "\n"),
                ("bad icon_hash", "kgb-hub\t1\nG\t0\t3ds\t00040000FFF00100\tX\t\t\t\t\t\t\t0\t0\t0000000000000000\n"),
                ("dangling R ref", "kgb-hub\t1\nS\ts1\tk\tt\ts\t\t0\t1\nR\ts1\t1\t0\tb\n"),
                ("unknown record", "kgb-hub\t1\nX\t1\t2\n"),
            )
            for label, payload in bad_cases:
                bad_p = root / "bad_hub.tsv"
                bad_p.write_text(payload, encoding="utf-8")
                with self.subTest(case=label), self.assertRaises(ValueError):
                    build_all.parse_hub_manifest_rows(bad_p)


if __name__ == "__main__":
    unittest.main()
