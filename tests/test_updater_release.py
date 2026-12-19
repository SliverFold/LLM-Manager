"""/api/updater/check's release shape — the answer an AppImage or an unpacked
Windows package gets when there is no git checkout to compare against.

Pure state: no network. The live shape of GitHub's payload (tag_name, assets
carrying the `label` the release workflows stamp, browser_download_url) is
reproduced by hand, and the auth-free redirect fallback is pinned because that
path is what saves the check when api.github.com 403s from a residential IP.
"""
import app


class _Resp:
    """Stands in for urlopen's context manager; optional geturl() for the
    redirect fallback."""

    def __init__(self, payload=None, url=''):
        self._payload = payload
        self._url = url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        import json
        return json.dumps(self._payload).encode()

    def geturl(self):
        if not self._url:
            raise AttributeError('no url')
        return self._url


def _stub_urlopen(monkeypatch, responses):
    """responses: list of _Resp / Exception, consumed per call."""
    calls = []

    def fake(req, timeout=None):
        calls.append(getattr(req, 'full_url', str(req)))
        r = responses[len(calls) - 1] if len(calls) <= len(responses) else Exception('extra call')
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(app.urllib.request, 'urlopen', fake)
    return calls


def setup_function(_):
    app._release_cache.update({'at': 0.0, 'data': None})


def test_version_tuple_accepts_tag_and_bare_forms():
    assert app._version_tuple('v0.5.572') == (0, 5, 572)
    assert app._version_tuple('0.5.571') == (0, 5, 571)
    assert app._version_tuple('0.5') == (0, 5)
    assert app._version_tuple('nightly') == ()


def test_release_repo_prefers_this_checkouts_origin(monkeypatch):
    for url, want in [('https://github.com/Someone/Fork.git', 'Someone/Fork'),
                      ('git@github.com:Someone/Fork.git', 'Someone/Fork'),
                      ('https://github.com/Someone/Fork', 'Someone/Fork')]:
        monkeypatch.setattr(app, '_git', lambda a, timeout=30, _u=url: (True, _u))
        assert app._release_repo() == want
    # No origin (the AppImage payload): the baked slug.
    monkeypatch.setattr(app, '_git', lambda a, timeout=30: (False, 'not a git repository'))
    assert app._release_repo() == app.RELEASE_REPO


def test_release_latest_reads_assets_and_their_platform_labels(monkeypatch):
    payload = {
        'tag_name': 'v0.6.0',
        'name': 'v0.6.0',
        'published_at': '2026-12-18T01:07:40Z',
        'html_url': 'https://github.com/SliverFold/LLM-Manager/releases/tag/v0.6.0',
        'body': '### AppImage — Linux\n- thing\n### Windows\n- thing',
        'assets': [
            {'name': 'LLM-Manager-x86_64.AppImage', 'label': 'Linux - portable AppImage',
             'size': 132602360,
             'browser_download_url': 'https://github.com/x/LLM-Manager-x86_64.AppImage'},
            {'name': 'install-manager.ps1', 'label': 'Windows - one-line installer (run this)',
             'size': 4096, 'browser_download_url': 'https://github.com/x/install-manager.ps1'},
            {'name': '', 'size': 1},  # junk row must not reach the UI
        ],
    }
    calls = _stub_urlopen(monkeypatch, [_Resp(payload)])
    data, err = app._release_latest(force=True)
    assert err is None and calls == [f'https://api.github.com/repos/{app.RELEASE_REPO}/releases/latest']
    assert data['tag'] == 'v0.6.0' and data['version'] == '0.6.0'
    assert data['date'] == '2026-12-18'
    assert [a['name'] for a in data['assets']] == ['LLM-Manager-x86_64.AppImage',
                                                   'install-manager.ps1']
    assert data['assets'][0]['label'].startswith('Linux')
    assert data['assets'][1]['label'].startswith('Windows')
    assert data['assets'][0]['size'] == 132602360


def test_release_latest_falls_back_to_the_auth_free_redirect(monkeypatch):
    calls = _stub_urlopen(monkeypatch, [
        Exception("HTTP Error 403: rate limit exceeded"),
        _Resp(url='https://github.com/SliverFold/LLM-Manager/releases/tag/v0.6.1'),
    ])
    data, err = app._release_latest(force=True)
    assert err is None
    assert data['tag'] == 'v0.6.1' and data['version'] == '0.6.1'
    assert data['assets'] == []  # the redirect gives a tag, not the asset list
    assert calls[1] == f'https://github.com/{app.RELEASE_REPO}/releases/latest'


def test_release_latest_reports_unreachable_github_instead_of_raising(monkeypatch):
    _stub_urlopen(monkeypatch, [Exception('no route to host'), Exception('timed out')])
    data, err = app._release_latest(force=True)
    assert data is None and 'not reachable' in err


