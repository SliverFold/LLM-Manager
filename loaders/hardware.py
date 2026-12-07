"""One shared look at the computer the manager happens to be installed on.

Several features say something about hardware: the Strata card's vendor chip,
the size labels on its model list, the fit block on a service card, and later
the Intel and CPU options. They should read this module rather than probing on
their own — three separate parsers of rocm-smi would tell the user three
different things about the same card, and one of them would be wrong on the
machines we cannot test.

Nothing here decides anything. It measures, sets `checked` when the measurement
is trustworthy enough to label other things with, and names what failed in
`errors` so the UI can say "could not read this" instead of showing a number it
invented. Units are decimal GB throughout, because that is the unit the model
catalog and the on-disk scan already use (a 31.9 GiB card reads 34.2 GB here).
"""
import os
import re
import time
from pathlib import Path

from .base import _run, which

_PROFILE = None           # (monotonic time, result dict)
_PROFILE_TTL_S = 300

# PCI vendor ids for the three families Strata publishes images for; anything
# else is a display device we can see but cannot pick an image for.
_VENDOR_BY_ID = {'0x1002': 'amd', '0x10de': 'nvidia', '0x8086': 'intel'}


def _nominal_gib(x):
    """Snap a measured GiB figure to the size the part is SOLD as.

    Drivers and the kernel keep a slice for themselves, so raw reads always
    undersell: rocm-smi says 31.86 for a 32 GB R9700, 15.92 for a 16 GB 9070,
    and /proc/meminfo says 62.7 for a 64 GB box. Decimal (÷1e9) conversion is
    worse — it inflates those same cards to 34.2/17.1, numbers that match no
    sticker anywhere. So: take the binary figure and snap it up to the nearest
    advertised size, as long as the measurement still explains ≥90% of it
    (a 34.5 GiB reading is not a 40 GB card in disguise — report it raw).
    """
    for c in (1, 2, 3, 4, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 56, 64,
              80, 96, 128, 160, 192, 256, 320, 384, 512, 768, 1024):
        if c >= x:
            return float(c) if x >= 0.90 * c else round(x, 1)
    return round(x, 1)


def _amd_cards():
    """AMD cards in rocm-smi's own GPU[N] order: product name + VRAM.

    Two calls because rocm-smi prints product info and memory info as separate
    tables; both use the same GPU[N] index space, so they align on the index.
    """
    names, vram = {}, {}
    r = _run(['rocm-smi', '--showproductname'], timeout=15)
    for line in ((r.stdout or '').splitlines() if r else []):
        m = re.search(r'GPU\[(\d+)\].*?Card Series:\s*(.+?)\s*$', line)
        if m:
            names[int(m.group(1))] = m.group(2).strip()
    r = _run(['rocm-smi', '--showmeminfo', 'vram'], timeout=15)
    for line in ((r.stdout or '').splitlines() if r else []):
        m = re.search(r'GPU\[(\d+)\]\s*:\s*VRAM Total Memory \(B\):\s*(\d+)', line)
        if m:
            vram[int(m.group(1))] = int(m.group(2)) / 2**30
    return [{'index': i, 'vendor': 'amd', 'name': names.get(i, f'AMD GPU {i}'),
             'vram_gb': _nominal_gib(vram[i])}
            for i in sorted(vram) if vram[i] > 0]


def _nvidia_cards():
    """NVIDIA cards in nvidia-smi order: one query gives index, name, MiB."""
    cards = []
    r = _run(['nvidia-smi', '--query-gpu=index,name,memory.total',
              '--format=csv,noheader,nounits'], timeout=15)
    for line in ((r.stdout or '').splitlines() if r else []):
        parts = [p.strip() for p in (line or '').split(',')]
        if len(parts) < 3:
            continue
        try:
            idx, mib = int(parts[0]), float(parts[2])
        except ValueError:
            continue
        if mib > 0:
            cards.append({'index': idx, 'vendor': 'nvidia', 'name': parts[1],
                          'vram_gb': _nominal_gib(mib / 1024)})
    return cards


