"""WebM preview copies — the fallback that lets the AppImage's desktop window
(QtWebEngine, no H.264) show the clips at all, and the reasons it must refuse.
"""

import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import media_gallery as mg  # noqa: E402


@pytest.fixture
def preview_dir(tmp_path, monkeypatch):
    out = tmp_path / 'previews'
    monkeypatch.setattr(mg, '_PREVIEW_DIR', str(out))
    return out


def _fake_root(monkeypatch, path):
    """Stand in for the gallery-root allowlist: the caller's path IS the file."""
    monkeypatch.setattr(mg, 'under_root', lambda p: str(path))


def test_path_outside_the_gallery_gets_no_copy(tmp_path):
    elsewhere = tmp_path / 'private.mp4'
    elsewhere.write_bytes(b'x')
    assert mg.preview_for(str(elsewhere)) is None


def test_not_a_video(monkeypatch, tmp_path, preview_dir):
    frame = tmp_path / 'shot.png'
    frame.write_bytes(b'not really a png')
    _fake_root(monkeypatch, frame)
    assert mg.preview_for(str(frame)) is None


def test_no_ffmpeg_means_no_copy(monkeypatch, tmp_path, preview_dir):
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'x')
    _fake_root(monkeypatch, clip)
    monkeypatch.setattr(shutil, 'which', lambda name: None)
    assert mg.preview_for(str(clip)) is None


def test_source_too_big_is_refused(monkeypatch, tmp_path, preview_dir):
    clip = tmp_path / 'big.mp4'
    clip.write_bytes(b'0' * 4096)
    _fake_root(monkeypatch, clip)
    monkeypatch.setattr(mg, 'PREVIEW_MAX_SRC_MB', 0)
    assert mg.preview_for(str(clip)) is None


def test_encode_fails_cleanly(monkeypatch, tmp_path, preview_dir):
    clip = tmp_path / 'broken.mp4'
    clip.write_bytes(b'x')
    _fake_root(monkeypatch, clip)
    # Supply the encoder instead of finding one: `preview_for` returns before it
    # creates the cache directory when ffmpeg is absent, and CI has no ffmpeg, so
    # a runner that happens to have one would be the only box reaching the assert.
    monkeypatch.setattr(shutil, 'which', lambda name: 'ffmpeg')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: None)
    assert mg.preview_for(str(clip)) is None
    # ...and it leaves no half-written file for the next boot to serve.
    assert not [f for f in os.listdir(str(preview_dir)) if f.endswith('.tmp.webm')]


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='needs ffmpeg')
def test_real_clip_becomes_a_cached_webm(monkeypatch, tmp_path, preview_dir):
    src = tmp_path / 'src.mp4'
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'quiet',
         '-f', 'lavfi', '-i', 'testsrc=duration=1:size=176x144:rate=10',
         '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-an', str(src)],
        check=True, timeout=120)
    _fake_root(monkeypatch, src)

    first = mg.preview_for(str(src))
    assert first and os.path.isfile(first) and os.path.getsize(first) > 0
    assert first.endswith('.webm')
    probe = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', first],
        capture_output=True, text=True, timeout=60)
    assert probe.stdout.strip() == 'vp8'

    # Same source, same mtime: the cached copy, with no second encode.
    calls = []
    real_run = subprocess.run

    def spy(*a, **k):
        calls.append(a[0])
        return real_run(*a, **k)

    monkeypatch.setattr(subprocess, 'run', spy)
    assert mg.preview_for(str(src)) == first
    assert calls == []


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='needs ffmpeg')
def test_audio_gets_an_opus_copy(monkeypatch, tmp_path, preview_dir):
    """The window that has no H.264 has no MP3 either, so the album has to be
    re-muxed the same way the clips are."""
    src = tmp_path / 'tone.flac'
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'quiet',
         '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', str(src)],
        check=True, timeout=120)
    _fake_root(monkeypatch, src)

    out = mg.preview_for(str(src))
    assert out and os.path.isfile(out) and out.endswith('.webm')
    probe = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'a:0',
         '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', out],
        capture_output=True, text=True, timeout=60)
    assert probe.stdout.strip() == 'opus'


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='needs ffmpeg')
def test_two_requests_one_encode(monkeypatch, tmp_path, preview_dir):
    """Arrow-key browsing and a remount both ask for the same clip; one VP8 pass
    is enough (the box needs its CPU for the models it is hosting)."""
    src = tmp_path / 'src.mp4'
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'quiet',
         '-f', 'lavfi', '-i', 'testsrc=duration=1:size=176x144:rate=10',
         '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-an', str(src)],
        check=True, timeout=120)
    _fake_root(monkeypatch, src)

    runs = []
    real_run = subprocess.run

    def slow_run(cmd, *a, **k):
        runs.append(cmd)
        time.sleep(0.4)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(subprocess, 'run', slow_run)

    got = {}

    def ask(name):
        got[name] = mg.preview_for(str(src))

    threads = [threading.Thread(target=ask, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert len(runs) == 1
    assert len({got[i] for i in got}) == 1 and got[0] and os.path.isfile(got[0])


# ---------- the decode probe clip (codec-test.mp4) ----------
# canPlayType lies: engines that cannot decode H.264 still answer 'probably',
# then stall silently (no loadeddata, no error). The card proves the answer by
# decoding this clip, so the clip must exist, be cached, and vanish honestly
# when the box has no ffmpeg.

def test_probe_clip_without_ffmpeg_is_none(monkeypatch, preview_dir):
    monkeypatch.setattr(shutil, 'which', lambda name: None)
    assert mg.codec_test_clip() is None


def test_probe_clip_is_real_and_cached(monkeypatch, preview_dir):
    if shutil.which('ffmpeg') is None:
        pytest.skip('no ffmpeg on this box')
    calls = []
    real_run = subprocess.run

    def spy_run(*a, **k):
        calls.append(a)
        return real_run(*a, **k)

    monkeypatch.setattr(subprocess, 'run', spy_run)
    p1 = mg.codec_test_clip()
    assert p1 and os.path.isfile(p1) and os.path.getsize(p1) > 100
    assert calls, 'ffmpeg never ran'
    p2 = mg.codec_test_clip()
    assert p2 == p1
    assert len(calls) == 1, 'probe clip was encoded twice'


def test_probe_route_is_registered():
    """Source pin: the card hard-codes /api/media/gallery/codec-test.mp4."""
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), 'app.py'), encoding='utf-8').read()
    assert "@app.route('/api/media/gallery/codec-test.mp4')" in src
