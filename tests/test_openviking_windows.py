"""OpenViking on Windows: memory installs there, and runs as the Manager's child.

Why these are pinned: the card's install button is generated from
WIN_INSTALLER_KINDS and the command it runs comes from _windows_job_cmd. A kind in
that list with no script -- or a flag renamed on one side only -- installs nothing
and exits 0, so the job log is the only place that would say so. The second half is
the cross-platform contract: one request body, two dispatchers, and the same
params have to mean the same thing on both machines.
"""
import os
from pathlib import Path

import installer
import platform_compat as pc

REPO = Path(__file__).resolve().parents[1]


def test_kind_is_windows_installable():
    assert 'openviking' in installer.WIN_INSTALLER_KINDS
    assert installer._windows_job_cmd('openviking', {}, 'install') is not None
    assert installer._windows_job_cmd('openviking', {}, 'uninstall') is not None
    # the sentence shown when a kind is refused no longer claims this one is missing
    assert 'openviking' not in installer.WINDOWS_UNPORTED_WHY


def test_windows_job_cmd_points_at_scripts_that_exist():
    for op in ('install', 'uninstall'):
        cmd = installer._windows_job_cmd('openviking', {'profile': 'work'}, op)
        script = next(a for a in cmd if a.endswith('.ps1'))
        assert script.endswith(f'{op}_openviking.ps1'), cmd
        assert os.path.isfile(script), script


def test_job_params_arrive_as_script_flags():
    ins = installer._windows_job_cmd('openviking', {
        'profile': 'work',
        'vlm_api_base': 'http://10.0.0.2:8000/v1',
        'vlm_model': 'Qwen3.8'}, 'install')
    for flag, value in (('-ProfileId', 'work'),
                        ('-VlmApiBase', 'http://10.0.0.2:8000/v1'),
                        ('-VlmModel', 'Qwen3.8')):
        assert flag in ins, ins
        assert ins[ins.index(flag) + 1] == value, ins
    removed = installer._windows_job_cmd('openviking', {'remove_workspace': True}, 'uninstall')
    assert '-RemoveWorkspace' in removed
    # the memory data is only deleted when the card said so
    assert '-RemoveWorkspace' not in installer._windows_job_cmd('openviking', {}, 'uninstall')


def _params():
    return {'profile': 'work',
            'vlm_api_base': 'http://10.0.0.2:8000/v1',
            'vlm_model': 'Qwen3.8'}


def test_the_windows_dispatcher_carries_the_same_params(monkeypatch):
    """The Windows branch is driven here rather than skipped on Linux: the click,
    the request body and this function are shared, and a flag renamed on one side
    only installs nothing while the job log smiles."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    cmd = installer._build_install_cmd('openviking', _params())
    want = pc.script_argv(str(installer.WIN_SCRIPTS_DIR / 'install_openviking.ps1'))
    assert cmd[:len(want)] == want, cmd
    joined = ' '.join(cmd)
    for flag, value in (('-ProfileId', 'work'),
                        ('-VlmApiBase', 'http://10.0.0.2:8000/v1'),
                        ('-VlmModel', 'Qwen3.8')):
        assert f'{flag} {value}' in joined, cmd
    # an empty profile means "no wiring", not "wire an empty id"
    assert '-ProfileId' not in ' '.join(installer._build_install_cmd('openviking', {}))


def test_the_posix_dispatcher_carries_the_same_params(monkeypatch):
    """The other half of the contract: vlm_api_base/vlm_model are the script's
    $2/$3, so one request body means the same thing on both machines."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', False)
    cmd = installer._build_install_cmd('openviking', _params())
    assert cmd[0] == 'bash' and cmd[1].endswith('install_openviking.sh'), cmd
    assert cmd[2] == 'work'
    assert cmd[3:] == ['http://10.0.0.2:8000/v1', 'Qwen3.8'], cmd
    # and with no params the script's own defaults still apply
    assert installer._build_install_cmd('openviking', {}) == [
        'bash', str(installer.SCRIPTS_DIR / 'install_openviking.sh'), '']


