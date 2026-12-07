# Install or update Basalt on Windows from the latest release archive
# (basalt-<tag>-windows-x64.zip). NVIDIA Blackwell only (compute capability
# 12.x): the binary has no other kernels, so other cards are refused.
#   install_basalt.ps1 [-Dir <path>] [-DryRun]
# Files go to <Dir> (default %USERPROFILE%\basalt): bin\basalt.exe, and
# models\ for the .basalt packs. Existing models and basalt_config.json stay.
param([string]$Dir = (Join-Path $env:USERPROFILE 'basalt'), [switch]$DryRun)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
    throw 'Basalt is NVIDIA-only (Blackwell) and nvidia-smi was not found. Nothing to install.'
}
$caps = @(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>$null)
if (-not ($caps | Where-Object { $_ -match '^\s*12\.' })) {
    throw "Basalt needs a Blackwell GPU (compute capability 12.x). Found: $($caps -join ', ')"
}
Write-Output "GPU compute capability: $($caps -join ', ')"

$releases = Invoke-RestMethod 'https://api.github.com/repos/jesdga95/basalt/releases?per_page=10' `
    -Headers @{ 'User-Agent' = 'llm-manager' }
$rel = $null
$asset = $null
foreach ($r in $releases) {
    if ($r.draft) { continue }
    $a = $r.assets | Where-Object { $_.name -match '^basalt-.*-windows-x64\.zip$' } | Select-Object -First 1
    if ($a) { $rel = $r; $asset = $a; break }
}
if (-not $asset) { throw 'no Basalt release with a windows-x64 archive among the last 10 releases' }
Write-Output "latest release: $($rel.tag_name)"
Write-Output "asset: $($asset.name) ($([math]::Round($asset.size / 1MB)) MB)"
Write-Output "target: $Dir"
if ($DryRun) { Write-Output 'dry run: nothing downloaded'; exit 0 }

$tmp = Join-Path ([IO.Path]::GetTempPath()) ("basalt-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $tmp | Out-Null
try {
    $zip = Join-Path $tmp $asset.name
    Write-Output 'downloading...'
    Invoke-WebRequest $asset.browser_download_url -OutFile $zip -UseBasicParsing
    Expand-Archive $zip -DestinationPath (Join-Path $tmp 'x') -Force
    # The archive may root at basalt-<ver>/: take whatever folder holds bin\basalt.exe.
    $exe = Get-ChildItem (Join-Path $tmp 'x') -Recurse -Filter basalt.exe |
        Where-Object { $_.Directory.Name -eq 'bin' } | Select-Object -First 1
    if (-not $exe) { throw 'bin\basalt.exe not found in the archive' }
    $root = $exe.Directory.Parent.FullName
    New-Item -ItemType Directory -Force $Dir | Out-Null
    # Running basalt.exe is locked: copying over it would fail half-way.
    $running = Get-Process basalt -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
    if ($running) { throw "Basalt from $Dir is running (pid $($running.Id -join ', ')): stop it first" }
    Copy-Item (Join-Path $root '*') $Dir -Recurse -Force
    New-Item -ItemType Directory -Force (Join-Path $Dir 'models') | Out-Null
} finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
$ver = & (Join-Path $Dir 'bin\basalt.exe') --version 2>&1 | Select-Object -First 1
Write-Output "Basalt $($rel.tag_name) installed at $Dir ($ver)"
Write-Output "Put .basalt packs in $(Join-Path $Dir 'models'); the manager writes basalt_config.json on Start."
