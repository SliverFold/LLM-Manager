# Where a downloaded model lives: who writes it, who looks for it, who deletes
# it. These tests exist because those three disagreed. The downloader wrote
# ~/vllm-models/<slug> (`hf download --local-dir`) while the card's
# 'downloaded' flag and Delete looked only in ~/.cache/huggingface/hub — which
# --local-dir does not populate. Real cost on this box: 39 GB of gpt-oss-20b
# sitting on disk since 2026-11-27, still shown as "not downloaded", and a
# Delete that answers "not found on disk". The LM Studio card had the same
# shape (downloads land one level deep, the check globbed two levels).
# Cross-platform by construction: the Windows builder calls the same resolver.
from pathlib import Path

import pytest

import installer

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def fake_home(monkeypatch, tmp_path):
    """Every path here goes through expanduser('~') at call time, so HOME is
    all a test has to move. Both spellings, because Windows reads USERPROFILE."""
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    return home


# ------------------------------------------------------------- 'downloaded'

def test_vllm_download_dir_counts_as_downloaded(fake_home):
    d = fake_home / 'vllm-models' / 'qwen35-9b'
    d.mkdir(parents=True)
    (d / 'config.json').write_text('{}')
    (d / 'model-00001-of-00001.safetensors').write_text('weights')
    out = installer.check_model_download_status(
        [{'slug': 'qwen35-9b', 'repo': 'Qwen/Qwen3.5-9B'}], kind='vllm')
    assert out[0]['downloaded'] is True and out[0]['download_pct'] == 100


def test_partial_vllm_download_is_not_called_done(fake_home):
    """An interrupted `hf download` leaves .incomplete parts under
    .cache/huggingface inside the same dir. That must stay 'not downloaded' so
    the card still offers to finish the job."""
    d = fake_home / 'vllm-models' / 'qwen35-9b'
    part = d / '.cache' / 'huggingface' / 'download'
    part.mkdir(parents=True)
    (part / 'model.safetensors.incomplete').write_text('half of it')
    out = installer.check_model_download_status(
        [{'slug': 'qwen35-9b', 'repo': 'Qwen/Qwen3.5-9B'}], kind='vllm')
    assert out[0]['downloaded'] is False


def test_hub_cache_model_still_counts(fake_home):
    """A model pulled outside the manager (a plain `hf download`) has only the
    hub cache as its tell — the new first check must not have replaced it."""
    snap = (fake_home / '.cache' / 'huggingface' / 'hub'
            / 'models--Qwen--Qwen3.5-9B' / 'snapshots' / 'abc123')
    snap.mkdir(parents=True)
    (snap / 'config.json').write_text('{}')
    out = installer.check_model_download_status(
        [{'slug': 'qwen35-9b', 'repo': 'Qwen/Qwen3.5-9B'}], kind='vllm')
    assert out[0]['downloaded'] is True


def test_lmstudio_one_level_download_counts(fake_home):
    d = fake_home / '.lmstudio' / 'models' / 'qwen4-35b-a3b-q4km'
    d.mkdir(parents=True)
    (d / 'Qwen4-35B-A3B-Q4_K_M.gguf').write_text('gguf')
    out = installer.check_model_download_status(
        [{'slug': 'qwen4-35b-a3b-q4km', 'repo': 'bartowski/Qwen4-35B-A3B-GGUF',
          'file': 'Qwen4-35B-A3B-Q4_K_M.gguf'}], kind='lmstudio')
    assert out[0]['downloaded'] is True


def test_lmstudio_wildcard_file_matches_the_download_dir(fake_home):
    """Catalog files are often prefixes with a '*' (quants get suffixes); the
    download-dir check has to glob, not join."""
    d = fake_home / '.lmstudio' / 'models' / 'ergo-iq2s'
    d.mkdir(parents=True)
    (d / 'Ergo-IQ2_S-Q4_K_M.gguf').write_text('gguf')
    out = installer.check_model_download_status(
        [{'slug': 'ergo-iq2s', 'repo': 'Firworks/Ergo-IQ2_S-GGUF',
          'file': 'Ergo-IQ2_S-*'}], kind='lmstudio')
    assert out[0]['downloaded'] is True


