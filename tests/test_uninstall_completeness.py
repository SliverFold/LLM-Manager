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
    assert "images', 'stilldeadcode/radiance', '-q'" in src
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