def test_scripts_honor_the_flags_the_dispatcher_passes():
    """A switch renamed on one side parses fine on the other and does nothing: the
    job still reports success. So the PARAMETERS the scripts declare are asserted
    by name ($OvHome, not '-OvHome', so the usage comment cannot satisfy it)."""
    wanted = {'install_openviking.ps1': ['$OvHome', '$ProfileId', '$VlmApiBase',
                                         '$VlmModel', '$DryRun'],
              'uninstall_openviking.ps1': ['$OvHome', '$ProfileId', '$RemoveWorkspace']}
    for name, flags in wanted.items():
        text = (installer.WIN_SCRIPTS_DIR / name).read_text(encoding='utf-8')
        for flag in flags:
            assert flag in text, f'{name} never declares {flag}'


def test_the_windows_install_creates_no_service():
    """Deliberate: on Windows the owner is the Manager, so a Windows service or a
    second logon task would be a second owner starting behind the card. Viking
    starts when the Manager's existing logon task starts it."""
    for name in ('install_openviking.ps1', 'uninstall_openviking.ps1'):
        text = (installer.WIN_SCRIPTS_DIR / name).read_text(encoding='utf-8').lower()
        for banned in ('new-service', 'sc.exe create', 'schtasks /create',
                       'register-scheduledtask'):
            assert banned not in text, f'{name} mentions {banned}'


def test_configs_are_written_without_a_bom():
    """Found on the first real Windows install: PowerShell 5.1's `-Encoding UTF8`
    writes a byte-order mark, the RAGFS Rust binding refuses an ov.conf that
    starts with one, and the server dies in storage init behind a swallowed
    RuntimeError -- everything BEFORE storage (auth, studio, version check)
    passes, so the install job is the only honest witness. Configs must be
    written BOM-free, and a re-run must heal the BOM an older script left."""
    text = (installer.WIN_SCRIPTS_DIR / 'install_openviking.ps1').read_text(encoding='utf-8')
    for banned in ('Set-Content -Path $conf', 'Set-Content -Path $cliConf'):
        assert banned not in text, f'writes a BOM: {banned}'
    assert '[System.IO.File]::WriteAllText($conf' in text
    assert '[System.IO.File]::WriteAllText($cliConf' in text
    assert 'Stripping UTF-8 BOM' in text


def test_embed_endpoint_is_a_job_param_not_only_a_hand_flag():
    """Windows cannot build the local embedder (llama-cpp-python ships no win
    wheel without a C++ toolchain), so the card's job body is the ONLY way an
    embedding endpoint reaches the script. If this mapping regresses, every
    Windows OV install dies at the endpoint question."""
    cmd = installer._windows_job_cmd('openviking',
                                     {'embed_api_base': 'http://10.66.0.1:8091/v1'},
                                     'install')
    assert '-EmbedApiBase' in cmd
    assert cmd[cmd.index('-EmbedApiBase') + 1] == 'http://10.66.0.1:8091/v1'


def test_vlm_and_embed_keys_are_job_params():
    """First Windows E2E proved a keyed VLM endpoint makes a silent-dead memory
    stack: conf ships api_key='***', every summary queues with no error and
    every find answers zero results. The key must be passable end to end."""
    cmd = installer._windows_job_cmd(
        'openviking',
        {'vlm_api_base': 'http://10.66.0.1:8080/v1', 'vlm_model': 'm',
         'vlm_api_key': 'K1', 'embed_api_key': 'K2'},
        'install')
    assert cmd[cmd.index('-VlmApiKey') + 1] == 'K1'
    assert cmd[cmd.index('-EmbedApiKey') + 1] == 'K2'


def test_installers_probe_the_vlm_endpoint_loudly():
    """A dead VLM is the documented silent failure (100% zero-result rate, no
    queue errors): install must FAIL on key rejection (401/403) and only WARN
    when the endpoint is merely down. Same rule on both platforms."""
    ps = (REPO / 'scripts' / 'windows' / 'install_openviking.ps1').read_text(encoding='utf-8')
    sh = (REPO / 'scripts' / 'install_openviking.sh').read_text(encoding='utf-8')
    for text in (ps, sh):
        assert 'REJECTED the configured key' in text
        assert '/models' in text
    assert 'Probe-Endpoint' in ps
    assert 'VLM_PROBE' in sh


