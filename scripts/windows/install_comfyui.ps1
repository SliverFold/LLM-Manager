# Install or update ComfyUI on Windows (the install_comfyui.sh equivalent):
# git clone (or pull), venv, PyTorch, requirements.
#   install_comfyui.ps1 -Dir <path> [-TorchIndex <url>] [-DryRun]
# PyPI's Windows torch wheels are CPU-only, so on NVIDIA torch comes from the
# PyTorch CUDA index first (cu128: covers RTX 50 / Blackwell); requirements.txt
# then finds torch already satisfied and keeps it.
param(
    [Parameter(Mandatory)][string]$Dir,
    [string]$TorchIndex = '',
    [switch]$DryRun
)
# Continue, not Stop: git and pip write progress to stderr, which Windows
# PowerShell 5.1 would turn into terminating errors. Exit codes are checked.
$ErrorActionPreference = 'Continue'
function Log($m) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" }
function Fail($m) { Log "ERROR: $m"; exit 1 }
function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    # Sentinel first. A command that is not on PATH at all never sets
    # LASTEXITCODE, and with ErrorActionPreference=Continue execution goes on -
    # so a stale 0 from the previous step reported PASS for a command that never
    # ran (verified under PowerShell: "The term ... is not recognized" then the
    # old exit code). Verified in all three installers that share this helper.
    $global:LASTEXITCODE = -1
    & $cmd
    if ($LASTEXITCODE -ne 0) { Fail "$what failed (exit $LASTEXITCODE)" }
}

$nvidia = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
if (-not $TorchIndex -and $nvidia) { $TorchIndex = 'https://download.pytorch.org/whl/cu128' }

# Python 3.12 preferred (the standard ComfyUI setup), via the py launcher when present.
$py = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($v in '3.12', '3.11', '3.13') {
        & py "-$v" --version *> $null
        if ($LASTEXITCODE -eq 0) { $py = @('py', "-$v"); break }
    }
}
if (-not $py -and (Get-Command python -ErrorAction SilentlyContinue)) { $py = @('python') }
if (-not $py) { Fail 'no Python found (install Python 3.12 from python.org)' }
$pyExe = $py[0]
$pyArgs = @($py | Select-Object -Skip 1)
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail 'git is not on PATH (install Git for Windows)' }

Log "dir: $Dir"
Log "python: $($py -join ' ') ($(& $pyExe @pyArgs --version 2>&1))"
Log "torch from: $(if ($TorchIndex) { $TorchIndex } else { 'PyPI (CPU only - no NVIDIA GPU found)' })"
if ($DryRun) { exit 0 }

# --- 1. Clone ComfyUI (or update an existing checkout) ---
if (Test-Path (Join-Path $Dir '.git')) {
    Log 'ComfyUI checkout exists - updating (git pull)'
    & git -C $Dir pull
    if ($LASTEXITCODE -ne 0) { Log 'WARNING: git pull failed (continuing with the existing checkout)' }
} elseif (Test-Path $Dir) {
    if (-not ((Test-Path (Join-Path $Dir 'main.py')) -and (Test-Path (Join-Path $Dir 'requirements.txt')))) {
        Fail "$Dir exists but holds no ComfyUI (no main.py / requirements.txt) - remove it or pick another path"
    }
    Log 'ComfyUI dir exists (not a git checkout) - using it as-is'
} else {
    Log 'Cloning ComfyUI from GitHub'
    Invoke-Checked 'git clone' { git clone https://github.com/comfyanonymous/ComfyUI $Dir }
}

# --- 2. venv ---
$venvPy = Join-Path $Dir '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
    Log "Creating venv at $Dir\.venv"
    Invoke-Checked 'venv' { & $pyExe @pyArgs -m venv (Join-Path $Dir '.venv') }
}
# The venv step can report success and still leave no interpreter behind (a
# python that is a Windows Store stub, a partial venv from an earlier run).
# install_litellm.ps1 and install_invokeai.ps1 both check this; without it this
# script reaches its "Done" line with nothing to run ComfyUI with.
if (-not (Test-Path $venvPy)) {
    Fail "venv was created but $venvPy is missing - the python above ('$($pyExe)') cannot build a usable venv"
}
Invoke-Checked 'pip upgrade' { & $venvPy -m pip install -q -U pip setuptools wheel }

# --- 3. PyTorch, then the rest ---
if ($TorchIndex) {
    Log "Installing PyTorch from $TorchIndex"
    Invoke-Checked 'torch install' { & $venvPy -m pip install -U torch torchvision torchaudio --index-url $TorchIndex }
}
Log 'Installing ComfyUI dependencies (requirements.txt)'
Invoke-Checked 'requirements install' { & $venvPy -m pip install -r (Join-Path $Dir 'requirements.txt') }

# --- 4. Verify ---
Log 'Verifying'
Invoke-Checked 'torch import' { & $venvPy -c "import torch; print('torch', torch.__version__, 'cuda:', torch.cuda.is_available())" }
Log "Done - start ComfyUI from the dashboard, or: $venvPy $Dir\main.py"
