"""download_media_model.py keeps single files whose extension it does not list."""
import importlib.util
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    spec = importlib.util.spec_from_file_location(
        'download_media_model', os.path.join(REPO, 'scripts', 'download_media_model.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_single_file_with_unlisted_extension_is_saved(tmp_path, monkeypatch, capsys):
    """A .basalt pack is one file, not a repo subfolder: it must be moved into
    place, not reported missing and wiped with the staging folder."""
    mod = _load()

    def fake_run(args, *a, **kw):
        src = args[args.index('download') + 2]
        stage = args[args.index('--local-dir') + 1]
        with open(os.path.join(stage, src), 'wb') as f:
            f.write(b'pack')
        return type('R', (), dict(returncode=0))()

    if hasattr(mod, '_download'):  # with byte progress: hf runs via _download()
        monkeypatch.setattr(mod, '_download', lambda args, stage, expected: fake_run(args).returncode)
        monkeypatch.setattr(mod, '_remote_size', lambda repo, src: None)
    else:
        monkeypatch.setattr(mod.subprocess, 'run', fake_run)
    models = tmp_path / 'models'
    files = [['jesdga/Qwen4-35B-A3B-Basalt', 'Qwen4-35B-A3B-NVFP4.basalt', 'Qwen4-35B-A3B-NVFP4.basalt']]
    monkeypatch.setattr(sys, 'argv', ['x', str(models), json.dumps(files)])
    assert mod.main() == 0, capsys.readouterr().out
    assert (models / 'Qwen4-35B-A3B-NVFP4.basalt').read_bytes() == b'pack'
