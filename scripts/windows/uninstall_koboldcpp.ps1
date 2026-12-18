# Uninstall KoboldCpp on Windows: stop the copy running from <Dir>, then remove
# the binaries. The models folder (GGUF files, tens of GB) is kept unless
# -RemoveModels is given.
#   uninstall_koboldcpp.ps1 [-Dir <path>] [-RemoveModels]
param([string]$Dir = (Join-Path $env:USERPROFILE 'koboldcpp'), [switch]$RemoveModels)
$ErrorActionPreference = 'Stop'

if (-not (Test-Path $Dir)) { Write-Output "$Dir does not exist: nothing to remove"; exit 0 }

# Process names follow the file names: koboldcpp (CUDA) and koboldcpp_nocuda.
$running = Get-Process koboldcpp* -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
foreach ($p in $running) {
    Write-Output "stopping $($p.ProcessName) (pid $($p.Id))"
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}
if ($running) { Start-Sleep -Seconds 1 }

if ($RemoveModels) {
    Remove-Item $Dir -Recurse -Force
    Write-Output "removed $Dir (with models)"
} else {
    foreach ($exe in 'koboldcpp.exe', 'koboldcpp-nocuda.exe') {
        Remove-Item (Join-Path $Dir $exe) -Force -ErrorAction SilentlyContinue
    }
    Write-Output "removed the KoboldCpp binaries from $Dir (models\ kept)"
}
