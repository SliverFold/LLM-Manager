"""I.3 (updater write side): apply + rollback answered by the Rust shell.

The keystone of docs/flask-retirement-plan.md — after this phase an update of
the install no longer needs a Python process to pull, bump, rebuild and
restart itself. Oracle = the real app.py `updater_apply` / `updater_rollback`
called in a Flask request context; shell = the release binary with
MANAGER_REPO_DIR pointed at a fixture checkout.

Determinism (nothing here touches the network or a real unit):
  * git: a local bare 'origin' inside the fixture; commit A checked out,
    commit B pushed, so `git pull --ff-only origin main` is a real
    fast-forward. Commit identity/date pinned via env; no global gitconfig.
  * dashboard build: a stub frontend/build.sh that prints $PWD and writes
    out/index.html — the exit code and output are what the response reports.
  * restart: MANAGER_RESTART_UNITS (honoured by BOTH engines now —
    app.py `_updater_units`, updater_write.rs `restart_units`) names a unit
    that does not exist, so both take the confirmed-failure arm and the
    response carries the same 'exit 5 ... not found' detail. Neither engine
    can restart the live backend from a test.
  * snapshots: stack-*-pre-update / -pre-rollback land in the fixture's
    backups dir; timestamps are normalized, member lists compared exactly.

Compared per phase: the HTTP status + JSON body of apply and of rollback, and
the resulting fixture state (HEAD sha, VERSION bytes, update_history.json,
last_restart.log, backup names + members, cfg file contents, working tree).

The fixtures are separate roots, so each engine runs the identical sequence
apply -> rollback against an identical starting tree.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_i3.py
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from test_shell_parity_phase_g6 import FakeBackend, Shell, REPO  # noqa: E402
import app as appmod  # noqa: E402

BUILD_SH = """#!/bin/bash
echo "stub build ok"
mkdir -p out
echo built > out/index.html
"""

NOOP_UNIT = "parity-noop-unit.service"

GIT_ENV = {
    'GIT_AUTHOR_NAME': 'parity', 'GIT_AUTHOR_EMAIL': 'parity@example.invalid',
    'GIT_COMMITTER_NAME': 'parity', 'GIT_COMMITTER_EMAIL': 'parity@example.invalid',
    # Pinned clock: the fixture's commit SHAs must match across runs.
    'GIT_AUTHOR_DATE': '2027-01-01T00:00:00 +0000',
    'GIT_COMMITTER_DATE': '2027-01-01T00:00:00 +0000',
    'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull,
}


def git(cwd, *args):
    env = dict(os.environ)
    env.update(GIT_ENV)
    r = subprocess.run(['git', '-C', str(cwd), *args], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, f'git {args} failed: {r.stderr}'
    return r.stdout.strip()


def build_fixture(root: Path):
    """origin.git (bare) + repo (at commit A, remote has B) + cfg + home.

    `repo` doubles as the ORACLE's `Path(__file__).parent`: app.py's
    `_backup_targets` / `_backup_arc` (l.8190 / l.8199) resolve the snapshot's
    repo half from app.py's own location, not from REPO_DIR — in production
    those are the same directory, and run_oracle patches `app.__file__` so
    the fixture keeps that identity. cfg stays OUTSIDE the repo, exactly like
    the live LLM_MANAGER_CONFIG_DIR, which is what makes members carry the
    'config/' prefix on both sides.
    """
    origin, repo = root / 'origin.git', root / 'repo'
    cfg, home = root / 'cfg', root / 'home'
    (repo / 'scripts' / 'generated').mkdir(parents=True)
    cfg.mkdir(parents=True)
    (cfg / 'keys').mkdir(parents=True)
    home.mkdir(parents=True)
    origin.mkdir(parents=True)

    git(root, 'init', '--bare', '-b', 'main', str(origin))
    git(root, 'init', '-b', 'main', str(repo))
    (repo / 'VERSION').write_text('0.9.0\n2027-01-01\n', encoding='utf-8')
    (repo / 'app.txt').write_text('version one\n', encoding='utf-8')
    (repo / 'frontend').mkdir()
    build = repo / 'frontend' / 'build.sh'
    build.write_text(BUILD_SH, encoding='utf-8')
    build.chmod(0o755)
    script = repo / 'scripts' / 'generated' / 'mgr_card_a_start.sh'
    script.write_text('#!/bin/bash\necho start card_a\n', encoding='utf-8')
    script.chmod(0o755)

    (cfg / 'services.json').write_text(json.dumps(
        {'card_a': {'name': 'Card A', 'kind': 'llama_cpp'}}, indent=2),
        encoding='utf-8')
    (cfg / 'settings.json').write_text(json.dumps({'theme': 'dark'}, indent=2),
                                       encoding='utf-8')
    (cfg / 'model_chat_order.json').write_text(json.dumps({'card_a': 0}),
                                               encoding='utf-8')
    # Secrets: never a snapshot member (app.py l.10442).
    (cfg / 'keys' / 'card_a.key').write_text('super-secret', encoding='utf-8')

    git(repo, 'add', '-A')
    git(repo, 'commit', '-m', 'commit A')
    git(repo, 'remote', 'add', 'origin', str(origin))
    git(repo, 'push', '-u', 'origin', 'main')

    # Commit B lives only on origin: apply fast-forwards to it, rollback
    # resets back to A.
    work = root / 'work'
    git(root, 'clone', '-q', '-b', 'main', str(repo), str(work))
    # The clone's 'origin' is `repo` itself; repoint it at the bare so the
    # push lands where `repo` will later pull from.
    git(work, 'remote', 'set-url', 'origin', str(origin))
    (work / 'app.txt').write_text('version two\n', encoding='utf-8')
    git(work, 'add', '-A')
    git(work, 'commit', '-m', 'commit B')
    git(work, 'push', '-q', 'origin', 'main')
    sha_a = git(repo, 'rev-parse', 'HEAD')
    sha_b = git(work, 'rev-parse', 'HEAD')
    return {'root': root, 'repo': repo, 'cfg': cfg, 'home': home,
            'sha_a': sha_a, 'sha_b': sha_b}


def view_result(result):
    """Flask view return shapes -> (json, status)."""
    if isinstance(result, tuple):
        resp, status = result
        return resp.get_json(), status
    return result.get_json(), result.status_code


def run_oracle(fx):
    saved = {k: getattr(appmod, k) for k in
             ('REPO_DIR', 'VERSION_FILE', 'CONFIG_DIR', 'BACKUP_DIR',
              'UPDATE_HISTORY_FILE', '__file__')}
    os.environ['MANAGER_RESTART_UNITS'] = NOOP_UNIT
    try:
        appmod.REPO_DIR = fx['repo']
        appmod.VERSION_FILE = fx['repo'] / 'VERSION'
        appmod.CONFIG_DIR = fx['cfg']
        appmod.BACKUP_DIR = fx['cfg'] / 'backups'
        appmod.UPDATE_HISTORY_FILE = fx['cfg'] / 'update_history.json'
        # The snapshot half that app.py takes from ITS OWN location (see
        # build_fixture) has to follow the fixture too.
        appmod.__file__ = str(fx['repo'] / 'app.py')
        with appmod.app.test_request_context(json={}):
            apply_body = view_result(appmod.updater_apply())
            rollback_body = view_result(appmod.updater_rollback())
    finally:
        for k, v in saved.items():
            setattr(appmod, k, v)
        os.environ.pop('MANAGER_RESTART_UNITS', None)
    return apply_body, rollback_body


def run_shell(fx):
    be = FakeBackend()
    sh = Shell(be.origin, home=str(fx['home']), launcher_owner=False,
               config_dir=str(fx['cfg']), watchdog_owner=False,
               extra_env={'MANAGER_REPO_DIR': str(fx['repo']),
                          'MANAGER_RESTART_UNITS': NOOP_UNIT,
                          'MANAGER_UPDATE_BRANCH': 'main'})
    try:
        a = requests.post(sh.origin + '/api/updater/apply', json={}, timeout=180)
        b = requests.post(sh.origin + '/api/updater/rollback', json={}, timeout=180)
        return ((a.json(), a.status_code), (b.json(), b.status_code))
    finally:
        sh.stop()


TS = re.compile(r'stack-\d{8}T\d{6}')
HIST_DATE = re.compile(r'"date": "\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d"')


def fixture_state(fx):
    import tarfile
    repo, cfg = fx['repo'], fx['cfg']
    hist_path = cfg / 'update_history.json'
    hist = json.loads(hist_path.read_text(encoding='utf-8')) if hist_path.exists() else None
    if hist is not None:
        for entry in hist:
            entry['date'] = 'TS'
    backups = cfg / 'backups'
    names = sorted(TS.sub('stack-TS', p.name)
                   for p in backups.glob('stack-*.tar.gz')) if backups.is_dir() else []
    members = {}
    if backups.is_dir():
        for p in sorted(backups.glob('stack-*.tar.gz')):
            with tarfile.open(p, 'r:gz') as tf:
                members[TS.sub('stack-TS', p.name)] = tf.getnames()
    cfg_files = {}
    for p in sorted(cfg.rglob('*')):
        if p.is_file():
            text = p.read_text(encoding='utf-8', errors='replace')
            if p.name == 'update_history.json':
                # Compared structurally under 'history'; here only its exact
                # bytes (indent, order) matter, so blank the clock.
                text = HIST_DATE.sub('"date": "TS"', text)
            cfg_files[str(p.relative_to(cfg))] = text
    return {
        'head': git(repo, 'rev-parse', 'HEAD'),
        'app_txt': (repo / 'app.txt').read_text(encoding='utf-8'),
        'version': (repo / 'VERSION').read_text(encoding='utf-8'),
        'history': hist,
        'restart_log': (cfg / 'last_restart.log').read_text(encoding='utf-8')
                       if (cfg / 'last_restart.log').exists() else None,
        'backups': names,
        'members': members,
        'cfg_files': sorted((k, v) for k, v in cfg_files.items()
                            if 'backups' not in k),
    }


def test_apply_then_rollback_shell_matches_flask(tmp_path):
    fx_py = build_fixture(tmp_path / 'py')
    fx_rs = build_fixture(tmp_path / 'rs')

    (a_py, r_py) = run_oracle(fx_py)
    (a_rs, r_rs) = run_shell(fx_rs)

    # --- apply response: same status, same JSON body -----------------------
    assert a_py == a_rs, json.dumps({'flask': a_py, 'shell': a_rs}, indent=1)

    # --- rollback response -------------------------------------------------
    assert r_py == r_rs, json.dumps({'flask': r_py, 'shell': r_rs}, indent=1)

    # --- and the fixture each engine left behind ---------------------------
    st_py, st_rs = fixture_state(fx_py), fixture_state(fx_rs)
    assert st_py == st_rs, json.dumps({'flask': st_py, 'shell': st_rs}, indent=1)

    # --- the sequence actually did what the buttons claim ------------------
    body, status = a_py
    assert status == 200 and body['success'] is True
    assert body['build_failed'] is False
    assert body['version'] == '0.9.1'
    assert body['restart']['failed'] is True
    assert 'parity-noop-unit.service' in body['restart']['command']
    # The restart was asked for and confirmed broken (a unit that does not
    # exist), so the honest message is the loud one — the whole point of
    # app.py l.10658.
    assert 'BACKEND RESTART FAILED' in body['message'], body['message']

    rb, rb_status = r_py
    assert rb_status == 200 and rb['success'] is True
    assert rb['to_commit'] == fx_py['sha_a'][:8]
    # The reset really moved the checkout back: working tree and history.
    assert st_py['head'] == fx_py['sha_a']
    assert st_py['app_txt'] == 'version one\n'
    # History trim: entries are kept when their sha is an ancestor of the NEW
    # head, and `merge-base --is-ancestor X X` is true, so the entry for the
    # commit we rolled back TO survives. It is then skipped as a target (a
    # recorded sha equal to HEAD is not a rollback point), which is exactly
    # why the same rollback cannot run twice.
    assert [h['sha'] for h in st_py['history']] == [fx_py['sha_a']]
    assert [h['version'] for h in st_py['history']] == ['0.9.0']
    # Both phases snapshotted, and keys/ stayed out of them.
    kinds = [n for n in st_py['backups']]
    assert any(n.endswith('-pre-update.tar.gz') for n in kinds)
    assert any(n.endswith('-pre-rollback.tar.gz') for n in kinds)
    for name, mem in st_py['members'].items():
        assert 'manifest.json' in mem, name
        assert not any('keys/' in m for m in mem), name
        assert 'VERSION' in mem and 'config/settings.json' in mem, name

    # VERSION follows the CODE, not the snapshot: the pre-rollback snapshot
    # holds the post-update VERSION (0.9.1), but
    # _restore_settings_from_snapshot deliberately skips VERSION and
    # manifest.json (app.py l.10761 / stack_backup.rs) so the footer cannot
    # outlive the rollback. Both engines land on the committed value.
    assert st_py['version'] == '0.9.0\n2027-01-01\n', st_py['version']


def test_not_a_git_checkout_is_the_same_400(tmp_path):
    plain = tmp_path / 'plain'
    cfg = tmp_path / 'cfg'
    home = tmp_path / 'home'
    plain.mkdir()
    cfg.mkdir()
    home.mkdir()
    fx = {'repo': plain, 'cfg': cfg, 'home': home}

    a_py = run_oracle_min(fx, 'apply')[0]
    b_py = run_oracle_min(fx, 'rollback')[0]
    be = FakeBackend()
    sh = Shell(be.origin, home=str(home), launcher_owner=False,
               config_dir=str(cfg), watchdog_owner=False,
               extra_env={'MANAGER_REPO_DIR': str(plain),
                          'MANAGER_RESTART_UNITS': NOOP_UNIT})
    try:
        r = requests.post(sh.origin + '/api/updater/apply', json={}, timeout=60)
        assert (r.json(), r.status_code) == a_py, r.text
        r2 = requests.post(sh.origin + '/api/updater/rollback', json={}, timeout=60)
    finally:
        sh.stop()
    assert (r2.json(), r2.status_code) == b_py, r2.text
    # And it is the 400 app.py promises, quoted exactly.
    assert a_py[1] == 400
    assert 'no update to pull' in a_py[0]['message']
    assert 'nothing to roll back' in b_py[0]['message']


def run_oracle_min(fx, which):
    saved = {k: getattr(appmod, k) for k in
             ('REPO_DIR', 'VERSION_FILE', 'CONFIG_DIR', 'BACKUP_DIR',
              'UPDATE_HISTORY_FILE', '__file__')}
    try:
        appmod.REPO_DIR = fx['repo']
        appmod.VERSION_FILE = fx['repo'] / 'VERSION'
        appmod.CONFIG_DIR = fx['cfg']
        appmod.BACKUP_DIR = fx['cfg'] / 'backups'
        appmod.UPDATE_HISTORY_FILE = fx['cfg'] / 'update_history.json'
        appmod.__file__ = str(fx['repo'] / 'app.py')
        with appmod.app.test_request_context(json={}):
            fn = getattr(appmod, f'updater_{which}')
            return (view_result(fn()),)
    finally:
        for k, v in saved.items():
            setattr(appmod, k, v)
