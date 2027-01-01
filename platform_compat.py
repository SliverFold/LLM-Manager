"""Linux/Windows differences in one place.

The manager was written for Linux (systemd, /proc, /sys, bash). Code that
reads the machine or spawns processes asks this module instead of assuming
Linux, so the Linux behaviour stays the same and Windows gets its own branch.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import psutil

IS_WINDOWS = sys.platform == 'win32'
IS_MAC = sys.platform == 'darwin'
REPO_DIR = os.path.dirname(os.path.abspath(__file__))

# Signals that exist on BOTH shards, resolved once. Windows has no SIGKILL, and
# its os.kill() terminates unconditionally for any value outside
# CTRL_C_EVENT/CTRL_BREAK_EVENT — so an escalation step has to name SIGTERM
# there instead of a signal that does not exist (a bare signal.SIGKILL is an
# AttributeError the moment the Windows shard reaches it).
SIG_TERM = signal.SIGTERM
SIG_KILL = getattr(signal, 'SIGKILL', signal.SIGTERM)


def _zombie(pid):
    """Is that pid a zombie - a child that exited and was never reaped?

    POSIX only; NT has no zombie state, which is why this never showed up while
    the Windows side was being built. It matters because the app starts its
    long-running jobs with ``subprocess.Popen`` and never waits on them, so after
    a stop the job's own pid lingers in the process table: ``psutil.pid_exists``
    answers True and ``os.getpgid`` still resolves it, while the process runs no
    code and holds no port. A caller that reads that as 'alive' reports a stopped
    engine or bench as Running indefinitely (measured on Linux: after
    ``kill_group`` the group leader is a zombie and both probes said True).
    """
    if IS_WINDOWS:
        return False
    try:
        return psutil.Process(int(pid)).status() == psutil.STATUS_ZOMBIE
    except (AttributeError, TypeError, ValueError, OSError, psutil.Error):
        # No status to read (gone, or a stub without the method): not a zombie.
        return False


def _group_has_live_member(pgid):
    """Fallback for a zombie group leader: the group is alive only if some other
    member of it is. Only paid for in that one case - the fast path stays a
    single ``os.getpgid``. Note there is no pgid to read off psutil (no such
    attribute; ``process_iter(['pgid'])`` raises ValueError), so the membership
    test has to be the syscall."""
    for pid in psutil.pids():
        if pid == pgid:
            continue  # the zombie leader itself
        try:
            if os.getpgid(pid) != pgid:
                continue
        except (AttributeError, OSError):
            continue  # permission, or a pid that exited mid-walk
        if not _zombie(pid):
            return True
    return False


def pid_alive(pid):
    """Cross-platform 'is this pid still there' probe. Do NOT use the usual
    os.kill(pid, 0): on Windows that path goes through TerminateProcess, so the
    liveness check kills the process it was asking about."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    return psutil.pid_exists(pid) and not _zombie(pid)


def group_alive(pgid):
    """Is that process group still there? Never os.killpg(pgid, 0), and never
    os.getpgid: neither exists on Windows, and killpg is a process-killer on the
    Windows paths where the equivalent call exists at all."""
    try:
        pgid = int(pgid)
    except (TypeError, ValueError):
        return False
    if IS_WINDOWS:
        return psutil.pid_exists(pgid)
    try:
        os.getpgid(pgid)
    except OSError:
        return False
    if not _zombie(pgid):
        return True
    return _group_has_live_member(pgid)


def kill_group(pgid, grace=5.0, escalate=True):
    """SIGTERM a process group, then (after `grace` seconds, if `escalate`) the
    hard kill. POSIX: real groups, one signal reaches the tree. Windows:
    killpg/getpgid do not exist, so the tree is walked with psutil from the group
    leader instead. grace=0 asks for the polite term only. Returns False when
    the group was already gone."""
    try:
        pgid = int(pgid)
    except (TypeError, ValueError):
        return False
    if IS_WINDOWS:
        if not psutil.pid_exists(pgid):
            return False
        return kill_tree(pgid, grace=grace if escalate else 0.0)
    try:
        os.killpg(pgid, SIG_TERM)
    except (ProcessLookupError, PermissionError):
        return False
    if grace <= 0 or not escalate:
        return True
    deadline = time.time() + grace
    while time.time() < deadline:
        time.sleep(0.1)
        if not group_alive(pgid):
            return True
    try:
        os.killpg(pgid, SIG_KILL)
    except OSError:
        pass
    return True