def _pci_cards():
    """Cards the kernel sees on PCI, with VRAM from the DRM driver when it
    publishes one. No user-space tool needed, which is what makes an Intel card
    visible on a machine that has neither ROCm nor CUDA installed.

    A card with no readable size still belongs in the list: it is the difference
    between "this machine has an Intel card, its memory is unknown" and "no
    card at all", and the second answer is the one that silences every label.
    """
    cards = []
    base = Path('/sys/bus/pci/devices')
    try:
        devices = sorted(base.glob('*'))
    except OSError:
        return []
    for d in devices:
        try:
            cls = (d / 'class').read_text().strip()[:6]
            ven = (d / 'vendor').read_text().strip()
        except OSError:
            continue
        # 0x0300 = VGA-compatible, 0x0302 = 3D controller (the discrete cards).
        if cls not in ('0x0300', '0x0302'):
            continue
        vendor = _VENDOR_BY_ID.get(ven, 'other')
        vram = 0.0
        try:
            drm = sorted((d / 'drm').iterdir())
            if drm:
                vram = float((drm[0] / 'device' / 'mem_info_vram_total').read_text().strip())
        except (OSError, ValueError):
            pass
        cards.append({'index': len(cards), 'vendor': vendor, 'name': '',
                      'vram_gb': _nominal_gib(vram / 2**30)})
    return cards


def _cpu_info():
    """Threads, the CPU model string, and whether it has AVX2.

    avx2 stays None on machines whose cpuinfo has no `flags` line (ARM): the
    Strata image checks this itself at start and refuses loudly, so an unknown
    here is honest rather than a guessed True.
    """
    cpu = {'threads': os.cpu_count() or 0, 'model': '', 'avx2': None}
    try:
        with open('/proc/cpuinfo') as fh:
            for line in fh:
                if line.startswith('model name') and not cpu['model']:
                    cpu['model'] = line.split(':', 1)[1].strip()
                elif line.startswith('flags'):
                    cpu['avx2'] = 'avx2' in line.split(':', 1)[1].split()
                    break
                if line == '\n':      # first block only; every core repeats it
                    break
    except OSError:
        pass
    if not cpu['model']:  # Windows: no /proc/cpuinfo
        from platform_compat import cpu_name
        cpu['model'] = cpu_name()
    return cpu


def host_profile(force=False):
    """Measure this machine once: {'checked', 'ram_gb', 'vram_gb',
    'capacity_gb', 'cards': [{'index','vendor','name','vram_gb'}], 'method',
    'cpu', 'render_gid', 'errors'}.

    `checked` is True only when RAM and at least one card's memory were read;
    every feature that labels a model or a flag against capacity must require
    it, because a RAM-only guess would tell someone with four cards that their
    models are impossible. Cached for a few minutes — hardware does not change
    under a running backend, but a backend that lives for weeks should notice a
    card being added.
    """
    global _PROFILE
    now = time.monotonic()
    if _PROFILE and not force and now - _PROFILE[0] < _PROFILE_TTL_S:
        return _PROFILE[1]

    errors = []
    ram = 0.0
    try:
        with open('/proc/meminfo') as fh:
            for line in fh:
                if line.startswith('MemTotal:'):
                    # kB -> GiB -> the size the RAM is sold as (the kernel
                    # keeps a slice, so a 64 GB box reports ~62.7).
                    ram = _nominal_gib(int(line.split()[1]) / 1048576)
                    break
    except (OSError, ValueError):
        try:  # Windows: no /proc/meminfo
            from platform_compat import ram_total_gib
            ram = _nominal_gib(ram_total_gib())
        except Exception:
            errors.append('ram')

    cards, method = [], ''
    if which('rocm-smi'):
        cards = _amd_cards()
        method = 'rocm-smi'
    if not cards and which('nvidia-smi'):
        cards = _nvidia_cards()
        method = 'nvidia-smi'
    if not cards:
        # Neither tool worked (Intel, a minimal container, a headless box with
        # only the kernel driver): fall back to what the kernel already knows.
        cards = _pci_cards()
        method = 'pci' if cards else ''
        if not cards:
            errors.append('no display device found on PCI')

    vram = sum(c['vram_gb'] for c in cards)
    checked = ram > 0 and vram > 0
    if not checked and not errors:
        errors.append('card memory unreadable')

    render_gid = None
    try:
        nodes = sorted(Path('/dev/dri').glob('renderD*'))
        if nodes:
            render_gid = os.stat(nodes[0]).st_gid
    except OSError:
        pass

    out = {
        'checked': checked,
        'ram_gb': round(ram, 1),
        'vram_gb': round(vram, 1),
        'capacity_gb': round(ram + vram, 1) if checked else 0.0,
        'cards': cards,
        'method': method,
        'cpu': _cpu_info(),
        'render_gid': render_gid,
        'errors': errors,
    }
    _PROFILE = (now, out)
    return out
