"""
Media Curation backend — indexes everything the media generators produce.

Sources (auto-detected):
  * ComfyUI's shared output dir (~/ComfyUI-Shared/output) and any installed
    ComfyUI checkout's output dir
  * every INSTALLED media backend's output dir(s) (WanGP, Fugue, InvokeAI…)
  * config/platform.json 'media_gallery_dirs' (custom watch folders)

A folder full of numbered frames (a video render's intermediate dump) is
collapsed into ONE 'sequence' entry so 12 GB of frame PNGs don't bury the
finished pieces. Loose files become individual entries.

Endpoints live in app.py; this module is pure logic (scan, thumbs, trash).
"""

import hashlib
import os
import re
import shutil
import threading
import subprocess
import time

import platform_compat as pc

IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tiff'}
VIDEO_EXTS = {'.mp4', '.webm', '.mkv', '.mov', '.avi', '.m4v'}
AUDIO_EXTS = {'.mp3', '.wav', '.flac', '.ogg', '.m4a', '.opus', '.aac'}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS

SKIP_DIRS = {'node_modules', '__pycache__', '.git', '.cache', '.thumbnails'}

# A directory counts as a frame-dump sequence when it holds this many media
# files and the vast majority carry a >=3-digit run (frame_00042, _00001_…).
# 100+ keeps real generated sets (a 40-image story act) as tiles while
# collapsing actual frame dumps (hundreds/thousands).
SEQ_MIN_FILES = 100
_SEQ_NUM = re.compile(r'\d{3,}')

_SCAN_TTL = 60.0
_scan_cache = {'at': 0.0, 'data': None}

_THUMB_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'config', 'media-thumbs')


def _kind(ext):
    if ext in IMAGE_EXTS:
        return 'image'
    if ext in VIDEO_EXTS:
        return 'video'
    if ext in AUDIO_EXTS:
        return 'audio'
    return None


# ---------------------------------------------------------------------------
# Roots
# ---------------------------------------------------------------------------

def gallery_roots():
    """[(app_label, abs_path)] for every gallery source that exists."""
    roots = []

    def add(label, path):
        p = os.path.realpath(os.path.expanduser(path))
        if os.path.isdir(p) and all(p != r[1] for r in roots):
            roots.append((label, p))

    # ComfyUI — the shared output every launcher writes to, plus any
    # per-checkout output dirs that exist.
    add('ComfyUI', '~/ComfyUI-Shared/output')
    for d in ('~/ComfyUI', '~/ComfyUI-plain'):
        add('ComfyUI', d + '/output')

    # Installed media backends — each keeps outputs a little differently;
    # probe the usual spellings under its home dir.
    try:
        from installer import MEDIA_BACKENDS
        for slug, meta in MEDIA_BACKENDS.items():
            if meta.get('kind') == 'llm':
                continue
            home = os.path.expanduser(meta.get('dir') or f'~/{slug}')
            if not os.path.isdir(home):
                continue
            for sub in ('output', 'outputs', 'Output', 'generated',
                        'InvokeAI/output', 'ComfyUI/output'):
                add(meta.get('name') or slug, os.path.join(home, sub))
    except Exception:
        pass

    # Custom watch folders (platform config).
    try:
        from loaders.base import load_platform_config
        cfg = load_platform_config()
        for d in cfg.get('media_gallery_dirs', []):
            add('Custom', d)
    except Exception:
        pass

    return roots


def under_root(path):
    """realpath of path if it lives under a gallery root, else None."""
    rp = os.path.realpath(os.path.expanduser(path))
    for _, r in gallery_roots():
        if rp == r or rp.startswith(r + os.sep):
            return rp
    return None


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------

def _is_sequence(names):
    if len(names) < SEQ_MIN_FILES:
        return False
    numbered = sum(1 for n in names if _SEQ_NUM.search(n))
    return numbered >= len(names) * 0.8


