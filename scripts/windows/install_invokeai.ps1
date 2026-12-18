# Install or update InvokeAI on Windows (install_invokeai.sh equivalent):
# a git checkout at <Dir> plus a venv at <Dir>\.venv, then invokeai from that
# checkout.   install_invokeai.ps1 [-Dir <path>] [-DryRun]
#
# InvokeAI publishes NO GitHub release assets on any platform (checked the five
# newest releases), so there is nothing to download the way the single-binary
# backends do -- upstream's supported Windows path is the same Python install we
# run on Linux. uv is preferred when present (fast, and it resolves the torch
# backend), otherwise a stock venv + pip.
#
# GPU vendors: NVIDIA gets uv's automatic CUDA torch pick, exactly like POSIX.
# AMD and Intel are NOT wired to GPU acceleration here -- POSIX only wires AMD
# (by pre-seeding the ROCm torch trio from AMD's Linux index, which has no
# Windows equivalent we have verified), and POSIX's Intel path already falls back
# to CPU. So a non-NVIDIA Windows box installs CPU torch and says so out loud
# instead of pretending to match Linux.
#
# Layout note: the launcher lands at <Dir>\.venv\Scripts\invokeai-web.exe
# (Windows venvs use Scripts, not bin) -- installer.detect_media_backend looks
# for exactly that, so keep this script's venv path and the tell in step.
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'invokeai'),
    [switch]$DryRun
)
# Continue, not Stop: pip writes progress to stderr, which Windows PowerShell
# 5.1 would otherwise turn into terminating errors. Exit codes are checked.
$ErrorActionPreference = 'Continue'
function Log($m) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" }
function Fail($m) { Log "ERROR: $m"; exit 1 }
function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    # Sentinel first: a command that is not on PATH never sets LASTEXITCODE, and
    # with ErrorActionPreference=Continue execution goes on, so a stale 0 read
    # as PASS for a command that never ran.
    $global:LASTEXITCODE = -1
    & $cmd
    if ($LASTEXITCODE -ne 0) { Fail "$what failed (exit $LASTEXITCODE)" }
}

$repo = 'https://github.com/invoke-ai/InvokeAI'
$venv = Join-Path $Dir '.venv'
$venvPy = Join-Path $venv 'Scripts\python.exe'
$venvWeb = Join-Path $venv 'Scripts\invokeai-web.exe'

$uv = Get-Command uv -ErrorAction SilentlyContinue
$py = @()
if (-not $uv) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        # InvokeAI supports 3.10-3.12; the POSIX installer creates 3.12.
        foreach ($v in '3.12', '3.11', '3.10') {
            & py "-$v" --version *> $null
            if ($LASTEXITCODE -eq 0) { $py = @('py', "-$v"); break }
        }
    }
    if (-not $py -and (Get-Command python -ErrorAction SilentlyContinue)) { $py = @('python') }
    if (-not $py) { Fail 'no Python found (install Python 3.10-3.12 from python.org, or uv)' }
}

# Vendor rule, mirrored from install_invokeai.sh + media_vendor.sh.
$nv = $null
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    & nvidia-smi -L *> $null
    if ($LASTEXITCODE -eq 0) { $nv = $true }
}
$backendArgs = @()
if ($nv) {
    Log 'NVIDIA GPU detected - uv picks the CUDA torch build (auto).'
} else {
    Log 'No NVIDIA GPU detected - installing CPU torch. AMD ROCm and Intel Arc'
    Log 'acceleration are not configured by this Windows installer (POSIX wires'
    Log 'AMD only, from an index with no Windows equivalent we have verified).'
    $backendArgs = @('--torch-backend=cpu')
}

Log "dir: $Dir"
Log "venv: $venv"
Log "python: $(if ($uv) { 'uv' } else { $py -join ' ' })"
if ($DryRun) { Log 'dry run: nothing cloned, no venv, no install'; exit 0 }

# --- 1. checkout: clone once, then pull (idempotent, same as POSIX) ---
if (Test-Path (Join-Path $Dir '.git')) {
    Log 'InvokeAI checkout exists - updating (git pull)...'
    & git -C $Dir pull
    if ($LASTEXITCODE -ne 0) { Log 'WARNING: git pull failed (continuing)' }
} elseif ((Test-Path $venvWeb)) {
    Log "InvokeAI already installed at $Dir - refreshing deps only"
} else {
    if (Test-Path $Dir) { Fail "$Dir exists but is not a git checkout and has no venv - refusing to overwrite" }
    Log 'Cloning InvokeAI...'
    Invoke-Checked 'git clone' { & git clone --depth 1 $repo $Dir }
}

# --- 2. venv (created once; update reuses it) ---
if (-not (Test-Path $venvPy)) {
    New-Item -ItemType Directory -Force $Dir | Out-Null
    if ($uv) {
        # --python 3.12 fails when that interpreter is not installed; fall back
        # to uv's default rather than killing the job.
        & uv venv $venv --python 3.12
        if ($LASTEXITCODE -ne 0) {
            Log "uv venv --python 3.12 failed (exit $LASTEXITCODE); retrying with uv's default"
            Invoke-Checked 'venv (uv, default python)' { & uv venv $venv }
        }
    } else {
        $pyExe = $py[0]
        $pyArgs = @($py | Select-Object -Skip 1)
        Invoke-Checked 'venv' { & $pyExe @pyArgs -m venv $venv }
    }
}
if (-not (Test-Path $venvPy)) { Fail "venv python missing after venv step: $venvPy" }

# --- 3. invokeai from the checkout (pulls torch + diffusers, a few GB) ---
if ($uv) {
    Log 'Installing invokeai @ git+... (uv; this pulls torch + diffusers)'
    Invoke-Checked 'invokeai install' { & uv pip install -p $venv "invokeai @ git+https://github.com/invoke-ai/InvokeAI.git" @backendArgs }
} else {
    Invoke-Checked 'pip upgrade' { & $venvPy -m pip install -q -U pip wheel }
    Log 'Installing invokeai @ git+... (pip; torch backend is the default CPU build)'
    Invoke-Checked 'invokeai install' { & $venvPy -m pip install "invokeai @ git+https://github.com/invoke-ai/InvokeAI.git" }
}

# --- 4. verify: importable, and the launcher exists where the tell looks ---
Log 'Verifying'
Invoke-Checked 'invokeai import' { & $venvPy -c "import invokeai; print('invokeai ok')" }
& $venvPy -c "import torch; print('torch', torch.__version__, 'cuda available:', torch.cuda.is_available())"
if (-not (Test-Path $venvWeb)) { Fail "launcher not found after install: $venvWeb" }
Log "Installed: $venvWeb"
Log "Done - the Manager starts it with: $venvWeb --root $Dir --host 127.0.0.1 --port 9090"
