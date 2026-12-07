# Remove ComfyUI's venv (and with -RemoveCheckout the whole checkout).
# Models and outputs inside a kept checkout are left alone.
param([Parameter(Mandatory)][string]$Dir, [switch]$RemoveCheckout)
$ErrorActionPreference = 'Stop'
$target = (Join-Path $Dir 'main.py').ToLower()
Get-CimInstance Win32_Process | Where-Object { "$($_.CommandLine)".ToLower().Contains($target) } |
    ForEach-Object { Write-Output "stopping ComfyUI pid $($_.ProcessId)"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
if ($RemoveCheckout) {
    if (Test-Path $Dir) { Remove-Item -Recurse -Force $Dir; Write-Output "removed $Dir" }
} else {
    $venv = Join-Path $Dir '.venv'
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv; Write-Output "removed $venv" }
}
Write-Output 'ComfyUI uninstalled'
