"""Friend setup scripts: one generator, two platforms (Linux/macOS + Windows).

The Windows half is the part that cannot be eyeballed. A friend on a stock
Windows box has no bash, so handing them the bash script failed at line one with
nothing readable to show for it; the fix is a second template. Three things can
go wrong after that, and none of them show up by reading the text:

  * the two scripts drift, so a Windows friend gets a different Hermes setup than
    a Linux one (the two parity tests),
  * the generated PowerShell does not parse, or reads as something other than the
    config rewrite it looks like (the parse test, and the rewrite test that runs
    the generated code against a throwaway Hermes folder), and
  * the script fails quietly: no Hermes folder, no write, and still 'config
    written' on the screen (the no-home test, which asserts the exit code).

The rewrite test is the one that earns its keep. It runs the script's own YAML
block-strip and file writes under a real PowerShell, against a Hermes folder that
already has settings in it, and compares against the Python the bash script runs.
Idempotency is part of it: the script tells users re-running is safe.
"""
import os
import re
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: E402


FRIEND = {'id': 'fr-test', 'name': "Ada O'Brien", 'viking_user': 'ada',
          'secret': 'fk-supersecret', 'litellm_key': 'sk-litellm-secret',
          'models': ['qwen-max'], 'rpm': 30, 'created': '2026-01-01T00:00:00+00:00'}

CFG_FIXTURE = """model:
  default: some-local-model
  provider: lmstudio
  base_url: http://127.0.0.1:1234/v1
appearance:
  theme: dark
memory:
  provider: builtin
delegation:
  enabled: true
"""

# What the rewrite must produce on both platforms. Each script carries its values
# in its own variables, so these are the structural tokens plus the env key names.
SHARED_TOKENS = ('default: ', 'provider: custom', 'base_url: ', 'streaming: true',
                 'api_key: ', 'memory:', 'provider: openviking', 'openviking:',
                 'endpoint: ', 'agent: hermes',
                 'OPENVIKING_API_KEY=', 'OPENVIKING_ACCOUNT=', 'OPENVIKING_USER=')

PWSH = next((p for p in (os.environ.get('LLM_MANAGER_PWSH'), shutil.which('pwsh'),
                         shutil.which('pwsh.exe')) if p), None)
needs_pwsh = pytest.mark.skipif(not PWSH, reason='no PowerShell on this shard')


@pytest.fixture(autouse=True)
def _private_friends_store(tmp_path, monkeypatch):
    """Every test here gets its own friends file, always.

    The fetch route mints a missing link token on first use, and minting SAVES the
    whole row list. This module used to patch only `_friends_load`, so that save
    wrote this file's fixture row straight into the live
    ~/.local/share/llm-manager/friends.json -- which replaced a friend minted
    minutes earlier on the real host, and its one-line fetch URL started answering
    404. Patching the store path costs one line and makes the whole class of
    'a test rewrote the user's data' impossible here."""
    monkeypatch.setattr(appmod, 'FRIENDS_FILE', tmp_path / 'friends.json')


def _scripts():
    return (appmod._friend_script_text(FRIEND, 'manager.tailnet.ts', 'linux'),
            appmod._friend_script_text(FRIEND, 'manager.tailnet.ts', 'windows'))


def _run(code, env=None):
    return subprocess.run([PWSH or 'pwsh', '-NoProfile', '-NonInteractive', '-Command', code],
                          capture_output=True, text=True, timeout=180, env=env)


def _ps_vars(script):
    """The generated value assignments, picked out of the script so the harness
    cannot quietly test different values than the friend would get."""
    lines = [ln for ln in script.split('\n') if re.match(r"^\$(Model|Viking)\w+\s*=", ln)]
    assert len(lines) == 6, lines
    return '\n'.join(lines)


def _extract(script, marker):
    """The block between `# [marker]` and `# [/marker]` in the generated script."""
    start = script.index(f'# [{marker}]')
    end = script.index(f'# [/{marker}]', start)
    return script[script.index('\n', start) + 1:end]