def kill_tree(pid, grace=5.0):
    """Stop a process and everything it spawned; False if it was already gone.
    Our long-running jobs start with start_new_session=True, so on POSIX the pid
    IS the group and one signal covers the tree. Windows has no process groups
    (os.getpgid/os.killpg raise AttributeError there), so walk the children with
    psutil, terminate bottom-up, and kill whatever is left after the grace."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if not IS_WINDOWS:
        if not group_alive(pid):
            return False
        kill_group(pid, grace=grace)
        return True
    try:
        parent = psutil.Process(pid)
        tree = parent.children(True)
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return False
    for proc in tree + [parent]:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    if grace > 0:
        _gone, alive = psutil.wait_procs(tree + [parent], timeout=grace)
        for proc in alive:
            try:
                proc.kill()
            except psutil.Error:
                pass
    return True


def _tolerant_subprocess_text():
    """Windows: one encoding for the manager, whatever the system code page.

    The launcher runs the backend in Python's UTF-8 mode (PYTHONUTF8=1), so
    files are read and written as UTF-8 like on Linux. Child programs
    (PowerShell, winget, cmd) still print in the console's code page (cp1250,
    cp1252, cp932, cp936...), and a text-mode subprocess decodes strictly: one
    unexpected byte in a localized message raised UnicodeDecodeError and
    failed the whole request. Text-mode subprocesses now replace bytes that do
    not decode, unless the caller chose its own `errors`. Linux untouched."""
    if not IS_WINDOWS or getattr(subprocess.Popen, '_llm_manager_tolerant', False):
        return
    original = subprocess.Popen.__init__

    def __init__(self, *args, **kwargs):
        if kwargs.get('errors') is None and (kwargs.get('text') or kwargs.get('universal_newlines')
                                             or kwargs.get('encoding')):
            kwargs['errors'] = 'replace'
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = __init__
    subprocess.Popen._llm_manager_tolerant = True


_tolerant_subprocess_text()

# systemd unit -> Windows scheduled task (windows\setup.ps1 registers them).
WIN_TASKS = {'vllm-manager-backend': 'LLM-Manager Backend',
             'vllm-manager-frontend': 'LLM-Manager Frontend'}


def windows_manager_ports():
    path = os.path.join(REPO_DIR, 'config', 'windows-ports.json')
    try:
        with open(path, encoding='utf-8-sig') as config:
            ports = json.load(config)
    except FileNotFoundError:
        ports = {}
    if not isinstance(ports, dict):
        raise ValueError(f'{path} must contain a JSON object')
    backend, frontend = ports.get('backend', 9000), ports.get('frontend', 3000)
    if any(type(port) is not int or not 1 <= port <= 65535 for port in (backend, frontend)):
        raise ValueError(f'{path} ports must be integers between 1 and 65535')
    if backend == frontend:
        raise ValueError(f'{path} backend and frontend ports must differ')
    return backend, frontend


def cpu_name():
    """CPU model string, or '' when it can't be read."""
    if IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as k:
                return str(winreg.QueryValueEx(k, 'ProcessorNameString')[0]).strip()
        except OSError:
            return ''
    if IS_MAC:
        for key in ('machdep.cpu.brand_string', 'hw.model'):
            try:
                name = subprocess.check_output(
                    ['/usr/sbin/sysctl', '-n', key],
                    stderr=subprocess.DEVNULL, text=True, timeout=2).strip()
            except (OSError, subprocess.SubprocessError, UnicodeError):
                continue
            if name:
                return name
        return ''
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith('model name'):
                    return line.split(':', 1)[1].strip()
    except OSError:
        pass
    return ''


def cpu_mhz():
    """Current CPU clock in MHz (Windows reports the base clock), 0.0 if unknown."""
    try:
        f = psutil.cpu_freq()
        return float(f.current) if f else 0.0
    except Exception:
        return 0.0


def ram_total_gib():
    return psutil.virtual_memory().total / 1024 ** 3


def root_path():
    """The system drive's root: '/' on Linux, e.g. 'C:\\' on Windows."""
    if IS_WINDOWS:
        return os.environ.get('SystemDrive', 'C:') + '\\'
    return '/'


def system_memory():
    """Keep the dashboard's used bytes consistent with psutil's percentage."""
    memory = psutil.virtual_memory()
    if IS_MAC:
        # Darwin's used counts active + wired, but percent uses total - available.
        return memory._replace(used=memory.total - memory.available)
    return memory


def system_storage(list_drives):
    """Return the disk summary and detail rows from the same startup sample on macOS."""
    usage = psutil.disk_usage(root_path())
    if not IS_MAC:
        return usage, list_drives()
    # The read-only system snapshot alone excludes user data. Don't sum
    # individual APFS volumes either: they share the same free space.
    used = usage.total - usage.free
    percent = round(100 * used / usage.total, 1) if usage.total else 0.0
    root = usage._replace(used=used, percent=percent)
    return root, macos_disks(root)


def macos_disks(root):
    """Show the startup disk once and local volumes mounted under /Volumes."""
    mounts = {'/': ('/', '')}
    try:
        for part in psutil.disk_partitions(all=False):
            if not part.device.startswith('/dev/disk'):
                continue
            if part.mountpoint == '/' or part.mountpoint.startswith('/Volumes/'):
                mounts[part.mountpoint] = (part.device, part.fstype)
    except OSError:
        pass

    out = []
    for path, (device, fstype) in mounts.items():
        try:
            usage = root if path == '/' else psutil.disk_usage(path)
        except OSError:  # removable volume disappeared between polls
            continue
        total = round(usage.total / 1024 ** 3, 1)
        out.append({'device': device, 'model': '', 'label': path,
                    'mount': path, 'fstype': fstype, 'size_gb': total,
                    'total_gb': total, 'used_gb': round(usage.used / 1024 ** 3, 1),
                    'percent': round(usage.percent, 1)})
    return out


def windows_disks():
    """Fixed drives on Windows, in the shape app._system_disks() returns."""
    out = []
    for p in psutil.disk_partitions(all=False):
        if 'cdrom' in p.opts or not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except (OSError, PermissionError):
            continue
        dev = p.device.rstrip('\\')
        out.append({'device': dev, 'model': '', 'label': dev,
                    'size_gb': round(u.total / 1024 ** 3, 1),
                    'mount': p.mountpoint, 'fstype': p.fstype,
                    'used_gb': round(u.used / 1024 ** 3, 1),
                    'total_gb': round(u.total / 1024 ** 3, 1),
                    'percent': round(u.percent, 1)})
    out.sort(key=lambda d: -(d['size_gb'] or 0))
    return out


def venv_python(venv_dir):
    """The python of a venv: <venv>/bin/python, or <venv>\\Scripts\\python.exe on Windows."""
    if IS_WINDOWS:
        return os.path.join(str(venv_dir), 'Scripts', 'python.exe')
    return os.path.join(str(venv_dir), 'bin', 'python')


def exe_name(base):
    """An executable's file name here: 'local-ai' on POSIX, 'local-ai.exe' on
    Windows. One rule, because the tell for a Windows backend is the same file
    under a different suffix and a backend that spells the suffix inline is a
    backend that forgets it."""
    return base + '.exe' if IS_WINDOWS else base


