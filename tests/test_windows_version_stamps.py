"""The Windows version stamps: what each installer writes must be what detect reads.

Three Windows media backends (KoboldCpp, LocalAI, llamafile) get their version
from a tag file the installer writes, because none of them can be asked for
`--version` usefully: koboldcpp.exe --help opens its GUI window, and
local-ai.exe / llamafile.exe are 214 MB / 367 MB processes to spawn on every
status poll. That contract is a filename shared between a `.ps1` and Python, so
it drifts silently -- the card just shows no version and nothing errors. Runs on
both shards; no PowerShell needed.
"""
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import installer
import platform_compat as pc


def test_every_stamp_is_written_by_its_installer_script():
    for slug, stamp in installer.WIN_VERSION_STAMPS.items():
        script = os.path.join(REPO, 'scripts', 'windows', f'install_{slug}.ps1')
        assert os.path.isfile(script), script
        src = open(script, encoding='utf-8').read()
        assert f"'{stamp}'" in src, f'{script} never writes {stamp}'
        # ...and it writes the release tag, not a hardcoded string.
        assert re.search(r"-Value \$rel\.tag_name", src), f'{script} stamps a literal version'


def test_every_stamped_slug_is_windows_installable():
    for slug in installer.WIN_VERSION_STAMPS:
        assert slug in installer.WIN_INSTALLER_KINDS


def test_detect_reads_the_stamp_on_windows_only(monkeypatch, tmp_path):
    for slug, stamp in installer.WIN_VERSION_STAMPS.items():
        d = tmp_path / slug
        d.mkdir()
        monkeypatch.setitem(installer.MEDIA_BACKENDS[slug], 'dir', str(d))
        tell = {  # the per-platform tell names, spelled out to keep the test honest
            'koboldcpp': 'koboldcpp.exe', 'localai': 'local-ai.exe',
            'llamafile': 'llamafile.exe'}[slug]
        (d / tell).write_bytes(b'MZ')
        (d / stamp).write_text('v9.9.9', encoding='utf-8')

        monkeypatch.setattr(pc, 'IS_WINDOWS', True)
        assert installer.detect_media_backend(slug)['version'] == 'v9.9.9', slug

        # POSIX never reads it (POSIX detection has its own version paths).
        monkeypatch.setattr(pc, 'IS_WINDOWS', False)
        posix_tell = tell[:-4]
        (d / posix_tell).write_bytes(b'MZ')
        assert installer.detect_media_backend(slug)['version'] is None, slug
