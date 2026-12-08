"""download_media_model.py prints progress while `hf download` runs."""
import importlib.util
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    spec = importlib.util.spec_from_file_location(
        'download_media_model', os.path.join(REPO, 'scripts', 'download_media_model.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_progress_lines_while_downloading(tmp_path, capsys):
    mod = _load()
    mod.PROGRESS_EVERY = 0.3
    target = tmp_path / 'part.incomplete'
    writer = ('import time,sys\n'
              'f=open(sys.argv[1],"wb")\n'
              'for _ in range(6):\n'
              '    f.write(b"x"*1000000); f.flush(); time.sleep(0.25)\n')
    rc = mod._download([sys.executable, '-c', writer, str(target)], str(tmp_path), 6000000)
    out = capsys.readouterr().out
    assert rc == 0
    lines = [l for l in out.splitlines() if '/ 0.01 GB' in l]
    assert lines, out
    assert '%' in lines[-1] and 'min]' in lines[-1]