def scan_gallery(refresh=False):
    """Index every root. Cached for _SCAN_TTL; returns the summary dict:
    roots (per-app totals), files (loose media, newest first), sequences
    (frame dumps collapsed per directory)."""
    now = time.time()
    if not refresh and _scan_cache['data'] is not None and now - _scan_cache['at'] < _SCAN_TTL:
        return _scan_cache['data']

    files = []      # loose media entries
    sequences = []  # frame-dump directories, one entry each
    roots_out = []

    for label, root in gallery_roots():
        n_files = n_seqs = 0
        total = 0
        rel_root = os.path.relpath(root, os.path.expanduser('~'))
        for dirpath, dirnames, filenames in os.walk(root, topdown=True):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in SKIP_DIRS and not d.startswith('.'))
            media = []
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                kind = _kind(ext)
                if not kind:
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                media.append((fn, fp, kind, st))
            if dirpath != root and media and _is_sequence([m[0] for m in media]):
                size = sum(m[3].st_size for m in media)
                latest = max(m[3].st_mtime for m in media)
                names = sorted(m[0] for m in media)
                # Middle frame makes a better representative than the first.
                sample = [m for m in media if m[0] == names[len(names) // 2]][0]
                rel = os.path.relpath(dirpath, root)
                sequences.append({
                    'path': dirpath,
                    'name': os.path.basename(dirpath.rstrip(os.sep)),
                    'folder': rel_root if rel == '.' else f'{rel_root}/{rel}',
                    'app': label,
                    'count': len(media),
                    'size': size,
                    'mtime': latest,
                    'kind': _kind(os.path.splitext(sample[0])[1].lower()) or 'image',
                    'sample': sample[1],
                    'ext': os.path.splitext(sample[0])[1].lower(),
                })
                n_seqs += 1
                total += size
                dirnames[:] = []  # a frame dump's children are never gallery items
                continue
            for fn, fp, kind, st in media:
                rel = os.path.relpath(dirpath, root)
                files.append({
                    'path': fp,
                    'name': fn,
                    'folder': rel_root if rel == '.' else f'{rel_root}/{rel}',
                    'app': label,
                    'kind': kind,
                    'size': st.st_size,
                    'mtime': st.st_mtime,
                    'ext': os.path.splitext(fn)[1].lower(),
                })
                n_files += 1
                total += st.st_size
        roots_out.append({
            'app': label, 'path': root,
            'files': n_files, 'sequences': n_seqs, 'size': total,
        })

    files.sort(key=lambda f: f['mtime'], reverse=True)
    sequences.sort(key=lambda s: s['mtime'], reverse=True)
    data = {
        'success': True,
        'at': now,
        'roots': roots_out,
        'files': files,
        'sequences': sequences,
        # False on a box without ffmpeg (a fresh Windows install): the card says
        # so instead of leaving the video tiles blank with no explanation.
        'ffmpeg': shutil.which('ffmpeg') is not None,
        'totals': {
            'files': len(files),
            'sequences': len(sequences),
            'size': sum(f['size'] for f in files) + sum(s['size'] for s in sequences),
        },
    }
    _scan_cache['at'] = now
    _scan_cache['data'] = data
    return data


def find_entry(path):
    """The scan entry (file or sequence) whose path matches, or None."""
    rp = os.path.realpath(os.path.expanduser(path))
    data = scan_gallery()
    for coll in (data['sequences'], data['files']):
        for e in coll:
            if e['path'] == rp:
                return e
    return None


# ---------------------------------------------------------------------------
# Thumbnails (ffmpeg — handles png/webp/gif AND video first-frames)
# ---------------------------------------------------------------------------

def thumb_for(path, mtime=None):
    """Generate/return a cached thumbnail path for an image or video.
    Audio and unknown types return None (the card shows an icon instead)."""
    rp = under_root(path)
    if rp is None or not os.path.isfile(rp):
        return None
    ext = os.path.splitext(rp)[1].lower()
    kind = _kind(ext)
    if kind not in ('image', 'video'):
        return None
    try:
        mt = float(mtime) if mtime is not None else os.stat(rp).st_mtime
    except (OSError, ValueError):
        if mtime is None:
            return None
        mt = os.stat(rp).st_mtime if os.path.isfile(rp) else 0
    key = hashlib.sha1(f'{rp}|{int(mt)}'.encode()).hexdigest()[:20]
    out = os.path.join(_THUMB_DIR, key + '.jpg')
    if os.path.isfile(out):
        return out
    os.makedirs(_THUMB_DIR, exist_ok=True)
    if shutil.which('ffmpeg') is None:
        # No ffmpeg — a fresh Windows box, a minimal Linux install. A video
        # first-frame genuinely needs it; an image tile does not: hand back the
        # image and let the browser scale it, so the card shows real tiles
        # instead of the blank squares a failed ffmpeg call used to leave.
        return rp if kind == 'image' else None
    tmp = out + '.tmp.jpg'
    cmd = ['ffmpeg', '-y', '-loglevel', 'quiet', '-i', rp,
           '-frames:v', '1', '-vf', "scale='min(400,iw)':-2", tmp]
    try:
        subprocess.run(cmd, timeout=12, capture_output=True)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
        os.replace(tmp, out)
        return out
    try:
        os.remove(tmp)
    except OSError:
        pass
    return None


def thumbs_gc(max_age_days=30):
    """Drop cached thumbs older than max_age_days (called at startup)."""
    try:
        cutoff = time.time() - max_age_days * 86400
        for fn in os.listdir(_THUMB_DIR):
            fp = os.path.join(_THUMB_DIR, fn)
            if os.path.isfile(fp) and os.stat(fp).st_mtime < cutoff:
                os.remove(fp)
    except (FileNotFoundError, OSError):
        pass


# ---------------------------------------------------------------------------
# Preview transcode (WebM) — for a window that cannot decode H.264
# ---------------------------------------------------------------------------
#
# The Manager's own desktop window is a QtWebEngine view, and the pip wheel is
# built without proprietary codecs: there, canPlayType('video/mp4;
# codecs="avc1.42E01E"') answers '' and an MP4 lightbox is a black frame plus
# MEDIA_ERR_SRC_NOT_SUPPORTED — which reads to the user as "none of the videos
# play", while the same clip plays in Chrome/Firefox/Edge and on a phone. VP8 +
# Opus in WebM are always in that build, so the card asks for a WebM copy of the
# clip when (and only when) its own codec probe says the original is undecodable.
# Encoding costs CPU the box also wants for its models, hence: cache it, keep it
# short (720p-class, CRF 32), one pass per source at a time, and give up on
# sources too big to convert on the spot.

_PREVIEW_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'config', 'media-previews')
PREVIEW_MAX_SRC_MB = 600
PREVIEW_TIMEOUT = 180
_preview_busy = {}
_preview_busy_lock = threading.Lock()


# The card's canPlayType probe LIES: a build whose media pipeline cannot decode
# H.264 (this harness's chrome-headless-shell, some QtWebEngine variants) still
# answers 'probably' to canPlayType('video/mp4; codecs="avc1.42E01E"'), then
# loads a <video> that never fires loadeddata and never fires error either — a
# silent stall that reads to the user as "play does nothing". The only honest
# probe is to decode a real file, so the card loads this 0.3 s black clip
# (generated once, cached) and demands loadeddata inside a timeout. It is
# written with +faststart so the moov atom leads and the load needs no seeks.
# The path is resolved from _PREVIEW_DIR at CALL time, not import time, so the
# suite's preview_dir fixture can point it at a scratch directory.


def codec_test_clip():
    """Cached ~KB H.264/AAC probe clip, or None if it cannot be made (no
    ffmpeg). Served at /api/media/gallery/codec-test.mp4 for the frontend's
    decode probe; 404 there means the card keeps its canPlayType heuristic."""
    target = os.path.join(_PREVIEW_DIR, 'codec-test.mp4')
    if os.path.isfile(target):
        return target
    if shutil.which('ffmpeg') is None:
        return None
    tmp = target + '.tmp.mp4'
    try:
        os.makedirs(_PREVIEW_DIR, exist_ok=True)
        subprocess.run(
            ['ffmpeg', '-y', '-loglevel', 'quiet',
             '-f', 'lavfi', '-i', 'color=c=black:s=32x32:r=8',
             '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=mono',
             '-t', '0.3',
             '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
             '-profile:v', 'baseline', '-level', '3.0',
             '-movflags', '+faststart',
             '-c:a', 'aac', '-b:a', '32k', tmp],
            timeout=30, capture_output=True)
        if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, target)
            return target
    except (subprocess.TimeoutExpired, OSError):
        pass
    try:
        if os.path.isfile(tmp):
            os.remove(tmp)
    except OSError:
        pass
    return None


