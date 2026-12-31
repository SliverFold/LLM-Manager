"""F.2b: the media gallery routes answered by the Rust shell.

Flag OFF   -> /api/media/gallery* relays the backend's bytes untouched.
Flag ON    -> the shell answers locally; the oracle is the REAL
              media_gallery.py routes through app.test_client(). Both
              engines share ONE scratch HOME (so roots/paths/mtimes match
              byte for byte) while their thumb/preview CACHES are separate
              dirs (oracle: monkeypatched module globals; shell: a scratch
              MANAGER_REPO_DIR) — each engine generates its own media, and
              the bytes are compared.

ffmpeg-dependent cases skip when ffmpeg is missing. WebM/MP4 encodes are
compared structurally (magic + size), not byte-for-byte: libvpx/x264 thread
counts are not guaranteed identical across processes. JPEG thumbs from the
same ffmpeg build ARE byte-stable, so those compare raw.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_f2b_gallery.py
"""
import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

import requests

sys.path.insert(0, Path(__file__).resolve().parent)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402

HAS_FFMPEG = shutil.which("ffmpeg") is not None

# a real 1x1 transparent PNG (ffmpeg must decode it for the thumb path)
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
    "2mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def make_media(home: Path):
    out = home / "ComfyUI" / "output"
    out.mkdir(parents=True)
    (out / "photo.png").write_bytes(PNG)
    (out / "tone.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(36))
    sub = out / "taken"
    sub.mkdir()
    (sub / "second copy.png").write_bytes(PNG)
    # every probed spelling gets one dir so the six-subdirs loop shows up
    (home / "invokeai" / "outputs").mkdir(parents=True)
    (home / "invokeai" / "outputs" / "inv.png").write_bytes(PNG)
    (home / "koboldcpp" / "output").mkdir(parents=True)
    (home / "koboldcpp" / "output" / "kob.png").write_bytes(PNG)
    # kind == 'llm' exactly: this dir must NEVER become a root
    (home / "ollama" / "output").mkdir(parents=True)
    (home / "ollama" / "output" / "never.png").write_bytes(PNG)
    if HAS_FFMPEG:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "quiet",
             "-f", "lavfi", "-i", "color=c=navy:s=64x64:r=8",
             "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
             "-t", "0.4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
             "-c:a", "aac", str(out / "clip.mp4")],
            check=True, timeout=60)
    # custom root: a 120-frame dump (sequence) + a plain dir
    custom = home / "custom"
    seq = custom / "frames"
    seq.mkdir(parents=True)
    for i in range(120):
        (seq / f"frame{i:04d}.png").write_bytes(PNG)
    (custom / "plain").mkdir()
    (custom / "plain" / "a.png").write_bytes(PNG)
    return custom


def norm_json(body: bytes, drop=()):
    v = json.loads(body)
    for k in drop:
        v.pop(k, None)
    return json.dumps(v, sort_keys=True).encode()


class Oracle:
    """The real routes with every gallery global pointed at a scratch tree."""

    def __init__(self, mp, home, thumb, preview, custom, trash=None):
        import app as appmod
        import media_gallery as mg
        self.mp = mp
        self._mg = mg
        mp.setenv("HOME", str(home))
        mp.setattr(mg, "_THUMB_DIR", str(thumb))
        mp.setattr(mg, "_PREVIEW_DIR", str(preview))
        if trash is not None:
            # _TRASH_HOME is an import-time global — pin it to scratch or
            # the oracle would file straight into the real desktop Trash
            mp.setattr(mg, "_TRASH_HOME", str(trash))
            trash.mkdir(parents=True, exist_ok=True)
        mp.setattr(mg, "_scan_cache", {"at": 0.0, "data": None})
        # gallery_roots imports it fresh per call — patch the source module
        mp.setattr("loaders.base.load_platform_config",
                   lambda: {"media_gallery_dirs": [str(custom)]})
        self.tc = appmod.app.test_client()

    def get(self, url):
        r = self.tc.get(url)
        return r.status_code, r.get_data()

    def post(self, url, body):
        r = self.tc.post(url, json=body)
        return r.status_code, r.get_data()


