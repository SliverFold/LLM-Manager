# Uninstall InvokeAI on Windows: stop the copy running from <Dir>, remove the
# managed directory (checkout + venv), then InvokeAI's default root, mirroring
# scripts/uninstall_media.sh for slug=invokeai (whose PATTERNS are the
# .venv/bin/invokeai* paths under the managed dir and which also drops
# ~/.invokeai, the root InvokeAI uses when --root is not passed).
#   uninstall_invokeai.ps1 [-Dir <path>]
param([string]$Dir = (Join-Path $env:USERPROFILE 'invokeai'))
$ErrorActionPreference = 'Stop'

# Path-anchored: matches the interpreter/launcher running from this venv, never
# this script's own cmdline (which carries only the bare dir argument).
$root = $Dir.TrimEnd('\')
foreach ($p in Get-Process 'python*','invokeai*' -ErrorAction SilentlyContinue) {
    try { $path = $p.Path } catch { $path = $null }   # exited mid-enumeration
    if ($path -and $path.StartsWith((Join-Path $root '.venv'), [StringComparison]::OrdinalIgnoreCase)) {
        Write-Output "stopping $($p.ProcessName) (pid $($p.Id)) from $path"
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 1

if (Test-Path $Dir) {
    Remove-Item $Dir -Recurse -Force
    Write-Output "removed $Dir"
} else {
    Write-Output "$Dir does not exist: nothing to remove"
}

$defaultRoot = Join-Path $env:USERPROFILE '.invokeai'
if (Test-Path $defaultRoot) {
    Remove-Item $defaultRoot -Recurse -Force
    Write-Output "removed InvokeAI default root ($defaultRoot)"
}