def venv_bin(venv_dir, base):
    """An executable installed INTO a venv: <venv>\\Scripts\\base.exe on Windows,
    <venv>/bin/base here. The directory differs as well as the name, which is why
    the two are not the same helper."""
    return os.path.join(str(venv_dir), 'Scripts' if IS_WINDOWS else 'bin', exe_name(base))


def uid_gid():
    """(uid, gid) of this process; (None, None) on Windows."""
    if IS_WINDOWS:
        return None, None
    return os.getuid(), os.getgid()


def hermes_bin_candidates():
    """Where the Hermes CLI can be on this box, in the order worth trying.

    Three copies of this list existed (the app, the gateway-restart route, the
    installer's detection), and none of them knew the native Windows install:
    Hermes keeps its data and its bin under %LOCALAPPDATA%\\hermes there -- the
    same location the friend setup script resolves, and the reason a Windows box
    with Hermes installed still got "hermes not found" from the skins and profile
    cards. ~/.hermes is the POSIX home; it can also exist on Windows as a WSL2
    install, which the native manager must not run.
    """
    hb = exe_name('hermes')
    out = []
    if IS_WINDOWS:
        for var in ('LOCALAPPDATA', 'APPDATA'):
            base = os.environ.get(var)
            if base:
                out.append(os.path.join(base, 'hermes', 'bin', hb))
    home = os.path.expanduser('~')
    out.append(os.path.join(home, '.hermes', 'hermes-agent', '.hermes', 'bin', hb))
    out.append(os.path.join(home, '.local', 'bin', hb))
    out.append(os.path.join(home, '.hermes', 'bin', hb))
    return out


def npm_bin_dirs():
    """Directories an npm-installed CLI's launcher lives in, worth trying first.

    Measured on the Windows test VM (npm 11.21.3, node 26): the global prefix is
    %APPDATA%\\npm, that directory is on PATH even before npm has created it, and
    the launchers are batch files named <name>.cmd. On POSIX, ~/.npm-global/bin is
    where the manager's own npm installs land when /usr is not writable
    (installer.npm_install sets that prefix), so a detection that only asks PATH
    misses a tool the manager installed itself.
    """
    out = []
    prefix = os.environ.get('NPM_CONFIG_PREFIX')
    if prefix:
        # npm treats the prefix as the bin directory itself on Windows and as its
        # parent on POSIX.
        out.append(prefix if IS_WINDOWS else os.path.join(prefix, 'bin'))
    if IS_WINDOWS:
        appdata = os.environ.get('APPDATA')
        if appdata:
            out.append(os.path.join(appdata, 'npm'))
    else:
        out.append(os.path.join(os.path.expanduser('~'), '.npm-global', 'bin'))
    return out


def npm_global_modules_dirs():
    """Where a global npm package's own tree sits, for reading its package.json."""
    if IS_WINDOWS:
        appdata = os.environ.get('APPDATA')
        prefix = os.environ.get('NPM_CONFIG_PREFIX')
        roots = []
        if prefix:
            roots.append(os.path.join(prefix, 'node_modules'))
        if appdata:
            roots.append(os.path.join(appdata, 'npm', 'node_modules'))
        return roots
    return [os.path.join(os.path.expanduser('~'), '.npm-global', 'lib', 'node_modules'),
            '/usr/lib/node_modules', '/usr/local/lib/node_modules']


def npm_cli_path(name):
    """Resolve an npm-installed CLI to a path that can actually be exec'd here.

    Measured on the Windows test VM against a real npm-shaped shim
    (%APPDATA%\\npm\\probe-cli.cmd, run from the manager's own venv):

        shutil.which('probe-cli')            -> that .cmd (PATH already had the dir)
        os.access(<the .cmd>, os.X_OK)       -> True   (an X_OK gate is not a break)
        Popen([<full path to the .cmd>])     -> rc 0   (no 'cmd /c' wrapper needed)
        Popen(['probe-cli'])                 -> FileNotFoundError WinError 2
        Popen(['probe-cli.cmd'])             -> rc 0

    So the trap is the bare NAME, not the extension: CreateProcess applies neither
    PATH nor PATHEXT to a name without a suffix, which means the string
    shutil.which resolves is NOT a string Popen accepts. Callers get a full path
    from here and must never fall back to the bare command.
    """
    found = shutil.which(name)
    if found:
        return found
    for d in npm_bin_dirs():
        for cand in ((name, name + '.cmd', name + '.bat', name + '.ps1') if IS_WINDOWS
                     else (name,)):
            p = os.path.join(d, cand)
            if os.path.isfile(p) and (IS_WINDOWS or os.access(p, os.X_OK)):
                return p
    return None


def docker_bin_dirs():
    """Directories Docker Desktop puts its CLI in (Windows).

    The desktop installer writes docker.exe under its own program folder and only
    adds that folder to PATH when the desktop app is first run, for the account
    that ran it. A Manager that starts before that -- or runs as another account,
    or over SSH -- gets 'docker not found' from shutil.which and from every
    subprocess.run(['docker', ...]) on a machine where Docker is installed and
    working. Program Files is where the default install lands; LOCALAPPDATA
    covers a per-user install. POSIX is empty by design: there the package
    manager puts docker in /usr/bin, and install_docker.sh is what puts it there.
    The guard makes that sentence true rather than implied: the env vars exist on
    every Windows-shaped test host too, so an unguarded scan hands a POSIX caller
    three Windows paths it can never use.
    """
    if not IS_WINDOWS:
        return []
    out = []
    for env in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        base = os.environ.get(env)
        if base:
            out.append(os.path.join(base, 'Docker', 'Docker', 'resources', 'bin'))
    return out


