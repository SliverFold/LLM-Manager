#!/usr/bin/env python3
"""Build an animated GIF slideshow from screenshot subfolders.

Used for the README on the GitHub repo front page (markdown can't do
interactive carousels, so the closest thing is an auto-advancing GIF).

    python3 scripts/make-slideshow-gif.py llm-manager

Output: docs/screenshots/<category>-slideshow.gif (kept at the top level of
docs/screenshots/ so the gallery manifest script, which scans subfolders,
doesn't list it as a screenshot).
"""

import os
import sys

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, 'docs', 'screenshots')
WIDTH = 1200
FRAME_MS = 2500  # 2.5s per shot


def main():
    category = sys.argv[1] if len(sys.argv) > 1 else 'llm-manager'
    folder = os.path.join(BASE, category)
    files = sorted(f for f in os.listdir(folder) if f.lower().endswith(('.png', '.jpg', '.jpeg')))
    if len(files) < 2:
        print(f'{category}: only {len(files)} image(s) — a slideshow needs at least 2, skipping')
        return

    imgs = []
    for f in files:
        im = Image.open(os.path.join(folder, f)).convert('RGB')
        w, h = im.size
        im = im.resize((WIDTH, round(h * WIDTH / w)))
        imgs.append(im)

    # shared palette across frames to avoid flicker
    combined = Image.new('RGB', (WIDTH, sum(i.size[1] for i in imgs)))
    y = 0
    for i in imgs:
        combined.paste(i, (0, y))
        y += i.size[1]
    pal_img = combined.quantize(colors=256, method=Image.Quantize.MEDIANCUT)
    out = [i.quantize(palette=pal_img, dither=Image.Dither.NONE) for i in imgs]

    out_path = os.path.join(BASE, f'{category}-slideshow.gif')
    out[0].save(out_path, save_all=True, append_images=out[1:], loop=0, duration=FRAME_MS)
    print(f'Wrote {out_path}: {len(out)} frames, {os.path.getsize(out_path) // 1024} KB')


if __name__ == '__main__':
    main()