def preview_for(path, mtime=None):
    """Cached WebM copy of a video or audio file, or None when one cannot be
    made (no ffmpeg, not media, source too big, encode failed/timed out). The
    caller serves the original file in that case and the card says the window
    cannot play it — the Reveal button still opens it in a real player.

    Audio is included because the same window that lacks H.264 lacks MP3/AAC:
    the QtWebEngine build is built without proprietary codecs, so an mp3 in the
    lightbox is silence plus a media error there too.
    """
    rp = under_root(path)
    if rp is None or not os.path.isfile(rp):
        return None
    kind = _kind(os.path.splitext(rp)[1].lower())
    if kind not in ('video', 'audio'):
        return None
    try:
        mt = float(mtime) if mtime is not None else os.stat(rp).st_mtime
        size = os.path.getsize(rp)
    except (OSError, ValueError):
        return None
    if size > PREVIEW_MAX_SRC_MB * 1024 * 1024:
        return None
    # The profile tag is part of the key: changing the encoder settings below
    # invalidates the cache instead of serving years-old quality forever.
    tag = 'opus-96' if kind == 'audio' else 'vp8-720'
    key = hashlib.sha1(f'{rp}|{int(mt)}|{tag}'.encode()).hexdigest()[:20]
    out = os.path.join(_PREVIEW_DIR, key + '.webm')
    if os.path.isfile(out):
        return out
    if shutil.which('ffmpeg') is None:
        return None
    with _preview_busy_lock:
        ev = _preview_busy.get(key)
        first = ev is None
        if first:
            ev = threading.Event()
            _preview_busy[key] = ev
    if not first:
        # Already encoding (arrow-key browsing re-requests the same clip, and a
        # remount does too). Wait instead of starting a second VP8 pass.
        ev.wait(PREVIEW_TIMEOUT)
        return out if os.path.isfile(out) else None
    tmp = out + '.tmp.webm'
    try:
        os.makedirs(_PREVIEW_DIR, exist_ok=True)
        cmd = (['ffmpeg', '-y', '-loglevel', 'quiet', '-i', rp, '-vn',
                '-c:a', 'libopus', '-b:a', '96k', '-ac', '2', tmp]
               if kind == 'audio' else
               ['ffmpeg', '-y', '-loglevel', 'quiet', '-i', rp,
                '-vf', "scale='min(1280,iw)':-2",
                '-c:v', 'libvpx', '-crf', '32', '-b:v', '0', '-cpu-used', '5',
                '-c:a', 'libopus', '-b:a', '96k', '-ac', '2', tmp])
        try:
            subprocess.run(cmd, timeout=PREVIEW_TIMEOUT, capture_output=True)
        except (subprocess.TimeoutExpired, OSError):
            pass
        if os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return out
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None
    finally:
        with _preview_busy_lock:
            mine = _preview_busy.pop(key, None)
        if mine is not None:
            mine.set()


