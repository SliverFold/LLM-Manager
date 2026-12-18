# Uninstall llamafile on Windows: stop the copy running from <Dir>, remove the
# managed directory (its GGUFs live in <Dir>\models by design, same as POSIX
# scripts/uninstall_media.sh, which deletes the whole managed dir).
#   uninstall_llamafile.ps1 [-Dir <path>]
param([string]$Dir = (Join-Path $env:USERPROFILE 'llamafile'))
$ErrorActionPreference = 'Stop'

# Path-anchored: matches the binary, never this script's own cmdline, which
# only carries the bare dir argument.
$running = Get-Process 'llamafile*' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
foreach ($p in $running) {
    Write-Output "stopping $($p.ProcessName) (pid $($p.Id))"
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
}
if ($running) { Start-Sleep -Seconds 1 }

if (Test-Path $Dir) {
    Remove-Item $Dir -Recurse -Force
    Write-Output "removed $Dir"
} else {
    Write-Output "$Dir does not exist: nothing to remove"
}
