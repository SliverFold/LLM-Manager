"""PowerShell file hygiene: every shipped .ps1 must be pure ASCII (both shards).

Windows PowerShell 5.1 - the parser the CI windows shard checks with - reads a
BOM-less UTF-8 .ps1 as the ANSI codepage. A UTF-8 em dash then arrives at the
parser as 'a-circumflex, euro, right-double-quote', and that last character is a
QUOTE in the PowerShell grammar: inside a double-quoted string it terminates the
string, and the parser answers with a 'Missing closing }' / 'string is missing
the terminator' cascade (burned for real on scripts/windows/uninstall_litellm.ps1
in 0.5.558 - pwsh 7 parses the same file clean, so this only shows up on the
Windows shard). Comments and single-quoted strings survive only by luck (a
right-double-quote does not terminate a single-quoted string), so the rule is
ASCII everywhere in a .ps1: write '--' instead of an em dash.
"""
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent

PS1 = sorted(
    list((REPO / 'scripts' / 'windows').glob('*.ps1'))
    + list((REPO / 'windows').glob('*.ps1'))
    + [REPO / 'frontend' / 'build.ps1']
)


def test_ps1_inventory_found():
    assert len(PS1) >= 10, PS1  # a wrong path here would silently test nothing


@pytest.mark.parametrize('path', PS1, ids=lambda p: p.name)
def test_ps1_is_ascii(path):
    raw = path.read_bytes()
    bad = [(i, b) for i, b in enumerate(raw) if b > 127]
    assert not bad, f'{path.name}: non-ASCII bytes at {[i for i, _ in bad][:6]} - see module docstring'