def docker_cli_path():
    """Absolute path of the docker CLI, or None when this machine has none.

    PATH first, then the Docker Desktop folders: the same trap npm_cli_path
    documents for npm launchers. This one decides whether the dashboard tells the
    user Docker is not installed, so a PATH-only answer is a wrong answer."""
    found = shutil.which('docker')
    if found:
        return found
    for d in docker_bin_dirs():
        for cand in (('docker.exe', 'docker') if IS_WINDOWS else ('docker',)):
            p = os.path.join(d, cand)
            if os.path.isfile(p):
                return p
    return None


def ensure_docker_on_path():
    """Add Docker Desktop's bin folder to this process's PATH; return it, or ''.

    One fix instead of forty: the docker CLI is called BY NAME from the installer,
    the loaders and the service-control code (~40 call sites), so resolving every
    one of them through docker_cli_path would drift. Fixing the process PATH once
    at import makes shutil.which, subprocess.run(['docker', ...]) and the install
    jobs this process spawns all see the same docker. Nothing happens on POSIX, or
    when docker already resolves, so the Linux path stays byte-identical."""
    if not IS_WINDOWS or shutil.which('docker'):
        return ''
    path = os.environ.get('PATH', '')
    for d in docker_bin_dirs():
        if d in path.split(os.pathsep):
            # Already done -- this runs at import and may be called again. The
            # folder is on PATH, so appending it a second time would only grow it.
            return ''
        if os.path.exists(os.path.join(d, 'docker.exe')):
            os.environ['PATH'] = path + os.pathsep + d
            return d
    return ''


def detached_kwargs():
    """Popen kwargs for a child that must outlive the request/backend."""
    if IS_WINDOWS:
        # Not DETACHED_PROCESS: PowerShell started without a console exits
        # at once without running its script. A hidden console works. The
        # getattr is only for tests that fake IS_WINDOWS on a POSIX runner,
        # where these two constants are absent from the subprocess module;
        # on Windows both exist and the flags are what matter.
        flags = (getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                 | getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return {'creationflags': flags}
    return {'start_new_session': True}


def script_argv(path):
    """Command that runs a start/stop script: PowerShell for .ps1, bash otherwise."""
    if str(path).lower().endswith('.ps1'):
        return ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(path)]
    return ['bash', str(path)]


def manager_log_path(component):
    """Windows: the log windows\\launcher.ps1 writes for 'backend' / 'frontend'."""
    return os.path.join(os.path.expanduser('~'), 'logs', f'llm-manager-{component}.log')


def restart_manager_windows(component='backend', delay=1, log_file=None):
    """Restart a manager component through windows\\manager.ps1, detached: when
    the component is the backend, the script kills this very process.

    Returns the Popen so a caller can at least catch a restart that fails FAST
    (bad script path, no .venv next to the checkout, execution policy). Without
    that handle every caller was blind: the updater answered 'the UI is
    reloading' on the strength of a process nobody ever checked.

    log_file: capture stdout+stderr there instead of throwing them away.

    No -BindHost here on purpose: the bind address lives in config/security.env
    (phone access on/off) and windows\\launcher.ps1 re-reads it on every start.
    Passing os.environ['HOST'] would re-pin the loopback value this process was
    started with and silently undo a Networking toggle."""
    argv = script_argv(os.path.join(REPO_DIR, 'windows', 'manager.ps1')) + [
        'restart', '-Component', component, '-DelaySeconds', str(delay)]
    if log_file:
        out, err = open(log_file, 'w', encoding='utf-8', errors='replace'), subprocess.STDOUT
    else:
        out, err = subprocess.DEVNULL, subprocess.DEVNULL
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                            stderr=err, **detached_kwargs())


WIN_FW_GROUP = 'LLM Manager'
WIN_FW_RULE_NAME = 'LLM-Manager-LAN'
WIN_FW_DISPLAY_NAME = 'LLM Manager dashboard (LAN)'


def win_fw_commands(ports=(9000, 3000)):
    """(create, remove) one-liners for the LAN firewall rules.

    The parameter names here are the ones Windows PowerShell 5.1 actually binds:
    `New-NetFirewallRule` takes `-Group`, while `-DisplayGroup` exists only as a
    *filter* on Get/Set/Remove. Asking New for `-DisplayGroup` fails at parameter
    binding — before the firewall is touched — and it failed on every Windows
    machine, on every toggle: Networking went on, the launcher bound 0.0.0.0, the
    firewall stayed shut, and the message that came back blamed a missing
    administrator that was never the problem. `-Name` is set too so the removal
    matches the rule by id even if the display string changes later.
    """
    joined = ','.join(str(int(p)) for p in ports)
    create = (
        f"Remove-NetFirewallRule -Name '{WIN_FW_RULE_NAME}' -ErrorAction SilentlyContinue; "
        f"New-NetFirewallRule -Name '{WIN_FW_RULE_NAME}' "
        f"-DisplayName '{WIN_FW_DISPLAY_NAME}' -Group '{WIN_FW_GROUP}' "
        "-Direction Inbound -Action Allow "
        f"-Protocol TCP -LocalPort {joined} -RemoteAddress LocalSubnet -Profile Any "
        "| Out-Null")
    remove = (
        f"Remove-NetFirewallRule -Name '{WIN_FW_RULE_NAME}' -ErrorAction SilentlyContinue; "
        f"Remove-NetFirewallRule -DisplayGroup '{WIN_FW_GROUP}' "
        "-ErrorAction SilentlyContinue")
    return create, remove


def _fw_needs_admin(err):
    """Only an actual access denial means elevation; anything else must not be
    reported as 'needs administrator' or the real cause disappears."""
    low = (err or '').lower()
    return any(k in low for k in ('access is denied', 'permission denied',
                                  'denied access', 'administrat'))


