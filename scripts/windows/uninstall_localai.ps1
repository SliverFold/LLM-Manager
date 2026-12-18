# Uninstall LocalAI on Windows: stop the copy running from <Dir>, remove the
# managed directory, then drop LocalAI's gallery models. Mirrors
# scripts/uninstall_media.sh for slug=localai, which path-anchors the process
# pattern, deletes the whole managed dir (its weights live inside it by design)
# and then removes the XDG gallery dir (~/.local/share/local-ai/models). The
# Windows analogue of that last path is %LOCALAPPDATA%\local-ai\models.
#   uninstall_localai.ps1 [-Dir <path>]
param([string]$Dir = (Join-Path $env:USERPROFILE 'localai'))
$ErrorActionPreference = 'Stop'

# Path-anchored: it matches the real binary but never this script's own cmdline,
# which only carries the bare dir argument.
$running = Get-Process 'local-ai*' -ErrorAction SilentlyContinue |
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

if ($env:LOCALAPPDATA) {
    $gallery = Join-Path $env:LOCALAPPDATA 'local-ai\models'
    if (Test-Path $gallery) {
        Remove-Item $gallery -Recurse -Force
        Write-Output "removed LocalAI gallery models ($gallery)"
    }
}
