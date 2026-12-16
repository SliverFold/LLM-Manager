"""Tests for traincenter/security allow-list validators (0.5.514 hardening)."""
import pytest

from traincenter import security as s


def test_safe_id_accepts_real_repo_ids():
    for good in ['openai/gsm8k', 'nvidia/OpenMathInstruct-2', 'SIFT5B',
                 'xuzhenga/SIFT-5B', 'Aeala/ShareGPT_Vicuna_unfiltered']:
        assert s.safe_id(good) == good


def test_safe_id_rejects_injection_and_traversal():
    for bad in ['', '..', '.', '-x', 'a b', 'a;ls', 'a&b', 'a$(id)', 'a`x`',
                'o/n/extra', '~', '../../etc/passwd', 'x' * 200, 'a/../b']:
        with pytest.raises(s.UnsafeValue):
            s.safe_id(bad)


def test_safe_token():
    assert s.safe_token('train') == 'train'
    assert s.safe_token('main') == 'main'
    assert s.safe_token('', default='train') == 'train'
    assert s.safe_token(None) == ''
    for bad in ['train; rm', 'a b', '..', '-x']:
        with pytest.raises(s.UnsafeValue):
            s.safe_token(bad)


def test_safe_slug_no_separators():
    assert s.safe_slug('gsm8k') == 'gsm8k'
    assert s.safe_slug('sharegpt_vicuna-2') == 'sharegpt_vicuna-2'
    for bad in ['..', '.', '-x', 'a/b', 'a b', 'a;ls']:
        with pytest.raises(s.UnsafeValue):
            s.safe_slug(bad)


def test_safe_path_expands_and_rejects_shell():
    # Compare basename/Path, not separator-literal strings: safe_path returns
    # native separators, so '/ComfyUI-plain' literals only hold on POSIX.
    import os
    from pathlib import Path as _P
    assert os.path.basename(s.safe_path('~/ComfyUI-plain')) == 'ComfyUI-plain'
    assert _P(s.safe_path('/home/j/ComfyUI-plain')) == _P(os.path.abspath('/home/j/ComfyUI-plain'))
    for bad in ['/home/j/C x', '/home/j/x;ls', '/a b', '~', 'x$(id)', '']:
        with pytest.raises(s.UnsafeValue):
            s.safe_path(bad)


def test_under_root_blocks_traversal():
    assert s.under_root('/home/j/ComfyUI', '/home/j')
    assert not s.under_root('/home/joe/x', '/home/j')
    assert not s.under_root('/etc/passwd', '/home/j')
    assert not s.under_root('/home/j/../etc', '/home/j')


def test_download_argv_is_constant():
    """CodeQL #218 regression: user input must never appear in argv — the
    downloader runs a checked-in fixed script and takes data via env."""
    from traincenter import datasets
    cmd, slug, log = datasets.download_cmd(
        __import__('pathlib').Path('/venv/bin/python'),
        'iamtarun/python_code_instructions_18k_alpaca', 'train', '', 5)
    # Path-compare, not string: on Windows str(Path('/venv/bin/python')) has
    # backslashes, so the literal only matches on POSIX.
    import pathlib as _pl
    assert _pl.Path(cmd[0]) == _pl.Path('/venv/bin/python')
    assert _pl.Path(cmd[1]) == datasets.HF_GET
    assert not any('python_code' in part for part in cmd)
    env = datasets.download_env('openai/gsm8k', 'train', 'main', 10, '/tmp/x')
    assert env['HF_ID'] == 'openai/gsm8k' and env['HF_MAX'] == '10'
    with pytest.raises(s.UnsafeValue):
        datasets.download_env('a;rm -rf /')