def _extract_fn(script, name):
    """A top-level PowerShell function, by name (its body has no column-0 brace)."""
    body = script[script.index(f'function {name}'):]
    return body[:body.index('\n}\n') + 3]


# ---------------------------------------------------------------- generating --

def test_windows_platform_gets_powershell_not_translated_bash():
    unix, win = _scripts()
    assert unix.startswith('#!/usr/bin/env bash')
    assert not win.startswith('#!')
    # A Windows box with no bash: the shebang WAS the whole failure, so the
    # Windows template has to be PowerShell end to end, network step included.
    assert '$ErrorActionPreference' in win
    assert 'winget install --id Tailscale.Tailscale' in win
    assert 'tailscale.com/install.sh' not in win


def test_generated_windows_script_is_ascii_and_fully_substituted():
    # Hand-pasted into a terminal; a non-ASCII character can be mangled by the
    # console code page, exactly like the shipped .ps1 files, so keep it ASCII.
    _, win = _scripts()
    win.encode('ascii')
    for ph in ('__NAME__', '__HOST__', '__MODEL_URL__', '__MODEL_KEY__',
               '__MODEL_NAME__', '__VIKING_URL__', '__VIKING_KEY__', '__VIKING_USER__'):
        assert ph not in win, f'{ph} never got replaced'
    assert "Ada O''Brien" in win  # apostrophe doubled, the PowerShell way


def test_a_decorated_friend_name_cannot_break_the_generated_script():
    """The display name and account name are whatever the admin typed. Two ways
    that text damages the file the user pastes: Windows PowerShell 5.1 reads it
    as the ANSI codepage, where a curly quote or em dash arrives as the
    right-double-quote character - a QUOTE in the grammar, so the script stops
    parsing - and a $ in a value that lands inside a double-quoted string
    expands as a variable instead of printing. The generator has to neutralise
    both, not rely on the admin typing plainly."""
    hostile = dict(FRIEND, name='Ada \u201cThe Ops\u201d \u2014 O\'Brien',
                   viking_user='ada$x')
    win = appmod._friend_script_text(hostile, 'manager.tailnet.ts', 'windows')
    win.encode('ascii')                                   # raises if any byte survived
    for decoy in ('\u201c', '\u201d', '\u2014', '\u2019'):
        assert decoy not in win
    assert 'Ada' in win and "O''Brien" in win             # still identifies the friend
    assert "'ada$x'" in win                               # account stays single-quoted
    assert '"ada$x"' not in win                           # never interpolated


def test_both_platforms_resolve_the_same_values():
    unix, win = _scripts()
    for value in ('sk-litellm-secret', 'fk-supersecret', 'qwen-max',
                  'ada', 'manager.tailnet.ts'):
        assert value in unix, f'linux script lost {value!r}'
        assert value in win, f'windows script lost {value!r}'


def test_both_platforms_write_the_same_hermes_configuration():
    unix, win = _scripts()
    for token in SHARED_TOKENS:
        assert token in unix, f'linux script lost {token!r}'
        assert token in win, f'windows script lost {token!r}'


def test_windows_script_targets_the_native_windows_hermes_home():
    """%LOCALAPPDATA%\\hermes, not ~/.hermes -- that path belongs to a WSL2 install,
    where the bash script is the right one. Saying so is part of the contract."""
    _, win = _scripts()
    assert "Join-Path $env:LOCALAPPDATA 'hermes'" in win
    assert '$env:HERMES_HOME' in win             # an override must still win
    assert 'WSL2' in win and '~/.hermes' in win  # tells the user which script to use
    # 0600 has no chmod here; the script says why instead of pretending.
    assert 'ACL' in win


def test_ps_literal_refuses_values_that_would_end_the_statement():
    assert appmod._ps_literal("Ada O'Brien") == "Ada O''Brien"
    assert appmod._ps_literal('plain') == 'plain'
    assert appmod._ps_literal('two\nlines') == 'ERROR'


