# -*- coding: utf-8 -*-
"""Build the MahjongCopilot app icon from the user-selected Tohka artwork.

Source: ``resources/icon_source.jpg`` (candidate 06, anime screenshot of
Tohka Yatogami in school uniform, sourced from public image-search results).
The artwork remains the property of its original rights holders; it is kept
local for this personal build.  This script only performs high-quality
resampling, a subtle sharpen, rounded-corner masking and multi-size ICO/PWA
exports.

Usage: python tools/generate_toka_icon.py
Outputs: resources/icon.png (512), resources/icon.ico (16..256),
         gui/web/icon.png (512), gui/web/icon-192.png (192).
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "resources" / "icon_source.jpg"
MASTER = 1024
CORNER_RATIO = 0.135


def _rounded_mask(size: int, radius: float) -> Image.Image:
    """Anti-aliased rounded-square alpha mask rendered at 4x then reduced."""
    ss = 4
    big = Image.new("L", (size * ss, size * ss), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        [0, 0, size * ss - 1, size * ss - 1], radius=int(radius * ss), fill=255
    )
    return big.resize((size, size), Image.Resampling.LANCZOS)


def build_master() -> Image.Image:
    src = Image.open(SOURCE).convert("RGB")
    # Source is a clean 1:1 close-up; keep the full composition and only
    # resample it to a crisp square master for high-quality icon exports.
    if src.width != src.height:
        side = min(src.width, src.height)
        left = (src.width - side) // 2
        top = (src.height - side) // 2
        src = src.crop((left, top, left + side, top + side))
    big = src.resize((MASTER, MASTER), Image.Resampling.LANCZOS)
    # Mild unsharp mask compensates for the 360px source without creating halos.
    big = big.filter(ImageFilter.UnsharpMask(radius=1.6, percent=62, threshold=2))
    rgba = big.convert("RGBA")
    rgba.putalpha(_rounded_mask(MASTER, MASTER * CORNER_RATIO))
    return rgba


def main():
    master = build_master()
    res = ROOT / "resources"
    web = ROOT / "gui" / "web"

    icon512 = master.resize((512, 512), Image.Resampling.LANCZOS)
    icon512.save(res / "icon.png", optimize=True)
    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    icon512.save(res / "icon.ico", format="ICO", sizes=ico_sizes)

    # Web / PWA icons: keep a crisp full-square variant with the same rounded mask.
    icon512.save(web / "icon.png", optimize=True)
    icon192 = master.resize((192, 192), Image.Resampling.LANCZOS)
    icon192.save(web / "icon-192.png", optimize=True)

    print("source:", SOURCE, Image.open(SOURCE).size)
    print("wrote:", res / "icon.png", icon512.size)
    print("wrote:", res / "icon.ico", ico_sizes)
    print("wrote:", web / "icon.png", icon512.size)
    print("wrote:", web / "icon-192.png", icon192.size)


if __name__ == "__main__":
    main()
