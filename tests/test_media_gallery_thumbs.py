"""Thumbnails depend on ffmpeg, and a fresh Windows box does not have it.

The failure used to be silent: ffmpeg was invoked, the OS refused to start it,
the exception was swallowed, thumb_for returned None, the endpoint 404'd and the
card hid the <img> — every tile a blank rectangle with no reason given, on the
platform where this is most likely to be true. Images need no ffmpeg at all, so
they now serve themselves; video previews admit what is missing.
"""
import os

import media_gallery as mg


def _roots(tmp_path, monkeypatch):
    root = tmp_path / 'out'
    root.mkdir()
    (root / 'a.png').write_bytes(b'png')
    (root / 'b.mp4').write_bytes(b'mp4')
    monkeypatch.setattr(mg, 'gallery_roots', lambda: [('ComfyUI', str(root))])
    monkeypatch.setattr(mg, '_THUMB_DIR', str(tmp_path / 'thumbs'))
    return root


def test_image_without_ffmpeg_serves_the_image_itself(tmp_path, monkeypatch):
    root = _roots(tmp_path, monkeypatch)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: None)
    got = mg.thumb_for(str(root / 'a.png'))
    assert got == os.path.realpath(str(root / 'a.png')), 'an image tile needs no ffmpeg'


def test_video_without_ffmpeg_returns_none(tmp_path, monkeypatch):
    """A first frame genuinely needs a decoder — inventing one would be worse
    than admitting it, which is what the card's ffmpeg note is for."""
    root = _roots(tmp_path, monkeypatch)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: None)
    assert mg.thumb_for(str(root / 'b.mp4')) is None


def test_ffmpeg_present_still_writes_a_cached_jpg(tmp_path, monkeypatch):
    root = _roots(tmp_path, monkeypatch)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: '/usr/bin/ffmpeg')

    def fake_run(cmd, **kw):
        with open(cmd[-1], 'wb') as f:
            f.write(b'jpg')
        return type('R', (), {'returncode': 0})()

    monkeypatch.setattr(mg.subprocess, 'run', fake_run)
    got = mg.thumb_for(str(root / 'a.png'))
    assert got and got.endswith('.jpg')
    assert open(got, 'rb').read() == b'jpg'


def test_scan_publishes_the_ffmpeg_state(tmp_path, monkeypatch):
    """The card can only explain a blank video tile if the index says why."""
    _roots(tmp_path, monkeypatch)
    monkeypatch.setattr(mg.shutil, 'which', lambda name: None)
    assert mg.scan_gallery(refresh=True)['ffmpeg'] is False
    monkeypatch.setattr(mg.shutil, 'which', lambda name: '/usr/bin/ffmpeg')
    assert mg.scan_gallery(refresh=True)['ffmpeg'] is True
