# Uninstall Basalt on Windows: stop the copy running from <Dir>, then remove
# its program files. The models folder (.basalt packs, tens of GB) and
# basalt_config.json are kept unless -RemoveModels is given.
#   uninstall_basalt.ps1 [-Dir <path>] [-RemoveModels]
param([string]$Dir = (Join-Path $env:USERPROFILE 'basalt'), [switch]$RemoveModels)
$ErrorActionPreference = 'Stop'

if (-not (Test-Path $Dir)) { Write-Output "$Dir does not exist: nothing to remove"; exit 0 }
$running = Get-Process basalt -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
foreach ($p in $running) {
    Write-Output "stopping basalt.exe (pid $($p.Id))"
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}
if ($running) { Start-Sleep -Seconds 1 }

if ($RemoveModels) {
    Remove-Item $Dir -Recurse -Force
    Write-Output "removed $Dir (with models)"
} else {
    $keep = @('models', 'basalt_config.json', 'basalt_models.json')
    Get-ChildItem $Dir -Force | Where-Object { $_.Name -notin $keep } | Remove-Item -Recurse -Force
    Write-Output "removed Basalt program files from $Dir (models\ and the settings files kept)"
}
