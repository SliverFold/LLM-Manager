"""A Hermes profile id may only ever name one directory under profiles/.

CodeQL reported the same shape on both shards (12 paths in installer.py, 15 in
app.py): a name off a route body — a profile id, a service key, a saved cloud
endpoint name — went straight into ``<hermes home>/profiles/<name>``, and every
config.yaml, .env, marker file and CLI call below that seam inherited the taint.
Two seams do the checking now: ``installer._hermes_profile_home`` (the write
side: install, update, uninstall, OpenViking and gateway wiring) and
``app._hermes_profile_dir`` (the read/delete side the dashboard routes use).

Charset and containment are both required. An earlier build allow-listed the
name and still walked out of the directory, because the token class allows dots
and a bare '..' matches it; the app seam therefore re-checks the resolved
directory, and the tests below pin both halves.
"""
import pytest

import app
import installer


def test_profile_home_names_a_real_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    home, name = installer._hermes_profile_home('strata-qwen3-8-flash-next-iq3-s')
    assert home == (tmp_path / 'profiles' / name).resolve()
    assert name == 'strata-qwen3-8-flash-next-iq3-s'


def test_profile_home_cannot_leave_the_profiles_dir(tmp_path, monkeypatch):
    """The names CodeQL carried as sources: traversal, absolute paths, and the
    dotted forms the old charset check waved through."""
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    for bad in ['..', '../../etc', 'a/../../x', '.hidden', '/etc/passwd',
                'a b', 'x' * 200, 'profile;rm']:
        with pytest.raises(ValueError):
            installer._hermes_profile_home(bad)


def test_profile_dir_seam_confines_the_path(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    real = tmp_path / 'profiles' / 'gw_strata_qwen3_8'
    real.mkdir(parents=True)
    assert app._hermes_profile_dir('gw_strata_qwen3_8') == real.resolve()
    # A profile that does not exist yet is legal — four callers use this seam to
    # decide whether to create it, so existence cannot be part of the guard.
    assert app._hermes_profile_dir('gw_new').name == 'gw_new'
    for bad in ['..', '../..', 'a/../b', '.ssh', 'a b', '']:
        with pytest.raises(ValueError):
            app._hermes_profile_dir(bad)


def test_profile_dir_seam_can_demand_existence(tmp_path, monkeypatch):
    """The delete/launch routes must not reach a name that was never installed."""
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    (tmp_path / 'profiles').mkdir(parents=True)
    with pytest.raises(ValueError):
        app._hermes_profile_dir('gw_missing', must_exist=True)


def test_job_kind_stays_a_script_name():
    """install_<kind>.sh: a kind carrying a separator picks an arbitrary file."""
    assert installer._job_kind('intel_bench') == 'intel_bench'
    assert installer._job_kind('hermes-desktop') == 'hermes-desktop'
    for bad in ['../../bin/sh', 'a;rm', 'intel bench', '..']:
        with pytest.raises(ValueError):
            installer._job_kind(bad)


def test_profile_home_refuses_a_symlink_out_of_the_root(tmp_path, monkeypatch):
    """Containment is checked after resolve, so a profile dir that is a symlink
    pointing outside profiles/ is refused instead of followed — the only way a
    name that passes the class could still leave the root."""
    monkeypatch.setattr(installer, 'hermes_root', lambda: tmp_path)
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    (tmp_path / 'profiles').mkdir(parents=True)
    (tmp_path / 'profiles' / 'linked').symlink_to(outside)
    with pytest.raises(ValueError):
        installer._hermes_profile_home('linked')