def shell_for(home, repo, cfg, custom, gallery_owner=True, extra=None):
    env = {"MANAGER_REPO_DIR": str(repo)}
    if gallery_owner:
        env["MANAGER_GALLERY_OWNER"] = "shell"
    if extra:
        env.update(extra)
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "platform.json").write_text(
        json.dumps({"media_gallery_dirs": [str(custom)]}))
    be = FakeBackend()
    return Shell(be.origin, str(home), False, cfg, extra_env=env)


def fresh_shell(tmp_path, home, custom):
    """One shell with its own repo/config dirs (caches never shared)."""
    n = len(list(tmp_path.glob("repo*")))
    return shell_for(home, tmp_path / f"repo{n}", tmp_path / f"cfg{n}", custom)


def test_flag_off_relays_untouched(tmp_path):
    home = tmp_path / "home"
    custom = make_media(home)
    sh = shell_for(home, tmp_path / "repo", tmp_path / "cfg", custom,
                   gallery_owner=False)
    try:
        r = requests.get(sh.origin + "/api/media/gallery?refresh=1", timeout=5)
        assert r.status_code == 200
        assert r.content == b'{"success": true}\n'
    finally:
        sh.stop()


def test_index_matches_flask_bytes(tmp_path):
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        code_o, body_o = o.get("/api/media/gallery?refresh=1")
        sh = fresh_shell(tmp_path, home, custom)
        try:
            s = requests.get(sh.origin + "/api/media/gallery?refresh=1",
                             timeout=10)
        finally:
            sh.stop()
        assert s.status_code == code_o
        assert norm_json(s.content, drop=("at",)) == norm_json(body_o, drop=("at",))
        # roots sanity inside the compared payload:
        roots = json.loads(body_o)["roots"]
        paths = [r["path"] for r in roots]
        assert str(home / "ollama" / "output") not in paths      # llm exact
        assert str(home / "koboldcpp" / "output") in paths       # llm/image/story stays
        assert str(home / "invokeai" / "outputs") in paths
        assert str(custom) in paths
    finally:
        mp.undo()


QUERY_CASES = [
    "?refresh=1", "?refresh=1&type=video", "?refresh=1&type=bogus",
    "?refresh=1&app=InvokeAI", "?refresh=1&q=PHOTO", "?refresh=1&q=frames",
    "?refresh=1&sort=largest", "?refresh=1&sort=oldest", "?refresh=1&sort=zzz",
    "?refresh=1&offset=2&limit=3", "?refresh=1&offset=-5",
    "?refresh=1&limit=0", "?refresh=1&limit=5000",
    "?refresh=1&offset=100000", "?refresh=1&offset=5_0",
    "?refresh=1&offset=x",            # int('x') -> crash envelope
    "?refresh=1&limit=1e3",           # int('1e3') -> crash envelope
]


