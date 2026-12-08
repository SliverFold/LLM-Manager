# LLM Manager on Windows: first-run installer (the setup.sh equivalent).
# Installs the Python venv, builds the frontend, registers two scheduled
# tasks that start the manager at logon, and starts it.
#   powershell -ExecutionPolicy Bypass -File windows\setup.ps1
#   ... -Lan            listen on all interfaces (LAN access; Windows asks about the firewall)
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

foreach ($tool in 'python', 'node', 'npm') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH - install it first" }
}

Write-Output '[1/4] Python venv + dependencies'
if (-not (Test-Path '.venv\Scripts\python.exe')) { & python -m venv .venv }
& .venv\Scripts\python.exe -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }

Write-Output '[2/4] Frontend build (Next.js standalone)'
& $manager stop -Component frontend
Push-Location frontend
& npm install
if ($LASTEXITCODE -ne 0) { Pop-Location; throw 'npm install failed' }
& .\build.ps1 -NoRestart
Pop-Location

Write-Output '[3/4] Scheduled tasks (start at logon)'
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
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