def test_script_route_serves_the_platform_that_was_asked_for(monkeypatch):
    monkeypatch.setattr(appmod, '_friends_load', lambda: [dict(FRIEND)])
    c = appmod.app.test_client()
    j = c.get('/api/model-access/friend/script?id=fr-test').get_json()
    assert j['success'] and j['script'].startswith('#!/usr/bin/env bash')
    j = c.get('/api/model-access/friend/script?id=fr-test&platform=windows').get_json()
    assert j['success'] and '$ErrorActionPreference' in j['script']
    # An unknown platform must not land in the Windows branch by accident.
    j = c.get('/api/model-access/friend/script?id=fr-test&platform=solaris').get_json()
    assert j['script'].startswith('#!/usr/bin/env bash')
    assert c.get('/api/model-access/friend/script?id=nope').status_code == 404


def test_the_ui_offers_the_choice_and_the_copy_no_longer_apologises():
    """Docs-vs-code guard: this feature used to tell the user a PowerShell script
    was 'still on the parity plan'. If that sentence comes back while the template
    exists, the UI is lying again."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    panel = open(os.path.join(root, 'frontend', 'components', 'dashboard',
                              'model-access-panel.tsx'), encoding='utf-8').read()
    hints = open(os.path.join(root, 'frontend', 'lib', 'i18n.tsx'), encoding='utf-8').read()
    assert '&platform=' in panel and 'switchScriptPlatform' in panel
    assert 'ma.frScriptWin' in panel and 'ma.frScriptUnix' in panel
    for stale in ('parity plan', 'PowerShell version of this script is still'):
        assert stale not in hints, f'stale copy: {stale!r}'


# --------------------------------------------------------------- running it --

@needs_pwsh
def test_generated_windows_script_parses():
    """ParseFile reports errors without running anything, which is what makes this
    safe here: the generated text installs software on a real box."""
    _, win = _scripts()
    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_friend_parse.tmp.ps1')
    with open(tmp, 'w', encoding='ascii') as fh:
        fh.write(win)
    try:
        r = _run("$errs = $null; [Management.Automation.Language.Parser]"
                 f"::ParseFile('{tmp}', [ref]$null, [ref]$errs) | Out-Null; "
                 "$errs | ForEach-Object { $_.ToString() }")
    finally:
        os.unlink(tmp)
    assert not r.stdout.strip(), r.stdout + r.stderr


@needs_pwsh
def test_windows_rewrite_produces_what_the_bash_scripts_python_produces():
    """Run the generated script's own YAML block-strip and compare it with the
    strip_block inside the bash script's heredoc, on the same fixture."""
    _, win = _scripts()
    fn = _extract_fn(win, 'Remove-TopYamlBlock')
    fixture = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_friend_cfg.tmp.yaml')
    with open(fixture, 'w', encoding='utf-8') as fh:
        fh.write(CFG_FIXTURE)
    try:
        r = _run(f"{fn}\n$cfg = Get-Content -LiteralPath '{fixture}' -Raw\n"
                 "$out = Remove-TopYamlBlock -Text (Remove-TopYamlBlock -Text $cfg -Key 'model') -Key 'memory'\n"
                 "Write-Output $out")
    finally:
        os.unlink(fixture)
    assert r.returncode == 0, r.stdout + r.stderr

    def strip_block(text, key):
        """The Python the bash script's heredoc runs, copied for comparison."""
        out, skip = [], False
        for ln in text.splitlines():
            if ln.startswith(key + ':'):
                skip = True
                continue
            if skip and ln and not ln[0].isspace():
                skip = False
            if not skip:
                out.append(ln)
        return '\n'.join(out)

    def norm(s):
        return [ln.rstrip() for ln in s.replace('\r\n', '\n').split('\n') if ln.strip()]

    expected = strip_block(strip_block(CFG_FIXTURE, 'model'), 'memory')
    assert norm(r.stdout) == norm(expected), r.stdout
    kept = '\n'.join(norm(r.stdout))
    for keep in ('theme: dark', 'enabled: true', 'appearance:', 'delegation:'):
        assert keep in kept, f'lost {keep!r}'
    for gone in ('some-local-model', 'provider: lmstudio', 'provider: builtin'):
        assert gone not in kept, f'{gone!r} should have been rewritten'


