# Install or update llama.cpp on Windows from the latest official release
# (prebuilt binaries: CUDA build on NVIDIA, Vulkan build otherwise).
#   install_llamacpp.ps1 [-Dir <path>] [-DryRun]
# Binaries go to <Dir>\bin (default %USERPROFILE%\llama.cpp\bin), which is
# added to the user PATH. -DryRun prints the chosen release assets only.
param([string]$Dir = (Join-Path $env:USERPROFILE 'llama.cpp'), [switch]$DryRun)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Not /releases/latest: that can point at a non-build release (seen: v1.1.1
# with only nightly-tag.txt). Take the newest bNNNN build that ships Windows
# zips (GitHub marks every bNNNN build as a prerelease, so that flag is ignored).
$releases = Invoke-RestMethod 'https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=20' `
    -Headers @{ 'User-Agent' = 'llm-manager' }
$rel = $releases | Where-Object {
    $_.tag_name -match '^b\d+$' -and -not $_.draft -and
    ($_.assets | Where-Object { $_.name -match '-bin-win-.*-x64\.zip$' })
} | Select-Object -First 1
if (-not $rel) { throw 'no llama.cpp build release with Windows binaries among the last 20 releases' }
Write-Output "latest build release: $($rel.tag_name)"

$assets = @($rel.assets)
$cudart = $null
$asset = $null
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $driver = [double]((nvidia-smi --query-gpu=driver_version --format=csv,noheader | Select-Object -First 1).Split('.')[0])
    # CUDA 13 builds need driver 580+; older drivers get the CUDA 12 build.
    $builds = $assets | Where-Object { $_.name -match '^llama-.*-bin-win-cuda-(\d+)\.(\d+)-x64\.zip$' } |
        Sort-Object { [version]($_.name -replace '^.*-cuda-([\d.]+)-x64\.zip$', '$1') } -Descending
    foreach ($b in $builds) {
        $ver = $b.name -replace '^.*-cuda-([\d.]+)-x64\.zip$', '$1'
        if ([int]$ver.Split('.')[0] -ge 13 -and $driver -lt 580) { continue }
        $asset = $b
        $cudart = $assets | Where-Object { $_.name -eq "cudart-llama-bin-win-cuda-$ver-x64.zip" } | Select-Object -First 1
        break
    }
    Write-Output "NVIDIA driver $driver"
}
if (-not $asset) {
    $asset = $assets | Where-Object { $_.name -match '^llama-.*-bin-win-vulkan-x64\.zip$' } | Select-Object -First 1
}
if (-not $asset) { throw "no Windows x64 build found in release $($rel.tag_name)" }
Write-Output "build: $($asset.name)"
if ($cudart) { Write-Output "CUDA runtime: $($cudart.name)" }
if ($DryRun) { exit 0 }

$bin = Join-Path $Dir 'bin'
$tmp = Join-Path $env:TEMP "llamacpp-$($rel.tag_name)"
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
foreach ($a in @($asset, $cudart) | Where-Object { $_ }) {
    Write-Output "downloading $($a.name) ($([math]::Round($a.size / 1MB)) MB)"
    $zip = Join-Path $tmp $a.name
    Invoke-WebRequest $a.browser_download_url -OutFile $zip -UseBasicParsing
    Expand-Archive -Path $zip -DestinationPath (Join-Path $tmp 'files') -Force
}
$server = Get-ChildItem (Join-Path $tmp 'files') -Recurse -Filter 'llama-server.exe' | Select-Object -First 1
if (-not $server) { throw 'llama-server.exe not found in the release archive' }

# A running llama-server keeps its DLLs locked: stop only servers from this install.
Get-CimInstance Win32_Process -Filter "Name='llama-server.exe'" |
    Where-Object { "$($_.ExecutablePath)".StartsWith($bin, [StringComparison]::OrdinalIgnoreCase) } |
    ForEach-Object { Write-Output "stopping llama-server pid $($_.ProcessId)"; Stop-Process -Id $_.ProcessId -Force }
Remove-Item -Recurse -Force $bin -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $bin | Out-Null
Copy-Item -Recurse -Force (Join-Path $server.DirectoryName '*') $bin
# cudart zips unpack next to the build or at the archive root
Get-ChildItem (Join-Path $tmp 'files') -Filter '*.dll' | Copy-Item -Destination $bin -Force
Set-Content -Path (Join-Path $Dir '.llama_cpp_version') -Value $rel.tag_name
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not (($userPath -split ';') -contains $bin)) {
    [Environment]::SetEnvironmentVariable('Path', ($userPath.TrimEnd(';') + ';' + $bin).TrimStart(';'), 'User')
    Write-Output "added $bin to the user PATH"
}
& (Join-Path $bin 'llama-server.exe') --version 2>&1 | Select-Object -First 3 | ForEach-Object { "$_" }
Write-Output "llama.cpp $($rel.tag_name) installed in $bin"