# --- netsh fast path for the read-only firewall probes (0.5.593) -------------
# Measured on the Windows test VM at 0.5.592 (Windows PowerShell 5.1, cold):
#   Get-NetFirewallRule -Name …                    4.0 s
#   … | Get-NetFirewallPortFilter + AddressFilter  9.1 s
#   the Block-rule scan (rule -> application filter) 5.2 s
#   Get-NetFirewallProfile                         4.9 s
# Settings -> Networking calls the first three inside one GET /api/phone-access,
# so the panel sat reading 'checking' for ~10 s every time it was opened
# (measured: 10.4 s on the guest vs 0.004 s on Linux). `netsh advfirewall`
# answers the same three questions in 0.05-0.34 s, with no elevation and no
# PowerShell startup at all.
#
# The catch is that netsh's output is localized — the labels ('Rule Name:',
# 'Action:', 'Enabled:') and their values ('Yes'/'No', 'ON'/'OFF') are English
# only on English Windows. Every fast path below is therefore gated on actually
# seeing the labels it is about to parse; anything else falls back to the cmdlet
# query, which is slow but locale-proof. A parser that guessed at 'Ja' instead of
# 'Yes' would report a healthy firewall for a broken one, and that is the one
# mistake this panel is not allowed to make.
def _netsh(args, timeout=30):
    return subprocess.run(['netsh', 'advfirewall'] + list(args),
                          capture_output=True, text=True, timeout=timeout)


def _netsh_rule_blocks(text):
    """A netsh rule dump -> [{'label': value}, ...].

    netsh separates rules with a blank line and puts a dashed separator right
    under each 'Rule Name:'. Values are split on the FIRST colon so a program
    path ('Program:  C:\\users\\x\\python.exe') survives intact.
    """
    blocks = []
    for raw in (text or '').replace('\r', '').split('\n\n'):
        fields = {}
        for line in raw.splitlines():
            line = line.rstrip()
            if not line or line.lstrip().startswith('-'):
                continue
            if ':' in line:
                key, val = line.split(':', 1)
                fields[key.strip()] = val.strip()
        if fields:
            blocks.append(fields)
    return blocks


def _netsh_labels_present(text, needed):
    """True when the dump really carries the English labels we are about to read.

    This is the locale gate: no 'Action:' label means this netsh is speaking
    another language, and the cmdlet path has to answer instead.
    """
    return all(re.search(rf'(?m)^{re.escape(lbl)}\s*:', text or '') for lbl in needed)


def _lan_rule_missing_note():
    return ('The Windows Firewall has no LAN allow rule for this Manager, so a '
            'phone on the same network cannot reach it even though Networking is '
            'on. Switch Networking off and on again to recreate it; if that '
            'fails it needs administrator once.')


def _lan_state_judged(enabled, ports_here, remote, wanted, joined):
    """The decision table both probes share.

    One copy on purpose: the netsh fast path and the cmdlet fallback must never
    disagree about what 'ok' means, or the same machine reads healthy in one
    panel and broken in the other.
    """
    en = (enabled or '').strip()
    if en not in ('True', 'Yes'):
        return 'disabled', ('The LAN firewall rule exists but is switched off, so a phone '
                            'cannot reach the dashboard. Switch Networking off and on again.')
    got = {p.strip() for p in (ports_here or '').split(',') if p.strip()}
    if 'Any' in got:
        return 'wide', ('The LAN firewall rule allows every TCP port from the local '
                        "subnet, not just this Manager's. Switch Networking off and on "
                        'again to narrow it.')
    if not all(str(p) in got for p in wanted):
        return 'stale', (f'The LAN firewall rule covers {ports_here or "no ports"}, not the '
                         f'ports this Manager listens on ({joined}). Switch Networking off and '
                         'on again to rewrite it.')
    if (remote or '').strip() != 'LocalSubnet':
        return 'wide', (f'The LAN firewall rule accepts {remote} rather than LocalSubnet, so it '
                        'is broader than this Manager ever asks for. Switch Networking off and '
                        'on again to narrow it.')
    return 'ok', ''


def _lan_rule_fast(wanted, joined):
    """(state, note) from netsh, or None when netsh cannot be trusted here."""
    try:
        r = _netsh(['firewall', 'show', 'rule', f'name={WIN_FW_DISPLAY_NAME}'], timeout=20)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    text = (r.stdout or '').replace('\r', '')
    if 'No rules match' in text:
        return 'missing', _lan_rule_missing_note()
    blocks = [b for b in _netsh_rule_blocks(text)
              if b.get('Rule Name', '').strip() == WIN_FW_DISPLAY_NAME]
    # localized labels, an unexpected shape, or a rule netsh printed without the
    # fields this judgement needs: the cmdlet path answers instead
    if not blocks or not _netsh_labels_present(text, ('Enabled', 'LocalPort', 'RemoteIP')):
        return None
    # -Group is what the toggle sets; a same-named rule that isn't ours (a hand
    # copy, or something else that borrowed the name) must not be judged as ours.
    ours = [b for b in blocks if b.get('Grouping', '').strip() in (WIN_FW_GROUP, '')]
    if len(ours) != 1:
        return None
    b = ours[0]
    return _lan_state_judged(b.get('Enabled'), b.get('LocalPort'),
                             b.get('RemoteIP'), wanted, joined)


def win_firewall_status():
    """'on' / 'off' / 'unknown' — is Windows actually filtering inbound?

    Networking diagnostics used to print 'unknown' for every Windows install,
    which reads as "no idea what the firewall is doing" on the one platform
    where the firewall is the thing that breaks LAN access. Reading the three
    profiles' Enabled flags needs no elevation. 'on' if ANY profile is enabled:
    for a LAN caller the question is whether something will filter its SYN, and
    one enabled profile is enough to do that."""
    if not IS_WINDOWS:
        return 'unknown'
    try:
        r = _netsh(['show', 'allprofiles', 'state'], timeout=15)
        states = re.findall(r'(?m)^State\s+(ON|OFF)\s*$', (r.stdout or '').replace('\r', ''))
        if r.returncode == 0 and states:
            return 'on' if 'ON' in states else 'off'
    except Exception:
        pass
    try:
        r = _powershell("(Get-NetFirewallProfile | "
                        "ForEach-Object { [int][bool]$_.Enabled }) -join ','",
                        timeout=15)
    except Exception:
        return 'unknown'
    flags = [f for f in (r.stdout or '').strip().split(',') if f in ('0', '1')]
    if not flags:
        return 'unknown'
    return 'on' if '1' in flags else 'off'


