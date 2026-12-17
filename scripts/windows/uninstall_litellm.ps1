# Uninstall the LiteLLM gateway on Windows (the uninstall_media.sh litellm
# branch equivalent): stop the proxy processes this install started, then
# delete its managed directory.
#   uninstall_litellm.ps1 -Dir <path> [-KeepVenv]
#
# Path-anchored matching, same rule as the POSIX uninstaller: only processes
# whose command line contains THIS install's venv are stopped, so a LiteLLM the
# user runs from somewhere else is left alone. The directory goes with its
# generated config.yaml, manager.key, db.key and pairing records -- that is the
# POSIX policy (models/keys inside a backend's dir are managed by it). The key
# store container (docker volume llm-manager-keys) is NOT touched here; the
# Model access panel removes it on purpose.
param(
    [Parameter(Mandatory)][string]$Dir,
    [switch]$KeepVenv
)
$ErrorActionPreference = 'Continue'
function Log($m) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" }

$anchored = $Dir.ToLower()
$targets = Get-CimInstance Win32_Process | Where-Object {
    $cl = "$($_.CommandLine)".ToLower()
    $_.ProcessId -ne $PID -and $cl.Contains($anchored) -and $cl.Contains('litellm')
}
foreach ($p in $targets) {
    Log "stopping gateway pid $($p.ProcessId)"
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
if ($targets) { Start-Sleep -Seconds 1 }

if ($KeepVenv) {
    $venv = Join-Path $Dir 'venv'
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv; Log "removed $venv" }
} elseif (Test-Path $Dir) {
    Log "removing $Dir (config.yaml, manager.key and pairing records go with it)"
    Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
    if (Test-Path $Dir) { Log "WARNING: $Dir still exists (a file is locked -- stop the gateway and retry)" }
} else {
    Log "nothing to remove at $Dir"
}
Log 'LiteLLM gateway uninstalled'
