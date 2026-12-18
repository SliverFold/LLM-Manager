# LLM Manager on Windows: first-run installer (the setup.sh equivalent).
# Installs the Python venv, builds the frontend, registers two scheduled
# tasks that start the manager at logon, and starts it.
#   powershell -ExecutionPolicy Bypass -File windows\setup.ps1
#   ... -Lan            listen on all interfaces (LAN access; inbound needs a
#                       firewall rule - Windows does not prompt for a task that
#                       starts at logon, see the hint at the end)
#   ... -NoAutostart    install and start, but don't start at logon
# No administrator rights needed: the tasks run as you, in your session.
param([switch]$Lan, [switch]$NoAutostart)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'ports.ps1')
$frontendUrl = "http://127.0.0.1:$($ports.frontend)"
$repo = Split-Path $PSScriptRoot -Parent
Set-Location $repo
$bind = if ($Lan) { '0.0.0.0' } else { '127.0.0.1' }
$launcher = Join-Path $PSScriptRoot 'launcher.ps1'
$manager = Join-Path $PSScriptRoot 'manager.ps1'

function Invoke-Native {
    # Run a native command (pip, npm, ...) and return its exit code.
    # Windows PowerShell 5.1 turns a native command's stderr into a TERMINATING
    # error while 'Stop' is in effect, and pip/npm write notices and progress
    # there every day: the setup would abort in the middle of a good install,
    # before the exit-code check below could say what really happened. So drop
    # to Continue for the call itself and judge the result by exit code - the
    # same shape install_llamacpp.ps1 uses for 'llama-server --version'.
    param([string]$Exe, [string[]]$Arguments)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # Sentinel first: a command that is not on PATH at all does not set
        # LASTEXITCODE, and a stale 0 from the previous step reads as success.
        $global:LASTEXITCODE = -1
        & $Exe @Arguments
    } finally {
        $ErrorActionPreference = $prev
    }
    return $LASTEXITCODE
}

foreach ($tool in 'python', 'node', 'npm') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH - install it first" }
}

Write-Output '[1/4] Python venv + dependencies'
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    if ((Invoke-Native 'python' @('-m', 'venv', '.venv')) -ne 0) { throw 'python -m venv failed' }
}
if ((Invoke-Native '.venv\Scripts\python.exe' @('-m', 'pip', 'install', '-q', '-r', 'requirements.txt')) -ne 0) {
    throw 'pip install failed'
}

Write-Output '[2/4] Frontend build (Next.js standalone)'
# frontend\node_modules regularly passes 260 characters. Windows can lift the
# limit, but only where the machine opted in, and the failure it produces (a
# CreateFile error partway through npm install) never mentions the limit. Warn
# before the build rather than after a failed one; enabling it needs elevation,
# so this script does not try to change the machine.
$lp = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' `
       -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled
if ($lp -ne 1) {
    Write-Output 'note: LongPathsEnabled is off here. If the frontend build fails on a long'
    Write-Output "      path, run this from an elevated shell and re-run setup: Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -Value 1"
}
& $manager stop -Component frontend
Push-Location frontend
if ((Invoke-Native 'npm' @('install')) -ne 0) { Pop-Location; throw 'npm install failed' }
& .\build.ps1 -NoRestart
Pop-Location

Write-Output '[3/4] Scheduled tasks (start at logon)'
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
# The task must be registered under the account Windows actually logged us into.
# $env:USERNAME is the shortcut, and it breaks on Microsoft-account and Azure-AD
# desktops, where it can carry a truncated or mapped form of the name: the task
# registers, shows as ready, and never fires at logon -- which is the silent
# version of "start at logon" failing, the one nobody can reproduce for you.
$me = try { [Security.Principal.WindowsIdentity]::GetCurrent().Name } catch { $env:USERNAME }
if (-not $me) { $me = $env:USERNAME }
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
foreach ($c in 'backend', 'frontend') {
    $name = if ($c -eq 'backend') { 'LLM-Manager Backend' } else { 'LLM-Manager Frontend' }
    $arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -Component $c -BindHost $bind"
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $repo
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description "LLM Manager $c ($repo)" -Force | Out-Null
    if ($NoAutostart) { Disable-ScheduledTask -TaskName $name | Out-Null }
}

Write-Output '[4/4] Start'
& $manager restart -BindHost $bind
if ($Lan) {
    # The banner in the header used to promise that Windows asks about the
    # firewall. It does not: a scheduled task starting at logon is not an
    # interactive launch, so nothing prompts and inbound connections are simply
    # refused. Point at the one place that states the rule the box needs.
    Write-Output ''
    Write-Output 'Listening on all interfaces. Windows raised no firewall prompt for a task that'
    Write-Output 'starts at logon, so other machines will be refused until a rule exists: open the'
    Write-Output "dashboard at $frontendUrl, Networking card, and copy the command it shows."
}
$ok = $false
for ($i = 0; $i -lt 60 -and -not $ok; $i++) {
    Start-Sleep -Seconds 1
    try { Invoke-WebRequest "$frontendUrl/" -UseBasicParsing -TimeoutSec 5 | Out-Null; $ok = $true } catch { }
}
& $manager status
if (-not $ok) { throw "The UI did not answer on $frontendUrl - see $env:USERPROFILE\logs\llm-manager-*.log" }
Write-Output ''
Write-Output "Done. UI: $frontendUrl  (backend :$($ports.backend))"
Write-Output "Logs: $env:USERPROFILE\logs\llm-manager-backend.log, llm-manager-frontend.log"
