"""Friend setup script fetched by URL (0.5.567).

A friend standing at another machine cannot paste a 5 KB script, so the same
script is served at /api/fs/<slug>/<token>.ps1|.sh -- one line they can type.
These tests pin the two things that matter: the bytes are identical to what the
copy/paste dialog shows, and the path token is the ONLY credential (a caller
with no Manager password gets the script and nothing else)."""
import re

import app as appmod

SERVE = {'installed': True, 'serve_possible': True,
         'serve': [
             {'url': 'https://host.tailnet.ts.net:9443', 'port': '9443',
              'target': 'http://127.0.0.1:3000'},
             {'url': 'https://host.tailnet.ts.net:8443', 'port': '8443',
              'target': 'http://127.0.0.1:4000'}]}
REMOTE = {'REMOTE_ADDR': '100.96.135.90'}   # a tailnet peer, no Manager password


def _client(monkeypatch, tmp_path, net_key=True):
    monkeypatch.setattr(appmod, 'FRIENDS_FILE', tmp_path / 'friends.json')
    monkeypatch.setattr(appmod, '_ts_state', lambda force=False: dict(SERVE))
    monkeypatch.setattr(appmod, '_net_key_active', lambda: net_key)

    def fake(path, payload, method='POST'):
        assert path in ('/key/generate', '/key/delete'), path
        if path == '/key/delete':
            return {'deleted': True}, ''
        return {'key': 'sk-pal', 'key_info': {'token': 'tk-pal',
                'key_alias': payload['key_alias']}}, ''
    monkeypatch.setattr(appmod, '_litellm_admin_api', fake)
    return appmod.app.test_client()


def _mint(client, name='Ada Lovelace'):
    j = client.post('/api/model-access/friend', json={'name': name}).get_json()
    assert j['success'], j
    return j


def test_dl_token_is_typed_safe():
    tok = appmod._friend_dl_token()
    assert len(tok) == appmod.FRIEND_DL_LEN
    assert set(tok) <= set(appmod.FRIEND_DL_ALPHABET)
    # the alphabet excludes 0/o/1/l/i so a human can read it off a screen
    assert not (set(tok) & set('0o1li'))
    assert len({appmod._friend_dl_token() for _ in range(200)}) > 190


def test_mint_hands_back_both_fetch_urls(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    j = _mint(c)
    urls = j['dl_urls']
    assert set(urls) == {'windows', 'linux'}
    for kind, ext in (('windows', '.ps1'), ('linux', '.sh')):
        u = urls[kind]
        assert u.startswith('https://host.tailnet.ts.net:9443/api/fs/ada-lovelace/')
        assert u.endswith(ext)
        # only /api/* is forwarded by the Next front end, so the shape matters
        assert '/api/' in u
        assert re.search(r'/[a-z2-9]{10}\.(ps1|sh)$', u), u


def test_fetched_script_is_the_script_the_dialog_shows(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    j = _mint(c)
    slug = j['friend']['viking_user']
    for kind, plat, ext in (('windows', 'windows', '.ps1'), ('linux', 'linux', '.sh')):
        tok = j['dl_urls'][kind].rsplit('/', 1)[1][:-len(ext)]
        r = c.get(f'/api/fs/{slug}/{tok}{ext}', environ_base=REMOTE)
        assert r.status_code == 200, r.get_json()
        assert r.mimetype == 'text/plain'
        assert r.headers['Cache-Control'] == 'no-store', 'a key-bearing body must not cache'
        rows = appmod._friends_load()
        f = next(x for x in rows if x['viking_user'] == slug)
        host = appmod._serve_host_label(appmod.DASHBOARD_PORT)
        assert r.get_data() == appmod._friend_script_text(f, host, plat).encode()
        assert b'sk-pal' in r.get_data(), 'the minted key must be in the script'


def test_wrong_token_or_slug_or_extension_is_a_plain_404(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    j = _mint(c)
    slug = j['friend']['viking_user']
    tok = j['dl_urls']['windows'].rsplit('/', 1)[1][:-4]
    bad = ('x' + tok[1:]) if tok[0] != 'x' else ('y' + tok[1:])
    for url in (f'/api/fs/{slug}/{bad}.ps1',          # one character off
                f'/api/fs/{slug}/{tok}',              # no extension
                f'/api/fs/{slug}/{tok}.exe',          # unknown extension
                f'/api/fs/nobody/{tok}.ps1'):         # unknown friend
        r = c.get(url, environ_base=REMOTE)
        assert r.status_code == 404, url
        assert r.get_json() == {'success': False, 'message': 'not found'}


def test_revoking_the_friend_kills_the_link(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    j = _mint(c)
    url = j['dl_urls']['windows']
    fid = j['friend']['id']
    assert c.get(url, environ_base=REMOTE).status_code == 200
    assert c.post('/api/model-access/friend/revoke', json={'id': fid}).get_json()['success']
    assert c.get(url, environ_base=REMOTE).status_code == 404


def test_no_manager_password_still_fetches_the_script_but_nothing_else(monkeypatch, tmp_path):
    """The point of the URL: the friend has no Manager token. Scope matters --
    that same caller must stay out of every other /api route."""
    c = _client(monkeypatch, tmp_path, net_key=True)
    j = _mint(c)
    assert c.get(j['dl_urls']['linux'], environ_base=REMOTE).status_code == 200
    blocked = c.get('/api/model-access/friends', environ_base=REMOTE)
    assert blocked.status_code == 403 and 'password' in blocked.get_json()['message']


def test_cross_site_browser_fetch_still_blocked(monkeypatch, tmp_path):
    """The gate exemption must sit AFTER the Origin/Sec-Fetch walls, not replace
    them: a page on another site must not be able to read a friend's keys."""
    c = _client(monkeypatch, tmp_path, net_key=False)
    j = _mint(c)
    r = c.get(j['dl_urls']['windows'], headers={'Sec-Fetch-Site': 'cross-site'},
              environ_base=REMOTE)
    assert r.status_code == 403


def test_old_friend_gets_a_link_on_first_use(monkeypatch, tmp_path):
    c = _client(monkeypatch, tmp_path)
    j = _mint(c)
    rows = appmod._friends_load()
    for x in rows:
        x.pop('dl', None)
    appmod._friends_save(rows)                       # a pre-0.5.567 friend
    slug = j['friend']['viking_user']
    r = c.get(f'/api/fs/{slug}/abcdefghij.ps1', environ_base=REMOTE)
    assert r.status_code == 404                      # guessed token is refused
    tok = appmod._friends_load()[0]['dl']            # one was minted lazily
    assert len(tok) == appmod.FRIEND_DL_LEN
    assert c.get(f'/api/fs/{slug}/{tok}.ps1', environ_base=REMOTE).status_code == 200
