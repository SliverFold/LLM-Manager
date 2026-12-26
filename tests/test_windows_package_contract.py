"""The Windows release contract: the URL the bootstrap downloads has to be the
asset CI publishes, and the one-liner in the docs has to be a real path.

Three files agree on names that no compiler checks -- `windows/install-manager.ps1`
(an asset name), `.github/workflows/windows-package.yml` (which builds and
attaches it), and the documented one-liner. Renaming any one of them turns the
install instructions into a 404 on someone else's machine, so this test runs on
both shards and fails here instead.
"""
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    p = os.path.join(REPO, *parts)
    assert os.path.isfile(p), f'missing {p}'
    return open(p, encoding='utf-8').read()


def _bootstrap_asset_name():
    src = _read('windows', 'install-manager.ps1')
    m = re.search(r"^\$asset = '([^']+)'", src, re.M)
    assert m, 'install-manager.ps1 no longer declares $asset - the test cannot check it'
    return m.group(1), src


def test_stop_finds_the_rust_shell_the_launcher_starts():
    """windows/manager.ps1 stops the frontend by substring-matching
    Win32_Process.CommandLine (Get-ComponentProcess), and windows/launcher.ps1
    is the thing that BUILDS that command line — through cmd.exe, which keeps
    the quotes around both the exe and the subcommand. A token written as
    '<exe> shell' can therefore never match the process the launcher starts:
    `manager stop` reports success and the shell keeps holding the dashboard
    port, and `status` shows it as an unrelated stray. The Next-era token was a
    server.js path, which needs no such quoting, so this only bites on the Rust
    shell path. Pinned as text because the two files meet only at runtime, on a
    machine CI does not have."""
    launcher = _read('windows', 'launcher.ps1')
    mgr = _read('windows', 'manager.ps1')

    # launcher.ps1: the shell's argv slot holds the bare subcommand, and the
    # whole thing is wrapped in the cmd /c quoting that puts quotes back in.
    assert re.search(r"^\s*\$target = 'shell'$", launcher, re.M), \
        'launcher.ps1 no longer starts the shell as manager.exe "shell"'
    assert re.search(r'`"\$exe`" `"\$target`"', launcher), \
        'launcher.ps1 changed how it quotes exe/target — re-check the stop tokens'

    # manager.ps1: every token it appends to the shell's own path.
    lits = re.findall(
        r"\(Join-Path \$repo 'manager\.exe'\)\.ToLower\(\) \+ ('(?:[^']|'')*')", mgr)
    assert lits, 'manager.ps1 no longer matches manager.exe for the frontend'
    tokens = []
    for lit in lits:
        inner = lit[1:-1]
        assert "''" not in inner, 'unexpected PS quote escape; extend this test'
        tokens.append('c:\\manager\\manager.exe' + inner)
    assert len(tokens) >= 2, tokens

    # Whatever quoting the process table ends up holding, one token hits it...
    quoted = '"c:\\manager\\manager.exe" "shell"'
    bare = 'c:\\manager\\manager.exe shell'
    assert any(t in quoted for t in tokens), f'quotes: {tokens}'
    assert any(t in bare for t in tokens), f'bare: {tokens}'
    # ...and the chat shim (same executable, different subcommand) never does.
    shim = '"c:\\manager\\manager.exe" "shim"'
    assert not any(t in shim for t in tokens), f'stop would kill the shim: {tokens}'


def test_archive_asset_name_matches_the_workflow():
    asset, _ = _bootstrap_asset_name()
    wf = _read('.github', 'workflows', 'windows-package.yml')
    assert f'dist/{asset}' in wf, f'workflow never builds dist/{asset} that the bootstrap downloads'
    # ...and it is attached to the release under that exact name.
    attached = re.search(r'files: \|\n((?: .*\n)+)', wf)
    assert attached and asset in attached.group(1), 'asset is built but never attached to the release'


def test_bootstrap_builds_the_latest_url_the_docs_promise():
    _, src = _bootstrap_asset_name()
    # /releases/latest/download/<asset> only works if the asset keeps this name;
    # the docs and the README quote that URL to users.
    assert "$base/latest/download/$asset" in src
    for doc in ('docs/windows-parity-plan.md', 'README.md'):
        text = _read(*doc.split('/'))
        hits = re.findall(r'https://github\.com/[^ )`"\'"]*/releases/latest/download/install-manager\.ps1', text)
        if hits:
            assert 'SliverFold/LLM-Manager' in hits[0], f'{doc} points the one-liner at the wrong repo'


def test_package_root_holds_what_the_bootstrap_requires():
    """The bootstrap refuses a zip without windows\\setup.ps1 at its root; the CI
    shape check must test the same thing, or a release ships a package that only
    fails after a 20 MB download."""
    wf = _read('.github', 'workflows', 'windows-package.yml')
    for need in ('setup\\.ps1', 'manager\\.ps1', 'install-manager\\.ps1'):
        assert need in wf, f'workflow shape check no longer verifies {need}'
    # Pinned because the first run of this workflow failed here: `unzip -l` lines
    # are padded with size/date/time, so '^name' anchors match nothing and the
    # "protective" check became the thing that broke the release.
    assert 'unzip -Z1' in wf, 'shape check must grep a name-only listing (-Z1)'


def test_release_workflows_stay_independent_but_same_tag():
    appimage = _read('.github', 'workflows', 'appimage.yml')
    windows = _read('.github', 'workflows', 'windows-package.yml')
    for wf in (appimage, windows):
        assert "tags:\n      - 'v*'" in wf, 'release workflows must trigger on the same tag'
        assert 'softprops/action-gh-release' in wf