def test_release_latest_is_cached_until_forced(monkeypatch):
    payload = {'tag_name': 'v0.6.2', 'assets': []}
    calls = _stub_urlopen(monkeypatch, [_Resp(payload), _Resp(payload)])
    app._release_latest(force=True)
    app._release_latest()
    app._release_latest()
    assert len(calls) == 1
    app._release_latest(force=True)
    assert len(calls) == 2


def test_check_endpoint_answers_the_release_shape_without_git(monkeypatch):
    payload = {'tag_name': 'v0.6.3', 'name': 'v0.6.3', 'published_at': '2026-12-19T00:00:00Z',
               'html_url': 'https://github.com/x/tag/v0.6.3', 'body': '',
               'assets': [{'name': 'LLM-Manager-x86_64.AppImage', 'label': 'Linux',
                           'size': 1, 'browser_download_url': 'https://github.com/x/a.AppImage'}]}
    _stub_urlopen(monkeypatch, [_Resp(payload)])
    cur = app._manager_version()
    c = app.app.test_client()
    d = c.get('/api/updater/check?shape=release&force=1').get_json()
    assert d['success'] and d['shape'] == 'release'
    assert d['version'] == cur
    assert d['latest']['tag'] == 'v0.6.3'
    # A tag that is not newer than the running version must not nag.
    assert d['up_to_date'] is (app._version_tuple('0.6.3') <= app._version_tuple(cur))
    assert d['latest']['assets'][0]['label'] == 'Linux'


def test_check_endpoint_release_failure_is_a_502_not_a_crash(monkeypatch):
    _stub_urlopen(monkeypatch, [Exception('down'), Exception('down')])
    d = app.app.test_client().get('/api/updater/check?shape=release&force=1')
    assert d.status_code == 502
    body = d.get_json()
    assert body['success'] is False and body['shape'] == 'release' and 'not reachable' in body['message']


# ------------------------------------------- release-shape installs (Windows)
# install-manager.ps1 unpacks a `git archive` zip: no .git anywhere, and git
# itself is not a dependency of the install. Every git-backed answer must
# degrade to a refusal, never to git's error text wearing the shape of data.

_NO_GIT = "[WinError 2] The system cannot find the file specified: 'git'"


def _no_git(monkeypatch):
    def fake(args, timeout=30):
        return False, _NO_GIT
    monkeypatch.setattr(app, '_git', fake)


def test_is_git_checkout_tracks_git_availability(monkeypatch):
    _no_git(monkeypatch)
    assert app._is_git_checkout() is False
    monkeypatch.setattr(app, '_git', lambda args, timeout=30: (True, '.git'))
    assert app._is_git_checkout() is True


def test_rollback_info_never_reports_an_error_as_a_commit(monkeypatch):
    import json
    _no_git(monkeypatch)
    d = app.app.test_client().get('/api/updater/rollback-info').get_json()
    assert d['success'] and d['available'] is False and d['target'] is None
    assert d['commit'] is None, d
    assert d['git_checkout'] is False
    assert 'WinError' not in json.dumps(d)


def test_rollback_refuses_a_non_git_install_in_words(monkeypatch):
    _no_git(monkeypatch)
    r = app.app.test_client().post('/api/updater/rollback')
    assert r.status_code == 400
    msg = r.get_json()['message']
    assert 'not a git checkout' in msg and 'install-manager.ps1' in msg
    assert 'WinError' not in msg


def test_apply_refuses_a_non_git_install_before_touching_anything(monkeypatch):
    """The action path has to answer the way rollback does. Measured on a real
    Windows install (no .git, no git on PATH) before this guard: a POST here
    wrote a settings snapshot and then answered 'git pull failed (fast-forward
    only): [WinError 2] The system cannot find the file specified' — the one
    updater message a release install was still allowed to show."""
    _no_git(monkeypatch)
    snapshots = []
    monkeypatch.setattr(app, 'make_stack_backup', lambda *a, **k: snapshots.append(a))
    r = app.app.test_client().post('/api/updater/apply', json={})
    assert r.status_code == 400
    msg = r.get_json()['message']
    assert 'not a git checkout' in msg and 'install-manager.ps1' in msg
    assert 'WinError' not in msg
    assert snapshots == [], 'a snapshot for a pull that can never run'


def test_manager_version_is_one_line_even_though_version_file_is_two():
    """VERSION line 2 is the release date. The peer wire (hello/services) and
    the updater both read line 1; announcing two lines made two Managers of the
    same build look like different builds."""
    v = app._manager_version()
    assert v and '\n' not in v and v == v.strip()