def watched_interpreters():
    """Every interpreter image this process could be matched by.

    A Windows venv's python.exe is a stub that re-execs the base interpreter:
    the running process image is C:\\...\\Python312\\python.exe while
    sys.executable reports the .venv path. Windows keys program-scoped firewall
    rules on the image, so watching only sys.executable read a clean firewall on
    a machine where a Block rule for the base python.exe was dropping every LAN
    SYN. Both paths cost nothing to check."""
    out = []
    for path in (sys.executable, getattr(sys, '_base_executable', None),
                 os.path.realpath(sys.executable)):
        if path and path not in out:
            out.append(path)
    return out


def find_program_block_rules(exes):
    """Enabled inbound Block rules that name one of these executables.

    Windows writes rules like this by itself when a firewall prompt is
    dismissed: 'Allow access on private networks only' leaves a
    Public-profile Block for that program covering every port. A Block
    outranks the scoped Allow we create, so a Manager running on that
    interpreter can bind 0.0.0.0, hold an enabled Allow rule for its own port,
    and still drop every LAN SYN. Measured on a real install: the pairing URL
    timed out forever, and the moment those two python.exe blocks were flipped
    to Allow the same request answered 403 — the Manager's own auth wall, which
    proves the drop was the firewall and not the bind.

    Returns [{'program','name','profile'}]; [] when nothing conflicts.
    """
    if not IS_WINDOWS:
        return []
    wanted = [str(e).lower() for e in (exes or ()) if e]
    if not wanted:
        return []
    # netsh first: the whole inbound dump (274 rules on the test VM) comes back
    # and parses in 0.34 s against the cmdlet query's 5.2 s. `verbose` is what
    # adds the Program field — without it a program-scoped rule is invisible.
    try:
        r = _netsh(['firewall', 'show', 'rule', 'dir=in', 'name=all', 'verbose'], timeout=60)
        text = (r.stdout or '').replace('\r', '')
        if r.returncode == 0 and _netsh_labels_present(text, ('Rule Name', 'Action', 'Enabled')):
            hits = []
            for block in _netsh_rule_blocks(text):
                prog = block.get('Program', '').strip()
                if (prog and prog.lower() in wanted
                        and block.get('Action', '').strip().lower() == 'block'
                        and block.get('Enabled', '').strip().lower() == 'yes'):
                    hits.append({'program': prog,
                                 'name': block.get('Rule Name', '').strip() or prog,
                                 'profile': block.get('Profiles', '').strip() or 'Any'})
            return hits
    except Exception:
        pass
    lst = ','.join(ps_quote(e) for e in wanted)
    # The program lives on the rule's *application filter*, not on the rule
    # object: $_.Program is null for anything not program-scoped, and calling
    # ToLower() on it kills the whole Where-Object pipeline mid-flight (measured
    # on the machine this function exists for). Join from rule to filter, and let
    # -contains do its native case-insensitive compare.
    script = (f"$ex = @({lst}); "
              "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True | "
              "Get-NetFirewallApplicationFilter | "
              "Where-Object { $ex -contains $_.Program } | "
              "ForEach-Object { $r = $_ | Get-NetFirewallRule; "
              "$_.Program + [char]124 + $r.Name + [char]124 + $r.Profile }")
    try:
        r = _powershell(script, timeout=60)
    except Exception:
        # A diagnostics panel and a settings toggle must not fall over because a
        # read-only firewall query failed; silence here just means "no conflict
        # sentence", which is what this function already returns most of the time.
        return []
    found = []
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split('|')]
        if len(parts) == 3:
            found.append({'program': parts[0], 'name': parts[1], 'profile': parts[2]})
    return found


def block_rule_note(clash):
    """The sentence that names a conflict, or '' when there is none. It hands
    over the command rather than running it: the block usually encodes something
    the user actually clicked, so silently reversing their decision is not ours
    to make."""
    if not clash:
        return ''
    first = clash[0]
    more = f' (+{len(clash) - 1} more)' if len(clash) > 1 else ''
    fix = ('powershell -Command "Set-NetFirewallRule -Name '
           f"{ps_quote(first['name'])} -Action Allow\"")
    return (' But Windows is also BLOCKING '
            f"{first['program']} on {first['profile']} networks{more} — a rule "
            'from a dismissed firewall prompt that outranks ours, so LAN callers '
            f'still time out until it is cleared. Run: {fix}')