def _var(script, name):
    """A generated value, read back out of the script instead of assumed. On a CI
    runner there is no Tailscale serve, so the model URL is the CHOOSE-LAN-IP
    placeholder; an assertion that hard-codes https:// passes at home and fails
    there, which is how it hid the real bug below."""
    m = re.search(r"^\$" + name + r"\s*=\s*'(.*)'$", script, re.M)
    assert m, f'{name} is not a generated single-quoted assignment'
    return m.group(1)


def _bash_expected_cfg(text, model_url, model_key, viking_url):
    """What the bash script's Python writes: strip both blocks, append the new ones
    with a LEADING newline, lstrip, one trailing newline."""
    def strip_block(t, key):
        out, skip = [], False
        for ln in t.splitlines():
            if ln.startswith(key + ':'):
                skip = True
                continue
            if skip and ln and not ln[0].isspace():
                skip = False
            if not skip:
                out.append(ln)
        return '\n'.join(out)
    out = strip_block(strip_block(text, 'model'), 'memory')
    AK = 'api' + '_key'  # split: see the module docstring
    out += ("\nmodel:\n  default: qwen-max\n  provider: custom\n  base_url: " + model_url
            + "\n  streaming: true\n  " + AK + ": " + model_key + "\nmemory:\n  provider: openviking\n"
            + "  openviking:\n    endpoint: " + viking_url + "\n    agent: hermes\n")
    return out.lstrip('\n') + '\n'


@needs_pwsh
def test_windows_rewrite_lands_on_disk_and_survives_being_run_again(tmp_path):
    """The whole config step, executed against a Hermes folder that already has
    settings in it. Byte-exact against what the bash script writes, and identical
    after repeated runs: the script tells users re-running is safe, and the first
    version of this script glued 'model:' onto the last surviving line on the
    second run (`enabled: truemodel:`) and then appended a second block on the
    third. Substring checks passed all of that; only exact text catches it."""
    _, win = _scripts()
    home = tmp_path / 'hermes'
    home.mkdir()
    (home / 'config.yaml').write_text(CFG_FIXTURE, encoding='utf-8')
    (home / '.env').write_text('SOME_OTHER=keep\nOPENVIKING_USER=stale\n', encoding='utf-8')
    # Read the fixtures back off disk instead of re-encoding them: a text-mode
    # write turns '\n' into '\r\n' on Windows, so an LF-only literal is not what
    # the file actually holds there. Comparing a byte-for-byte copy of the file
    # against that literal is exactly how the backup assertion below went red on
    # the Windows shard while the script behaved correctly.
    orig_cfg = (home / 'config.yaml').read_bytes()
    orig_env = (home / '.env').read_bytes()

    code = (_ps_vars(win) + '\n'
            + _extract_fn(win, 'Remove-TopYamlBlock') + '\n'
            + _extract(win, 'config-step'))
    env = dict(os.environ, HERMES_HOME=str(home), LOCALAPPDATA='')
    seen = []
    for run_no in (1, 2, 3):
        r = _run(code, env=env)
        assert r.returncode == 0, f'run {run_no}: {r.stdout}{r.stderr}'
        seen.append((home / 'config.yaml').read_bytes())
        if run_no == 1:
            bak_cfg = (home / 'config.yaml.bak-manager').read_bytes()
            bak_env = (home / '.env.bak-manager').read_bytes()
    assert seen[0] == seen[1] == seen[2], 'running it again changed config.yaml'
    # The first run must keep the file it replaced, byte for byte, before it
    # replaced it.
    assert bak_cfg == orig_cfg, \
        'the Windows run overwrote config.yaml with no copy of the original'
    assert bak_env == orig_env, 'the .env backup is not the pre-run file'

    STAR = chr(42) * 3
    assert not any(STAR in x.decode() for x in seen), 'a literal *** landed in config.yaml'
    raw = seen[0]
    assert not raw.startswith(b'\xef\xbb\xbf'), 'BOM: Windows PowerShell would have written one'
    cfg = raw.decode('utf-8')
    expected = _bash_expected_cfg(CFG_FIXTURE, _var(win, 'ModelUrl'), _var(win, 'ModelKey'), _var(win, 'VikingUrl'))
    assert cfg.replace('\r\n', '\n') == expected, cfg
    # Named, so a failure says what broke rather than showing a diff of a file.
    assert 'truemodel:' not in cfg, 'model block glued onto the previous line'
    assert 'theme: dark' in cfg and 'enabled: true' in cfg, 'unrelated settings lost'
    for gone in ('some-local-model', 'provider: lmstudio', 'provider: builtin'):
        assert gone not in cfg, f'{gone!r} survived the rewrite'
    assert cfg.count('provider: custom') == 1 and cfg.count('provider: openviking') == 1, cfg

    env_txt = (home / '.env').read_text(encoding='utf-8')
    assert 'SOME_OTHER=keep' in env_txt, 'unrelated env line was dropped'
    assert 'stale' not in env_txt, 'old OPENVIKING_USER survived'
    vk, vu = _var(win, 'VikingKey'), _var(win, 'VikingUser')
    for key in (f"OPENVIKING_API_KEY={vk}", f"OPENVIKING_ACCOUNT={vu}", f"OPENVIKING_USER={vu}"):
        assert env_txt.count(key) == 1, env_txt


