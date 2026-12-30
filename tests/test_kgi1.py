#!/usr/bin/env python3
"""Unit tests for KGI1 binary packing, quantization, framing, verification, and determinism."""

import struct
import tempfile
import unittest
import zlib
from pathlib import Path

if __package__:
    from . import synth
else:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import synth  # type: ignore[no-redef]

common = synth.load_script("common")
png_codec = synth.load_script("png_codec")
build_kgi1 = synth.load_script("build_kgi1")


class TestKgi1FormatAndPipeline(unittest.TestCase):
    def test_rgb565_exact_round_trip_all_values(self):
        for val in range(65_536):
            r, g, b = png_codec.rgb565_to_rgb888(val)
            self.assertEqual(png_codec.rgb888_to_rgb565(r, g, b), val)

    def test_key_hash_wire_contract_vectors(self):
        vectors = (
            ("00040000FFF00100", 0x81BF9A5EFF304AD3, bytes.fromhex("d34a30ff5e9abf81")),
            ("010035a8", 0xFC5729FCEE386CCF, bytes.fromhex("cf6c38eefc2957fc")),
            (" 010035A8 ", 0xFC5729FCEE386CCF, bytes.fromhex("cf6c38eefc2957fc")),
            ("3ds:00040000FFF00100", 0xBB0A6A4261822B0E, bytes.fromhex("0e2b8261426a0abb")),
        )
        for raw, expected_u64, expected_le in vectors:
            got = common.key_hash_u64(raw)
            self.assertEqual(got, expected_u64)
            self.assertEqual(struct.pack("<Q", got), expected_le)

    def test_codec1_opaque_median_cut_and_round_trip(self):
        for side in (32, 48):
            png = synth.make_gradient_png(side, side, seed=side)
            blob = build_kgi1.encode_image_to_blob(png, side, side, codec=common.CODEC_PAL8_RGB565_ZLIB)
            self.assertLessEqual(len(blob), common.MAX_BLOB_BYTES)
            raw = common.verify_zlib_stream(blob, max_raw=4_096)
            pal_len = raw[0] + 1
            self.assertLessEqual(pal_len, 128)
            self.assertEqual(len(raw), 1 + 2 * pal_len + side * side)

            packed = build_kgi1.build_kgi1_bytes({"00040000FFF00100": blob}, width=side, height=side, codec=1)
            info = build_kgi1.verify_kgi1_bytes(packed)
            self.assertEqual((info.width, info.height, info.codec_name), (side, side, "pal8_rgb565_zlib"))
            self.assertEqual((info.entry_count, info.blob_count), (1, 1))

            rgba = build_kgi1.lookup_kgi1(packed, "00040000fff00100")
            self.assertIsNotNone(rgba)
            assert rgba is not None
            self.assertEqual(len(rgba), side * side * 4)
            # Every pixel in codec 1 must be fully opaque.
            self.assertTrue(all(rgba[i] == 255 for i in range(3, len(rgba), 4)))
            self.assertIsNone(build_kgi1.lookup_kgi1(packed, "00040000FFF99999"))

    def test_codec2_alpha_index_zero_transparency(self):
        png = synth.make_gradient_png(48, 48, seed=7, alpha_corners=True)
        blob = build_kgi1.encode_image_to_blob(png, 48, 48, codec=common.CODEC_PAL8A1_RGB565_ZLIB)
        raw = common.verify_zlib_stream(blob, max_raw=4_096)
        pal_len = raw[0] + 1
        self.assertLessEqual(pal_len, 128)
        pal0 = struct.unpack_from("<H", raw, 1)[0]
        self.assertEqual(pal0, 0)

        packed = build_kgi1.build_kgi1_bytes({"HERO_01": blob}, width=48, height=48, codec=2)
        info = build_kgi1.verify_kgi1_bytes(packed)
        self.assertEqual(info.codec_name, "pal8a1_rgb565_zlib")

        rgba = build_kgi1.lookup_kgi1(packed, "hero_01")
        assert rgba is not None
        # Corner decodes transparent; center pixel decodes opaque.
        self.assertEqual(tuple(rgba[0:4]), (0, 0, 0, 0))
        center = (24 * 48 + 24) * 4
        self.assertEqual(rgba[center + 3], 255)

    def test_codec0_png_pack_and_verify(self):
        png = synth.make_cover_png(32, 32, accent=(220, 90, 40), bg=(30, 60, 140))
        blob = build_kgi1.encode_image_to_blob(png, 32, 32, codec=common.CODEC_PNG)
        packed = build_kgi1.build_kgi1_bytes({"A1B2C3D4": blob}, width=32, height=32, codec=0)
        info = build_kgi1.verify_kgi1_bytes(packed)
        self.assertEqual(info.codec_name, "png")
        rgba = build_kgi1.lookup_kgi1(packed, "a1b2c3d4")
        assert rgba is not None
        self.assertEqual(len(rgba), 32 * 32 * 4)

    def test_aspect_framing_smart_crop_vs_dark_mat(self):
        # Moderate portrait uses center-crop with no mat.
        mod_png = synth.make_cover_png(120, 150, accent=(230, 40, 40), bg=(40, 180, 70))
        rgba_crop = build_kgi1.prepare_thumbnail_rgba(mod_png, 32, 32, codec=1)
        self.assertNotEqual(tuple(rgba_crop[0:4]), common.DARK_MAT_RGBA)

        # Extreme portrait uses clean dark-mat fit on sides.
        tall_png = synth.make_cover_png(120, 320, accent=(230, 40, 40), bg=(40, 180, 70))
        rgba_tall = build_kgi1.prepare_thumbnail_rgba(tall_png, 32, 32, codec=1)
        self.assertEqual(tuple(rgba_tall[0:4]), common.DARK_MAT_RGBA)
        mid_pix = (16 * 32 + 16) * 4
        self.assertNotEqual(tuple(rgba_tall[mid_pix : mid_pix + 4]), common.DARK_MAT_RGBA)

        # Extreme landscape uses transparent mat for codec 2.
        wide_png = synth.make_cover_png(320, 120, accent=(230, 40, 40), bg=(40, 180, 70))
        rgba_wide = build_kgi1.prepare_thumbnail_rgba(wide_png, 32, 32, codec=2)
        self.assertEqual(tuple(rgba_wide[0:4]), (0, 0, 0, 0))
        self.assertEqual(rgba_wide[mid_pix + 3], 255)

    def test_blob_deduplication_across_aliases_and_determinism(self):
        art_a = synth.make_gradient_png(48, 48, seed=1)
        art_b = synth.make_gradient_png(48, 48, seed=2)
        with tempfile.TemporaryDirectory() as tmp:
            p_a = synth.write_png(Path(tmp) / "a.png", art_a)
            p_b = synth.write_png(Path(tmp) / "b.png", art_b)
            p_a_dup = synth.write_png(Path(tmp) / "a_dup.png", art_a)
            out1 = Path(tmp) / "run1.kgi1"
            out2 = Path(tmp) / "run2.kgi1"

            sources = {
                "00040000FFF00100": p_a,
                "00040000FFF00101": p_a,
                "00040000FFF00102": p_a_dup,
                "00040000FFF00200": p_b,
            }
            info1 = build_kgi1.compile_kgi1_from_sources(sources, out1, width=48, height=48, codec=1)
            info2 = build_kgi1.compile_kgi1_from_sources(dict(reversed(list(sources.items()))), out2, width=48, height=48, codec=1)

            self.assertEqual(info1.entry_count, 4)
            self.assertEqual(info1.blob_count, 2)
            # Byte-identical output regardless of input dictionary order.
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            self.assertEqual(info1.sha256, info2.sha256)

            # Confirm regional alias entries share exact absolute blob_off.
            raw = out1.read_bytes()
            offsets = {}
            for i in range(4):
                kh, blob_off, blob_len = struct.unpack_from("<QII", raw, 24 + i * 16)
                offsets[kh] = (blob_off, blob_len)
            self.assertEqual(offsets[common.key_hash_u64("00040000FFF00100")], offsets[common.key_hash_u64("00040000FFF00101")])
            self.assertEqual(offsets[common.key_hash_u64("00040000FFF00100")], offsets[common.key_hash_u64("00040000FFF00102")])

    def test_verify_rejects_corrupt_headers_unsorted_index_and_bad_blobs(self):
        b1 = build_kgi1.encode_image_to_blob(synth.make_solid_png(32, 32, (200, 40, 40, 255)), 32, 32, codec=1)
        b2 = build_kgi1.encode_image_to_blob(synth.make_solid_png(32, 32, (40, 200, 40, 255)), 32, 32, codec=1)
        good = build_kgi1.build_kgi1_bytes({"KEY_ALPHA": b1, "KEY_BETA": b2}, width=32, height=32, codec=1)
        build_kgi1.verify_kgi1_bytes(good)

        # 1. Corrupt header CRC32.
        bad_crc = bytearray(good)
        bad_crc[20] ^= 0x01
        with self.assertRaisesRegex(ValueError, "CRC32"):
            build_kgi1.verify_kgi1_bytes(bytes(bad_crc))

        # 2. Bad magic (with recomputed CRC).
        bad_magic = bytearray(good)
        bad_magic[0:4] = b"NOPE"
        bad_magic[20:24] = struct.pack("<I", zlib.crc32(bad_magic[0:20]) & 0xFFFF_FFFF)
        with self.assertRaisesRegex(ValueError, "magic"):
            build_kgi1.verify_kgi1_bytes(bytes(bad_magic))

        # 3. Unsorted index (swap entry 0 and entry 1).
        unsorted = bytearray(good)
        e0 = bytes(unsorted[24:40])
        e1 = bytes(unsorted[40:56])
        unsorted[24:40] = e1
        unsorted[40:56] = e0
        with self.assertRaisesRegex(ValueError, "ascending"):
            build_kgi1.verify_kgi1_bytes(bytes(unsorted))

        # 4. Duplicate key_hash in index.
        dup = bytearray(good)
        dup[40:48] = dup[24:32]
        with self.assertRaisesRegex(ValueError, "ascending"):
            build_kgi1.verify_kgi1_bytes(bytes(dup))

        # 5. Trailing garbage bytes.
        with self.assertRaisesRegex(ValueError, "trailing"):
            build_kgi1.verify_kgi1_bytes(good + b"\x00")

        # 6. Out-of-bounds blob_off.
        bad_off = bytearray(good)
        kh0, _, blen0 = struct.unpack_from("<QII", bad_off, 24)
        struct.pack_into("<QII", bad_off, 24, kh0, 12, blen0)
        with self.assertRaisesRegex(ValueError, "blob_off"):
            build_kgi1.verify_kgi1_bytes(bytes(bad_off))

        # 7. Corrupt zlib Adler-32 trailer.
        bad_zlib = bytearray(good)
        bad_zlib[-1] ^= 0xFF
        with self.assertRaisesRegex(ValueError, "zlib|Adler"):
            build_kgi1.verify_kgi1_bytes(bytes(bad_zlib))

        # 8. Out-of-range palette index inside valid zlib blob.
        bad_raw = bytes([0]) + struct.pack("<H", 0xFFFF) + bytes([1] * (32 * 32))
        bad_blob = common.compress_zlib(bad_raw)
        bad_pal_pack = build_kgi1.build_kgi1_bytes({"BAD_IDX": bad_blob}, width=32, height=32, codec=1)
        with self.assertRaisesRegex(ValueError, "palette length"):
            build_kgi1.verify_kgi1_bytes(bad_pal_pack)

        # 9. Symlinked file rejected by verify_kgi1.
        with tempfile.TemporaryDirectory() as tmp:
            real_p = Path(tmp) / "real.kgi1"
            link_p = Path(tmp) / "link.kgi1"
            real_p.write_bytes(good)
            link_p.symlink_to(real_p)
            with self.assertRaisesRegex(ValueError, "symlink"):
                build_kgi1.verify_kgi1(link_p)

        # 10. Empty zlib stream rejected cleanly for palette codecs.
        empty_z = common.compress_zlib(b"")
        empty_pack = build_kgi1.build_kgi1_bytes({"EMPTY": empty_z}, width=32, height=32, codec=1)
        with self.assertRaisesRegex(ValueError, "pal_len_m1"):
            build_kgi1.verify_kgi1_bytes(empty_pack)

    def test_png_rejects_idat_zlib_bomb_invalid_depth_and_duplicate_ihdr(self):
        def chunk(kind: bytes, payload: bytes) -> bytes:
            crc = zlib.crc32(kind + payload) & 0xFFFF_FFFF
            return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

        def make_raw_png(w: int, h: int, depth: int, ctype: int, idat_payload: bytes, extra: list[bytes] | None = None) -> bytes:
            ihdr = struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, 0)
            parts = [png_codec.PNG_SIG, chunk(b"IHDR", ihdr), *(extra or []), chunk(b"IDAT", idat_payload), chunk(b"IEND", b"")]
            return b"".join(parts)

        # 1. Reject PNG IDAT zlib bomb.
        bomb_idat = zlib.compress(b"\x00" * (2 * 1024 * 1024), 9)
        bomb_png = make_raw_png(32, 32, 8, 6, bomb_idat)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            png_codec.decode_png_rgba(bomb_png)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            png_codec.verify_png_bytes(bomb_png, 32, 32)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            common.verify_zlib_stream(bomb_idat, max_packed=16_384, max_raw=4_096)

        # 2. Invalid RFC 2083 (ctype, depth) combos including (3, 16).
        plte = chunk(b"PLTE", b"\x00\x00\x00\xff\xff\xff")
        for ctype, depth in ((3, 16), (2, 1), (2, 4), (4, 4), (6, 2)):
            scan = zlib.compress(b"\x00" * (4 * (1 + 8)), 9)
            bad_png = make_raw_png(4, 4, depth, ctype, scan, extra=[plte] if ctype == 3 else [])
            with self.subTest(ctype=ctype, depth=depth):
                with self.assertRaisesRegex(ValueError, "unsupported PNG"):
                    png_codec.decode_png_rgba(bad_png)
                with self.assertRaisesRegex(ValueError, "unsupported PNG"):
                    png_codec.verify_png_bytes(bad_png, 4, 4)

        # 3. Duplicate IHDR chunk rejected by both verifier and decoder.
        ihdr_4x4 = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
        good_scan = zlib.compress(b"\x00" * (4 * (1 + 16)), 9)
        dup_ihdr_png = make_raw_png(4, 4, 8, 6, good_scan, extra=[chunk(b"IHDR", ihdr_4x4)])
        with self.assertRaisesRegex(ValueError, "duplicate PNG IHDR"):
            png_codec.verify_png_bytes(dup_ihdr_png, 4, 4)
        with self.assertRaisesRegex(ValueError, "duplicate PNG IHDR"):
            png_codec.decode_png_rgba(dup_ihdr_png)

        # 4. Trailing bytes after IDAT zlib stream rejected.
        trailing_png = make_raw_png(4, 4, 8, 6, good_scan + b"junk")
        with self.assertRaisesRegex(ValueError, "framing|trailing"):
            png_codec.decode_png_rgba(trailing_png)
        with self.assertRaisesRegex(ValueError, "framing|trailing"):
            png_codec.verify_png_bytes(trailing_png, 4, 4)

    def test_compile_kgi1_skip_corrupt_skips_bad_upstream_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_path = root / "good.png"
            bad_path = root / "corrupt.png"
            good_path.write_bytes(synth.make_gradient_png(48, 48, seed=7))
            bad_path.write_bytes(b"not a valid png file")
            out_path = root / "out.kgi1"

            with self.assertRaises((OSError, ValueError)):
                build_kgi1.compile_kgi1_from_sources({"GOOD": good_path, "BAD": bad_path}, out_path, width=48, height=48)

            info = build_kgi1.compile_kgi1_from_sources(
                {"GOOD": good_path, "BAD1": bad_path, "BAD2": bad_path},
                out_path,
                width=48,
                height=48,
                skip_corrupt=True,
            )
            self.assertEqual(info.entry_count, 1)
            self.assertEqual(info.blob_count, 1)
            with self.assertRaisesRegex(ValueError, "all .* failed to decode"):
                build_kgi1.compile_kgi1_from_sources({"ONLYBAD": bad_path}, out_path, width=48, height=48, skip_corrupt=True)


if __name__ == "__main__":
    unittest.main()