def set_lan_firewall_rules(enable, ports=(9000, 3000), watch=()):
    """Windows has no equivalent of systemd's EnvironmentFile, and its firewall
    denies inbound by default, so a LAN-exposed dashboard also needs scoped
    rules — without them phone access binds 0.0.0.0 and still refuses every
    connection. Rules are limited to LocalSubnet callers (never the whole
    internet-facing scope) and removed again when Networking goes off.
    Returns (ok, message); the message reports the real failure — elevation only
    when the OS said access denied — because the toggle otherwise looks like it
    worked while every LAN caller times out. `watch` names executables to look
    for a blocking rule (the Manager's own interpreter): a Block for that
    program outranks the Allow just created, so the success message has to say
    so rather than promise access the firewall is refusing."""
    if not IS_WINDOWS:
        return True, ''
    joined = ','.join(str(int(p)) for p in ports)
    create, remove = win_fw_commands(ports)
    if not enable:
        _powershell(remove, timeout=60)
        return True, ''          # idempotent: nothing to do if there were none
    r = _powershell(create, timeout=60)
    if r.returncode == 0:
        return True, (f'Firewall opened for LAN callers on port(s) {joined}.'
                      + block_rule_note(find_program_block_rules(watch)))
    err = (r.stderr or r.stdout or '').strip().replace('\r', ' ')[:200]
    paste = ("powershell -Command \"New-NetFirewallRule -DisplayName "
             f"'{WIN_FW_DISPLAY_NAME}' -Group '{WIN_FW_GROUP}' -Direction Inbound "
             f"-Action Allow -Protocol TCP -LocalPort {joined} "
             "-RemoteAddress LocalSubnet -Profile Any\"")
    admin = ' (needs administrator once)' if _fw_needs_admin(err) else ''
    return False, (f'Could not open the Windows Firewall{admin}. '
                   f'Paste this into an elevated PowerShell: {paste}. ({err})')



def lan_firewall_state(ports=(9000, 3000), watch=()):
    """Read-only: what a LAN caller would actually meet on Windows right now.

    Returns (state, note) with state in ok|missing|disabled|stale|wide|blocked|
    unknown. Only the Networking toggle's POST (re)creates the allow rule, so
    every other way it can vanish leaves the config saying networking is ON while
    the firewall is shut. Measured on the test VM after an uninstall: the
    dashboard gave a bare connect failure on :3000 from the LAN — not even the
    auth wall's 403 — while Settings still showed Networking on and the API said
    enabled:true. Repairing stays set_lan_firewall_rules' job; this only refuses
    to let 'enabled: true' stand in for 'a phone can reach it'.
    """
    if not IS_WINDOWS:
        return 'ok', ''
    wanted = [int(p) for p in ports]
    joined = ','.join(str(p) for p in wanted)
    verdict = _lan_rule_fast(wanted, joined)
    if verdict is None:
        verdict = _lan_state_from_cmdlets(wanted, joined)
    state, note = verdict
    if state != 'ok':
        return state, note
    clash = find_program_block_rules(watch)
    if clash:
        names = ', '.join(sorted({str(c['program']) for c in clash}))
        return 'blocked', (f'A Windows Firewall block rule for {names} outranks the allow rule. '
                           + block_rule_note(clash))
    return 'ok', ''


def _lan_state_from_cmdlets(wanted, joined):
    """The PowerShell answer to the same question: locale-proof, ~9 s.

    netsh's labels are English-only, so the fast path returns None on a
    non-English Windows and this takes over — a German or French install still
    gets a real state instead of 'unknown'. The judgement itself lives in
    _lan_state_judged so both probes read the rule the same way.
    """
    q = (f"$r = Get-NetFirewallRule -Name {ps_quote(WIN_FW_RULE_NAME)} "
         "-ErrorAction SilentlyContinue; "
         "if (-not $r) { 'absent' } else { "
         "$p = $r | Get-NetFirewallPortFilter; "
         "$ports = ($p.LocalPort | Where-Object { $_ -ne 'Any' }) -join ','; "
         "$en = [string]$r.Enabled; "
         "$ra = ($r | Get-NetFirewallAddressFilter).RemoteAddress -join ','; "
         "'present|' + $en + '|' + $ports + '|' + $ra }")
    out = (_powershell(q, timeout=30).stdout or '').strip().splitlines()
    line = out[-1].strip() if out else ''
    if line == 'absent':
        return 'missing', _lan_rule_missing_note()
    if not line.startswith('present|'):
        # The query itself failed (Firewall service off, cmdlets missing). Do not
        # upgrade "cannot tell" into "ok".
        return 'unknown', 'Could not read the Windows Firewall state, so LAN access is unverified.'
    _, en, ports_here, remote = line.split('|', 3)
    return _lan_state_judged(en, ports_here, remote, wanted, joined)


def powershell(command, timeout=30):
    """Run a PowerShell one-liner (read-only queries: WMI, task state, CIM).
    Public because the app needs those too, not only this module."""
    return _powershell(command, timeout=timeout)


def _powershell(command, timeout=30):
    return subprocess.run(['powershell', '-NoProfile', '-Command', command],
                          capture_output=True, text=True, timeout=timeout)


def win_task_states():
    """{unit: 'Ready'|'Running'|'Disabled'|...} for the installed manager tasks.

    'Disabled' cannot come from $_.State. Measured on the Windows test machine:
    Disable-ScheduledTask while the task's process is still running leaves
    State='Running' (the store's own 'Scheduled Task State' column says
    Disabled, and the CIM wrapper's .Enabled/.Definition.Settings.Enabled both
    read empty), so a state-only read reports an autostart-off Manager as
    autostart-on. That is not cosmetic: installer.openviking_status() asks
    exactly this question and would keep promising 'the Manager brings Viking
    back after a reboot' to someone who just turned that off. Task Scheduler's
    export XML is machine-format (never localized) and carries
    <enabled>false</enabled> only when the task is disabled, so that is the flag.
    """
    names = ','.join(ps_quote(n) for n in WIN_TASKS.values())
    r = _powershell(
        'foreach ($n in @(' + names + ')) { '
        '$t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue; '
        'if (-not $t) { continue }; '
        '$x = (schtasks /Query /TN $n /XML 2>$null) -join ""; '
        "$t.TaskName + [char]124 + $t.State + [char]124 + "
        "($x -match '(?i)<enabled>false</enabled>') }")
    by_task = {}
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split('|', 2)]
        if len(parts) < 2 or not parts[0]:
            continue
        off = len(parts) > 2 and parts[2].lower() == 'true'
        by_task[parts[0]] = 'Disabled' if off else parts[1]
    return dict((unit, by_task[t]) for unit, t in WIN_TASKS.items() if t in by_task)


