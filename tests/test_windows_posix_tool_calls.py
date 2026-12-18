"""Every argv[0] that only exists on POSIX has to be either branched away on
Windows or probed for, and the AST scan says so.

Why a scan and not a code-review habit: `systemctl`, `pgrep`, `pkill` and
friends are not typos that raise at import — they raise (or silently no-op) only
when a Windows user clicks the card, which is exactly where nobody is looking.
Three releases of the Windows port carried calls like that; the ones found by
reading were fixed in 0.5.570/0.5.571 and this test is what keeps the rest of the
file from growing new ones.

A call counts as handled when one of these appears near it:
  - an IS_WINDOWS / os.name arm around it (the branch itself),
  - shutil.which(...) (the tool is probed for before it is run),
  - pc.win_task_states() (the scheduled-task twin of a systemd query).
Anything else has to be in the allowlist below WITH a reason.
"""
import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
FILES = ('app.py', 'installer.py')

# argv[0] strings that have no Windows equivalent at all.
POSIX_ONLY_TOOLS = ('systemctl', 'journalctl', 'loginctl', 'nmcli', 'ufw',
                    'firewall-cmd', 'pgrep', 'pkill', 'service', 'initctl',
                    'getent', 'chattr', 'build.sh', 'install.sh')

# Neighbouring lines that count as a guard.
GUARD_MARKERS = ('IS_WINDOWS', 'os.name', 'shutil.which', 'win_task_states',
                 'pc.is_posix', '_HAS_PROC', 'platform.system')

BELOW = 3       # a guard clause can be a couple of lines under the call
ABOVE = 24      # ... or the `if pc.IS_WINDOWS:` opening a branch well above it


def _py_files():
    for name in FILES:
        path = ROOT / name
        if path.exists():
            yield path


def _rel(path):
    return path.relative_to(ROOT).as_posix()


def _call_sites(path):
    """[(tool, lineno)] for subprocess calls whose argv[0] is a POSIX-only tool.

    Comments and docstrings do not count: reading the raw text flagged every
    sentence that *mentioned* systemctl, which taught nobody anything.
    """
    tree = ast.parse(path.read_text(encoding='utf-8'))
    sub_mods = {'subprocess'}
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        attr = getattr(fn, 'attr', None) or getattr(fn, 'id', None)
        if attr not in ('run', 'Popen', 'check_output', 'check_call', 'call'):
            continue
        if not node.args:
            continue
        first = node.args[0]
        names = []
        if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
            first = first.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            names.append(first.value)
        for name in names:
            base = name.split('/')[-1]
            if base in POSIX_ONLY_TOOLS:
                sites.append((name, node.lineno))
    return sites


def test_posix_only_tool_calls_are_guarded_or_branched():
    lines = {}
    unguarded = []
    for path in _py_files():
        src = path.read_text(encoding='utf-8').splitlines()
        lines[_rel(path)] = src
        for tool, lineno in _call_sites(path):
            window = src[max(0, lineno - ABOVE - 1):lineno + BELOW]
            if any(any(m in line for m in GUARD_MARKERS) for line in window):
                continue
            unguarded.append(f'{_rel(path)}:{lineno}: {tool}')
    assert not unguarded, (
        'POSIX-only tool called without an IS_WINDOWS arm, a shutil.which probe '
        'or an allowlisted reason (each raises FileNotFoundError, or no-ops '
        'quietly, on a Windows box):\n  ' + '\n  '.join(unguarded))


def test_pgrep_and_pkill_do_not_appear_outside_the_platform_guard():
    """`pgrep -f` / `pkill -f` are the two commands this file keeps re-inlining.
    pc.pids_matching / pc.kill_matching are their cross-platform twins, and
    platform_compat.py is the one place allowed to shell out to them."""
    offenders = []
    for path in _py_files():
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            attr = getattr(node.func, 'attr', None) or getattr(node.func, 'id', None)
            if attr not in ('run', 'Popen', 'check_output', 'check_call', 'call'):
                continue
            if not node.args:
                continue
            first = node.args[0]
            if isinstance(first, (ast.List, ast.Tuple)) and first.elts:
                first = first.elts[0]
            if (isinstance(first, ast.Constant)
                    and first.value in ('pgrep', 'pkill')):
                offenders.append(f'{_rel(path)}:{node.lineno}')
    assert not offenders, (
        'pgrep/pkill outside platform_compat.py — use pc.pids_matching / '
        'pc.kill_matching: ' + ', '.join(offenders))


def test_path_environment_uses_the_platform_separator():
    """`env['PATH'] = x + ':' + old` works here and produces a single useless
    entry on Windows, where PATH is ';'."""
    offenders = []
    joiner = re.compile(r"""\[\s*['\"]PATH['\"]\]\s*=[^\n]*['\"][;:]['\"]""")
    for path in _py_files():
        for i, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if joiner.search(line) and 'pathsep' not in line:
                offenders.append(f'{_rel(path)}:{i}: {line.strip()}')
    assert not offenders, (
        'PATH assembled with a literal separator — use os.pathsep (":" here, ";" '
        'on Windows): ' + ', '.join(offenders))


def test_venv_executables_are_never_spelled_with_a_posix_bin_directory():
    """A venv puts its executables in <venv>/bin here and <venv>\\Scripts\\ there.

    Seven sites had `<venv>/bin/x` written out — the ComfyUI Start button, three
    media launchers, and four "is it installed" probes — and each one was a
    FileNotFoundError or a silent "not installed" on a Windows box. pc.venv_bin /
    pc.venv_python know both spellings; this keeps the third way of saying it out
    of the code base.
    """
    offenders = []
    scan = ('app.py', 'installer.py', 'media_gallery.py',
            'traincenter/api.py', 'traincenter/runs.py', 'traincenter/datasets.py')
    posix_bin = re.compile(r"""\.venv/bin/|venv[^)]*\)\s*/\s*['\"]bin['\"]\s*/|/ 'bin' / '(python|[\w-]+\.cli)'""")
    for name in scan:
        path = ROOT / name
        if not path.exists():
            continue
        for i, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if posix_bin.search(line) and not line.lstrip().startswith('#'):
                offenders.append(f'{name}:{i}: {line.strip()}')
    assert not offenders, (
        'POSIX venv layout spelled out — use pc.venv_bin(dir, name) or '
        'pc.venv_python(dir): ' + ', '.join(offenders))
