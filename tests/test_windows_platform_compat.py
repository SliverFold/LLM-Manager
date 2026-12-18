

"""The .exe / Scripts-vs-bin naming rule, in isolation.

Windows changes both halves of an executable path — the file gets a suffix and a
venv's launcher directory changes name — and every place that spelled either half
inline eventually got one of them wrong (the LocalAI card asked the gallery for a
`local-ai` the installer had saved as `local-ai.exe`, so an installed backend
answered "not installed"). pc.exe_name and pc.venv_bin are the one rule.
"""
import pathlib
import re

import platform_compat as pc


def test_exe_name_is_one_rule(monkeypatch):
    """The .exe suffix comes from pc.exe_name, everywhere, so a backend cannot
    spell it inline and forget it in the next place."""
    def check(windows):
        monkeypatch.setattr(pc, 'IS_WINDOWS', windows)
        assert pc.exe_name('local-ai') == ('local-ai.exe' if windows else 'local-ai')
        assert pc.exe_name('koboldcpp-nocuda') == ('koboldcpp-nocuda.exe' if windows
                                                   else 'koboldcpp-nocuda')
    check(True)
    check(False)


def test_venv_bin_moves_the_directory_as_well_as_the_name(monkeypatch):
    """A venv launcher is <venv>\\Scripts\\x.exe there and <venv>/bin/x here —
    both halves change, which is why this is not just exe_name."""
    def sep(p):
        return p.replace('\\', '/').replace('//', '/')

    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    assert sep(pc.venv_bin('C:/InvokeAI/.venv', 'invokeai-web')) \
        == 'C:/InvokeAI/.venv/Scripts/invokeai-web.exe'
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    assert sep(pc.venv_bin('/home/j/InvokeAI/.venv', 'invokeai-web')) \
        == '/home/j/InvokeAI/.venv/bin/invokeai-web'


def test_no_inline_exe_suffixes_left():
    """Source guard for the rule above: an inline `'x.exe' if pc.IS_WINDOWS else
    'x'` is how the LocalAI card ended up asking for a file the installer never
    wrote (0.5.562). One helper, checked mechanically."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    inline = re.compile(r"['\"][\w.-]+\.exe['\"]\s*if\s+pc\.IS_WINDOWS")
    hits = []
    for name in ('app.py', 'installer.py'):
        path = root / name
        if not path.exists():
            continue
        for i, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if inline.search(line):
                hits.append(f'{name}:{i}')
    assert not hits, ('inline .exe spelling — use pc.exe_name()/pc.venv_bin(): '
                      + ', '.join(hits))