def set_win_tasks_enabled(enabled):
    """Turn the Manager's autostart tasks on/off; returns (ok, output).

    Disable-ScheduledTask does not stop a running task, and that matches the
    systemd twin (`systemctl --user disable` leaves a running unit running):
    this answers "does it come back on its own". Since 0.5.587 the tasks carry a
    machine-start trigger as well as the logon one, so this single switch covers
    both, and win_task_states() reads back the same flag.
    """
    verb = 'Enable-ScheduledTask' if enabled else 'Disable-ScheduledTask'
    names = ','.join(ps_quote(n) for n in WIN_TASKS.values())
    r = _powershell(f'foreach ($n in @({names})) {{ {verb} -TaskName $n -ErrorAction Stop | Out-Null }}')
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def run_script(path, timeout, env=None):
    """Run a start/stop script; returns CompletedProcess with text stdout/stderr.

    Linux: same as subprocess.run(['bash', path], capture_output=True, text=True).
    Windows: output goes to temp files, not pipes. A server the script starts
    with Start-Process inherits the script's std handles; with pipes, run()
    would wait until that server exits.
    """
    argv = script_argv(path)
    if not IS_WINDOWS:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    import tempfile
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as out, \
            tempfile.TemporaryFile(mode='w+', encoding='utf-8', errors='replace') as err:
        rc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                            timeout=timeout, env=env).returncode
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(argv, rc, out.read(), err.read())


def process_regex(pattern):
    """Compile a service's process_pattern. Case-insensitive on Windows, where
    file names are: a llama-server found on PATH can run as `llama-server.EXE`,
    which a pattern written as `llama-server(?:\\.exe)?` must still match.
    Raises re.error like re.compile."""
    import re
    return re.compile(pattern, re.IGNORECASE if IS_WINDOWS else 0)


def pids_matching(pattern):
    """`pgrep -f pattern`: pids whose command line matches the regex (not ours)."""
    if not IS_WINDOWS:
        r = subprocess.run(['pgrep', '-f', pattern], capture_output=True, text=True, timeout=10)
        return [int(p) for p in r.stdout.split() if int(p) != os.getpid()]
    import re
    try:
        rx = process_regex(pattern)
    except re.error:
        return []
    out = []
    for p in psutil.process_iter(['pid', 'cmdline']):
        try:
            cmd = ' '.join(p.info['cmdline'] or [])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if p.pid != os.getpid() and cmd and rx.search(cmd):
            out.append(p.pid)
    return out


def kill_matching(pattern):
    """`pkill -9 -f pattern`."""
    if not IS_WINDOWS:
        subprocess.run(['pkill', '-9', '-f', pattern], capture_output=True, text=True)
        return
    for pid in pids_matching(pattern):
        try:
            psutil.Process(pid).kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def ps_quote(s):
    """A PowerShell single-quoted string literal."""
    return "'" + str(s).replace("'", "''") + "'"


def ps_native_arg(s):
    """A PowerShell literal for one argument of a native exe. Windows
    PowerShell 5.1 drops bare double quotes inside native arguments, so they
    go in as \\" (JSON flags like --compilation-config need them)."""
    return ps_quote(str(s).replace('"', '\\"'))


def ps1_start(exe, arg_line, env, log_file, pid_file, message, pre='', post=''):
    """PowerShell start script: launch exe hidden, stderr+stdout to logs, save the pid.

    arg_line is the whole argument string (paths inside it double-quoted):
    Windows PowerShell 5.1 joins an -ArgumentList array without quoting.
    pre/post: extra PowerShell run before the launch / after the pid is saved.
    """
    lines = ["$ErrorActionPreference = 'Stop'"]
    if pre:
        lines.append(pre.rstrip('\n'))
    lines += [f'$env:{k} = {ps_quote(v)}' for k, v in env.items()]
    lines += [
        f'$log = {ps_quote(log_file)}',
        'New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null',
        f'$p = Start-Process -FilePath {ps_quote(exe)} -ArgumentList {ps_quote(arg_line)} '
        '-RedirectStandardError $log -RedirectStandardOutput "$log.out" -WindowStyle Hidden -PassThru',
        f'Set-Content -Path {ps_quote(pid_file)} -Value $p.Id',
    ]
    if post:
        lines.append(post.rstrip('\n'))
    lines.append(f'Write-Output {ps_quote(message)}')
    return '\n'.join(lines) + '\n'


def ps1_stop(pid_file, image_name, cmd_contains, message):
    """PowerShell stop script: kill the saved pid, then any image_name process
    whose command line contains cmd_contains (a server started by hand)."""
    lines = [
        f'$pidFile = {ps_quote(pid_file)}',
        'if (Test-Path $pidFile) {',
        '    Stop-Process -Id ([int](Get-Content $pidFile)) -Force -ErrorAction SilentlyContinue',
        '    Remove-Item $pidFile -ErrorAction SilentlyContinue',
        '}',
        f"Get-CimInstance Win32_Process -Filter \"Name='{image_name}'\" |",
        # The compare has to be case-insensitive. .NET's String.Contains is
        # ORDINAL, and a stored dir vs a reported command line differ in case
        # routinely (C:\Users\j vs c:\users\j after a task or a re-created
        # path), so a case-sensitive match silently misses the server we mean
        # and the next start dies on a port that is already bound.
        # windows/manager.ps1 lowercases both sides; these two stop paths have
        # to agree, or Stop works from one entry point and not the other.
        f'    Where-Object {{ $_.CommandLine -and $_.CommandLine.ToLower().Contains('
        f'{ps_quote(cmd_contains.lower())}) }} |',
        '    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }',
        f'Write-Output {ps_quote(message)}',
    ]
    return '\n'.join(lines) + '\n'
