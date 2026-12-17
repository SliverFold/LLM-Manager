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
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent

PS1 = sorted(
    list((REPO / 'scripts' / 'windows').glob('*.ps1'))
    + list((REPO / 'windows').glob('*.ps1'))
    + [REPO / 'frontend' / 'build.ps1']
)

# pwsh sits on PATH on the CI windows shard; anywhere else point at a binary
# with LLM_MANAGER_PWSH (the repo checkout has no PowerShell of its own).
PWSH = next((p for p in (os.environ.get('LLM_MANAGER_PWSH'),
                         shutil.which('pwsh'), shutil.which('pwsh.exe'))
             if p and os.path.isfile(p)), None)


def test_ps1_inventory_found():
    assert len(PS1) >= 10, PS1  # a wrong path here would silently test nothing


@pytest.mark.parametrize('path', PS1, ids=lambda p: p.name)
def test_ps1_is_ascii(path):
    raw = path.read_bytes()
    bad = [(i, b) for i, b in enumerate(raw) if b > 127]
    assert not bad, f'{path.name}: non-ASCII bytes at {[i for i, _ in bad][:6]} - see module docstring'


@pytest.mark.skipif(not PWSH, reason='no PowerShell on this shard')
@pytest.mark.parametrize('path', PS1, ids=lambda p: p.name)
def test_ps1_parses(path):
    """AST-parse every script, which catches the grammar traps ASCII alone does
    not: `"$asset: expected"` reads as a scope-variable reference, so the file
    installs nothing until a user runs it and PowerShell refuses to parse it
    (real case in install_localai.ps1). ParseFile reports errors instead of
    running anything, so this is safe on a Linux dev box with pwsh installed."""
    code = ("$errs = $null; [Management.Automation.Language.Parser]"
            f"::ParseFile('{path}', [ref]$null, [ref]$errs) | Out-Null; "
            "$errs | ForEach-Object { $_.ToString() }")
    proc = subprocess.run([PWSH or 'pwsh', '-NoProfile', '-Command', code],
                          capture_output=True, text=True, timeout=120)
    problems = proc.stdout.strip()
    assert not problems, f'{path.name} does not parse:\n{problems}'