def test_smoke_job_installs_what_the_bootstrap_ships():
    """The one Windows job that USES the release rather than inspecting it.

    Every other Windows check parses PowerShell or greps the archive; the asset
    itself was never installed, booted and queried anywhere. This pins the three
    things that make the smoke meaningful: it installs from the PUBLISHED
    bootstrap URL (the user path, not a repo copy), it runs the smoke script that
    exists in this repo, and it publishes nothing.
    """
    wf = _read('.github', 'workflows', 'windows-smoke.yml')
    assert 'releases/latest/download/install-manager.ps1' in wf, (
        'smoke must install through the same one-liner the README gives a stranger')
    assert 'scripts\\windows\\smoke_installed_manager.ps1' in wf, 'smoke script is not run'
    assert 'softprops/action-gh-release' not in wf, 'the smoke job must never publish a release'

    smoke = _read('scripts', 'windows', 'smoke_installed_manager.ps1')
    # Reading ports from the installed tree's own ports.ps1 is what keeps this
    # from asserting against a port nothing listens on after an override.
    assert 'windows\\ports.ps1' in smoke, 'smoke must read the installed port config'
    for endpoint in '/api/manager/version', '/api/diagnostics/bundle':
        assert endpoint in smoke, f'smoke no longer asks about {endpoint}'
    assert 'Get-ScheduledTask' in smoke, 'smoke must verify start-at-logon registered'


def test_prereq_probe_refuses_the_microsoft_store_alias():
    """On a stock Windows 11 image 'python' is a stub, not an interpreter.

    %LOCALAPPDATA%\\Microsoft\\WindowsApps\\python.exe is on PATH out of the box and
    only prints "Python was not found; run without arguments to install from the
    Microsoft Store" before exiting 9009. A prereq check built on Get-Command
    accepts it, so -WithPrereqs never installs Python and windows\\setup.ps1 dies at
    'python -m venv failed' - reproduced on a clean Windows 11 26100 VM, and
    invisible to windows-latest CI, which ships a real Python.

    The bootstrap cannot dot-source (it runs before the package is unpacked), so
    it carries its own copy of the probe. This test is what keeps the two copies
    from drifting back apart.
    """
    prereqs = _read('windows', 'prereqs.ps1')
    boot = _read('windows', 'install-manager.ps1')
    setup = _read('windows', 'setup.ps1')
    for name, src in (('windows/prereqs.ps1', prereqs), ('windows/install-manager.ps1', boot)):
        assert 'Microsoft\\WindowsApps' in src, f'{name}: probe no longer rejects the Store alias path'
        assert 'Python was not found' in src, f'{name}: probe no longer checks what the stub prints'
        assert 'Test-NativeTool' in src, f'{name}: probe function renamed'
    # setup.ps1 uses the shared file rather than a second implementation.
    assert ". (Join-Path $PSScriptRoot 'prereqs.ps1')" in setup
    assert 'Get-UsablePython' in setup, 'setup.ps1 no longer runs the interpreter before using it'
    # No prereq list may go back to trusting a filename.
    assert "Get-Command $_ -ErrorAction SilentlyContinue" not in boot
    assert "'python', 'node', 'npm'" not in setup


def test_windows_command_lines_do_not_use_the_ie_engine():
    """`iwr https://... | iex` dies on current Windows before anything downloads.

    Windows PowerShell's Invoke-WebRequest renders through the Internet Explorer
    COM engine, and IE has been removed from current images: the documented
    install line failed with 'Object reference not set to an instance of an
    object' on the first windows-smoke run, on a machine that never got to fetch
    a byte. Command lines in live instructions must fetch with irm; prose about
    the old form (the ellipsis in the workflow comment, CHANGELOG history) is not
    a command and is not matched.
    """
    files = [('README.md',), ('windows', 'install-manager.ps1'),
             ('docs', 'windows-parity-plan.md'),
             ('.github', 'workflows', 'windows-smoke.yml'),
             ('.github', 'workflows', 'appimage.yml'),
             ('frontend', 'components', 'dashboard', 'model-access-panel.tsx')]
    for parts in files:
        src = _read(*parts)
        assert 'iwr https' not in src, f'{parts[0]}: still tells Windows users to use iwr'
        assert 'iex (irm' in src, f'{parts[0]}: no irm-based Windows line'


def test_windows_package_carries_the_commit_it_was_cut_from():
    """'Which build is this box running?' is the first question in every report,
    and a `git archive` install cannot answer it on its own: there is no .git in
    the package, so VERSION is all the install used to know. The workflow stamps
    BUILD_STAMP into the zip and the shape check refuses a package without it."""
    wf = _read('.github', 'workflows', 'windows-package.yml')
    assert 'zip -q dist/LLM-Manager-windows.zip BUILD_STAMP' in wf, 'zip is not stamped'
    assert "grep -E '^BUILD_STAMP$' names.txt" in wf, 'an unstamped package can still ship'
    # It must stay generated: a committed BUILD_STAMP would freeze one commit's
    # answer into every later release.
    ignore = _read('.gitignore').split('\n')
    assert 'BUILD_STAMP' in [l.strip() for l in ignore if not l.startswith('#')]


def test_the_dashboard_answers_which_build_it_is(monkeypatch, tmp_path):
    import json

    import app as backend

    stamp = tmp_path / 'BUILD_STAMP'
    stamp.write_text('abc1234-202612191605\n')
    monkeypatch.setattr(backend, 'BUILD_STAMP_FILE', stamp)
    assert backend._manager_build() == 'abc1234-202612191605'
    with backend.app.app_context():
        data = json.loads(backend.manager_version().get_data())
    assert data['build'] == 'abc1234-202612191605'

    # A source checkout has no stamp; that is a state, not a crash or a guess.
    monkeypatch.setattr(backend, 'BUILD_STAMP_FILE', tmp_path / 'absent')
    assert backend._manager_build() == ''
