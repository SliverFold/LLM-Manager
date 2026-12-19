# Remove OpenViking (Hermes long-term memory) from Windows -- the
# uninstall_openviking.sh equivalent.
#   uninstall_openviking.ps1 [-OvHome <path>] [-ProfileId <id>] [-RemoveWorkspace]
#
# What it does, in order:
#   1. Stop anything running from this install (the Manager's children, or a
#      server the user started by hand) by command line, NOT by process name
#      alone: the embedder is a python.exe and killing python.exe by name would
#      take unrelated processes with it.
#   2. Unwire the Hermes profile (openviking plugin removed, built-in memory back
#      on) the same way the Linux script does, with HERMES_HOME pinned so the CLI
#      cannot touch the wrong profile.
#   3. Remove the venv. ov.conf, ovcli.conf and the workspace (your memory data)
#      survive unless -RemoveWorkspace is given -- same gate as the POSIX script.
#
# Divergence on purpose: a missing `hermes` is a WARNING here rather than a hard
# failure, so a machine where Hermes was never installed can still take the
# memory stack off disk. It prints the exact commands to run by hand.
param(
    [string]$OvHome = (Join-Path $HOME '.openviking'),
    [string]$ProfileId = '',
    [switch]$RemoveWorkspace,
    [switch]$DryRun
)
$ErrorActionPreference = 'Continue'
function Log($m) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" }
function Fail($m) { Log "ERROR: $m"; exit 1 }

$OvHome = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OvHome)
if (-not (Test-Path $OvHome)) { Log "nothing to remove: $OvHome does not exist"; exit 0 }
Log '=== OpenViking uninstall (Windows) ==='
Log "home: $OvHome"

# --- 1. stop this install's processes (scoped to this OvHome) ---
$running = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
             Where-Object { $_.CommandLine -and $_.CommandLine -like "*$OvHome*" })
if ($running.Count -gt 0) {
    Log "Stopping $( $running.Count ) process(es) started from $OvHome"
    foreach ($p in $running) {
        # The kill needs -ErrorAction: a process that exits between the
        # enumeration above and this line raises a TERMINATING error, and the
        # script would never reach the removal steps.
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
} else {
    Log 'No OpenViking process running from this install'
}
if ($DryRun) { Log 'Dry run -- nothing removed'; exit 0 }

# --- 2. unwire the Hermes profile ---
# '' means the sticky default profile (active_profile), like the sh.
# Windows Hermes home is %LOCALAPPDATA%\hermes (see installer ps1); ~/.hermes is
# only a POSIX-style fallback.
$hermesHome = if ($env:HERMES_HOME) { $env:HERMES_HOME }
              elseif (Test-Path (Join-Path $env:LOCALAPPDATA 'hermes\config.yaml')) { Join-Path $env:LOCALAPPDATA 'hermes' }
              else { Join-Path $HOME '.hermes' }
$activeFile = Join-Path $hermesHome 'active_profile'
if (-not $ProfileId -and (Test-Path $activeFile)) {
    $ProfileId = ((Get-Content $activeFile -TotalCount 1) -as [string]).Trim()
}
if ($ProfileId) { $hermesHome = Join-Path $hermesHome "profiles\$ProfileId" }
Log "hermes profile home: $hermesHome"

$hermes = Get-Command hermes -ErrorAction SilentlyContinue
if (-not $hermes) {
    # Same homes the installer enumerates: the official Windows Hermes lands in
    # %LOCALAPPDATA%\hermes\bin and only reaches PATH through a new shell.
    foreach ($cand in @((Join-Path $env:LOCALAPPDATA 'hermes\bin\hermes.exe'),
                        (Join-Path $HOME '.local\bin\hermes.exe'),
                        (Join-Path $hermesHome 'bin\hermes.exe'))) {
        if (Test-Path $cand) { $hermes = Get-Command $cand -ErrorAction SilentlyContinue; break }
    }
}
if ($hermes) {
    # Pin the home for every CLI call: the wrong profile's memory is worse than
    # an unwired one.
    $env:HERMES_HOME = $hermesHome
    $listed = & $hermes plugins list 2>&1
    if ($LASTEXITCODE -eq 0 -and ($listed -match 'openviking')) {
        Log 'Removing the openviking plugin'
        & $hermes plugins remove openviking 2>&1 | ForEach-Object { Write-Output $_ }
        if ($LASTEXITCODE -ne 0) { Log 'WARNING: plugins remove openviking failed' }
    }
    Log 'Restoring built-in Hermes memory settings'
    & $hermes memory off 2>&1 | ForEach-Object { Write-Output $_ }
    & $hermes config set memory.memory_enabled true 2>&1 | ForEach-Object { Write-Output $_ }
    & $hermes config set memory.user_profile_enabled true 2>&1 | ForEach-Object { Write-Output $_ }
    & $hermes config set memory.nudge_interval 10 2>&1 | ForEach-Object { Write-Output $_ }
    if ($LASTEXITCODE -ne 0) { Log 'WARNING: a hermes config step failed; check the profile by hand' }
} else {
    Log 'WARNING: hermes not found; skipping profile unwiring. Run these by hand if that profile was wired:'
    Log "  hermes plugins remove openviking"
    Log "  hermes memory off"
    Log "  hermes config set memory.memory_enabled true"
}

# --- 3. remove the install ---
$venv = Join-Path $OvHome 'venv'
if (Test-Path $venv) {
    Log "Removing $venv"
    Remove-Item -Recurse -Force $venv -ErrorAction SilentlyContinue
    # Defender scans every .pyd a venv touches; one Remove-Item pass can stall
    # for minutes on freshly-scanned extensions (witnessed on the guest: this
    # line hung mid-venv with 13 .pyd left behind -- all deletable seconds
    # later). Retry with pauses: AV locks release, and the count tells a
    # stuck user what is still held instead of a job that never finishes.
    for ($try = 1; $try -le 5 -and (Test-Path $venv); $try++) {
        $left = @(Get-ChildItem $venv -Recurse -File -ErrorAction SilentlyContinue).Count
        Log "  $left file(s) still held (AV scan?); retry $try/5 in 3s"
        Start-Sleep 3
        Remove-Item -Recurse -Force $venv -ErrorAction SilentlyContinue
    }
    if (Test-Path $venv) { Fail "could not remove $venv (a process still holds a file in it?)" }
} else {
    Log 'No venv present'
}
foreach ($keep in @('ov.conf', 'ovcli.conf', 'embed_server.py', 'models', 'workspace')) {
    $p = Join-Path $OvHome $keep
    if ($RemoveWorkspace) {
        if (Test-Path $p) {
            Log "Removing $p (-RemoveWorkspace)"
            Remove-Item -Recurse -Force $p -ErrorAction SilentlyContinue
        }
    } elseif (Test-Path $p) {
        Log "Kept: $p"
    }
}
if ($RemoveWorkspace) {
    Remove-Item -Recurse -Force $OvHome -ErrorAction SilentlyContinue
    Log 'Memory data removed'
} else {
    Log 'Config and memory data kept (--delete the memory data tick on the card to remove them)'
}
Log 'Done - OpenViking removed. In Manager mode nothing else needs stopping: the'
Log 'Manager no longer starts it.'