def test_hermes_lookup_covers_the_official_windows_home():
    """install.ps1 / MSIX put hermes in %LOCALAPPDATA%\\hermes\\bin, and a service
    or ssh session keeps the PRE-install PATH -- so enumerating homes is not
    optional, Get-Command 'hermes' alone finds nothing right after the CLI is
    installed. Both directions must look: wire AND unwire."""
    inst = (REPO / 'scripts' / 'windows' / 'install_openviking.ps1').read_text(encoding='utf-8')
    unw = (REPO / 'scripts' / 'windows' / 'uninstall_openviking.ps1').read_text(encoding='utf-8')
    for text in (inst, unw):
        assert "hermes\\bin\\hermes.exe" in text
        assert 'LOCALAPPDATA' in text
    # ...and the profile HOME itself: Windows Hermes keeps config.yaml in
    # %LOCALAPPDATA%\hermes, not ~/.hermes (verified on a real 1.0.7 install).
    for text in (inst, unw):
        assert "hermes\\config.yaml" in text


def test_hermes_root_windows_layout(tmp_path, monkeypatch):
    """A Windows Hermes lives at %LOCALAPPDATA%\\hermes, NOT ~/.hermes
    (confirmed against a 1.0.7 install.ps1 box). hermes_root() is the one
    seam every profile site reads — if it regresses, the OV card's installed
    state, profile dropdown and Update All targeting all silently go false."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.delenv('HERMES_HOME', raising=False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    lad = tmp_path / 'AppData' / 'Local'
    monkeypatch.setenv('LOCALAPPDATA', str(lad))
    # Nothing installed at LOCALAPPDATA -> POSIX-shaped fallback, no crash.
    assert installer.hermes_root() == tmp_path / '.hermes'
    # A real home (config.yaml present) wins.
    real = lad / 'hermes'
    real.mkdir(parents=True)
    (real / 'config.yaml').write_text('model:\n', encoding='utf-8')
    assert installer.hermes_root() == real
    # HERMES_HOME always overrides (the test/odd-install seam).
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'custom'))
    assert installer.hermes_root() == tmp_path / 'custom'


def test_profile_sites_follow_windows_root(tmp_path, monkeypatch):
    """Profile resolution AND the OV profile enumeration must come from the
    Windows home — the guest bug this pins: OV showed installed=False to
    Update All while the card had just installed it, because detection kept
    looking under ~/.hermes."""
    monkeypatch.setattr(pc, 'IS_WINDOWS', True)
    monkeypatch.delenv('HERMES_HOME', raising=False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    lad = tmp_path / 'AppData' / 'Local'
    monkeypatch.setenv('LOCALAPPDATA', str(lad))
    root = lad / 'hermes'
    prof = root / 'profiles' / 'work'
    (prof / 'plugins' / 'openviking').mkdir(parents=True)
    (root / 'config.yaml').write_text('model:\n', encoding='utf-8')
    (prof / 'config.yaml').write_text("memory:\n  provider: openviking\n",
                                      encoding='utf-8')
    (prof / 'plugins' / 'openviking' / '__init__.py').write_text('', encoding='utf-8')

    home, name = installer._hermes_profile_home('work')
    assert home == prof and name == 'work'

    profs = {p['id']: p for p in installer.detect_openviking_profiles()}
    assert 'work' in profs, profs
    assert profs['work']['plugin'] and profs['work']['configured']


def test_ov_update_rerun_inherits_existing_conf():
    """Update All re-runs install_openviking.ps1 with NO params. Without
    reading the kept ov.conf back, the re-run hard-stops on 'no embedding
    endpoint' (witnessed on the guest) and the VLM probe would use POSIX
    defaults (:8000/'Qwen3.8') plus the 'local' key default — wrong on a
    real Windows home. Param-free runs inherit; explicit -Vlm*/-Embed*
    args still win via PSBoundParameters."""
    s = (REPO / 'scripts' / 'windows' / 'install_openviking.ps1').read_text(
        encoding='utf-8')
    assert 'reusing $EmbedApiBase from existing ov.conf' in s
    assert "PSBoundParameters.ContainsKey('VlmApiBase')" in s
    assert "PSBoundParameters.ContainsKey('VlmApiKey')" in s
    # The hard stop must stay for the case it guards: nothing stated AND
    # no previous conf.
    assert 'no embedding endpoint: pass -EmbedApiBase' in s