def test_index_query_shapes_match(tmp_path):
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        oracle = {}
        for q in QUERY_CASES:
            oracle[q] = o.get("/api/media/gallery" + q)
        sh = fresh_shell(tmp_path, home, custom)
        try:
            for q in QUERY_CASES:
                s = requests.get(sh.origin + "/api/media/gallery" + q, timeout=10)
                code_o, body_o = oracle[q]
                assert s.status_code == code_o, q
                if code_o == 200:
                    assert norm_json(s.content, drop=("at",)) == norm_json(body_o, drop=("at",)), q
                else:
                    assert s.content == body_o, q
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_thumb_image_and_video_bytes_match(tmp_path):
    if not HAS_FFMPEG:
        import pytest
        pytest.skip("thumb parity through ffmpeg")
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        cases = {}
        for p in (home / "ComfyUI" / "output" / "photo.png",
                  home / "ComfyUI" / "output" / "clip.mp4"):
            cases[str(p)] = o.get("/api/media/gallery/thumb?path=" + _u(str(p)))
        sh = fresh_shell(tmp_path, home, custom)
        try:
            for p, (code_o, body_o) in cases.items():
                s = requests.get(sh.origin + "/api/media/gallery/thumb?path=" + _u(p), timeout=30)
                assert s.status_code == code_o
                assert s.content == body_o  # same ffmpeg build, deterministic jpg
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_thumb_edge_shapes(tmp_path):
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        photo = str(home / "ComfyUI" / "output" / "photo.png")
        cases = {
            "/api/media/gallery/thumb?path=" + _u("/etc/passwd"): None,
            "/api/media/gallery/thumb?path=" + _u(str(home / "nope.png")): None,
            "/api/media/gallery/thumb?path=" + _u(str(home)): None,  # dir
            "/api/media/gallery/thumb": None,                        # no path
            "/api/media/gallery/thumb?path=" + _u(photo) + "&t=nan": None,
            "/api/media/gallery/thumb?path=" + _u(photo) + "&t=inf": None,
            "/api/media/gallery/thumb?path=" + _u(photo) + "&t=garbage": None,
            "/api/media/gallery/thumb?path=" + _u(photo) + "&t=0": None,
        }
        for url in cases:
            cases[url] = o.get(url)
        sh = fresh_shell(tmp_path, home, custom)
        try:
            for url, (code_o, body_o) in cases.items():
                s = requests.get(sh.origin + url, timeout=10)
                assert s.status_code == code_o, url
                assert s.content == body_o, url
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_file_full_and_range(tmp_path):
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    (home / "ComfyUI" / "output" / "blob.bin").write_bytes(bytes(range(256)) * 4)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        blob = _u(str(home / "ComfyUI" / "output" / "blob.bin"))
        code_o, body_o = o.get("/api/media/gallery/file?path=" + blob)
        sh = fresh_shell(tmp_path, home, custom)
        try:
            s = requests.get(sh.origin + "/api/media/gallery/file?path=" + blob, timeout=10)
            assert s.status_code == code_o == 200
            assert s.content == body_o
            r_o = o.tc.get("/api/media/gallery/file?path=" + blob,
                           headers={"Range": "bytes=10-99"})
            s_r = requests.get(sh.origin + "/api/media/gallery/file?path=" + blob,
                               headers={"Range": "bytes=10-99"}, timeout=10)
            assert s_r.status_code == r_o.status_code == 206
            assert s_r.content == r_o.get_data()
            assert s_r.headers["Content-Range"] == r_o.headers["Content-Range"]
            # a directory is not a file: 404 empty both sides
            d_o = o.get("/api/media/gallery/file?path=" + _u(str(home / "ComfyUI" / "output")))
            s_d = requests.get(sh.origin + "/api/media/gallery/file?path=" + _u(str(home / "ComfyUI" / "output")), timeout=10)
            assert s_d.status_code == d_o[0] == 404
            assert s_d.content == d_o[1] == b""
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_preview_structure_and_codec(tmp_path):
    if not HAS_FFMPEG:
        import pytest
        pytest.skip("webm/mp4 generation needs ffmpeg")
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        r_o = o.tc.get("/api/media/gallery/preview?path=" +
                       _u(str(home / "ComfyUI" / "output" / "clip.mp4")))
        c_o = o.tc.get("/api/media/gallery/codec-test.mp4")
        sh = fresh_shell(tmp_path, home, custom)
        try:
            s = requests.get(sh.origin + "/api/media/gallery/preview?path=" +
                             _u(str(home / "ComfyUI" / "output" / "clip.mp4")),
                             timeout=60)
            assert s.status_code == r_o.status_code == 200
            assert s.content[:4] == r_o.get_data()[:4] == b"\x1a\x45\xdf\xa3"  # EBML
            assert len(s.content) > 1000
            assert s.headers["Content-Type"].split(";")[0] == "video/webm"
            sc = requests.get(sh.origin + "/api/media/gallery/codec-test.mp4", timeout=60)
            assert sc.status_code == c_o.status_code == 200
            assert len(sc.content) > 100
            assert sc.headers.get("Cache-Control") == c_o.headers.get("Cache-Control")
            # the mp4 encode itself is deterministic for x264 defaults on one box
            assert sc.content == c_o.get_data()
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_trash_branches_match(tmp_path):
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    (home / "ComfyUI" / "output" / "gone1.png").write_bytes(PNG)
    (home / "ComfyUI" / "output" / "gone1.png.dup")  # noqa
    mp = MonkeyPatch()
    try:
        o_trash = tmp_path / "o-Trash"
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom,
                   trash=o_trash)
        o_home = str(home)
        r_o = o.post("/api/media/gallery/trash", {"paths": [o_home + "/ComfyUI/output/gone1.png"]})
        r2_o = o.post("/api/media/gallery/trash", {"paths": [o_home + "/ComfyUI/output/gone1.png"]})  # now gone
        r3_o = o.post("/api/media/gallery/trash", {"path": "/etc/passwd"})
        r4_o = o.post("/api/media/gallery/trash", {})
        r5_o = o.post("/api/media/gallery/trash", {"paths": 5})
        # the shell files into the scratch HOME's own Trash; the oracle was
        # pinned elsewhere — each engine's trash starts empty, and both
        # dest paths get normalised to one token before the byte compare
        s_trash = home / ".local" / "share" / "Trash"
        s_trash.mkdir(parents=True, exist_ok=True)
        sh = fresh_shell(tmp_path, home, custom)
        (home / "ComfyUI" / "output" / "gone1.png").write_bytes(PNG)  # restore for the shell pass
        try:
            s = sh.origin
            for body, (code_o, body_o) in [
                ({"paths": [o_home + "/ComfyUI/output/gone1.png"]}, r_o),
                ({"paths": [o_home + "/ComfyUI/output/gone1.png"]}, r2_o),
                ({"path": "/etc/passwd"}, r3_o),
                ({}, r4_o),
                ({"paths": 5}, r5_o),
            ]:
                resp = requests.post(s + "/api/media/gallery/trash", json=body, timeout=10)
                assert resp.status_code == code_o
                n_o = body_o.replace(str(o_trash).encode(), b"TRASH")
                n_s = resp.content.replace(str(s_trash).encode(), b"TRASH")
                assert n_s == n_o, body
        finally:
            sh.stop()
    finally:
        mp.undo()


def test_reveal_non_gallery_only(tmp_path):
    """Nothing here opens a window: both engines bail before any opener."""
    from _pytest.monkeypatch import MonkeyPatch
    home = tmp_path / "home"
    custom = make_media(home)
    mp = MonkeyPatch()
    try:
        o = Oracle(mp, home, tmp_path / "o-thumb", tmp_path / "o-prev", custom)
        r_o = o.post("/api/media/gallery/reveal", {"path": "/etc/passwd"})
        e_o = o.post("/api/media/gallery/reveal", {})
        sh = fresh_shell(tmp_path, home, custom)
        try:
            s = requests.post(sh.origin + "/api/media/gallery/reveal",
                              json={"path": "/etc/passwd"}, timeout=10)
            assert s.status_code == r_o[0] and s.content == r_o[1]
            s2 = requests.post(sh.origin + "/api/media/gallery/reveal", json={}, timeout=10)
            assert s2.status_code == e_o[0] and s2.content == e_o[1]
        finally:
            sh.stop()
    finally:
        mp.undo()


def _u(s):
    import urllib.parse
    return urllib.parse.quote(s, safe="")
