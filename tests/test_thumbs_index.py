#!/usr/bin/env python3
"""Unit tests for thumbs.index.tsv generation, timestamp reuse, and strict validation."""

import os
import subprocess
import sys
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
build_kgi1 = synth.load_script("build_kgi1")
build_thumbs_index = synth.load_script("build_thumbs_index")


class TestThumbsIndex(unittest.TestCase):
    def _make_sample_packs(self, out_dir: Path) -> None:
        packs = out_dir / "packs"
        packs.mkdir(parents=True, exist_ok=True)
        b_3ds = build_kgi1.encode_image_to_blob(synth.make_gradient_png(48, 48, seed=1), 48, 48, codec=1)
        b_gba = build_kgi1.encode_image_to_blob(synth.make_gradient_png(32, 32, seed=2, alpha_corners=True), 32, 32, codec=2)
        b_nes = build_kgi1.encode_image_to_blob(synth.make_solid_png(32, 32, (90, 140, 210, 255)), 32, 32, codec=0)
        (packs / "3ds.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"00040000FFF00100": b_3ds}, width=48, height=48, codec=1))
        (packs / "gba.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"010035A8": b_gba}, width=32, height=32, codec=2))
        (packs / "nes.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"DEADBEEF": b_nes}, width=32, height=32, codec=0))

    def test_build_verify_and_prev_index_timestamp_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_sample_packs(root)
            idx1 = root / "thumbs.index.tsv"
            rows1 = build_thumbs_index.build_thumbs_index(root / "packs", idx1, updated_at=1700000000)
            self.assertEqual([r.platform for r in rows1], ["3ds", "gba", "nes"])
            self.assertEqual([r.codec for r in rows1], ["pal8_rgb565_zlib", "pal8a1_rgb565_zlib", "png"])
            self.assertEqual(idx1.read_text(encoding="utf-8").splitlines()[0], common.THUMBS_INDEX_HEADER)

            verified = build_thumbs_index.validate_thumbs_index(idx1, root_dir=root, verify_packs=True)
            self.assertEqual(verified, rows1)

            # Mutate gba.kgi1 only; unchanged packs reuse previous timestamps.
            b_gba_new = build_kgi1.encode_image_to_blob(synth.make_gradient_png(32, 32, seed=99, alpha_corners=True), 32, 32, codec=2)
            (root / "packs" / "gba.kgi1").write_bytes(
                build_kgi1.build_kgi1_bytes({"010035A8": b_gba_new}, width=32, height=32, codec=2)
            )
            idx2 = root / "thumbs2.index.tsv"
            rows2 = build_thumbs_index.build_thumbs_index(root / "packs", idx2, updated_at=1700009999, prev_index=idx1)
            ts_by_plat = {r.platform: r.updated_at for r in rows2}
            self.assertEqual(ts_by_plat, {"3ds": 1700000000, "gba": 1700009999, "nes": 1700000000})

    def test_validate_rejects_tampering_smuggled_files_and_bad_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_sample_packs(root)
            idx = root / "thumbs.index.tsv"
            build_thumbs_index.build_thumbs_index(root / "packs", idx, updated_at=1700000000)
            valid_text = idx.read_text(encoding="utf-8")

            # 1. Smuggled extra file in packs/.
            rogue = root / "packs" / "smuggled.kgi1"
            rogue.write_bytes(b"rogue")
            with self.assertRaisesRegex(ValueError, "mismatch"):
                build_thumbs_index.validate_thumbs_index(idx, root_dir=root, verify_packs=True)
            rogue.unlink()

            # 2. Tampered pack bytes (SHA-256 & CRC mismatch).
            orig_3ds = (root / "packs" / "3ds.kgi1").read_bytes()
            tampered = bytearray(orig_3ds)
            tampered[20] ^= 0xFF
            (root / "packs" / "3ds.kgi1").write_bytes(bytes(tampered))
            with self.assertRaises(ValueError):
                build_thumbs_index.validate_thumbs_index(idx, root_dir=root, verify_packs=True)
            (root / "packs" / "3ds.kgi1").write_bytes(orig_3ds)

            # 3. Symlinked pack rejected.
            target = root / "outside.kgi1"
            target.write_bytes(orig_3ds)
            (root / "packs" / "3ds.kgi1").unlink()
            (root / "packs" / "3ds.kgi1").symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symlink"):
                build_thumbs_index.validate_thumbs_index(idx, root_dir=root, verify_packs=True)
            (root / "packs" / "3ds.kgi1").unlink()
            (root / "packs" / "3ds.kgi1").write_bytes(orig_3ds)

            # 4. Schema-level rejections.
            lines = valid_text.splitlines()
            bad_texts = (
                ("empty", ""),
                ("header only", lines[0] + "\n"),
                ("crlf", valid_text.replace("\n", "\r\n")),
                ("unsorted platforms", "\n".join([lines[0], lines[2], lines[1], lines[3]]) + "\n"),
                ("duplicate platform", "\n".join([lines[0], lines[1], lines[1]]) + "\n"),
                ("bad codec", valid_text.replace("pal8_rgb565_zlib", "raw8z")),
                ("bad path traversal", valid_text.replace("packs/3ds.kgi1", "../3ds.kgi1")),
                ("zero updated_at", valid_text.replace("\t1700000000\t", "\t0\t")),
            )
            for label, payload in bad_texts:
                with self.subTest(case=label), self.assertRaises(ValueError):
                    build_thumbs_index.parse_thumbs_index_bytes(payload.encode("utf-8"))

    def test_cli_entrypoints_work_under_python_isolated_mode(self):
        root_repo = synth.ROOT
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            packs = work / "packs"
            packs.mkdir()
            img_p = synth.write_png(work / "icon.png", synth.make_gradient_png(48, 48, seed=5))
            manifest = work / "manifest.tsv"
            manifest.write_text(f"key\tpath\n00040000FFF00100\t{img_p}\n", encoding="utf-8")

            env = {**os.environ, "SOURCE_DATE_EPOCH": "1700000000"}
            for cmd in (
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "build_kgi1.py"), "--manifest", str(manifest), "--out", str(packs / "3ds.kgi1"), "--size", "48"],
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "build_kgi1.py"), "--verify", str(packs / "3ds.kgi1")],
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "build_thumbs_index.py"), "--packs-dir", str(packs), "--out", str(work / "thumbs.index.tsv")],
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "build_thumbs_index.py"), "--verify", str(work / "thumbs.index.tsv"), "--root-dir", str(work)],
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "build_all.py"), "--help"],
                [sys.executable, "-I", "-B", str(root_repo / "scripts" / "fetch_sources.py"), "--help"],
            ):
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, msg=f"{cmd}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
