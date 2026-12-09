"""Uninstallers must wipe everything their installer put down.

Regression for the Paiton leak (Dec 2026): uninstall_paiton removed only
containers; the 40 GB plugin image, the paiton-* cache volumes and the 37 GB
repo clone (whose model-cache holds downloaded weights) all stayed behind.
Same audit for radiance (image was kept). Static-source tests, in the style
of the other suites — the point is that the code KEEPS these calls, not that
a mock docker obeys them.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / 'installer.py').read_text(encoding='utf-8')


def _fn_src(name):
    m = re.search(rf'\ndef {name}\(.*?(?=\ndef )', SRC, re.S)
    assert m, f'{name} not found in installer.py'
    return m.group(0)


def test_paiton_uninstall_removes_containers_images_volumes_repo():
    src = _fn_src('uninstall_paiton')
    assert "docker', 'rm', '-f" in src, 'containers removed'
    assert "images', 'ghcr.io/eliovp/paiton-vllm-plugin', '-q'" in src, \
        'every tag AND digest-pinned copy of the plugin image must go (-q by id)'
    assert "'rmi'" in src, 'images removed'
    assert "volume', 'ls', '--filter', 'name=paiton" in src, 'cache volumes found'
    assert "'volume', 'rm'" in src, 'cache volumes removed'
    assert 'shutil.rmtree' in src, 'repo clone (with model-cache weights) removed'
    assert 'remove_repo=True' in src, 'repo removal is the default (full wipe)'


def test_paiton_repo_guarded_before_rmtree():
    # rmtree must be gated on the dir actually being a paiton checkout —
    # never delete an arbitrary path from a misconfigured platform.json.
    src = _fn_src('uninstall_paiton')
    i = src.index('shutil.rmtree')
    guard = src[:i]
    assert "paiton_vllm_plugin'" in guard, 'repo deletion requires the plugin package dir present'


def test_radiance_uninstall_removes_image_and_volumes():
    src = _fn_src('uninstall_radiance')
    assert "docker', 'rm', '-f" in src
    assert "'radiance' in repo" in src, \
        'must sweep every stilldeadcode/*radiance* image (current + legacy vllm-radiance)'
    assert "'rmi'" in src
    assert "'volume', 'rm'" in src


def test_paiton_endpoint_passes_remove_repo():
    app = (ROOT / 'app.py').read_text(encoding='utf-8')
    m = re.search(r"def uninstall_paiton_endpoint\(.*?\n\n", app, re.S)
    assert m and "remove_repo" in m.group(0), 'endpoint exposes the opt-out'


def test_paiton_and_radiance_uninstall_write_a_log():
    """The card shows 'Uninstalled: <date>' only when an uninstall_<kind> log
    exists. Paiton/Radiance/Strata have custom (non-generic) log patterns and
    their uninstallers returned without writing one, so the card kept showing
    the stale 'Installed:' date. Both endpoints now log + clear the status cache."""
    app = (ROOT / 'app.py').read_text(encoding='utf-8')
    for ep in ('uninstall_paiton_endpoint', 'uninstall_radiance_endpoint'):
        m = re.search(rf"def {ep}\(.*?\n\n", app, re.S)
        assert m, f'{ep} not found'
        assert '_write_uninstall_log' in m.group(0), f'{ep} logs the uninstall'
        assert '_INSTALLER_STATUS_CACHE.clear()' in m.group(0), \
            f'{ep} invalidates the cached status so badges flip without a reload'
    assert re.search(r'def _write_uninstall_log', SRC), 'helper exists'
    # the per-kind patterns must now match the uninstall_<kind>_<ts>.log name
    pats = re.search(r"_INSTALLER_LOG_PATTERNS = \{(.*?)\}", SRC, re.S).group(1)
    for kind in ('paiton', 'strata', 'radiance'):
        assert f'uninstall_{kind}' in pats, f'{kind} pattern misses uninstall log'


def test_radiance_container_filter_matches_real_names():
    """Containers are named radiance_<model> (underscore). The old
    name=radiance- (dash) filter matched NOTHING, so the leftover container
    pinned the image and 'uninstalled' Radiance still detected as installed."""
    assert "name=radiance'" in _fn_src('uninstall_radiance'), \
        'filter must be the bare "radiance" substring, not "radiance-"'
    assert "name=radiance-" not in SRC, 'no dash filter may remain anywhere'


def test_every_media_slug_can_show_uninstalled_date():
    """Every backend/frontend card's date line comes from
    latest_installer_log_times — so every uninstallable kind must be in
    _LAST_LOG_KINDS, or its card can never say 'Uninstalled:'."""
    m = re.search(r"_LAST_LOG_KINDS = \((.*?)\)", SRC, re.S)
    kinds = set(re.findall(r"'([a-z]+)'", m.group(1)))
    for slug in ('localai', 'litellm', 'invokeai', 'wangp', 'fugue', 'acestep',
                 'diffrhythm', 'musicgpt', 'sglang', 'tensorrt', 'koboldcpp',
                 'llamafile', 'basalt'):
        assert slug in kinds, f'{slug} missing from _LAST_LOG_KINDS'
    # frontend cards must agree (MEDIA_SLUGS drives updatedLine(s))
    fe = (ROOT / 'frontend' / 'components' / 'dashboard' / 'installer-section.tsx').read_text(encoding='utf-8')
    fem = re.search(r"const MEDIA_SLUGS = \[(.*?)\]", fe, re.S)
    for slug in re.findall(r"'([a-z]+)'", fem.group(1)):
        assert slug in kinds, f'{slug} on a frontend card but not in _LAST_LOG_KINDS'


def test_strata_container_filter_matches_service_names():
    """Dec 2026 audit: same class as the radiance bug. Service containers are
    strata_<slug> (underscore); the old name=strata- filter matched nothing,
    so containers survived, pinned the image (rmi failed silently) and
    detect_strata kept reporting Installed."""
    sh = (ROOT / 'scripts' / 'uninstall_strata.sh').read_text(encoding='utf-8')
    assert '--filter "name=strata" --format' in sh, 'bare "strata" substring filter for containers'
    assert 'name=strata-' not in sh.replace('name=strata-data', ''), \
        'the dash filter may only survive as the strata-data VOLUME filter'
    assert "name=strata-" not in _fn_src('detect_strata'), 'detect uses the same bare filter'


def test_strata_uninstall_removes_service_data_volumes():
    """loaders/strata.py creates strata-data-<key> per service; nothing removed
    them — they accumulated forever."""
    sh = (ROOT / 'scripts' / 'uninstall_strata.sh').read_text(encoding='utf-8')
    assert "volume' ls" in sh.replace('"', "'") or 'volume ls' in sh
    assert 'strata-data' in sh and 'volume rm' in sh


def test_paiton_filters_are_bare_everywhere():
    """paiton stop/uninstall/restart used name=paiton- (dash); Add-Service
    containers are paiton_<slug>. Same bug class as radiance/strata."""
    assert 'name=paiton-' not in SRC, 'dash filter must be gone from all three sites'
    assert SRC.count("name=paiton'") >= 3


def test_paiton_uninstall_removes_weight_caches_outside_repo():
    """install_paiton.sh downloads weights to ~/.cache/paiton-*; the repo rmtree
    never covered them, so a full uninstall still left tens of GB."""
    src = _fn_src('uninstall_paiton')
    assert "glob('paiton-*')" in src and '.cache' in src


def test_guidellm_and_vcc_are_routable_uninstall_kinds():
    """guidellm had a full uninstall branch but the route whitelist omitted it —
    the UI uninstall button could only ever 400. vcc had no reverse path at
    all (install leaves the plugin + context.engine=vcc)."""
    app = (ROOT / 'app.py').read_text(encoding='utf-8')
    m = re.search(r"def uninstall\(\).*?start_uninstall_job", app, re.S)
    assert m and "'guidellm'" in m.group(0) and "'vcc'" in m.group(0), \
        'uninstall whitelist must accept guidellm + vcc'
    m2 = re.search(r"def update_tool\(\).*?start_update_job", app, re.S)
    assert m2 and "'guidellm'" in m2.group(0), 'update whitelist must accept guidellm'
    src = _fn_src('start_uninstall_job')
    assert "kind == 'vcc'" in src and 'uninstall_vcc.sh' in src
    vsh = (ROOT / 'scripts' / 'uninstall_vcc.sh').read_text(encoding='utf-8')
    assert 'context.engine compressor' in vsh and 'plugins remove hermes-vcc-engine' in vsh, \
        'vcc uninstall must undo BOTH install artifacts'


def test_lmstudio_uninstall_removes_collector_unit_and_mcp_bridge():
    """install_lmstudio.sh enables lmstudio-metrics-collector.service and writes
    ~/.lmstudio/mcp.json; the old uninstall removed neither — the collector kept
    running after 'uninstall'."""
    sh = (ROOT / 'scripts' / 'uninstall_lmstudio.sh').read_text(encoding='utf-8')
    assert 'lmstudio-metrics-collector' in sh, 'unit stopped + unit file removed'
    assert 'disable --now' in sh and 'daemon-reload' in sh
    assert '.lmstudio/mcp.json' in sh, 'MCP bridge config removed'


def test_intel_uninstall_removes_livebench_checkout():
    """install_intel_venv.sh clones LiveBench + a venv under ~/.livebench;
    the old uninstall only removed ~/.eval-venv and left the rest."""
    sh = (ROOT / 'scripts' / 'uninstall_intel.sh').read_text(encoding='utf-8')
    assert '.livebench' in sh and 'rm -rf' in sh
