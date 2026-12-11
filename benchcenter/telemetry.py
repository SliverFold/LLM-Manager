"""Environment snapshot, live resource sampling and safety limits.

GPU numbers come from the manager's own /api/gpu (NVIDIA, AMD sysfs/rocm-smi,
whatever the dashboard already reads); without the manager a direct
nvidia-smi query is the fallback. A value nobody reported is None, never 0.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is in requirements.txt
    psutil = None

MB = 1024 * 1024


def _num(x):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


# ---------------------------------------------------------------- GPU sources

def gpus_from_manager(manager_url, timeout=4):
    if not manager_url:
        return None
    try:
        with urllib.request.urlopen(manager_url.rstrip('/') + '/api/gpu', timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    if isinstance(data, dict):
        data = data.get('gpus') or []
    return [normalize_gpu(g) for g in data if isinstance(g, dict)] if isinstance(data, list) else None


def gpus_from_nvidia_smi():
    exe = shutil.which('nvidia-smi')
    if not exe:
        return None
    q = 'index,name,memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu,driver_version'
    try:
        r = subprocess.run([exe, f'--query-gpu={q}', '--format=csv,noheader,nounits'],
                           capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out = []
    for line in r.stdout.strip().splitlines():
        p = [x.strip() for x in line.split(',')]
        if len(p) < 8:
            continue
        out.append(normalize_gpu({'index': p[0], 'name': p[1], 'vendor': 'nvidia',
                                  'memory_used': p[2], 'memory_total': p[3], 'temperature': p[4],
                                  'power_draw': p[5], 'utilization': p[6], 'driver_version': p[7]}))
    return out


def normalize_gpu(g):
    """Uniform GPU dict; MiB for memory. 0 for temperature/power from a
    source that does not report them would be a lie, so keep None when the
    field is missing or not a number."""
    def pos(key):
        v = _num(g.get(key))
        return v if v is not None and v >= 0 else None
    total = pos('memory_total')
    used = pos('memory_used')
    return {
        'index': int(_num(g.get('index')) or 0),
        'name': str(g.get('name') or 'GPU'),
        'vendor': (g.get('vendor') or _vendor_from_name(g.get('name'))),
        'memory_total_mb': total if total else None,
        'memory_used_mb': used if total else None,
        'memory_free_mb': (total - used) if (total and used is not None) else None,
        'temperature_c': pos('temperature') or None,
        'power_w': pos('power_draw') or None,
        'utilization_pct': pos('utilization'),
        'driver_version': g.get('driver_version'),
    }


def _vendor_from_name(name):
    n = str(name or '').lower()
    if any(k in n for k in ('nvidia', 'geforce', 'rtx', 'quadro', 'tesla')):
        return 'nvidia'
    if any(k in n for k in ('amd', 'radeon', 'instinct')):
        return 'amd'
    if any(k in n for k in ('intel', 'arc')):
        return 'intel'
    return None


class GpuReader:
    """Manager first, nvidia-smi second, [] (CPU-only / unknown) last."""

    def __init__(self, manager_url=None):
        self.manager_url = manager_url
        self.source = None

    def read(self):
        g = gpus_from_manager(self.manager_url)
        if g is not None:
            self.source = 'manager'
            return g
        g = gpus_from_nvidia_smi()
        if g is not None:
            self.source = 'nvidia-smi'
            return g
        self.source = None
        return []


# ---------------------------------------------------------------- snapshot

def _cpu_model():
    if platform.system() == 'Windows':
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\CentralProcessor\0')
            return str(winreg.QueryValueEx(k, 'ProcessorNameString')[0]).strip()
        except OSError:
            return platform.processor() or None
    try:
        for line in Path('/proc/cpuinfo').read_text().splitlines():
            if line.lower().startswith('model name'):
                return line.split(':', 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or None


def _nvidia_cuda_version():
    exe = shutil.which('nvidia-smi')
    if not exe:
        return None
    try:
        r = subprocess.run([exe], capture_output=True, text=True, timeout=8)
        m = re.search(r'CUDA Version:\s*([\d.]+)', r.stdout or '')
        return m.group(1) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def _background_top(n=5, exclude=()):
    if not psutil:
        return None
    rows = []
    for p in psutil.process_iter(['pid', 'name', 'memory_info']):
        try:
            if p.info['pid'] in exclude:
                continue
            rss = p.info['memory_info'].rss if p.info.get('memory_info') else 0
            rows.append((rss, p.info.get('name') or '?'))
        except (psutil.Error, AttributeError):
            continue
    rows.sort(reverse=True)
    return [{'name': name, 'rss_mb': round(rss / MB)} for rss, name in rows[:n]]


QUANT_RE = re.compile(r'(NVFP4|MXFP4|FP8|FP16|BF16|INT8|INT4|AWQ|GPTQ|IQ\d_[A-Z]+|Q\d_K(?:_[SML])?|Q\d_\d|Q\d)', re.I)


def model_quantization(name):
    m = QUANT_RE.search(str(name or ''))
    return m.group(1).upper() if m else None


def _fp_cache_path():
    d = Path(os.environ.get('BENCHCENTER_DIR') or (Path.home() / 'logs' / 'benchcenter'))
    d.mkdir(parents=True, exist_ok=True)
    return d / 'fingerprints.json'


def model_fingerprint(path, chunk=16 * MB):
    """Fast fingerprint of a model file: sha256 over size + first and last
    `chunk` bytes. Cached per (path, size, mtime) so it is computed once per
    file version; a changed file gets a new fingerprint. Labeled 'partial' —
    it is not a full checksum."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    if os.path.isdir(path):
        return None
    key = f'{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}'
    cache_file = _fp_cache_path()
    try:
        cache = json.loads(cache_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        cache = {}
    if key in cache:
        return cache[key]
    h = hashlib.sha256(str(st.st_size).encode())
    try:
        with open(path, 'rb') as f:
            h.update(f.read(chunk))
            if st.st_size > 2 * chunk:
                f.seek(-chunk, os.SEEK_END)
                h.update(f.read(chunk))
    except OSError:
        return None
    fp = {'kind': 'partial-sha256', 'value': h.hexdigest()[:24], 'size': st.st_size,
          'mtime': int(st.st_mtime)}
    cache = {k: v for k, v in cache.items() if not k.startswith(os.path.abspath(path) + '|')}
    cache[key] = fp
    try:
        cache_file.write_text(json.dumps(cache), encoding='utf-8')
    except OSError:
        pass
    return fp


def hardware_fingerprint(snap):
    parts = [str((snap.get('cpu') or {}).get('model'))]
    ram = (snap.get('ram') or {}).get('total_mb')
    parts.append(str(round(ram / 1024) if ram else None))
    for g in snap.get('gpus') or []:
        tot = g.get('memory_total_mb')
        parts.append(f'{g.get("name")}:{round(tot / 1024) if tot else None}')
    return hashlib.sha1('|'.join(parts).encode()).hexdigest()[:12]


def snapshot(gpu_reader=None, model_path=None, backend=None, runtime_config=None,
             model_id=None, configured_ctx=None, exclude_pids=()):
    gpu_reader = gpu_reader or GpuReader()
    gpus = gpu_reader.read()
    snap = {
        'captured': time.time(),
        'os': {'system': platform.system(), 'release': platform.release(),
               'version': platform.version(), 'arch': platform.machine(),
               'python': platform.python_version()},
        'cpu': {'model': _cpu_model(),
                'physical_cores': psutil.cpu_count(logical=False) if psutil else None,
                'logical_cores': psutil.cpu_count(logical=True) if psutil else None},
        'ram': None, 'swap': None, 'disk': None,
        'gpus': gpus, 'gpu_source': gpu_reader.source,
        'gpu_runtime': {'cuda': _nvidia_cuda_version()} if any(g.get('vendor') == 'nvidia' for g in gpus) else None,
        'background_top': _background_top(exclude=exclude_pids),
        'backend': backend or {},
        'model': {'id': model_id, 'path': model_path and os.path.basename(str(model_path)),
                  'size_bytes': None, 'quantization': model_quantization(model_path or model_id),
                  'revision': None, 'fingerprint': None},
        'configured_ctx': configured_ctx,
        'runtime_config': runtime_config,
    }
    if psutil:
        vm = psutil.virtual_memory()
        snap['ram'] = {'total_mb': vm.total / MB, 'available_mb': vm.available / MB}
        sw = _read_swap_memory()
        if sw is not None:
            snap['swap'] = {'total_mb': sw.total / MB, 'used_mb': sw.used / MB}
        try:
            du = psutil.disk_usage(os.path.dirname(str(model_path)) if model_path else str(Path.home()))
            snap['disk'] = {'free_mb': du.free / MB, 'total_mb': du.total / MB}
        except (OSError, ValueError):
            pass
    if model_path and os.path.exists(str(model_path)):
        try:
            snap['model']['size_bytes'] = os.path.getsize(model_path)
        except OSError:
            pass
        snap['model']['fingerprint'] = model_fingerprint(str(model_path))
    snap['hardware_fingerprint'] = hardware_fingerprint(snap)
    return snap


def _read_swap_memory():
    try:
        return psutil.swap_memory()
    except (OSError, RuntimeError, psutil.Error):
        # Windows can expose RAM while the pagefile performance counter is unavailable.
        return None


# ---------------------------------------------------------------- live sampling

def sample_once(gpu_reader, engine_pids=()):
    s = {'t': time.time(), 'ram_avail_mb': None, 'ram_used_mb': None, 'swap_used_mb': None,
         'cpu_pct': None, 'engine_rss_mb': None, 'gpus': []}
    if psutil:
        vm = psutil.virtual_memory()
        s['ram_avail_mb'] = vm.available / MB
        s['ram_used_mb'] = (vm.total - vm.available) / MB
        sw = _read_swap_memory()
        if sw is not None:
            s['swap_used_mb'] = sw.used / MB
        s['cpu_pct'] = psutil.cpu_percent(interval=None)
        rss = 0
        seen = False
        for pid in engine_pids or ():
            try:
                rss += psutil.Process(pid).memory_info().rss
                seen = True
            except psutil.Error:
                continue
        s['engine_rss_mb'] = rss / MB if seen else None
    s['gpus'] = [{k: g.get(k) for k in ('index', 'memory_used_mb', 'memory_free_mb', 'memory_total_mb',
                                         'temperature_c', 'power_w', 'utilization_pct')}
                 for g in (gpu_reader.read() if gpu_reader else [])]
    return s


def window_stats(samples):
    """Peaks/minimums over a list of samples. None for anything not reported."""
    def mn(vals):
        v = [x for x in vals if x is not None]
        return min(v) if v else None

    def mx(vals):
        v = [x for x in vals if x is not None]
        return max(v) if v else None

    gpu_used = [sum(g['memory_used_mb'] for g in s['gpus'] if g.get('memory_used_mb') is not None)
                if any(g.get('memory_used_mb') is not None for g in s['gpus']) else None for s in samples]
    gpu_free = [mn([g.get('memory_free_mb') for g in s['gpus']]) for s in samples]
    temps = [mx([g.get('temperature_c') for g in s['gpus']]) for s in samples]
    power = [sum(g['power_w'] for g in s['gpus'] if g.get('power_w') is not None)
             if any(g.get('power_w') is not None for g in s['gpus']) else None for s in samples]
    swap = [s.get('swap_used_mb') for s in samples]
    sw = [x for x in swap if x is not None]
    return {
        'samples': len(samples),
        'min_ram_avail_mb': mn([s.get('ram_avail_mb') for s in samples]),
        'peak_ram_used_mb': mx([s.get('ram_used_mb') for s in samples]),
        'peak_engine_rss_mb': mx([s.get('engine_rss_mb') for s in samples]),
        'peak_vram_mb': mx(gpu_used),
        'min_vram_avail_mb': mn(gpu_free),
        'max_gpu_temp_c': mx(temps),
        'mean_gpu_power_w': (sum(p for p in power if p is not None) / len([p for p in power if p is not None])
                             if any(p is not None for p in power) else None),
        'swap_growth_mb': (sw[-1] - sw[0]) if len(sw) >= 2 else None,
        'max_cpu_pct': mx([s.get('cpu_pct') for s in samples]),
    }


def energy_joules(samples):
    """Trapezoid integral of summed GPU board power. None without power data."""
    pts = []
    for s in samples:
        ws = [g['power_w'] for g in s['gpus'] if g.get('power_w') is not None]
        if ws:
            pts.append((s['t'], sum(ws)))
    if len(pts) < 2:
        return None
    return sum((t2 - t1) * (p1 + p2) / 2 for (t1, p1), (t2, p2) in zip(pts, pts[1:]))


class Sampler:
    """Background sampler; .mark() returns an index to compute window stats
    since that point. Keeps everything in memory (a few KB per minute)."""

    def __init__(self, gpu_reader=None, interval=1.0, engine_pids=()):
        self.gpu_reader = gpu_reader
        self.interval = interval
        self.engine_pids = tuple(engine_pids)
        self.samples = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._t = None
        self.stage = None

    def start(self):
        if psutil:
            psutil.cpu_percent(interval=None)
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()
        return self

    def _loop(self):
        while not self._stop.is_set():
            try:
                s = sample_once(self.gpu_reader, self.engine_pids)
                s['stage'] = self.stage
                with self._lock:
                    self.samples.append(s)
            except Exception:
                pass
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=5)

    def mark(self):
        with self._lock:
            return len(self.samples)

    def since(self, idx):
        with self._lock:
            return list(self.samples[idx:])

    def latest(self):
        with self._lock:
            return self.samples[-1] if self.samples else None

    def downsampled(self, max_points=600):
        with self._lock:
            s = list(self.samples)
        step = max(1, len(s) // max_points)
        return s[::step]


# ---------------------------------------------------------------- safety

DEFAULT_LIMITS = {
    'min_ram_avail_mb': 2048,
    'min_vram_avail_mb': 256,
    'max_swap_growth_mb': 2048,
    'max_gpu_temp_c': 90,
    'max_test_seconds': 3600,
    'max_request_seconds': 600,
}


def clean_limits(user):
    out = dict(DEFAULT_LIMITS)
    for k, v in (user or {}).items():
        if k in out:
            f = _num(v)
            if f is not None and f >= 0:
                out[k] = f
    return out


def check_limits(sample, limits, swap_baseline=None, vram_baseline=None):
    """First violated limit as (failure class, message), else None.
    Unknown values never trip a limit (no data is not a violation).

    vram_baseline: {gpu index: free MB at run start}. Benchmarking an
    already-running service means its own resident model can put free VRAM
    under the floor before a single request goes out — an absolute floor
    then aborts every run no matter what the benchmark does. When a GPU was
    already under the floor at start, only trip if the run itself eats more
    additional headroom than the limit (i.e. it caused the pressure)."""
    if not sample:
        return None
    ra = sample.get('ram_avail_mb')
    if ra is not None and ra < limits['min_ram_avail_mb']:
        return 'ram_exhausted', f'available RAM {ra:.0f} MiB < limit {limits["min_ram_avail_mb"]:.0f} MiB'
    for g in sample.get('gpus') or []:
        fr = g.get('memory_free_mb')
        if fr is not None:
            floor = limits['min_vram_avail_mb']
            base = (vram_baseline or {}).get(g.get('index'))
            if base is not None and base < floor:
                floor = min(floor, base - floor)
            if fr < floor:
                return 'safety_abort', f'GPU {g.get("index")} free VRAM {fr:.0f} MiB < limit {floor:.0f} MiB'
        t = g.get('temperature_c')
        if t is not None and t > limits['max_gpu_temp_c']:
            return 'safety_abort', f'GPU {g.get("index")} at {t:.0f} °C > limit {limits["max_gpu_temp_c"]:.0f} °C'
    sw = sample.get('swap_used_mb')
    if sw is not None and swap_baseline is not None and sw - swap_baseline > limits['max_swap_growth_mb']:
        return 'safety_abort', f'swap grew {sw - swap_baseline:.0f} MiB > limit {limits["max_swap_growth_mb"]:.0f} MiB'
    return None