def previews_gc(max_age_days=14):
    """Drop cached preview transcodes older than max_age_days (startup)."""
    try:
        cutoff = time.time() - max_age_days * 86400
        for fn in os.listdir(_PREVIEW_DIR):
            fp = os.path.join(_PREVIEW_DIR, fn)
            if os.path.isfile(fp) and os.stat(fp).st_mtime < cutoff:
                os.remove(fp)
    except (FileNotFoundError, OSError):
        pass


# ---------------------------------------------------------------------------
# Trash (XDG Freedesktop — lands in the desktop Trash, restorable)
# ---------------------------------------------------------------------------

_TRASH_HOME = os.path.expanduser('~/.local/share/Trash')


def _trash_dir_for(path):
    """Same-volume trash if the path lives on another filesystem (external
    drives get a .Trash-$uid there), else the home trash."""
    try:
        if os.stat(os.path.dirname(path) or '/').st_dev == os.stat(_TRASH_HOME).st_dev:
            return _TRASH_HOME
    except OSError:
        return _TRASH_HOME
    base = os.path.dirname(path)
    while base != '/' and not os.path.isdir(base):
        base = os.path.dirname(base)
    uid = pc.uid_gid()[0]
    if uid is None:            # no host uid here; _TRASH_HOME is an XDG path anyway
        return _TRASH_HOME
    tdir = os.path.join(base, f'.Trash-{uid}')
    try:
        os.makedirs(os.path.join(tdir, 'files'), exist_ok=True)
        return tdir
    except OSError:
        return _TRASH_HOME


