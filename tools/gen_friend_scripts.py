"""Emit crates/manager-server/src/friend_scripts.rs from app.py's two script
templates, byte-for-byte (ast-extracted, never retyped)."""
import ast

SRC = '/home/j/LLM-Manager-rs/app.py'
OUT = '/home/j/LLM-Manager-rs/crates/manager-server/src/friend_scripts.rs'
WANT = ('FRIEND_SCRIPT', 'FRIEND_SCRIPT_PS')

text = open(SRC, encoding='utf-8').read()
tree = ast.parse(text)
vals = {}
for node in tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name) and t.id in WANT:
                assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str), t.id
                vals[t.id] = node.value.value
assert set(vals) == set(WANT), sorted(vals)


def raw(s: str) -> str:
    """Smallest r#.."#..# delimiter that cannot appear in the body."""
    n = 0
    while True:
        close = '"' + '#' * n
        if close not in s and not s.endswith('"'):
            return 'r' + '#' * n + '"' + s + '"' + '#' * n
        n += 1


parts = ['//! GENERATED from app.py — do not edit by hand.\n'
         '//!\n'
         '//! The friend setup script has exactly one generator (app.py keeps it,\n'
         '//! the shell borrows it) so a friend gets the same bytes from either side.\n'
         '//! Regenerate with tools/gen_friend_scripts.py; the parity test\n'
         '//! (tests/test_shell_parity_phase_n2b.py) compares the whole script body\n'
         '//! oracle-vs-shell, so a stale copy here fails loudly.\n',
         '/// app.py:FRIEND_SCRIPT (bash / WSL2 form).',
         f'pub const FRIEND_SCRIPT: &str = {raw(vals["FRIEND_SCRIPT"])};',
         '',
         '/// app.py:FRIEND_SCRIPT_PS (PowerShell form).',
         f'pub const FRIEND_SCRIPT_PS: &str = {raw(vals["FRIEND_SCRIPT_PS"])};']
open(OUT, 'w', encoding='utf-8').write('\n'.join(parts) + '\n')
for k, v in vals.items():
    print(k, len(v), 'bytes; ends with newline:', v.endswith('\n'))
