"""
Installer backend for the LLM Model Manager.

Detects the system (GPU vendor + driver, Python, uv) and what is already
installed (vLLM in a venv, Hermes Agent + webapp), and runs long install jobs
in background threads. Each job writes to its own log file; the UI polls
/api/installer/logs?job=<id> for progress.
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import copy
import json
import yaml
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import platform_compat as pc
from traincenter import security as _sec

SCRIPTS_DIR = Path(__file__).parent / 'scripts'
LOG_DIR = Path.home() / 'logs'


def _bounded_path(value, default, field):
    """Bound a request-supplied installer path (the status route's venv /
    comfy_dir / tools_venv args) before it picks a directory to probe.

    Character allow-list + home containment — the same bound the ComfyUI
    checkout route applies. Without it a caller points detection at ANY
    bin/python on disk: detect_vllm/detect_paiton/detect_qwen execute
    <venv>/bin/python, so the "which venv" parameter decides WHICH binary
    the manager runs. A bad or escaping override falls back to the card's
    default instead of raising: status is polled every few seconds and one
    typo in a card field must not take the whole dashboard down; the
    probed default is always safe.
    """
    if not value:
        return default
    try:
        p = _sec.safe_path(value, field)
    except _sec.UnsafeValue:
        return default
    return p if _sec.under_root(p, Path.home()) else default

# Windows: PowerShell installers for the tools that have a native Windows
# build. Every other kind answers "not available on Windows yet".
WIN_SCRIPTS_DIR = SCRIPTS_DIR / 'windows'
WIN_WINGET_APPS = {
    'ollama': ('Ollama.Ollama', 'Ollama', 'https://ollama.com/download/windows'),
    'lmstudio': ('ElementLabs.LMStudio', 'LM Studio', 'https://lmstudio.ai/download'),
}


def _windows_job_cmd(kind, params, operation):
    """Command for an install/update/uninstall job on Windows, or None."""
    if kind == 'comfyui':
        d = os.path.expanduser(params.get('dir') or '~/ComfyUI-plain')
        if operation == 'uninstall':
            cmd = pc.script_argv(str(WIN_SCRIPTS_DIR / 'uninstall_comfyui.ps1')) + ['-Dir', d]
            return cmd + (['-RemoveCheckout'] if params.get('remove_checkout') else [])
        return pc.script_argv(str(WIN_SCRIPTS_DIR / 'install_comfyui.ps1')) + ['-Dir', d]
    if kind == 'llamacpp':
        d = os.path.expanduser(params.get('dir') or '~/llama.cpp')
        script = 'uninstall_llamacpp.ps1' if operation == 'uninstall' else 'install_llamacpp.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'basalt':
        d = os.path.expanduser(params.get('dir') or MEDIA_BACKENDS['basalt']['dir'])
        if operation == 'uninstall':
            cmd = pc.script_argv(str(WIN_SCRIPTS_DIR / 'uninstall_basalt.ps1')) + ['-Dir', d]
            return cmd + (['-RemoveModels'] if params.get('remove_models') else [])
        return pc.script_argv(str(WIN_SCRIPTS_DIR / 'install_basalt.ps1')) + ['-Dir', d]
    if kind == 'litellm':
        # The gateway the Network card's Model access + LAN/remote routing run
        # through. Pure Python, so the Windows job is a venv + pip install
        # (scripts/windows/install_litellm.ps1) — same package set as POSIX.
        d = os.path.expanduser(params.get('dir') or MEDIA_BACKENDS['litellm']['dir'])
        script = 'uninstall_litellm.ps1' if operation == 'uninstall' else 'install_litellm.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'koboldcpp':
        # A single GitHub release binary: koboldcpp.exe (CUDA) or
        # koboldcpp-nocuda.exe (CPU/Vulkan). No venv, no checkout, so Update is
        # the same script re-run over the .exe.
        d = os.path.expanduser(str(params.get('dir') or MEDIA_BACKENDS['koboldcpp']['dir']))
        script = 'uninstall_koboldcpp.ps1' if operation == 'uninstall' else 'install_koboldcpp.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'localai':
        # One release binary like KoboldCpp, but mudler/LocalAI names its asset
        # after the tag (local-ai-<tag>-windows-amd64.exe) and the installer
        # verifies it against the release checksums file.
        d = os.path.expanduser(str(params.get('dir') or MEDIA_BACKENDS['localai']['dir']))
        script = 'uninstall_localai.ps1' if operation == 'uninstall' else 'install_localai.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'llamafile':
        # Same GitHub asset as POSIX (llamafile-<tag>), renamed llamafile.exe:
        # an APE polyglot whose MZ header Windows runs natively, and it bundles
        # ggml-cuda.dll + ggml-vulkan.dll, so there is no vendor branch.
        d = os.path.expanduser(str(params.get('dir') or MEDIA_BACKENDS['llamafile']['dir']))
        script = 'uninstall_llamafile.ps1' if operation == 'uninstall' else 'install_llamafile.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'invokeai':
        # InvokeAI publishes no release assets on any platform, so the Windows
        # job is the same git checkout + venv the POSIX script builds (only
        # bin -> Scripts and the vendor wiring differ).
        d = os.path.expanduser(str(params.get('dir') or MEDIA_BACKENDS['invokeai']['dir']))
        script = 'uninstall_invokeai.ps1' if operation == 'uninstall' else 'install_invokeai.ps1'
        return pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-Dir', d]
    if kind == 'openviking':
        # Hermes long-term memory. The package ships a win_amd64 wheel, so the
        # install is a venv + pip like LiteLLM (scripts/windows/install_openviking.ps1).
        # What is NOT here is a service: who RUNS Viking is the card's mode choice,
        # and 'manager' is this platform's default because there are no systemd units
        # to install. POSIX always builds its local embedder; Windows cannot
        # (llama-cpp-python ships no win wheel without a toolchain), so the embed
        # endpoint must be STATED -- accepted here as job params (embed_api_base /
        # local_embed -> -EmbedApiBase / -LocalEmbed), though the dashboard card
        # does not yet prompt for them (install then fails loudly, see parity plan).
        home = os.path.expanduser(str(params.get('dir') or '~/.openviking'))
        script = 'uninstall_openviking.ps1' if operation == 'uninstall' else 'install_openviking.ps1'
        cmd = pc.script_argv(str(WIN_SCRIPTS_DIR / script)) + ['-OvHome', home]
        profile = (params.get('profile') or '').strip()
        if profile:
            cmd += ['-ProfileId', profile]
        if operation == 'uninstall':
            return cmd + (['-RemoveWorkspace'] if params.get('remove_workspace') else [])
        if params.get('vlm_api_base'):
            cmd += ['-VlmApiBase', str(params['vlm_api_base'])]
            if params.get('vlm_model'):
                cmd += ['-VlmModel', str(params['vlm_model'])]
        if params.get('vlm_api_key'):
            cmd += ['-VlmApiKey', str(params['vlm_api_key'])]
        if params.get('embed_api_key'):
            cmd += ['-EmbedApiKey', str(params['embed_api_key'])]
        if params.get('embed_api_base'):
            cmd += ['-EmbedApiBase', str(params['embed_api_base'])]
        if params.get('local_embed'):
            cmd += ['-LocalEmbed']
        return cmd
    if kind == 'docker':
        # The engine Paiton, SearXNG and radiance run on. Not a per-user app: it
        # is a machine-level winget install behind a UAC prompt, with WSL2 and
        # virtualization prereqs that fail inside a VM, so the script names the
        # exact command when the session cannot elevate
        # (scripts/windows/install_docker.ps1).
        cmd = pc.script_argv(str(WIN_SCRIPTS_DIR / 'install_docker.ps1'))
        return cmd + (['-Uninstall'] if operation == 'uninstall' else [])
    if kind in WIN_WINGET_APPS:
        pkg, name, url = WIN_WINGET_APPS[kind]
        cmd = pc.script_argv(str(WIN_SCRIPTS_DIR / 'install_winget.ps1')) + [
            '-Id', pkg, '-Name', name, '-FallbackUrl', url]
        return cmd + (['-Uninstall'] if operation == 'uninstall' else [])
    return None


# Kinds _windows_job_cmd can install; the dashboard hides the other cards.
WIN_INSTALLER_KINDS = ('comfyui', 'llamacpp', 'basalt', 'litellm', 'koboldcpp',
                       'localai', 'llamafile', 'invokeai', 'openviking', 'docker',
                       *WIN_WINGET_APPS)

# Windows: the docker CLI lives in Docker Desktop's own folder and reaches PATH
# only after that desktop app has run once. This app calls docker BY NAME from
# the installer, the loaders and the service-control code, so without this every
# one of them reports a working install as 'docker not found' -- which is what
# made the Paiton card's Docker badge red on a machine that had Docker. Fixing the
# process PATH once at import covers those call sites and the job scripts this
# process spawns. No-op on POSIX and when docker already resolves.
pc.ensure_docker_on_path()

# Tag files the Windows single-binary installers write next to their .exe. The
# card shows the version from here; see detect_media_backend for why these three
# are never asked for --version directly. Keep in step with the install_* scripts
# (tests/test_windows_installers.py pins that each name here is written by its
# script), unlike the installable flag this one has no dispatcher to derive from.
WIN_VERSION_STAMPS = {'koboldcpp': 'koboldcpp.version',
                      'localai': 'local-ai.version',
                      'llamafile': 'llamafile.version'}


def windows_install_note(kind):
    """Short reason a kind cannot install on Windows ('' when it can).

    The media card shows this per row: an engine with no Windows equivalent was
    listed with a normal Install button, and only the click told the user
    otherwise. The full refusal -- which also lists what IS installable there --
    stays in _windows_unsupported for whoever hits the port directly."""
    if kind in WIN_INSTALLER_KINDS:
        return ''
    why = WINDOWS_UNPORTED_WHY.get(kind)
    if why:
        return why
    # No researched reason yet, so the sentence stays a fact about our own
    # dispatcher rather than a claim about upstream's platform support. The name
    # goes through the job-kind allow-list before it becomes a path (#338); the
    # dict lookups above stay raw because they key on the kind as sent.
    sh = SCRIPTS_DIR / f'install_{_job_kind(kind)}.sh'
    return (f'this job drives {sh.name}, a Linux shell script, and no PowerShell '
            f'equivalent exists yet' if sh.exists()
            else 'this job has no PowerShell equivalent yet')


def _windows_unsupported(kind):
    """Why a job was refused on Windows. The list of what IS installable there is
    derived from WIN_INSTALLER_KINDS -- the hand-written version of this string
    named six backends for months after LocalAI and friends landed, so the error
    told the user the port did not exist."""
    can = ', '.join(sorted(_windows_kind_label(k) for k in WIN_INSTALLER_KINDS))
    return (f'{kind}: not available on Windows yet -- {windows_install_note(kind)}'
            + f'. Installable on Windows: {can}.')


# Kinds a Windows user will look for, with the reason they are not there (parity
# plan docs/windows-parity-plan.md section 5c). Not a gate: the gate is
# _windows_job_cmd returning None. This is only the sentence shown when refused,
# so it names the blocker instead of shrugging.
WINDOWS_UNPORTED_WHY = {
    # Hermes is not really 'unported' — it runs on Windows (the guest proved
    # the CLI + profile + OV plugin), but its INSTALL job drives the POSIX
    # bootstrap, and Update All skipping it is HONEST, not a gap: the agent
    # self-updates and notifies about new versions on every platform. The
    # sentence says that so the skip does not read as a missing feature.
    'hermes': 'Hermes updates itself -- the agent self-updates and notifies you '
              'when a new version lands; this job would only re-run the POSIX '
              'first-install bootstrap',
    'llamafactory': 'the Training Center installs torch + its CUDA/ROCm extras from '
                    'indexes with no Windows build we have verified, and unsloth '
                    'trains are wired to this machine\'s Linux GPU stack',
    'unsloth': 'same reason as LLaMA-Factory: the training stack is Linux GPU shaped',
    'sglang': 'upstream ships no Windows wheels (manylinux only) and no Windows '
              'release assets',
    'tensorrt': 'NVIDIA\'s wheels are Linux x86_64/aarch64 only, and its release '
                'notes deprecate Windows support as of v0.18.0',
    # vLLM is the card Windows users reach for first, and the bare refusal told
    # them nothing about what to do instead. Grounded in upstream's own install
    # docs: "vLLM does not support Windows natively. To run vLLM on Windows, you
    # can use the Windows Subsystem for Linux (WSL) ... or community-maintained
    # forks". The Manager reaches such a server the same way it reaches any
    # remote one: a service card pointed at its port.
    'vllm': 'upstream supports Linux only - its install docs say vLLM does not '
            'support Windows natively and point Windows users at WSL2 or a '
            'community fork; run it under WSL2 and add a service card for its port',
    'strata': 'Strata is a vLLM fork, so it inherits vLLM\'s Linux-only wheels; '
              'run it under WSL2 and add a service card for its port',
    'guidellm': 'the GuideLLM benchmark stack installs into a Linux venv through a '
                'bash script; run the benchmark under WSL2 against this machine\'s '
                'serving port',
    'benchmark': 'the throughput benchmark runs a bash script against a Linux '
                 'GuideLLM venv; run it under WSL2 against this machine\'s serving '
                 'port',
    'intel_bench': 'the intelligence benchmark runs a bash script against a Linux '
                   'lm-eval-harness venv; run it under WSL2 against this machine\'s '
                   'serving port',
    'intel': 'the intelligence-benchmark venv (lm-eval-harness + CPU torch) is '
             'created by a Linux script',
    # The four media engines a Windows user reaches for after ComfyUI. Each
    # sentence is taken from what OUR installer actually does with upstream, so
    # it can be checked against scripts/install_<slug>.sh rather than remembered.
    'wangp': 'video generation needs a GPU build of PyTorch, and our installer '
             'takes the CUDA wheels or the ROCm wheels matching the installed '
             '/opt/rocm -- both are Linux wheel builds',
    'fugue': 'upstream ships a Linux AppImage plus generation-helper tarballs, '
             'and we install it in --appimage mode; there is no Windows package '
             'to run',
    'acestep': 'its pyproject pins CUDA torch wheels (on AMD we replace them '
               'with ROCm wheels matching /opt/rocm); both are Linux wheel '
               'builds, and the app runs from a uv Linux venv',
    'diffrhythm': 'upstream\'s supported deployment is NVIDIA CUDA on Linux (the '
                  'official CUDA Docker image), and its pinned torchaudio '
                  'predates the RDNA4 ROCm wheels',
}

# Kinds that are not MEDIA_BACKENDS entries and would otherwise print their slug.
WINDOWS_KIND_LABELS = {'llamacpp': 'llama.cpp', 'comfyui': 'ComfyUI',
                       # openviking reaches no catalog with a display name, so a
                       # refusal listed it lowercase next to ComfyUI and Ollama.
                       'openviking': 'OpenViking'}


def _windows_kind_label(kind):
    """Display name for the refusal message, pulled from the catalogs rather than
    a third list nobody keeps in step."""
    spec = MEDIA_BACKENDS.get(kind)
    if spec and spec.get('name'):
        return str(spec['name'])
    app = WIN_WINGET_APPS.get(kind)
    if app:
        return app[1]
    return WINDOWS_KIND_LABELS.get(kind, kind)

JOBS = {}          # job_id -> {kind, status, log_file, exit_code, started_at, finished_at}
JOBS_LOCK = threading.Lock()
_ACTIVE = {}       # kind -> job_id (one job per kind at a time)


def _run(cmd, timeout=None, env=None):
    """Run a command, return (rc, combined stdout+stderr)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout or '') + (r.stderr or '')
    except subprocess.TimeoutExpired:
        return 124, 'timeout'
    except Exception as e:
        return 1, str(e)


def _iso_mtime(p):
    """ISO 8601 local timestamp of a path's last-modified time — i.e. when the
    installer/update last touched it. None if the path doesn't exist."""
    try:
        p = Path(p)
        if p.is_symlink():
            p = p.resolve()
        return datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat(timespec='seconds')
    except OSError:
        return None


def _iso_docker_created(created):
    """Docker image 'CreatedAt' ("2026-11-29 16:21:45 -0700 MST") -> ISO 8601,
    or None. (JS Date parses ISO reliably; the raw docker format doesn't.)"""
    if not created:
        return None
    try:
        return datetime.strptime(created[:26].strip(), '%Y-%m-%d %H:%M:%S %z').astimezone().isoformat(timespec='seconds')
    except ValueError:
        return None


def detect_system():
    """GPU vendor + driver version, Python, uv, free disk."""
    out = {
        'vendor': 'unknown',
        'vendor_detail': '',
        'python': None,
        'python312': None,
        'uv': None,
        'disk_free_gb': 0.0,
    }
    # GPU vendor: AMD first (rocm-smi / /opt/rocm), then NVIDIA.
    # NOTE: we detect the vendor here, but deliberately do NOT report the
    # system ROCm version (rocm-smi --version). That is the distro ROCm in
    # /opt/rocm, which is NOT what vLLM runs on — vLLM uses the pip-bundled
    # ROCm SDK (_rocm_sdk_core) whose version is reported per-venv in
    # detect_vllm(). Showing the system version is misleading (e.g. "ROCm 7.8").
    rocm_smi = shutil.which('rocm-smi')
    if not rocm_smi and Path('/opt/rocm/bin/rocm-smi').exists():
        rocm_smi = '/opt/rocm/bin/rocm-smi'
    if rocm_smi:
        out['vendor'] = 'amd'
        out['vendor_detail'] = 'AMD GPU'
    else:
        nvidia_smi = shutil.which('nvidia-smi')
        if nvidia_smi:
            out['vendor'] = 'nvidia'
            _, txt = _run([nvidia_smi, '--query', '--format=csv,noheader'], timeout=5)
            lines = [l for l in txt.strip().splitlines() if l.strip()]
            out['vendor_detail'] = f'{len(lines)} GPU(s), driver {lines[0].strip()}' if lines else 'NVIDIA'

    _, txt = _run(['python3', '--version'], timeout=5)
    out['python'] = txt.strip() if txt.strip() else None
    out['python312'] = shutil.which('python3.12')
    out['uv'] = shutil.which('uv')
    try:
        import psutil
        out['disk_free_gb'] = round(psutil.disk_usage('/').free / 1024 ** 3, 1)
    except Exception:
        pass
    return out


def detect_vllm(venv=None):
    """Is vLLM installed (in the given venv, or on PATH)?

    Also reports the ROCm version vLLM actually runs on, parsed from
    torch.__version__'s '+rocmX.Y.Z' local tag (the pip-bundled ROCm SDK).
    That is the meaningful version — not the system ROCm in /opt/rocm.
    """
    # CodeQL path-injection bound: 'venv' is the request's venv dropdown —
    # bounded (allow-list + home containment) before it becomes the python
    # binary this probe executes.
    venv_path = Path(_bounded_path(venv, os.path.expanduser('~/vllm-venv'), 'venv'))
    out = {'installed': False, 'venv': str(venv_path), 'version': None, 'rocm_version': None, 'cuda_version': None, 'installed_at': None, 'detail': ''}
    if Path(pc.venv_python(venv_path)).exists():
        # vLLM version + torch version (carries the +rocmX.Y.Z tag).
        # Read the pip metadata, do NOT import: `import vllm, torch` costs
        # ~5 CPU-seconds of torch/vllm init just to print two strings (and
        # the bare import dies on librocm_sysdeps_numa.so.1 anyway). pip
        # records the full PEP 440 version including the +rocm local tag.
        probe = ("from importlib.metadata import version\n"
                 "print(version('vllm'))\nprint(version('torch'))")
        env = dict(os.environ)
        sysdirs = [str(d) for d in venv_path.glob('lib/python*/site-packages/_rocm_sdk_*/lib/rocm_sysdeps/lib')]
        if sysdirs:
            env['LD_LIBRARY_PATH'] = ':'.join(sysdirs + [env.get('LD_LIBRARY_PATH') or '']).rstrip(':')
        rc, txt = _run([pc.venv_python(venv_path), '-c', probe], timeout=20, env=env)
        lines = [l for l in txt.strip().splitlines() if l.strip()]
        if rc == 0 and lines:
            out['installed'] = True
            out['version'] = lines[0]
            if len(lines) >= 2:
                m = re.search(r'\+rocm(\d+\.\d+)', lines[1])
                if m:
                    out['rocm_version'] = m.group(1)
                mcu = re.search(r'\+cu(\d+)', lines[1])
                if mcu:
                    out['cuda_version'] = mcu.group(1)
            # When vLLM was last installed/updated in this venv
            try:
                infos = sorted(venv_path.glob('lib/python*/site-packages/vllm-*.dist-info'),
                               key=lambda p: p.stat().st_mtime)
                if infos:
                    out['installed_at'] = _iso_mtime(infos[-1])
            except OSError:
                pass
        else:
            out['detail'] = 'venv exists but vLLM is not installed in it'
    else:
        out['detail'] = f'no venv at {venv_path}'
    if not out['installed']:
        rc, txt = _run(['vllm', '--version'], timeout=5)
        if rc == 0 and txt.strip():
            out['installed'] = True
            out['version'] = txt.strip()
            out['detail'] = 'found on PATH (system)'
    return out


def detect_paiton(venv=None):
    """Is the Paiton plugin installed in the given venv? (AMD-only, fast MXFP4/NVFP4 kernels)"""
    # Bounded like detect_vllm: the venv arg picks the python binary to run.
    venv_path = Path(_bounded_path(venv, os.path.expanduser('~/vllm-venv'), 'venv'))
    out = {'installed': False, 'version': None, 'detail': ''}
    if Path(pc.venv_python(venv_path)).exists():
        py = pc.venv_python(venv_path)
        rc, txt = _run([py, '-m', 'pip', 'show', 'paiton-vllm-plugin'], timeout=10)
        if rc == 0 and 'paiton-vllm-plugin' in txt:
            out['installed'] = True
            m = re.search(r'Version:\s*(\S+)', txt)
            out['version'] = m.group(1) if m else None
        else:
            out['detail'] = 'paiton-vllm-plugin not in venv'
    else:
        out['detail'] = f'no venv at {venv_path}'
    return out


def detect_qwen(venv=None):
    """Are the Qwen tools installed? (qwen-agent in the venv + qwen-code global CLI)"""
    # Bounded like detect_vllm: the venv arg (the card's qwen-venv field)
    # picks the python binary this probe executes.
    venv_path = Path(_bounded_path(venv, os.path.expanduser('~/vllm-venv'), 'venv'))
    out = {'installed': False, 'agent': False, 'code': False, 'version': None, 'installed_at': None, 'detail': '',
           'connected_to': tool_connected_to('qwen')}
    if Path(pc.venv_python(venv_path)).exists():
        py = pc.venv_python(venv_path)
        rc, txt = _run([py, '-m', 'pip', 'show', 'qwen-agent'], timeout=10)
        if rc == 0 and 'qwen-agent' in txt:
            out['agent'] = True
            for line in (txt or '').splitlines():
                if line.startswith('Version:'):
                    out['version'] = line.split(':', 1)[1].strip()
                    break
        # When the agent package was last installed/updated (its dist-info)
        try:
            infos = sorted(
                [p for pat in ('qwen_agent-*.dist-info', 'qwen-agent-*.dist-info')
                 for p in venv_path.glob(f'lib/python*/site-packages/{pat}')],
                key=lambda p: p.stat().st_mtime)
            if infos:
                out['installed_at'] = _iso_mtime(infos[-1])
        except OSError:
            pass
    # qwen-code is a global npm CLI (not in the venv) — its launcher can live in
    # the user-local npm prefix (~/.npm-global/bin here, %APPDATA%\npm on
    # Windows) when the default prefix isn't writable by the current user.
    out['code'] = pc.npm_cli_path('qwen') is not None
    out['installed'] = out['agent'] or out['code']
    return out


def detect_codex():
    """Is the OpenAI Codex CLI installed? (npm, machine-wide)"""
    out = {'installed': False, 'version': None, 'detail': '',
           'connected_to': tool_connected_to('codex')}
    exe = pc.npm_cli_path('codex')
    if exe:
        rc, txt = _run([exe, '--version'], timeout=10)
        if rc == 0 and txt.strip():
            out['installed'] = True
            m = re.search(r'(\d+\.\d+\.\d+)', txt)
            out['version'] = m.group(1) if m else txt.strip()[:40]
        else:
            out['detail'] = txt.strip()[:120]
    else:
        out['detail'] = 'codex CLI not found on PATH'
    return out


def detect_aider():
    """Is Aider installed? (dedicated venv ~/aider-venv + ~/.local/bin symlink)"""
    out = {'installed': False, 'version': None, 'detail': '',
           'connected_to': tool_connected_to('aider')}
    exe = shutil.which('aider')
    if not exe and (Path.home() / '.local' / 'bin' / 'aider').exists():
        exe = str(Path.home() / '.local' / 'bin' / 'aider')
    if exe:
        rc, txt = _run([exe, '--version'], timeout=15)
        if rc == 0 and txt.strip():
            out['installed'] = True
            m = re.search(r'(\d+\.\d+\.\d+)', txt)
            out['version'] = m.group(1) if m else txt.strip()[:40]
        else:
            out['detail'] = txt.strip()[:120]
    else:
        out['detail'] = 'aider not found on PATH'
    return out


def _npm_global_version(pkg):
    """Version of a globally-installed npm package (works even when its bin
    is not on PATH). Returns None when npm does not list it."""
    # package.json under the known global roots is more reliable than
    # `npm ls -g` (which only lists the *configured* prefix — the manager
    # installs into ~/.npm-global when /usr is not writable).
    for root in pc.npm_global_modules_dirs():
        try:
            pj = json.loads(open(os.path.join(root, pkg, 'package.json')).read())
            if pj.get('version'):
                return str(pj['version'])[:40]
        except Exception:
            pass
    rc, txt = _run(['npm', 'ls', '-g', '--depth=0', pkg], timeout=30)
    if rc == 0:
        m = re.search(re.escape(pkg) + r'@(\d[^\s]*)', txt)
        if m:
            return m.group(1)
    return None


def _detect_npm_harness(pkg, bin_name):
    """Shared detection for the npm-installed chat harnesses (opencode,
    openclaw, agent-canvas): installed = npm lists it OR its bin resolves;
    version best-effort from --version then npm ls."""
    out = {'installed': False, 'version': None, 'detail': ''}
    exe = pc.npm_cli_path(bin_name)
    ver = None
    if exe:
        rc, txt = _run([exe, '--version'], timeout=20)
        if rc == 0 and txt.strip():
            ver = txt.strip().splitlines()[-1][:40]
    npm_ver = _npm_global_version(pkg)
    out['installed'] = bool(exe or npm_ver)
    out['version'] = ver or npm_ver
    if not out['installed']:
        out['detail'] = f'{bin_name} not installed'
    elif not exe:
        dirs = ', '.join(pc.npm_bin_dirs()) or 'the npm global bin'
        out['detail'] = f'installed but no launcher on PATH or in {dirs}'
    return out


def detect_opencode():
    """Is OpenCode installed? (npm global; Web UI via 'opencode serve'.)"""
    return _detect_npm_harness('opencode-ai', 'opencode')


def detect_openclaw():
    """Is OpenClaw installed? (npm global; Gateway + Control UI on :18789.)"""
    return _detect_npm_harness('openclaw', 'openclaw')


def detect_openhands():
    """Is OpenHands Agent Canvas installed? (npm global; web canvas.)"""
    return _detect_npm_harness('@openhands/agent-canvas', 'agent-canvas')


# ---------------------------------------------------------------------------
# Model tools: "connect to active model" (codex / aider)
#
# Connecting rewrites a MANAGED MARKER BLOCK inside the tool's own config
# file (~/.codex/config.toml, ~/.aider.conf.yml); everything the user wrote
# outside the markers is preserved. Codex only accepts API keys via an env
# var (env_key), so the key is also exported from a managed marker block in
# the user's shell rc. Re-running Connect replaces the blocks in place.
# ---------------------------------------------------------------------------
MODEL_TOOL_KEY_ENV = 'LLM_MANAGER_KEY'

def _model_tool_cfg_path(tool):
    if tool == 'codex':
        return Path.home() / '.codex' / 'config.toml'
    if tool == 'qwen':
        return Path.home() / '.qwen' / 'settings.json'
    return Path.home() / '.aider.conf.yml'

def _replace_or_append_block(text, block, start_marker, end_marker):
    """Replace the marker block in text if present, else append it."""
    start_idx = text.find(start_marker)
    end_idx = text.find(end_marker)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        return text[:start_idx] + block + text[end_idx + len(end_marker):]
    sep = '' if (not text or text.endswith('\n')) else '\n'
    return text + sep + '\n' + block + '\n'

def _strip_root_level_keys(text, keys):
    """Drop `key = ...` lines at the ROOT of the file (before the first
    `[table]` header). TOML forbids duplicate root keys, and a
    [table] header swallows any key=value lines after it — so a
    pre-existing user model/model_provider choice would otherwise make
    the file invalid (or misplaced) once ours is added."""
    out_lines = []
    in_tables = False
    for line in text.splitlines(keepends=True):
        if not in_tables and line.lstrip().startswith('['):
            in_tables = True
        if in_tables or not re.match(r'\s*(%s)\s*=' % '|'.join(keys), line):
            out_lines.append(line)
    return ''.join(out_lines)

def _remove_managed_block(text):
    """Remove a previously-written managed block, wherever it sits."""
    s = text.find('# >>> LLM-Manager connect:')
    e = text.find('# <<< LLM-Manager connect')
    if s != -1 and e != -1 and e > s:
        line_start = text.rfind('\n', 0, s) + 1
        e = e + len('# <<< LLM-Manager connect')
        nl = text.find('\n', e)
        e = nl + 1 if nl != -1 else len(text)
        text = text[:line_start] + text[e:]
        # drop a stray blank line left at the join
        text = text.replace('\n\n\n', '\n\n', 1)
    return text

def _build_tool_block(tool, model_id, port, api_key, service_key):
    base = f'http://127.0.0.1:{int(port)}/v1'
    head = f'# >>> LLM-Manager connect: service={service_key} (managed block — do not edit inside)'
    tail = '# <<< LLM-Manager connect'
    if tool == 'codex':
        lines = [head,
                 f'model = "{model_id}"',
                 'model_provider = "llm-manager"',
                 '',
                 '[model_providers.llm-manager]',
                 'name = "LLM Manager local model"',
                 f'base_url = "{base}"',
                 f'env_key = "{MODEL_TOOL_KEY_ENV}"',
                 # "chat" was removed in recent codex versions (0.172+);
                 # the local engines serve the /v1/responses API.
                 'wire_api = "responses"',
                 # Local engines don't implement Responses-API compaction; tell
                 # Codex to compact client-side instead of calling into the
                 # server for it (official config reference, capabilities).
                 'capabilities = { remote_compaction = "unsupported" }',
                 tail]
    else:  # aider — YAML: last key wins, so appending our block is enough
        lines = [head,
                 f'model: openai/{model_id}',
                 f'openai_base_url: "{base}"',
                 f'openai_api_key: "{api_key or "local"}"',
                 tail]
    return '\n'.join(lines)

def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)
    # Every caller writes a tool connect config (aider embeds openai_api_key,
    # qwen/codex provider entries) — keep those files owner-only. Worth knowing
    # on Windows: chmod there only toggles the read-only bit, so the actual
    # protection is that these files live inside the user's own profile dir.
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

def _probe_model_id(port, api_key):
    """The model id the server actually serves (/v1/models), if reachable
    right now. The manager's display name is not always the id the engine
    exposes, so connect prefers the live answer."""
    try:
        headers = {'Authorization': f'Bearer {api_key}'} if api_key else {}
        req = urllib.request.Request(f'http://127.0.0.1:{int(port)}/v1/models', headers=headers)
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.load(r)
        models = data.get('data') or []
        if models:
            mid = models[0].get('id')
            if mid:
                return mid
    except Exception:
        pass
    return None

def _connect_qwen(model_id, port, api_key, service_key):
    """Point qwen-code at a service via ~/.qwen/settings.json. JSON has no
    comment markers, so the managed state is a provider entry carrying a
    'LLM-Manager connect: service=<key>' marker in its name field
    (tool_connected_to() parses that out). qwen-code selects the provider by
    matching model.name against an entry id and SENDS THAT ID as the model in
    the request — so the managed entry's id must be the model id the engine
    serves (model_id, probed live), and a stale entry with that same id (an
    earlier manual/manager config for this model) or a previous managed entry
    is replaced. Everything else in the file is preserved."""
    cfg = Path.home() / '.qwen' / 'settings.json'
    try:
        data = json.loads(cfg.read_text(encoding='utf-8')) if cfg.exists() else {}
    except (OSError, json.JSONDecodeError) as e:
        return {'success': False, 'detail': f'cannot read {cfg}: {e}'}
    if not isinstance(data, dict):
        return {'success': False, 'detail': f'{cfg} is not a JSON object'}
    base = f'http://127.0.0.1:{int(port)}/v1'
    mp = data.get('modelProviders')
    if not isinstance(mp, dict):
        mp = {}
    providers = mp.get('openai')
    if not isinstance(providers, list):
        providers = []
    providers = [p for p in providers
                 if not (isinstance(p, dict)
                         and (p.get('id') == model_id
                              or 'LLM-Manager connect: service=' in str(p.get('name', ''))))]
    providers.append({
        'id': model_id,
        'name': f'LLM-Manager connect: service={service_key} (managed \u2014 do not edit)',
        'baseUrl': base,
        'envKey': MODEL_TOOL_KEY_ENV,
    })
    mp['openai'] = providers
    data['modelProviders'] = mp
    sec = data.get('security')
    if not isinstance(sec, dict):
        sec = {}
    auth = sec.get('auth')
    if not isinstance(auth, dict):
        auth = {}
    auth['selectedType'] = 'openai'
    sec['auth'] = auth
    data['security'] = sec
    model = data.get('model')
    if not isinstance(model, dict):
        model = {}
    model['name'] = model_id
    data['model'] = model
    env = data.get('env')
    if not isinstance(env, dict):
        env = {}
    env[MODEL_TOOL_KEY_ENV] = api_key or 'local'
    data['env'] = env
    if '$version' not in data:
        data['$version'] = 4
    try:
        _atomic_write(cfg, json.dumps(data, indent=2, ensure_ascii=False) + '\n')
    except OSError as e:
        return {'success': False, 'detail': f'cannot write {cfg}: {e}'}
    return {'success': True, 'model_id': model_id, 'base_url': base,
            'detail': f'qwen-code -> {model_id} @ {base}'}


def connect_model_tool(tool, service, service_key):
    """Point a model tool's config at a manager service.
    service: raw service dict from SERVICES (port from default_params;
    api_key optional). Returns {success, model_id, base_url, detail}."""
    if tool not in ('codex', 'aider', 'qwen'):
        return {'success': False, 'detail': f'unknown model tool: {tool}'}
    port = (service.get('default_params') or {}).get('port')
    if not port:
        return {'success': False, 'detail': 'service has no port configured'}
    api_key = service.get('api_key') or ''
    model_id = _probe_model_id(port, api_key) or (service.get('model') or 'local-model')
    if tool == 'qwen':
        return _connect_qwen(model_id, port, api_key, service_key)
    block = _build_tool_block(tool, model_id, port, api_key, service_key)
    cfg = _model_tool_cfg_path(tool)
    try:
        existing = cfg.read_text(encoding='utf-8') if cfg.exists() else ''
    except OSError as e:
        return {'success': False, 'detail': f'cannot read {cfg}: {e}'}
    if tool == 'codex':
        # TOML: [table] headers swallow key=value lines after them, and
        # duplicate root keys are an error — so the managed block always
        # lives at the TOP of the file, and any old root model/
        # model_provider choice is dropped (the block replaces it).
        existing = _remove_managed_block(existing)
        existing = _strip_root_level_keys(existing, ('model', 'model_provider'))
        new_text = block + '\n' + existing.lstrip('\n')
    else:
        # YAML (aider): last key wins, so replace-or-append is enough.
        new_text = _replace_or_append_block(existing, block,
                                            block.splitlines()[0], block.splitlines()[-1])
    try:
        _atomic_write(cfg, new_text)
    except OSError as e:
        return {'success': False, 'detail': f'cannot write {cfg}: {e}'}
    # Codex takes the key via env var: keep a managed export block in the
    # user's shell rc (same discipline as the npm-PATH block in the scripts).
    # Only ever write the block when the service has a REAL key: connecting
    # a keyless service must never clobber a previously connected key (a
    # "local" placeholder in the rc broke every keyed service at once).
    rc_files = []
    if api_key:
        rc_block = '\n'.join([
            '# >>> LLM-Manager model tools (managed block — do not edit inside)',
            f'export {MODEL_TOOL_KEY_ENV}="{api_key}"',
            '# <<< LLM-Manager model tools',
        ])
        for rc in (Path.home() / '.bashrc', Path.home() / '.zshrc'):
            if not rc.exists():
                continue
            try:
                text = rc.read_text(encoding='utf-8')
                new = _replace_or_append_block(text, rc_block,
                                               rc_block.splitlines()[0], rc_block.splitlines()[-1])
                if new != text:
                    _atomic_write(rc, new)
                    rc_files.append(rc.name)
            except OSError:
                pass
    detail = f'{tool} -> {model_id} @ http://127.0.0.1:{int(port)}/v1'
    if rc_files:
        detail += f' (key export updated in {", ".join(rc_files)} — open a new terminal)'
    elif not api_key:
        detail += ' (service has no API key; no key export written)'
    return {'success': True, 'model_id': model_id,
            'base_url': f'http://127.0.0.1:{int(port)}/v1', 'detail': detail}

def tool_connected_to(tool):
    """Service key a tool is connected to (parsed from its managed marker
    block), or None."""
    try:
        text = _model_tool_cfg_path(tool).read_text(encoding='utf-8')
        m = re.search(r'LLM-Manager connect: service=([\w\-]+)', text)
        return m.group(1) if m else None
    except OSError:
        return None


def detect_docker():
    """Is Docker installed, and can a client actually reach a daemon?

    Four states, four sentences, because each one has a different fix and the
    cards block on this probe: nothing installed (install it), a CLI outside
    PATH (Docker Desktop is there, the Manager just cannot see it), a CLI that
    reaches no daemon (the service/desktop app is not running), and a socket the
    Manager's own account may not write (Linux group membership). 'docker not
    found' used to cover all four, and the Paiton card stopped there with no way
    out."""
    out = {'installed': False, 'running': False, 'detail': '', 'cli': ''}
    cli = pc.docker_cli_path() or ''
    out['cli'] = cli
    if not cli:
        out['detail'] = 'Docker Desktop is not installed' if pc.IS_WINDOWS else 'docker not found'
        return out
    # A CLI found outside PATH is worth naming: it means the fix is a PATH or
    # restart problem, not an install.
    off_path = '' if shutil.which('docker') else f' ({cli} is not on PATH)'
    rc, txt = _run([cli, 'version', '--format', '{{.Server.Version}}'], timeout=10)
    if rc == 0 and txt.strip():
        out['installed'] = True
        out['running'] = True
        out['detail'] = f"server {txt.strip()}{off_path}"
        return out
    out['installed'] = True
    low = (txt or '').lower()
    if 'permission denied' in low:
        # The daemon is up and this account is not allowed to talk to it -- on
        # Linux that is docker group membership, and the Manager runs as that
        # account, so no card backed by a container will ever work.
        out['detail'] = ('daemon socket not writable by this user - add it to the '
                         'docker group (sudo usermod -aG docker <user>), then sign '
                         'back in')
    elif rc == 124:
        out['detail'] = f'docker client present, the daemon did not answer within 10s{off_path}'
    else:
        out['detail'] = (('docker client present, no daemon answering - start Docker Desktop'
                          if pc.IS_WINDOWS else
                          'docker client present, no daemon answering - is the docker service running?')
                         + off_path)
    return out


def detect_paiton_docker():
    """Is Paiton installed (plugin image present) / running (container up)?

    'installed' = a paiton-vllm-plugin image exists locally OR a paiton
    container exists — so the card keeps Installed + Update/Uninstall even
    when no Paiton service is loaded right now (image present, no container).
    """
    out = {'installed': False, 'running': False, 'image': None, 'version': None, 'detail': '', 'models': [],
           'images': [], 'weights': [], 'installed_at': None}
    if not shutil.which('docker'):
        out['detail'] = 'docker not found'
        return out
    # Containers (running or stopped): running state + which model each runs.
    # The container name is paiton_<slug> (underscore), so the filter must
    # match "paiton" without the trailing hyphen — "paiton-" would never
    # match "paiton_qwen38...".
    rc, txt = _run(['docker', 'ps', '-a', '--filter', 'name=paiton', '--format', '{{.Names}}\t{{.Image}}\t{{.Status}}'], timeout=10)
    # Only parse tab-separated container rows — docker can emit warning lines
    # without tabs (observed on Windows CI runners), and those used to crash
    # the unpack below and 500 /api/media/status with it.
    lines = [l for l in (txt.strip().splitlines() or []) if '\t' in l]
    if lines:
        out['installed'] = True
        for line in lines:
            name, image, status = (line.split('\t') + ['', ''])[:3]
            out['models'].append({'name': name, 'image': image.split(':')[0] if ':' in image else image, 'running': 'Up' in status, 'status': status.strip()})
        # Aggregate: running if any is up; detail shows the first model's status.
        out['running'] = any(m['running'] for m in out['models'])
        out['image'] = out['models'][0]['image']
        out['detail'] = f"{len(out['models'])} container(s)" if len(out['models']) > 1 else out['models'][0]['status']
    # The image itself is the real "installed" signal — a Paiton service just
    # isn't loaded when only this matches. Each downloaded model ships in its
    # own tagged image, so list them all (newest first).
    rc, txt = _run(['docker', 'images', 'ghcr.io/eliovp/paiton-vllm-plugin', '--format', '{{.Tag}}\t{{.CreatedAt}}'], timeout=10)
    imgs = []
    for line in (txt.strip().splitlines() or []):
        parts = (line.split('\t') + [''])[:2]
        tag = parts[0].strip()
        if tag and tag != '<none>':
            imgs.append({'tag': tag, 'created': _iso_docker_created(parts[1].strip())})
    imgs.sort(key=lambda i: i['created'] or '', reverse=True)
    out['images'] = imgs
    if imgs:
        out['installed'] = True
        if not out['image']:
            out['image'] = 'ghcr.io/eliovp/paiton-vllm-plugin'
            out['version'] = imgs[0]['tag']
        out['installed_at'] = imgs[0]['created']
        if not lines:
            out['detail'] = f'image present ({imgs[0]["tag"]}), no containers'
    # Model weights on disk — the paiton-download job puts them in the repo's
    # model-cache, so these show which models are actually usable.
    try:
        cache = Path(_paiton_repo()) / 'model-cache'
        if cache.is_dir():
            out['weights'] = sorted(
                d.name for d in cache.iterdir()
                if d.is_dir() and any(f.is_file() for f in d.iterdir())
            )
    except OSError:
        pass
    if not out['installed']:
        out['detail'] = 'no paiton image or containers'
    return out


def stop_paiton():
    """Stop all running Paiton containers. Returns (success, message)."""
    if not shutil.which('docker'):
        return False, 'docker not found'
    # Stop all running paiton containers. Bare 'paiton' filter: launcher
    # containers are paiton-qwen38 but Add-Service containers are paiton_<slug>
    # (underscore) — 'paiton-' missed the latter. Same as detect_paiton.
    rc, txt = _run(['docker', 'ps', '--filter', 'name=paiton', '--filter', 'status=running', '--format', '{{.Names}}'], timeout=10)
    names = [n.strip() for n in (txt.strip().splitlines() or []) if n.strip()]
    if not names:
        return True, 'no running paiton containers'
    for name in names:
        _run(['docker', 'stop', name], timeout=30)
    return True, f'stopped {len(names)} container(s): {", ".join(names)}'


def _write_uninstall_log(kind: str, text: str):
    """Record an uninstall_<kind>_<ts>.log so the installer card can show
    'Uninstalled: <date>' (latest_installer_log_times picks the newest log
    per kind; without one the card keeps showing the old 'Installed:' line)."""
    try:
        LOG_DIR.mkdir(exist_ok=True)
        (LOG_DIR / f'uninstall_{kind}_{int(time.time())}.log').write_text(
            f'# uninstall {kind} - {time.strftime("%Y-%m-%d %H:%M:%S")}\n{text}\n')
    except OSError:
        pass


def uninstall_paiton(remove_repo=True):
    """Remove everything Paiton installed: paiton-* containers, every
    ghcr.io/eliovp/paiton-vllm-plugin image (all tags and digest-pinned
    entries), paiton-* cache volumes, and — unless remove_repo=False — the
    plugin repo clone. The clone IS the install, and its model-cache holds
    the weights Paiton downloaded (tens of GB); the old uninstall removed
    only containers and left a 40 GB image plus a 37 GB repo behind.
    Returns (success, message)."""
    if not shutil.which('docker'):
        return False, 'docker not found'
    removed = []
    # 1) Containers (stopped and running). Bare 'paiton': Add-Service
    #    containers are paiton_<slug> (underscore) — 'paiton-' missed them,
    #    and a surviving container pins the image so step 2 rmi fails silently.
    rc, txt = _run(['docker', 'ps', '-a', '--filter', 'name=paiton', '--format', '{{.Names}}'], timeout=10)
    for name in [n.strip() for n in (txt.strip().splitlines() or []) if n.strip()]:
        _run(['docker', 'rm', '-f', name], timeout=30)
        removed.append(f'container {name}')
    # 2) Images — every tag AND digest-pinned entry of the plugin family, by id
    #    so tagged and untagged copies both go (containers are gone by now, so
    #    nothing can hold them). -q lists exactly the family's ids.
    rc, txt = _run(['docker', 'images', 'ghcr.io/eliovp/paiton-vllm-plugin', '-q'], timeout=20)
    for img_id in [i.strip() for i in (txt.strip().splitlines() or []) if i.strip()]:
        ok, _ = _run(['docker', 'rmi', img_id], timeout=180)
        if ok:
            removed.append(f'image {img_id[:12]}')
    # 3) Cache volumes created by the launchers (paiton-<model>-cache).
    rc, txt = _run(['docker', 'volume', 'ls', '--filter', 'name=paiton', '--format', '{{.Name}}'], timeout=10)
    for vol in [v.strip() for v in (txt.strip().splitlines() or []) if v.strip()]:
        _run(['docker', 'volume', 'rm', vol], timeout=60)
        removed.append(f'volume {vol}')
    # 4) The plugin repo itself (install location; holds model-cache/runtime-cache).
    if remove_repo:
        repo = _paiton_repo()
        if repo.is_dir() and (repo / 'paiton_vllm_plugin').is_dir():
            try:
                shutil.rmtree(repo)
                removed.append(f'repo {repo}')
            except OSError as e:
                # Containers run as root and leave root-owned files in the
                # mounted cache dirs — a plain user rmtree then hits EACCES
                # partway. Report what DID go and hand over the one command
                # that finishes it, instead of a bare errno.
                cmd = f"sudo rm -rf '{repo}'"
                hint = f' — repo files are root-owned (Docker wrote them); finish with: {cmd}' if isinstance(e, PermissionError) else f' — repo removal failed: {e}'
                detail = ', '.join(removed) or 'nothing'
                return False, f'removed {detail}{hint}'
    # 4b) Weight caches install_paiton.sh creates outside the repo
    #     (~/.cache/paiton-<model>, ~/.cache/paiton-hf-venv). Repo removal
    #     already wipes the in-repo model-cache, so these are the same class
    #     of artifact — leaving them meant "uninstall" still ate tens of GB.
    cache_root = Path(os.path.expanduser('~/.cache'))
    for d in cache_root.glob('paiton-*'):
        if d.is_dir():
            try:
                shutil.rmtree(d)
                removed.append(f'cache {d}')
            except OSError:
                pass
    if not removed:
        return True, 'nothing to remove'
    return True, f'removed {len(removed)}: ' + ', '.join(removed)


def restart_paiton():
    """Restart all running Paiton containers (stop + start). Returns (success, message)."""
    if not shutil.which('docker'):
        return False, 'docker not found'
    rc, txt = _run(['docker', 'ps', '--filter', 'name=paiton', '--filter', 'status=running', '--format', '{{.Names}}'], timeout=10)
    names = [n.strip() for n in (txt.strip().splitlines() or []) if n.strip()]
    if not names:
        return True, 'no running paiton containers'
    for name in names:
        _run(['docker', 'restart', name], timeout=60)
    return True, f'restarted {len(names)} container(s): {", ".join(names)}'


def _paiton_repo():
    """The Paiton plugin repo (where the launchers live). Overridable via
    platform.json 'paiton_repo'."""
    from loaders.base import expand, load_platform_config
    return Path(expand(load_platform_config().get('paiton_repo', '~/paiton-vllm-plugin')))


def _git_in(repo, args, timeout=30):
    """Run a git command in the given repo dir. Returns (ok, output)."""
    try:
        r = subprocess.run(['git'] + args, cwd=str(repo),
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except Exception as e:
        return False, str(e)


# An updater payload is rendered in a card, not paged: a repo far behind can make
# `git log` + `git diff --stat` return tens of thousands of lines (measured 133 KB
# for one check), which the browser then parses and the card renders in full.
# Keep the newest entries and say the list was cut.
MAX_UPDATE_LIST_ITEMS = 200


def cap_update_list(lines):
    lines = lines or []
    if len(lines) <= MAX_UPDATE_LIST_ITEMS:
        return lines
    return lines[:MAX_UPDATE_LIST_ITEMS] + [
        f'… {len(lines) - MAX_UPDATE_LIST_ITEMS} more (run `git log HEAD..origin/main` for all)']


def check_paiton_update():
    """Check for newer Paiton upstream: compare the local paiton-vllm-plugin
    checkout against origin/main on GitHub (same pattern as the manager's own
    updater). The Paiton Docker images are pinned per model in install_paiton.sh
    (and the GHCR org is API-private), so the repo's new commits are the
    upstream signal — a new image release lands as commits to the launchers +
    a new pin. Returns a dict (no HTTP status — the endpoint wraps it)."""
    repo = _paiton_repo()
    out = {
        'success': True,
        'installed': detect_paiton_docker()['installed'],
        'current': {'commit': None, 'date': None},
        'latest': {'commit': None, 'date': None},
        'up_to_date': False,
        'ahead': 0,
        'behind': 0,
        'commits': [],
        'diffstat': [],
        'message': '',
    }
    if not (repo / '.git').exists():
        out['success'] = False
        out['message'] = f'Paiton repo not found at {repo}'
        return out
    ok, _ = _git_in(repo, ['fetch', '--quiet', 'origin', 'main'], timeout=60)
    if not ok:
        out['success'] = False
        out['message'] = 'git fetch failed (check network / GitHub access)'
        return out
    ok, local = _git_in(repo, ['rev-parse', 'HEAD'])
    ok_remote, remote = _git_in(repo, ['rev-parse', 'origin/main'])
    if not (ok and ok_remote):
        out['success'] = False
        out['message'] = 'Paiton repo is not a git checkout with a HEAD'
        return out
    out['current']['commit'] = local[:8]
    ok, d = _git_in(repo, ['log', '-1', '--pretty=%cs'])
    if ok:
        out['current']['date'] = d
    out['latest']['commit'] = remote[:8]
    ok, d = _git_in(repo, ['log', '-1', '--pretty=%cs', 'origin/main'])
    if ok:
        out['latest']['date'] = d
    if local == remote:
        out['up_to_date'] = True
        return out
    ok, commits = _git_in(repo, ['log', '--pretty=format:%h %s', 'HEAD..origin/main'])
    if ok:
        out['commits'] = cap_update_list(commits.splitlines())
    ok, diffstat = _git_in(repo, ['diff', '--stat', 'HEAD..origin/main'])
    if ok:
        out['diffstat'] = cap_update_list(diffstat.splitlines())
    ok, behind = _git_in(repo, ['rev-list', '--count', 'HEAD..origin/main'])
    ok_ahead, ahead = _git_in(repo, ['rev-list', '--count', 'origin/main..HEAD'])
    out['behind'] = int(behind or 0)
    out['ahead'] = int(ahead or 0)
    return out


def update_paiton_repo():
    """Apply the Paiton update: git pull --ff-only in the paiton-vllm-plugin
    checkout (refreshes the launchers the install scripts delegate to).
    The pre-update commit is tagged (pre-update-backup) so a broken upstream
    release can be rolled back with one command.
    Returns (success, message)."""
    repo = _paiton_repo()
    if not (repo / '.git').exists():
        return False, f'Paiton repo not found at {repo}'
    ok, old = _git_in(repo, ['rev-parse', '--short', 'HEAD'])
    old_s = old if ok else '?'
    _git_in(repo, ['tag', '-f', 'pre-update-backup', 'HEAD'])
    # Discard any local (uncommitted) changes so the pull can't conflict.
    _git_in(repo, ['checkout', '--', '.'])
    ok, out = _git_in(repo, ['pull', '--ff-only', '--quiet', 'origin', 'main'], timeout=120)
    if not ok:
        return False, f'git pull failed (fast-forward only): {out[:300]}'
    ok, commit = _git_in(repo, ['rev-parse', '--short', 'HEAD'])
    commit = commit if ok else '?'
    return True, (f'Paiton repo updated {old_s} → {commit}. '
                  f'If it misbehaves: git -C {repo} reset --hard pre-update-backup')


def detect_strata():
    """Strata: Docker image present? terminal CLI installed? containers?

    Also reports which image family this computer needs (`family` /
    `family_backend`) so the installer card can show the vendor it runs on, and
    `family_unsupported` when the card is recognised but has no published image
    (an older AMD gfx target, for example). An Intel card is not recognised
    here — set STRATA_IMAGE_FAMILY=sycl for it.
    """
    out = {'installed': False, 'image': None, 'version': None, 'cli': False, 'detail': '', 'containers': [], 'installed_at': None,
           'family': '', 'family_backend': '', 'family_unsupported': False, 'family_note': ''}
    if not shutil.which('docker'):
        out['detail'] = 'docker not found'
        return out
    from loaders.strata import family_backend, family_of_tag, host_backend, host_family
    want = host_family()
    backend = host_backend()
    out['family'] = want or ''
    out['family_backend'] = family_backend(want) if want else (backend or '')
    out['family_unsupported'] = bool(backend) and not want
    rc, txt = _run(['docker', 'images', 'ghcr.io/niko1221/strata', '--format', '{{.Tag}}\t{{.CreatedAt}}'], timeout=10)
    imgs = []
    for line in (txt.strip().splitlines() or []):
        parts = (line.split('\t') + [''])[:2]
        tag = parts[0].strip()
        if tag and tag != '<none>':
            imgs.append({'tag': tag, 'created': _iso_docker_created(parts[1].strip())})
    imgs.sort(key=lambda i: i['created'] or '', reverse=True)
    if imgs:
        out['installed'] = True
        # Several card families can be pulled side by side; the one built for
        # this computer is what the services would actually run.
        mine = [i for i in imgs if family_of_tag(i['tag']) == want] if want else []
        chosen = (mine or imgs)[0]
        out['image'] = 'ghcr.io/niko1221/strata'
        out['version'] = chosen['tag']
        out['installed_at'] = chosen['created']
        out['family_note'] = (f"built for {family_of_tag(chosen['tag'])}, this card wants {want}"
                              if want and family_of_tag(chosen['tag']) not in ('', want) else '')
    # terminal CLI (strata launch/monitor/connect)
    cli = shutil.which('strata')
    if not cli:
        for cand in (Path.home() / '.local' / 'bin' / 'strata',
                     Path.home() / 'Applications' / 'strata',
                     Path.home() / '.strata' / 'bin' / 'strata'):
            if cand.exists():
                cli = str(cand)
                break
    out['cli'] = bool(cli)
    out['cli_version'] = None
    if cli:
        try:
            _, vtxt = _run([cli, '--version'], timeout=10)
            m = re.search(r'strata ([\d.]+)', vtxt or '')
            out['cli_version'] = m.group(1) if m else None
        except Exception:
            pass
    # containers (running or stopped)
    rc, txt = _run(['docker', 'ps', '-a', '--filter', 'name=strata', '--format', '{{.Names}}\t{{.Status}}'], timeout=10)
    lines = [l for l in (txt.strip().splitlines() or []) if l.strip()]
    for line in lines:
        name, status = (line.split('\t') + [''])[:2]
        out['containers'].append({'name': name, 'running': 'Up' in status, 'status': status.strip()})
    if out['installed']:
        out['detail'] = (f"image {out['version']}"
                         + (f" — {out['family_note']}" if out.get('family_note') else '')
                         + (' + CLI' if out['cli'] else ' (no terminal CLI)'))
    elif out['cli']:
        out['detail'] = 'terminal CLI only, no Docker image'
    else:
        out['detail'] = 'not installed'
    return out


def _strata_local_layout():
    """(models_dir, fingerprint-map) of the Strata app's data dir, or (None, {}).
    Lives in loaders.strata.local_layout() so the model list and the deletion
    path read the same file lists; kept under this name for the callers here."""
    from loaders.strata import local_layout
    return local_layout()


def detect_strata_local_models():
    """Models the Strata app has already downloaded into its own data dir — see
    loaders.strata.local_models(). Returns a map keyed by 'family/model' with
    on_disk / bytes_gb / verified, so the UI never offers to re-download a
    weight that is already on the box."""
    from loaders.strata import local_models
    return local_models()


def detect_radiance():
    """Radiance: Docker image present? containers?"""
    out = {'installed': False, 'image': None, 'version': None, 'detail': '', 'containers': [], 'installed_at': None}
    if not shutil.which('docker'):
        out['detail'] = 'docker not found'
        return out
    rc, txt = _run(['docker', 'images', 'stilldeadcode/radiance', '--format', '{{.Tag}}'], timeout=10)
    tags = [l for l in (txt.strip().splitlines() or []) if l.strip()]
    if tags:
        out['installed'] = True
        out['image'] = 'stilldeadcode/radiance'
        # The image ID identifies the actually-pulled build — the tag is
        # 'latest', but the ID changes when Update pulls a newer build.
        rc, txt = _run(['docker', 'images', 'stilldeadcode/radiance', '--format', '{{.ID}}'], timeout=10)
        img_id = (txt.strip().splitlines() or [None])[0]
        out['version'] = img_id[:8] if img_id else tags[0]
        # Get the image's creation date (the build this tag currently points at)
        rc, txt = _run(['docker', 'images', 'stilldeadcode/radiance', '--format', '{{.CreatedAt}}'], timeout=10)
        if txt.strip():
            out['installed_at'] = _iso_docker_created(txt.strip())
    # containers (running or stopped)
    rc, txt = _run(['docker', 'ps', '-a', '--filter', 'name=radiance', '--format', '{{.Names}}\t{{.Status}}'], timeout=10)
    lines = [l for l in (txt.strip().splitlines() or []) if l.strip()]
    for line in lines:
        name, status = (line.split('\t') + [''])[:2]
        out['containers'].append({'name': name, 'running': 'Up' in status, 'status': status.strip()})
    if out['installed']:
        out['detail'] = f"image {out['version']}"
    else:
        out['detail'] = 'not installed'
    return out


def detect_hermes():
    """Hermes Agent: installed? version? webapp enabled? webapp reachable?"""
    out = {'installed': False, 'version': None, 'webapp_enabled': None, 'webapp_reachable': False, 'installed_at': None, 'detail': ''}
    hermes = shutil.which('hermes')
    if not hermes:
        for cand in pc.hermes_bin_candidates():
            if os.path.exists(cand):
                hermes = cand
                break
    if not hermes:
        return out
    out['installed'] = True
    out['installed_at'] = _iso_mtime(hermes)
    _, txt = _run([hermes, '--version'], timeout=15)
    m = re.search(r'Hermes Agent v([\d.]+)', txt)
    out['version'] = m.group(1) if m else None
    # webapp enabled in config.yaml?
    cfg = hermes_root() / 'config.yaml'
    if cfg.exists():
        try:
            m = re.search(r'^\s*webapp:\s*\n\s*enabled:\s*(true|false)', cfg.read_text(), re.M)
            if m:
                out['webapp_enabled'] = m.group(1) == 'true'
        except Exception:
            pass
    # webapp reachable?
    try:
        with urllib.request.urlopen('http://127.0.0.1:9120/', timeout=3) as r:
            out['webapp_reachable'] = r.status == 200
    except Exception:
        out['webapp_reachable'] = False
    return out


def detect_comfyui(venv=None):
    """ComfyUI: installed? (checkout + venv present)."""
    # Bounded request path: this arg (the card's comfy_dir) decides which
    # checkout is probed and which .venv python later feeds git probes.
    comfy_dir = Path(_bounded_path(venv, os.path.expanduser('~/ComfyUI-plain'), 'comfy_dir'))
    out = {'installed': False, 'dir': str(comfy_dir), 'version': None, 'installed_at': None, 'detail': ''}
    if comfy_dir.exists() and (comfy_dir / 'main.py').exists():
        out['installed'] = True
        if Path(pc.venv_python(comfy_dir / '.venv')).exists():
            out['detail'] = 'venv ready'
        else:
            out['detail'] = 'checkout present, no venv yet'
        # Checkout version (changes on Update — git pull)
        if (comfy_dir / '.git').exists():
            try:
                _, vtxt = _run(['git', '-C', str(comfy_dir), 'describe', '--tags', '--always'], timeout=10)
                v = (vtxt or '').strip()
                if v:
                    out['version'] = v
                # Last update = committer date of HEAD (moves on each git pull)
                _, cdt = _run(['git', '-C', str(comfy_dir), 'log', '-1', '--format=%cI'], timeout=10)
                cdt = (cdt or '').strip()
                if cdt:
                    out['installed_at'] = cdt
            except Exception:
                pass
    else:
        out['detail'] = f'no ComfyUI at {comfy_dir}'
    return out


def detect_lmstudio():
    """LM Studio: installed? (lms CLI / AppImage / /opt, any distro)."""
    home = Path.home()
    out = {
        'installed': False,
        'lms': None,
        'version': None,
        'detail': '',
    }
    # lms CLI: PATH, then the official curl|bash location, then common AppImage / .deb spots
    lms = shutil.which('lms')
    if not lms and (home / '.lmstudio' / 'bin' / 'lms').exists():
        lms = str(home / '.lmstudio' / 'bin' / 'lms')
    if not lms and (home / '.lmstudio' / 'bin' / 'lms.exe').exists():
        lms = str(home / '.lmstudio' / 'bin' / 'lms.exe')
    if not lms:
        for cand in (
            home / 'Applications' / 'LM-Studio.AppImage',
            home / 'Downloads' / 'LM-Studio.AppImage',
            home / 'LM-Studio.AppImage',
        ):
            if cand.exists():
                lms = str(cand)
                break
    if not lms and Path('/opt/LM Studio').is_dir():
        lms = '/opt/LM Studio'
    if lms:
        out['installed'] = True
        out['lms'] = lms
        out['installed_at'] = _iso_mtime(lms)
        is_cli = lms.endswith('/lms') or lms == 'lms' or lms.lower().endswith('lms.exe')
        out['detail'] = 'lms CLI' if is_cli else 'AppImage / app dir'
        # CLI commit (changes with each app update). Only run it when lms is
        # actually a CLI — an AppImage path would launch the app, not print a version.
        if is_cli:
            try:
                _, vtxt = _run([lms, '--version'], timeout=10)
                m = re.search(r'commit:\s*([0-9a-f]{6,})', vtxt or '', re.I)
                if m:
                    out['version'] = m.group(1)
                else:
                    first = (vtxt or '').strip().splitlines()
                    out['version'] = first[0][:40] if first else None
            except Exception:
                pass
    else:
        out['detail'] = 'no LM Studio found (lms CLI, AppImage, /opt/LM Studio)'
    return out


def detect_unsloth():
    """Unsloth + Unsloth Studio (Training Center backend): installed?
    Filesystem-only — mirrors traincenter/engines.detect() paths, never
    imports torch or spawns the CLI. Version comes from the dist-info dir
    name; installed_at from its mtime (the install job writes it last).
    """
    unsloth_dir = Path(os.environ.get('UNSLOTH_CHECKOUT') or (Path.home() / 'unsloth')).expanduser()
    studio_home = Path(os.environ.get('UNSLOTH_STUDIO_HOME') or (unsloth_dir / 'studio')).expanduser()
    venv = studio_home / 'unsloth_studio'
    cli = None
    for name in ('unsloth', 'unsloth-studio'):
        if (venv / 'bin' / name).exists():
            cli = venv / 'bin' / name
            break
    version, installed_at = None, None
    try:
        infos = list((venv / 'lib').glob('python*/site-packages/unsloth-*.dist-info'))
        if infos:
            version = infos[0].name[len('unsloth-'):-len('.dist-info')]
            installed_at = _iso_mtime(infos[0])
    except OSError:
        pass
    installed = Path(pc.venv_python(venv)).exists() and cli is not None
    return {'installed': installed, 'version': version, 'installed_at': installed_at,
            'dir': str(unsloth_dir), 'venv': str(venv) if Path(pc.venv_python(venv)).exists() else None,
            'detail': str(cli) if cli else ('no venv at ' + str(venv))}


def detect_llamafactory():
    """LLaMA-Factory (Training Center engine #2): installed?
    Filesystem-only, same convention as detect_unsloth."""
    lf_dir = Path(os.environ.get('LLAMAFACTORY_CHECKOUT') or (Path.home() / 'llama-factory')).expanduser()
    venv = lf_dir / '.venv'
    cli = venv / 'bin' / 'llamafactory-cli'
    version, installed_at = None, None
    try:
        infos = list((venv / 'lib').glob('python*/site-packages/llamafactory-*.dist-info'))
        if infos:
            version = infos[0].name[len('llamafactory-'):-len('.dist-info')]
            installed_at = _iso_mtime(infos[0])
    except OSError:
        pass
    installed = Path(pc.venv_python(venv)).exists() and cli.exists()
    return {'installed': installed, 'version': version, 'installed_at': installed_at,
            'dir': str(lf_dir), 'venv': str(venv) if Path(pc.venv_python(venv)).exists() else None,
            'detail': str(cli) if cli.exists() else ('no venv at ' + str(venv))}


def detect_llamacpp():
    """llama.cpp (llama-server): installed? Filesystem-only.

    Candidates: the ~/.local/bin symlink the installer writes, the install
    prefix (or build tree) under the ~/llama.cpp checkout, and a manual
    /usr/local/bin. The version marker is written by install_llamacpp.sh
    (git describe at build time) — no CLI spawn per poll.
    """
    home = Path.home()
    cands = [
        home / '.local' / 'bin' / 'llama-server',
        home / 'llama.cpp' / 'install' / 'bin' / 'llama-server',
        home / 'llama.cpp' / 'build' / 'bin' / 'llama-server',
        Path('/usr/local/bin/llama-server'),
        home / 'llama.cpp' / 'bin' / 'llama-server.exe',   # Windows installer
    ]
    binary = None
    for c in cands:
        if c.exists():
            binary = str(c)
            break
    if not binary:
        binary = shutil.which('llama-server')
    out = {'installed': False, 'version': None, 'installed_at': None, 'detail': ''}
    if binary:
        out['installed'] = True
        out['detail'] = binary
        out['installed_at'] = _iso_mtime(binary)
        # The stamp sits in the install dir, and that dir is a parameter, not a
        # constant: install_llamacpp.ps1 writes .llama_cpp_version into -Dir and
        # the binary into Dir\bin, so an install pointed anywhere other than the
        # default had a version file the status path never looked at, and the
        # card showed an install with no version. Derive the candidates from the
        # binary we actually found, keeping the default location first.
        markers = [home / 'llama.cpp' / '.llama_cpp_version']
        _b = Path(binary)
        markers += [_b.parent / '.llama_cpp_version', _b.parent.parent / '.llama_cpp_version']
        for marker in markers:
            if marker.exists():
                try:
                    first = marker.read_text().strip().splitlines()[0]
                    out['version'] = first[:60]
                    break
                except (OSError, IndexError):
                    pass
        if pc.IS_WINDOWS:
            if not out['version']:
                # release zips unpack as llama-bNNNN-bin-win-<backend>-x64
                m = re.search(r'llama-(b\d+)-bin-win-', binary, re.IGNORECASE)
                if m:
                    out['version'] = m.group(1)
            warning = _llamacpp_cuda_runtime_missing(binary)
            if warning:
                out['detail'] += f' — {warning}'
    else:
        out['detail'] = 'no llama-server binary (native build or docker image)'
    return out


def _llamacpp_cuda_runtime_missing(binary):
    """Windows: a CUDA build of llama.cpp ships the CUDA runtime as a separate
    cudart-llama-bin-win-cuda-*.zip. Without cudart64_*.dll next to the exe
    (or on PATH) ggml-cuda.dll does not load and llama-server silently runs
    on the CPU ("Available devices: (none)"). Returns a warning or ''."""
    bin_dir = Path(binary).parent
    if not (bin_dir / 'ggml-cuda.dll').exists():
        return ''
    # The DLL needs the runtime of ITS CUDA major (a cuda-12.4 build loads
    # cudart64_12.dll; a CUDA 13 toolkit on PATH does not help). The release
    # folder names it; the manager's own install dir does not, so any major.
    m = re.search(r'cuda-(\d+)', str(bin_dir), re.IGNORECASE)
    major = m.group(1) if m else '*'
    needed = [f'cudart64_{major}.dll', f'cublas64_{major}.dll']
    dirs = [bin_dir] + [Path(p) for p in os.environ.get('PATH', '').split(os.pathsep) if p]
    missing = []
    for name in needed:
        found = False
        for d in dirs:
            try:
                if any(d.glob(name)):
                    found = True
                    break
            except OSError:
                continue
        if not found:
            missing.append(name)
    if not missing:
        return ''
    return (f'CUDA build without the CUDA runtime ({", ".join(missing)}): '
            'llama-server runs on the CPU. Update reinstalls it with the runtime.')


def detect_ollama():
    """Ollama: installed? Filesystem-only.

    Candidates: the ~/.local/bin symlink the installer writes, the binary in
    the ~/ollama install prefix, and a manual /usr/local/bin. The version
    marker is written by install_ollama.sh (`ollama -v` output) — no CLI
    spawn per poll. The model store (~/.ollama) is data, not install state.
    """
    home = Path.home()
    cands = [
        home / '.local' / 'bin' / 'ollama',
        home / 'ollama' / 'bin' / 'ollama',
        Path('/usr/local/bin/ollama'),
        # Windows (winget / OllamaSetup.exe): a per-user install, visible
        # before the backend's PATH picks it up
        Path(os.environ.get('LOCALAPPDATA', home)) / 'Programs' / 'Ollama' / 'ollama.exe',
    ]
    binary = None
    for c in cands:
        if c.exists():
            binary = str(c)
            break
    if not binary:
        binary = shutil.which('ollama')
    out = {'installed': False, 'version': None, 'installed_at': None, 'detail': ''}
    if binary:
        out['installed'] = True
        out['detail'] = binary
        out['installed_at'] = _iso_mtime(binary)
        markers = [home / 'ollama' / '.version']
        try:
            resolved = Path(binary).resolve()
            markers.append(resolved.parent.parent / '.version')
        except OSError:
            pass
        for marker in markers:
            if marker.exists():
                try:
                    out['version'] = marker.read_text().strip().splitlines()[0][:60]
                except (OSError, IndexError):
                    pass
                break
    else:
        out['detail'] = 'no ollama binary or docker image'
    return out


def detect_guidellm(venv='~/guidellm-venv'):
    """GuideLLM benchmark engine: own venv + pip package. Filesystem-only
    (the status poll runs every 5 s — a `pip show` spawn would be fine but a
    metadata import is cheaper)."""
    home = Path(os.path.expanduser(venv))
    out = {
        'installed': False,
        'venv': str(home),
        'version': None,
        'detail': '',
    }
    py = Path(pc.venv_python(home))
    if not py.exists():
        out['detail'] = f'no venv at {home}'
        return out
    try:
        r = subprocess.run(
            [str(py), '-c', 'import importlib.metadata as m; print(m.version("guidellm"))'],
            capture_output=True, text=True, timeout=20,
        )
        ver = (r.stdout or '').strip()
        if r.returncode == 0 and ver and 'not found' not in ver.lower():
            out['installed'] = True
            out['version'] = ver
            return out
    except Exception:
        pass
    out['detail'] = 'venv present but guidellm missing — re-run the install'
    return out


def detect_intel_venv(venv='~/.eval-venv'):
    """Intelligence-benchmark engine (lm-eval-harness + CPU torch) in its own
    venv. Filesystem-only, same reasoning as detect_guidellm."""
    home = Path(os.path.expanduser(venv))
    out = {'installed': False, 'venv': str(home), 'version': None, 'detail': ''}
    py = Path(pc.venv_python(home))
    if not py.exists():
        out['detail'] = f'no venv at {home}'
        return out
    try:
        r = subprocess.run(
            [str(py), '-c', 'import importlib.metadata as m; print(m.version("lm-eval"))'],
            capture_output=True, text=True, timeout=20,
        )
        ver = (r.stdout or '').strip()
        if r.returncode == 0 and ver and 'not found' not in ver.lower():
            out['installed'] = True
            out['version'] = ver
            return out
    except Exception:
        pass
    out['detail'] = 'venv present but lm-eval missing — re-run the install'
    return out


# ---------------------------------------------------------------------------
# Hermes Desktop (the Electron app) — detect / build job / launch (0.5.532).
# Unlike system daemons (Tailscale), everything desktop-related is per-user:
# `hermes desktop` builds and runs it with no root, so the Manager drives it
# fully. Detection is filesystem-only; the running probe is best-effort info.
# ---------------------------------------------------------------------------

_DESKTOP_ENTRY_NAME = 'com.nousresearch.hermes.desktop'
# Cmdline shapes of a running desktop: the packaged binary (renamed Electron),
# the `hermes desktop` wrapper, the --source Electron form, and the bundle
# launcher. A bare 'Hermes' is too broad, so the binary is path-anchored.
_DESKTOP_RUN_RE = re.compile(
    r'linux-unpacked/Hermes|hermes\s+desktop|hermes-desktop|Hermes Agent'
    r'|electron-main\.mjs', re.I)


def _parse_entry_exec(text):
    """Pure: first Exec= line of a .desktop file ('' when absent)."""
    for line in (text or '').splitlines():
        if line.startswith('Exec='):
            return line[5:].strip()
    return ''


def _match_running(cmdlines):
    """Pure: does any process cmdline look like a running Hermes Desktop?"""
    for line in cmdlines or []:
        if not line.strip() or 'ps -eo' in line:
            continue
        if _DESKTOP_RUN_RE.search(line):
            return True
    return False


def _desktop_entry_exec():
    """The installed launcher's command line (user dir shadows system dir)."""
    for d in (Path.home() / '.local' / 'share' / 'applications',
              Path('/usr/share/applications')):
        p = d / _DESKTOP_ENTRY_NAME
        try:
            if p.is_file():
                return _parse_entry_exec(p.read_text(errors='replace'))
        except OSError:
            continue
    return ''


def _ps(src, timeout=15):
    """Run an inline PowerShell probe and return stdout ('' if unavailable).
    Callers are all behind IS_WINDOWS; a probe that fails reads as absent,
    which is the same honesty the POSIX probes use."""
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', src],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or '').strip()
    except (OSError, subprocess.SubprocessError):
        return ''


_MSIX_APPID_CACHE = {}


def _hermes_msix_appid():
    r"""AUMID of a registered Hermes desktop package, '' when there is none.

    Hermes on Windows ships two ways and they launch completely differently:
    the Microsoft Store / App Installer MSIX has no source tree and no desktop
    entry (you start it by AUMID through shell:AppsFolder), while install.ps1
    gives you a `hermes desktop` command. Get-StartApps lists plain shortcuts
    too (`UserStartMenuShortcut\...\Hermes.lnk`, `Microsoft.AutoGenerated.{...}`)
    and those cannot be started through AppsFolder; only an AUMID carries the
    '!' separator, so that is the discriminator. Cached: this spawns PowerShell,
    and detection runs on every status poll.
    """
    if not pc.IS_WINDOWS:
        return ''
    if 'appid' in _MSIX_APPID_CACHE:
        return _MSIX_APPID_CACHE['appid']
    src = ("Get-StartApps | Where-Object { $_.Name -like '*Hermes*' } | "
           'ForEach-Object { $_.Name + "\\t" + $_.AppID }')
    appid = ''
    for line in _ps(src).splitlines():
        _name, _, cand = line.partition('\t')
        cand = cand.strip()
        if '!' in cand:
            appid = cand
            break
    _MSIX_APPID_CACHE['appid'] = appid
    return appid


def hermes_install_tree():
    """The Hermes SOURCE tree (its config/home root is one level up).

    Resolved through hermes_root(), never Path.home(): on Windows a real
    install.ps1 layout keeps the home at %LOCALAPPDATA%\\hermes and ~/.hermes
    does not exist, so anything probed under the home directory is invisible.
    """
    return hermes_root() / 'hermes-agent'


def hermes_webapp_renderer():
    """Path of the built Webapp renderer, or None when it was never built.

    `hermes webapp --skip-build` — the form every Chat button uses — refuses
    outright when this is missing. Linux never hits that because
    scripts/install_hermes.sh runs `hermes webapp --build-only` at install
    time; a Windows box gets Hermes from install.ps1, which does not build it,
    so its Chat buttons used to fail with a 500 whose text was raw CLI output.
    """
    p = hermes_install_tree() / 'apps' / 'desktop' / 'dist-webapp'
    try:
        if p.is_dir() and any(p.iterdir()):
            return p
    except OSError:
        pass
    return None


def _hermes_win_built():
    """Windows: is there a Hermes Desktop to start? Either a package is
    registered (Store/MSIX) or the source installer has built one. The build
    folder is globbed, not named, because electron-builder's directory and exe
    follow the product name rather than a constant we control."""
    root = hermes_install_tree() / 'apps' / 'desktop' / 'release'
    try:
        for d in root.glob('*unpacked*'):
            if any(f.suffix.lower() == '.exe' for f in d.glob('Hermes*.exe')):
                return True
    except OSError:
        pass
    return bool(_hermes_msix_appid())


def _hermes_desktop_launch_windows(appid, hermes_bin):
    """Pure: the Windows launch command, plus the reason when there is none.
    The package wins over the CLI because a Store install has no tree to build
    and no launcher file to read."""
    if appid:
        return ['explorer.exe', f'shell:AppsFolder\\{appid}'], ''
    if hermes_bin:
        return [hermes_bin, 'desktop'], ''
    return [], ('Hermes Desktop is not installed on this machine. Windows is a '
                'supported Hermes platform: install it from the Microsoft Store, '
                'open the .appinstaller bundle, or run '
                'iex (irm https://hermesagent.com/install.ps1)')


def detect_hermes_desktop():
    """Hermes Desktop state on this machine."""
    out = {'supported': True, 'hermes_bin': None, 'built': False,
           'bundle_install': False, 'desktop_entry': False, 'entry_exec': '',
           'running': False, 'msix': False, 'buildable': not pc.IS_WINDOWS}
    binp = _hermes_bin()
    if pc.IS_WINDOWS:
        # A Store/MSIX install has no hermes on this process's PATH guarantee,
        # so a registered package alone counts as an install worth showing.
        appid = _hermes_msix_appid()
        out['msix'] = bool(appid)
        if not binp and not appid:
            out['supported'] = False
            return out
        out['hermes_bin'] = binp
        out['built'] = _hermes_win_built()
        out['running'] = _match_running(_ps('Get-Process | ForEach-Object { $_.ProcessName }').splitlines())
        return out
    if not binp:
        # POSIX keeps the block visible without a CLI: the Build button's job
        # is what provisions Hermes and builds the desktop from source.
        return out
    out['hermes_bin'] = binp
    # Packaged app: `hermes desktop` builds release/linux-unpacked/Hermes in
    # the install tree (dist/ holds renderer assets, not the runnable app).
    pkg = (Path.home() / '.hermes' / 'hermes-agent' / 'apps' / 'desktop'
           / 'release' / 'linux-unpacked' / 'Hermes')
    out['built'] = pkg.is_file() and os.access(pkg, os.X_OK)
    data_home = Path(os.environ.get('XDG_DATA_HOME')
                     or (Path.home() / '.local' / 'share'))
    bundles = data_home / 'hermes' / 'bundles'
    try:
        out['bundle_install'] = bundles.is_dir() and any(bundles.iterdir())
    except OSError:
        pass
    if out['bundle_install']:
        out['built'] = True
    entry = _desktop_entry_exec()
    out['desktop_entry'] = bool(entry)
    out['entry_exec'] = entry
    if out['supported']:
        try:
            r = subprocess.run(['ps', '-eo', 'args'], capture_output=True,
                               text=True, timeout=5)
            out['running'] = _match_running((r.stdout or '').splitlines())
        except Exception:  # noqa: BLE001 - informational only
            pass
    return out


# A GUI app launched by the Manager inherits THIS process's environment, and a
# systemd user unit does not always have a display in it. On a 2026-12-20 boot the
# backend unit came up at 16:44:20 while Plasma exported the session env at
# 16:44:38 — the unit kept DBUS but never got DISPLAY/WAYLAND_DISPLAY, so every
# Manager-spawned Hermes Desktop died at 'Missing X server or $DISPLAY' with its
# output pointed at DEVNULL: a button that appeared to do nothing while detection
# (filesystem-only) kept reporting built=true. The systemd user manager holds the
# session's live answer, so ask it instead of trusting what this process happened
# to inherit.
_SESSION_ENV_KEYS = ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_SESSION_TYPE',
                     'XDG_CURRENT_DESKTOP', 'XDG_SEAT', 'XDG_VTNR',
                     'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR',
                     'XKB_DEFAULT_LAYOUT', 'XKB_DEFAULT_MODEL', 'XKB_DEFAULT_VARIANT',
                     'GDK_BACKEND', 'QT_QPA_PLATFORM', 'MOZ_ENABLE_WAYLAND')


def _unquote_unit_value(raw):
    """`systemctl show-environment` double-quotes values containing '$' and
    backslash-escapes the '$', '"' and '\\' inside them."""
    v = raw.strip()
    if len(v) < 2 or v[0] != '"' or v[-1] != '"':
        return v
    v, out, i = v[1:-1], [], 0
    while i < len(v):
        if v[i] == '\\' and i + 1 < len(v):
            out.append(v[i + 1])
            i += 2
        else:
            out.append(v[i])
            i += 1
    return ''.join(out)


def _session_environment(base=None):
    """`base` (default: a copy of os.environ) with any display/session key it is
    missing filled from `systemctl --user show-environment`. Fill-only: a value
    this process already carries always wins, so an intentional override — and a
    machine with no systemd user manager at all — behaves exactly as before.
    Never raises; returns the merged dict."""
    env = dict(os.environ if base is None else base)
    if pc.IS_WINDOWS:
        return env
    try:
        r = subprocess.run(['systemctl', '--user', 'show-environment'],
                           capture_output=True, text=True, timeout=4)
        if r.returncode != 0:
            return env
        for line in (r.stdout or '').splitlines():
            if '=' not in line:
                continue
            key, val = line.split('=', 1)
            key, val = key.strip(), _unquote_unit_value(val)
            if key in _SESSION_ENV_KEYS and val and not env.get(key):
                env[key] = val
    except Exception:  # noqa: BLE001 - no systemd, no bus, old systemd: inherit as before
        pass
    return env


_DESKTOP_ALREADY_UP = 'single-instance lock'


def _desktop_death_reason(tail, code=None):
    """Why a just-spawned desktop exited, or '' when nothing looks wrong.
    Hermes Desktop is single-instance: a fast exit whose log mentions the lock is
    the existing window being focused, not a failure."""
    text = tail or ''
    if _DESKTOP_ALREADY_UP in text:
        return ''
    for line in reversed([l.strip() for l in text.splitlines() if l.strip()]):
        low = line.lower()
        if 'missing x server' in low or '$display' in low:
            return ('the Manager backend has no display in its environment — it '
                    'started before the desktop session exported one. Restart it '
                    'while logged in: systemctl --user restart vllm-manager-backend')
        if 'wayland' in low and ('display' in low or 'connect' in low):
            return 'the Manager backend has no Wayland display in its environment'
        if 'platform failed to initialize' in low:
            return ('Hermes Desktop could not open a display — the Manager backend '
                    'has none in its environment; restart it while logged in: '
                    'systemctl --user restart vllm-manager-backend')
        if 'no such file or directory' in low or 'command not found' in low:
            return f'the desktop launch command failed: {line}'
    if code:
        return f'Hermes Desktop exited at once (code {code}); see the launch log'
    return ''


def launch_hermes_desktop():
    """Launch Hermes Desktop detached from the Manager. The child env is the
    inherited one plus anything the systemd user manager knows that this process
    is missing (see _session_environment) — a user unit that starts before the
    desktop session has no display, and Electron dies quietly without one.
    Prefers the installed desktop entry (the user's own launcher line). The
    child's output goes to logs/hermes-desktop-launch.log so a silent death can
    be explained rather than swallowed. Returns (pid, error)."""
    if pc.IS_WINDOWS:
        cmd, err = _hermes_desktop_launch_windows(_hermes_msix_appid(), _hermes_bin())
        if not cmd:
            return None, err
        try:
            # explorer.exe hands the package off and exits; the app is its own
            # process, so nothing here needs detaching.
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            return proc.pid, ''
        except OSError as e:
            return None, f'launch failed: {e}'
    d = detect_hermes_desktop()
    if not d['hermes_bin']:
        return None, 'Hermes CLI is not installed'
    if not d['built']:
        return None, 'Hermes Desktop is not built yet — use Build first'
    import shlex
    if d['entry_exec']:
        # Drop desktop-entry field codes (%U, %f, ...) — we launch with no URI.
        cmd = [c for c in shlex.split(d['entry_exec'])
               if not re.fullmatch(r'%[a-zA-Z@fFuUdDnNickvm]', c)]
    else:
        cmd = [d['hermes_bin'], 'desktop', '--skip-build']
    if not cmd:
        return None, 'desktop entry Exec is empty'
    env = _session_environment()
    log_path = None
    try:
        LOG_DIR.mkdir(exist_ok=True)
        log_path = LOG_DIR / 'hermes-desktop-launch.log'
        # The spawned app keeps this descriptor open, so it accumulates across
        # launches and runs; start a fresh one past a quarter megabyte.
        if log_path.exists() and log_path.stat().st_size > 262144:
            log_path.write_bytes(b'')
        offset = log_path.stat().st_size if log_path.exists() else 0
        logf = open(log_path, 'ab')
    except OSError:
        offset, logf = 0, subprocess.DEVNULL
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=logf, stderr=logf, env=env,
                                **pc.detached_kwargs())
    except OSError as e:
        if hasattr(logf, 'close'):
            logf.close()
        return None, f'launch failed: {e}'
    if hasattr(logf, 'close'):
        logf.close()          # the child holds its own copy of the descriptor
    # The wrapper exits on its own once Electron is up, so a child that is gone
    # after a moment is not by itself news — what the child printed is. Read
    # only what this launch appended (DEVNULL used to throw that away, which is
    # how a missing display became an unexplainable silent button).
    deadline = time.time() + 1.5
    while proc.poll() is None and time.time() < deadline:
        time.sleep(0.15)
    code = proc.poll()
    if code is None:
        return proc.pid, ''
    tail = ''
    if log_path is not None:
        try:
            with open(log_path, 'rb') as fh:
                fh.seek(offset)
                tail = fh.read(4000).decode('utf-8', 'replace')
        except OSError:
            tail = ''
    reason = _desktop_death_reason(tail, code)
    if reason:
        return None, reason
    return proc.pid, ''


def _hermes_memory_provider(profile=''):
    """Value of `memory: provider:` in a profile's config.yaml (line-based, no YAML dep)."""
    home, _ = _hermes_profile_home(profile)
    cfg = home / 'config.yaml'
    if not cfg.exists():
        return None
    try:
        lines = cfg.read_text().splitlines()
    except Exception:
        return None
    i, n = 0, len(lines)
    while i < n:
        if re.match(r'^memory:\s*$', lines[i]):
            j = i + 1
            while j < n:
                if re.match(r'^\S', lines[j]) and not lines[j].lstrip().startswith('#'):
                    break  # real top-level key — end of the memory block
                m = re.match(r'^  provider:\s*(\S+)', lines[j])
                if m:
                    return m.group(1).strip('"\'')
                j += 1
            return None
        i += 1
    return None


def detect_openviking(profile=''):
    """OpenViking (Hermes long-term memory): server, embeddings, plugin, Hermes config.

    profile: '' = sticky default. The server/embedding state is host-wide;
    the plugin + memory-provider checks are per-profile (that's what the
    installer wires on install)."""
    home, name = _hermes_profile_home(profile)
    out = {
        'installed': False,
        'server': False,
        'server_version': None,
        'embed': False,
        'plugin': False,
        'hermes_configured': False,
        'autostart': None,
        'mode': None,
        'owner': None,
        'reboot': None,
        'service_available': False,
        'profile': name,
        'installed_at': None,
        'detail': '',
    }
    # OpenViking server health (:1934)
    try:
        with urllib.request.urlopen('http://127.0.0.1:1934/health', timeout=3) as r:
            if r.status == 200:
                data = json.loads(r.read())
                out['server'] = bool(data.get('healthy'))
                out['server_version'] = data.get('version')
    except Exception:
        pass
    # Embedding service health (:8091)
    try:
        with urllib.request.urlopen('http://127.0.0.1:8091/health', timeout=3) as r:
            if r.status == 200:
                data = json.loads(r.read())
                out['embed'] = bool(data.get('ready'))
    except Exception:
        pass
    # 'Up right now' (the health checks above) and 'up after a reboot' are not
    # the same question, and the second one is the failure people notice late —
    # a memory service that answers today and is silent after the machine moves.
    # Only answerable where there is a service manager to ask.
    _units = openviking_autostart_state()
    if _units:
        out['autostart'] = all(_units.values())
    # Who runs it, and who will run it next time. mode/owner are the answer to
    # 'attached to the Manager or a service?', and they must never both be true:
    # owner 'both' means something started behind our back and the card says so.
    out['mode'] = openviking_mode()
    out['owner'] = openviking_owner()
    out['service_available'] = openviking_units_installed()
    # 'Up right now' (owner) and 'up after a reboot' (reboot) are different
    # questions: reboot is a promise about the owner the user CHOSE, so in manager
    # mode it stays 'manager' even while nothing is running -- and on Windows it is
    # checkable, because the Manager's own logon task is what brings Viking back.
    if out['mode'] == 'manager':
        out['reboot'] = 'manager' if out['owner'] in ('manager', 'none') else 'mixed'
        if out['reboot'] == 'manager' and pc.IS_WINDOWS:
            if (pc.win_task_states() or {}).get('vllm-manager-backend') == 'Disabled':
                out['reboot'] = 'off'
    elif out['owner'] == 'manager':
        out['reboot'] = 'mixed'      # a child is running while service mode is asked for
    elif out['autostart'] is True:
        out['reboot'] = 'service'
    elif out['autostart'] is False:
        out['reboot'] = 'off'
    else:
        out['reboot'] = 'unknown'
    # Hermes plugin (per-profile: each profile installs its own copy)
    out['plugin'] = (home / 'plugins' / 'openviking' / '__init__.py').exists()
    # Hermes memory provider (per-profile config)
    provider = _hermes_memory_provider(profile)
    out['hermes_configured'] = (provider == 'openviking')
    # When the server package was last installed/updated (its own venv). The
    # layout is platform-shaped: Windows puts site-packages under Lib, with no
    # pythonX.Y directory in between.
    venv_present = False
    try:
        venv = Path.home() / '.openviking' / 'venv'
        glob = ('Lib/site-packages/openviking-*.dist-info' if pc.IS_WINDOWS
                else 'lib/python*/site-packages/openviking-*.dist-info')
        infos = sorted(venv.glob(glob), key=lambda p: p.stat().st_mtime)
        if infos:
            out['installed_at'] = _iso_mtime(infos[-1])
            venv_present = True
    except OSError:
        pass
    # 'installed' must survive the card's Stop toggle: venv on disk is the
    # install evidence; server health is the RUN state shown separately.
    # The host stack + per-profile wiring: if the probed profile isn't wired
    # but others are, the machine clearly runs OpenViking — report installed
    # and name the gap (the dropdown shows per-profile state; auto-wiring
    # closes it for new profiles).
    out['running'] = out['server']
    wired_here = out['plugin'] and out['hermes_configured']
    wired_any = [] if wired_here else [
        p['id'] for p in detect_openviking_profiles() if p['plugin'] and p['configured']]
    out['installed'] = (out['server'] or venv_present) and (wired_here or bool(wired_any))
    if not out['installed']:
        missing = []
        if not (out['server'] or venv_present):
            missing.append('server')
        if not out['plugin']:
            missing.append('Hermes plugin')
        if not out['hermes_configured']:
            missing.append('Hermes memory config')
        out['detail'] = 'missing: ' + ', '.join(missing) if missing else ''
    elif wired_any:
        out['detail'] = (f"not wired on '{name}'; active on: " +
                         ', '.join(wired_any[:4]))
    return out


OPENVIKING_UNITS = ('openviking-server.service', 'openviking-embed.service')


def openviking_toggle(action):
    """Card power toggle: start/stop Viking under whoever owns it.

    This used to call systemctl unconditionally, which made the button a dead
    thing in manager mode and on a host with no service manager at all. It follows
    the mode the card shows instead. Pressing power is 'run it / stop it', not
    'move it to the other owner' -- changing the owner is the mode button, because
    that one has to stop one side and start the other.
    Returns (ok, error)."""
    if action not in ('start', 'stop'):
        return None, 'action must be start or stop'
    if openviking_mode() == 'manager':
        if action == 'start':
            ok, err = openviking_children_start(reason='toggle')
            return (True, None) if ok else (None, err)
        ok, err, _stopped = openviking_children_stop()
        return (True, None) if ok else (None, err)
    if not shutil.which('systemctl'):
        return None, ('no systemd units to start or stop here -- run OpenViking with '
                      'the Manager instead (the card has that button)')
    # Unit order: start embedder first (server wants it up), stop server first
    # (so nothing calls the embedder mid-teardown).
    units = list(reversed(OPENVIKING_UNITS)) if action == 'start' else list(OPENVIKING_UNITS)
    rc, txt = _run(['systemctl', '--user', action] + units, timeout=60)
    if rc != 0:
        return None, (txt or f'systemctl --user {action} failed').strip()[:300]
    return True, None


def openviking_autostart(enabled):
    """Let the user decide whether Viking comes back at next login.

    Deliberately separate from the power toggle: 'running now' and 'will run at
    login' are different questions, and both are worth seeing — a memory service
    that answers today and is gone after a reboot is the worse failure, because
    it only shows up when the machine has already moved.
    Returns (ok, error)."""
    if openviking_mode() == 'manager':
        # There is nothing to enable here: the Manager is what starts Viking, so
        # Viking comes back exactly when the Manager does. Pointing the user at the
        # Manager's own start-at-login is the honest answer; writing a unit that
        # never runs (or silently flipping the Manager's task) would be either a
        # lie or someone else's setting changed behind their back.
        return None, ('the Manager runs OpenViking, so it starts whenever the '
                      'Manager does -- to have it answer even when the Manager is '
                      'closed, switch OpenViking to Run as a service first')
    if not shutil.which('systemctl'):
        return None, 'systemctl is not available'
    verb = 'enable' if enabled else 'disable'
    rc, txt = _run(['systemctl', '--user', verb] + list(OPENVIKING_UNITS), timeout=30)
    if rc != 0:
        return None, (txt or f'systemctl --user {verb} failed').strip()[:300]
    return True, None


def openviking_autostart_state():
    """True/False per unit, or None if the question cannot be asked (no systemd).

    'enabled' is what systemd reports, not what we last set: someone may have
    enabled the service by hand, or a package update may have flipped it, and the
    card should say what is true rather than what we remember doing."""
    if not shutil.which('systemctl'):
        return None
    states = {}
    for unit in OPENVIKING_UNITS:
        rc, txt = _run(['systemctl', '--user', 'is-enabled', unit], timeout=10)
        states[unit] = (txt or '').strip() == 'enabled'
    return states


# ---------------------------------------------------------------------------
# Who runs Viking: systemd, or the Manager itself.
#
# Both are legitimate and they answer different needs. A systemd unit answers
# after a reboot with the dashboard closed, which is what a memory service
# wants. A Manager child works on a host with no service manager at all -- a
# Windows box has none that we install -- and follows the dashboard around
# instead of outliving it. What must never happen is both: two servers on :1934
# and two embedders on :8091, with whichever one grabbed the file lock first
# quietly winning over one nobody can see. So the mode is ONE choice with ONE
# owner, and setting it hands ownership over: the side losing it is stopped --
# and un-enabled, so a login cannot bring it back underneath the new owner.
# ---------------------------------------------------------------------------

def _ov_warn(msg, tag='openviking'):
    """Journal line in app.py's WARNING[tag] form. installer.py cannot
    call the app's log_issue (that would be a circular import), and a
    silent failure here is exactly the kind a user finds days later."""
    print(f'WARNING[{tag}]: {msg}', flush=True)


OPENVIKING_STATE_FILE = Path.home() / '.openviking' / 'manager_mode.json'
OPENVIKING_CHILDREN = {}                 # 'embed' | 'server' -> Popen
OPENVIKING_PID_FILE = Path.home() / '.openviking' / 'manager_children.json'
OPENVIKING_RESTARTS = []                 # ts of supervised restarts (capped)
OPENVIKING_ORDER = ('embed', 'server')   # embedder first: the server calls it
KID_RESTART_WINDOW_S = 1800
KID_RESTART_MAX = 5


def openviking_unit_path(unit):
    return Path.home() / '.config' / 'systemd' / 'user' / unit


def openviking_units_installed():
    """True when the installer wrote its systemd units -- where service mode lives."""
    return any(openviking_unit_path(u).exists() for u in OPENVIKING_UNITS)


def _ov_path_arg(p):
    r"""Quote a path for the command strings openviking_cmds() builds.

    Those strings are display AND exec material (children are started from them),
    and a Windows home is routinely C:\Users\Some One, where an unquoted path
    starts a process called 'C:\Users\Some'."""
    s = str(p)
    return f'"{s}"' if ' ' in s else s


def _ov_split(cmd):
    """argv for an openviking_cmds() string, per platform.

    Plain .split() is POSIX thinking, and so is posix-mode shlex: on Windows the
    backslashes and any quoted space both need the non-POSIX lexer, then the
    quotes the lexer kept are dropped the way a shell would."""
    if pc.IS_WINDOWS:
        return [a.strip('"') for a in shlex.split(cmd, posix=False)]
    return shlex.split(cmd)


def openviking_cmds():
    """What to exec to run Viking ourselves, read from the unit files.

    Parsing ExecStart beats keeping a second copy of the command: the Manager
    then runs exactly what systemd would run, including a ExecStart someone
    edited by hand or a newer installer wrote. With no units at all, fall back to
    the same paths the installer would have used -- which on Windows are under
    venv\\Scripts, not venv/bin."""
    cmds = {}
    for name, unit in (('embed', 'openviking-embed.service'),
                       ('server', 'openviking-server.service')):
        try:
            txt = openviking_unit_path(unit).read_text()
        except OSError:
            txt = ''
        m = re.search(r'(?m)^ExecStart=(.+)$', txt)
        if m:
            cmds[name] = m.group(1).strip()
    ov = Path.home() / '.openviking'
    py = Path(pc.venv_python(ov / 'venv'))
    if not cmds.get('embed') and (ov / 'embed_server.py').exists() and py.exists():
        cmds['embed'] = f'{_ov_path_arg(py)} {_ov_path_arg(ov / "embed_server.py")}'
    srv = Path(pc.venv_bin(ov / 'venv', 'openviking-server'))
    if not cmds.get('server') and (ov / 'ov.conf').exists() and srv.exists():
        cmds['server'] = f'{_ov_path_arg(srv)} --config {_ov_path_arg(ov / "ov.conf")}'
    return cmds or None


def openviking_mode():
    """'service' | 'manager' -- the owner the user asked for (default below).

    With nothing recorded, the default follows the host: units on disk (the
    installer's own choice) means service; no units but the package present
    means manager, which is the mode for a machine with no service manager."""
    try:
        mode = json.loads(OPENVIKING_STATE_FILE.read_text()).get('mode')
    except Exception:
        mode = None
    if mode in ('service', 'manager'):
        return mode
    return 'service' if openviking_units_installed() else 'manager'


def _openviking_write_mode(mode):
    try:
        OPENVIKING_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        OPENVIKING_STATE_FILE.write_text(json.dumps(
            {'mode': mode, 'set_at': datetime.now().isoformat(timespec='seconds')}))
        return True, None
    except OSError as e:
        return False, f'could not save the OpenViking mode: {e}'


def openviking_units_active():
    """True if systemd is running any of the units right now (never remembered)."""
    if not shutil.which('systemctl'):
        return False
    rc, txt = _run(['systemctl', '--user', 'is-active'] + list(OPENVIKING_UNITS), timeout=10)
    return 'active' in (txt or '').split()


def _openviking_pidfile_write():
    """Record the children's pids. Without this a Manager restart forgets it ever
    owned them: the processes keep answering on :1934 while the card, reading only
    its own memory, says nobody is running Viking."""
    pids = {name: p.pid for name, p in OPENVIKING_CHILDREN.items() if p.poll() is None}
    try:
        OPENVIKING_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        OPENVIKING_PID_FILE.write_text(json.dumps(pids))
    except OSError:
        pass


def _openviking_pidfile_read():
    try:
        data = json.loads(OPENVIKING_PID_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def openviking_tracked_children():
    """Names we own in manager mode: the ones in memory, plus the pid file's."""
    return sorted(set(OPENVIKING_CHILDREN) | set(_openviking_pidfile_read()))


def openviking_children_alive():
    """Alive check across both: a handle we hold, and a pid adopted after a
    Manager restart (the child survived even though the handle did not)."""
    alive = {name: (p.poll() is None) for name, p in OPENVIKING_CHILDREN.items()}
    for name, pid in _openviking_pidfile_read().items():
        if name not in alive:
            alive[name] = pc.pid_alive(pid)
    return alive


def openviking_owner():
    """Who is actually running it: 'service' | 'manager' | 'both' | 'none'.

    Detected from the live side every time. A unit started by hand, or a child
    left over from a Manager that was killed rather than stopped, both show up
    here -- and 'both' is the answer the card has to say out loud, because that
    is the overlap the mode rule exists to prevent."""
    svc = openviking_units_active()
    kids = any(openviking_children_alive().values())
    if svc and kids:
        return 'both'
    if svc:
        return 'service'
    if kids:
        return 'manager'
    return 'none'


def openviking_children_start(reason='', only=None):
    """Start embedder + server as children of the Manager (manager mode).

    Detached in the platform's sense (CREATE_NEW_PROCESS_GROUP on Windows) so a
    request finishing cannot take them down, but still OURS: they die when the
    Manager exits unless service mode takes over, and that trade is what the
    card states rather than hides. Logs go beside every other service log.
    `only` names one process, for a supervised restart."""
    cmds = openviking_cmds()
    if not cmds:
        return False, ('nothing to run: no OpenViking unit files and no '
                       '~/.openviking venv to start from')
    LOG_DIR.mkdir(exist_ok=True)
    notes, failed = [], []
    order = [n for n in OPENVIKING_ORDER if n in cmds and (only is None or n == only)]
    for name in order:
        if OPENVIKING_CHILDREN.get(name) and OPENVIKING_CHILDREN[name].poll() is None:
            notes.append(f'{name} already running')
            continue
        logf = LOG_DIR / f'openviking-{name}-child.log'
        try:
            with open(logf, 'ab') as lf:
                proc = subprocess.Popen(_ov_split(cmds[name]), stdout=lf,
                                        stderr=subprocess.STDOUT,
                                        env=dict(os.environ, PYTHONUNBUFFERED='1'),
                                        cwd=str(Path.home() / '.openviking'),
                                        **pc.detached_kwargs())
            OPENVIKING_CHILDREN[name] = proc
            notes.append(f'{name} started (pid {proc.pid})')
        except Exception as e:
            failed.append(f'{name}: {e}')
    if failed and not any(n.endswith(')') for n in notes):
        return False, '; '.join(failed)[:300]
    if failed:
        _ov_warn('partial manager-mode start: ' + '; '.join(failed))
    _openviking_pidfile_write()
    # The embedder needs a moment before the server's first call to it.
    if 'server' in order and reason != 'restart':
        for _ in range(30):
            try:
                with urllib.request.urlopen('http://127.0.0.1:8091/health', timeout=2) as r:
                    if json.loads(r.read()).get('ready'):
                        break
            except Exception:
                pass
            time.sleep(1)
    return True, None


def openviking_children_stop():
    """Stop the Manager's children (and forget them, so owner detection is honest).

    The pid file is stopped too: a Manager that restarted owns the children its
    previous self started, whether or not it still holds their handles."""
    stopped, failed = [], []
    adopted = _openviking_pidfile_read()
    for name in reversed(OPENVIKING_ORDER):
        pid = adopted.get(name)
        if not pid or name in OPENVIKING_CHILDREN or not pc.pid_alive(pid):
            continue
        try:
            pc.kill_tree(pid)
            if pc.pid_alive(pid):
                failed.append(name + ': pid ' + str(pid) + ' survived the stop')
            else:
                stopped.append(name + ' (adopted)')
        except Exception as e:
            failed.append(name + ': could not stop pid ' + str(pid) + ': ' + str(e))
    for name in reversed(OPENVIKING_ORDER):
        proc = OPENVIKING_CHILDREN.pop(name, None)
        if not proc or proc.poll() is not None:
            continue
        try:
            proc.terminate()
            for _ in range(20):
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
            if proc.poll() is None:
                proc.kill()
            stopped.append(name)
        except Exception as e:
            failed.append(f'{name}: {e}')
    _openviking_pidfile_write()
    if not any(p.poll() is None for p in OPENVIKING_CHILDREN.values()):
        try:
            OPENVIKING_PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return (not failed), ('; '.join(failed)[:300] if failed else None), stopped


def openviking_set_mode(mode):
    """Hand ownership to systemd or to the Manager. Never both, in either direction.

    Losing side first: stop AND un-enable the units when the Manager takes over
    (otherwise the next login starts a second server under systemd), stop the
    children when systemd takes over (otherwise a leftover child holds :1934
    while systemd believes it owns it)."""
    if mode not in ('service', 'manager'):
        return False, 'mode must be "service" or "manager"', []
    notes = []
    if mode == 'manager':
        if shutil.which('systemctl') and openviking_units_installed():
            rc, txt = _run(['systemctl', '--user', 'disable', '--now'] + list(OPENVIKING_UNITS),
                           timeout=60)
            if rc != 0:
                return False, ('could not hand the units over: ' +
                               (txt or 'systemctl failed').strip()[:260]), []
            notes.append('systemd units stopped and un-enabled')
        ok, err, stopped = openviking_children_stop()
        if stopped:
            notes.append('stopped leftover Manager children: ' + ', '.join(stopped))
        ok, err = openviking_children_start(reason='set-mode')
        if not ok:
            return False, err, notes
        notes.append('running as children of the Manager')
    else:
        if not openviking_units_installed():
            return False, ('no OpenViking systemd units on this host -- install '
                           'OpenViking first'), []
        ok, err, stopped = openviking_children_stop()
        if stopped:
            notes.append('stopped Manager children: ' + ', '.join(stopped))
        rc, txt = _run(['systemctl', '--user', 'enable', '--now'] + list(OPENVIKING_UNITS),
                       timeout=120)
        if rc != 0:
            return False, ('systemctl --user enable --now failed: ' +
                           (txt or '').strip()[:260]), notes
        notes.append('systemd units enabled and started')
    ok, err = _openviking_write_mode(mode)
    if not ok:
        return False, err, notes
    return True, None, notes


def openviking_supervise():
    """Keep the Manager's children up while manager mode is asked for.

    systemd's units carry Restart=always, so in service mode supervision is
    already handled and this does nothing. Here the Manager is the supervisor, so
    it owes the same behaviour -- with the same cap the crash watchdog uses, so a
    server that cannot bind its port gets five tries and then a bell instead of a
    spin loop."""
    notes = []
    if openviking_mode() != 'manager':
        return notes
    if openviking_units_active():
        # Someone gave the units to systemd underneath us. Two owners is the
        # failure this whole module exists to prevent, so stand down rather
        # than fight it: systemd wins, and the card says who owns it now.
        if OPENVIKING_CHILDREN:
            openviking_children_stop()
            msg = ('the systemd units are active, so the Manager released its own '
                   'OpenViking children (one owner rule)')
            _ov_warn(msg)
            return [msg]
        return []
    alive = openviking_children_alive()
    now = time.time()
    # Cap against a window, not a total: five tries per half hour, then the
    # Manager stops trying and the card carries the answer. Clearing the list
    # every tick would make 'capped' a lie.
    OPENVIKING_RESTARTS[:] = [ts for ts in OPENVIKING_RESTARTS
                            if now - ts < KID_RESTART_WINDOW_S]
    tracked = set(openviking_tracked_children())
    for name in OPENVIKING_ORDER:
        if name in tracked and not alive.get(name):
            if len(OPENVIKING_RESTARTS) >= KID_RESTART_MAX:
                continue
            OPENVIKING_RESTARTS.append(now)
            openviking_children_start(reason='restart', only=name)
            msg = (f'OpenViking {name} died; restarted by the Manager '
                   f'({len(OPENVIKING_RESTARTS)}/{KID_RESTART_MAX} in this window)')
            _ov_warn(msg)
            notes.append(msg)
    return notes


def hermes_root():
    """Hermes home ROOT — where config.yaml, active_profile and profiles/ live.

    POSIX is ~/.hermes. Windows is NOT: a real install (verified against a
    1.0.7 install.ps1 box) keeps the home at %LOCALAPPDATA%\\hermes, and
    ~/.hermes never exists there. HERMES_HOME env always wins. This is the
    single seam every hermes-profile site resolves through — patch this (or
    the env var) in tests, never Path.home globally.
    """
    env = os.environ.get('HERMES_HOME')
    if env:
        return Path(env)
    if pc.IS_WINDOWS:
        lad = os.environ.get('LOCALAPPDATA')
        if lad:
            cand = Path(lad) / 'hermes'
            if (cand / 'config.yaml').exists():
                return cand
    return Path.home() / '.hermes'


def hermes_extra_path():
    """PATH addition that makes the hermes CLI reachable (POSIX: the source-
    checkout bin; Windows: the install home's bin under %LOCALAPPDATA%)."""
    if pc.IS_WINDOWS:
        return str(hermes_root() / 'bin')
    return os.path.expanduser('~/.hermes/hermes-agent/.hermes/bin')


def _path_safe(value):
    """Push a validated name through Werkzeug's filename sanitizer.

    The rejection in the callers is the security check (an allow-listed class);
    this exists so the barrier is visible to CodeQL's path-injection query,
    which does not treat a ``re.fullmatch`` + ``Match.group`` check as one and
    would otherwise keep reporting paths that cannot escape their root.
    ``secure_filename`` is the framework's own sanitizer and a no-op on every
    name this app uses (letters, digits, ``.``, ``-``, ``_``), so nothing real
    is renamed — and it cannot widen what the allow-list let through.
    """
    from werkzeug.utils import secure_filename
    return secure_filename(value)


def _hermes_profile_home(profile=''):
    """Resolve a Hermes profile id to (home_dir, resolved_name).

    '' -> sticky default (active_profile at the home root), else 'default'.
    'default' lives at the home root; other profiles at <root>/profiles/<name>.

    The id arrives off route bodies, and everything downstream of this seam is
    a real file operation on it (config.yaml, .env, plugins/), so it is
    allow-listed HERE rather than at the dozen callers: the class excludes '/'
    and must start alphanumeric, so a profile can never be '..' or 'a/../../x'
    and the returned home is always inside <root>/profiles (CodeQL #305-#318).
    """
    p = (profile or '').strip().strip('"').strip("'")
    if p and p != 'default':
        # Reject first (the class is the security check), then hand the value
        # through Werkzeug's own path sanitizer: CodeQL's path-injection query
        # does not treat a fullmatch/Match.group allow-list as a barrier, so the
        # 27 alerts in this family would otherwise stay open on a guard that is
        # already load-bearing. secure_filename is a no-op on every real profile
        # id here (letters, digits, '.', '-', '_'), and cannot mangle anything
        # the rejection above let through.
        p = _path_safe(_sec.safe_token(p, 'profile'))
    root = hermes_root()
    if not p:
        active = root / 'active_profile'
        try:
            p = active.read_text(encoding='utf-8').strip()
        except OSError:
            p = ''
    if not p or p == 'default':
        return root, (p or 'default')
    # Containment on top of the class. The b19ed80 re-scan showed the Werkzeug
    # sanitizer alone was not enough here: the installer family (#305-#317)
    # stayed open while the app.py seam, which resolves and checks the parent,
    # went quiet. This is also the check that actually proves what the docstring
    # claims — the home is directly under <root>/profiles, whatever the id was.
    proot = (root / 'profiles').resolve()
    home = (proot / p).resolve()
    if home.parent != proot:
        raise ValueError(f'Unknown Hermes profile: {profile}')
    return home, p


def _hermes_bin():
    """Locate the hermes CLI (manager jobs run with a minimal PATH).

    The fallback candidates are the POSIX install layouts. Windows: Hermes
    installs its CLI at %LOCALAPPDATA%\\hermes\\bin\\hermes.exe (confirmed
    against a real 1.0.7 install.ps1 box — the old comment claimed we had
    never seen a Windows install, so the list was left unexpanded)."""
    b = shutil.which('hermes')
    if b:
        return b
    for cand in ('.local/bin/hermes', '.hermes/bin/hermes',
                 '.hermes/hermes-agent/.hermes/bin/hermes'):
        p = Path.home() / cand
        if p.exists() and os.access(p, os.X_OK):
            return str(p)
    if pc.IS_WINDOWS:
        lad = os.environ.get('LOCALAPPDATA')
        if lad:
            for name in ('hermes.exe', 'hermes'):
                p = Path(lad) / 'hermes' / 'bin' / name
                if p.exists():
                    return str(p)
    return None


def _detect_vcc_home(home):
    """VCC state for one profile home dir (filesystem-only, no CLI spawn).

    Plugin dir under <home>/plugins (version from its plugin.yaml), engine
    from context.engine in config.yaml (absent -> 'compressor', the stock
    engine).
    """
    out = {'installed': False, 'version': None, 'engine': None}
    plugins = home / 'plugins'
    if plugins.is_dir():
        for d in sorted(plugins.iterdir()):
            if d.is_dir() and 'vcc' in d.name.lower():
                manifest = d / 'plugin.yaml'
                if manifest.exists():
                    out['installed'] = True
                    try:
                        m = yaml.safe_load(manifest.read_text(encoding='utf-8')) or {}
                        out['version'] = str(m.get('version') or '') or None
                    except Exception:
                        pass
                break
    cfg = home / 'config.yaml'
    if cfg.exists():
        try:
            data = yaml.safe_load(cfg.read_text(encoding='utf-8')) or {}
            ctx = data.get('context')
            if isinstance(ctx, dict):
                out['engine'] = ctx.get('engine') or 'compressor'
        except Exception:
            pass
    return out


# --- SearXNG (self-hosted metasearch for agents) ----------------------------
# A Manager-managed Docker container: 'installed' = the container exists,
# 'running' = docker says Up AND the JSON search API answers. It deliberately
# lives under the Docker daemon (restart=unless-stopped), NOT as a Manager
# child: closing the dashboard/AppImage or stop --all never touches it —
# only the card's Start/Stop toggle (or uninstall) does.
SEARXNG_CONTAINER = 'llm-manager-searxng'
SEARXNG_DIR = Path.home() / '.llm-manager' / 'searxng'
SEARXNG_PORT = 8899  # the port convention Local Research Agents expects


def detect_searxng():
    out = {'installed': False, 'running': False, 'api_ok': False,
           'docker': bool(shutil.which('docker')),
           'port': SEARXNG_PORT, 'container': SEARXNG_CONTAINER,
           'dir': str(SEARXNG_DIR)}
    if not out['docker']:
        return out
    rc, txt = _run(['docker', 'ps', '-a', '--filter', f'name=^/{SEARXNG_CONTAINER}$',
                    '--format', '{{.Status}}'], timeout=10)
    if rc != 0 or not txt.strip():
        return out
    out['installed'] = True
    out['running'] = txt.strip().split(maxsplit=1)[0] == 'Up'
    if out['running']:
        _, txt2 = _run(['curl', '-s', '-m', '4',
                        f'http://127.0.0.1:{SEARXNG_PORT}/search?q=test&format=json'],
                       timeout=8)
        out['api_ok'] = '"results"' in txt2
    return out


def searxng_toggle(action):
    """Card power toggle: docker start/stop the container. Returns (ok, error)."""
    if action not in ('start', 'stop'):
        return None, 'action must be start or stop'
    docker = shutil.which('docker')
    if not docker:
        return None, 'Docker is not available'
    rc, txt = _run([docker, action, SEARXNG_CONTAINER], timeout=30)
    if rc != 0:
        return None, (txt or f'docker {action} failed').strip()[:300]
    return True, None


def searxng_engines():
    """Engine catalog for the card: the image's default engine list (cached on
    the host at first read, so the panel also works while stopped) merged with
    the host settings.yml overrides. Returns ({'engines': [...]}, error)."""
    cache = SEARXNG_DIR / 'engines_cache.json'
    defaults = None
    docker = shutil.which('docker')
    if docker:
        # The image ships the searx package at /usr/local/searxng; the default
        # exec python can't import it, so read the bundled settings.yml by path.
        rc, txt = _run([docker, 'exec', SEARXNG_CONTAINER, 'cat',
                        '/usr/local/searxng/searx/settings.yml'], timeout=40)
        if rc == 0:
            try:
                data = yaml.safe_load(txt) or {}
                defs = [e for e in (data.get('engines') or [])
                        if isinstance(e, dict) and e.get('name')]
                if defs:
                    defaults = defs
                    try:
                        cache.write_text(json.dumps(defs), encoding='utf-8')
                    except OSError:
                        pass
            except yaml.YAMLError:
                pass
    if defaults is None and cache.exists():
        try:
            defaults = json.loads(cache.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            defaults = None
    if not defaults:
        return None, 'could not read the engine list (start SearXNG once to load it)'
    overrides = {}
    sp = SEARXNG_DIR / 'settings.yml'
    if sp.exists():
        try:
            hdata = yaml.safe_load(sp.read_text(encoding='utf-8')) or {}
            for e in (hdata.get('engines') or []):
                if isinstance(e, dict) and e.get('name'):
                    overrides[str(e['name'])] = bool(e.get('disabled'))
        except (OSError, yaml.YAMLError):
            pass
    engines = []
    seen = set()
    for e in defaults:
        name = str(e['name'])
        if name in seen:
            continue
        seen.add(name)
        engines.append({'name': name,
                        'disabled': overrides.get(name, bool(e.get('disabled'))),
                        'categories': [str(c) for c in (e.get('categories') or [])][:5],
                        'overridden': name in overrides})
    return {'engines': engines}, None


def _searxng_fix_dir_perms():
    """The SearXNG entrypoint chowns /etc/searxng (the host settings dir) to
    the image user (uid 977) on every container start, so the manager user
    can't rewrite settings.yml. Restore host ownership — via docker exec as
    root when running, a throwaway container when stopped. Returns bool."""
    docker = shutil.which('docker')
    if not docker:
        return False
    uid, gid = pc.uid_gid()
    if uid is None:
        # No host uid to hand a container, and this whole path (a SearXNG
        # container re-owning a host dir) is POSIX-only. It is reached from an
        # except-OSError arm, where os.getuid() would have raised
        # AttributeError straight past that handler and turned a clear "could
        # not write settings.yml (permissions)" into a 500.
        return False
    rc, out = _run([docker, 'ps', '--filter', f'name=^/{SEARXNG_CONTAINER}$',
                    '--format', '{{.Names}}'], timeout=15)
    if rc == 0 and out.strip():
        rc2, _ = _run([docker, 'exec', '-u', '0', SEARXNG_CONTAINER, 'chown',
                       '-R', f'{uid}:{gid}', '/etc/searxng'], timeout=20)
        return rc2 == 0
    rc3, out3 = _run([docker, 'ps', '-a',
                      '--filter', f'name=^/{SEARXNG_CONTAINER}$',
                      '--format', '{{.Names}}'], timeout=15)
    if rc3 == 0 and out3.strip():
        rc4, _ = _run([docker, 'run', '--rm', '--entrypoint', 'sh',
                       '-v', f'{SEARXNG_DIR}:/fix', 'searxng/searxng:latest',
                       '-c', f'chown -R {uid}:{gid} /fix'], timeout=60)
        return rc4 == 0
    return False


def searxng_set_engines(updates):
    """Apply [{name, disabled}, ...] to the host settings.yml and restart the
    container only if it was running (a stopped SearXNG stays stopped).
    Returns ({'updated': n, 'restarted': bool}, error)."""
    if not isinstance(updates, list) or not updates:
        return None, 'updates must be a non-empty list'
    sp = SEARXNG_DIR / 'settings.yml'
    if not sp.exists():
        return None, 'SearXNG settings not found — install SearXNG first'
    try:
        data = yaml.safe_load(sp.read_text(encoding='utf-8')) or {}
    except (OSError, yaml.YAMLError) as exc:
        return None, f'settings.yml unreadable: {exc}'
    engines: list = [e for e in (data.get('engines') or []) if isinstance(e, dict)]
    by_name: dict = {str(e.get('name')): e for e in engines if e.get('name')}
    n = 0
    for u in updates[:300]:
        if not isinstance(u, dict):
            continue
        name = str(u.get('name') or '').strip()
        if not name:
            continue
        e = by_name.get(name)
        if e is None:
            e = {'name': name}
            engines.append(e)
            by_name[name] = e
        e['disabled'] = bool(u.get('disabled'))
        n += 1
    if not n:
        return None, 'no valid engine names in updates'
    data['engines'] = engines
    try:
        sp.write_text(yaml.safe_dump(data, sort_keys=False), encoding='utf-8')
    except OSError:
        # Container re-owns the dir at start (uid 977) — take it back and retry.
        if not _searxng_fix_dir_perms():
            return None, 'could not write settings.yml (permissions)'
        try:
            sp.write_text(yaml.safe_dump(data, sort_keys=False), encoding='utf-8')
        except OSError as exc:
            return None, f'could not write settings.yml: {exc}'
    restarted = False
    docker = shutil.which('docker')
    if docker:
        rc, out = _run([docker, 'ps', '--filter', f'name=^/{SEARXNG_CONTAINER}$',
                        '--format', '{{.Names}}'], timeout=15)
        if rc == 0 and out.strip():  # only restart if it was actually running
            rc2, _ = _run([docker, 'restart', SEARXNG_CONTAINER], timeout=90)
            restarted = rc2 == 0
    return {'updated': n, 'restarted': restarted}, None


def detect_vcc(profile=''):
    """Hermes-VCC (instant context compaction) state for one profile."""
    home, name = _hermes_profile_home(profile)
    out = _detect_vcc_home(home)
    out['profile'] = name
    out['hermes'] = _hermes_bin() is not None
    out['detail'] = '' if out['installed'] else f'plugin not found in {home / "plugins"}'
    return out


def detect_openviking_profiles():
    """Every Hermes profile with its OpenViking wiring state — for the
    installer dropdown (✓ = plugin + memory provider both set). Cheap:
    file/config checks only, no CLI. Same profile enumeration as
    detect_vcc_profiles."""
    root = hermes_root()
    try:
        sticky = (root / 'active_profile').read_text(encoding='utf-8').strip()
    except OSError:
        sticky = ''
    out = []
    candidates = []
    if (root / 'config.yaml').exists():
        candidates.append(('default', root))
    pdir = root / 'profiles'
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if d.is_dir() and not d.name.startswith('.'):
                candidates.append((d.name, d))
    for name, home in candidates:
        out.append({
            'id': name,
            'plugin': (home / 'plugins' / 'openviking' / '__init__.py').exists(),
            'configured': _hermes_memory_provider(name) == 'openviking',
            'is_default': (name == (sticky or 'default')),
        })
    return out


def detect_vcc_profiles():
    """Every Hermes profile with its VCC state — for the installer
    dropdown. 'default' lives at ~/.hermes (root); the rest under
    ~/.hermes/profiles/<name>. is_default marks the sticky default
    (~/.hermes/active_profile, else 'default')."""
    root = hermes_root()
    try:
        sticky = (root / 'active_profile').read_text(encoding='utf-8').strip()
    except OSError:
        sticky = ''
    out = []
    candidates = []
    if (root / 'config.yaml').exists():
        candidates.append(('default', root))
    pdir = root / 'profiles'
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if d.is_dir() and not d.name.startswith('.'):
                candidates.append((d.name, d))
    for name, home in candidates:
        state = _detect_vcc_home(home)
        state['id'] = name
        state['is_default'] = (name == (sticky or 'default'))
        out.append(state)
    return out


def _profile_size_bytes(d):
    """Recursive byte size of a directory tree (lstat: no symlink follow)."""
    total = 0
    for root, _dirs, files in os.walk(d):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _profile_session_count(d):
    """Session count from a profile's state.db (0 if absent/unreadable)."""
    import sqlite3
    db = d / 'state.db'
    if not db.exists():
        return 0
    try:
        conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
        try:
            n = conn.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
        finally:
            conn.close()
        return int(n or 0)
    except Exception:
        return 0


def detect_orphan_profiles(live_names):
    """Every Hermes profile under ~/.hermes/profiles with size, session
    count, and whether a live manager service card maps to it
    (live_names from _hermes_profile_for_service). A profile with no
    matching card is an orphan — e.g. left behind when a card was removed
    before the manager learned to clean up, or from a pre-reinstall
    install whose service list a fresh install wiped."""
    pdir = hermes_root() / 'profiles'
    out = []
    # 'default' is the root profile (the home itself, not under profiles/) —
    # `hermes profile list` counts it, so the card must too or the total
    # reads one short. It is the vLLM :8000 service's chat profile and can
    # never be an orphan or deleted from the card. Root-home size is NOT
    # scanned: ~/.hermes holds caches/backups, so a size there would be
    # misleading and slow; session count still reads fine.
    root = hermes_root()
    if (root / 'config.yaml').exists():
        out.append({
            'id': 'default',
            'live': True,
            'is_default': True,
            'size': None,
            'sessions': _profile_session_count(root),
        })
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if d.is_dir() and not d.name.startswith('.'):
                out.append({
                    'id': d.name,
                    'live': d.name in live_names,
                    'size': _profile_size_bytes(d),
                    'sessions': _profile_session_count(d),
                })
    return out


def set_vcc_engine(engine, profile=''):
    """Set context.engine (vcc | compressor) on a profile. Synchronous —
    a single fast CLI call. HERMES_HOME is pinned to the profile so the
    command can never land in the wrong profile. Returns (engine, error)."""
    if engine not in ('vcc', 'compressor'):
        return None, f'unknown engine: {engine!r} (vcc | compressor)'
    home, _ = _hermes_profile_home(profile)
    binp = _hermes_bin()
    if not binp:
        return None, 'hermes CLI not found — install Hermes first'
    if not (home / 'config.yaml').exists():
        return None, f'no Hermes profile config at {home}'
    env = dict(os.environ, HERMES_HOME=str(home))
    rc, txt = _run([binp, 'config', 'set', 'context.engine', engine], timeout=60, env=env)
    if rc != 0:
        return None, (txt or '').strip()[:200] or f'hermes config set failed (rc {rc})'
    return engine, None


def _vcc_plugin_dir(home):
    """The VCC plugin dir inside a profile home, or None."""
    plugins = Path(home) / 'plugins'
    if plugins.is_dir():
        for d in sorted(plugins.iterdir()):
            if d.is_dir() and 'vcc' in d.name.lower():
                return d
    return None


def copy_vcc_plugin(profile=''):
    """Install the VCC plugin into a profile by copying it from another
    profile that already has it — no network, no CLI. The plugin declares
    zero dependencies, so the plugin dir IS the install. Returns (ok, note)."""
    home, _ = _hermes_profile_home(profile)
    if not (home / 'config.yaml').exists():
        return False, f'no Hermes profile config at {home}'
    if _vcc_plugin_dir(home):
        return True, 'already installed'
    root = hermes_root()
    cands = []
    if (root / 'config.yaml').exists():
        cands.append(root)
    pdir = root / 'profiles'
    if pdir.is_dir():
        cands += [d for d in sorted(pdir.iterdir())
                  if d.is_dir() and not d.name.startswith('.')]
    donor = None
    for d in cands:
        if d == home:
            continue
        sd = _vcc_plugin_dir(d)
        if sd:
            donor = sd
            break
    if not donor:
        return False, ('no profile has the VCC plugin to copy from — '
                       'install it once from the VCC card')
    import shutil
    try:
        (home / 'plugins').mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(donor), str(home / 'plugins' / donor.name))
    except OSError as e:
        return False, f'copy failed: {e}'
    return True, 'plugin copied from an installed profile'


def _append_env_private(path, lines):
    """Append KEY=VALUE lines to a profile .env without ever making it readable.

    The OpenViking wiring writes OPENVIKING_API_KEY here. `open(path, 'a')`
    creates a missing file at the umask mode (0644 on a normal box), so the key
    sat world-readable from the moment it was saved — the mode has to be part of
    the create (CodeQL #334, and the same reason app.py has _write_private).
    Windows: the mode bit maps to the read-only flag and is decorative here; the
    protection is the per-user ACL, so this stays best-effort.
    """
    p = str(path)
    if os.path.exists(p) and (os.stat(p).st_mode & 0o077):
        os.chmod(p, 0o600)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, 'a', encoding='utf-8') as fh:
        # An existing file that does not end in a newline would otherwise glue
        # the first new KEY=VALUE onto its last line.
        try:
            if os.path.getsize(p) > 0:
                with open(p, 'rb') as raw:
                    raw.seek(-1, os.SEEK_END)
                    if raw.read(1) != b'\n':
                        fh.write('\n')
        except OSError:
            pass
        fh.write('\n'.join(lines) + '\n')


def provision_openviking(profile=''):
    """Wire OpenViking into a Hermes profile with zero network — the same
    end-state the installer card produces: plugin copied from a profile that
    already has it, memory.provider=openviking (built-in MEMORY.md/USER.md
    memory disabled, files kept), and the OPENVIKING_* vars in the profile's
    .env read from ~/.openviking/ov.conf. Only fills gaps: existing plugin,
    provider choice, and env values are never overwritten. Returns (ok, note).
    Safe to call on every profile open — like _ensure_hermes_profile re-binds
    ports, this re-binds memory wiring if a profile lost it."""
    home, _ = _hermes_profile_home(profile)
    if not (home / 'config.yaml').exists():
        return False, f'no Hermes profile config at {home}'
    ov_conf = Path.home() / '.openviking' / 'ov.conf'
    if not ov_conf.exists():
        return False, 'OpenViking not installed on this host (~/.openviking/ov.conf missing)'
    notes = []
    # 1. plugin: copy from a donor profile — no network, no CLI (the plugin
    #    dir IS the install; deps are the Hermes runtime's own).
    if not (home / 'plugins' / 'openviking' / '__init__.py').exists():
        root = hermes_root()
        cands = [root] if (root / 'config.yaml').exists() else []
        pdir = root / 'profiles'
        if pdir.is_dir():
            cands += [d for d in sorted(pdir.iterdir())
                      if d.is_dir() and not d.name.startswith('.')]
        donor = None
        for d in cands:
            if d == home:
                continue
            if (d / 'plugins' / 'openviking' / '__init__.py').exists():
                donor = d / 'plugins' / 'openviking'
                break
        if donor is None:
            return False, ('no profile has the openviking plugin to copy from — '
                           'install it once from the OpenViking card')
        try:
            (home / 'plugins').mkdir(parents=True, exist_ok=True)
            shutil.copytree(str(donor), str(home / 'plugins' / 'openviking'))
            notes.append('plugin copied')
        except OSError as e:
            return False, f'plugin copy failed: {e}'
    # 2. memory provider (HERMES_HOME pinned so the CLI can't land in the
    #    wrong profile). Only set when absent/different: a profile that
    #    deliberately chose another provider is left alone.
    binp = _hermes_bin()
    if not binp:
        return False, 'hermes CLI not found — install Hermes first'
    env = dict(os.environ, HERMES_HOME=str(home))
    if _hermes_memory_provider(profile) != 'openviking':
        rc, txt = _run([binp, 'config', 'set', 'memory.provider', 'openviking'],
                       timeout=60, env=env)
        if rc != 0:
            return False, (txt or '').strip()[:200] or f'hermes config set failed (rc {rc})'
        notes.append('memory.provider=openviking')
    _run([binp, 'config', 'set', 'memory.memory_enabled', 'false'], timeout=60, env=env)
    _run([binp, 'config', 'set', 'memory.user_profile_enabled', 'false'], timeout=60, env=env)
    # 3. env vars -> the profile's .env (append only; never overwrite existing).
    port, key = 1934, ''
    try:
        conf = json.loads(ov_conf.read_text())
        port = int(conf['server'].get('port', 1934))
        key = str(conf['server'].get('root_api_key', ''))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    user = os.environ.get('USER') or os.environ.get('USERNAME') or ''
    pairs = [('OPENVIKING_ENDPOINT', f'http://127.0.0.1:{port}')]
    if key:
        pairs.append(('OPENVIKING_API_KEY', key))
    if user:
        pairs += [('OPENVIKING_ACCOUNT', user), ('OPENVIKING_USER', user)]
    envf = home / '.env'
    try:
        existing = envf.read_text() if envf.exists() else ''
        missing = [f'{k}={v}' for k, v in pairs if f'{k}=' not in existing]
        if missing:
            # OPENVIKING_API_KEY lands in this file, so the mode has to exist
            # before the key does (CodeQL #334) — see _append_env_private.
            _append_env_private(envf, missing)
            notes.append(f"{len(missing)} env var(s) added")
    except OSError as e:
        return False, f'.env write failed: {e}'
    return True, '; '.join(notes) or 'already wired'


def _job_worker(job_id, log_file, cmd, cwd=None):

    """Run the install command, streaming its output to the job log file."""
    try:
        with open(log_file, 'a') as lf:
            lf.write(f'=== install started {datetime.now():%Y-%m-%d %H:%M:%S} ===\n')
            lf.write('$ ' + ' '.join(cmd) + '\n\n')
            lf.flush()
            if pc.IS_WINDOWS and cmd and cmd[0] == 'bash':
                # Linux-only .sh job reached on Windows: `bash` here is WSL's
                # launcher, which fails with a cryptic execvpe error (or runs
                # in a distro that cannot see this machine's files).
                lf.write(_windows_unsupported(Path(cmd[1]).stem if len(cmd) > 1 else 'this job') + '\n')
                rc = 1
            else:
                # pc.detached_kwargs(), not start_new_session: that keyword is
                # accepted and IGNORED by CPython on Windows, so every install
                # job popped a console window on a desktop. It gives the group
                # separation on POSIX and a hidden console there.
                proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                        cwd=cwd, **pc.detached_kwargs())
                with JOBS_LOCK:
                    job = JOBS.get(job_id)
                    if job:
                        job['proc_pid'] = proc.pid
                proc.wait()
                rc = proc.returncode
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job:
                if job.get('cancel_requested'):
                    job['status'] = 'cancelled'
                else:
                    job['status'] = 'done' if rc == 0 else 'failed'
                job['exit_code'] = rc
                job['finished_at'] = datetime.now().isoformat()
                job.pop('proc_pid', None)
    except Exception as e:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job:
                job['status'] = 'failed'
                job['exit_code'] = -1
                job['finished_at'] = datetime.now().isoformat()
                job['detail'] = str(e)


def cancel_job(job_id):
    """Cancel a running install/download job: SIGTERM, then SIGKILL anything
    still alive. On POSIX that is one signal to the job's whole process group
    (jobs start detached via pc.detached_kwargs, so pgid == pid and the kill
    reaches the script AND its download children); on Windows there are no
    process groups, so the child tree is walked instead."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return f'unknown job: {job_id}'
        if job.get('status') != 'running':
            return 'job is not running'
        pid = job.get('proc_pid')
        log_file = job.get('log_file')
        job['cancel_requested'] = True
    if not pid:
        return 'job process has not started yet'
    if pc.IS_WINDOWS:
        # No process groups: kill the job's process tree (PowerShell + winget/downloads).
        import psutil
        try:
            root = psutil.Process(pid)
            procs = root.children(recursive=True) + [root]
        except psutil.NoSuchProcess:
            return 'job process already exited'
        for p in procs:
            try:
                p.kill()
            except psutil.Error:
                pass
        try:
            with open(log_file, 'a') as lf:
                lf.write(f'\n=== cancelled by user {datetime.now():%Y-%m-%d %H:%M:%S} ===\n')
        except OSError:
            pass
        return None
    # No os.getpgid/killpg here: neither exists on Windows, and the escalation
    # needs the guarded signal. pc.kill_tree covers both shapes and says False
    # when the process is already gone.
    if not pc.kill_tree(pid, grace=5.0):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.pop('cancel_requested', None)
        return 'job process already exited'
    try:
        with open(log_file, 'a') as lf:
            lf.write(f'\n=== cancelled by user {datetime.now():%Y-%m-%d %H:%M:%S} ===\n')
    except OSError:
        pass
    return None


def cancel_running_for_kind(kind):
    """Cancel the running job(s) of an installer kind — including sub-kind
    jobs the card also shows (kind 'llamacpp' also matches 'llamacpp-model').
    Returns error or None."""
    with JOBS_LOCK:
        running = [jid for jid, j in JOBS.items()
                   if j.get('status') == 'running'
                   and (j.get('kind') == kind or str(j.get('kind', '')).startswith(kind + '-'))]
    if not running:
        return f'no running {kind} job to cancel'
    err = None
    for jid in running:
        err = cancel_job(jid)
    return err


def _build_install_cmd(kind, params):
    """Build the install/update command for a kind. Returns a cmd list, or None if unknown.

    The install scripts are idempotent and vendor-aware, so the SAME command is
    used for a fresh install and an in-place update:
      vLLM     re-installs the latest vendor-correct wheels (ROCm from AMD's
               indexes, CUDA from the NVIDIA wheel index) + vLLM.
      Hermes   runs `hermes update` (or a fresh install) + enables the webapp.
      ComfyUI  does `git pull` on the checkout + refreshes the venv deps.
      LM Studio re-runs its installer (app, OpenViking MCP bridge, developer
               mode + metrics collector) / installs the app.
      OpenViking re-pips the packages (upgrade) + ensures the services.
    """
    if pc.IS_WINDOWS:
        return _windows_job_cmd(kind, params, 'install')
    if kind == 'vllm':
        venv = os.path.expanduser(params.get('venv') or '~/vllm-venv')
        channel = params.get('channel') or 'nightly'
        paiton = 'true' if params.get('paiton') else 'false'
        qwentools = 'true' if params.get('qwentools') else 'false'
        return ['bash', str(SCRIPTS_DIR / 'install_vllm.sh'), venv, channel, paiton, qwentools]
    elif kind == 'hermes':
        return ['bash', str(SCRIPTS_DIR / 'install_hermes.sh')]
    elif kind == 'hermes-desktop':
        # Electron app from the Hermes install tree; --build-only so the job
        # ENDS (plain `hermes desktop` stays attached while the app runs).
        hb = _hermes_bin()
        if not hb:
            return None
        return [hb, 'desktop', '--build-only']
    elif kind == 'comfyui':
        dir = os.path.expanduser(params.get('dir') or '~/ComfyUI-plain')
        return ['bash', str(SCRIPTS_DIR / 'install_comfyui.sh'), dir]
    elif kind == 'lmstudio':
        return ['bash', str(SCRIPTS_DIR / 'install_lmstudio.sh')]
    elif kind == 'guidellm':
        venv = os.path.expanduser(params.get('venv') or '~/guidellm-venv')
        return ['bash', str(SCRIPTS_DIR / 'install_guidellm.sh'), venv]
    elif kind == 'intel':
        # Intelligence-benchmark engine (lm-eval-harness + CPU torch).
        venv = os.path.expanduser(params.get('venv') or '~/.eval-venv')
        return ['bash', str(SCRIPTS_DIR / 'install_intel_venv.sh'), venv]
    elif kind == 'intel_bench' and params.get('suite') == 'livebench':
        # run_livebench.sh <venv> <base_url> <key_file_or_empty> <model> <suite> <out_file>
        # Official LiveBench harness (cloned to ~/.livebench by the Brains &
        # Tools installer) pointed at the service via --api-base.
        return [
            str(SCRIPTS_DIR / 'run_livebench.sh'),
            os.path.expanduser(params.get('venv') or '~/.livebench/.venv'),
            params['base_url'],
            params.get('key_file') or '',
            params['model'],
            params.get('suite') or 'livebench',
            params['out_file'],
        ]
    elif kind == 'intel_bench':
        # run_intel_bench.sh <venv> <base_url> <key_file_or_empty> <model> <suite: brains|tools> <out_file>
        # Same 0600 key-file convention as the GuideLLM benchmark job.
        return [
            str(SCRIPTS_DIR / 'run_intel_bench.sh'),
            os.path.expanduser(params.get('venv') or '~/.eval-venv'),
            params['base_url'],
            params.get('key_file') or '',
            params['model'],
            params.get('suite') or 'brains',
            params['out_file'],
        ]
    elif kind == 'benchmark':
        # run_benchmark.sh <venv> <base_url> <key_file_or_empty> <model> <suite> <out_file> <tokenizer_dir_or_empty>
        # The API key travels in a 0600 file (path in argv, key never in argv —
        # the job log prints the full command line).
        return [
            str(SCRIPTS_DIR / 'run_benchmark.sh'),
            os.path.expanduser(params.get('venv') or '~/guidellm-venv'),
            params['base_url'],
            params.get('key_file') or '',
            params['model'],
            params.get('suite') or 'quick',
            params['out_file'],
            params.get('tokenizer') or '',
        ]
    elif kind == 'openviking':
        profile = (params.get('profile') or '').strip()
        cmd = ['bash', str(SCRIPTS_DIR / 'install_openviking.sh'), profile]
        # $2/$3 are the VLM endpoint and model the server will use. Passing them
        # here keeps the job params meaning the same thing on both platforms --
        # the Windows script takes the same two as -VlmApiBase/-VlmModel.
        if params.get('vlm_api_base'):
            cmd.append(str(params['vlm_api_base']))
            if params.get('vlm_model'):
                cmd.append(str(params['vlm_model']))
            if params.get('vlm_api_key'):
                cmd.append(str(params['vlm_api_key']))
        return cmd
    elif kind == 'strata':
        return ['bash', str(SCRIPTS_DIR / 'install_strata.sh')]
    elif kind == 'qwen':
        venv = os.path.expanduser(params.get('venv') or '~/vllm-venv')
        return ['bash', str(SCRIPTS_DIR / 'install_qwen_tools.sh'), venv]
    elif kind == 'codex':
        return ['bash', str(SCRIPTS_DIR / 'install_codex.sh')]
    elif kind == 'aider':
        venv = os.path.expanduser(params.get('venv') or '~/aider-venv')
        return ['bash', str(SCRIPTS_DIR / 'install_aider.sh'), venv]
    elif kind == 'opencode':
        return ['bash', str(SCRIPTS_DIR / 'install_opencode.sh')]
    elif kind == 'openclaw':
        return ['bash', str(SCRIPTS_DIR / 'install_openclaw.sh')]
    elif kind == 'openhands':
        return ['bash', str(SCRIPTS_DIR / 'install_openhands.sh')]
    elif kind == 'vcc':
        profile = (params.get('profile') or '').strip()
        return ['bash', str(SCRIPTS_DIR / 'install_vcc.sh'), profile]
    elif kind == 'unsloth':  # Training Center backend (Unsloth + Studio)
        d = os.path.expanduser((params.get('dir') or '~/unsloth').strip())
        return ['bash', str(SCRIPTS_DIR / 'install_unsloth.sh'), d]
    elif kind == 'llamafactory':  # Training Center engine #2 (LLaMA-Factory)
        d = os.path.expanduser((params.get('dir') or '~/llama-factory').strip())
        return ['bash', str(SCRIPTS_DIR / 'install_llamafactory.sh'), d]
    elif kind == 'llamacpp':
        d = os.path.expanduser(params.get('dir') or '~/llama.cpp')
        return ['bash', str(SCRIPTS_DIR / 'install_llamacpp.sh'), d]
    elif kind == 'ollama':
        d = os.path.expanduser(params.get('dir') or '~/ollama')
        return ['bash', str(SCRIPTS_DIR / 'install_ollama.sh'), d]
    elif kind == 'searxng':
        return ['bash', str(SCRIPTS_DIR / 'install_searxng.sh')]
    elif kind == 'docker':
        # The engine the container-backed cards (Paiton, SearXNG, radiance) need.
        # Machine-level: the script goes through the distro package manager when
        # it can get root without a prompt, and otherwise prints the exact
        # commands for a terminal and exits 2.
        return ['bash', str(SCRIPTS_DIR / 'install_docker.sh')]
    elif kind in MEDIA_BACKENDS:
        d = os.path.expanduser(params.get('dir') or MEDIA_BACKENDS[kind]['dir'])
        return ['bash', str(SCRIPTS_DIR / f'install_{kind}.sh'), d]
    return None


def _job_kind(kind):
    """Allow-list a job kind before it turns into a script name.

    Route bodies hand this straight to the job entries, and it is used to build
    `SCRIPTS_DIR / f'install_{kind}.sh'` — a value carrying a separator or '..'
    would pick an arbitrary file on disk (CodeQL #338). Shape is checked here;
    what is actually installable stays the registry's business (the callers'
    'unknown kind' path is unchanged).
    """
    return _path_safe(_sec.safe_token((kind or '').strip(), 'kind'))


SHELL_OWNS_JOBS_MSG = 'install/update jobs are owned by the shell (MANAGER_JOBS_OWNER=shell)'


def _shell_owns_jobs():
    """Phase P.3: with MANAGER_JOBS_OWNER=shell the Rust shell runs the install/
    update job engine (its own JOBS ledger, worker and script argv), so this
    process must not start one behind its back -- two ledgers means nobody knows
    what is actually running. The 25 routes are answered wall-side when the flag
    is on, so reaching this function at all means something bypassed the wall.

    Windows keeps its jobs here (the shell's job engine is POSIX-only), and the
    OTHER job families -- model downloads, benchmark runs, update-all, radiance
    pulls -- keep running here on every platform: the shell merges this ledger
    into GET /api/installer/jobs and falls back to it when a cancel names a job
    it never started.
    """
    return (not pc.IS_WINDOWS
            and (os.environ.get('MANAGER_JOBS_OWNER') or '').strip().lower() == 'shell')


def _start_install_like_job(kind, params, operation):
    """Start an install or update job. operation: 'install' | 'update'. Returns (job_id, error)."""
    kind = _job_kind(kind)
    if _shell_owns_jobs():
        return None, SHELL_OWNS_JOBS_MSG
    with JOBS_LOCK:
        active = _ACTIVE.get(kind)
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'{kind} {operation} already running (job {active})'
        ts = int(time.time())
        job_id = f'{operation}-{kind}-{ts}'
        log_file = LOG_DIR / f'{operation}_{kind}_{ts}.log'
        JOBS[job_id] = {
            'kind': kind,
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE[kind] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = _build_install_cmd(kind, params)
    if cmd is None:
        # Roll the placeholder back: a job left 'running' here would block
        # every future install/update of this kind until the backend restarts.
        with JOBS_LOCK:
            JOBS.pop(job_id, None)
            if _ACTIVE.get(kind) == job_id:
                _ACTIVE.pop(kind, None)
        return None, _windows_unsupported(kind) if pc.IS_WINDOWS else f'unknown kind: {kind}'
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def start_job(kind, params):
    """Start an install job. kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'openviking'. Returns (job_id, error)."""
    return _start_install_like_job(kind, params, 'install')


def start_update_job(kind, params):
    """Start an update job — re-runs the idempotent install script in place.
    kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'openviking'. Returns (job_id, error).

    vLLM is the important one: it re-resolves and reinstalls the latest
    vendor-correct PyTorch wheels (ROCm from AMD's whl-next / whl-multi-arch
    indexes, or the CUDA wheel from the NVIDIA index) plus the latest vLLM —
    so an update always lands on a matching torch/vLLM pair.
    """
    return _start_install_like_job(kind, params, 'update')


# ---------------------------------------------------------------------------
# Update All — one click updates every INSTALLED tool, keeping a per-tool
# outcome (updated / up-to-date / done / failed / skipped) for the header
# button. Each step reuses the exact per-card Update path: the idempotent
# install scripts (start_update_job), Strata's release check + image pull,
# Paiton's repo pull.
#
# What used to make it feel slow and forgetful, and what replaces it:
#   * SEQUENTIAL, with 19 detection probes (several of them a cold subprocess
#     `--version`) also run one at a time in FRONT of the updates. Both halves
#     are concurrent now. The venv hazard that made it sequential is handled by
#     LANES instead of by a queue: tools that share an install location, the
#     docker daemon or the dpkg lock keep one lane and can never overlap;
#     everything else runs side by side.
#   * it remembered nothing. The AppImage restarts the backend on every desktop
#     launch, so the card opened blank until a sweep had run in that process.
#     The catalog — every KNOWN tool, installed or not, with its last outcome —
#     is persisted to config/update_all.json (same reason and same shape as
#     cli_versions.json) and a GET re-scans in the background when it is stale,
#     so the list is on screen before anything is clicked.
# ---------------------------------------------------------------------------

# Reentrant on purpose: the save/load/snapshot helpers each take this lock and
# are also called from code that already holds it. A plain Lock would turn that
# into a silent self-deadlock inside a request thread.
UPDATE_ALL_LOCK = threading.RLock()

# How many tools update at once. One GPU, one NVMe: past ~4 the resolvers are
# just waiting on each other's I/O and the logs interleave for nothing.
UPDATE_ALL_MAX_PARALLEL = max(
    1, int(os.environ.get('LLM_MANAGER_UPDATE_ALL_JOBS') or 4))

# Tools whose updates must never overlap, because they touch the same install
# location or the same system lock — read off the install scripts: vllm and
# Qwen Code both pip into ~/vllm-venv, and paiton/radiance/searxng/strata are
# the docker installs, llamacpp the apt one. Anything not listed gets its own
# lane (own directory, own installer).
_UPDATE_ALL_LANES = {
    'vllm': 'venv:vllm', 'qwen': 'venv:vllm',
    'aider': 'venv:aider',
    'openviking': 'venv:openviking',
    'comfyui': 'venv:comfyui',
    'llamafactory': 'venv:llamafactory',
    'unsloth': 'venv:unsloth',
    'intel': 'venv:eval',
    'paiton': 'docker', 'strata': 'docker',
    'searxng': 'docker', 'radiance': 'docker',
    'llamacpp': 'apt',
}

# A catalog older than this makes a GET ask for a fresh scan in the background.
# Detections are local subprocesses, not network calls, so an hour is cheap
# enough to stay invisible and short enough that a tool installed by hand shows
# up the same day.
UPDATE_ALL_SCAN_TTL = 3600.0

# 'running' is a LIST now (several tools move at once); 'current'/'current_name'
# stay as the first of them so anything still reading the old shape works.
UPDATE_ALL = {'status': 'idle', 'started_at': None, 'finished_at': None,
              'current': None, 'current_name': None, 'running': [],
              'cancel': False, 'results': [],
              'tools': [], 'scanned_at': None, 'scanning': False}

_UPDATE_ALL_NAMES = {
    'vllm': 'vLLM', 'paiton': 'Paiton', 'strata': 'Strata',
    'lmstudio': 'LM Studio', 'llamacpp': 'llama.cpp', 'ollama': 'Ollama',
    'hermes': 'Hermes', 'openviking': 'OpenViking', 'comfyui': 'ComfyUI',
    'qwen': 'Qwen Code', 'codex': 'Codex CLI', 'aider': 'Aider',
    'opencode': 'OpenCode', 'openclaw': 'OpenClaw', 'openhands': 'OpenHands',
    'intel': 'Brains & Tools', 'searxng': 'SearXNG', 'unsloth': 'Unsloth Studio',
    'llamafactory': 'LLaMA-Factory',
}


def update_all_installed():
    """Start the Update All sweep: detect what is installed, then update every
    installed tool concurrently. Returns (ok, error) — error is 'already
    running' rather than a second sweep on top of the first."""
    with UPDATE_ALL_LOCK:
        if UPDATE_ALL['status'] == 'running':
            return None, 'update-all is already running'
        UPDATE_ALL['status'] = 'running'
        UPDATE_ALL['results'] = []
        UPDATE_ALL['running'] = []
        UPDATE_ALL['current'] = None
        UPDATE_ALL['current_name'] = None
        UPDATE_ALL['cancel'] = False
        UPDATE_ALL['started_at'] = datetime.now().isoformat()
        UPDATE_ALL['finished_at'] = None
        _update_all_save_locked()
    threading.Thread(target=_update_all_worker, daemon=True).start()
    return True, None


def update_all_scan(background=True):
    """Detect every known tool and persist the catalog WITHOUT updating
    anything. Returns (ok, error). background=True answers immediately and the
    card picks the result up on its next poll."""
    with UPDATE_ALL_LOCK:
        if UPDATE_ALL['scanning']:
            return None, 'a scan is already running'
        UPDATE_ALL['scanning'] = True
    if background:
        threading.Thread(target=_update_all_scan_worker, daemon=True).start()
        return True, None
    _update_all_scan_worker()
    return True, None


def update_all_state_snapshot():
    """Everything the Update All card draws: the sweep state plus the catalog of
    every tool the manager knows about — installed or not — with its last
    outcome. A catalog older than UPDATE_ALL_SCAN_TTL re-scans itself in the
    background, so the card shows the real list the moment it opens instead of
    waiting for the user to start a sweep. The catalog survives backend
    restarts (config/update_all.json), which is what makes the AppImage's
    launch-time backend restart invisible. UPDATE_ALL_LOCK is taken here (it is
    reentrant, so the save/load helpers may be called while holding it)."""
    due = False
    with UPDATE_ALL_LOCK:
        if UPDATE_ALL['status'] != 'running' and not UPDATE_ALL['scanning']:
            stamp = UPDATE_ALL['scanned_at']
            try:
                age = (datetime.now() - datetime.fromisoformat(stamp)).total_seconds() \
                    if stamp else None
            except (TypeError, ValueError):
                age = None
            due = age is None or age > UPDATE_ALL_SCAN_TTL
        state = {k: copy.deepcopy(v) for k, v in UPDATE_ALL.items() if k != 'cancel'}
    if due:
        update_all_scan(background=True)
    return state


def _update_all_file():
    """config/update_all.json, next to config/cli_versions.json. The AppImage
    restarts the backend on every desktop launch, so this file is the only
    thing that lets Update All remember what is installed between launches
    (same reason, same shape as config/cli_versions.json)."""
    return Path(__file__).resolve().parent / 'config' / 'update_all.json'


def _update_all_save_locked():
    """Persist the catalog and the last sweep. Caller holds UPDATE_ALL_LOCK:
    the fields are written as one snapshot, and saving outside the lock could
    commit a mix of two sweeps' states. Cache only — a failed write never
    touches the updates themselves."""
    try:
        payload = {k: v for k, v in UPDATE_ALL.items() if k != 'cancel'}
        payload['saved_at'] = datetime.now().isoformat()
        _atomic_write(_update_all_file(),
                      json.dumps(payload, indent=2, ensure_ascii=False))
    except OSError:
        pass


def _update_all_load():
    """Restore the catalog at import. A sweep cannot survive a restart — its
    threads die with the process — so the sweep comes back idle while the tools
    keep their last known state. 'running' in a file on disk always means the
    process that wrote it died mid-sweep."""
    try:
        with open(_update_all_file(), 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        with UPDATE_ALL_LOCK:
            tools = data.get('tools')
            if isinstance(tools, list):
                UPDATE_ALL['tools'] = [dict(t) for t in tools if isinstance(t, dict)]
            UPDATE_ALL['scanned_at'] = data.get('scanned_at')
            results = data.get('results')
            if isinstance(results, list):
                UPDATE_ALL['results'] = [dict(r) for r in results if isinstance(r, dict)]
            if data.get('status') in ('done', 'cancelled'):
                # Keep the last sweep's headline so a card reopened after a
                # restart still says "3 updated of 12".
                UPDATE_ALL['status'] = data['status']
                UPDATE_ALL['finished_at'] = data.get('finished_at')
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        pass


_UPDATE_ALL_LANE_LOCKS = {}


def _update_all_lane(kind):
    """(lane name, lock) an update must not share with another tool. Same
    venv, same docker daemon, same dpkg lock => same lane; anything else gets
    its own, so it can run beside the others."""
    lane = _UPDATE_ALL_LANES.get(kind, 'kind:' + str(kind))
    lock = _UPDATE_ALL_LANE_LOCKS.get(lane)
    if lock is None:
        lock = threading.Lock()
        _UPDATE_ALL_LANE_LOCKS[lane] = lock
    return lane, lock


def _update_all_probes():
    """(kind, probe) for every tool Update All knows how to update. These are
    the same detectors the cards use, so the sweep and the cards can never
    disagree about what is installed. vLLM's detected wheel channel travels
    with the version ('.dev' = nightly) so an update can never silently flip
    the install to the other channel."""
    venv = os.path.expanduser('~/vllm-venv')
    return [
        ('vllm', lambda: detect_vllm(venv)),
        ('paiton', detect_paiton_docker),
        ('strata', detect_strata),
        ('lmstudio', detect_lmstudio),
        ('llamacpp', detect_llamacpp),
        ('ollama', detect_ollama),
        ('hermes', detect_hermes),
        ('openviking', lambda: detect_openviking()),
        ('comfyui', lambda: detect_comfyui(os.path.expanduser('~/ComfyUI-plain'))),
        ('qwen', lambda: detect_qwen(venv)),
        ('codex', detect_codex),
        ('aider', detect_aider),
        ('opencode', detect_opencode),
        ('openclaw', detect_openclaw),
        ('openhands', detect_openhands),
        ('intel', lambda: detect_intel_venv()),
        ('searxng', detect_searxng),
        ('unsloth', detect_unsloth),
        ('llamafactory', detect_llamafactory),
    ]


def _ua_probe(kind, probe):
    """One detection, never raising. A probe that throws (a hung --version, a
    directory that vanished mid-probe) costs that one row, not the catalog, and
    returns None so the merge can tell 'detection failed' from 'not installed'
    instead of quietly dropping an installed tool out of the sweep.
    probe=None means a media backend: installed when its directory and its
    install script — which doubles as its updater — are both present."""
    try:
        if probe is not None:
            return probe() or {}
        cfg = MEDIA_BACKENDS.get(kind) or {}
        directory = os.path.expanduser(cfg.get('dir') or '')
        return {'installed': bool(directory)
                and Path(directory).exists()
                and (SCRIPTS_DIR / f'install_{kind}.sh').exists()}
    except Exception:
        return None


# A sweep verdict that stays on the card until the version under it changes.
_UA_OUTCOMES = ('updated', 'current', 'done', 'failed', 'skipped')


def _update_all_scan_worker():
    """Detect everything, merge with the previous catalog so a known verdict is
    not thrown away, persist it. The probes run CONCURRENTLY: they are
    subprocesses (several of them a cold `--version`), and nineteen of them in
    series was most of what made Update All feel slow before it had updated a
    single thing."""
    entries = [(kind, _UPDATE_ALL_NAMES.get(kind, kind), probe)
               for kind, probe in _update_all_probes()]
    for slug, cfg in MEDIA_BACKENDS.items():
        if slug in ('paiton', 'strata'):
            continue
        entries.append((slug, cfg.get('name') or slug, None))
    found = {}
    try:
        with ThreadPoolExecutor(max_workers=min(len(entries), 8),
                                thread_name_prefix='ua-scan') as pool:
            futures = {pool.submit(_ua_probe, kind, probe): kind
                       for kind, _name, probe in entries}
            for fut in as_completed(futures):
                found[futures[fut]] = fut.result()
    except Exception as e:
        with UPDATE_ALL_LOCK:
            _ua_record_locked('scan', 'Update All', 'failed', str(e)[:200])
    finally:
        with UPDATE_ALL_LOCK:
            UPDATE_ALL['scanning'] = False
            UPDATE_ALL['scanned_at'] = datetime.now().isoformat()
            previous = {t.get('kind'): t for t in UPDATE_ALL['tools']}
            tools = []
            for kind, name, _probe in entries:
                old = previous.get(kind, {})
                det = found.get(kind)
                if det is None:
                    # Detection failed (a hung --version, a directory that
                    # vanished mid-probe). Never turn an installed tool into
                    # 'not installed' over that — keep the last known state so
                    # the card stays honest and the next sweep does not skip it.
                    # `version` is bound HERE on purpose: the staleness check
                    # below reads it, and when it was only bound in the
                    # detection-success branch a failed probe compared against
                    # the PREVIOUS tool's version — or raised NameError when the
                    # first row failed, killing the whole scan in its finally.
                    version = old.get('version') or ''
                    entry = {'kind': kind, 'name': name,
                             'installed': bool(old.get('installed')),
                             'version': version,
                             'probe_failed': True}
                else:
                    version = det.get('version') or ''
                    entry = {'kind': kind, 'name': name,
                             'installed': bool(det.get('installed')),
                             'version': version or old.get('version', '')}
                if not entry['installed']:
                    entry['status'] = 'not_installed'
                    entry['ts'] = old.get('ts')
                elif (old.get('status') in _UA_OUTCOMES
                      and old.get('at_version') == (version or None)):
                    # The last sweep's verdict still describes THIS install
                    # (same version), so the card keeps showing it instead of
                    # the user re-running a sweep to find out again.
                    entry['status'] = old['status']
                    entry['note'] = old.get('note', '')
                    entry['ts'] = old.get('ts')
                    entry['at_version'] = old.get('at_version')
                else:
                    entry['status'] = 'installed'
                tools.append(entry)
            UPDATE_ALL['tools'] = tools
            _update_all_save_locked()


def _ua_targets_locked():
    """[(kind, params, display_name)] for every installed, updatable tool,
    read from the catalog (caller holds UPDATE_ALL_LOCK)."""
    targets = []
    for entry in UPDATE_ALL['tools']:
        if not entry.get('installed'):
            continue
        kind = entry.get('kind')
        params = {}
        if kind == 'vllm':
            params['channel'] = ('nightly' if '.dev' in (entry.get('version') or '')
                                 else 'stable')
        targets.append((kind, params, entry.get('name') or kind))
    return targets


def _update_all_targets():
    """Synchronous detect-and-list — kept for callers that want the list right
    now; the sweep and the card use the persisted catalog instead."""
    with UPDATE_ALL_LOCK:
        UPDATE_ALL['scanning'] = True
    _update_all_scan_worker()
    with UPDATE_ALL_LOCK:
        return _ua_targets_locked()


def cancel_update_all():
    """Stop the sweep after the CURRENT tool finishes. We never kill a running
    installer mid-download — the boundary between tools is the only safe stop
    point (a half-applied pip upgrade can leave a venv unusable)."""
    with UPDATE_ALL_LOCK:
        if UPDATE_ALL['status'] != 'running':
            return None, 'no update-all is running'
        UPDATE_ALL['cancel'] = True
    return True, None


def _update_all_worker():
    """Detect, then update the installed tools concurrently in a bounded pool.
    Lane locks keep tools that share a venv / the docker daemon / the dpkg lock
    from ever overlapping — that hazard is the ONLY reason this used to run one
    at a time, and running one at a time is what made it take forever."""
    try:
        with UPDATE_ALL_LOCK:
            UPDATE_ALL['scanning'] = True
        _update_all_scan_worker()
        with UPDATE_ALL_LOCK:
            targets = _ua_targets_locked()
    except Exception as e:
        targets = []
        with UPDATE_ALL_LOCK:
            _ua_record_locked('scan', 'Update All', 'failed', str(e)[:200])
    cancelled = False
    futures = []
    pool = ThreadPoolExecutor(max_workers=UPDATE_ALL_MAX_PARALLEL,
                              thread_name_prefix='update-all')
    try:
        for kind, params, name in _ua_interleaved(targets):
            with UPDATE_ALL_LOCK:
                if UPDATE_ALL['cancel']:
                    cancelled = True
                    # cancel_update_all's promise is that queued tools show up
                    # as skipped, so name them instead of silently dropping the
                    # rest of the list.
                    _ua_record_locked(kind, name, 'skipped', 'cancelled before it started')
                    continue
                futures.append(pool.submit(_update_all_in_lane, kind, params, name))
        for fut in as_completed(futures):
            # _update_all_in_lane turns its own exceptions into a failed record;
            # a bare raise here would end the sweep and hide the rest.
            fut.result()
    finally:
        pool.shutdown(wait=True)
    with UPDATE_ALL_LOCK:
        # Derive from the cancel flag rather than only the submit-loop branch:
        # a task that was already in flight and skipped itself at lane-entry
        # (the common case — Stop pressed mid-sweep) has to leave the card on
        # 'Stopped', not 'done' with a list of mysteriously skipped rows.
        UPDATE_ALL['status'] = 'cancelled' if (cancelled or UPDATE_ALL['cancel']) else 'done'
        UPDATE_ALL['running'] = []
        UPDATE_ALL['current'] = None
        UPDATE_ALL['current_name'] = None
        UPDATE_ALL['finished_at'] = datetime.now().isoformat()
        _update_all_save_locked()


def _ua_interleaved(targets):
    """Round-robin the queue across lanes. Submitted in catalog order, a lane
    with several members (the docker installs) would occupy the whole pool with
    tasks that can only wait on each other's lock, starving tools that could
    have started immediately."""
    by_lane = {}
    for item in targets:
        by_lane.setdefault(_update_all_lane(item[0])[0], []).append(item)
    out = []
    while by_lane:
        for lane in list(by_lane):
            queue = by_lane[lane]
            out.append(queue.pop(0))
            if not queue:
                del by_lane[lane]
    return out


def _update_all_in_lane(kind, params, name):
    """One tool's update, holding its lane lock so same-location tools never
    run at once, and keeping the running list honest so the card can show
    several tools in flight."""
    _lane, lock = _update_all_lane(kind)
    with lock:
        with UPDATE_ALL_LOCK:
            if UPDATE_ALL['cancel']:
                _ua_record_locked(kind, name, 'skipped', 'cancelled before it started')
                return
            UPDATE_ALL['running'].append([kind, name])
            _ua_sync_current_locked()
            _ua_mark_locked(kind, 'running')
        try:
            _update_one_installed(kind, params, name)
        except Exception as e:
            _ua_record(kind, name, 'failed', str(e)[:200])
        finally:
            with UPDATE_ALL_LOCK:
                UPDATE_ALL['running'] = [r for r in UPDATE_ALL['running']
                                         if not (len(r) == 2 and r[0] == kind)]
                _ua_sync_current_locked()


def _ua_sync_current_locked():
    """'current'/'current_name' stay the FIRST running tool so the old single-
    tool shape of the API keeps working; 'running' carries the whole set."""
    running = UPDATE_ALL['running']
    UPDATE_ALL['current'] = running[0][0] if running else None
    UPDATE_ALL['current_name'] = running[0][1] if running else None


def _ua_record(kind, name, status, note=''):
    with UPDATE_ALL_LOCK:
        _ua_record_locked(kind, name, status, note)


def _ua_record_locked(kind, name, status, note=''):
    """Append to the sweep log and fold the verdict into the catalog, then
    persist: a user who closes the dialog mid-sweep should still see where it
    got to, and a sweep interrupted by a restart should not lose the tools that
    already finished."""
    UPDATE_ALL['results'].append({'kind': kind, 'name': name,
                                  'status': status, 'note': note})
    _ua_mark_locked(kind, status, note, name=name)


def _ua_mark_locked(kind, status, note=None, version=None, name=None):
    """Set one catalog row's status. A sweep verdict is remembered together
    with the version it was true for, so the next scan can keep showing it — or
    drop it the moment the version under it moves."""
    for entry in UPDATE_ALL['tools']:
        if entry.get('kind') != kind:
            continue
        entry['status'] = status
        entry['ts'] = datetime.now().isoformat()
        if note is not None:
            entry['note'] = note
        if status in _UA_OUTCOMES:
            entry['at_version'] = version or entry.get('version') or None
        _update_all_save_locked()
        return
    # A tool that was not in the catalog (installed mid-sweep, or a scan-less
    # caller) still earns a row rather than a silently lost verdict.
    UPDATE_ALL['tools'].append({'kind': kind,
                                'name': name or _UPDATE_ALL_NAMES.get(kind, kind),
                                'installed': True,
                                'version': version or '', 'status': status,
                                'note': note or '',
                                'at_version': version or None,
                                'ts': datetime.now().isoformat()})
    _update_all_save_locked()


# The catalog is restored at import so the Update All card has a list to show
# the moment the window opens — before that, a fresh backend (which the AppImage
# restarts on every launch) knew nothing until a sweep had run in that process.
_update_all_load()


def _wait_for_job(job_id, poll=2.0, timeout=5400.0):
    # Watchdog: a wedged installer (curl without --max-time, interactive
    # prompt) used to pin the whole Update All sweep at 'running' forever —
    # cancel_update_all only stops BETWEEN tools. 90 min is far past any real
    # install (biggest observed: ollama's 1 GB ROCm pull in ~17 min).
    deadline = time.time() + timeout
    started = time.time()
    while True:
        with JOBS_LOCK:
            st = JOBS.get(job_id, {}).get('status')
        if st in ('done', 'failed', 'cancelled'):
            return st
        if st is None:
            return 'failed'
        if time.time() > deadline:
            cancel_job(job_id)
            return 'timeout'
        # Fast for the first 20 seconds — an 'already current' update usually
        # finishes in that window, and with several tools updating side by side
        # the card's list only moves as fast as this loop notices. Then back
        # off, so a 15-minute image pull is not a thousand wakeups.
        time.sleep(0.5 if time.time() - started < 20 else poll)


def _job_log_tail(job_id, limit=3000):
    try:
        with JOBS_LOCK:
            path = JOBS.get(job_id, {}).get('log_file')
        if not path:
            return ''
        return Path(path).read_text(errors='replace')[-limit:]
    except OSError:
        return ''


def _classify_update_log(job_id):
    """(status, note) for a finished update job, read from its log:
    'updated' when the resolver installed something new, 'current' when every
    component reported already-up-to-date, 'done' otherwise (the update ran
    but the script does not print a change marker)."""
    tail = _job_log_tail(job_id)
    hits = re.findall(r'Successfully installed [^\n]+', tail)
    if hits:
        return 'updated', hits[-1][-160:]
    low = tail.lower()
    if any(s in low for s in ('already up to date', 'already up-to-date',
                              'no new updates', 'already the latest',
                              'all requirements are already',
                              'requirements are already satisfied')):
        return 'current', ''
    return 'done', ''


def _update_one_installed(kind, params, name):
    """Run one tool's update (same path as its card's Update button) and
    record the outcome in UPDATE_ALL."""
    if kind == 'strata':
        chk = check_strata_update()
        if not chk.get('success'):
            _ua_record(kind, name, 'failed', (chk.get('message') or '')[:200])
            return
        cur = ((chk.get('current') or {}).get('image') or '').split(':')[-1]
        if chk.get('up_to_date'):
            _ua_record(kind, name, 'current', cur)
            return
        img = (chk.get('latest') or {}).get('image') or ''
        if not img:
            _ua_record(kind, name, 'skipped', 'release published, image still building')
            return
        tag = img.split(':')[-1]
        job_id, err = start_strata_job({'tag': tag})
        if err:
            _ua_record(kind, name, 'skipped', err)
            return
        st = _wait_for_job(job_id)
        if st == 'done':
            _ua_record(kind, name, 'updated', f'{cur or "?"} -> {tag}')
        else:
            _ua_record(kind, name, 'failed', _job_log_tail(job_id, 300)[-200:])
        return
    if kind == 'paiton':
        chk = check_paiton_update()
        if not chk.get('success'):
            _ua_record(kind, name, 'failed', (chk.get('message') or '')[:200])
            return
        if chk.get('up_to_date'):
            _ua_record(kind, name, 'current', (chk.get('current') or {}).get('commit') or '')
            return
        ok, msg = update_paiton_repo()
        _ua_record(kind, name, 'updated' if ok else 'failed', (msg or '')[:200])
        return
    job_id, err = start_update_job(kind, params)
    if err:
        _ua_record(kind, name, 'skipped', err)
        return
    st = _wait_for_job(job_id)
    if st == 'done':
        status, note = _classify_update_log(job_id)
        _ua_record(kind, name, status, note)
    else:
        _ua_record(kind, name, 'failed', f'job {st}')


def start_paiton_job(params):
    """Start a Paiton Docker install job for the chosen model (pull image + download
    weights + recreate container). params: {model?: slug, port?, kv_cache?, context?}.
    Returns (job_id, error)."""
    model = params.get('model') or 'qwen38'
    with JOBS_LOCK:
        active = _ACTIVE.get('paiton')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'paiton install already running (job {active})'
        ts = int(time.time())
        job_id = f'paiton-{ts}'
        log_file = LOG_DIR / f'paiton_{ts}.log'
        JOBS[job_id] = {
            'kind': 'paiton',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
            'model': model,
        }
        _ACTIVE['paiton'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    port = str(params.get('port') or '')
    cmd = ['bash', str(SCRIPTS_DIR / 'install_paiton.sh'), model, port]
    kv_cache = params.get('kv_cache') or ''
    context = str(params.get('context') or '')
    if kv_cache:
        cmd += ['--kv-cache', kv_cache]
    if context:
        cmd += ['--context', context]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def start_paiton_download_job(params):
    """Start a Paiton weight-download job for the chosen model (pull image + download
    weights, NO container start). params: {model?: slug}. Returns (job_id, error)."""
    model = params.get('model') or 'qwen38'
    with JOBS_LOCK:
        active = _ACTIVE.get('paiton_download')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'paiton download already running (job {active})'
        ts = int(time.time())
        job_id = f'paiton-download-{ts}'
        log_file = LOG_DIR / f'paiton_download_{ts}.log'
        JOBS[job_id] = {
            'kind': 'paiton_download',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
            'model': model,
        }
        _ACTIVE['paiton_download'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = ['bash', str(SCRIPTS_DIR / 'install_paiton.sh'), model, '', '--download-only']
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def _strata_version_num(tag):
    """'0.2.20-rocm-gfx120x' or 'v0.2.23' -> (0, 2, 20) or None."""
    m = re.search(r'(\d+)\.(\d+)\.(\d+)', tag or '')
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def check_strata_update():
    """Check for a newer Strata release: the latest GitHub release (with its
    notes) plus the newest published Docker image tag for this card's family
    (cuda13/cuda12, rocm-gfx*, sycl), compared against what is installed.
    Returns a dict (no HTTP status — the endpoint wraps it)."""
    cur = detect_strata()
    out = {
        'success': True,
        'installed': cur['installed'],
        'current': {'image': cur.get('version'), 'cli': cur.get('cli_version')},
        'latest': None,
        'up_to_date': False,
        'release_pending': False,
        'message': '',
    }
    # 1) Latest GitHub release (tag, name, date, notes). api.github.com is
    #    aggressively rate-limited from residential IPs (403) and this check
    #    used to hard-fail the whole card on that. The GHCR tag list below is
    #    what actually decides the update, so on API failure fall back to the
    #    auth-free /releases/latest redirect (urllib follows the 302 to
    #    /releases/tag/<TAG>) — tag/name still available, just no notes.
    rel = None
    try:
        req = urllib.request.Request(
            'https://api.github.com/repos/Niko1221/Strata/releases/latest',
            headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel = json.load(r)
    except Exception as e:
        try:
            req = urllib.request.Request(
                'https://github.com/Niko1221/Strata/releases/latest',
                headers={'User-Agent': 'vllm-model-manager'})
            with urllib.request.urlopen(req, timeout=15) as r:
                tag = r.geturl().rstrip('/').rsplit('/', 1)[-1]
            if tag:
                rel = {'tag_name': tag, 'name': tag}
        except Exception:
            pass
        if rel is None:
            out['success'] = False
            out['message'] = f'GitHub check failed: {e}'
            return out
    rel_tag = rel.get('tag_name') or ''
    rel_num = _strata_version_num(rel_tag)
    out['latest'] = {
        'tag': rel_tag,
        'version': '.'.join(map(str, rel_num)) if rel_num else rel_tag,
        'name': rel.get('name') or rel_tag,
        'date': (rel.get('published_at') or '')[:10],
        'notes': rel.get('body') or '',
        'image': None,
    }
    # 2) Newest published image tag for this computer's card family (paginated
    #    tag list). GHCR publishes cuda13/cuda12 (NVIDIA), rocm-gfx120x (RDNA4),
    #    rocm-gfx110x (RDNA3), rocm-gfx1151 (Ryzen AI APUs) and sycl (Intel) at
    #    the same version; the family decides whether the container can run.
    try:
        tok_req = urllib.request.Request(
            'https://ghcr.io/token?scope=repository:niko1221/strata:pull',
            headers={'User-Agent': 'vllm-model-manager'})
        with urllib.request.urlopen(tok_req, timeout=15) as r:
            token = json.load(r).get('token', '')
        tags, last = [], None
        for _ in range(5):
            url = 'https://ghcr.io/v2/niko1221/strata/tags/list'
            if last:
                url += f'?last={last}'
            req = urllib.request.Request(url, headers={
                'User-Agent': 'vllm-model-manager',
                'Authorization': f'Bearer {token}'})
            with urllib.request.urlopen(req, timeout=15) as r:
                page = json.load(r).get('tags') or []
            tags.extend(page)
            if len(page) < 100:
                break
            last = page[-1]
        from loaders.strata import IMAGE_FAMILIES, family_of_tag, host_family
        # Prefer this computer's family; when it cannot be told, stay on the
        # family of the image that already runs here.
        want = host_family() or family_of_tag(cur.get('version') or '')
        exact = re.compile(r'^\d+\.\d+\.\d+-(?:%s)$' % '|'.join(IMAGE_FAMILIES))
        published = [t for t in tags if exact.match(t)]
        mine = [t for t in published if want and family_of_tag(t) == want]
        nums = [(t, _strata_version_num(t)) for t in (mine or published)]
        nums = [(t, n) for t, n in nums if n]
        if nums:
            best_tag, _ = max(nums, key=lambda x: x[1])
            out['latest']['image'] = f'ghcr.io/niko1221/strata:{best_tag}'
    except Exception as e:
        out['message'] = (out['message'] + ' ' if out['message'] else '') + f'GHCR tag check failed: {e}'
    # 3) Compare installed vs latest
    cur_num = _strata_version_num(cur.get('version') or '')
    if cur.get('version') and cur['version'].startswith('latest'):
        out['up_to_date'] = True
    elif cur_num and out['latest'] and out['latest'].get('image'):
        lat_num = _strata_version_num(out['latest']['image'].rsplit(':', 1)[-1])
        # The same version built for another card family is not up to date: a
        # CUDA image cannot start on ROCm (or the other way round) at all, so the
        # Update button has to offer the tag that actually runs here.
        if lat_num and not cur.get('family_note'):
            out['up_to_date'] = cur_num >= lat_num
    elif cur_num and rel_num:
        out['up_to_date'] = cur_num >= rel_num
    # A newer GitHub release exists but no image for this family is published yet
    if cur_num and rel_num and cur_num < rel_num:
        out['release_pending'] = True
    return out


def start_strata_job(params):
    """Start a Strata install job (pull the Docker image built for this
    computer's card family + install the terminal CLI). params: {tag?: image tag
    to pull (update flow)}; without one, image_tag() picks the family. Returns
    (job_id, error)."""
    with JOBS_LOCK:
        active = _ACTIVE.get('strata')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'strata install already running (job {active})'
        ts = int(time.time())
        job_id = f'strata-{ts}'
        log_file = LOG_DIR / f'strata_{ts}.log'
        JOBS[job_id] = {
            'kind': 'strata',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE['strata'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    # The install card does not ask which image: resolve the family here (it is
    # the same check the loader uses when it builds a service), so installing on
    # an NVIDIA or RDNA3 box pulls the image that can run on it. The script keeps
    # its own fallback for people running it by hand.
    tag = (params or {}).get('tag') or ''
    if not tag:
        from loaders.strata import image_tag
        tag = image_tag() or ''
    cmd = ['bash', str(SCRIPTS_DIR / 'install_strata.sh'), tag]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def start_strata_download_job(params):
    """Start a Strata model-download job: download the chosen model into the
    volume the service for it would use (NO service left running). params:
    {model: display name from the Strata catalog}. Returns (job_id, error)."""
    from loaders.strata import STRATA_MODELS
    from loaders.base import make_service_key

    model = (params or {}).get('model') or ''
    cfg = STRATA_MODELS.get(model)
    if not cfg:
        return None, f'Unknown Strata model: {model!r}'
    key = make_service_key('strata', model)
    volume = f'strata-data-{key}'
    # If a service for this model already exists, the download must stop it for
    # the duration (Strata allows one engine per volume) and restart it after —
    # the script handles both, and always brings the service back up.
    try:
        # Same shared config tree the backend uses (LLM_MANAGER_CONFIG_DIR).
        _cfg_dir = Path(os.environ.get('LLM_MANAGER_CONFIG_DIR')
                        or (Path(__file__).parent / 'config'))
        _svc_cfg = json.loads((_cfg_dir / 'services.json').read_text())
    except Exception:
        _svc_cfg = {}
    service_key = key if _svc_cfg.get(key) else ''
    with JOBS_LOCK:
        active = _ACTIVE.get('strata_download')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'strata download already running (job {active})'
        ts = int(time.time())
        job_id = f'strata-download-{ts}'
        log_file = LOG_DIR / f'strata_download_{ts}.log'
        JOBS[job_id] = {
            'kind': 'strata_download',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
            'model': model,
        }
        _ACTIVE['strata_download'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = ['bash', str(SCRIPTS_DIR / 'strata_download_model.sh'),
           cfg['family'], cfg['model'], volume, service_key]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


# Radiance model catalog (for the card's model download selector).
# Each entry: display name, HF repo, .rad filename, size, and the tp setting.
RADIANCE_MODELS = {
    'Qwen4-35B-A3B IQ4R-V4': {
        'repo': 'davetha/Qwen4-35B-A3B-Radiance-IQ4R-V4',
        'file': 'qwen4-35b-a3b-iq4r-v4.rad',
        'size': '43 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen4-35B-A3B',
    },
    'Qwen4-35B-A3B IQ8R+DF2': {
        'repo': 'StillDeadcode/qwen4-35b-a3b-iq8r-rtn',
        'file': 'qwen4-35b-a3b-iq8r-df2.rad',
        'size': '58 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen4-35B-A3B',
    },
    'Qwen3.8-27B MXFP4': {
        'repo': 'StillDeadcode/qwen3.8-27b-mxfp4',
        'file': 'qwen3.8-27b-mxfp4.rad',
        'size': '19 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
    },
    'Qwen3.8-Flash-Next': {
        'repo': 'StillDeadcode/qwen3.8-next-flash-iqr-v4',
        'file': 'qwen3.8-next-flash-iqr-v4.rad',
        'size': '113 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-Next-Flash',
    },
    'Qwen3.8-27B IQ8R': {
        'repo': 'StillDeadcode/qwen3.8-27b-iq8r-dflash',
        'file': 'qwen3.8-27b-iq8r-dflash.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
        'kv_cache': 'i8',
    },
    'Qwen3.8-27B IQ4R-L (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq4r-l-v4.rad',
        'size': '18.7 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
        'kv_cache': 'i8',
    },
    'MiniCPM5-2B IQ8R': {
        'repo': 'StillDeadcode/minicpm5-2b-iq8r',
        'file': 'minicpm5-2b-iq8r.rad',
        'size': '~5 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'MiniCPM5-2B',
    },
    'Qwen-Image 2.1 IQ8R': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-iq8r',
        'file': 'qwen-image-2.1-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'LTX-2.5 distilled IQ8R': {
        'repo': 'StillDeadcode/radiance-ltx-2.5-distilled-iq8r',
        'file': 'ltx-2.5-distilled-iq8r.rad',
        'size': '37 GiB',
        'tp': 1,
        'kind': 'video',
        'family': 'LTX-2.5',
    },
    # Media additions (2026-12): Krea 2 Turbo is the user's preferred local
    # image model; small IQ8R generators fit one R9700 at tp 1.
    'Krea 2 Turbo IQ8R': {
        'repo': 'StillDeadcode/krea-2-turbo-radiance-iq8r',
        'file': 'krea-2-turbo-iq8r.rad',
        'size': '16.4 GiB',
        'tp': 1,
        'kind': 'image',
        'family': 'Krea 2',
    },
    'Qwen-Image 2.1 Turbo IQ8R': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-turbo-iq8r',
        'file': 'qwen-image-2.1-turbo-iq8r.rad',
        'size': '16.1 GiB',
        'tp': 1,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'FLUX.3 [klein] IQ8R': {
        'repo': 'StillDeadcode/radiance-flux-3-klein-iq8r',
        'file': 'flux-3-klein-iq8r.rad',
        'size': '9.4 GiB',
        'tp': 1,
        'kind': 'image',
        'family': 'FLUX.3',
    },
    'LTX-2.5 IQ8R': {
        'repo': 'StillDeadcode/radiance-ltx-2.5-iq8r',
        'file': 'ltx-2.5-iq8r.rad',
        'size': '36.9 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'LTX-2.5',
    },
    'Breeze-TTS-2 (audio)': {
        'repo': 'StillDeadcode/radiance-breeze-tts2-bf16',
        'file': 'breeze-tts2-bf16.rad',
        'size': '5.5 GiB',
        'tp': 1,
        'kind': 'audio',
        'family': 'Breeze-TTS',
    },
    'Qwen3.8-27B IQ2R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq2r-v4.rad',
        'size': '10 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ2R-L (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq2r-l-v4.rad',
        'size': '11 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ3R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq3r-v4.rad',
        'size': '13 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ3R-S (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq3r-s-v4.rad',
        'size': '12 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ3R-L (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq3r-l-v4.rad',
        'size': '14 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ4R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq4r-v4.rad',
        'size': '16 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ4R-S (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq4r-s-v4.rad',
        'size': '15 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ5R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq5r-v4.rad',
        'size': '19 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ5R-S (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq5r-s-v4.rad',
        'size': '18 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ6R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq6r-v4.rad',
        'size': '23 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ6R-S (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq6r-s-v4.rad',
        'size': '21 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ6R-L (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq6r-l-v4.rad',
        'size': '24 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ7R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq7r-v4.rad',
        'size': '26 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ8R (IQR-V4)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v4',
        'file': 'qwen3.8-27b-iq8r-v4.rad',
        'size': '28 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V4',
    },
    'Qwen3.8-27B IQ2R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq2r-v3.rad',
        'size': '10 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ2R-L (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq2r-l-v3.rad',
        'size': '11 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ3R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq3r-v3.rad',
        'size': '13 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ3R-S (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq3r-s-v3.rad',
        'size': '12 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ3R-L (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq3r-l-v3.rad',
        'size': '14 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ4R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq4r-v3.rad',
        'size': '16 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ4R-S (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq4r-s-v3.rad',
        'size': '15 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ4R-L (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq4r-l-v3.rad',
        'size': '17 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ5R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq5r-v3.rad',
        'size': '19 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ5R-S (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq5r-s-v3.rad',
        'size': '18 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ6R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq6r-v3.rad',
        'size': '22 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ6R-S (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq6r-s-v3.rad',
        'size': '21 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ6R-L (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq6r-l-v3.rad',
        'size': '24 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ7R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq7r-v3.rad',
        'size': '26 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B IQ8R (IQR-V3)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iqr-v3',
        'file': 'qwen3.8-27b-iq8r-v3.rad',
        'size': '28 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B IQR-V3',
    },
    'Qwen3.8-27B FP8': {
        'repo': 'StillDeadcode/qwen3.8-27b-fp8',
        'file': 'qwen3.8-27b-fp8.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
    },
    'Qwen3.8-27B IQ8R (no DFlash)': {
        'repo': 'StillDeadcode/qwen3.8-27b-iq8r',
        'file': 'qwen3.8-27b-iq8r.rad',
        'size': '28 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
    },
    'Qwen3.8-27B Uncensored FP8': {
        'repo': 'StillDeadcode/qwen3.8-27b-uncensored-fp8',
        'file': 'qwen3.8-27b-uncensored-fp8.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
    },
    'Qwen3.8-27B Uncensored IQ8R': {
        'repo': 'StillDeadcode/qwen3.8-27b-uncensored-iq8r',
        'file': 'qwen3.8-27b-uncensored-iq8r.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-27B',
    },
    'Qwen3.8-Next-Flash FP8-IQ4R MoE': {
        'repo': 'StillDeadcode/qwen3.8-next-flash-fp8-iq4r-moe',
        'file': 'qwen3.8-next-flash-fp8-iq4r-moe.rad',
        'size': '114 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-Next-Flash',
    },
    'Qwen3.8-Next-Flash Uncensored FP8-IQ4R MoE': {
        'repo': 'StillDeadcode/qwen3.8-next-flash-uncensored-fp8-iq4r-moe',
        'file': 'qwen3.8-next-flash-uncensored-fp8-iq4r-moe.rad',
        'size': '114 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-Next-Flash',
    },
    'Qwen3.8-Next-Flash Uncensored IQR-V4': {
        'repo': 'StillDeadcode/qwen3.8-next-flash-uncensored-iqr-v4',
        'file': 'qwen3.8-next-flash-uncensored-iqr-v4.rad',
        'size': '113 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.8-Next-Flash',
    },
    'Swift 1.5 Qwen3.8-27B FP8': {
        'repo': 'StillDeadcode/swift1.5-qwen3.8-27b-fp8',
        'file': 'swift1.5-qwen3.8-27b-fp8.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Swift 1.5',
    },
    'Swift 1.5 Qwen3.8-27B IQ8R': {
        'repo': 'StillDeadcode/swift1.5-qwen3.8-27b-iq8r',
        'file': 'swift1.5-qwen3.8-27b-iq8r.rad',
        'size': '29 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Swift 1.5',
    },
    'Swift 1.5 Qwen3.8-Next-Flash FP8-IQ4R MoE': {
        'repo': 'StillDeadcode/swift1.5-qwen3.8-next-flash-fp8-iq4r-moe',
        'file': 'swift1.5-qwen3.8-next-flash-fp8-iq4r-moe.rad',
        'size': '114 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Swift 1.5',
    },
    'Qwen3.6-35B-A3B FP8': {
        'repo': 'StillDeadcode/qwen3.6-35b-a3b-fp8',
        'file': 'qwen3.6-35b-a3b-fp8.rad',
        'size': '35 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.6-35B-A3B',
    },
    'Qwen3.6-35B-A3B IQ8R': {
        'repo': 'StillDeadcode/qwen3.6-35b-a3b-iq8r',
        'file': 'qwen3.6-35b-a3b-iq8r.rad',
        'size': '35 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Qwen3.6-35B-A3B',
    },
    'MiniCPM5-2B FP8': {
        'repo': 'StillDeadcode/minicpm5-2b-fp8',
        'file': 'minicpm5-2b-fp8.rad',
        'size': '3 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'MiniCPM5-2B',
    },
    'MiniCPM5-2B BF16': {
        'repo': 'StillDeadcode/minicpm5-2b-bf16',
        'file': 'minicpm5-2b-bf16.rad',
        'size': '5.1 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'MiniCPM5-2B',
    },
    'Inkling 2 Mini IQ4R-V4': {
        'repo': 'StillDeadcode/inkling-2-mini-iq4r-v4',
        'file': 'inkling-2-mini-iq4r-v4.rad',
        'size': '14.4 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Inkling 2',
    },
    'Gemma 4 26B-A4B DFlash FP8': {
        'repo': 'StillDeadcode/gemma4-26b-a4b-dflash-fp8',
        'file': 'gemma4-26b-a4b-dflash-fp8.rad',
        'size': '34 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Gemma 4 26B-A4B',
    },
    'Gemma 4 26B-A4B DFlash I8': {
        'repo': 'StillDeadcode/gemma4-26b-a4b-dflash-i8',
        'file': 'gemma4-26b-a4b-dflash-i8.rad',
        'size': '34 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Gemma 4 26B-A4B',
    },
    'TranslateGemma 27B I8': {
        'repo': 'StillDeadcode/translategemma-27b-i8',
        'file': 'translategemma-27b-i8.rad',
        'size': '28 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'TranslateGemma 27B',
    },
    'EmbeddingGemma 2 BF16': {
        'repo': 'StillDeadcode/embeddinggemma2-bf16',
        'file': 'embeddinggemma2-bf16.rad',
        'size': '1.4 GiB',
        'tp': 1,
        'kind': 'embedding',
        'family': 'EmbeddingGemma 2',
    },
    'Muse Glimmer 30B IQ8R DFlash': {
        'repo': 'StillDeadcode/muse-glimmer-30b-iq8r-dflash',
        'file': 'muse-glimmer-30b-iq8r-dflash.rad',
        'size': '36 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Muse Glimmer 30B',
    },
    'Flint IQ8R': {
        'repo': 'StillDeadcode/flint-iq8r',
        'file': 'flint-iq8r.rad',
        'size': '38 GiB',
        'tp': 2,
        'kind': 'llm',
        'family': 'Flint',
    },
    'Ling 3.0 Tiny IQ8R': {
        'repo': 'StillDeadcode/ling-3.0-tiny-iq8r',
        'file': 'ling-3.0-tiny-iq8r.rad',
        'size': '7.9 GiB',
        'tp': 1,
        'kind': 'llm',
        'family': 'Ling 3.0',
    },
    'Qwen-Image 2.1 FP8': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-fp8',
        'file': 'qwen-image-2.1-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'Qwen-Image 2.1 Turbo FP8': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-turbo-fp8',
        'file': 'qwen-image-2.1-turbo-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'Qwen-Image 2.1 Turbo IQ8R': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-turbo-iq8r',
        'file': 'qwen-image-2.1-turbo-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'Qwen-Image 2.1 Turbo Uncensored FP8': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-turbo-uncensored-fp8',
        'file': 'qwen-image-2.1-turbo-uncensored-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'Qwen-Image 2.1 Turbo Uncensored IQ8R': {
        'repo': 'StillDeadcode/radiance-qwen-image-2.1-turbo-uncensored-iq8r',
        'file': 'qwen-image-2.1-turbo-uncensored-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Qwen-Image 2.1',
    },
    'Krea 2 Raw FP8': {
        'repo': 'StillDeadcode/krea-2-raw-radiance-fp8',
        'file': 'krea-2-raw-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Krea 2',
    },
    'Krea 2 Raw IQ8R': {
        'repo': 'StillDeadcode/krea-2-raw-radiance-iq8r',
        'file': 'krea-2-raw-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Krea 2',
    },
    'Krea 2 Turbo FP8': {
        'repo': 'StillDeadcode/krea-2-turbo-radiance-fp8',
        'file': 'krea-2-turbo-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Krea 2',
    },
    'Krea 2 Turbo IQ8R': {
        'repo': 'StillDeadcode/krea-2-turbo-radiance-iq8r',
        'file': 'krea-2-turbo-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Krea 2',
    },
    'Flux 3 Klein FP8': {
        'repo': 'StillDeadcode/radiance-flux-3-klein-fp8',
        'file': 'flux-3-klein-fp8.rad',
        'size': '9.3 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Flux 3 Klein',
    },
    'Flux 3 Klein IQ8R': {
        'repo': 'StillDeadcode/radiance-flux-3-klein-iq8r',
        'file': 'flux-3-klein-iq8r.rad',
        'size': '9.4 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Flux 3 Klein',
    },
    'Flux 3 Klein Base FP8': {
        'repo': 'StillDeadcode/radiance-flux-3-klein-base-fp8',
        'file': 'flux-3-klein-base-fp8.rad',
        'size': '9.3 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Flux 3 Klein',
    },
    'Flux 3 Klein Base IQ8R': {
        'repo': 'StillDeadcode/radiance-flux-3-klein-base-iq8r',
        'file': 'flux-3-klein-base-iq8r.rad',
        'size': '9.3 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'Flux 3 Klein',
    },
    'NoctQ v4 Uncensored FP8': {
        'repo': 'StillDeadcode/radiance-noctq-v4-uncensored-fp8',
        'file': 'noctq-v4-uncensored-fp8.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'NoctQ',
    },
    'NoctQ v4 Uncensored IQ8R': {
        'repo': 'StillDeadcode/radiance-noctq-v4-uncensored-iq8r',
        'file': 'noctq-v4-uncensored-iq8r.rad',
        'size': '16 GiB',
        'tp': 2,
        'kind': 'image',
        'family': 'NoctQ',
    },
    'LTX-2.5 FP8': {
        'repo': 'StillDeadcode/radiance-ltx-2.5-fp8',
        'file': 'ltx-2.5-fp8.rad',
        'size': '37 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'LTX-2.5',
    },
    'LTX-2.5 IQ8R': {
        'repo': 'StillDeadcode/radiance-ltx-2.5-iq8r',
        'file': 'ltx-2.5-iq8r.rad',
        'size': '37 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'LTX-2.5',
    },
    'LTX-2.5 Distilled FP8': {
        'repo': 'StillDeadcode/radiance-ltx-2.5-distilled-fp8',
        'file': 'ltx-2.5-distilled-fp8.rad',
        'size': '37 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'LTX-2.5',
    },
    'MiniMax H3 FP8': {
        'repo': 'StillDeadcode/minimax-h3-fp8',
        'file': 'minimax-h3-fp8.rad',
        'size': '61 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'MiniMax H3',
    },
    'MiniMax H3 I8': {
        'repo': 'StillDeadcode/minimax-h3-i8',
        'file': 'minimax-h3-i8.rad',
        'size': '63 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'MiniMax H3',
    },
    'FastH3 8-Step v2 FP8': {
        'repo': 'StillDeadcode/fasth3-8-step-v2-fp8',
        'file': 'fasth3-8-step-v2-fp8.rad',
        'size': '62 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'FastH3 8-Step v2',
    },
    'FastH3 8-Step v2 I8': {
        'repo': 'StillDeadcode/fasth3-8-step-v2-i8',
        'file': 'fasth3-8-step-v2-i8.rad',
        'size': '65 GiB',
        'tp': 2,
        'kind': 'video',
        'family': 'FastH3 8-Step v2',
    },
    'Breeze TTS 2 BF16': {
        'repo': 'StillDeadcode/radiance-breeze-tts2-bf16',
        'file': 'breeze-tts2-bf16.rad',
        'size': '5.5 GiB',
        'tp': 1,
        'kind': 'tts',
        'family': 'Breeze TTS 2',
    },
    'MiniMax Music 3 BF16': {
        'repo': 'StillDeadcode/minimax-music3-bf16',
        'file': 'minimax-music3-bf16.rad',
        'size': '20 GiB',
        'tp': 1,
        'kind': 'music',
        'family': 'MiniMax Music 3',
    },
}


def start_radiance_job(params):
    """Start a Radiance install job (pull the Docker image). Returns (job_id, error)."""
    with JOBS_LOCK:
        active = _ACTIVE.get('radiance')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'radiance install already running (job {active})'
        ts = int(time.time())
        job_id = f'radiance-{ts}'
        log_file = LOG_DIR / f'radiance_{ts}.log'
        JOBS[job_id] = {
            'kind': 'radiance',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE['radiance'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = ['bash', str(SCRIPTS_DIR / 'install_radiance.sh')]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def start_radiance_download_job(params):
    """Download a Radiance model (.rad file) from Hugging Face. Body: {model: display name}.
    Returns (job_id, error)."""
    model_name = params.get('model', '')
    if model_name not in RADIANCE_MODELS:
        return None, f'Unknown model: {model_name}'
    cfg = RADIANCE_MODELS[model_name]
    with JOBS_LOCK:
        active = _ACTIVE.get('radiance_download')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'radiance download already running (job {active})'
        ts = int(time.time())
        job_id = f'radiance_dl-{ts}'
        log_file = LOG_DIR / f'radiance_dl_{ts}.log'
        JOBS[job_id] = {
            'kind': 'radiance_download',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE['radiance_download'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = ['bash', str(SCRIPTS_DIR / 'install_radiance.sh'), '--download', model_name, cfg['repo'], cfg['file']]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def uninstall_radiance():
    """Uninstall Radiance: remove all radiance containers, the
    stilldeadcode/radiance image (every tag) and radiance volumes. The old
    version removed only containers (and its 'radiance-' name filter never even
    matched the real underscore container names, so the image was pinned by the
    leftover container and survived too). Model weights are user data and stay
    (same policy as the media uninstallers) — the message says where they are.
    Returns (success, message).
    """
    names = []
    # 'radiance' not 'radiance-' — containers are named radiance_<model>
    containers = _run(['docker', 'ps', '-a', '--filter', 'name=radiance', '--format', '{{.Names}}'], timeout=10)
    for name in [l for l in (containers[1].strip().splitlines() or []) if l.strip()]:
        _run(['docker', 'rm', '-f', name], timeout=30)
        names.append(name)
    images = 0
    # Sweep every radiance image the stack ever used: stilldeadcode/radiance
    # (current) and stilldeadcode/vllm-radiance (legacy, what old containers
    # ran from). Match on repo so digest copies go too.
    rc, txt = _run(['docker', 'images', '--format', '{{.Repository}} {{.ID}}'], timeout=20)
    for line in (txt.strip().splitlines() or []):
        parts = line.split(' ', 1)
        if len(parts) != 2:
            continue
        repo, img_id = parts
        if repo.startswith('stilldeadcode/') and 'radiance' in repo:
            rc2, _ = _run(['docker', 'rmi', img_id], timeout=180)
            if rc2 == 0:
                images += 1
    vols = 0
    rc, txt = _run(['docker', 'volume', 'ls', '--filter', 'name=radiance', '--format', '{{.Name}}'], timeout=10)
    for vol in [v.strip() for v in (txt.strip().splitlines() or []) if v.strip()]:
        _run(['docker', 'volume', 'rm', vol], timeout=60)
        vols += 1
    parts = []
    if names:
        parts.append(f'{len(names)} container(s)')
    if images:
        parts.append(f'{images} image(s)')
    if vols:
        parts.append(f'{vols} volume(s)')
    msg = 'removed ' + ', '.join(parts) if parts else 'nothing to remove'
    weights = Path.home() / 'radiance'
    if weights.is_dir():
        msg += f' — model weights kept in {weights} (delete manually to free the disk)'
    return True, msg


def start_uninstall_job(kind, params):
    """Start an uninstall job. kind: 'vllm' | 'hermes' | 'comfyui' | 'lmstudio' | 'openviking'. Returns (job_id, error).

    The kind is allow-listed like the install entries: this route takes it from
    a request body and the same value names a script and a log file.

    vLLM: pip-uninstalls vLLM from the given venv (optionally removes the venv).
    Hermes: disables the webapp (the safe reverse — does NOT remove the running agent).
    ComfyUI: removes the venv (optionally the whole checkout).
    LM Studio: removes the app + Beledarian Suite clone (never models/settings).
    OpenViking: stops/removes the services + Hermes plugin/config (memory data kept
    unless remove_workspace=true).
    """
    kind = _job_kind(kind)
    with JOBS_LOCK:
        active = _ACTIVE.get(kind)
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'{kind} job already running (job {active})'
        job_id = f'uninstall-{kind}-{int(time.time())}'
        log_file = LOG_DIR / f'uninstall_{kind}_{int(time.time())}.log'
        JOBS[job_id] = {
            'kind': kind,
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE[kind] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    cmd = None
    if pc.IS_WINDOWS:
        cmd = _windows_job_cmd(kind, params, 'uninstall')
        if cmd is None:
            with JOBS_LOCK:  # roll back the placeholder (it would block this kind)
                JOBS.pop(job_id, None)
                if _ACTIVE.get(kind) == job_id:
                    _ACTIVE.pop(kind, None)
            return None, _windows_unsupported(kind)
    elif kind == 'vllm':
        venv = os.path.expanduser(params.get('venv') or '~/vllm-venv')
        remove_venv = 'true' if params.get('remove_venv') else 'false'
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_vllm.sh'), venv, remove_venv]
    elif kind == 'hermes':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_hermes.sh')]
    elif kind == 'comfyui':
        dir = os.path.expanduser(params.get('dir') or '~/ComfyUI-plain')
        remove_checkout = 'true' if params.get('remove_checkout') else 'false'
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_comfyui.sh'), dir, remove_checkout]
    elif kind == 'lmstudio':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_lmstudio.sh')]
    elif kind == 'guidellm':
        venv = os.path.expanduser(params.get('venv') or '~/guidellm-venv')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_guidellm.sh'), venv]
    elif kind == 'intel':
        venv = os.path.expanduser(params.get('venv') or '~/.eval-venv')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_intel.sh'), venv]
    elif kind == 'openviking':
        profile = (params.get('profile') or '').strip()
        remove_workspace = 'true' if params.get('remove_workspace') else 'false'
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_openviking.sh'), profile, remove_workspace]
    elif kind == 'vcc':
        profile = (params.get('profile') or '').strip()
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_vcc.sh'), profile]
    elif kind == 'unsloth':
        d = os.path.expanduser(params.get('dir') or '~/unsloth')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_unsloth.sh'), d]
    elif kind == 'llamafactory':
        d = os.path.expanduser(params.get('dir') or '~/llama-factory')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_llamafactory.sh'), d]
    elif kind == 'strata':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_strata.sh')]
    elif kind == 'qwen':
        venv = os.path.expanduser(params.get('venv') or '~/vllm-venv')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_qwen_tools.sh'), venv]
    elif kind == 'codex':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_codex.sh')]
    elif kind == 'aider':
        venv = os.path.expanduser(params.get('venv') or '~/aider-venv')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_aider.sh'), venv]
    elif kind == 'opencode':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_opencode.sh')]
    elif kind == 'openclaw':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_openclaw.sh')]
    elif kind == 'openhands':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_openhands.sh')]
    elif kind == 'llamacpp':
        d = os.path.expanduser(params.get('dir') or '~/llama.cpp')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_llamacpp.sh'), d]
    elif kind == 'ollama':
        d = os.path.expanduser(params.get('dir') or '~/ollama')
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_ollama.sh'), d]
    elif kind == 'searxng':
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_searxng.sh')]
    elif kind in MEDIA_BACKENDS:
        d = os.path.expanduser(params.get('dir') or MEDIA_BACKENDS[kind]['dir'])
        cmd = ['bash', str(SCRIPTS_DIR / 'uninstall_media.sh'), kind, d]
    else:
        return None, f'unknown kind: {kind}'
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def gguf_quant_tag(file_name):
    """Extract the quantization tag (Q4_K_M, IQ3_XXS, Q4_0…) from a curated
    GGUF file name, for Ollama's `ollama pull hf.co/<repo>:<QUANT>` form
    (tags are case-insensitive; an empty tag makes Ollama pick the repo
    default, Q4_K_M when present)."""
    m = re.search(r'[-_]((?:iq|q)\d+[a-z0-9]*(?:_[a-z0-9]+)*)', (file_name or '').lower())
    return m.group(1).upper() if m else ''


def _validate_gguf_dest(dest):
    """None if dest is a GGUF scan root (configured gguf_dirs or a scanned
    drive mount) and writable; error string otherwise. Keeping the download
    inside a scanned root is what makes the file instantly visible to every
    GGUF loader's model dropdown — and it blocks arbitrary-path writes."""
    from loaders.base import gguf_scan_roots
    try:
        # Allow-list the path string first (no spaces/metacharacters), then
        # the exact-membership test below is the real bound.
        d = os.path.realpath(_sec.safe_path(dest, 'dest'))
        allowed = [os.path.realpath(os.path.expanduser(r)) for r in gguf_scan_roots()]
    except (OSError, RuntimeError, TypeError, _sec.UnsafeValue):
        return 'invalid download destination'
    if d not in allowed:
        return f'download destination must be a scanned model location ({", ".join(allowed)})'
    if not os.path.isdir(d) or not os.access(d, os.W_OK | os.X_OK):
        return f'download destination is not writable: {dest}'
    return None


# Where the manager's own downloader writes each kind of model. These mirror
# the shell scripts (scripts/download_vllm_model.sh -> $HOME/vllm-models/$SLUG,
# download_lmstudio_model.sh -> ~/.lmstudio/models/<slug>) and are meant to be
# the ONLY answer to "where did my download go": the download builders on both
# platforms, the card's 'downloaded' flag and Delete all read it from here.
# They used to disagree — the flag and the delete looked only in
# ~/.cache/huggingface/hub, where `hf download --local-dir` does not put
# anything. On this box that is 39 GB of gpt-oss-20b (downloaded 2026-11-27)
# still shown as "not downloaded", and Delete answers "not found on disk".
DOWNLOAD_ROOTS = {'vllm': '~/vllm-models', 'lmstudio': '~/.lmstudio/models',
                  'llamacpp': '~/models/gguf', 'unsloth': '~/models/gguf'}


def model_download_dir(kind, slug, dest_root=None):
    """Directory one curated catalog entry downloads into, or None if this
    kind is not path-based. `dest_root` only applies to the GGUF kinds, whose
    card can send a download to a scanned drive mount."""
    root = DOWNLOAD_ROOTS.get(kind)
    if not root or not slug:
        return None
    if kind in ('llamacpp', 'unsloth') and dest_root:
        root = dest_root
    return Path(os.path.expanduser(root)) / slug


def _windows_model_download_cmd(kind, repo, file_arg, slug, dest_root=None):
    """Windows counterpart of the download_*_model.sh scripts. `bash` on a
    Windows PATH is usually WSL's launcher (no distro, or not this machine's
    files), so the download runs with the manager's own Python and the
    huggingface_hub CLI from requirements.txt, into the same folders the
    scripts use. Ollama pulls natively."""
    if kind == 'ollama':
        return pc.script_argv(SCRIPTS_DIR / 'windows' / 'download_ollama_model.ps1') + \
            ['-Repo', repo] + (['-Quant', file_arg] if file_arg else [])
    dest = model_download_dir(kind, slug, dest_root)
    cmd = [sys.executable, '-m', 'huggingface_hub.cli.hf', 'download', repo]
    if file_arg:
        cmd += ['--include', file_arg]
    return cmd + ['--local-dir', str(dest)]


def _start_model_job(kind, params):
    """Start a model download job for vLLM or LM Studio.
    params: {model: slug, dest?: gguf scan root for llamacpp downloads}.
    For kind='unsloth' the params are {repo, file} and the entry comes from
    the LIVE Unsloth catalog (model_catalog.get_unsloth_models) — repo/file
    must be real catalog entries, so this can never download an arbitrary repo.
    Returns (job_id, error)."""
    from model_catalog import VLLM_MODELS, LMSTUDIO_MODELS
    model = params.get('model')
    if kind == 'unsloth':
        from model_catalog import get_unsloth_models
        cat = get_unsloth_models()
        hit = next((m for m in cat.get('models', [])
                    if m['repo'] == params.get('repo') and m.get('files')), None)
        if not hit:
            return None, 'unknown unsloth model (not in the download catalog)'
        qhit = next((f for f in hit['files'] if f['file'] == params.get('file')), None)
        if not qhit:
            return None, 'unknown unsloth quantization (not in the download catalog)'
        try:
            # Live catalog = remote data: bound every field that becomes a
            # download path / script argument before use.
            entry = {'repo': _sec.safe_id(hit['repo'], 'repo'),
                     'file': _safe_cat_relpath(qhit['file'], 'file'),
                     'slug': _safe_cat_component(hit['slug'], 'slug'),
                     'name': f"{hit['name']} ({qhit['quant']})"}
        except _sec.UnsafeValue:
            return None, 'unsloth catalog entry refused (invalid path characters)'
    else:
        catalog = VLLM_MODELS if kind == 'vllm' else LMSTUDIO_MODELS
        entry = next((m for m in catalog if m['slug'] == model), None)
        if not entry:
            return None, f'unknown model slug {model!r}'
    # llama.cpp and Ollama reuse the curated GGUF catalog: llama.cpp downloads
    # the same repo/file into its own scanned dir (~/models/gguf); Ollama
    # pulls the repo natively (ollama pull hf.co/<repo>:<QUANT> — the quant
    # tag comes from the curated file name).
    if kind == 'vllm':
        script = 'download_vllm_model.sh'
    elif kind == 'ollama':
        script = 'download_ollama_model.sh'
    else:
        script = 'download_gguf_model.sh' if kind in ('llamacpp', 'unsloth') else 'download_lmstudio_model.sh'
    file_arg = gguf_quant_tag(entry.get('file', '')) if kind == 'ollama' else entry.get('file', '')
    extra_args = []
    if kind == 'llamacpp':
        dest = (params.get('dest') or '').strip()
        if dest:
            # Bound the request path before it becomes a script argument /
            # download root; the scanned-root check below stays the real
            # containment bound.
            try:
                dest = _sec.safe_path(dest, 'dest')
            except _sec.UnsafeValue:
                return None, 'invalid download destination (no spaces or shell metacharacters)'
            err = _validate_gguf_dest(dest)
            if err:
                return None, err
            extra_args = [dest]
    with JOBS_LOCK:
        active = _ACTIVE.get(f'{kind}-model')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'{kind} model download already running (job {active})'
        ts = int(time.time())
        job_id = f'{kind}-model-{ts}'
        log_file = LOG_DIR / f'{kind}_model_{ts}.log'
        JOBS[job_id] = {
            'kind': f'{kind}-model',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
            'model': entry['name'],
        }
        _ACTIVE[f'{kind}-model'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    if pc.IS_WINDOWS:
        cmd = _windows_model_download_cmd(kind, entry['repo'], file_arg, entry['slug'],
                                          extra_args[0] if extra_args else None)
    else:
        cmd = ['bash', str(SCRIPTS_DIR / script), entry['repo'], file_arg, entry['slug']] + extra_args
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def start_vllm_model_job(params):
    """Start a vLLM model download job (safetensors from HF)."""
    return _start_model_job('vllm', params)


def start_lmstudio_model_job(params):
    """Start an LM Studio model download job (GGUF from HF)."""
    return _start_model_job('lmstudio', params)


def start_llamacpp_model_job(params):
    """Start a llama.cpp model download job (GGUF from HF → ~/models/gguf,
    the dir llama.cpp's model scan reads)."""
    return _start_model_job('llamacpp', params)


def start_unsloth_model_job(params):
    """Unsloth card: download a GGUF from the LIVE Unsloth HF catalog into
    ~/models/gguf — the scan dir the Unsloth GGUF picker also reads, so the
    model is immediately servable. repo/file are validated against the
    catalog, so arbitrary repos can't be injected."""
    return _start_model_job('unsloth', params)


def start_ollama_model_job(params):
    """Start an Ollama model pull job (ollama pull hf.co/<repo>:<QUANT>)."""
    return _start_model_job('ollama', params)


# Paiton slug -> cache dir(s) under the plugin's model-cache, mirroring what
# install_paiton.sh downloads (the qwen38 Qronos release spans three weight
# dirs). This is the curated table model deletion resolves paths from: a slug
# that isn't listed here never gets touched on disk.
PAITON_MODEL_DIRS = {
    'qwen38': {'name': 'Qwen3.8 27B (3-bit W3A4)', 'dirs': ['qwen38-nvfp4', 'qwen38-w3rot-int3', 'qwen38-dflash2']},
    'qwen38-mxfp4': {'name': 'Qwen3.8 27B (MXFP4)', 'dirs': ['qwen38-mxfp4']},
    'gpt-oss-20b': {'name': 'GPT-OSS 20B', 'dirs': ['gpt-oss-20b']},
    'minicpm5-2b': {'name': 'MiniCPM5 2B', 'dirs': ['minicpm5-2b']},
    'ornith-1.5': {'name': 'Ornith 1.5 35B', 'dirs': ['ornith-1.5']},
    'qwen3-coder-30b': {'name': 'Qwen3-Coder 30B', 'dirs': ['qwen3-coder-30b']},
    'qwen38-neo-coder': {'name': 'Qwen3.8 NEO CODER MAX', 'dirs': ['qwen38-neo-coder']},
}


def check_model_download_status(models, kind='vllm'):
    """Check download status for a list of models. Adds 'downloaded' (bool) and
    'download_pct' (0-100) to each model dict.
    
    For vllm: checks if the HF repo directory exists in ~/.cache/huggingface/hub/
    For lmstudio: checks if the GGUF file exists in LM Studio's model directory
    For llamacpp: the GGUF file under gguf_dirs (~/models/gguf)
    For ollama: the repo appears in `ollama list` as hf.co/<repo>
    For paiton: checks if the model cache directories exist in the Paiton plugin
    """
    import os
    import glob
    hf_hub = os.path.expanduser('~/.cache/huggingface/hub')
    lms_models_dir = os.path.expanduser('~/.lmstudio/models')
    paiton_cache = os.path.expanduser('~/paiton-vllm-plugin/model-cache')
    ollama_names = None  # `ollama list` output, fetched once per call

    # For llama.cpp: ONE pruned walk of the GGUF roots per call, reused by
    # every curated model. A per-model recursive glob across mounted drives
    # (which can hold hundreds of GB) made this endpoint take minutes.
    gguf_index: set = set()
    gguf_dir_index: set = set()
    if kind in ('llamacpp', 'unsloth'):
        from loaders.base import gguf_scan_roots, MODEL_MAP_SKIP_DIRS
        _gguf_roots = gguf_scan_roots() or [os.path.expanduser('~/models/gguf')]
        for _root in _gguf_roots:
            for dirpath, dirnames, filenames in os.walk(_root, topdown=True):
                dirnames[:] = [d for d in dirnames
                               if d.lower() not in MODEL_MAP_SKIP_DIRS and not d.startswith('.')]
                for f in filenames:
                    if f.lower().endswith(('.gguf', '.safetensors')):
                        gguf_index.add(f)
                for d in dirnames:
                    gguf_dir_index.add(d)
    
    for m in models:
        repo = m.get('repo', '')
        slug = m.get('slug', '')
        
        if kind == 'vllm':
            # (1) where the manager's downloader wrote it. A finished
            # --local-dir download has its weights at the top level of the
            # dir; an interrupted one keeps partials under
            # .cache/huggingface inside that dir, so a half-download is not
            # called done.
            dl = model_download_dir('vllm', slug)
            if dl is not None and (any(dl.glob('*.safetensors'))
                                   or (dl / 'config.json').is_file()):
                m['downloaded'] = True
                m['download_pct'] = 100
                continue
            # (2) HF cache structure, for models pulled outside the manager:
            # models--{org}--{repo}/snapshots/
            # e.g. "Qwen/Qwen3.5-9B" -> "models--Qwen--Qwen3.5-9B"
            repo_dir = os.path.join(hf_hub, f'models--{repo.replace("/", "--")}')
            if os.path.exists(repo_dir):
                # Check if there are actual files in the snapshot
                snapshots = os.path.join(repo_dir, 'snapshots')
                if os.path.exists(snapshots):
                    # Count files in all snapshots
                    total_files = 0
                    for snap in os.listdir(snapshots):
                        snap_path = os.path.join(snapshots, snap)
                        if os.path.isdir(snap_path):
                            for f in os.listdir(snap_path):
                                if os.path.isfile(os.path.join(snap_path, f)):
                                    total_files += 1
                    if total_files > 0:
                        m['downloaded'] = True
                        m['download_pct'] = 100
                        continue
                # Directory exists but no files — partial download
                m['downloaded'] = False
                m['download_pct'] = 0
            else:
                m['downloaded'] = False
                m['download_pct'] = 0
        elif kind == 'lmstudio':
            # Check if the GGUF file exists in LM Studio's model directory.
            # LM Studio may use a different org name than the HF repo, so
            # search all subdirectories for the filename.
            file = m.get('file', '')
            if file:
                # (1) where the manager's downloader wrote it — one level:
                # ~/.lmstudio/models/<slug>/<file>. The two-level search below
                # never matched that, so an LM Studio model the card itself
                # downloaded stayed marked "not downloaded".
                found = False
                dl = model_download_dir('lmstudio', slug)
                if dl is not None:
                    found = (any(p.is_file() for p in dl.glob(file))
                             if '*' in file else (dl / file).is_file())
                # (2) a model LM Studio imported itself: org/repo/file, two
                # levels deep under ~/.lmstudio/models/
                if not found and os.path.exists(lms_models_dir):
                    found = bool(glob.glob(os.path.join(lms_models_dir, '*', '*', file)))
                m['downloaded'] = found
                m['download_pct'] = 100 if found else 0
            else:
                # No specific file — check if the repo directory exists anywhere
                org, _, repo_name = repo.partition('/')
                found = False
                dl = model_download_dir('lmstudio', slug)
                if dl is not None and dl.is_dir():
                    found = True
                elif os.path.exists(lms_models_dir):
                    # Search for the repo directory in all subdirectories
                    pattern = os.path.join(lms_models_dir, '*', repo_name)
                    matches = glob.glob(pattern)
                    found = len(matches) > 0
                m['downloaded'] = found
                m['download_pct'] = 100 if found else 0
        elif kind in ('llamacpp', 'unsloth'):
            # llama.cpp scans gguf_dirs + scanned drive mounts; the downloader
            # puts the file at <root>/<slug>/<file>. Match against the index
            # built once above (wildcard file names fnmatch against it).
            # Unsloth entries come from the live catalog: flat repos match by
            # file name, quant-subfolder repos (file = 'UD-IQ4_XS/model.gguf')
            # match by the slug directory the downloader created.
            file = m.get('file', '')
            found = False
            if file:
                base = file.rsplit('/', 1)[-1]
                if any(ch in file for ch in '*?['):
                    import fnmatch
                    found = any(fnmatch.fnmatch(n, file) for n in gguf_index)
                else:
                    found = file in gguf_index or base in gguf_index
                if not found and slug:
                    found = slug in gguf_dir_index
            else:
                _org, _, repo_name = repo.partition('/')
                found = bool(repo_name) and repo_name in gguf_dir_index
            m['downloaded'] = found
            m['download_pct'] = 100 if found else 0
        elif kind == 'ollama':
            # Ollama owns its own blob store — a model pulled from HF shows up
            # in `ollama list` as hf.co/<repo>[:tag]. One `ollama list` per call.
            if ollama_names is None:
                try:
                    ollama_names = subprocess.run(
                        ['ollama', 'list'], capture_output=True, text=True,
                        timeout=10).stdout.lower()
                except Exception:
                    ollama_names = ''
            found = bool(repo) and f'hf.co/{repo.lower()}' in ollama_names
            m['downloaded'] = found
            m['download_pct'] = 100 if found else 0
        elif kind == 'paiton':
            # Paiton models are stored in ~/paiton-vllm-plugin/model-cache/
            # in the dirs PAITON_MODEL_DIRS lists for the slug (unknown slugs
            # fall back to a dir of the slug's own name, like the repo's
            # launchers do).
            slug = m.get('slug', '')
            found = False
            if os.path.exists(paiton_cache) and slug:
                dir_names = PAITON_MODEL_DIRS.get(slug, {}).get('dirs') or [slug]
                for dir_name in dir_names:
                    dir_path = os.path.join(paiton_cache, dir_name)
                    if os.path.exists(dir_path) and any(os.path.isfile(os.path.join(dir_path, f)) for f in os.listdir(dir_path)):
                        found = True
                        break
            m['downloaded'] = found
            m['download_pct'] = 100 if found else 0

    # Every catalog entry carries an HF 'repo' — expose the model page so the
    # card can link out (users verify weights/quant before downloading).
    for m in models:
        if not m.get('url') and m.get('repo'):
            m['url'] = f"https://huggingface.co/{m['repo']}"
    return models


# ---------------------------------------------------------------- ComfyUI models
# Curated "Download model" catalog for the ComfyUI installer card, same shape
# as the other backend downloaders (picker + chips + installed check + delete).
# Only repos verified public (or auto-gated with a free license) on Hugging
# Face; each entry lists the exact files ComfyUI's workflows expect, mapped to
# the subfolder of <comfy>/models/ they belong in (dest may rename a file —
# Stable Audio's model.safetensors is saved as stable_audio_open_1.0.safetensors).
# files: [repo, path-in-repo, dest-relative-to-models/]. Sizes are HF file
# sizes (GB). 'alt_installed': extra filenames that also count as installed
# (older repack names already on disk).
COMFY_MODELS = {
    # ---- Photo -------------------------------------------------------------
    'z-image-turbo': {
        'name': 'Z-Image Turbo (base)', 'family': 'Z-Image', 'kind': 'image',
        'size': '20.7 GB',
        'note': 'Fast 6B photo model (Tongyi), bf16 + text encoder + VAE',
        'files': [
            ['Comfy-Org/z_image_turbo', 'split_files/diffusion_models/z_image_turbo_bf16.safetensors', 'diffusion_models/z_image_turbo_bf16.safetensors'],
            ['Comfy-Org/z_image_turbo', 'split_files/text_encoders/qwen_3_4b.safetensors', 'text_encoders/qwen_3_4b.safetensors'],
            ['Comfy-Org/z_image_turbo', 'split_files/vae/ae.safetensors', 'vae/ae.safetensors'],
        ],
    },
    'z-image-turbo-int8': {
        'name': 'Z-Image Turbo INT8 (quant)', 'family': 'Z-Image', 'kind': 'image',
        'size': '6.2 GB',
        'note': 'int8_convrot quant — fits small GPUs, same 8-step turbo',
        'files': [
            ['Comfy-Org/z_image_turbo', 'split_files/diffusion_models/z_image_turbo_int8_convrot.safetensors', 'diffusion_models/z_image_turbo_int8_convrot.safetensors'],
        ],
    },
    'qwen-image-2512-fp8': {
        'name': 'Qwen-Image 2512 FP8', 'family': 'Qwen-Image', 'kind': 'image',
        'size': '30.1 GB',
        'note': 'Latest Qwen-Image revision, fp8_scaled + Qwen2.5-VL TE + VAE',
        'files': [
            ['Comfy-Org/Qwen-Image_ComfyUI', 'split_files/diffusion_models/qwen_image_2512_fp8_e4m3fn.safetensors', 'diffusion_models/qwen_image_2512_fp8_e4m3fn.safetensors'],
            ['Comfy-Org/Qwen-Image_ComfyUI', 'split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors', 'text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors'],
            ['Comfy-Org/Qwen-Image_ComfyUI', 'split_files/vae/qwen_image_vae.safetensors', 'vae/qwen_image_vae.safetensors'],
        ],
    },
    'qwen-image-gguf-q4km': {
        'name': 'Qwen-Image GGUF Q4_K_M (quant)', 'family': 'Qwen-Image', 'kind': 'image',
        'size': '13.1 GB',
        'note': 'city96 GGUF quant — Q5_K_M/Q6_K also in the repo',
        'files': [
            ['city96/Qwen-Image-gguf', 'qwen-image-Q4_K_M.gguf', 'diffusion_models/qwen-image-Q4_K_M.gguf'],
        ],
    },
    'qwen-image-lightning-4step': {
        'name': 'Qwen-Image Lightning 4-step (turbo LoRA)', 'family': 'Qwen-Image', 'kind': 'image',
        'size': '0.9 GB',
        'note': 'lightx2v V2 LoRA — 4-step fast sampling on top of Qwen-Image',
        'files': [
            ['lightx2v/Qwen-Image-Lightning', 'Qwen-Image-Lightning-4steps-V2.0-bf16.safetensors', 'loras/Qwen-Image-Lightning-4steps-V2.0-bf16.safetensors'],
        ],
    },
    'sd35-large-fp8': {
        'name': 'SD 3.5 Large FP8', 'family': 'Stable Diffusion', 'kind': 'image',
        'size': '7.8 GB',
        'note': 'fp8_scaled checkpoint + clip_l/clip_g/t5xxl text encoders',
        'files': [
            ['Comfy-Org/stable-diffusion-3.5-fp8', 'sd3.5_large_fp8_scaled.safetensors', 'checkpoints/sd3.5_large_fp8_scaled.safetensors'],
            ['Comfy-Org/stable-diffusion-3.5-fp8', 'text_encoders/clip_l.safetensors', 'text_encoders/clip_l.safetensors'],
            ['Comfy-Org/stable-diffusion-3.5-fp8', 'text_encoders/clip_g.safetensors', 'text_encoders/clip_g.safetensors'],
            ['Comfy-Org/stable-diffusion-3.5-fp8', 'text_encoders/t5xxl_fp8_e4m3fn_scaled.safetensors', 'text_encoders/t5xxl_fp8_e4m3fn_scaled.safetensors'],
        ],
    },
    'hidream-i1-fp8': {
        'name': 'HiDream-I1 Fast + Full (FP8)', 'family': 'HiDream', 'kind': 'image',
        'size': '36.6 GB',
        'note': 'fast (4-step) and full variants + HiDream text encoders',
        'files': [
            ['Comfy-Org/HiDream-I1_ComfyUI', 'split_files/diffusion_models/hidream_i1_fast_fp8.safetensors', 'diffusion_models/hidream_i1_fast_fp8.safetensors'],
            ['Comfy-Org/HiDream-I1_ComfyUI', 'split_files/diffusion_models/hidream_i1_full_fp8.safetensors', 'diffusion_models/hidream_i1_full_fp8.safetensors'],
            ['Comfy-Org/HiDream-I1_ComfyUI', 'split_files/text_encoders/clip_l_hidream.safetensors', 'text_encoders/clip_l_hidream.safetensors'],
            ['Comfy-Org/HiDream-I1_ComfyUI', 'split_files/text_encoders/clip_g_hidream.safetensors', 'text_encoders/clip_g_hidream.safetensors'],
        ],
    },
    'flux1-dev-gguf-q8': {
        'name': 'FLUX.1-dev GGUF Q8_0 (quant)', 'family': 'FLUX', 'kind': 'image',
        'size': '12.7 GB',
        'note': 'city96 GGUF (Q4–Q8 ladder). Needs clip_l + t5xxl TE + ae VAE (SD3.5 entry ships them)',
        'files': [
            ['city96/FLUX.1-dev-gguf', 'flux1-dev-Q8_0.gguf', 'diffusion_models/flux1-dev-Q8_0.gguf'],
        ],
    },
    'seedvr2-3b': {
        'name': 'SeedVR2 3B (photo restore/upscale)', 'family': 'SeedVR2', 'kind': 'image',
        'size': '3.9 GB',
        'note': 'int8_convrot video/photo restorer (fp16/fp8/mxfp8 also in repo)',
        'files': [
            ['Comfy-Org/SeedVR2', 'diffusion_models/seedvr2_3b_int8_convrot.safetensors', 'diffusion_models/seedvr2_3b_int8_convrot.safetensors'],
        ],
        'alt_installed': ['seedvr2_ema_3b_fp16.safetensors'],
    },
    # ---- Video -------------------------------------------------------------
    'wan22-ti2v-5b': {
        'name': 'Wan 2.2 TI2V 5B', 'family': 'Wan 2.2', 'kind': 'video',
        'size': '11.4 GB',
        'note': 'Text+image-to-video 5B + Wan2.2 VAE — best small-GPU pick',
        'files': [
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/diffusion_models/wan2.2_ti2v_5B_fp16.safetensors', 'diffusion_models/wan2.2_ti2v_5B_fp16.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/vae/wan2.2_vae.safetensors', 'vae/wan2.2_vae.safetensors'],
        ],
    },
    'wan22-t2v-14b-fp8': {
        'name': 'Wan 2.2 T2V 14B FP8 (quant)', 'family': 'Wan 2.2', 'kind': 'video',
        'size': '30.0 GB',
        'note': 'high+low noise expert pair, fp8_scaled (fp16 variants in repo)',
        'files': [
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/diffusion_models/wan2.2_t2v_high_noise_14B_fp8_scaled.safetensors', 'diffusion_models/wan2.2_t2v_high_noise_14B_fp8_scaled.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/diffusion_models/wan2.2_t2v_low_noise_14B_fp8_scaled.safetensors', 'diffusion_models/wan2.2_t2v_low_noise_14B_fp8_scaled.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/vae/wan2.2_vae.safetensors', 'vae/wan2.2_vae.safetensors'],
        ],
    },
    'wan22-i2v-14b-fp8': {
        'name': 'Wan 2.2 I2V 14B FP8 (quant)', 'family': 'Wan 2.2', 'kind': 'video',
        'size': '30.0 GB',
        'note': 'Image-to-video A14B expert pair, fp8_scaled',
        'files': [
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/diffusion_models/wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors', 'diffusion_models/wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/diffusion_models/wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors', 'diffusion_models/wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/vae/wan2.2_vae.safetensors', 'vae/wan2.2_vae.safetensors'],
        ],
    },
    'wan22-lightning-loras': {
        'name': 'Wan 2.2 Lightning 4-step LoRAs (turbo)', 'family': 'Wan 2.2', 'kind': 'video',
        'size': '2.5 GB',
        'note': 'lightx2v v1.1 high+low LoRAs — 4-step T2V sampling',
        'files': [
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/loras/wan2.2_t2v_lightx2v_4steps_lora_v1.1_high_noise.safetensors', 'loras/wan2.2_t2v_lightx2v_4steps_lora_v1.1_high_noise.safetensors'],
            ['Comfy-Org/Wan_2.2_ComfyUI_Repackaged', 'split_files/loras/wan2.2_t2v_lightx2v_4steps_lora_v1.1_low_noise.safetensors', 'loras/wan2.2_t2v_lightx2v_4steps_lora_v1.1_low_noise.safetensors'],
        ],
    },
    'hunyuan15-t2v-fp8': {
        'name': 'HunyuanVideo 1.5 480p T2V FP8', 'family': 'HunyuanVideo', 'kind': 'video',
        'size': '17.7 GB',
        'note': 'CFG-distilled (fast) fp8_scaled + Qwen2.5-VL text encoder',
        'files': [
            ['Comfy-Org/HunyuanVideo_1.5_repackaged', 'split_files/diffusion_models/hunyuanvideo1.5_480p_t2v_cfg_distilled_fp8_scaled.safetensors', 'diffusion_models/hunyuanvideo1.5_480p_t2v_cfg_distilled_fp8_scaled.safetensors'],
            ['Comfy-Org/HunyuanVideo_1.5_repackaged', 'split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors', 'text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors'],
        ],
    },
    'hunyuan15-i2v-distill-fp8': {
        'name': 'HunyuanVideo 1.5 I2V step-distilled FP8 (fast)', 'family': 'HunyuanVideo', 'kind': 'video',
        'size': '18.6 GB',
        'note': 'step-distilled image-to-video + sigclip vision encoder',
        'files': [
            ['Comfy-Org/HunyuanVideo_1.5_repackaged', 'split_files/diffusion_models/hunyuanvideo1.5_480p_i2v_step_distilled_fp8_scaled.safetensors', 'diffusion_models/hunyuanvideo1.5_480p_i2v_step_distilled_fp8_scaled.safetensors'],
            ['Comfy-Org/HunyuanVideo_1.5_repackaged', 'split_files/clip_vision/sigclip_vision_patch14_384.safetensors', 'clip_vision/sigclip_vision_patch14_384.safetensors'],
        ],
    },
    'ltx-2-dev-fp4': {
        'name': 'LTX-2 19B dev FP4 (quant)', 'family': 'LTX-2', 'kind': 'video',
        'size': '30.3 GB',
        'note': 'Lightricks audio+video model, fp4 checkpoint + Gemma-3 TE (fp8/distilled also in repo)',
        'files': [
            ['Lightricks/LTX-2', 'ltx-2-19b-dev-fp4.safetensors', 'checkpoints/ltx-2-19b-dev-fp4.safetensors'],
            ['Comfy-Org/LTX-2', 'split_files/text_encoders/gemma_3_12B_it_fp8_scaled.safetensors', 'text_encoders/gemma_3_12B_it_fp8_scaled.safetensors'],
        ],
    },
    # ---- Video — MiniMax H3 (native ComfyUI support, official Comfy-Org repo)
    # The official t2v/i2v/r2v templates need FL2VA or REF2VA + the Qwen3-VL
    # text encoder + the video+audio VAEs; the shared parts are separate
    # entries so the quants/turbo LoRAs can swap in without re-fetching them.
    'minimax-h3-fl2va': {
        'name': 'MiniMax H3 FL2VA INT8 (T2V/I2V)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '21.0 GB',
        'note': 'official template default · needs TE + VAE entries below',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors', 'diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors'],
        ],
    },
    'minimax-h3-fl2va-w6a8': {
        'name': 'MiniMax H3 FL2VA W6A8 (T2V/I2V, quant)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '16.0 GB',
        'note': 'smallest INT8 path — lowest-VRAM H3 option',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'diffusion_models/minimax_h3_fl2va_pruned_w6a8.safetensors', 'diffusion_models/minimax_h3_fl2va_pruned_w6a8.safetensors'],
        ],
    },
    'minimax-h3-fl2va-fp8': {
        'name': 'MiniMax H3 FL2VA FP8 (T2V/I2V, quant)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '21.0 GB',
        'note': 'fp8_scaled variant',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'diffusion_models/minimax_h3_fl2va_pruned_fp8_scaled.safetensors', 'diffusion_models/minimax_h3_fl2va_pruned_fp8_scaled.safetensors'],
        ],
    },
    'minimax-h3-ref2va': {
        'name': 'MiniMax H3 REF2VA INT8 (R2V)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '21.0 GB',
        'note': 'reference-to-video · needs TE + VAE entries below',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors', 'diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors'],
        ],
    },
    'minimax-h3-ref2va-w6a8': {
        'name': 'MiniMax H3 REF2VA W6A8 (R2V, quant)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '16.0 GB',
        'note': 'smallest INT8 path — lowest-VRAM H3 option',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'diffusion_models/minimax_h3_ref2va_pruned_w6a8.safetensors', 'diffusion_models/minimax_h3_ref2va_pruned_w6a8.safetensors'],
        ],
    },
    'minimax-h3-te': {
        'name': 'MiniMax H3 Text Encoder (Qwen3-VL 32B NVFP4)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '15.7 GB',
        'note': 'required by every H3 workflow (int8/bf16 variants in repo)',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors', 'text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors'],
        ],
    },
    'minimax-h3-vae': {
        'name': 'MiniMax H3 VAEs (video + audio)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '3.4 GB',
        'note': 'required by every H3 workflow',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'vae/minimax_h3_video_vae_int8_convrot.safetensors', 'vae/minimax_h3_video_vae_int8_convrot.safetensors'],
            ['Comfy-Org/MiniMax-H3', 'vae/minimax_h3_audio_vae_fp32.safetensors', 'vae/minimax_h3_audio_vae_fp32.safetensors'],
        ],
    },
    'minimax-h3-turbo': {
        'name': 'MiniMax H3 Turbo LoRAs (4/8-step)', 'family': 'MiniMax H3', 'kind': 'video',
        'size': '6.0 GB',
        'note': 'fast/turbo sampling LoRAs for FL2V + REF2V',
        'files': [
            ['Comfy-Org/MiniMax-H3', 'loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors', 'loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors'],
            ['Comfy-Org/MiniMax-H3', 'loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors', 'loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors'],
            ['Comfy-Org/MiniMax-H3', 'loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors', 'loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors'],
        ],
    },
    # ---- Audio -------------------------------------------------------------
    'ace-step-v135': {
        'name': 'ACE-Step v1.3.5b (music)', 'family': 'ACE-Step', 'kind': 'audio',
        'size': '7.7 GB',
        'note': 'All-in-one music generation checkpoint',
        'files': [
            ['Comfy-Org/ACE-Step_ComfyUI_repackaged', 'all_in_one/ace_step_v1_3.5b.safetensors', 'checkpoints/ace_step_v1_3.5b.safetensors'],
        ],
    },
    'stable-audio-open-10': {
        'name': 'Stable Audio Open 1.0 (SFX/music)', 'family': 'Stable Audio', 'kind': 'audio',
        'size': '5.7 GB',
        'note': 'Free-license gated repo — auto-approved with your HF token',
        'files': [
            ['stabilityai/stable-audio-open-1.0', 'model.safetensors', 'checkpoints/stable_audio_open_1.0.safetensors'],
            ['google-t5/t5-base', 'model.safetensors', 'text_encoders/t5_base.safetensors'],
        ],
    },
    'qwen3-tts-voicedesign': {
        'name': 'Qwen3-TTS 1.7B VoiceDesign', 'family': 'Qwen3-TTS', 'kind': 'audio',
        'size': '4.5 GB',
        'note': 'Voice-design TTS (model + speech tokenizer)',
        'files': [
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'model.safetensors', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/model.safetensors'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'config.json', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/config.json'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'generation_config.json', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/generation_config.json'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'tokenizer_config.json', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/tokenizer_config.json'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'vocab.json', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/vocab.json'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'merges.txt', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/merges.txt'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'speech_tokenizer/model.safetensors', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/speech_tokenizer/model.safetensors'],
            ['Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign', 'speech_tokenizer/config.json', 'Qwen3-TTS/Qwen3-TTS-12Hz-1.7B-VoiceDesign/speech_tokenizer/config.json'],
        ],
    },
    'f5-tts-v1': {
        'name': 'F5-TTS v1 Base (voice clone TTS)', 'family': 'F5-TTS', 'kind': 'audio',
        'size': '1.4 GB',
        'note': 'Reference-audio voice cloning model + vocab',
        'files': [
            ['SWivid/F5-TTS', 'F5TTS_v1_Base/model_1250000.safetensors', 'tts/f5-tts/model_1250000.safetensors'],
            ['SWivid/F5-TTS', 'F5TTS_v1_Base/vocab.txt', 'tts/f5-tts/vocab.txt'],
        ],
    },
    'kokoro-82m': {
        'name': 'Kokoro-82M TTS', 'family': 'Kokoro', 'kind': 'audio',
        'size': '~1 GB',
        'note': 'Tiny high-quality TTS (weights + voice packs)',
        'files': [
            ['hexgrad/Kokoro-82M', 'kokoro-v1_0.pth', 'tts/kokoro/kokoro-v1_0.pth'],
            ['hexgrad/Kokoro-82M', 'config.json', 'tts/kokoro/config.json'],
            ['hexgrad/Kokoro-82M', 'voices/af_bella.pt', 'tts/kokoro/voices/af_bella.pt'],
        ],
    },
}

# ---------------------------------------------------------------------------
# Media backends (the media card's dropdown + Backend Installers).
#
# These are the image/video/music generation suites that live alongside
# ComfyUI: each installs with its own script, exposes a web UI on a fixed
# port (or none at all — Fugue is a desktop Qt app, DiffRhythm CLI scripts),
# and keeps its models under a per-backend directory. The media card's
# dropdown lists the installed ones, the sidebar shows an amber "Media"
# chat button per installed backend that opens the UI port, and the
# installer cards download models in the exact same catalog format as the
# ComfyUI card ({'files': [[repo, path-in-repo, dest]]}).
# ---------------------------------------------------------------------------

MEDIA_BACKENDS = {
    'invokeai': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'partial'},
        'name': 'InvokeAI', 'kind': 'image',
        'url': 'https://github.com/invoke-ai/InvokeAI',
        'dir': '~/invokeai', 'port': 9090, 'ui': True,
        'note': 'Node-graph image suite (SDXL, FLUX, LoRAs). Web UI on :9090.',
    },
    'wangp': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'no', 'cpu': 'no'},
        'name': 'WanGP', 'kind': 'video',
        'url': 'https://github.com/deepbeepmeep/WanGP',
        'dir': '~/WanGP', 'port': 7860, 'ui': True,
        'note': 'Wan 2.2 video/image/audio in one Gradio app, quantized for '
                'low-VRAM GPUs. Web UI on :7860.',
    },
    'fugue': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'partial'},
        'name': 'Fugue', 'kind': 'video/image/audio',
        'url': 'https://github.com/bmaltais/fugue',
        'dir': '~/fugue', 'port': None, 'ui': False,
        'note': 'Node-based image/video/song workflows — desktop Qt app, '
                'no web UI port (launch it from its card).',
    },
    'localai': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'yes'},
        'name': 'LocalAI', 'kind': 'llm',
        'url': 'https://localai.io',
        'dir': '~/localai', 'port': 8081, 'ui': True,
        'note': 'OpenAI-compatible all-rounder — LLMs, whisper, TTS and '
                'diffusion from its model gallery. Web UI on :8081.',
    },
    'litellm': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'yes'},
        'name': 'LiteLLM Gateway', 'kind': 'llm',
        'url': 'https://github.com/BerriAI/litellm',
        'dir': '~/litellm', 'port': 4000, 'ui': True,
        'note': 'One OpenAI-compatible URL in front of every Manager service '
                'and cloud endpoint: local-first routing, cloud fallback, and '
                '/v1/messages + /v1/responses translation. On :4000. Uses the '
                'Manager-managed venv, or discovers a downloaded '
                'litellm[proxy] on your PATH.',
    },
    'acestep': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'partial', 'cpu': 'partial'},
        'name': 'ACE-Step', 'kind': 'audio',
        'url': 'https://github.com/ACE-Music/ACE-Step-1.5',
        'dir': '~/ACE-Step-1.5', 'port': 7865, 'ui': True,
        'note': 'Full songs with vocals and lyrics (Suno-class, Apache-2.0). '
                'Gradio UI on :7865.',
    },
    'diffrhythm': {
        'gpus': {'nvidia': 'yes', 'amd': 'partial', 'intel': 'no', 'cpu': 'partial'},
        'name': 'DiffRhythm', 'kind': 'audio',
        'url': 'https://github.com/ASLP-lab/DiffRhythm',
        'dir': '~/DiffRhythm', 'port': None, 'ui': False,
        'note': 'Full-length song generation — inference scripts only, no '
                'web UI yet (needs system espeak-ng for lyrics).',
    },
    'musicgpt': {
        'gpus': {'nvidia': 'yes', 'amd': 'no', 'intel': 'no', 'cpu': 'yes'},
        'name': 'MusicGPT', 'kind': 'audio',
        'url': 'https://github.com/gabotechs/MusicGPT',
        'dir': '~/musicgpt', 'port': 8642, 'ui': True,
        'note': 'Rust MusicGen chat UI — no Python. Web UI on :8642.',
    },
    'sglang': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'partial'},
        'name': 'SGLang', 'kind': 'llm', 'llm': True,
        'url': 'https://github.com/sgl-project/sglang',
        'dir': '~/sglang', 'port': 30000, 'ui': True,
        'note': 'Fast vLLM-rival OpenAI server. Web UI/API on :30000.',
    },
    'tensorrt': {
        'gpus': {'nvidia': 'yes', 'amd': 'no', 'intel': 'no', 'cpu': 'no'},
        'name': 'TensorRT-LLM', 'kind': 'llm', 'llm': True,
        'url': 'https://github.com/NVIDIA/TensorRT-LLM',
        'dir': '~/tensorrt', 'port': 8010, 'ui': False,
        'note': 'NVIDIA-only compiled inference server (trtllm-serve). '
                'No web UI — OpenAI API on :8010.',
    },
    'koboldcpp': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'yes'},
        'name': 'KoboldCpp', 'kind': 'llm/image/story', 'llm': True,
        'url': 'https://github.com/LostRuins/koboldcpp',
        'dir': '~/koboldcpp', 'port': 5001, 'ui': True,
        'note': 'One-binary GGUF server (story UI + OpenAI API). Web UI on :5001.',
    },
    'llamafile': {
        'gpus': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes', 'cpu': 'yes'},
        'name': 'Llamafile', 'kind': 'llm', 'llm': True,
        'url': 'https://github.com/mozilla-ai/llamafile',
        'dir': '~/llamafile', 'port': 8090, 'ui': True,
        # The universal llamafile is an APE binary: without a binfmt APE handler
        # the kernel hands its MZ header to Wine (the user saw a Wine/.NET install
        # prompt, then nothing). Native-asset download is the real fix; labeled
        # Experimental until then.
        'experimental': True,
        'note': 'Single-file llama.cpp bundle (all GPU backends included). '
                'Web UI on :8090.',
    },
    'basalt': {
        'gpus': {'nvidia': 'yes', 'amd': 'no', 'intel': 'no', 'cpu': 'no'},
        'name': 'Basalt', 'kind': 'llm', 'llm': True,
        'url': 'https://github.com/jesdga95/basalt',
        'dir': '~/basalt', 'port': 8085, 'ui': True,
        'note': 'Blackwell-only engine (RTX 50-series / sm_120, CUDA 13) '
                'for Qwen3.8-27B / Flash-Next .basalt packs, experts '
                'offloaded to RAM. Web UI on :8085.',
    },
}

# Model catalog per media backend — same entry format as COMFY_MODELS. A
# 'files' entry is [[repo, path-in-repo, dest-relative-to-models-dir]];
# when path-in-repo is a directory (no file extension) the whole repo
# subfolder is fetched. A 'gallery' entry installs through the backend's
# own installer CLI (LocalAI model gallery). 'managed': False entries are
# listed for information — the app fetches them itself on first run.
MEDIA_MODELS = {
    'invokeai': {
        'sdxl-base': {
            'name': 'SDXL Base 1.0', 'family': 'Stable Diffusion', 'kind': 'image',
            'size': '6.9 GB',
            'note': 'the classic photo model — InvokeAI fills text encoder/VAE itself',
            'files': [
                ['stabilityai/stable-diffusion-xl-base-1.0', 'sd_xl_base_1.0.safetensors', 'default/sd_xl_base_1.0.safetensors'],
            ],
        },
        'juggernaut-xl-v9': {
            'name': 'Juggernaut XL v9 (photo)', 'family': 'Stable Diffusion', 'kind': 'image',
            'size': '6.9 GB',
            'note': 'photoreal SDXL checkpoint, RunDiffusion v9 SuperFast',
            'files': [
                ['RunDiffusion/Juggernaut-XL-v9', 'RunDiffusion-XL_v9_SuperFast_32000.safetensors', 'default/RunDiffusion-XL_v9_SuperFast_32000.safetensors'],
            ],
        },
        'flux-schnell': {
            'name': 'FLUX.1 schnell', 'family': 'FLUX', 'kind': 'image',
            'size': '24.1 GB',
            'note': 'Apache FLUX with VAE — InvokeAI imports both',
            'files': [
                ['black-forest-labs/FLUX.1-schnell', 'flux1-schnell.safetensors', 'default/flux1-schnell.safetensors'],
                ['black-forest-labs/FLUX.1-schnell', 'ae.safetensors', 'vae/ae.safetensors'],
            ],
        },
        'hyper-sdxl-lora': {
            'name': 'Hyper-SDXL 8-step (turbo LoRA)', 'family': 'Stable Diffusion', 'kind': 'image',
            'size': '0.7 GB',
            'note': '8-step fast sampling for any SDXL model',
            'files': [
                ['ByteDance/Hyper-SD', 'Hyper-SDXL-8steps-lora.safetensors', 'loras/Hyper-SDXL-8steps-lora.safetensors'],
            ],
        },
    },
    'wangp': {
        'wan22-ti2v-5b-q4': {
            'name': 'Wan 2.2 TI2V 5B GGUF Q4 (video)', 'family': 'Wan', 'kind': 'video',
            'size': '4.4 GB',
            'note': 'pre-fetched MultiGPU quant — WanGP still auto-fetches '
                    'support files it needs on first run',
            'files': [
                ['QuantStack/Wan2.2-TI2V-5B-GGUF', 'wan2.2_ti2v_5B-Q4_K_S.gguf', 'Wan2.2-TI2V-5B-GGUF/wan2.2_ti2v_5B-Q4_K_S.gguf'],
            ],
        },
        'wan22-t2v-14b-q4': {
            'name': 'Wan 2.2 T2V A14B GGUF Q4 (video)', 'family': 'Wan', 'kind': 'video',
            'size': '10.9 GB',
            'note': 'high+low noise expert pair, Q4 quants',
            'files': [
                ['QuantStack/Wan2.2-T2V-A14B-GGUF', 'wan2.2_t2v_high_noise_14B-Q4_K_S.gguf', 'Wan2.2-T2V-A14B-GGUF/wan2.2_t2v_high_noise_14B-Q4_K_S.gguf'],
                ['QuantStack/Wan2.2-T2V-A14B-GGUF', 'wan2.2_t2v_low_noise_14B-Q4_K_S.gguf', 'Wan2.2-T2V-A14B-GGUF/wan2.2_t2v_low_noise_14B-Q4_K_S.gguf'],
            ],
        },
        'wan22-i2v-14b-q4': {
            'name': 'Wan 2.2 I2V A14B GGUF Q4 (video)', 'family': 'Wan', 'kind': 'video',
            'size': '10.9 GB',
            'note': 'image-to-video expert pair',
            'files': [
                ['QuantStack/Wan2.2-I2V-A14B-GGUF', 'wan2.2_i2v_high_noise_14B-Q4_K_S.gguf', 'Wan2.2-I2V-A14B-GGUF/wan2.2_i2v_high_noise_14B-Q4_K_S.gguf'],
                ['QuantStack/Wan2.2-I2V-A14B-GGUF', 'wan2.2_i2v_low_noise_14B-Q4_K_S.gguf', 'Wan2.2-I2V-A14B-GGUF/wan2.2_i2v_low_noise_14B-Q4_K_S.gguf'],
            ],
        },
    },
    'acestep': {
        'acestep-core': {
            'name': 'ACE-Step core (turbo + LM 1.7B)', 'family': 'ACE-Step', 'kind': 'audio',
            'size': '11 GB',
            'note': 'main set: DiT turbo + 5Hz LM 1.7B + VAE + Qwen3 embedding',
            'files': [
                ['ACE-Music/Ace-Step1.5', 'acestep-v15-turbo', 'acestep-v15-turbo'],
                ['ACE-Music/Ace-Step1.5', 'acestep-5Hz-lm-1.7B', 'acestep-5Hz-lm-1.7B'],
                ['ACE-Music/Ace-Step1.5', 'vae', 'vae'],
                ['ACE-Music/Ace-Step1.5', 'Qwen3-Embedding-0.6B', 'Qwen3-Embedding-0.6B'],
            ],
        },
        'acestep-v15-sft': {
            'name': 'ACE-Step v15 SFT (DiT)', 'family': 'ACE-Step', 'kind': 'audio',
            'size': '5.3 GB',
            'note': 'instruction-following variant of the DiT',
            'files': [
                ['ACE-Music/acestep-v15-sft', '', 'acestep-v15-sft'],
            ],
        },
        'acestep-lm-4b': {
            'name': 'ACE-Step 5Hz LM 4B', 'family': 'ACE-Step', 'kind': 'audio',
            'size': '8 GB',
            'note': 'bigger language model for lyrics/cover workflows',
            'files': [
                ['ACE-Music/acestep-5Hz-lm-4B', '', 'acestep-5Hz-lm-4B'],
            ],
        },
        'acestep-xl-turbo': {
            'name': 'ACE-Step XL turbo (4B DiT)', 'family': 'ACE-Step', 'kind': 'audio',
            'size': '9 GB',
            'note': 'XL DiT — best quality, needs the extra VRAM headroom',
            'files': [
                ['ACE-Music/acestep-v15-xl-turbo', '', 'acestep-v15-xl-turbo'],
            ],
        },
    },
    'localai': {
        'whisper-large': {
            'name': 'Whisper large v3 (speech-to-text)', 'family': 'LocalAI gallery', 'kind': 'audio',
            'size': '1.6 GB',
            'note': 'installed through LocalAI\'s own gallery installer',
            'gallery': 'whisper-large-q5_0',
        },
        'kokoro': {
            'name': 'Kokoro (text-to-speech)', 'family': 'LocalAI gallery', 'kind': 'audio',
            'size': '0.4 GB',
            'note': 'installed through LocalAI\'s own gallery installer',
            'gallery': 'kokoro',
        },
        'sd-1-5-ggml': {
            'name': 'Stable Diffusion 1.5 GGML (image)', 'family': 'LocalAI gallery', 'kind': 'image',
            'size': '4 GB',
            'note': 'GGML diffusion backend, installed through the gallery',
            'gallery': 'sd-1.5-ggml',
        },
    },
    'musicgpt': {
        'musicgen-small': {
            'name': 'MusicGen small', 'family': 'MusicGen', 'kind': 'audio',
            'size': '0.7 GB',
            'note': 'MusicGPT downloads this itself on first use',
            'managed': False,
        },
        'musicgen-medium': {
            'name': 'MusicGen medium', 'family': 'MusicGen', 'kind': 'audio',
            'size': '1.8 GB',
            'note': 'MusicGPT downloads this itself on first use',
            'managed': False,
        },
    },
    'fugue': {},
    'diffrhythm': {
        'diffrhythm-12': {
            'name': 'DiffRhythm v1.2 (1m35s songs)', 'family': 'DiffRhythm', 'kind': 'audio',
            'size': '2.2 GB',
            'note': 'DiT weights — pre-fetched; scripts also auto-download '
                    'them on first run',
            'files': [
                ['ASLP-lab/DiffRhythm-1_2', 'cfm_model.pt', 'DiffRhythm-1_2/cfm_model.pt'],
                ['ASLP-lab/DiffRhythm-1_2', 'config.json', 'DiffRhythm-1_2/config.json'],
            ],
        },
        'diffrhythm-12-full': {
            'name': 'DiffRhythm v1.2 full (4m45s songs)', 'family': 'DiffRhythm', 'kind': 'audio',
            'size': '2.2 GB',
            'note': 'the full-length variant',
            'files': [
                ['ASLP-lab/DiffRhythm-1_2-full', 'cfm_model.pt', 'DiffRhythm-1_2-full/cfm_model.pt'],
                ['ASLP-lab/DiffRhythm-1_2-full', 'config.json', 'DiffRhythm-1_2-full/config.json'],
            ],
        },
        'diffrhythm-vae': {
            'name': 'DiffRhythm VAE', 'family': 'DiffRhythm', 'kind': 'audio',
            'size': '0.6 GB',
            'note': 'shared audio decoder — required by every DiffRhythm model',
            'files': [
                ['ASLP-lab/DiffRhythm-vae', 'vae_model.safetensors', 'DiffRhythm-vae/vae_model.safetensors'],
                ['ASLP-lab/DiffRhythm-vae', 'vae_config.json', 'DiffRhythm-vae/vae_config.json'],
            ],
        },
    },
    'sglang': {
        'qwen4-35b-a3b-fp8': {
            'name': 'Qwen4 35B-A3B (FP8)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '~60 GB',
            'note': "official FP8 of the new Qwen4 MoE (35B/3B-active) — whole HF repo; FP8 runs natively on RDNA4 and Ada",
            'files': [['Qwen/Qwen4-35B-A3B-FP8', '', 'Qwen4-35B-A3B-FP8']],
        },
        'qwen4-35b-a3b-nvfp4': {
            'name': 'Qwen4 35B-A3B (NVFP4)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '~47 GB',
            'note': 'RadixArk ModelOpt NVFP4 — NVIDIA Blackwell (RTX 50xx) only',
            'files': [['RadixArk/Qwen4-35B-A3B-NVFP4', '', 'Qwen4-35B-A3B-NVFP4']],
        },
        'qwen4-35b-a3b': {
            'name': 'Qwen4 35B-A3B (BF16)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '~114 GB',
            'note': 'official BF16 weights — multi-GPU rigs only',
            'files': [['Qwen/Qwen4-35B-A3B', '', 'Qwen4-35B-A3B']],
        },
        'qwen3-8b': {
            'name': 'Qwen3 8B', 'family': 'Qwen3', 'kind': 'llm',
            'size': '~17 GB',
            'note': 'whole HF repo — SGLang serves it from local files',
            'files': [['Qwen/Qwen3-8B', '', 'Qwen3-8B']],
        },
        'qwen3-4b': {
            'name': 'Qwen3 4B', 'family': 'Qwen3', 'kind': 'llm',
            'size': '~8.5 GB',
            'note': 'smaller test model for SGLang',
            'files': [['Qwen/Qwen3-4B', '', 'Qwen3-4B']],
        },
        'phi-4-mini': {
            'name': 'Phi-4 Mini Instruct', 'family': 'Phi', 'kind': 'llm',
            'size': '~8 GB',
            'note': 'Microsoft 3.8B instruct, Apache-2.0',
            'files': [['microsoft/Phi-4-mini-instruct', '', 'Phi-4-mini-instruct']],
        },
    },
    'tensorrt': {
        'phi-4-mini': {
            'name': 'Phi-4 Mini Instruct', 'family': 'Phi', 'kind': 'llm',
            'size': '~8 GB',
            'note': 'trtllm-serve runs HF checkpoints directly',
            'files': [['microsoft/Phi-4-mini-instruct', '', 'Phi-4-mini-instruct']],
        },
        'qwen3-4b': {
            'name': 'Qwen3 4B', 'family': 'Qwen3', 'kind': 'llm',
            'size': '~8.5 GB',
            'note': 'whole HF repo for trtllm-serve',
            'files': [['Qwen/Qwen3-4B', '', 'Qwen3-4B']],
        },
        'qwen3-8b': {
            'name': 'Qwen3 8B', 'family': 'Qwen3', 'kind': 'llm',
            'size': '~17 GB',
            'note': 'whole HF repo for trtllm-serve',
            'files': [['Qwen/Qwen3-8B', '', 'Qwen3-8B']],
        },
    },
    'koboldcpp': {
        'qwen4-35b-a3b-q4km': {
            'name': 'Qwen4 35B-A3B (Q4_K_M, vision)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '38 GB',
            'note': "new Qwen4 MoE (35B total / 3B active); bundles the mmproj so KoboldCpp gets image input — experts offload to CPU (--n-cpu-moe) on a 32GB card",
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-Q4_K_M.gguf',
                       'Qwen4-35B-A3B-Q4_K_M.gguf'],
                      ['bartowski/Qwen4-35B-A3B-GGUF', 'mmproj-Qwen4-35B-A3B-f16.gguf',
                       'mmproj-Qwen4-35B-A3B-f16.gguf']],
        },
        'qwen4-35b-a3b-iq4xs': {
            'name': 'Qwen4 35B-A3B (IQ4_XS)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '32 GB',
            'note': '4-bit MoE quant — the best fit for a 32GB card',
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-IQ4_XS.gguf',
                       'Qwen4-35B-A3B-IQ4_XS.gguf']],
        },
        'qwen4-35b-a3b-iq3xxs': {
            'name': 'Qwen4 35B-A3B (IQ3_XXS)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '28 GB',
            'note': '3-bit MoE quant — 32GB card with context headroom',
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-IQ3_XXS.gguf',
                       'Qwen4-35B-A3B-IQ3_XXS.gguf']],
        },
        'qwen4-35b-a3b-iq2xs': {
            'name': 'Qwen4 35B-A3B (IQ2_XS)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '24 GB',
            'note': '2-bit MoE quant — runs on a 16GB card with expert offload',
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-IQ2_XS.gguf',
                       'Qwen4-35B-A3B-IQ2_XS.gguf']],
        },
        'qwen3-8b-q4': {
            'name': 'Qwen3 8B (Q4_K_M)', 'family': 'Qwen3', 'kind': 'llm',
            'size': '5.0 GB',
            'note': 'unsloth GGUF quant',
            'files': [['unsloth/Qwen3-8B-GGUF', 'Qwen3-8B-Q4_K_M.gguf',
                       'Qwen3-8B-Q4_K_M.gguf']],
        },
        'gemma-3-12b-q4': {
            'name': 'Gemma 3 12B it (Q4_K_M)', 'family': 'Gemma', 'kind': 'llm',
            'size': '7.3 GB',
            'note': 'unsloth GGUF quant',
            'files': [['unsloth/gemma-3-12b-it-GGUF', 'gemma-3-12b-it-Q4_K_M.gguf',
                       'gemma-3-12b-it-Q4_K_M.gguf']],
        },
    },
    'llamafile': {
        'qwen4-35b-a3b-q4km': {
            'name': 'Qwen4 35B-A3B (Q4_K_M)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '37 GB',
            'note': "new Qwen4 MoE (35B/3B-active) — the llamafile launcher runs plain GGUFs",
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-Q4_K_M.gguf',
                       'Qwen4-35B-A3B-Q4_K_M.gguf']],
        },
        'qwen4-35b-a3b-iq3xxs': {
            'name': 'Qwen4 35B-A3B (IQ3_XXS)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '28 GB',
            'note': '3-bit MoE quant — fits a 32GB card',
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-IQ3_XXS.gguf',
                       'Qwen4-35B-A3B-IQ3_XXS.gguf']],
        },
        'qwen4-35b-a3b-iq2xs': {
            'name': 'Qwen4 35B-A3B (IQ2_XS)', 'family': 'Qwen4 35B-A3B', 'kind': 'llm',
            'size': '24 GB',
            'note': '2-bit MoE quant — 16GB card + expert offload',
            'files': [['bartowski/Qwen4-35B-A3B-GGUF', 'Qwen4-35B-A3B-IQ2_XS.gguf',
                       'Qwen4-35B-A3B-IQ2_XS.gguf']],
        },
        'qwen3-8b-q4': {
            'name': 'Qwen3 8B (Q4_K_M)', 'family': 'Qwen3', 'kind': 'llm',
            'size': '5.0 GB',
            'note': 'unsloth GGUF quant',
            'files': [['unsloth/Qwen3-8B-GGUF', 'Qwen3-8B-Q4_K_M.gguf',
                       'Qwen3-8B-Q4_K_M.gguf']],
        },
        'gemma-3-12b-q4': {
            'name': 'Gemma 3 12B it (Q4_K_M)', 'family': 'Gemma', 'kind': 'llm',
            'size': '7.3 GB',
            'note': 'unsloth GGUF quant',
            'files': [['unsloth/gemma-3-12b-it-GGUF', 'gemma-3-12b-it-Q4_K_M.gguf',
                       'gemma-3-12b-it-Q4_K_M.gguf']],
        },
    },
    'basalt': {
        'qwen4-35b-a3b': {
            'name': 'Qwen4 35B-A3B NVFP4', 'family': 'Qwen4-35B-A3B', 'kind': 'llm',
            'size': '34.4 GB',
            'note': 'NVFP4 MoE pack — needs a Blackwell (RTX 50xx) card',
            'files': [['jesdga/Qwen4-35B-A3B-Basalt', 'Qwen4-35B-A3B-NVFP4.basalt',
                       'Qwen4-35B-A3B-NVFP4.basalt']],
        },
        'qwen38-27b-quasar': {
            'name': 'Qwen3.8-27B QUASAR NVFP4', 'family': 'Qwen3.8-27B', 'kind': 'llm',
            'size': '21.1 GB',
            'note': 'NVFP4 27B pack — fits a 32GB Blackwell card',
            'files': [['jesdga/Qwen3.8-27B-Basalt', 'Qwen3.8-27B-QUASAR-NVFP4.basalt',
                       'Qwen3.8-27B-QUASAR-NVFP4.basalt']],
        },
        'qwen38-fn-iq2xs': {
            'name': 'Qwen3.8 Flash-Next (IQ2_XS)', 'family': 'Qwen3.8-Flash-Next', 'kind': 'llm',
            'size': '79.9 GB',
            'note': 'MoE pack — experts stream from system RAM',
            'files': [['jesdga/Qwen3.8-Flash-Next-Basalt', 'Qwen3.8-FN-UD-IQ2_XS.basalt',
                       'Qwen3.8-FN-UD-IQ2_XS.basalt']],
        },
        'qwen38-fn-dq6k': {
            'name': 'Qwen3.8 Flash-Next (DQ6_K)', 'family': 'Qwen3.8-Flash-Next', 'kind': 'llm',
            'size': '131.7 GB',
            'note': 'largest Flash-Next pack — needs lots of system RAM',
            'files': [['jesdga/Qwen3.8-Flash-Next-Basalt', 'Qwen3.8-FN-NVFP4-DQ6_K.basalt',
                       'Qwen3.8-FN-NVFP4-DQ6_K.basalt']],
        },
    },
}

# ---------------------------------------------------------------------------
# GGUF/safetensors media backends reuse the curated model catalog
# (model_catalog.py) instead of hand-maintained short lists: koboldcpp,
# llamafile and LocalAI serve any GGUF natively; SGLang and TensorRT-LLM
# serve safetensors. The expansion is filtered to what the single-card rigs
# these cards target can hold (GGUF <= 40 GB, safetensors <= 64 GB) and to
# exact repo paths (multipart glob repos are skipped by the downloader).
# basalt stays vendor-pack-only on purpose — .basalt packs are its own format.

from model_catalog import LMSTUDIO_MODELS as _CAT_GGUF, VLLM_MODELS as _CAT_HF


def _cat_size_gb(entry):
    s = (entry.get('size') or '').replace('~', '').strip()
    num = ''
    for ch in s:
        if ch.isdigit() or ch == '.':
            num += ch
        elif num:
            break
    try:
        return float(num) if num else None
    except ValueError:
        return None


def _expand_media_from_catalog(slug, catalog, *, gguf, max_gb, note):
    existing = MEDIA_MODELS.setdefault(slug, {})
    seen = set()
    for _cfg in existing.values():
        for _trip in (_cfg.get('files') or []):  # ty: ignore[not-iterable]
            if isinstance(_trip, (list, tuple)) and len(_trip) >= 2:
                seen.add((_trip[0], _trip[1]))
    for m in catalog:
        gb = _cat_size_gb(m)
        if gb is None or gb > max_gb:
            continue
        if gguf:
            f = str(m.get('file') or '')
            if not f or '*' in f or not f.endswith('.gguf'):
                continue
            files = [[m['repo'], f, f]]
        else:
            files = [[m['repo'], m.get('file') or '', m['repo'].split('/')[1]]]
        if any((r, f) in seen for r, f, _d in files):
            continue
        seen.update((r, f) for r, f, _d in files)
        mid = 'cat-' + str(m.get('slug') or m['name']).lower().replace(' ', '-')
        existing[mid] = {'name': m['name'], 'family': m.get('family') or m['name'],  # ty: ignore[invalid-assignment]
                         'kind': 'llm', 'size': m.get('size') or '',
                         'note': note, 'files': files}


_expand_media_from_catalog('koboldcpp', _CAT_GGUF, gguf=True, max_gb=40,
                           note='GGUF from the curated catalog — runs natively in KoboldCpp')
_expand_media_from_catalog('llamafile', _CAT_GGUF, gguf=True, max_gb=40,
                           note='GGUF from the curated catalog — llamafile serves any GGUF')
_expand_media_from_catalog('localai', _CAT_GGUF, gguf=True, max_gb=40,
                           note='GGUF from the curated catalog — LocalAI serves any GGUF')
_expand_media_from_catalog('sglang', _CAT_HF, gguf=False, max_gb=64,
                           note='safetensors from the curated catalog — SGLang serves it directly')
_expand_media_from_catalog('tensorrt', _CAT_HF, gguf=False, max_gb=64,
                           note='safetensors from the curated catalog — needs a TRT-LLM-compatible quant')


def _expand_media_from_comfy(slug, note):
    """Image/video/audio models from the ComfyUI catalog for backends that
    consume the same single-file checkpoints (InvokeAI: diffusion only)."""
    existing = MEDIA_MODELS.setdefault(slug, {})
    seen = set()
    for _cfg in existing.values():
        for _trip in (_cfg.get('files') or []):  # ty: ignore[not-iterable]
            if isinstance(_trip, (list, tuple)) and len(_trip) >= 2:
                seen.add((_trip[0], _trip[1]))
    for k, m in COMFY_MODELS.items():
        if m.get('kind') != 'image':
            continue
        src = m['files'][0]
        if any((src[0], src[1]) == p for p in seen):
            continue
        seen.add((src[0], src[1]))
        mid = 'cat-' + k
        existing[mid] = {'name': m['name'], 'family': m['family'], 'kind': 'image',  # ty: ignore[invalid-assignment]
                         'size': m['size'], 'note': note,
                         'files': [[src[0], src[1], 'default/' + src[1].split('/')[-1]]]}


_expand_media_from_comfy('invokeai', 'checkpoint from the ComfyUI catalog — load via InvokeAI model manager')


def media_models_dir(slug, params=None):
    """Where a media backend keeps its models (created on demand)."""
    d = os.path.expanduser((params or {}).get('dir') or MEDIA_BACKENDS[slug]['dir'])
    if pc.IS_WINDOWS:
        d = os.path.normpath(d)  # '~/basalt' -> C:\Users\me\basalt, not C:\Users\me/basalt
    sub = {'invokeai': 'models', 'wangp': 'ckpt', 'acestep': 'checkpoints',
           'diffrhythm': 'checkpoints', 'localai': '', 'musicgpt': '',
           'fugue': '', 'sglang': 'models', 'tensorrt': 'models',
           'koboldcpp': 'models', 'llamafile': 'models',
           'basalt': 'models'}.get(slug, '')
    return os.path.join(d, sub) if sub else d


def media_model_launch_path(slug, model_slug):
    """Path a backend should be launched with for one catalog model."""
    cfg = MEDIA_MODELS.get(slug, {}).get(model_slug)
    if not cfg or not cfg.get('files'):
        return None
    return os.path.join(media_models_dir(slug), cfg.get('launch') or cfg['files'][-1][2])


# ---------------------------------------------------------------------------
# Media-model hub + cross-backend reuse.
#
# The REAL file always stays in the dir of the backend whose card downloaded
# it — every app reads its own models dir, so nothing upstream is disturbed.
# ~/media-models is a symlink-only tree (kind/family/file) aggregating every
# downloaded media model in one searchable place. When another backend's
# catalog wants the same file (matched by HF repo+path — real identity, not
# just filename), 'adopt' symlinks the existing file into its dir instead of
# re-downloading 10-25 GB video weights. Rebuilds prune orphans, so
# uninstalling the owning backend cleans up every consumer's stale link.
# ---------------------------------------------------------------------------

MEDIA_HUB_DIR = os.path.expanduser('~/media-models')


def _media_file_index():
    """(repo, src) -> real Path for every catalog file on disk anywhere."""
    idx = {}
    for slug in MEDIA_MODELS:
        mdir = Path(media_models_dir(slug))
        for cfg in MEDIA_MODELS[slug].values():
            for repo, src, dest in cfg.get('files', []):
                p = mdir / dest
                if p.is_file() and not p.is_symlink():
                    idx.setdefault((repo, src), p)
    return idx


def media_prune_orphan_links():
    """Drop dangling adopt-links inside backend model dirs (owner uninstalled)."""
    pruned = 0
    for slug in MEDIA_BACKENDS:
        mdir = Path(media_models_dir(slug))
        if not mdir.is_dir():
            continue
        try:
            for p in mdir.rglob('*'):
                if p.is_symlink() and not p.exists():
                    try:
                        p.unlink()
                        pruned += 1
                    except OSError:
                        pass
        except Exception:
            pass
    return pruned


# Quantization/format suffixes stripped to group model variants under one
# family folder (Qwen3.5-9B-FP8-dynamic, ...-AWQ-4bit, ...-MXFP4 -> Qwen3.5-9B).
_MODEL_QUANT_TAIL = None  # compiled lazily below


def _model_family_name(s):
    global _MODEL_QUANT_TAIL
    if _MODEL_QUANT_TAIL is None:
        import re as _re
        # No nested quantifiers: the old q[0-9]([_-][a-z0-9]+)* inside the
        # (…)+ loop backtracked exponentially on adversarial names (ReDoS).
        # Each branch now has at most one plain star over a single-char
        # class (separators INSIDE the class, plus a fixed-length lookbehind
        # so it can't end on a dash) — the old q[0-9]([_-][a-z0-9]+)*
        # inside the (…)+ loop backtracked exponentially on adversarial
        # names. The while loop below peels one tail per pass, so the outer
        # + was never load-bearing. The iq branch keeps the old tight class
        # (old iq had no separator-spanning group); only the q branch spans
        # separators, exactly like old 'Q8_0-of-00002' did.
        _MODEL_QUANT_TAIL = _re.compile(
            r'(?i)[-\s._](?:iq[0-9][0-9a-z_]*|q[0-9][0-9a-z_-]*(?<![-_])|'
            r'[0-9]+bit|awq|gptq|fp8|fp16|fp32|bf16|mxfp4|nvfp4|int4|int8|'
            r'w[0-9]a[0-9]+|mmproj|gguf|ggml|dynamic|merged|latest|main)$')
    prev = None
    while s != prev:
        prev = s
        s = _MODEL_QUANT_TAIL.sub('', s)
    return s


def _media_hub_index_scanned(hub, have_real):
    """Machine-wide view: every model the unified scan sees (configured GGUF
    dirs, LM Studio, HF cache, service model dirs...) appears under
    ~/media-models too — .gguf files as llm/<family>/<file> links, HF repo
    dirs as llm/<family>/<repo> dir links — so the hub is one browseable
    tree of every model on the box, not just installer-managed downloads.
    Strictly read-only outside the hub; deduped by realpath so a file the
    catalog already links is never double-linked (catalog links win)."""
    n = 0
    entries = []
    try:
        from loaders.base import load_platform_config, scan_all_model_dirs
        entries = scan_all_model_dirs(load_platform_config()) or []
    except Exception:
        pass
    for m in entries:
        try:
            p = m.get('path')
            if not p:
                continue
            real = Path(p)
            if real.is_symlink():
                continue
            rp = real.resolve()
            hub_rp = hub.resolve()
            if rp in have_real or rp == hub_rp or str(rp).startswith(str(hub_rp) + os.sep):
                continue
            kind = 'llm'
            if real.is_file():
                if not str(p).endswith('.gguf'):
                    continue
                fam = _model_family_name(real.stem) or 'misc'
                label = real.name
            elif real.is_dir():
                # HF repo dir ('org/model' name from the scan) or loose dir.
                repo = m.get('name') or real.name
                label = repo.split('/')[-1]
                fam = _model_family_name(label) or 'misc'
            else:
                continue
            d = hub / kind / fam
            d.mkdir(parents=True, exist_ok=True)
            link = d / label
            if link.is_symlink():
                try:
                    if Path(os.readlink(link)).resolve() == rp:
                        have_real.add(rp)
                        continue
                    link.unlink()
                except OSError:
                    continue
            elif link.exists():
                continue  # a real file/dir in the hub is never touched
            try:
                link.symlink_to(real)
                have_real.add(rp)
                n += 1
            except OSError:
                pass
        except Exception:
            pass
    return n


def media_hub_rebuild():
    """Rebuild ~/media-models as a symlink view of all downloaded media,
    plus the machine-wide model index (see _media_hub_index_scanned)."""
    hub = Path(MEDIA_HUB_DIR)
    try:
        if hub.is_symlink() or (hub.exists() and not hub.is_dir()):
            return {'success': False, 'reason': f'{hub} is not a directory'}
        hub.mkdir(parents=True, exist_ok=True)
        n = links = pruned = 0
        # Full relink pass: the hub is purely derived, so drop every existing
        # symlink (dangling OR stale-after-rename) and rebuild the view.
        # Real files/dirs a user placed in the hub are never touched.
        for p in list(hub.rglob('*')):
            if p.is_symlink():
                try:
                    p.unlink()
                    pruned += 1
                except OSError:
                    pass
        have_real = set()  # realpaths the catalog already links
        for slug, models in MEDIA_MODELS.items():
            mdir = Path(media_models_dir(slug))
            for ms, cfg in models.items():
                kind = cfg.get('kind') or 'model'
                fam = cfg.get('family') or cfg.get('name') or ms
                for _repo, _src, dest in cfg.get('files', []):
                    real = mdir / dest
                    if not real.is_file() or real.is_symlink():
                        continue
                    d = hub / kind / fam
                    d.mkdir(parents=True, exist_ok=True)
                    link = d / real.name
                    if link.is_symlink():
                        try:
                            if Path(os.readlink(link)) == real:
                                links += 1
                                have_real.add(os.path.realpath(real))
                                continue
                            link.unlink()
                        except OSError:
                            continue
                    elif link.exists():
                        continue  # a real file in the hub is never touched
                    try:
                        link.symlink_to(real)
                        have_real.add(os.path.realpath(real))
                    except OSError:
                        pass
                    n += 1
        scanned = _media_hub_index_scanned(hub, have_real)
        # Family names are derived, so a rename (regex change, file moved)
        # can leave an emptied family folder behind — drop empty dirs
        # inside the hub (it only ever holds our kind/family scaffolding).
        for d in sorted((p for p in hub.rglob('*') if p.is_dir()),
                        key=lambda p: -len(p.parts)):
            try:
                d.rmdir()  # fails harmlessly if not empty
            except OSError:
                pass
        return {'success': True, 'links': links + n + scanned, 'added': n,
                'scanned': scanned, 'pruned': pruned + media_prune_orphan_links(),
                'dir': MEDIA_HUB_DIR}
    except Exception as e:
        return {'success': False, 'reason': str(e)}


_HUB_T = [0.0]


def media_hub_rebuild_throttled(min_gap=30.0):
    import time as _t
    if _t.time() - _HUB_T[0] < min_gap:
        return None
    _HUB_T[0] = _t.time()
    return media_hub_rebuild()


def media_model_elsewhere(slug, model_slug, idx=None):
    """Backends OTHER than slug that hold this model's real files on disk."""
    cfg = MEDIA_MODELS.get(slug, {}).get(model_slug)
    if not cfg or not cfg.get('files'):
        return []
    idx = idx if idx is not None else _media_file_index()
    hits = set()
    for repo, src, _dest in cfg['files']:
        real = idx.get((repo, src))
        if real is None:
            return []  # every file must exist somewhere to count as available
        for s2, scfg in MEDIA_BACKENDS.items():
            if s2 == slug:
                continue
            if real.is_file() and not real.is_symlink() \
                    and str(real).startswith(media_models_dir(s2) + os.sep):
                hits.add(scfg['name'])
                break
    return sorted(hits)


def media_model_adopt(slug, model_slug):
    """Symlink an existing catalog model from another backend's dir."""
    models = MEDIA_MODELS.get(slug, {})
    cfg = models.get(model_slug)
    if cfg is None:  # cards send display names too — resolve like delete does
        for c2 in models.values():
            if c2.get('name') == model_slug:
                cfg = c2
                break
    if not cfg or not cfg.get('files'):
        return {'success': False, 'message': 'Unknown model — nothing linked.'}
    # only adopt when every file already exists elsewhere as a real file
    idx = _media_file_index()
    srcs = {}
    for repo, src, dest in cfg['files']:
        real = idx.get((repo, src))
        if real is None:
            return {'success': False,
                    'message': f'{cfg["name"]} is not fully downloaded elsewhere — use Download.'}
        srcs[dest] = real
    mine = Path(media_models_dir(slug))
    linked = []
    for dest, real in srcs.items():
        link = mine / dest
        if link.is_symlink() or link.exists():
            linked.append(dest)
            continue
        try:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(real)
            linked.append(dest)
        except OSError as e:
            return {'success': False, 'message': f'Could not link {dest}: {e}'}
    media_hub_rebuild()
    return {'success': True, 'linked': linked,
            'message': f'Linked {len(linked)} file(s) from existing downloads — no re-download.'}


_MEDIA_VER_MEMO = {}  # str(tell) -> (launcher mtime, parsed version)


def _ver_memo_file():
    """Version memo lives beside the app's other runtime state (config/) so
    it survives backend restarts - the AppImage restarts the backend on every
    desktop launch, and an in-process-only memo meant paying litellm's ~6s
    `--version` cold start each time."""
    return Path(__file__).resolve().parent / 'config' / 'cli_versions.json'


def _ver_memo_load():
    try:
        raw = json.loads(_ver_memo_file().read_text(encoding='utf-8'))
        for k, v in (raw.get('versions') or {}).items():
            if isinstance(v, dict) and 'mtime' in v and 'version' in v:
                _MEDIA_VER_MEMO.setdefault(k, (float(v['mtime']), v['version']))
    except Exception:
        pass


def _ver_memo_save():
    _proxy_memo_save()  # one file, one writer shape


_ver_memo_load()


def _cli_version(tell, timeout=25):
    """`tell --version` parsed. Heavyweight Python CLIs (litellm imports the
    world: ~6s cold) make every installer/status recompute crawl, and the
    version only changes when the launcher itself changes — install/update
    recreates the venv (new mtime), uninstall deletes it (never consulted).
    Memoize keyed by launcher path + mtime."""
    try:
        mt = tell.stat().st_mtime
    except OSError:
        mt = 0.0
    hit = _MEDIA_VER_MEMO.get(str(tell))
    if hit and hit[0] == mt:
        return hit[1]
    ver = None
    try:
        _, vtxt = _run([str(tell), '--version'], timeout=timeout)
        m = re.search(r'(\d+(?:\.\d+)+)', vtxt or '')
        ver = m.group(1) if m else None
    except Exception:
        pass
    if ver:  # never cache a failed probe — a transient timeout must retry next time
        _MEDIA_VER_MEMO[str(tell)] = (mt, ver)
        _ver_memo_save()
    return ver


# --- LiteLLM proxy binary discovery -----------------------------------------
# Preferred: the Manager-managed venv. Fallback: a downloaded/system LiteLLM
# (pip --user / pipx / uv tool land in ~/.local/bin; pyenv shims in
# ~/.pyenv/shims). The proxy needs the [proxy] extras (fastapi et al) — bare
# `pip install litellm` ships the CLI but cannot serve — so only trust a
# binary whose interpreter can import litellm.proxy. Checked once per path
# (the import is slow, like --version).
_LITELLM_PROXY_MEMO = {}  # str(exe) -> bool; disk-backed (import litellm.proxy is as slow as --version)


def _proxy_memo_load():
    try:
        raw = json.loads(_ver_memo_file().read_text(encoding='utf-8'))
        for k, ok in (raw.get('proxy') or {}).items():
            if isinstance(ok, bool):
                _LITELLM_PROXY_MEMO.setdefault(k, ok)
    except Exception:
        pass


_MEMO_SAVE_LOCK = threading.Lock()


def _proxy_memo_save():
    # Read-modify-write of one shared file under a fixed .tmp name. The
    # Update All scan runs its detectors concurrently, so two of them can
    # memoize at the same instant: without this lock they lose each other's
    # entries and can interleave a torn file (the loader survives that, but the
    # memo — the thing that pays litellm's ~6s cold start — silently empties).
    with _MEMO_SAVE_LOCK:
        try:
            f = _ver_memo_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            raw = {}
            try:
                raw = json.loads(f.read_text(encoding='utf-8'))
            except Exception:
                raw = {}
            raw['versions'] = {k: {'mtime': v[0], 'version': v[1]} for k, v in _MEDIA_VER_MEMO.items()}
            raw['proxy'] = dict(_LITELLM_PROXY_MEMO)
            tmp = f.with_suffix('.tmp')
            tmp.write_text(json.dumps(raw), encoding='utf-8')
            os.replace(tmp, f)
        except Exception:
            pass


_proxy_memo_load()


def _litellm_has_proxy(exe):
    key = str(exe)
    hit = _LITELLM_PROXY_MEMO.get(key)
    if hit is not None:
        return hit
    ok = False
    try:
        if pc.IS_WINDOWS:
            # Windows launchers are PE stubs, not shebang scripts, so the
            # interpreter is the Scripts-dir sibling: pip puts python.exe next
            # to litellm.exe in both a venv (venv\Scripts) and a user install
            # (%LOCALAPPDATA%\Programs\Python\PythonXY\Scripts).
            py = Path(exe).parent / 'python.exe'
            if py.is_file():
                ok = subprocess.run([str(py), '-c', 'import litellm.proxy'],
                                    capture_output=True, timeout=30).returncode == 0
        else:
            shebang = Path(exe).read_text(errors='ignore').split('\n', 1)[0]
            if shebang.startswith('#!'):
                parts = shebang[2:].strip().split()
                # absolute-shebang only: pip/venv launchers are, env-style ones we
                # cannot resolve reliably here.
                py = parts[0] if len(parts) == 1 else ''
                if py and Path(py).is_file():
                    ok = subprocess.run([py, '-c', 'import litellm.proxy'],
                                        capture_output=True, timeout=30).returncode == 0
    except Exception:
        ok = False
    _LITELLM_PROXY_MEMO[key] = ok
    _proxy_memo_save()
    return ok


def litellm_binary(d):
    """(launcher, vendored) for the LiteLLM gateway: vendored venv first, else
    a verified system proxy. (None, False) when neither exists."""
    if pc.IS_WINDOWS:
        vendored = Path(d) / 'venv' / 'Scripts' / 'litellm.exe'
    else:
        vendored = Path(d) / 'venv' / 'bin' / 'litellm'
    if vendored.exists():
        return vendored, True
    cands = []
    w = shutil.which('litellm')
    if w:
        cands.append(Path(w))
    if pc.IS_WINDOWS:
        # pip --user and python.org installs land in a versioned Scripts dir.
        for base in ('~/AppData/Local/Programs/Python', '~/AppData/Roaming/Python'):
            b = Path(os.path.expanduser(base))
            if b.is_dir():
                cands.extend(sorted(b.glob('Python*/Scripts/litellm.exe')))
    else:
        for extra in ('~/.local/bin/litellm', '~/.pyenv/shims/litellm'):
            p = Path(os.path.expanduser(extra))
            if p.exists():
                cands.append(p)
    seen = set()
    for c in cands:
        rp = c.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        if _litellm_has_proxy(c):
            return c, False
    return None, False


def localai_binary():
    """The LocalAI CLI for this platform. One name rule, used by the installer
    card's detection AND the gallery 'models install' path: the Windows
    installer drops local-ai.exe, so the gallery's own hard-coded 'local-ai'
    made every gallery install answer "LocalAI is not installed yet" on a box
    where it is installed."""
    d = Path(os.path.expanduser(str(MEDIA_BACKENDS['localai']['dir'])))
    return d / pc.exe_name('local-ai')


def detect_media_backend(slug):
    """Installed? per backend — each has its own tell."""
    d = Path(os.path.expanduser(MEDIA_BACKENDS[slug]['dir']))
    out = {'installed': False, 'dir': str(d), 'version': None, 'detail': ''}
    tell = {
        'invokeai': Path(pc.venv_bin(d / '.venv', 'invokeai-web')),
        'wangp': d / 'wgp.py',
        'acestep': d / '.venv' / 'bin' / 'acestep',
        'diffrhythm': d / 'infer' / 'infer.py',
        'localai': localai_binary(),
        'litellm': d / 'venv' / 'bin' / 'litellm',
        'musicgpt': d / 'musicgpt',
        'sglang': d / '.venv' / 'bin' / 'sglang',
        'tensorrt': d / '.venv' / 'bin' / 'trtllm-serve',
        'llamafile': d / pc.exe_name('llamafile'),
    }.get(slug)
    if slug == 'litellm':
        # vendored venv OR a discovered system proxy (see litellm_binary)
        tell = litellm_binary(d)[0]
    if slug == 'koboldcpp':
        # One .exe tells the whole story; only its name changes per platform
        # (upstream: koboldcpp / koboldcpp-linux-x64-nocuda on POSIX,
        # koboldcpp.exe / koboldcpp-nocuda.exe on Windows).
        names = (pc.exe_name('koboldcpp'), pc.exe_name('koboldcpp-nocuda'))
        tell = next((d / n for n in names if (d / n).exists()), d / names[0])
    if slug == 'basalt':
        exe = pc.exe_name('basalt')
        cand = d / 'bin' / exe
        if not cand.exists():
            cand = d / exe
        tell = cand
    if slug == 'fugue':
        cand = d / 'fugue'
        if not cand.exists():
            imgs = sorted(d.glob('Fugue*.AppImage'))
            cand = imgs[-1] if imgs else None
        tell = cand
    if tell and tell.exists():
        out['installed'] = True
        out['detail'] = str(tell)
        if slug == 'litellm':
            # version comes from the CLI itself (pip install, no git checkout);
            # memoized because litellm --version cold-starts ~6s
            out['version'] = _cli_version(tell)
        if pc.IS_WINDOWS and slug in WIN_VERSION_STAMPS:
            # Our installers record the release tag they downloaded, and the
            # card reads that instead of running the binary. None of these three
            # can be asked for a version cheaply or safely: koboldcpp.exe --help
            # opens its GUI window instead of printing the banner the POSIX
            # installer greps, and local-ai.exe / llamafile.exe are 214 MB and
            # 367 MB processes to spawn on every status poll.
            try:
                out['version'] = ((d / WIN_VERSION_STAMPS[slug]).read_text(encoding='utf-8').strip()
                                  or None)
            except OSError:
                pass
        if (d / '.git').exists():
            try:
                _, vtxt = _run(['git', '-C', str(d), 'describe', '--tags', '--always'], timeout=10)
                out['version'] = (vtxt or '').strip() or None
            except Exception:
                pass
    return out


def list_media_models(slug):
    """Catalog + downloaded flag for one media backend's models."""
    media_hub_rebuild_throttled()
    models_dir = Path(media_models_dir(slug))
    on_disk = set()
    if models_dir.is_dir():
        try:
            for f in models_dir.rglob('*'):
                if f.name.startswith('.'):
                    continue
                if f.is_file() or f.is_dir():
                    on_disk.add(f.name.lower())
        except Exception:
            pass
    out = []
    fidx = _media_file_index()
    for ms, cfg in MEDIA_MODELS.get(slug, {}).items():
        if cfg.get('gallery'):
            # LocalAI gallery entries: its installer writes a <name>*.yaml
            # model config next to its models dir (cwd-based) and under its
            # data home, which is XDG's ~/.local/share on POSIX and
            # %LOCALAPPDATA% on Windows -- asking only the POSIX one is how a
            # gallery model reads "not downloaded" next to the file.
            gdirs = [Path(media_models_dir(slug)) / 'models',
                     Path(os.path.expanduser('~/.local/share/local-ai/models'))]
            if pc.IS_WINDOWS:
                gdirs.append(Path(os.environ.get('LOCALAPPDATA')
                                  or os.path.expanduser('~')) / 'local-ai' / 'models')
            downloaded = any(gdir.is_dir() and any(
                p.name.lower().startswith(cfg['gallery'].lower()) for p in gdir.glob('*.yaml'))
                for gdir in gdirs)
        elif cfg.get('managed') is False:
            downloaded = False
        else:
            downloaded = bool(models_dir.is_dir()) and all(
                dest.rsplit('/', 1)[-1].lower() in on_disk
                for _repo, _src, dest in cfg['files'])
        out.append({'slug': ms, 'name': cfg['name'], 'family': cfg.get('family', ''),
                    'kind': cfg['kind'], 'size': cfg['size'], 'note': cfg.get('note', ''),
                    'managed': cfg.get('managed', True),
                    'elsewhere': ([] if downloaded else
                                  media_model_elsewhere(slug, ms, fidx)),
                    'url': cfg.get('url') or (f"https://huggingface.co/{cfg['files'][0][0]}"
                                             if cfg.get('files') else ''),
                    'downloaded': downloaded})
    return {'success': True, 'models': out, 'dir': str(models_dir)}


# ---------------------------------------------------------------------------
# Vendor support + 'in use' detection for ALL installer cards.
#
# MAIN_GPU_SUPPORT mirrors each project's hardware docs (Dec 2026), same
# yes/partial/no language as MEDIA_BACKENDS gpus. 'active' answers "which
# vendor stack is this install actually built/runs on" — detected from
# install artifacts only (torch wheel tag, CMake flags, bundled runtime dirs,
# binary names), with the host GPU vendor as fallback for installs that
# bundle every runtime (Ollama, LM Studio). Never guesses when unsure:
# active=None keeps the plain support chips.
# ---------------------------------------------------------------------------

MAIN_GPU_SUPPORT = {
    'vllm':     {'nvidia': 'yes', 'amd': 'yes', 'intel': 'partial', 'cpu': 'partial'},
    'paiton':   {'nvidia': 'no',  'amd': 'yes', 'intel': 'no',      'cpu': 'no'},
    'paiton_docker': {'nvidia': 'no', 'amd': 'yes', 'intel': 'no',  'cpu': 'no'},
    'radiance': {'nvidia': 'no', 'amd': 'yes', 'intel': 'no',       'cpu': 'no'},
    'lmstudio': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'partial', 'cpu': 'partial'},
    'llamacpp': {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes',     'cpu': 'yes'},
    'ollama':   {'nvidia': 'yes', 'amd': 'yes', 'intel': 'partial', 'cpu': 'partial'},
    'strata':   {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes',     'cpu': 'no'},
    'comfyui':  {'nvidia': 'yes', 'amd': 'yes', 'intel': 'yes',     'cpu': 'partial'},
}

_HOST_VENDOR = {'t': 0.0, 'v': 'unknown'}


def host_gpu_vendor():
    """Host GPU vendor ('amd'|'nvidia'|'intel'|'unknown'), cached 60s so the
    4s status polls do not spawn rocm-smi/nvidia-smi every time."""
    now = time.time()
    if now - _HOST_VENDOR['t'] > 60:
        _HOST_VENDOR['t'] = now
        _HOST_VENDOR['v'] = detect_system().get('vendor', 'unknown')
    return _HOST_VENDOR['v']


def _torch_stack(venv_path):
    """Vendor + stack version from a venv's torch/version.py (file read only,
    no python spawn): __version__ carries +rocm6.4 / +cu128 / +xpu tags."""
    try:
        # POSIX venvs: lib/python3.12/site-packages. Windows venvs: Lib\site-packages
        # (no version dir), and the tell/launcher live under Scripts, not bin.
        vp = Path(venv_path).expanduser()
        paths = (list(vp.glob('lib/python*/site-packages/torch/version.py'))
                 + list(vp.glob('Lib/site-packages/torch/version.py')))
        for vf in paths:
            txt = vf.read_text(errors='ignore')
            m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)", txt)
            if not m:
                continue
            v = m.group(1)
            mr = re.search(r'\+rocm(\d+\.\d+)', v)
            if mr:
                return {'vendor': 'amd', 'stack': 'ROCm ' + mr.group(1)}
            mc = re.search(r'\+cu(\d{2,3})\b', v)
            if mc:
                c = mc.group(1)
                return {'vendor': 'nvidia', 'stack': f'CUDA {c[:-1]}.{c[-1]}'}
            if '+xpu' in v:
                return {'vendor': 'intel', 'stack': 'XPU/IPEX'}
            return {'vendor': 'cpu', 'stack': 'CPU build'}
    except OSError:
        pass
    return None


def _llamacpp_stack():
    """Which GGML backend the llama.cpp build tree was compiled with."""
    home = Path.home()
    for cache in (home / 'llama.cpp' / 'build' / 'CMakeCache.txt',
                  home / 'llama.cpp' / 'build' / 'cuda' / 'CMakeCache.txt'):
        try:
            txt = cache.read_text(errors='ignore')
        except OSError:
            continue
        def on(flag):
            return flag + ':BOOL=ON' in txt
        if on('GGML_HIP'):
            return {'vendor': 'amd', 'stack': 'ROCm (HIP)'}
        if on('GGML_CUDA'):
            return {'vendor': 'nvidia', 'stack': 'CUDA (ggml)'}
        if on('GGML_VULKAN'):
            v = host_gpu_vendor()
            return {'vendor': v if v in ('amd', 'intel', 'nvidia') else 'amd', 'stack': 'Vulkan'}
        if on('GGML_SYCL'):
            return {'vendor': 'intel', 'stack': 'SYCL'}
        return {'vendor': 'cpu', 'stack': 'CPU build'}
    return None


def _ollama_stack():
    """Ollama bundles runtimes as subdirs (rocm, cuda_v12, cuda_v13, ggml-cpu*).
    Installed runtimes + the host GPU vendor decide which one is in use."""
    home = Path.home()
    runtimes = set()
    for root in (home / '.ollama' / 'lib' / 'ollama', home / 'ollama' / 'lib' / 'ollama',
                 Path('/usr/local/lib/ollama'), Path('/usr/lib/ollama')):
        try:
            names = set(os.listdir(root))
        except OSError:
            continue
        if any(n.startswith('rocm') for n in names):
            runtimes.add('amd')
        if any(n.startswith('cuda_v') for n in names):
            runtimes.add('nvidia')
        if any(n.startswith('ggml-cpu') for n in names):
            runtimes.add('cpu')
    if not runtimes:
        return None
    v = host_gpu_vendor()
    pick = v if v in runtimes and v != 'cpu' else ('cpu' if 'cpu' in runtimes else next(iter(runtimes)))
    label = {'amd': 'ROCm runtime', 'nvidia': 'CUDA runtime', 'cpu': 'CPU runtime'}[pick]
    return {'vendor': pick, 'stack': label}


def main_gpu_info(slug, det=None):
    """{'gpus': ..., 'active': {'vendor','stack'} | None} for a main tool.
    det = that tool's detect_* output (used for version-derived stacks)."""
    gpus = MAIN_GPU_SUPPORT.get(slug)
    if not gpus:
        return None
    active = None
    installed = bool((det or {}).get('installed'))
    if installed:
        host = host_gpu_vendor()
        detd = det or {}
        if slug == 'vllm':
            if detd.get('rocm_version'):
                active = {'vendor': 'amd', 'stack': 'ROCm ' + detd['rocm_version']}
            elif detd.get('cuda_version'):
                active = {'vendor': 'nvidia', 'stack': 'CUDA ' + detd['cuda_version']}
        elif slug == 'comfyui':
            active = _torch_stack(Path(detd.get('dir') or '~/ComfyUI-plain').expanduser() / '.venv')
        elif slug == 'llamacpp':
            active = _llamacpp_stack()
        elif slug == 'ollama':
            active = _ollama_stack()
        elif slug == 'paiton':
            v = _torch_stack(Path(os.path.expanduser('~/vllm-venv')))
            active = v or {'vendor': 'amd', 'stack': 'ROCm kernels'}
        elif slug in ('paiton_docker', 'radiance'):
            active = {'vendor': 'amd', 'stack': 'ROCm (docker image)'}
        elif slug == 'strata':
            fam = (det or {}).get('family_backend') or ''
            vmap = {'rocm': 'amd', 'sycl': 'intel', 'cuda': 'nvidia'}
            active = {'vendor': vmap.get(fam, 'amd'),
                      'stack': ((det or {}).get('family') or 'ROCm') + ' (docker image)'}
        elif slug == 'lmstudio':
            v = host if host in ('amd', 'nvidia', 'intel') else None
            active = {'vendor': v, 'stack': 'bundled runtime'} if v else None
    return {'gpus': gpus, 'active': active}


def media_backend_active(slug, det_installed):
    """Vendor stack a media backend install runs on (installer cards use the
    same chips as the main cards)."""
    if not det_installed:
        return None
    spec = MEDIA_BACKENDS.get(slug) or {}
    host = host_gpu_vendor()
    d = Path(os.path.expanduser(spec.get('dir', '~'))).expanduser()
    if slug == 'koboldcpp':
        # Same name rule as the detector's tell: the Windows installer writes
        # koboldcpp.exe / koboldcpp-nocuda.exe. Hard-coded POSIX names made a
        # correctly installed Windows card miss both, fall through to the venv
        # probe and report no GPU stack at all.
        cuda, nocuda = (('koboldcpp.exe', 'koboldcpp-nocuda.exe') if pc.IS_WINDOWS
                        else ('koboldcpp', 'koboldcpp-nocuda'))
        if (d / cuda).exists() and not (d / nocuda).exists():
            return {'vendor': 'nvidia', 'stack': 'CUDA build'}
        if (d / nocuda).exists():
            v = host if host in ('amd', 'intel') else 'cpu'
            return {'vendor': v, 'stack': 'Vulkan build'}
    if slug == 'basalt':
        return {'vendor': 'nvidia', 'stack': 'CUDA'}
    if slug == 'tensorrt':
        return {'vendor': 'nvidia', 'stack': 'TensorRT/CUDA'}
    if slug == 'llamafile':
        # Single portable binary bundling every ggml backend — the host GPU wins.
        v = host if host in ('amd', 'nvidia', 'intel') else 'cpu'
        return {'vendor': v, 'stack': 'bundled ggml'}
    t = _torch_stack(d / '.venv')
    if t:
        return t
    return None

def media_backends_status():
    """All media backends for the media card dropdown + sidebar buttons."""
    rows = []
    for slug, spec in MEDIA_BACKENDS.items():
        det = detect_media_backend(slug)
        rows.append({
            'slug': slug, 'name': spec['name'], 'kind': spec['kind'],
            'port': spec['port'], 'ui': spec['ui'], 'url': spec['url'],
            'installed': det['installed'], 'note': spec['note'],
            'gpus': spec.get('gpus', {}),
            'active': media_backend_active(slug, det['installed']),
            'llm': bool(spec.get('llm', False)),
            'experimental': bool(spec.get('experimental', False)),
            'running': _media_backend_running(slug),
            'startable': slug != 'diffrhythm',
            # Model download/adopt lives on the backend's installer card;
            # the media card only counts outputs (models payload dropped —
            # it was re-probing every catalog on each 4 s poll for nothing).
            'outputs': media_output_stats(slug, det.get('dir')),
        })
    return rows


def media_backends_output_totals():
    """{slug: {images, videos, audio}} for every INSTALLED media backend.
    Feeds the totals ledger's cumulative media counters (app.py's
    _media_backends_track_totals diffs these across polls) — the media
    card's own counters are since-last-start file scans, so the ledger
    needs its own accumulation. Shares the 10 s stats cache."""
    out = {}
    for slug in MEDIA_BACKENDS:
        det = detect_media_backend(slug)
        if det['installed']:
            out[slug] = media_output_stats(slug, det.get('dir'))
    return out


# Process cmdline tells per media backend slug. No-port backends (Fugue's
# desktop app) have nothing to probe, so "running" = a live process matches;
# the app's stop path uses the same tells to find the PIDs.
MEDIA_PROCESS_TELL = {
    'invokeai': ('invokeai-web', 'invokeai'),
    'wangp': ('wgp.py',),
    'acestep': ('acestep',),
    'localai': ('local-ai',),
    'litellm': ('litellm',),
    'musicgpt': ('musicgpt',),
    'fugue': ('fugue', 'Fugue'),
    'sglang': ('sglang serve', 'sglang.launch_server'),
    'tensorrt': ('trtllm-serve',),
    'koboldcpp': ('koboldcpp',),
    'llamafile': ('llamafile',),
    'basalt': ('basalt serve',),
}
if pc.IS_WINDOWS:
    # Same rule spelled for this platform: the executable's name is
    # basalt.exe. Together with MEDIA_PROCESS_ARG_TELL below (the config file
    # the manager writes) this is what separates OUR Basalt from one the user
    # started by hand, so Stop's tell pass never aims at theirs. The last
    # resort in _find_media_backend_pids - "whoever holds the port" - is still
    # there for a backend the manager lost track of; that part is honest
    # behaviour, not a guarantee.
    MEDIA_PROCESS_TELL['basalt'] = ('basalt.exe serve',)

# A tell can be necessary but not sufficient. Basalt is the one backend the
# user is expected to run by hand too, so the manager's own flag has to be in
# the argv as well - matched as a path suffix, because the flag is a full path.
MEDIA_PROCESS_ARG_TELL = {'basalt': ('basalt_config.json',)}


def _argv_has_named_arg(argv, name):
    """Is one of these arguments that file, however the path is spelled?"""
    return any(a == name or a.replace('\\', '/').endswith('/' + name)
               for a in argv[1:])


def tell_matches(argv, slug):
    """Does this argv belong to the backend we manage, or merely mention it?

    A one-word tell must appear in argv[0] - the executable path. Matching the
    whole cmdline was burned once: a terminal command containing the word
    'fugue' made the card say 'running'.

    A tell with a space is an executable + argument pair ('basalt serve'): the
    first word has to be the executable's NAME (argv[0]'s last component, so a
    full path counts) and the rest has to follow as adjacent argv elements. So
    `bash -c "basalt serve"` - the whole phrase in one element, bash in argv[0] -
    does not match. This rule matters because those tells used to be unable to
    match anything at all: 'basalt serve' is not a substring of any argv[0],
    which is why the manager's own Basalt was invisible to Stop and it fell
    back to "whoever holds the port" - possibly a Basalt the user started.

    MEDIA_PROCESS_ARG_TELL then adds the manager's own flag to the requirement.
    """
    if not argv:
        return False
    for tell in MEDIA_PROCESS_TELL.get(slug, ()):
        if ' ' in tell:
            head, *rest = tell.split()
            exe = argv[0].replace('\\', '/').rsplit('/', 1)[-1]
            if exe != head:
                continue
            tail = argv[1:]
            if not any(tail[i:i + len(rest)] == rest
                       for i in range(len(tail))):
                continue
        elif tell not in argv[0]:
            continue
        if all(_argv_has_named_arg(argv, need)
               for need in MEDIA_PROCESS_ARG_TELL.get(slug, ())):
            return True
    return False


# PIDs started by /api/media/backend/start — authoritative for no-port
# backends. Manager restarts clear this AND kill those children (unit
# cgroup), so the two states stay consistent.
LAUNCHED_MEDIA_PIDS = {}


# --- Per-backend generation counters -----------------------------------------
# Backends that WRITE generations to disk (ComfyUI forks, Gradio apps,
# InvokeAI, LocalAI...) are counted by scanning their install dir (plus known
# data dirs) for media files touched since the start baseline. Engines that
# return media over the API (Radiance, Paiton) keep nothing server-side, so
# they read 0 by nature. Baseline: set when the manager starts a backend;
# for backends the user started themselves, fall back to the live process'
# start time so counts still track "when in use".
MEDIA_RUN_SINCE = {}  # slug -> epoch seconds

_MEDIA_EXT = {
    'images': {'png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'tiff'},
    'videos': {'mp4', 'webm', 'mov', 'mkv', 'avi'},
    'audio':  {'wav', 'mp3', 'flac', 'ogg', 'm4a', 'aac'},
}
# Never descend into these — repo assets, weights, venvs. The mtime filter
# excludes old bundled media anyway; this just keeps the scan fast.
_MEDIA_SCAN_SKIP = {'.venv', 'venv', '.git', 'node_modules', '__pycache__',
                    '.cache', '.github', 'docs', 'examples', 'tests',
                    'assets', 'static', 'public', 'models', 'model',
                    'weights', 'custom_models', 'custom_nodes'}
# Generation stores that live OUTSIDE the install dir.
_MEDIA_EXTRA_DIRS = {
    'invokeai': ['~/.invokeai'],
    'fugue': ['~/.local/share/fugue'],
}
_MEDIA_OUT_CACHE = {}  # slug -> (monotonic, counts)


def _proc_started(slug):
    """Epoch seconds when the backend's process began, or None if not
    running — covers generations from runs the manager did not launch."""
    import psutil
    pid = LAUNCHED_MEDIA_PIDS.get(slug)
    if pid and not psutil.pid_exists(pid):
        pid = None
    if not pid:
        if not MEDIA_PROCESS_TELL.get(slug):
            return None
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                if tell_matches(p.info['cmdline'] or [], slug):
                    pid = p.info['pid']
                    break
            except Exception:
                continue
    if not pid:
        return None
    try:
        # create_time() is an epoch float on both platforms. The /proc
        # arithmetic this replaced only worked where /proc exists, so on
        # Windows every read came back None - and since MEDIA_RUN_SINCE only
        # covers backends the manager itself started, a backend the user had
        # started showed zero images/videos/audio rather than the real counts.
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def media_output_stats(slug, det_dir):
    """{images, videos, audio} generated on disk since the backend's last
    start (cached 10 s — the status endpoint polls this every cycle)."""
    now = time.monotonic()
    c = _MEDIA_OUT_CACHE.get(slug)
    if c and now - c[0] < 10:
        return c[1]
    base = MEDIA_RUN_SINCE.get(slug)
    if base is None:
        try:
            base = _proc_started(slug)
        except Exception:
            base = None
    out = {'images': 0, 'videos': 0, 'audio': 0}
    if base is not None:
        roots = []
        if det_dir:
            roots.append(Path(det_dir))
        for p in _MEDIA_EXTRA_DIRS.get(slug, []):
            roots.append(Path(os.path.expanduser(p)))

        def walk(d, depth=0):
            if depth > 8:
                return
            try:
                entries = list(os.scandir(d))
            except OSError:
                return
            for e in entries:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in _MEDIA_SCAN_SKIP and not e.name.startswith('.'):
                            walk(e.path, depth + 1)
                    elif e.is_file(follow_symlinks=False):
                        name = e.name
                        if '.' not in name:
                            continue
                        ext = name.rsplit('.', 1)[-1].lower()
                        for bucket, exts in _MEDIA_EXT.items():
                            if ext in exts:
                                if e.stat(follow_symlinks=False).st_mtime >= base:
                                    out[bucket] += 1
                                break
                except OSError:
                    continue
        for r in roots:
            if r.is_dir():
                walk(str(r))
    _MEDIA_OUT_CACHE[slug] = (now, out)
    return out


def _media_backend_running(slug):
    port = MEDIA_BACKENDS.get(slug, {}).get('port')
    if port is not None:
        return _port_listening(port)
    pid = LAUNCHED_MEDIA_PIDS.get(slug)
    if pid:
        try:
            import psutil
            if psutil.pid_exists(pid):
                return True
        except Exception:
            pass
        LAUNCHED_MEDIA_PIDS.pop(slug, None)
    tells = MEDIA_PROCESS_TELL.get(slug, ())
    if not tells:
        return False
    try:
        import psutil
        for p in psutil.process_iter(['pid', 'cmdline']):
            try:
                if tell_matches(p.info['cmdline'] or [], slug):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


_PORT_CACHE = {}

# One read of the listener table, shared by every port question in the process.
_LISTENER_SNAPSHOT: dict = {'ts': 0.0, 'ports': None}


def _listening_ports(ttl=1.0):
    """Set of TCP ports that have a listener here, from one psutil snapshot.

    The per-port question used to be asked with a TCP connect (0.35 s / 0.4 s
    timeout). On Windows a connect to a closed loopback port is not refused --
    it waits out the whole timeout -- so the media card's 11 backend ports cost
    3.91 s per poll and /api/services' harness ports another 2.4 s (measured on
    the Windows test VM: 11 x 0.35 s, and the same 3.87 s when re-asked through
    _media_backend_running). One table read answers all of them in ~0 ms, which
    is the transport the LAN checks in platform_compat already use.

    A port listening on ANY interface counts. The connect asked only about
    127.0.0.1, so a backend bound to the LAN adapter alone now reads as
    running -- that is what 'is it up' means on this card.

    None means no snapshot could be taken (no psutil, no permission); the
    caller falls back to a real connect.
    """
    now = time.monotonic()
    snap = _LISTENER_SNAPSHOT
    if snap['ports'] is not None and now - snap['ts'] < ttl:
        return snap['ports']
    try:
        import psutil
    except ImportError:
        return None
    try:
        conns = psutil.net_connections(kind='tcp')
    except (OSError, AttributeError, psutil.Error):
        # psutil.AccessDenied is NOT an OSError, and it is the expected answer
        # for net_connections() on an unprivileged Windows process -- there the
        # caller falls back to real connects rather than calling everything down.
        return None
    ports = {c.laddr.port for c in conns if c.status == 'LISTEN' and c.laddr}
    # Stamped after the work: a timestamp taken before it eats the TTL of every
    # caller whose read was slow, and the cache then never serves.
    snap['ts'], snap['ports'] = time.monotonic(), ports
    return ports


def _port_connect(port, host='127.0.0.1'):
    """The old answer: try to open the port and see if anything is home."""
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=0.35):
            return True
    except OSError:
        return False


def _port_listening(port, ttl=3.0, host='127.0.0.1'):
    """Cheap TCP probe on localhost, cached a few seconds (media status polls).

    Answered from the shared listener snapshot; the connect is the fallback for
    a machine where that table can't be read. ttl=0 means 'ask now' (a start or
    stop wait loop); every other question lives as long as the answer cache.
    """
    port = int(port)
    now = time.monotonic()
    hit = _PORT_CACHE.get(port)
    if hit and now - hit[0] < ttl:
        return hit[1]
    # The snapshot lives the same 3 s as the per-port answer above, so one
    # poll cycle cannot outrun it. At 1 s it could, on Windows: the media
    # fan-out answers the port-less backends by scanning every process
    # (psutil.process_iter with cmdline, ~1-2 s on a Windows runner against
    # 22 ms here), and the first port question after that scan re-read the
    # whole table -- windows-latest CI saw '2 table reads for 11 ports'.
    ports = _listening_ports(ttl=0.0 if ttl <= 0 else 3.0)
    ok = (port in ports) if ports is not None else _port_connect(port, host)
    _PORT_CACHE[port] = (time.monotonic(), ok)
    return ok


def start_media_download_job(params):
    """Download one catalog model for a media backend. params: {slug, model}.
    File entries go through download_comfyui_model.py (dir-aware), LocalAI
    gallery entries through the LocalAI binary's own gallery installer."""
    slug = params.get('slug') or ''
    model = params.get('model') or ''
    cfg = MEDIA_MODELS.get(slug, {}).get(model)
    if not cfg:
        return None, f'Unknown {slug or "media"} model: {model}'
    if cfg.get('managed') is False:
        return None, f'{cfg["name"]} is downloaded by the app itself on first run — nothing to fetch here.'
    if cfg.get('gallery'):
        binary = localai_binary()
        if not binary.exists():
            return None, 'LocalAI is not installed yet — install it first.'
        # LocalAI's CLI resolves backends/ and models/ relative to cwd —
        # make sure both exist in the checkout before the job runs.
        bdir = binary.parent
        (bdir / 'backends').mkdir(exist_ok=True)
        (bdir / 'models').mkdir(exist_ok=True)
        cmd = [str(binary), 'models', 'install', cfg['gallery']]
        job_cwd = os.path.expanduser(MEDIA_BACKENDS[slug]['dir'])
    else:
        models_dir = media_models_dir(slug)
        os.makedirs(models_dir, exist_ok=True)
        cmd = [sys.executable if pc.IS_WINDOWS else '/usr/bin/python3.14',
               str(SCRIPTS_DIR / 'download_media_model.py'),
               models_dir, json.dumps(cfg['files'])]
        job_cwd = None
    with JOBS_LOCK:
        key = f'media_dl_{slug}'
        active = _ACTIVE.get(key)
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'{slug} download already running (job {active})'
        ts = int(time.time())
        job_id = f'media_dl-{slug}-{ts}'
        log_file = LOG_DIR / f'media_dl_{slug}_{ts}.log'
        JOBS[job_id] = {'kind': key, 'status': 'running', 'log_file': str(log_file),
                        'started_at': datetime.now().isoformat()}
        _ACTIVE[key] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd, job_cwd), daemon=True)
    t.start()
    return job_id, None


def start_basalt_bench_job(params):
    """Run basalt-bench on one downloaded Basalt catalog model with its saved
    options. params: {model (catalog slug), suite: quick|full, gpu}.
    Returns (job_id, error)."""
    import basalt_tools
    det = detect_media_backend('basalt')
    if not det['installed']:
        return None, 'Basalt is not installed'
    exe = basalt_tools.bench_exe(det['dir'])
    if not exe:
        return None, 'basalt-bench not found in the Basalt folder (reinstall Basalt)'
    model = params.get('model') or ''
    pack = media_model_launch_path('basalt', model)
    if not pack or not os.path.exists(pack):
        return None, 'download the model first'
    suite = params.get('suite') or 'quick'
    if suite not in basalt_tools.SUITES:
        return None, 'suite must be quick or full'
    gpu = params.get('gpu')
    gpu = gpu if isinstance(gpu, int) and not isinstance(gpu, bool) and gpu >= 0 else 0
    busy = basalt_tools.running_basalt_pids()
    if busy:
        return None, (f'Basalt is running (pid {", ".join(map(str, busy))}): stop it first, '
                      'the benchmark needs the GPU to itself')
    pack_name = os.path.basename(pack)
    opts = basalt_tools.load_options(det['dir'], pack_name)
    out = basalt_tools.new_result_path(pack_name)
    req = {'exe': str(exe), 'model': pack, 'model_name': pack_name, 'options': opts,
           'suite': suite, 'gpu': gpu}
    cmd = [sys.executable, str(SCRIPTS_DIR / 'basalt_bench_run.py'), str(out), json.dumps(req)]
    with JOBS_LOCK:
        key = 'basalt_bench'
        active = _ACTIVE.get(key)
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'a Basalt benchmark is already running (job {active})'
        ts = int(time.time())
        job_id = f'basalt_bench-{ts}'
        log_file = LOG_DIR / f'basalt_bench_{ts}.log'
        JOBS[job_id] = {'kind': key, 'status': 'running', 'log_file': str(log_file),
                        'started_at': datetime.now().isoformat(), 'result': out.stem}
        _ACTIVE[key] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


def _comfy_models_dir(params):
    """Resolve the models dir of the user's ComfyUI checkout. params['dir']
    comes from the card's dir field; otherwise the first checkout we can find.
    Returns (models_dir, error)."""
    cands = []
    d = (params.get('dir') or '').strip()
    if d:
        # The delete flow resolves its removal base through this param, so
        # bound it like the ComfyUI route does: allow-list + home containment.
        try:
            p = _sec.safe_path(d, 'dir')
        except _sec.UnsafeValue:
            return None, 'invalid ComfyUI dir (no spaces or shell metacharacters)'
        if not _sec.under_root(p, Path.home()):
            return None, 'invalid ComfyUI dir (must be inside the home directory)'
        cands.append(Path(p))
    cands += [Path(os.path.expanduser(p)) for p in
              ('~/ComfyUI-Shared', '~/ComfyUI-plain', '~/ComfyUI', '~/comfyui')]
    for c in cands:
        if (c / 'main.py').exists():
            md = c / 'models'
            md.mkdir(parents=True, exist_ok=True)
            return md, None
    return None, 'No ComfyUI checkout found (looked at the card dir, ~/ComfyUI-Shared, ~/ComfyUI-plain, ~/ComfyUI)'


def list_comfy_models(params):
    """The ComfyUI card's Download-model picker list, with a 'downloaded' flag.
    A model counts as installed when every file it maps to exists anywhere
    under <comfy>/models (names are matched recursively, so shared support
    files already fetched by another workflow count too; 'alt_installed'
    names from older repacks also count)."""
    models_dir, err = _comfy_models_dir(params)
    if models_dir is None:
        return {'success': False, 'message': err, 'models': []}
    on_disk = {}
    try:
        for f in models_dir.rglob('*'):
            if f.is_file() and not f.name.startswith('.'):
                on_disk.setdefault(f.name.lower(), []).append(f)
    except Exception:
        pass

    WEIGHT_EXT = ('.safetensors', '.gguf', '.pth', '.ckpt', '.pt')

    def distinctive(name):
        # Weight files have model-specific names and may be matched anywhere
        # under models/ (another workflow may have fetched the same file into a
        # different folder). Config/tokenizer files carry generic names
        # (config.json, vocab.json) — those only match at their exact dest.
        return name.lower().endswith(WEIGHT_EXT) and name.lower() not in (
            'model.safetensors', 'model.pt', 'model.ckpt')

    def found(dest, alts):
        """Files this entry needs on disk: exact dest first, then (for
        distinctive weight names) anywhere under models/."""
        exact = models_dir / dest
        if exact.is_file():
            return [exact]
        base = dest.rsplit('/', 1)[-1]
        if distinctive(base):
            hits = on_disk.get(base.lower(), [])
            if hits:
                return hits
        for a in alts:
            if distinctive(a) and on_disk.get(a.lower()):
                return on_disk[a.lower()]
        return []

    out = []
    for slug, cfg in COMFY_MODELS.items():
        downloaded = all(found(dest, cfg.get('alt_installed', []))
                         for _repo, _src, dest in cfg['files'])
        out.append({'slug': slug, 'name': cfg['name'], 'family': cfg['family'],
                    'kind': cfg['kind'], 'size': cfg['size'], 'note': cfg['note'],
                    'url': cfg.get('url') or f"https://huggingface.co/{cfg['files'][0][0]}",
                    'downloaded': downloaded})
    return {'success': True, 'models': out, 'dir': str(models_dir)}


def start_comfy_download_job(params):
    """Download one catalog model into the ComfyUI models dir. Body:
    {model: slug, dir?: checkout}. Sequential hf downloads through the system
    python's huggingface_hub CLI (token in ~/.huggingface/token covers
    auto-gated repos). Returns (job_id, error)."""
    model = params.get('model') or ''
    cfg = COMFY_MODELS.get(model)
    if not cfg:
        return None, f'Unknown ComfyUI model: {model}'
    models_dir, err = _comfy_models_dir(params)
    if models_dir is None:
        return None, err
    with JOBS_LOCK:
        active = _ACTIVE.get('comfyui_download')
        if active and JOBS.get(active, {}).get('status') == 'running':
            return None, f'ComfyUI download already running (job {active})'
        ts = int(time.time())
        job_id = f'comfyui_dl-{ts}'
        log_file = LOG_DIR / f'comfyui_dl_{ts}.log'
        JOBS[job_id] = {
            'kind': 'comfyui_download',
            'status': 'running',
            'log_file': str(log_file),
            'started_at': datetime.now().isoformat(),
        }
        _ACTIVE['comfyui_download'] = job_id
    LOG_DIR.mkdir(exist_ok=True)
    # The sibling builder below already branches here; this one did not, so
    # every ComfyUI model download on Windows died in Popen (no
    # /usr/bin/python3.14) and the blanket job handler just marked it failed.
    cmd = [sys.executable if pc.IS_WINDOWS else '/usr/bin/python3.14',
           str(SCRIPTS_DIR / 'download_comfyui_model.py'),
           str(models_dir), json.dumps(cfg['files'])]
    t = threading.Thread(target=_job_worker, args=(job_id, log_file, cmd), daemon=True)
    t.start()
    return job_id, None


# One filesystem component sourced from a model-catalog entry (curated table
# or the LIVE Unsloth catalog). No separators; first char alnum, or a leading
# glob '*' as the curated 'file' patterns use — so '..' can never be a
# component and `base + component` can never leave base. The resolved-path
# containment pass in delete_downloaded_model stays as defence in depth.
_CAT_COMP_RE = re.compile(r'[A-Za-z0-9*][A-Za-z0-9.*_-]{0,190}')


def _safe_cat_component(value, field):
    m = _CAT_COMP_RE.fullmatch('' if value is None else str(value))
    if not m:
        raise _sec.UnsafeValue(f'invalid catalog {field}: {value!r}')
    return m.group(0)


def _safe_cat_relpath(value, field):
    """Relative catalog path ('checkpoints/foo.gguf'); every component checked."""
    return '/'.join(_safe_cat_component(c, field) for c in str(value or '').split('/'))


def _bounded_catalog_entry(entry):
    """Validate + return the path-bearing fields of a catalog entry, or None
    if any of them could escape its base dir. Every entry that later feeds
    glob/join/remove paths passes through here: the live Unsloth catalog is
    remote data, and the curated tables are only as trustworthy as their
    next edit, so the bound is enforced at lookup, not assumed."""
    try:
        for field in ('slug', 'file', 'gallery'):
            if entry.get(field):
                entry[field] = _safe_cat_component(entry[field], field)
        if entry.get('repo'):
            entry['repo'] = _sec.safe_id(entry['repo'], 'repo')
        if entry.get('dirs'):
            entry['dirs'] = [_safe_cat_component(d, 'dir') for d in entry['dirs']]
        files = entry.get('files')
        if isinstance(files, list):
            fixed = []
            for tup in files:
                if isinstance(tup, (list, tuple)) and len(tup) == 3:
                    fixed.append((tup[0], tup[1], _safe_cat_relpath(tup[2], 'dest')))
                elif isinstance(tup, dict) and tup.get('file'):
                    d = dict(tup)
                    d['file'] = _safe_cat_relpath(d['file'], 'file')
                    fixed.append(d)
                else:
                    fixed.append(tup)
            entry['files'] = fixed
    except (_sec.UnsafeValue, TypeError, ValueError):
        return None
    return entry


def find_model_catalog_entry(kind, model):
    """Catalog lookup with the path-field bounds applied (see
    _bounded_catalog_entry); an entry with an escape-capable field is
    refused as if unknown."""
    entry = _find_model_catalog_entry_raw(kind, model)
    return _bounded_catalog_entry(entry) if entry else None


def _find_model_catalog_entry_raw(kind, model):
    """Look up one entry in the curated catalog for `kind` by the identifier
    that card's picker sends (slug for vllm/lmstudio/paiton, display name for
    radiance/strata). Returns a dict copy, or None for an unknown kind/model —
    so callers can pre-validate before asking for a delete."""
    if kind == 'vllm':
        from model_catalog import VLLM_MODELS
        for m in VLLM_MODELS:
            if m.get('slug') == model:
                return dict(m)
    elif kind == 'lmstudio':
        from model_catalog import LMSTUDIO_MODELS
        for m in LMSTUDIO_MODELS:
            if m.get('slug') == model:
                return dict(m)
    elif kind in ('llamacpp', 'ollama'):
        # Both reuse the curated GGUF catalog (same repos/files; the download
        # script and the on-disk location differ per kind).
        from model_catalog import LMSTUDIO_MODELS
        for m in LMSTUDIO_MODELS:
            if m.get('slug') == model:
                return dict(m)
    elif kind == 'unsloth':
        # Live Unsloth catalog (name-based slug).
        from model_catalog import get_unsloth_models
        for m in get_unsloth_models().get('models', []):
            if m.get('slug') == model:
                return dict(m)
    elif kind == 'paiton':
        info = PAITON_MODEL_DIRS.get(model)
        if info:
            return {'slug': model, 'name': info['name'], 'dirs': list(info['dirs'])}
    elif kind == 'radiance':
        cfg = RADIANCE_MODELS.get(model)
        if cfg:
            return dict(cfg, name=model)
    elif kind == 'strata':
        from loaders.strata import STRATA_MODELS
        cfg = STRATA_MODELS.get(model)
        if cfg:
            return dict(cfg, name=model)
    elif kind == 'comfyui':
        cfg = COMFY_MODELS.get(model)
        if cfg:
            return dict(cfg, slug=model, name=cfg['name'])
    elif kind in MEDIA_MODELS and model in MEDIA_MODELS[kind]:
        cfg = MEDIA_MODELS[kind][model]
        return dict(cfg, slug=model, name=cfg['name'])
    return None


def _path_size(path):
    """Total size of a file or directory tree. Symlinks are counted at their
    target's size (HF snapshot dirs link into the hub blobs), so freed_gb
    reflects the bytes the entry actually stands for."""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def delete_downloaded_model(kind, params):
    """Delete one downloaded model's files (the installer cards turn Download
    into Delete when the selected model is on disk). params: {kind, model},
    where model is the identifier that card's catalog uses.

    SAFETY: a path from the request is never deleted. The identifier is looked
    up in the curated catalog for the kind (model_catalog.VLLM_MODELS /
    LMSTUDIO_MODELS, RADIANCE_MODELS, loaders.strata.STRATA_MODELS,
    PAITON_MODEL_DIRS) and only the locations that entry maps to are removed —
    exactly the paths check_model_download_status inspects to set 'downloaded'.
    Unknown kind or model => nothing is deleted. The caller (app.py) also
    refuses while a running/existing service references the model; we never
    touch container volumes. Returns {'success', 'message', 'freed_gb'}."""
    model = params.get('model') or ''
    entry = find_model_catalog_entry(kind, model)
    if not entry:
        return {'success': False, 'message': f'Unknown {kind or "model"} "{model}" — nothing deleted.'}

    targets = []
    base = ''
    extra_roots = []
    if kind == 'vllm':
        # Both places a vLLM model can sit, mirroring check_model_download_status:
        # the folder the manager's downloader wrote (~/vllm-models/<slug>) and
        # the HF hub cache for models pulled outside the manager. base and
        # extra_roots are the containment fence below, so both roots go in.
        hf_hub = os.path.expanduser('~/.cache/huggingface/hub')
        dl = model_download_dir('vllm', entry.get('slug', ''))
        base = str(dl.parent) if dl is not None else hf_hub
        if dl is not None:
            extra_roots = [hf_hub]
        if dl is not None and dl.is_dir():
            targets.append(str(dl))
        repo_dir = os.path.join(hf_hub, f"models--{entry['repo'].replace('/', '--')}")
        if os.path.isdir(repo_dir):
            targets.append(repo_dir)
    elif kind == 'lmstudio':
        import glob
        lms_models_dir = os.path.expanduser('~/.lmstudio/models')
        base = lms_models_dir
        file = entry.get('file', '')
        dl = model_download_dir('lmstudio', entry.get('slug', ''))
        if file:
            targets = glob.glob(os.path.join(lms_models_dir, '*', '*', file))
            if dl is not None:
                # one level: the folder this card's own downloader created
                targets += [str(p) for p in dl.glob(file) if p.is_file()]
        else:
            _org, _, repo_name = (entry.get('repo') or '').partition('/')
            if not repo_name:
                # An empty pattern would match every model the user owns, so a
                # catalog entry without a repo is refused, never deleted.
                return {'success': False, 'message': f'Catalog entry "{model}" has no repo — nothing deleted.'}
            targets = glob.glob(os.path.join(lms_models_dir, '*', repo_name))
            if dl is not None and dl.is_dir() and str(dl) not in targets:
                targets.append(str(dl))
    elif kind == 'paiton':
        paiton_cache = os.path.expanduser('~/paiton-vllm-plugin/model-cache')
        base = paiton_cache
        targets = [os.path.join(paiton_cache, d) for d in entry['dirs'] if os.path.isdir(os.path.join(paiton_cache, d))]
    elif kind in ('llamacpp', 'unsloth'):
        import glob
        from loaders.base import gguf_scan_roots
        roots = gguf_scan_roots() or [os.path.expanduser('~/models/gguf')]
        base = roots[0]
        extra_roots = roots[1:]  # downloads may have been sent to a drive mount
        file = entry.get('file', '')
        targets = []
        for r in roots:
            if file:
                targets += glob.glob(os.path.join(r, '**', file), recursive=True)
            slug_dir = os.path.join(r, entry.get('slug', ''))
            if entry.get('slug') and os.path.isdir(slug_dir):
                targets.append(slug_dir)
    elif kind == 'ollama':
        # Not a path delete: Ollama owns its blob store. Remove the pulled
        # hf.co manifest(s) via `ollama rm`, resolving the exact stored names
        # from `ollama list` (a pull names it hf.co/<repo>[:tag]).
        try:
            out = subprocess.run(['ollama', 'list'],
                                 capture_output=True, text=True, timeout=15).stdout
        except Exception as e:
            return {'success': False, 'message': f'could not run ollama list: {e}'}
        want = f'hf.co/{(entry.get("repo") or "").lower()}'
        names = [ln.split()[0] for ln in out.splitlines()[1:]
                 if ln.strip() and ln.split()[0].lower().startswith(want)]
        if not names:
            return {'success': False, 'message': f'no Ollama model matching "{entry.get("repo")}" — nothing deleted.'}
        ok, errs = False, []
        for n in names:
            r = subprocess.run(['ollama', 'rm', n], capture_output=True, text=True, timeout=120)
            if r.returncode == 0:
                ok = True
            else:
                errs.append(r.stderr.strip() or f'ollama rm {n} failed')
        return ({'success': True, 'message': 'Removed from Ollama: ' + ', '.join(names)}
                if ok else {'success': False, 'message': '; '.join(errs)})
    elif kind == 'radiance':
        rad_dir = os.path.expanduser('~/radiance/models')
        base = rad_dir
        rad = os.path.join(rad_dir, entry['file'])
        if os.path.isfile(rad):
            targets = [rad]
    elif kind == 'comfyui':
        # Files exactly where the catalog maps them under <comfy>/models
        # (plus distinctive-name matches elsewhere, the same way the
        # 'downloaded' flag is set). Shared support files (text encoders,
        # VAEs) that another entry also needs are still removed — the
        # Download button re-fetches them on demand.
        models_dir, _e = _comfy_models_dir(params)
        if models_dir is None:
            return {'success': False, 'message': _e}
        base = str(models_dir)
        for _repo, _src, dest in entry.get('files', []):
            p = models_dir / dest
            if p.is_file():
                targets.append(str(p))
    elif kind == 'strata':
        # Only the fingerprint-listed files (plus the app's .done sha markers)
        # in the app's default data dir — container volumes are never touched.
        models_dir, maps = _strata_local_layout()
        info = (maps or {}).get(f"{entry['family']}/{entry['model']}")
        if models_dir and info and info.get('files'):
            base = str(models_dir)
            for rel in info['files']:
                # Fingerprint list comes from the installed Strata app dir —
                # bound each relative path before joining (containment below
                # still catches anything that resolves out).
                try:
                    rel = _safe_cat_relpath(rel, 'strata file')
                except _sec.UnsafeValue:
                    continue
                p = models_dir / rel
                if p.is_file():
                    targets.append(str(p))
                done = Path(str(p) + '.done')
                if done.is_file():
                    targets.append(str(done))
    elif kind in MEDIA_MODELS:
        # Media backend models: exactly the files the catalog maps under the
        # backend's own models dir; LocalAI gallery entries map to the yaml
        # config the gallery installer wrote (weights blob kept — it is
        # shared, re-installable on demand).
        if entry.get('gallery'):
            gdir = Path(os.path.expanduser('~/.local/share/local-ai/models'))
            if gdir.is_dir():
                base = str(gdir)
                for p in gdir.glob(f"{entry['gallery']}*.yaml"):
                    targets.append(str(p))
        elif entry.get('files'):
            models_dir = Path(media_models_dir(kind))
            base = str(models_dir)
            for _repo, _src, dest in entry['files']:
                p = models_dir / dest
                if p.exists():
                    targets.append(str(p))

    # Defence in depth: whatever the catalog maps to, what we remove has to sit
    # inside that kind's own model directory. A resolved path outside it (a
    # stray '../' in a catalog field, a link pointing elsewhere) is refused —
    # the catalog is curated, so a mismatch means something is wrong upstream.
    # EXCEPTION: adopt-links (symlinks into ANOTHER backend's models dir, made
    # by media_model_adopt) are removed as links only — the link path must sit
    # in base, and the shared real file is left untouched (its owning backend
    # reports it and frees it when IT deletes the model).
    if base and targets:
        roots_ok = [os.path.realpath(base) + os.sep] + \
                   [os.path.realpath(r) + os.sep for r in extra_roots]
        media_kind = kind in MEDIA_MODELS
        outside = []
        for t in targets:
            if any(os.path.realpath(t).startswith(r) for r in roots_ok):
                continue
            if (media_kind and os.path.islink(t)
                    and os.path.abspath(t).startswith(os.path.abspath(base) + os.sep)):
                continue  # adopt-link: only the link inside base is removed
            outside.append(t)
        if outside:
            return {'success': False,
                    'message': f'Refused: {outside[0]} resolves outside {base} — nothing deleted.'}

    name = entry.get('name') or model
    if not targets:
        return {'success': True, 'message': f'"{name}" was not found on disk — nothing to delete.', 'freed_gb': 0}

    freed = 0
    for t in targets:
        if os.path.islink(t):
            continue  # a link's bytes are owned by another dir; not freed here
        freed += _path_size(t)
    for t in targets:
        # Guard again right before removing (something may have changed since
        # the size pass); rmtree/remove only ever run on catalog-resolved paths.
        if os.path.islink(t):
            os.unlink(t)
        elif os.path.isdir(t):
            shutil.rmtree(t)
        elif os.path.isfile(t):
            os.remove(t)
    if kind in MEDIA_MODELS:
        media_hub_rebuild()
    return {'success': True, 'message': f'Deleted "{name}" — {freed / 1e9:.1f} GB freed.', 'freed_gb': round(freed / 1e9, 2)}


def tail_job_log(job_id, lines=200):
    """Tail a job's log file. Returns (text, job) or (None, None)."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return None, None
    lf = Path(job['log_file'])
    if lf.exists():
        from loaders.base import tail_file  # local import: keep loaders out of installer's module-level imports
        return tail_file(lf, lines), job
    return '', job


# Log-file name patterns per installer kind. Install/update/uninstall jobs are
# written as {op}_{kind}_{ts}.log; Paiton/Strata/Radiance use their own names
# (plus a model-download variant). The Logs button on each card lists the most
# recent of these so users can review the last install/update/uninstall.
_INSTALLER_LOG_PATTERNS = {
    'paiton': r'^(?:paiton(?:_(download))?|uninstall_paiton)_(\d+)\.log$',
    'strata': r'^(?:strata(?:_(download))?|uninstall_strata)_(\d+)\.log$',
    'radiance': r'^(?:radiance(?:_(dl))?|uninstall_radiance)_(\d+)\.log$',
}

# Every installer card kind (for the "Updated:" date line + last-logs endpoint).
# Media/gateway slugs included: their uninstalls run as jobs and write
# uninstall_<slug> logs, so the cards can show "Uninstalled: <date>" too.
_LAST_LOG_KINDS = (
    'vllm', 'paiton', 'radiance', 'lmstudio', 'llamacpp', 'ollama', 'strata',
    'hermes', 'openviking', 'vcc', 'comfyui', 'guidellm', 'intel', 'qwen', 'codex', 'aider',
    'opencode', 'openclaw', 'openhands', 'localai', 'litellm',
    'invokeai', 'wangp', 'fugue', 'acestep', 'diffrhythm', 'musicgpt',
    'sglang', 'tensorrt', 'koboldcpp', 'llamafile', 'basalt',
)


def _installer_log_pattern(kind):
    """Regex matching one kind's install/update/uninstall log names.

    'kind' can reach here from the URL (CodeQL regex-injection / ReDoS), so
    every metacharacter is escaped — a kind is a literal name, never a
    pattern. (The route already allow-lists [a-z0-9]+; escaping keeps the
    builder honest for every caller.)
    """
    return _INSTALLER_LOG_PATTERNS.get(
        kind, rf'^(install|update|uninstall)_{re.escape(str(kind))}_(\d+)\.log$')


def latest_installer_log_times():
    """Newest install/update/uninstall log per kind, with its action word.

    Returns {kind: {"ts": mtime, "action": "install"|"update"|"uninstall"}
    or None} for every known kind — the installer cards show this as a small
    "Installed: date" / "Updated: date" / "Uninstalled: date" line under the
    Logs button.
    """
    import re as _re
    kind_rx = {}
    for kind in _INSTALLER_LOG_PATTERNS:
        kind_rx[kind] = _re.compile(_INSTALLER_LOG_PATTERNS[kind])
    generic_rx = {k: _re.compile(_installer_log_pattern(k)) for k in _LAST_LOG_KINDS}
    latest: dict = {k: None for k in _LAST_LOG_KINDS}
    if LOG_DIR.exists():
        for f in LOG_DIR.iterdir():
            if not f.is_file():
                continue
            for kind, rx in kind_rx.items():
                if rx.match(f.name):
                    try:
                        mt = f.stat().st_mtime
                    except OSError:
                        continue
                    if latest[kind] is None or mt > latest[kind]['ts']:
                        # paiton/strata/radiance log names carry the action
                        # only in the uninstall_ prefix; installs and
                        # downloads both count as "install"
                        act = 'uninstall' if f.name.startswith('uninstall_') else 'install'
                        latest[kind] = {'ts': mt, 'action': act}
                    break
            else:
                for kind, rx in generic_rx.items():
                    m = rx.match(f.name)
                    if m:
                        try:
                            mt = f.stat().st_mtime
                        except OSError:
                            continue
                        if latest[kind] is None or mt > latest[kind]['ts']:
                            latest[kind] = {'ts': mt, 'action': m.group(1)}
                        break
    return latest


def list_installer_logs(kind, limit=10):
    """Most recent install/update/uninstall logs for an installer kind.

    Returns a list of {file, action, mtime, size, running} dicts, newest first.
    A job currently running in memory (if any) is prepended with running=True
    — its log file is being written live, so polling shows progress.
    """
    rx = re.compile(_installer_log_pattern(kind))
    entries = []
    if LOG_DIR.exists():
        for f in LOG_DIR.iterdir():
            if not f.is_file():
                continue
            m = rx.match(f.name)
            if not m:
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            op = 'uninstall' if f.name.startswith('uninstall_') else (m.group(1) or 'install')
            entries.append({
                'file': f.name,
                'action': 'download' if op in ('download', 'dl') else op,
                'mtime': st.st_mtime,
                'size': st.st_size,
                'running': False,
            })
    entries.sort(key=lambda e: e['mtime'], reverse=True)
    entries = entries[:limit]
    # Prepend a running in-memory job for this kind (same log file, live).
    # Sub-kind jobs count too: a 'llamacpp-model' download belongs on the
    # 'llamacpp' card.
    with JOBS_LOCK:
        for job in JOBS.values():
            jkind = str(job.get('kind') or '')
            if (jkind != kind and not jkind.startswith(kind + '-')) or job.get('status') != 'running':
                continue
            lf = Path(job.get('log_file') or '')
            if not lf.exists():
                continue
            st = lf.stat()
            entries.insert(0, {
                'file': lf.name,
                'action': 'download' if 'download' in job['kind'] or 'dl' in job['kind'] else job['kind'].split('-')[0],
                'mtime': st.st_mtime,
                'size': st.st_size,
                'running': True,
                'job_id': job.get('job_id') or '',
            })
            break
    return entries


def read_installer_log(kind, filename, max_bytes=200_000):
    """Read the tail of one installer log file (bounded). Returns (text, ok).

    filename must be a bare name matching the kind's log pattern — the file is
    always resolved inside LOG_DIR (no path traversal).
    """
    if not re.fullmatch(r'[\w.-]+\.log', filename or ''):
        return '', False
    rx = re.compile(_installer_log_pattern(kind))
    if not rx.match(filename):
        return '', False
    lf = LOG_DIR / filename
    if not lf.is_file():
        return '', False
    try:
        size = lf.stat().st_size
        with open(lf, 'rb') as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # drop the partial first line
            data = fh.read()
        return data.decode('utf-8', errors='replace'), True
    except OSError:
        return '', False