def _win_recycle(rp):
    r"""The freedesktop Trash below is an XDG construct. On Windows it would
    create ~/.local/share/Trash as a plain folder the Recycle Bin ignores, so
    'Delete' would look like it worked and leave the file unrecoverable from
    any UI. .NET's FileIO (in-box, no dependency) sends it to the real Recycle
    Bin instead.

    The path travels in an environment variable, never as a trailing -Command
    argument: PowerShell parses extra arguments as script tokens, so a bare
    C:\Users\... path was an 'Unexpected token' parse error and Delete answered
    ok=false with the file still on disk (proved on a Windows guest).
    """
    ps = shutil.which('powershell') or shutil.which('pwsh')
    if not ps:
        return False, 'no PowerShell available to reach the Recycle Bin — nothing deleted'
    fn = 'DeleteDirectory' if os.path.isdir(rp) else 'DeleteFile'
    code = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::" + fn +
            "($env:LLM_MANAGER_TRASH_PATH,'OnlyErrorDialogs','SendToRecycleBin')")
    try:
        r = subprocess.run([ps, '-NoProfile', '-NonInteractive', '-Command', code],
                           env=dict(os.environ, LLM_MANAGER_TRASH_PATH=rp),
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f'recycle failed ({exc})'
    if r.returncode != 0:
        return False, ((r.stderr or '').strip() or 'recycle failed')[:200]
    return True, 'moved to the Recycle Bin'


def to_trash(path):
    """Move a file or directory to the freedesktop Trash (with .trashinfo).
    Returns (ok, message)."""
    rp = under_root(path)
    if rp is None or not os.path.exists(rp):
        return False, 'not a gallery path (or already gone)'
    if pc.IS_WINDOWS:
        return _win_recycle(rp)
    name = os.path.basename(rp)
    tdir = _trash_dir_for(rp)
    files_dir = os.path.join(tdir, 'files')
    info_dir = os.path.join(tdir, 'info')
    os.makedirs(files_dir, exist_ok=True)
    os.makedirs(info_dir, exist_ok=True)
    dest = os.path.join(files_dir, name)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(files_dir, f'{name}.{n}')
        n += 1
    info_name = os.path.basename(dest)
    try:
        shutil.move(rp, dest)
    except (OSError, shutil.Error) as e:
        return False, str(e)
    try:
        with open(os.path.join(info_dir, info_name + '.trashinfo'), 'w') as f:
            f.write('[Trash Info]\n'
                    f'Path={rp}\n'
                    f'DeleteDate={time.strftime("%Y-%m-%dT%H:%M:%S")}\n')
    except OSError:
        pass  # still trashed, just not annotated
    return True, dest


def reveal_folder(path):
    """Open the containing folder in the desktop file manager (best effort)."""
    rp = under_root(path)
    if rp is None:
        return False, 'not a gallery path'
    return _reveal_path(rp)


def reveal_any(path):
    """Open an arbitrary existing path in the desktop file manager (the
    Model Map reveals model dirs, venvs, rogue files across any scanned
    drive). Backend is loopback-only; the only effect is opening the
    containing folder of something that exists on disk."""
    try:
        rp = os.path.realpath(os.path.expanduser(path))
    except (OSError, ValueError):
        return False, 'bad path'
    if not os.path.exists(rp):
        return False, 'path does not exist'
    return _reveal_path(rp)


def _reveal_path(rp):
    if pc.IS_WINDOWS:
        # None of the XDG machinery below exists here, and os.getuid() in it
        # raised AttributeError, so 'Show in folder' 500'd on a Windows box.
        # explorer.exe cannot highlight a folder the way /select highlights a
        # file, so open the folder that contains it.
        folder = rp if os.path.isdir(rp) else os.path.dirname(rp)
        try:
            subprocess.Popen(['explorer.exe', folder],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             **pc.detached_kwargs())
            return True, 'explorer'
        except OSError as exc:
            return False, f'explorer could not open the folder ({exc})'
    folder = rp if os.path.isdir(rp) else os.path.dirname(rp)
    env = dict(os.environ)
    if not env.get('DISPLAY') and not env.get('WAYLAND_DISPLAY'):
        env.setdefault('DISPLAY', ':0')
        uid = pc.uid_gid()[0]
        if uid is not None:
            runtime = f"/run/user/{uid}"
            if os.path.isdir(os.path.join(runtime, 'wayland-0')):
                env['WAYLAND_DISPLAY'] = 'wayland-0'
                env['XDG_RUNTIME_DIR'] = runtime
    for opener in (['xdg-open', folder], ['dolphin', folder], ['nautilus', folder]):
        try:
            subprocess.Popen(opener, env=env, **pc.detached_kwargs(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, opener[0]
        except OSError:
            continue
    return False, 'no file manager found (xdg-open/dolphin/nautilus)'
