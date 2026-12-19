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
$hdr = @{ 'User-Agent' = 'llm-manager' }
# api.github.com serves 60 requests/hour per IP unauthenticated; CI runners share
# IPs, and a 403 there reads exactly like a broken installer. Honour a
# caller-supplied GITHUB_TOKEN (which also helps users behind shared NATs).
if ($env:GITHUB_TOKEN) { $hdr['Authorization'] = "Bearer $env:GITHUB_TOKEN" }

$releases = Invoke-RestMethod 'https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=20' -Headers $hdr

# NVIDIA detection is per-machine, not per-release -- do it once.
$nvidiaDriver = $null
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $nvidiaDriver = [double]((nvidia-smi --query-gpu=driver_version --format=csv,noheader | Select-Object -First 1).Split('.')[0])
    Write-Output "NVIDIA driver $nvidiaDriver"
}

# Pick the right x64 build from ONE release's assets: CUDA (driver-aware) on
# NVIDIA, else Vulkan, else plain CPU. Returns $null if this release doesn't
# have the build yet.
function script:Pick-Build($assets) {
    $asset = $null; $cudart = $null
    if ($null -ne $nvidiaDriver) {
        # CUDA 13 builds need driver 580+; older drivers get the CUDA 12 build.
        $builds = $assets | Where-Object { $_.name -match '^llama-.*-bin-win-cuda-(\d+)\.(\d+)-x64\.zip$' } |
            Sort-Object { [version]($_.name -replace '^.*-cuda-([\d.]+)-x64\.zip$', '$1') } -Descending
        foreach ($b in $builds) {
            $ver = $b.name -replace '^.*-cuda-([\d.]+)-x64\.zip$', '$1'
            if ([int]$ver.Split('.')[0] -ge 13 -and $nvidiaDriver -lt 580) { continue }
            $asset = $b
            $cudart = $assets | Where-Object { $_.name -eq "cudart-llama-bin-win-cuda-$ver-x64.zip" } | Select-Object -First 1
            break
        }
    }
    if (-not $asset) { $asset = $assets | Where-Object { $_.name -match '^llama-.*-bin-win-vulkan-x64\.zip$' } | Select-Object -First 1 }
    if (-not $asset) { $asset = $assets | Where-Object { $_.name -match '^llama-.*-bin-win-cpu-x64\.zip$' } | Select-Object -First 1 }
    if (-not $asset) { return $null }
    @{ asset = $asset; cudart = $cudart }
}

# llama.cpp creates the release object BEFORE its assets finish uploading
# (minutes of staggered uploads), so the newest bNNNN release can list CUDA
# zips but no Vulkan/CPU build yet. Walk candidates newest-first and take the
# first one that actually carries the build we need.
$chosen = $null
foreach ($cand in ($releases | Where-Object {
    $_.tag_name -match '^b\d+$' -and -not $_.draft -and
    ($_.assets | Where-Object { $_.name -match '-bin-win-.*-x64\.zip$' })
})) {
    $chosen = Pick-Build @($cand.assets)
    if ($chosen) { $rel = $cand; break }
    Write-Output "release $($cand.tag_name) has no matching x64 build yet (assets still uploading); trying previous"
}
if (-not $chosen) { throw 'no recent llama.cpp release has a usable Windows x64 build (assets may still be uploading -- retry shortly)' }
Write-Output "latest build release: $($rel.tag_name)"
$assets = @($rel.assets)
$cudart = $chosen.cudart
$asset = $chosen.asset
Write-Output "build: $($asset.name)"
if ($cudart) { Write-Output "CUDA runtime: $($cudart.name)" }
if ($DryRun) { exit 0 }

$bin = Join-Path $Dir 'bin'
# GUID, not the tag: two runs of the same tag (a retry after a failed download,
# or the Manager and a hand-run install at once) would share one directory and
# the last one's cleanup would delete the other's extraction mid-run. Same shape
# as install_basalt.ps1 and windows/install-manager.ps1.
$tmp = Join-Path $env:TEMP ("llamacpp-" + [Guid]::NewGuid().ToString('N'))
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
    ForEach-Object { Write-Output "stopping llama-server pid $($_.ProcessId)"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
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
# llama-server prints its version on stderr; under 'Stop' Windows PowerShell
# turns that into a terminating error and the finished install reported failure.
# Printing the version is NOT a health check: on a clean Windows install the
# prebuilt binaries link the MSVC runtime dynamically, VCRUNTIME140.dll is not
# there, and every exe in the release dies with 0xC0000135 (STATUS_DLL_NOT_FOUND)
# WITHOUT PRINTING A SINGLE BYTE. The old step saw no output, reported nothing,
# and the Manager called the install a success -- then every service built on it
# exited in under a second with an empty log. Check the exit code instead, and
# fix the one cause we can fix ourselves.
$script:versionLines = @()
function script:Test-Binary {
    $ErrorActionPreference = 'Continue'
    $script:versionLines = @(& (Join-Path $bin 'llama-server.exe') --version 2>&1 | ForEach-Object { "$_" })
    $LASTEXITCODE
}
$rc = Test-Binary
$script:versionLines | Select-Object -First 3
if ($rc -ne 0) {
    $vcrun = Join-Path $env:SystemRoot 'System32\VCRUNTIME140.dll'
    if (-not (Test-Path $vcrun)) {
        Write-Output "llama-server.exe cannot start (exit $rc = STATUS_DLL_NOT_FOUND) and $vcrun is missing: the prebuilt binaries need the Visual C++ 2015-2022 redistributable. Installing it (~25 MB)."
        $redist = Join-Path $env:TEMP 'vc_redist.x64.exe'
        Remove-Item -Force $redist -ErrorAction SilentlyContinue
        Invoke-WebRequest 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $redist -UseBasicParsing
        # /quiet needs an elevated token; a standard user gets 5 and falls through
        # to the message below, which tells them to run the same file themselves.
        $inst = Start-Process -FilePath $redist -ArgumentList '/install', '/quiet', '/norestart' -Wait -PassThru
        Write-Output "vc_redist.x64.exe exit $($inst.ExitCode)"
        Remove-Item -Force $redist -ErrorAction SilentlyContinue
        $rc = Test-Binary
    }
    if ($rc -ne 0) {
        throw ("llama-server.exe from $($asset.name) cannot start (exit $rc = 0x{0:X8}). " -f $rc) +
            'The release binaries need the Visual C++ 2015-2022 redistributable ' +
            '(https://aka.ms/vs/17/release/vc_redist.x64.exe) - install it and retry this installer. ' +
            'If it is already installed, this build cannot run on this machine (GPU backend): ' +
            'remove the GPU driver issue or pick the CPU build.'
    }
    Write-Output "llama-server.exe runs after installing the redistributable"
}
Write-Output "llama.cpp $($rel.tag_name) installed in $bin (verified: llama-server.exe --version exited 0)"