def test_lmstudio_two_level_import_still_counts(fake_home):
    """A model the user put into LM Studio itself (org/repo/file) — the shape
    the old code alone could see."""
    d = fake_home / '.lmstudio' / 'models' / 'bartowski' / 'Qwen4-35B-A3B-GGUF'
    d.mkdir(parents=True)
    (d / 'Qwen4-35B-A3B-IQ3_XXS.gguf').write_text('gguf')
    out = installer.check_model_download_status(
        [{'slug': 'qwen4-35b-a3b-iq3xxs', 'repo': 'bartowski/Qwen4-35B-A3B-GGUF',
          'file': 'Qwen4-35B-A3B-IQ3_XXS.gguf'}], kind='lmstudio')
    assert out[0]['downloaded'] is True


# ------------------------------------------------------------------ delete

def test_delete_removes_the_download_dir(fake_home):
    d = fake_home / 'vllm-models' / 'qwen35-9b'
    d.mkdir(parents=True)
    (d / 'model-00001-of-00001.safetensors').write_bytes(b'x' * (2 << 20))
    r = installer.delete_downloaded_model('vllm', {'model': 'qwen35-9b'})
    assert r['success'] and not d.exists(), r
    # freed_gb is rounded to 2 decimals of a GB, so a 2 MB fixture reports 0.0 -
    # the deletion is what matters here, not the display number.
    assert 'Deleted' in r['message'], r


def test_delete_removes_a_hub_cache_only_model(fake_home):
    """The containment fence gained a second root; the hub path still has to be
    reachable, and nothing else in vllm-models may be touched."""
    other = fake_home / 'vllm-models' / 'qwen35-27b'
    other.mkdir(parents=True)
    (other / 'config.json').write_text('{}')
    snap = (fake_home / '.cache' / 'huggingface' / 'hub'
            / 'models--Qwen--Qwen3.5-9B' / 'snapshots' / 'abc123')
    snap.mkdir(parents=True)
    (snap / 'config.json').write_text('{}')
    r = installer.delete_downloaded_model('vllm', {'model': 'qwen35-9b'})
    assert r['success'], r
    assert not (snap.parent.parent).exists()
    assert other.exists()


def test_delete_lmstudio_one_level_download(fake_home):
    d = fake_home / '.lmstudio' / 'models' / 'qwen4-35b-a3b-q4km'
    d.mkdir(parents=True)
    (d / 'Qwen4-35B-A3B-Q4_K_M.gguf').write_bytes(b'y' * (3 << 20))
    r = installer.delete_downloaded_model('lmstudio', {'model': 'qwen4-35b-a3b-q4km'})
    assert r['success'] and not (d / 'Qwen4-35B-A3B-Q4_K_M.gguf').exists(), r


# --------------------------------------------------- one source of truth

def test_roots_match_the_scripts_that_download(fake_home):
    """DOWNLOAD_ROOTS is only 'the single source of truth' if the shell
    downloaders (the POSIX path) and the Windows builder really write there.
    Pinned against the scripts so a rename has to move both."""
    vllm_sh = (REPO / 'scripts' / 'download_vllm_model.sh').read_text(encoding='utf-8')
    lms_sh = (REPO / 'scripts' / 'download_lmstudio_model.sh').read_text(encoding='utf-8')
    assert 'MODELS_DIR="${HOME}/vllm-models"' in vllm_sh and 'DEST="$MODELS_DIR/$SLUG"' in vllm_sh
    assert 'MODELS_DIR="${HOME}/.lmstudio/models"' in lms_sh and 'DEST="$MODELS_DIR/$SLUG"' in lms_sh
    assert installer.DOWNLOAD_ROOTS['vllm'] == '~/vllm-models'
    assert installer.DOWNLOAD_ROOTS['lmstudio'] == '~/.lmstudio/models'
    # the Windows builder resolves through the same function, not its own copy
    cmd = installer._windows_model_download_cmd('vllm', 'Qwen/Qwen3.5-9B', '', 'qwen35-9b')
    assert cmd[-1] == str(installer.model_download_dir('vllm', 'qwen35-9b'))


def test_download_dir_refuses_a_kind_that_is_not_path_based():
    """None, not a guessed path: callers branch on it."""
    assert installer.model_download_dir('ollama', 'x') is None
    assert installer.model_download_dir('vllm', '') is None
