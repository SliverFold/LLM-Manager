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

function Get-NetworkEnv {
    # config/security.env is what Settings > Networking writes: HOST, HOSTNAME and
    # MANAGER_TOKEN. systemd loads it with EnvironmentFile, so the Windows launcher
    # has to import it as well - the scheduled task's -BindHost is frozen when
    # setup.ps1 registers the task (the toggle would be a no-op), and without
    # MANAGER_TOKEN the backend's gate treats every LAN caller as a local browser
    # and answers /api for anyone on the network. Read it per iteration so a toggle
    # lands on the next supervised start instead of the next re-registration.
    $pairs = @{}
    $f = Join-Path $repo 'config\security.env'
    if (Test-Path $f) {
        Get-Content $f -ErrorAction SilentlyContinue | ForEach-Object {
            if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$') {
                $pairs[$Matches[1]] = ($Matches[2] -replace '^["\x27]|["\x27]$', '')
            }
        }
    }
    return $pairs
}

while ($true) {
    # Keep the previous run's log as .1 (the backend's log viewer shows the current one).
    if (Test-Path $log) { Move-Item -Force $log "$log.1" }
    $sec = Get-NetworkEnv
    # Networking off removes the keys again; the child must not keep a token (or a
    # 0.0.0.0 bind) inherited from the previous iteration of this loop. Guard on
    # $script:secKeys: on the first pass it is $null, and @($null) enumerates one
    # $null element - ContainsKey($null) then throws and the task dies at startup.
    if ($script:secKeys) {
        foreach ($stale in $script:secKeys) {
            if ($stale -and -not $sec.ContainsKey($stale)) {
                Remove-Item "Env:$stale" -ErrorAction SilentlyContinue
            }
        }
    }
    $script:secKeys = @($sec.Keys)
    foreach ($k in $sec.Keys) { Set-Item -Path "Env:$k" -Value $sec[$k] }
    $bind = if ($sec['HOST']) { $sec['HOST'] } else { $BindHost }
    if ($Component -eq 'backend') {
        $env:HOST = $bind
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
        # Rust shell gate (Phase A): MANAGER_SHELL=1 (env or config\security.env)
        # plus the shipped manager.exe and the static export. Default stays the
        # Next standalone server; rollback is one env line + task restart.
        $shellExe = Join-Path $repo 'manager.exe'
        $shellOn = ($env:MANAGER_SHELL -eq '1') -or ($sec['MANAGER_SHELL'] -eq '1')
        if ($shellOn -and (Test-Path $shellExe) -and (Test-Path (Join-Path $repo 'frontend\out\index.html'))) {
            $env:SHELL_PORT = [string]$ports.frontend
            $env:SHELL_HOST = $bind
            $env:BACKEND_ORIGIN = "http://127.0.0.1:$($ports.backend)"
            $env:STATIC_DIR = Join-Path $repo 'frontend\out'
            $exe = $shellExe
            $workDir = $repo
            # cmd line becomes: "manager.exe" "shell" - the subcommand takes
            # the place server.js holds, which is also what Get-ComponentProcess
            # in manager.ps1 matches on for stop/status.
            $target = 'shell'
        } else {
            $env:NODE_ENV = 'production'
            $env:PORT = [string]$ports.frontend
            $env:HOSTNAME = $bind
            $exe = (Get-Command node).Source
            $workDir = Join-Path $repo 'frontend\.next\standalone'
            $target = Join-Path $workDir 'server.js'
        }
    }
    # cmd.exe does the redirect so stdout and stderr land in one file, in order.
    $cmdLine = "/d /s /c `"`"$exe`" `"$target`" >> `"$log`" 2>&1`""
    # NOT -Wait: PS 5.1's -Wait waits on the whole tree and has been observed
    # to never return when a grandchild (python/node) is force-killed -- the
    # supervisor then sits alive with no children and the service stays down
    # forever (seen on a live guest after a manual process kill). Polling
    # HasExited on cmd itself always resolves.
    $p = Start-Process -FilePath 'cmd.exe' -ArgumentList $cmdLine -WorkingDirectory $workDir `
        -WindowStyle Hidden -PassThru
    while ($p -and -not $p.HasExited) { Start-Sleep -Seconds 3 }
    Start-Sleep -Seconds 5
}
