# Install or update the LiteLLM proxy gateway on Windows (install_litellm.sh
# equivalent): a dedicated venv at <Dir>\venv plus litellm[proxy].
#   install_litellm.ps1 -Dir <path> [-DryRun]
# Pure Python -- no torch, no GPU wheels -- so this is fast and installs the same
# package set the POSIX installer uses (proxy + extra_proxy for the admin/key
# API). The Manager generates <Dir>\config.yaml (routes to every running
# service + saved cloud endpoint) right before each start, so there is nothing
# to configure by hand here, and the master key lives in <Dir>\manager.key.
#
# Layout note: the launcher lands at <Dir>\venv\Scripts\litellm.exe (Windows
# venvs use Scripts, not bin) -- installer.litellm_binary() looks for exactly
# that, so keep this script's venv path and the installer's tell in step.
param(
    [Parameter(Mandatory)][string]$Dir,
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

$venv = Join-Path $Dir 'venv'
$venvPy = Join-Path $venv 'Scripts\python.exe'
$venvLitellm = Join-Path $venv 'Scripts\litellm.exe'

# Prefer uv when it is on PATH (same fast path as the POSIX installer), and 3.12
# first either way: litellm's dependency tree (fastapi/pydantic/openai) is best
# tested there.
$uv = Get-Command uv -ErrorAction SilentlyContinue
$py = @()
if (-not $uv) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($v in '3.12', '3.11', '3.13') {
            & py "-$v" --version *> $null
            if ($LASTEXITCODE -eq 0) { $py = @('py', "-$v"); break }
        }
    }
    if (-not $py -and (Get-Command python -ErrorAction SilentlyContinue)) { $py = @('python') }
    if (-not $py) { Fail 'no Python found (install Python 3.12 from python.org, or uv)' }
}

$pyLabel = if ($uv) { 'uv' } else { $py -join ' ' }
Log "dir: $Dir"
Log "venv: $venv"
Log "python: $pyLabel"
if ($DryRun) { exit 0 }

# --- 1. venv (created once; update reuses it) ---
if (-not (Test-Path $venvPy)) {
    if ($uv) {
        # --python 3.12 fails when that interpreter is not installed; fall back
        # to uv's default rather than killing the job (Invoke-Checked would).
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

# --- 2. litellm[proxy] + extra_proxy (the admin/key API the Manager drives) ---
if ($uv) {
    Log 'Installing litellm[proxy] + litellm[extra_proxy] (uv)'
    Invoke-Checked 'litellm install' { & uv pip install -p $venv 'litellm[proxy]' 'litellm[extra_proxy]' }
} else {
    Invoke-Checked 'pip upgrade' { & $venvPy -m pip install -q -U pip wheel }
    Log 'Installing litellm[proxy] + litellm[extra_proxy]'
    Invoke-Checked 'litellm install' { & $venvPy -m pip install 'litellm[proxy]' 'litellm[extra_proxy]' }
}

# --- 3. Verify: the proxy module must be importable, and the .exe must exist.
#          `pip install litellm` alone ships the CLI but cannot serve, so the
#          import is the real check (installer._litellm_has_proxy does the same
#          at detect time, through the Scripts-sibling python.exe).
Log 'Verifying'
Invoke-Checked 'litellm.proxy import' { & $venvPy -c "import litellm.proxy; from importlib.metadata import version; print('litellm', version('litellm'))" }
if (-not (Test-Path $venvLitellm)) { Fail "launcher not found after install: $venvLitellm" }
Log "Installed: $(& $venvLitellm --version 2>&1 | Select-Object -First 1)"
Log "Done - LiteLLM installed under $Dir (proxy entry: $venvLitellm)"
Log 'The Manager writes config.yaml (routes for your running services + cloud'
Log 'endpoints) automatically when the gateway starts.'
