#!/usr/bin/env python3
"""Repository hygiene, markdown single-line, workflow security, and inline validator tests."""

import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

if __package__:
    from . import synth
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import synth  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
build_kgi1 = synth.load_script("build_kgi1")
build_thumbs_index = synth.load_script("build_thumbs_index")

FORBIDDEN_PATTERNS = (
    ("macOS home path", re.compile(r"/" + "Users" + r"/")),
    ("Linux home path", re.compile(r"/" + "home" + r"/[a-z0-9_.-]+/")),
    ("Windows home path", re.compile(r"C:\\\\" + "Users" + r"\\\\", re.IGNORECASE)),
    ("internal task ID", re.compile(r"\b" + "TASK" + r"-\d+\b", re.IGNORECASE)),
    ("internal decision ID", re.compile(r"\b" + "decision" + r"-\d+\b", re.IGNORECASE)),
    ("internal finding ID", re.compile(r"\b" + "finding" + r"-\d+\b", re.IGNORECASE)),
    ("internal card ID", re.compile(r"\b" + "q-" + r"[a-z0-9]{6}\b")),
    ("private workspace path", re.compile(r"local/\x68\x75\x62\x33\x64")),
    ("private ledger path", re.compile(r"\b\x62\x61\x63\x6b\x6c\x6f\x67/")),
    ("internal design jargon", re.compile(r"\b(?:Way [A-E]|way_[a-e])\b")),
)

BINARY_SUFFIXES = frozenset({".kgi1", ".sig", ".gz", ".png", ".jpg"})
PINNED_ACTION_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$")
LOCAL_WF_RE = re.compile(r"^\./\.github/workflows/[A-Za-z0-9_.-]+\.yml$")
PYTHON_HEREDOC_RE = re.compile(r"\bpython3\b[^\n]*<<(?P<dash>-?)\s*'(?P<tag>[A-Za-z0-9_]+)'\s*$")


def _repo_files(root: Path = ROOT) -> list[Path]:
    res = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, check=False)
    tracked = [root / line for line in res.stdout.splitlines() if line]
    if tracked:
        return [p for p in tracked if p.is_file()]
    ignore = {".git", "__pycache__", ".ruff_cache", ".venv", "out", "sources", "staging"}
    found: list[Path] = []
    for p in sorted(root.rglob("*")):
        if any(part in ignore for part in p.relative_to(root).parts):
            continue
        if p.is_file():
            found.append(p)
    return found


def _extract_run_blocks(yaml_text: str) -> list[tuple[int, str]]:
    """Extract every YAML `run: |` block scalar and single-line `run:` command."""
    lines = yaml_text.splitlines()
    blocks: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*(?:-\s+)?)run:\s*(.*)$", lines[i])
        if not m:
            i += 1
            continue
        start_line = i + 1
        rhs = m.group(2).strip()
        parent_indent = len(lines[i]) - len(lines[i].lstrip(" "))
        if rhs in ("|", "|-", "|+"):
            i += 1
            body: list[str] = []
            content_indent: int | None = None
            while i < len(lines):
                raw = lines[i]
                if raw.strip() == "":
                    body.append("")
                    i += 1
                    continue
                indent = len(raw) - len(raw.lstrip(" "))
                if indent <= parent_indent:
                    break
                if content_indent is None:
                    content_indent = indent
                body.append(raw[min(indent, content_indent) :])
                i += 1
            while body and body[-1] == "":
                body.pop()
            blocks.append((start_line, "\n".join(body) + "\n"))
        else:
            blocks.append((start_line, rhs + "\n"))
            i += 1
    return blocks


def _extract_heredoc(script: str, marker: str) -> str:
    lines = script.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if f"<<'{marker}'" in line:
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"heredoc {marker!r} not found")
    out: list[str] = []
    for line in lines[start:]:
        if line == marker:
            return "\n".join(out) + "\n"
        out.append(line)
    raise AssertionError(f"unterminated heredoc {marker!r}")


def _extract_job_section(yaml_text: str, job_name: str) -> str:
    lines = yaml_text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line == f"  {job_name}:":
            start = idx
            break
    if start is None:
        raise AssertionError(f"job {job_name!r} not found")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            break
        out.append(line)
    return "\n".join(out) + "\n"