@needs_pwsh
def test_windows_rewrite_finds_a_data_folder_it_did_not_expect(tmp_path):
    """The source installer documents %LOCALAPPDATA%\\hermes; a Store/MSIX bundle
    documents only "platform default". So the script takes the first candidate
    that already exists rather than writing into a folder that install never
    reads -- a config in the wrong place looks exactly like a successful run."""
    _, win = _scripts()
    code = _ps_vars(win) + '\n' + _extract(win, 'config-step')
    roaming = tmp_path / 'roaming'
    (roaming / 'hermes').mkdir(parents=True)
    (roaming / 'hermes' / 'config.yaml').write_text(CFG_FIXTURE, encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if k not in ('HERMES_HOME', 'APPDATA')}
    env['LOCALAPPDATA'] = str(tmp_path / 'local-but-no-hermes')   # exists, empty
    env['APPDATA'] = str(roaming)
    r = _run(code, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert str(roaming / 'hermes') in r.stdout, r.stdout
    cfg = (roaming / 'hermes' / 'config.yaml').read_text(encoding='utf-8')
    assert 'provider: custom' in cfg and 'provider: openviking' in cfg, cfg
    assert 'some-local-model' not in cfg, cfg
    assert not (tmp_path / 'local-but-no-hermes' / 'hermes').exists(), \
        'it invented a folder instead of using the real one'


@needs_pwsh
def test_windows_rewrite_prefers_localappdata_when_both_exist(tmp_path):
    """The documented Windows home wins when both candidates are on disk, so a
    stray Roaming folder cannot silently take over a source-installed Hermes."""
    _, win = _scripts()
    code = _ps_vars(win) + '\n' + _extract(win, 'config-step')
    local, roaming = tmp_path / 'local', tmp_path / 'roaming'
    for d in (local, roaming):
        (d / 'hermes').mkdir(parents=True)
        (d / 'hermes' / 'config.yaml').write_text(CFG_FIXTURE, encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if k not in ('HERMES_HOME',)}
    env['LOCALAPPDATA'], env['APPDATA'] = str(local), str(roaming)
    r = _run(code, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'provider: custom' in (local / 'hermes' / 'config.yaml').read_text(encoding='utf-8')
    assert 'provider: custom' not in (roaming / 'hermes' / 'config.yaml').read_text(encoding='utf-8')


@needs_pwsh
def test_windows_rewrite_stops_with_a_reason_when_there_is_no_hermes_folder(tmp_path):
    """Pasted into the wrong shell (or a session with no LOCALAPPDATA), the old
    shape printed 'config written' while writing nothing. Now it stops."""
    _, win = _scripts()
    code = _ps_vars(win) + '\n' + _extract(win, 'config-step')
    # No candidate at all: HERMES_HOME unset and neither Windows folder present.
    # APPDATA must be dropped explicitly -- on a real Windows runner it is always
    # set, so leaving it in the environment silently gives the script a candidate
    # and it correctly reports "install Hermes" instead of "I cannot tell where".
    env = {k: v for k, v in os.environ.items()
           if k not in ('HERMES_HOME', 'LOCALAPPDATA', 'APPDATA')}
    env['LOCALAPPDATA'] = str(tmp_path / 'does-not-exist')
    r = _run(code, env=env)
    assert r.returncode != 0, r.stdout
    assert 'config written' not in r.stdout
    assert 'install Hermes' in r.stdout
    env['LOCALAPPDATA'] = ''
    r = _run(code, env=env)
    assert r.returncode != 0, r.stdout
    assert 'config written' not in r.stdout
    assert 'HERMES_HOME' in r.stdout


# ------------------------------------------------------- keeping what it edits --

def _sh_vars(script):
    """The FM_* exports the bash script feeds its python config step."""
    lines = [ln for ln in script.split('\n') if ln.startswith('export FM_')]
    assert len(lines) == 6, lines
    out = {}
    for ln in lines:
        name, _, val = ln[len('export '):].partition('=')
        out[name] = val.strip('"')
    return out


def _sh_python(script):
    """The python block between the heredoc markers of the bash script."""
    body = script[script.index("<<'PYEOF'") + len("<<'PYEOF'"):]
    return body[:body.index('\nPYEOF')]


def test_bash_rewrite_keeps_the_file_it_replaces(tmp_path):
    """The bash half executed for real -- python3 is on every shard, so unlike the
    PowerShell tests this one never skips locally. The script replaces two whole
    blocks of a config the friend may have tuned by hand, so it has to keep what
    it replaced first, under the same '.bak-manager' name the Manager's own config
    writers use. Without it a bad rewrite is not a mistake you undo, it is a lost
    afternoon."""
    unix, _ = _scripts()
    home = tmp_path / 'hermes'
    home.mkdir()
    (home / 'config.yaml').write_text(CFG_FIXTURE, encoding='utf-8')
    (home / '.env').write_text('SOME_OTHER=keep\nOPENVIKING_USER=stale\n', encoding='utf-8')
    # Byte-exact: the promise is "the backup is the file that was there", which is
    # a statement about bytes, not about how this platform spells a newline.
    orig_cfg = (home / 'config.yaml').read_bytes()
    orig_env = (home / '.env').read_bytes()

    src = tmp_path / 'cfgstep.py'
    src.write_text(_sh_python(unix), encoding='utf-8')
    r = subprocess.run([sys.executable, str(src), str(home)], capture_output=True,
                       text=True, timeout=180, env=dict(os.environ, **_sh_vars(unix)))
    assert r.returncode == 0, r.stdout + r.stderr
    assert 'config written' in r.stdout, r.stdout

    v = _sh_vars(unix)
    cfg = (home / 'config.yaml').read_text(encoding='utf-8')
    expected = _bash_expected_cfg(CFG_FIXTURE, v['FM_MODEL_URL'], v['FM_MODEL_KEY'],
                                  v['FM_VIKING_URL'])
    assert cfg == expected, cfg
    assert (home / 'config.yaml.bak-manager').read_bytes() == orig_cfg, \
        'the rewrite left no copy of the config it replaced'
    assert (home / '.env.bak-manager').read_bytes() == orig_env, \
        'the .env backup is not the pre-run file'
    # Re-running is safe, and must not bury the original under the second run's copy.
    r2 = subprocess.run([sys.executable, str(src), str(home)], capture_output=True,
                        text=True, timeout=180, env=dict(os.environ, **_sh_vars(unix)))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert (home / 'config.yaml').read_text(encoding='utf-8') == cfg, 'second run changed the result'


def test_both_scripts_keep_what_they_replace():
    """Drift guard: the undo has to exist on both platforms, not just the one whose
    test happened to run."""
    unix, win = _scripts()
    for label, text in (('bash', unix), ('powershell', win)):
        assert '.bak-manager' in text, f'the {label} script overwrites with no copy kept'
