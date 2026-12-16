"""Loader base class + shared helpers."""
import glob
import json
import os
import re
import subprocess
import shutil

from platform_compat import IS_WINDOWS

# ---------------------------------------------------------------------------
# Platform config (machine-specific knobs, auto-created with sane defaults)
# ---------------------------------------------------------------------------

# One shared config tree: LLM_MANAGER_CONFIG_DIR (set by the AppImage and the
# service units) points every Manager variant at the same directory. Unset
# (plain repo/dev runs) keeps the historic config/ next to the code.
PLATFORM_CONFIG_DIR = (os.environ.get('LLM_MANAGER_CONFIG_DIR')
                       or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config'))
PLATFORM_CONFIG_FILE = os.path.join(PLATFORM_CONFIG_DIR, 'platform.json')

DEFAULT_PLATFORM_CONFIG = {
    # Where to look for HF safetensors models (vLLM)
    "hf_cache": "~/.cache/huggingface",
    # Directories to scan for GGUF files (llama.cpp)
    "gguf_dirs": ["~/models/gguf"],
    # Auto-apply Hermes VCC to every Hermes profile created later
    # ('vcc' = on, '' = stock compaction). Set by the Hermes Profiles card.
    "vcc_auto_engine": "",
    # Extra model dirs to scan (any loader)
    "extra_model_dirs": [],
    # Dirs scanned for the Model Map only — model homes the manager doesn't
    # serve itself (Strata, ComfyUI, Radiance, paiton caches, …). Never
    # fed to the service picker.
    "model_map_dirs": [],
    # Auto-scan the mount points of real physical drives (every mounted block
    # device except the root filesystem). Drive mounts can be individually
    # excluded in drive_scan_exclude (by mount point).
    "scan_drive_mounts": True,
    "drive_scan_exclude": [],
    # Extra folders the Media Curation card watches (beyond ComfyUI's output
    # and every installed media backend's output dirs). Supports ~.
    "media_gallery_dirs": [],
    # Base for auto-assigned service ports
    "port_base": 8000,
    # Never assign these ports
    "reserved_ports": [3000, 9000, 11434, 45987, 8188],
    # Where generated start/stop scripts live (relative to the repo root)
    "generated_scripts_dir": "scripts/generated",
}


def load_platform_config():
    """Load config/platform.json (merging over defaults); create it if absent."""
    cfg = dict(DEFAULT_PLATFORM_CONFIG)
    try:
        with open(PLATFORM_CONFIG_FILE) as f:
            cfg.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        os.makedirs(os.path.dirname(PLATFORM_CONFIG_FILE), exist_ok=True)
        with open(PLATFORM_CONFIG_FILE, 'w') as f:
            json.dump(DEFAULT_PLATFORM_CONFIG, f, indent=4)
    return cfg


# ---------------------------------------------------------------------------
# Mounted-drive discovery — real physical drives join the model scans
# ---------------------------------------------------------------------------

_DRIVE_SCAN_FSTYPES = {'ext2', 'ext3', 'ext4', 'btrfs', 'xfs', 'f2fs',
                       'vfat', 'exfat', 'ntfs', 'ntfs3', 'zfs', 'nilfs2'}
_DRIVE_SCAN_MIN_GB = 20.0
_drive_roots_cache = {'at': 0.0, 'roots': []}


def _base_device(dev):
    """Partition path -> whole-disk name (nvme0n1p2 -> nvme0n1, sda1 -> sda)."""
    d = os.path.basename(str(dev).replace('/dev/mapper/', '').split('/')[-1])
    if re.fullmatch(r'nvme\d+n\d+p\d+', d):
        d = re.sub(r'p\d+$', '', d)
    elif re.fullmatch(r'[a-z]+\d+', d):
        d = re.sub(r'\d+$', '', d)
    return d


def discovered_drive_roots(max_age=60.0):
    """Mount points of real physical drives (0.5.361).

    One entry per mounted block device ≥ 20 GB with a real filesystem —
    btrfs subvolume mounts of one device collapse to a single root (the
    shortest mount path wins). The root filesystem is skipped: its models
    come from the configured dirs, and walking all of '/' in the model
    pickers would stall them. Returns [{path, device, size_gb, free_gb}],
    cached for max_age seconds (mount tables change rarely).
    """
    import time
    now = time.time()
    if now - _drive_roots_cache['at'] < max_age:
        return _drive_roots_cache['roots']
    roots = []
    try:
        import psutil
        parts = psutil.disk_partitions(all=False)
        # The device hosting '/' is the OS drive — its subvolume mounts
        # (/srv, /var/…) are not separate drives and its models come from
        # the configured dirs; skip the whole device.
        root_dev = ''
        for p in parts:
            if p.mountpoint == '/':
                root_dev = _base_device(p.device)
                break
        best = {}
        for p in parts:
            fst = (p.fstype or '').lower()
            if fst not in _DRIVE_SCAN_FSTYPES:
                continue
            mnt = p.mountpoint
            if mnt == '/' or mnt.startswith(('/home', '/snap', '/proc', '/sys', '/dev', '/tmp')):
                continue
            dev = _base_device(p.device)
            if not dev or dev.startswith('loop'):
                continue
            if dev == root_dev:
                continue
            try:
                u = psutil.disk_usage(mnt)
            except OSError:
                continue
            if u.total < _DRIVE_SCAN_MIN_GB * 1024 ** 3:
                continue
            cur = best.get(dev)
            if cur is None or (len(mnt), -u.total) < (len(cur['path']), -cur['size_gb']):
                best[dev] = {'path': mnt, 'device': dev,
                             'size_gb': round(u.total / 1024 ** 3),
                             'free_gb': round(u.free / 1024 ** 3)}
        roots = sorted(best.values(), key=lambda d: d['path'])
    except Exception:
        roots = []
    _drive_roots_cache['at'] = now
    _drive_roots_cache['roots'] = roots
    return roots


def model_scan_drive_roots(cfg=None):
    """Drive mount points that should be scanned (config-filtered)."""
    cfg = cfg or load_platform_config()
    if not cfg.get('scan_drive_mounts', True):
        return []
    excl = {os.path.normpath(e) for e in cfg.get('drive_scan_exclude', [])}
    return [d for d in discovered_drive_roots() if d['path'] not in excl]


def gguf_scan_roots(cfg=None):
    """Every directory GGUF downloads + the GGUF picker treat as first-class:
    configured gguf_dirs/extra_model_dirs plus scanned drive mounts."""
    cfg = cfg or load_platform_config()
    roots = [expand(b) for b in cfg.get('gguf_dirs', []) + cfg.get('extra_model_dirs', [])]
    roots += [d['path'] for d in model_scan_drive_roots(cfg)]
    return roots


def gguf_sidecar(name):
    """True for GGUFs that accompany a real model instead of being one:
    mmproj-* vision projectors and mtp-* MTP/spec-decode heads. build_service
    auto-detects these as siblings (Picture reading / Draft layer controls);
    starting a server ON one is always broken, so pickers hide them. The
    Model Map inventory scan deliberately does NOT use this."""
    n = (name or '').lower()
    return 'mmproj' in n or n.startswith('mtp-') or '.mtp-' in n


def _run(cmd, timeout=10):
    """subprocess.run wrapper (never raises).

    Runs with the augmented PATH — the manager's systemd user service has a
    minimal PATH, so user-installed tools (ollama, lms, docker in
    /usr/local/bin) would otherwise be invisible to these calls.
    """
    try:
        env = dict(os.environ)
        env['PATH'] = _extra_path()
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except Exception:
        return None


def expand(p):
    p = os.path.expanduser(p)
    return os.path.normpath(p) if IS_WINDOWS else p  # '~/x' -> C:\Users\me\x, not C:\Users\me/x


_TAIL_CHUNK = 64 * 1024
TAIL_MAX_BYTES = 512 * 1024


def tail_file(path, lines, max_bytes=TAIL_MAX_BYTES):
    """The last `lines` lines of a log file, read directly instead of shelling
    out to `tail` — `tail` is not a Windows command, and it is a spawned
    process per log poll for no gain.

    Reads backwards from the end in chunks and stops as soon as enough
    newlines are in hand, so a 500 MB vLLM log costs the same as a small one;
    `max_bytes` bounds the work for a log with almost no newlines (a progress
    bar that only writes \\r is the classic case). Returns '' if unreadable.
    """
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            want = max(1, int(lines))
            data = b''
            while pos > 0 and data.count(b'\n') < want + 1 and len(data) < max_bytes:
                step = min(_TAIL_CHUNK, max_bytes - len(data), pos)
                if step <= 0:
                    break
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
        text = data.decode('utf-8', errors='replace')
        if IS_WINDOWS:
            text = text.replace('\r\n', '\n')
        return ''.join(text.splitlines(keepends=True)[-want:])
    except OSError:
        return ''


def _scripts_dir(cfg=None):
    """Resolve the generated-scripts directory.

    Relative paths are resolved against the repo root (the parent of the
    loaders/ dir), so the config works on any machine regardless of where the
    repo is cloned — no hardcoded /home/<user> paths.
    """
    cfg = cfg or load_platform_config()
    d = expand(cfg.get('generated_scripts_dir', 'scripts/generated'))
    if not os.path.isabs(d):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = os.path.join(repo_root, d)
    return d


def _secrets_dir(cfg=None):
    """Where per-service secrets (Strata/Radiance API keys) live.

    Same shared-tree rule as the config: LLM_MANAGER_CONFIG_DIR points every
    Manager variant (the installed service, the AppImage private stack and its
    units) at one directory, so a card has exactly ONE key no matter which
    Manager starts it. With the key file next to the code instead, each variant
    minted and read its own: the container came up with one key, Hermes was
    handed the other, and every chat to that card died with
    HTTP 401 "missing or wrong API key".
    """
    cfg = cfg or load_platform_config()
    d = expand(cfg.get('service_key_dir') or os.path.join(PLATFORM_CONFIG_DIR, 'keys'))
    if not os.path.isabs(d):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        d = os.path.join(repo_root, d)
    os.makedirs(d, exist_ok=True)
    return d


def service_key_file(kind, key, cfg=None):
    """Path of a service's API-key file, adopting the legacy per-code-tree one.

    The first call after the move copies scripts/generated/<kind>_<key>.key, so
    an existing card keeps the key its clients already use.
    """
    path = os.path.join(_secrets_dir(cfg), f'{kind}_{key}.key')
    if not os.path.exists(path):
        legacy = os.path.join(_scripts_dir(cfg), f'{kind}_{key}.key')
        if os.path.exists(legacy):
            try:
                shutil.copyfile(legacy, path)
                os.chmod(path, 0o600)
            except OSError:
                pass
    return path


def pid_file(key, cfg=None):
    """PID file a Windows start script writes and its stop script reads."""
    return os.path.join(_scripts_dir(cfg), f'mgr_{key}.pid')


def _extra_path():
    """PATH for subprocess/which: the service's PATH + common user bin dirs.

    The manager runs as a systemd user service with a minimal PATH
    (/opt/rocm/bin:/usr/bin:/bin), so user-installed tools (ollama in
    /usr/local/bin, lms in ~/.lmstudio/bin) are invisible to plain
    shutil.which. Augment the search path for detection + generated scripts.
    """
    base = os.environ.get('PATH', '/usr/bin:/bin')
    extras = ['/usr/local/bin', expand('~/.lmstudio/bin'), expand('~/.local/bin'),
              expand('~/.cargo/bin'), '/opt/rocm/bin']
    if IS_WINDOWS:
        # Where scripts\windows\ installers put things; a fresh install's
        # user-PATH change only reaches processes started after it.
        extras = [expand('~/llama.cpp/bin'), expand('~/.lmstudio/bin'),
                  os.path.join(os.environ.get('LOCALAPPDATA', expand('~')), 'Programs', 'Ollama')]
    parts = base.split(os.pathsep)
    for e in extras:
        if e not in parts:
            parts.append(e)
    return os.pathsep.join(parts)


def which(name):
    """shutil.which with the augmented PATH."""
    return shutil.which(name, path=_extra_path())


# ---------------------------------------------------------------------------
# Shared model scanning
# ---------------------------------------------------------------------------

def scan_hf_cache(cfg=None):
    """Scan the HF hub cache for model repos (safetensors).

    Returns [{'name': 'org/repo', 'path': abs, 'size_gb': float, 'format': 'safetensors'}]
    """
    cfg = cfg or load_platform_config()
    hub = os.path.join(expand(cfg.get('hf_cache', '~/.cache/huggingface')), 'hub')
    models = []
    for d in sorted(glob.glob(os.path.join(hub, 'models--*'))):
        repo = d[len(hub) + 1 + len('models--'):]  # +1 for the path separator
        repo = repo.replace('--', '/', 1) if '--' in repo else repo
        # only count repos with actual weights
        blobs = os.path.join(d, 'snapshots')
        has_safetensors = False
        total = 0
        for root, _, files in os.walk(blobs):
            for f in files:
                if f.endswith(('.safetensors', '.bin', '.gguf')):
                    has_safetensors = True
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
        if has_safetensors:
            models.append({
                'name': repo,
                'path': d,
                'size_gb': round(total / 1024 ** 3, 1),
                'format': 'safetensors' if any(
                    f.endswith('.safetensors') for f in os.listdir(d) if os.path.isdir(os.path.join(d, f))
                ) else 'weights',
                'source': 'hf_cache',
            })
    return models


def scan_gguf_dirs(cfg=None):
    """Scan configured GGUF directories + scanned drive mounts for .gguf files."""
    cfg = cfg or load_platform_config()
    models = []
    for base in gguf_scan_roots(cfg):
        root = expand(base)
        if not os.path.isdir(root):
            continue
        found = []
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            dirnames[:] = [d for d in dirnames if d.lower() not in MODEL_MAP_SKIP_DIRS]
            for name in filenames:
                if name.lower().endswith('.gguf') and not gguf_sidecar(name):
                    found.append(os.path.join(dirpath, name))
        for f in sorted(found):
            try:
                size = os.path.getsize(f)
            except OSError:
                continue
            name = os.path.basename(f)
            models.append({
                'name': name,
                'path': f,
                'size_gb': round(size / 1024 ** 3, 1),
                'format': 'gguf',
                'source': 'gguf_dir',
            })
    return models


# Weight file extensions the model map recognizes.
MODEL_MAP_WEIGHT_EXTS = ('.gguf', '.safetensors', '.bin', '.rad', '.pt', '.torch', '.onnx')
# Trees that never hold weight files.
MODEL_MAP_SKIP_DIRS = {
    'node_modules', '.git', '__pycache__', 'venv', '.venv', 'site-packages',
    '.npm', '.cache', 'lost+found',
    # game libraries: enormous file counts, never hold model weights
    'steamlibrary', 'steamapps', 'steam', '.steam',
}
# Basenames that carry no identity of their own — prefix with parent dir.
_GENERIC_WEIGHT_PREFIXES = ('model', 'weights', 'pytorch_model', 'consolidated')


def scan_model_map_dirs(cfg=None):
    """Scan the configured model-map dirs for weight files of ANY format.

    These dirs hold models the manager doesn't serve directly (Strata,
    ComfyUI, Radiance, paiton caches) — results feed the Model Map only.
    Multi-shard files (…00001-of-00002) are grouped into one model;
    generic basenames (model.safetensors) get their parent dir as a name
    prefix so several of them stay distinguishable.
    """
    cfg = cfg or load_platform_config()
    models = []
    seen_paths = set()
    drive_roots = [d['path'] for d in model_scan_drive_roots(cfg)]
    for root_base in list(cfg.get('model_map_dirs', [])) + drive_roots:
        root = expand(root_base)
        if not os.path.isdir(root):
            continue
        shards = {}
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
            dirnames[:] = [d for d in dirnames if d.lower() not in MODEL_MAP_SKIP_DIRS]
            for name in filenames:
                ext = os.path.splitext(name)[1].lower()
                if ext not in MODEL_MAP_WEIGHT_EXTS:
                    continue
                p = os.path.join(dirpath, name)
                try:
                    size = os.path.getsize(p)
                except OSError:
                    continue
                stem = os.path.splitext(name)[0]
                sm = re.search(r'^(.*?)-\d{4,5}-of-\d{4,5}$', stem)
                lm = re.search(r'^(.*?)[-_]L?\d{2,5}$', stem)
                if sm:
                    key = (dirpath, sm.group(1))
                    e = shards.setdefault(key, {'name': sm.group(1), 'size': 0, 'path': p, 'dir': dirpath, 'kind': 'shard'})
                    e['size'] += size
                    continue
                if lm:
                    # per-layer files (w3rot-L00…L63) — group when siblings
                    # share the same stem in the same dir
                    key = (dirpath, lm.group(1), ext)
                    e = shards.setdefault(key, {'name': lm.group(1), 'size': 0, 'path': p, 'dir': dirpath, 'kind': 'layer'})
                    e['size'] += size
                    continue
                if p in seen_paths:
                    continue
                seen_paths.add(p)
                base_name = stem.lower()
                generic = base_name.startswith(_GENERIC_WEIGHT_PREFIXES)
                parent = os.path.basename(dirpath)
                display = (f'{parent}/{name}' if (generic and parent) else name)
                models.append({
                    'name': display,
                    'path': p,
                    'size_gb': round(size / 1024 ** 3, 2),
                    'format': ext.lstrip('.'),
                    'source': 'map_dir',
                    'loaders': [],
                })
        for e in shards.values():
            ext = os.path.splitext(e['path'])[1]
            stem = e['name']
            parent = os.path.basename(e['dir'])
            if e.get('kind') == 'layer':
                # per-layer group: the parent dir IS the model identity
                display = parent or f'{stem}{ext}'
            else:
                generic = stem.lower().startswith(_GENERIC_WEIGHT_PREFIXES)
                display = f'{parent}/{stem}{ext}' if (generic and parent) else f'{stem}{ext}'
            models.append({
                'name': display,
                'path': e['path'],
                'size_gb': round(e['size'] / 1024 ** 3, 2),
                'format': ext.lstrip('.'),
                'source': 'map_dir',
                'loaders': [],
            })
    return models


def ollama_store_models():
    """Scan ollama's model store manifests without needing a running server.

    The manifest files ARE the tags ('latest', '135m') — no extension, JSON
    body listing layer sizes — so report the real disk footprint and the
    name:tag the CLI accepts. (An older scan looked for *.json here and found
    nothing; a newer one reported flat 0.0 GB, which the Add-service dialog
    then hid as 'no local weight'.)
    """
    import json as _json
    out = []
    store = expand('~/.ollama/models/manifests')
    if not os.path.isdir(store):
        return out
    for root, _, files in os.walk(store):
        for tag in files:
            mf = os.path.join(root, tag)
            try:
                with open(mf) as f:
                    d = _json.load(f)
                layers = d.get('layers') or []
            except (OSError, ValueError):
                continue
            repo = os.path.basename(root)          # .../<registry>/<org>/<repo>/<tag-file>
            size = sum(int(l.get('size') or 0) for l in layers)
            size += int((d.get('config') or {}).get('size') or 0)
            out.append({
                'name': repo if tag == 'latest' else f'{repo}:{tag}',
                'path': mf,
                'size_gb': round(size / 1024 ** 3, 1),
                'format': 'gguf',
                'source': 'ollama_store',
            })
    return out


def scan_all_model_dirs(cfg=None):
    """Unified scan of ALL known model locations across loaders.

    Returns a list of model dicts, each tagged with:
      - name: model name (basename or repo name)
      - path: absolute path (or None for store-based models)
      - size_gb: size in GB (0.0 if unknown)
      - format: 'safetensors' | 'gguf' | 'bin' | 'weights'
      - source: where it was found ('hf_cache', 'gguf_dir', 'ollama_store',
                'lmstudio_models', 'ollama_api', 'ollama_cli', 'service')
      - loaders: list of loader keys that can load this model (based on format)

    Deduplicates by (name, source).
    """
    cfg = cfg or load_platform_config()
    models = []
    seen = set()

    def _add(m):
        key = (m['name'], m['source'])
        if key not in seen:
            seen.add(key)
            models.append(m)

    # 1) HF cache (vllm)
    for m in scan_hf_cache(cfg):
        m['loaders'] = ['vllm']
        _add(m)

    # 2) GGUF dirs (llama_cpp, lmstudio)
    for m in scan_gguf_dirs(cfg):
        m['loaders'] = ['llama_cpp', 'lmstudio']
        _add(m)

    # 3) LM Studio models dir (~/.lmstudio/models)
    lmstudio_models_dir = expand('~/.lmstudio/models')
    if os.path.isdir(lmstudio_models_dir):
        for f in sorted(glob.glob(os.path.join(lmstudio_models_dir, '**', '*.gguf'), recursive=True)):
            try:
                size = os.path.getsize(f)
            except OSError:
                continue
            # Skip vision projectors + MTP heads (prefix AND suffix namings)
            if gguf_sidecar(os.path.basename(f)):
                continue
            name = os.path.basename(f)
            _add({
                'name': name,
                'path': f,
                'size_gb': round(size / 1024 ** 3, 1),
                'format': 'gguf',
                'source': 'lmstudio_models',
                'loaders': ['lmstudio', 'llama_cpp'],
            })

    # 4) Ollama store (~/.ollama/models/manifests)
    for m in ollama_store_models():
        m['loaders'] = ['ollama']
        _add(m)

    return models


def next_free_port(cfg=None):
    """Next free port from port_base, skipping reserved + in-use + existing services."""
    import sys
    cfg = cfg or load_platform_config()
    base = int(cfg.get('port_base', 8000))
    reserved = set(cfg.get('reserved_ports', []))
    try:
        from app import SERVICES  # noqa: F401  (app.py imports loaders; avoid cycle)
        for svc in SERVICES.values():
            p = (svc.get('default_params') or {}).get('port')
            if p:
                reserved.add(int(p))
    except Exception:
        pass
    try:
        import psutil
        for conn in psutil.net_connections('inet'):
            if conn.status == 'LISTEN':
                reserved.add(conn.laddr.port)
    except Exception:
        pass
    port = base
    while port in reserved:
        port += 1
    return port


def make_service_key(loader_key, model):
    """Slug for a service key: <loader>_<model-slug> (unique-ish; caller de-dupes)."""
    slug = re.sub(r'[^a-z0-9]+', '_', (model or loader_key).lower()).strip('_')
    return f"{loader_key}_{slug}"[:40] or loader_key


def write_scripts(start_content, stop_content, key, cfg=None, *, encoding=None):
    """Write generated start/stop scripts; returns (start_path, stop_path).

    Prepends a PATH export after the shebang: the manager's systemd user
    service has a minimal PATH, and the scripts it runs inherit it —
    user-installed tools (ollama, lms, docker in /usr/local/bin) would
    otherwise be invisible to the generated scripts.
    """
    cfg = cfg or load_platform_config()
    d = _scripts_dir(cfg)
    os.makedirs(d, exist_ok=True)
    ext = '.ps1' if IS_WINDOWS else '.sh'
    start_path = os.path.join(d, f'mgr_{key}_start{ext}')
    stop_path = os.path.join(d, f'mgr_{key}_stop{ext}')

    def _with_path_header(content):
        lines = content.splitlines(keepends=True)
        if lines and lines[0].startswith('#!') and not IS_WINDOWS:
            lines.insert(1, f'export PATH="{_extra_path()}:$PATH"\n')
        return ''.join(lines)

    with open(start_path, 'w', encoding=encoding) as f:
        f.write(_with_path_header(start_content))
    with open(stop_path, 'w', encoding=encoding) as f:
        f.write(_with_path_header(stop_content))
    for p in (start_path, stop_path):
        # 0700, not 0755: these scripts can embed service API keys in their
        # env exports / argv, so no group/other access (CodeQL CWE-312).
        os.chmod(p, 0o700)
    return start_path, stop_path


# ---------------------------------------------------------------------------
# Loader base class
# ---------------------------------------------------------------------------

class Loader:
    key = None          # e.g. 'vllm'
    name = None         # display name
    param_schema = []   # [{name, label, type: int|float|select, default, min, max, step, options}]
    requires_model = True
    fixed_port = None   # loader runs on a fixed port (e.g. ollama 11434)
    # Port the Add-service dialog pre-fills when the loader has no fixed port
    # (matches build_service's `params.get('port') or <default>` fallback).
    default_port = None

    # Performance presets: ordered, vendor-gated bundles of engine flags that
    # build_service bakes in at start (card dropdown 'Perf preset'). Ordered by
    # expected impact for that loader — entry 0 MUST be id 'default' (no extra
    # flags, the engine's own auto choices). Entry shape:
    #   {'id', 'label', 'note'?, 'vendors'?: [amd|nvidia|intel],
    #    'env'?: {K: V} (exports), 'args'?: ['--flag value'...] (CLI args),
    #    'fields'?: [(config_key, value)] (config-file loaders, e.g. LM Studio)}
    # The whole list stays visible in the UI (so users can benchmark every
    # arm on any machine); arms may be multi-selected in any order — the
    # selection list IS the load order, and a selected arm whose 'vendors'
    # excludes the service's card is skipped at bake time.
    perf_presets = []

    def perf_selection(self, params):
        """Normalized, ordered list of selected perf arm ids. Accepts the
        legacy single-string form ('fa-on') and the multi-select list
        (['fa-on', 'mmq-kernels']) — list order IS load order.

        Tri-state:
          None (key absent or empty list) -> vendor baseline: the loader's
            perf_defaults for the service's vendor are applied at bake time.
          ['default']                     -> explicit engine-only: no arms,
            baseline suppressed (the pure-engine benchmark arm).
          [ids...]                        -> exactly those arms.
        """
        raw = (params or {}).get('perf_preset')
        if raw is None or raw == []:
            return None
        if isinstance(raw, str):
            raw = [raw]
        return [str(x) for x in raw if str(x) and str(x) != 'default']

    # Per-vendor curated baseline applied when the card has no explicit
    # selection. Loaders override; keep it to safe, note-backed picks —
    # everything opinionated stays opt-in.
    perf_defaults: dict = {}

    def perf_default_ids(self, vendor):
        """Baseline ids for a vendor (already vendor-applicable by build)."""
        return [str(x) for x in (self.perf_defaults.get(vendor) or [])]

    def perf_entries(self, params, vendor):
        """Resolve the selection in load order -> (entries, ids). Arms whose
        'vendors' excludes the service's card vendor are skipped. No explicit
        selection (None) resolves to the vendor baseline, so what the card
        shows as pre-selected is exactly what the start script bakes."""
        by_id = {p.get('id'): p for p in self.perf_presets}
        entries, ids = [], []
        sel = self.perf_selection(params)
        if sel is None:
            sel = self.perf_default_ids(vendor)
        for pid in sel:
            p = by_id.get(pid)
            if not p or (p.get('vendors') and vendor not in p['vendors']):
                continue
            entries.append(p)
            ids.append(pid)
        return entries, ids

    @staticmethod
    def perf_merge(entries):
        """Merge ordered entries -> (args, env, fields). Two arms touching the
        same CLI flag: the LATER arm wins (its position in load order). Same
        for env keys and config-file fields. Makes contradictory picks
        (fa-on + fa-off) deterministic instead of emitting both."""
        args, env, fields = [], {}, []
        for e in entries:
            for a in (e.get('args') or []):
                nm = str(a).split(maxsplit=1)[0]
                args = [x for x in args if str(x).split(maxsplit=1)[0] != nm]
                args.append(a)
            for k, v in (e.get('env') or {}).items():
                env[k] = v
            for k, v in (e.get('fields') or []):
                fields = [f for f in fields if f[0] != k]
                fields.append((k, v))
        return args, env, fields

    def detect(self):
        """-> {'installed': bool, 'version': str|None, 'detail': str|None}"""
        raise NotImplementedError

    def list_models(self):
        """-> [{'name', 'path'|None, 'size_gb', 'format', 'source'}]"""
        return []

    def build_service(self, key, model, params):
        """params: {'gpus': [..], 'port': int, **loader-specific from param_schema}
        Writes start/stop scripts and returns:
        {'service': <services.json entry dict>, 'start_script': path, 'stop_script': path}
        """
        raise NotImplementedError
