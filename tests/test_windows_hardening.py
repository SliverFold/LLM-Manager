"""Four Windows failure modes pinned without a Windows machine (both shards).

Each one is a place where the Windows path decided something important from a
signal that lies, and the lie only shows up on a desktop: the logon task's user
name, winget's exit code, a download nobody verified, and Viking's embedding
endpoint. So the assertions read the scripts and the dispatcher, not behaviour.
"""
import pathlib

import installer

REPO = pathlib.Path(__file__).resolve().parent.parent


def _read(rel):
    p = REPO / rel
    assert p.is_file(), p
    return p.read_text(encoding='utf-8')


def test_logon_task_registers_under_the_account_windows_knows():
    """$env:USERNAME is a truncated or mapped name on Microsoft-account and
    Azure-AD desktops: the task registers, reads as ready, and never fires."""
    text = _read('windows/setup.ps1')
    assert '[Security.Principal.WindowsIdentity]::GetCurrent().Name' in text
    for dead in ('-UserId $env:USERNAME', '-User $env:USERNAME'):
        assert dead not in text, dead

    # $settings was almost dropped by that same edit; the tasks still need it.
    assert 'New-ScheduledTaskSettingsSet' in text
    assert '-Settings $settings' in text


def test_autostart_survives_a_reboot_nobody_logged_in():
    """Interactive + AtLogOn is the desktop shape, and it is wrong for the box
    in the corner: after a cold reboot the Manager stayed down until someone
    walked up and signed in, while its whole purpose is answering the LAN. The
    tasks now ask for a boot trigger and a logon type that needs no session,
    with the old shape kept as a fallback - S4U needs the batch-logon right,
    and this installer promises to need no administrator rights, so a standard
    account must still get a working install rather than an exception."""
    text = _read('windows/setup.ps1')
    assert 'New-ScheduledTaskTrigger -AtStartup' in text
    assert "'S4U'" in text
    assert '-Trigger $triggers' in text, 'triggers must be passed as a set'
    assert '-NoBootStart' in text, 'no way back to the logon-only shape'
    # The fallback is chosen deliberately, not by an unhandled exception: only
    # the S4U attempt may be swallowed.
    assert "if ($lt -ne 'S4U') { throw }" in text
    assert 'Log on as a batch job' in text, 'the fallback needs a reason a user can act on'


def test_long_paths_are_called_out_before_the_build_fails_on_them():
    """node_modules passes 260 characters; the CreateFile error that results
    never mentions the limit, so the script says it up front."""
    text = _read('windows/setup.ps1')
    assert 'LongPathsEnabled' in text
    # inside step 2, i.e. before the task step that follows a built frontend
    assert text.find('LongPathsEnabled') < text.find('[3/4]')


def test_winget_presence_reads_the_table_not_the_exit_code():
    """winget list can exit 0 while printing 'No installed package found'; that
    single boolean chooses install, upgrade or 'already there'."""
    text = _read('scripts/windows/install_winget.ps1')
    assert 'Out-String' in text
    assert '[regex]::Escape($Id)' in text
    assert '& winget list @common | Out-Null' not in text


def test_basalt_downloads_are_checksum_verified_on_both_platforms():
    """A truncated or swapped archive installs cleanly under a size floor and
    fails at launch. Upstream's release.json carries a sha256 per asset."""
    sh = _read('scripts/install_basalt.sh')
    assert 'release.json' in sh and 'sha256sum' in sh
    assert 'checksum mismatch' in sh
    assert 'unverified archive' in sh
    ps1 = _read('scripts/windows/install_basalt.ps1')
    assert 'release.json' in ps1 and 'Get-FileHash' in ps1
    assert 'checksum mismatch' in ps1
    assert 'unverified archive' in ps1


def test_windows_viking_has_no_silent_embedding_default():
    """llama-cpp-python publishes no Windows wheel, so the old default wrote an
    ov.conf whose embedding pointed at a port nothing listens on: the install
    finished and the first memory write failed. Now the endpoint is stated, or
    the local default is probed, or the script stops and names both options."""
    text = _read('scripts/windows/install_openviking.ps1')
    assert "[string]$EmbedApiBase = ''" in text
    assert 'no embedding endpoint' in text
    assert '$answered' in text
    # the local embedder is still an explicit opt-in, never the fallback
    assert '-LocalEmbed' in text
    # ... and opting into it without naming an address must still land on the
    # port it is about to start on, not write an empty api_base
    i = text.find('if ($LocalEmbed) {')
    assert i > -1 and '$EmbedApiBase = $embedDefault' in text[i:i + 240], text[i:i + 240]


def test_card_embedding_choice_reaches_the_script():
    cmd = installer._windows_job_cmd(
        'openviking',
        {'embed_api_base': 'http://10.0.0.5:8091/v1', 'local_embed': True},
        'install')
    assert cmd[cmd.index('-EmbedApiBase') + 1] == 'http://10.0.0.5:8091/v1'
    assert '-LocalEmbed' in cmd
    # and saying nothing stays saying nothing: the script decides, we do not
    bare = installer._windows_job_cmd('openviking', {}, 'install')
    assert '-EmbedApiBase' not in bare and '-LocalEmbed' not in bare


def test_localai_gallery_asked_the_posix_data_home_only(tmp_path, monkeypatch):
    """The gallery tell is a <name>.yaml in LocalAI's data home. On Windows that
    is %LOCALAPPDATA%, which the POSIX path never found -- so a downloaded
    gallery model read 'not downloaded' next to its own file."""
    monkeypatch.setattr(installer, 'media_hub_rebuild_throttled', lambda: None)
    monkeypatch.setattr(installer, '_media_file_index', lambda: {})
    monkeypatch.setitem(installer.MEDIA_MODELS, 'localai', {
        'g': {'name': 'G', 'kind': 'text', 'size': 0, 'gallery': 'phi-2'},
    })
    models = tmp_path / 'localai'
    monkeypatch.setattr(installer, 'media_models_dir', lambda slug: str(models))
    win = tmp_path / 'appdata'
    (win / 'local-ai' / 'models').mkdir(parents=True)
    (win / 'local-ai' / 'models' / 'phi-2.yaml').write_text('name: phi-2\n')
    monkeypatch.setenv('LOCALAPPDATA', str(win))

    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', True)
    got = installer.list_media_models('localai')['models']
    assert [m['downloaded'] for m in got] == [True], got

    # POSIX keeps its own answer: the Windows data home is not consulted there.
    monkeypatch.setattr(installer.pc, 'IS_WINDOWS', False)
    got = installer.list_media_models('localai')['models']
    assert [m['downloaded'] for m in got] == [False], got


def test_native_exit_codes_never_come_back_through_the_output_stream():
    """A PowerShell function's return value IS its output stream, so a helper that
    runs npm and returns LASTEXITCODE yields npm's own lines plus the code. A caller
    comparing that against 0 with -ne gets array FILTERING, not a comparison: any
    non-empty result is true, so a command that prints to stdout always "failed".
    setup.ps1 did exactly this, and a clean Windows 11 VM reported
    'npm install failed (exit  up to date in 469ms 0)' for an install that had just
    succeeded -- while the silent 'python -m venv' step passed by accident. The exit
    code now leaves the helper in $script:NATIVE_RC and no caller captures the call."""
    text = _read('windows/setup.ps1')
    assert '$script:NATIVE_RC = $LASTEXITCODE' in text
    assert '$script:NATIVE_RC -ne 0' in text
    for trap in ('return $LASTEXITCODE', 'if ((Invoke-Native', '= Invoke-Native'):
        assert trap not in text, trap
