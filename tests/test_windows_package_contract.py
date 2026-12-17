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
