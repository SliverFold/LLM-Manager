# LLM Manager on Windows: runs one component (backend or frontend) and starts
# it again whenever it exits (the systemd Restart=always equivalent).
# Started at logon by the scheduled tasks windows\setup.ps1 registers, or by
# windows\manager.ps1 when no task is installed.
param(
    [Parameter(Mandatory)][ValidateSet('backend', 'frontend')][string]$Component,
    [string]$BindHost = '127.0.0.1'
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'ports.ps1')
$repo = Split-Path $PSScriptRoot -Parent
$logDir = Join-Path $env:USERPROFILE 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir "llm-manager-$Component.log"
$env:LLM_MANAGER_SUPERVISED = '1'

while ($true) {
    # Keep the previous run's log as .1 (the backend's log viewer shows the current one).
    if (Test-Path $log) { Move-Item -Force $log "$log.1" }
    if ($Component -eq 'backend') {
        $env:HOST = $BindHost
        $env:PORT = [string]$ports.backend
        $env:PYTHONUNBUFFERED = '1'
        $env:PYTHONIOENCODING = 'utf-8'
        # UTF-8 mode: open() and child output default to UTF-8 instead of the
        # system code page, which differs per Windows language (cp1250, cp932...).
        $env:PYTHONUTF8 = '1'
        $exe = Join-Path $repo '.venv\Scripts\python.exe'
        $target = Join-Path $repo 'app.py'
        $workDir = $repo
    } else {
        $env:NODE_ENV = 'production'
        $env:PORT = [string]$ports.frontend
        $env:HOSTNAME = $BindHost
        $exe = (Get-Command node).Source
        $workDir = Join-Path $repo 'frontend\.next\standalone'
        $target = Join-Path $workDir 'server.js'
    }
    # cmd.exe does the redirect so stdout and stderr land in one file, in order.
    $cmdLine = "/d /s /c `"`"$exe`" `"$target`" >> `"$log`" 2>&1`""
    Start-Process -FilePath 'cmd.exe' -ArgumentList $cmdLine -WorkingDirectory $workDir `
        -WindowStyle Hidden -Wait
    Start-Sleep -Seconds 5
}
