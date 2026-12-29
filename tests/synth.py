"""Procedural synthetic PNG generators for offline KGI1 tests."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_script(name: str):
    """Import a script module from `scripts/` cleanly under `python3 -I`."""
    mod_name = f"scripts.{name}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


png_codec = load_script("png_codec")


def make_solid_png(width: int, height: int, rgba: tuple[int, int, int, int]) -> bytes:
    """Create a solid-color RGBA PNG."""
    buf = bytes(rgba) * (width * height)
    return png_codec.encode_png_rgba(width, height, buf)


def make_gradient_png(width: int, height: int, *, seed: int = 0, alpha_corners: bool = False) -> bytes:
    """Create a synthetic >300-color gradient icon with geometric emblem."""
    buf = bytearray(width * height * 4)
    cx = (width - 1) / 2.0
    cy = (height - 1) / 2.0
    radius = min(width, height) * 0.32
    corner_r = max(3, min(width, height) // 6)
    s1 = (seed * 53) & 0xFF
    s2 = (seed * 97) & 0xFF
    s3 = (seed * 149) & 0xFF

    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 4
            if alpha_corners and (x < corner_r or x >= width - corner_r) and (y < corner_r or y >= height - corner_r):
                buf[idx : idx + 4] = b"\x00\x00\x00\x00"
                continue
            r = (x * 255 // max(1, width - 1) + s1) & 0xFF
            g = (y * 255 // max(1, height - 1) + s2) & 0xFF
            b = (((x + y) * 127) // max(1, width + height - 2) + s3) & 0xFF
            dist2 = (x - cx) ** 2 + (y - cy) ** 2
            if dist2 <= radius * radius:
                r = (255 - r // 2) & 0xFF
                g = min(255, g // 2 + 120)
                b = min(255, b // 2 + 90)
            buf[idx : idx + 4] = bytes((r, g, b, 255))
    return png_codec.encode_png_rgba(width, height, bytes(buf))


def make_cover_png(
    width: int,
    height: int,
    *,
    accent: tuple[int, int, int] = (210, 70, 50),
    bg: tuple[int, int, int] = (40, 120, 210),
) -> bytes:
    """Create synthetic cover art with a top header band and center emblem."""
    buf = bytearray(width * height * 4)
    band_h = max(2, height // 4)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 4
            if y < band_h:
                r, g, b = accent
            elif (width // 4) <= x < (3 * width // 4) and (height // 3) <= y < (5 * height // 6):
                r = (accent[0] + bg[0]) // 2
                g = min(255, (x * 200) // max(1, width) + 40)
                b = (accent[2] + bg[2]) // 2
            else:
                r = bg[0]
                g = min(255, bg[1] + (y * 60) // max(1, height))
                b = bg[2]
            buf[idx : idx + 4] = bytes((r, g, b, 255))
    return png_codec.encode_png_rgba(width, height, bytes(buf))


def write_png(path: Path, png_bytes: bytes) -> Path:
    """Write synthetic PNG bytes creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return path
