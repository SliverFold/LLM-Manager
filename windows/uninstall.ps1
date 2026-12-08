# LLM Manager on Windows: stop the manager and remove its scheduled tasks.
# Leaves the repo, .venv, the frontend build, logs and running model servers alone.
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'manager.ps1') stop
foreach ($name in 'LLM-Manager Backend', 'LLM-Manager Frontend') {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Output "removed task: $name"
    }
}
Write-Output 'LLM Manager stopped and removed from logon start.'
