#!/usr/bin/env python3
"""Regenerate docs/screenshots/manifest.json from the screenshot subfolders.

The GitHub Pages front page (index.html) reads this manifest to build the
screenshot galleries, so the gallery always matches the folder contents.

Run after adding or removing screenshots:

    python scripts/screenshot-manifest.py

Then commit the updated manifest.json along with the new images.
"""

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.join(ROOT, 'docs', 'screenshots')
EXTS = ('.png', '.jpg', '.jpeg', '.gif', '.webp')


def main():
    manifest = {}
    for name in sorted(os.listdir(BASE)):
        folder = os.path.join(BASE, name)
        if not os.path.isdir(folder) or name.startswith('.'):
            continue
        images = sorted(f for f in os.listdir(folder) if f.lower().endswith(EXTS))
        if images:
            manifest[name] = images

    out = os.path.join(BASE, 'manifest.json')
    with open(out, 'w') as fh:
        json.dump(manifest, fh, indent=2)
        fh.write('\n')

    summary = ', '.join(f'{k} ({len(v)})' for k, v in manifest.items())
    print(f'Wrote {out}: {summary}')


if __name__ == '__main__':
    main()