class TestRepositoryHygiene(unittest.TestCase):
    def test_license_is_gpl3(self):
        lic = ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        self.assertEqual(lic.stat().st_size, 35_149)

    def test_no_private_paths_names_or_internal_ids(self):
        hits: list[str] = []
        for path in _repo_files():
            if path.name == "LICENSE" or path.suffix in BINARY_SUFFIXES:
                continue
            rel = path.relative_to(ROOT).as_posix()
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                for label, pattern in FORBIDDEN_PATTERNS:
                    if pattern.search(line):
                        hits.append(f"{rel}:{lineno}: {label}")
        self.assertEqual(hits, [], msg="Hygiene violations:\n" + "\n".join(hits))

    def test_markdown_paragraphs_and_lists_are_single_line(self):
        violations: list[str] = []
        for path in _repo_files():
            if path.suffix != ".md":
                continue
            rel = path.relative_to(ROOT).as_posix()
            in_fence = False
            prev_kind = "blank"
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    in_fence = not in_fence
                    prev_kind = "fence"
                    continue
                if in_fence:
                    continue
                if not stripped:
                    prev_kind = "blank"
                    continue
                if stripped.startswith("#"):
                    prev_kind = "heading"
                    continue
                if stripped.startswith("|"):
                    prev_kind = "table"
                    continue
                if re.match(r"^(?:[-*]|\d+\.)\s+", stripped):
                    prev_kind = "list"
                    continue
                if prev_kind in ("prose", "list"):
                    violations.append(f"{rel}:{lineno}: hard-wrapped line after {prev_kind}")
                prev_kind = "prose"
        self.assertEqual(violations, [], msg="Markdown single-line violations:\n" + "\n".join(violations))

    def test_workflows_pin_actions_valid_bash_python_and_isolation(self):
        wf_dir = ROOT / ".github" / "workflows"
        workflows = sorted(wf_dir.glob("*.yml"))
        self.assertEqual([p.name for p in workflows], ["ci.yml", "update.yml"])
        self.assertEqual(list(wf_dir.glob("*.yaml")), [])

        for wf in workflows:
            text = wf.read_text(encoding="utf-8")
            self.assertNotIn("\t", text, msg=f"{wf.name}: tab indentation forbidden")
            self.assertIn("permissions:\n  contents: read", text)

            # Pin every `uses:` to 40-hex SHA or local workflow.
            uses_matches = re.findall(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)", text, flags=re.MULTILINE)
            self.assertTrue(uses_matches)
            for ref in uses_matches:
                if ref.startswith("./"):
                    self.assertRegex(ref, LOCAL_WF_RE)
                    self.assertTrue((ROOT / ref[2:]).is_file())
                else:
                    self.assertRegex(ref, PINNED_ACTION_RE, msg=f"{wf.name}: unpinned action {ref!r}")

            # Every checkout must disable credential persistence.
            checkouts = re.findall(r"uses:\s*actions/checkout@[0-9a-f]{40}[\s\S]*?(?=\n\s*-\s|\n  [a-z]+:|\Z)", text)
            for block in checkouts:
                self.assertIn("persist-credentials: false", block)

            # Validate bash syntax, expression safety, and Python heredocs.
            for lineno, script in _extract_run_blocks(text):
                self.assertNotIn("${{", script, msg=f"{wf.name}:{lineno}: expression interpolation in run")
                self.assertNotIn("python3 -m pip install", script)
                chk = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True, check=False)
                self.assertEqual(chk.returncode, 0, msg=f"{wf.name}:{lineno}: {chk.stderr}")
                for m in PYTHON_HEREDOC_RE.finditer(script):
                    self.assertEqual(m.group("dash"), "")
                    body = _extract_heredoc(script, m.group("tag"))
                    compile(body, f"{wf.name}:{m.group('tag')}", "exec")

        upd = (wf_dir / "update.yml").read_text(encoding="utf-8")
        self.assertIn("cron: '17 4 1 * *'", upd)
        self.assertIn("default: false", upd)
        self.assertIn("cancel-in-progress: false", upd)

        test_job = _extract_job_section(upd, "test")
        build_job = _extract_job_section(upd, "build")
        sign_job = _extract_job_section(upd, "sign")
        pub_job = _extract_job_section(upd, "publish")

        self.assertIn("uses: ./.github/workflows/ci.yml", test_job)
        self.assertIn("contents: read", build_job)
        self.assertIn("scripts/fetch_sources.py", build_job)
        self.assertIn("scripts/build_all.py", build_job)

        # Sign job isolation checks.
        self.assertIn("environment: release", sign_job)
        self.assertIn("sparse-checkout: /thumbs.pub", sign_job)
        self.assertIn("sparse-checkout-cone-mode: false", sign_job)
        self.assertIn("THUMBS_SIGNING_KEY", sign_job)
        self.assertIn("PY_SIGN_VALIDATE", sign_job)
        self.assertNotIn("pip install", sign_job)
        self.assertIn("openssl pkeyutl -verify -pubin -inkey thumbs.pub", sign_job)

        # Publish job isolation checks.
        self.assertIn("contents: write", pub_job)
        self.assertIn("needs: [build, sign]", pub_job)
        self.assertIn("PY_VERIFY_BUNDLE", pub_job)
        self.assertNotIn("pip install", pub_job)
        self.assertIn("GIT_CONFIG_COUNT=1", pub_job)
        self.assertIn("rm -f thumbs.index.tsv thumbs.index.tsv.sig", pub_job)
        self.assertLess(pub_job.index("rm -f thumbs.index.tsv thumbs.index.tsv.sig"), pub_job.index("cp out/thumbs.index.tsv"))
        self.assertEqual(pub_job.count("github.token"), 1)
        self.assertGreater(pub_job.index("github.token"), pub_job.index("PY_VERIFY_BUNDLE"))

    def test_source_files_stay_within_500_lines(self):
        oversized: list[str] = []
        for path in _repo_files():
            if path.suffix not in {".py", ".sh", ".yml", ".md"}:
                continue
            count = len(path.read_text(encoding="utf-8").splitlines())
            if count > 500:
                oversized.append(f"{path.relative_to(ROOT).as_posix()}: {count} lines > 500")
        self.assertEqual(oversized, [], msg="Oversized files:\n" + "\n".join(oversized))

    def test_update_workflow_sign_and_publish_validators_execute_strictly(self):
        upd = (ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8")
        sign_runs = "\n".join(body for _, body in _extract_run_blocks(_extract_job_section(upd, "sign")))
        pub_runs = "\n".join(body for _, body in _extract_run_blocks(_extract_job_section(upd, "publish")))
        sign_py = _extract_heredoc(sign_runs, "PY_SIGN_VALIDATE")
        pub_py = _extract_heredoc(pub_runs, "PY_VERIFY_BUNDLE")

        def make_bundle(base: Path, *, include_sig: bool = False) -> None:
            out = base / "out"
            packs = out / "packs"
            packs.mkdir(parents=True)
            b1 = build_kgi1.encode_image_to_blob(synth.make_gradient_png(48, 48, seed=1), 48, 48, codec=1)
            b2 = build_kgi1.encode_image_to_blob(synth.make_gradient_png(32, 32, seed=2, alpha_corners=True), 32, 32, codec=2)
            b0 = build_kgi1.encode_image_to_blob(synth.make_solid_png(32, 32, (80, 120, 200, 255)), 32, 32, codec=0)
            (packs / "3ds.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"00040000FFF00100": b1}, width=48, height=48, codec=1))
            (packs / "gba.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"010035A8": b2}, width=32, height=32, codec=2))
            (packs / "nes.kgi1").write_bytes(build_kgi1.build_kgi1_bytes({"DEADBEEF": b0}, width=32, height=32, codec=0))
            build_thumbs_index.build_thumbs_index(packs, out / "thumbs.index.tsv", updated_at=1700000000)
            if include_sig:
                (out / "thumbs.index.tsv.sig").write_bytes(b"\x22" * 64)

        def run_py(code: str, cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=str(cwd), capture_output=True, text=True, check=False)

        # Valid bundle passes both sign and publish validators.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            make_bundle(work, include_sig=False)
            ok_sign = run_py(sign_py, work)
            self.assertEqual(ok_sign.returncode, 0, msg=ok_sign.stderr)
            (work / "out" / "thumbs.index.tsv.sig").write_bytes(b"\x22" * 64)
            ok_pub = run_py(pub_py, work)
            self.assertEqual(ok_pub.returncode, 0, msg=ok_pub.stderr)

        # Adversarial mutations must fail PY_SIGN_VALIDATE.
        def mut_bad_crc(w: Path) -> None:
            p = w / "out" / "packs" / "3ds.kgi1"
            d = bytearray(p.read_bytes())
            d[20] ^= 0x01
            p.write_bytes(bytes(d))

        def mut_bad_codec_index(w: Path) -> None:
            idx = w / "out" / "thumbs.index.tsv"
            idx.write_text(idx.read_text(encoding="utf-8").replace("pal8_rgb565_zlib", "raw8z"), encoding="utf-8")

        def mut_smuggled_file(w: Path) -> None:
            (w / "out" / "packs" / "rogue.txt").write_text("x", encoding="utf-8")

        def mut_symlink_pack(w: Path) -> None:
            p = w / "out" / "packs" / "gba.kgi1"
            t = w / "real.kgi1"
            t.write_bytes(p.read_bytes())
            p.unlink()
            p.symlink_to(t)

        def mut_unsorted_pack(w: Path) -> None:
            p = w / "out" / "packs" / "3ds.kgi1"
            b1 = build_kgi1.encode_image_to_blob(synth.make_solid_png(48, 48, (10, 20, 30, 255)), 48, 48, codec=1)
            b2 = build_kgi1.encode_image_to_blob(synth.make_solid_png(48, 48, (40, 50, 60, 255)), 48, 48, codec=1)
            data = bytearray(build_kgi1.build_kgi1_bytes({"AAA": b1, "BBB": b2}, width=48, height=48, codec=1))
            e0, e1 = bytes(data[24:40]), bytes(data[40:56])
            data[24:40], data[40:56] = e1, e0
            p.write_bytes(bytes(data))
            # Refresh index sha256 so only KGI1 sort check fails.
            sha = synth.load_script("common").sha256_bytes(bytes(data))
            idx = w / "out" / "thumbs.index.tsv"
            lines = idx.read_text(encoding="utf-8").splitlines()
            cols = lines[1].split("\t")
            cols[4], cols[5], cols[6], cols[7] = "2", "2", str(len(data)), sha
            lines[1] = "\t".join(cols)
            idx.write_text("\n".join(lines) + "\n", encoding="utf-8")

        common_mod = synth.load_script("common")

        def refresh_row(w: Path, row_idx: int, pack_name: str, data: bytes) -> None:
            (w / "out" / "packs" / pack_name).write_bytes(data)
            idx = w / "out" / "thumbs.index.tsv"
            lines = idx.read_text(encoding="utf-8").splitlines()
            cols = lines[row_idx].split("\t")
            cols[6], cols[7] = str(len(data)), common_mod.sha256_bytes(data)
            lines[row_idx] = "\t".join(cols)
            idx.write_text("\n".join(lines) + "\n", encoding="utf-8")

        def png_chunk(kind: bytes, payload: bytes) -> bytes:
            crc = zlib.crc32(kind + payload) & 0xFFFF_FFFF
            return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

        def mut_bad_zlib_crc_valid_sha(w: Path) -> None:
            d = bytearray((w / "out" / "packs" / "3ds.kgi1").read_bytes())
            d[-1] ^= 0xFF
            refresh_row(w, 1, "3ds.kgi1", bytes(d))

        def mut_bad_pal_index(w: Path) -> None:
            bad_raw = bytes([0]) + struct.pack("<H", 0xFFFF) + bytes([2] * (48 * 48))
            data = build_kgi1.build_kgi1_bytes({"00040000FFF00100": common_mod.compress_zlib(bad_raw)}, width=48, height=48, codec=1)
            refresh_row(w, 1, "3ds.kgi1", data)

        def mut_empty_zlib(w: Path) -> None:
            data = build_kgi1.build_kgi1_bytes({"00040000FFF00100": common_mod.compress_zlib(b"")}, width=48, height=48, codec=1)
            refresh_row(w, 1, "3ds.kgi1", data)

        def mut_forged_png(blob: bytes):
            def _apply(w: Path) -> None:
                data = build_kgi1.build_kgi1_bytes({"DEADBEEF": blob}, width=32, height=32, codec=0)
                refresh_row(w, 3, "nes.kgi1", data)

            return _apply

        sig = b"\x89PNG\r\n\x1a\n"
        ihdr32 = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 6, 0, 0, 0))
        good_idat32 = png_chunk(b"IDAT", zlib.compress(b"\x00" * (32 * (1 + 128)), 9))
        iend = png_chunk(b"IEND", b"")
        bad_crc_idat = bytearray(good_idat32)
        bad_crc_idat[-1] ^= 0x01
        bad_depth_ihdr = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 16, 3, 0, 0, 0))
        bomb_idat = png_chunk(b"IDAT", zlib.compress(b"\x00" * (128 * 1024), 9))

        for label, mutator in (
            ("corrupt header CRC32", mut_bad_crc),
            ("bad codec name", mut_bad_codec_index),
            ("smuggled file", mut_smuggled_file),
            ("symlinked pack", mut_symlink_pack),
            ("unsorted index with valid sha256", mut_unsorted_pack),
            ("corrupt zlib with valid sha256", mut_bad_zlib_crc_valid_sha),
            ("out-of-range palette index", mut_bad_pal_index),
            ("empty zlib payload", mut_empty_zlib),
            ("forged header-only PNG", mut_forged_png(sig + ihdr32 + b"\x00" * 16)),
            ("PNG bad IDAT CRC", mut_forged_png(sig + ihdr32 + bytes(bad_crc_idat) + iend)),
            ("PNG duplicate IHDR", mut_forged_png(sig + ihdr32 + ihdr32 + good_idat32 + iend)),
            ("PNG invalid ctype3 depth16", mut_forged_png(sig + bad_depth_ihdr + png_chunk(b"PLTE", b"\x00\x00\x00") + good_idat32 + iend)),
            ("PNG trailing bytes after IEND", mut_forged_png(sig + ihdr32 + good_idat32 + iend + b"X")),
            ("PNG IDAT zlib bomb", mut_forged_png(sig + ihdr32 + bomb_idat + iend)),
        ):
            with self.subTest(sign_case=label), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                make_bundle(work, include_sig=False)
                mutator(work)
                res = run_py(sign_py, work)
                self.assertNotEqual(res.returncode, 0, msg=f"PY_SIGN_VALIDATE accepted {label}")
                self.assertNotIn("Traceback", res.stderr, msg=f"Unhandled crash on {label}: {res.stderr}")

        def mut_crlf_index(w: Path) -> None:
            idx = w / "out" / "thumbs.index.tsv"
            idx.write_bytes(idx.read_bytes().replace(b"\n", b"\r\n"))

        def mut_bad_slug_index(w: Path) -> None:
            idx = w / "out" / "thumbs.index.tsv"
            idx.write_text(idx.read_text(encoding="utf-8").replace("\n3ds\t", "\nBAD_PLAT\t"), encoding="utf-8")

        # Adversarial mutations must fail PY_VERIFY_BUNDLE too.
        for label, mutator in (
            ("smuggled file", mut_smuggled_file),
            ("symlinked pack", mut_symlink_pack),
            ("tampered pack bytes", mut_bad_crc),
            ("CRLF manifest", mut_crlf_index),
            ("invalid platform slug", mut_bad_slug_index),
        ):
            with self.subTest(pub_case=label), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                make_bundle(work, include_sig=True)
                mutator(work)
                res = run_py(pub_py, work)
                self.assertNotEqual(res.returncode, 0, msg=f"PY_VERIFY_BUNDLE accepted {label}")


if __name__ == "__main__":
    unittest.main()
