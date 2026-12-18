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

$hdr = @{ 'User-Agent' = 'llm-manager' }
# api.github.com serves 60 requests/hour per IP unauthenticated; CI runners share
# IPs, and a 403 there reads exactly like a broken installer. Honour a
# caller-supplied GITHUB_TOKEN (which also helps users behind shared NATs).
if ($env:GITHUB_TOKEN) { $hdr['Authorization'] = "Bearer $env:GITHUB_TOKEN" }

$releases = Invoke-RestMethod 'https://api.github.com/repos/jesdga95/basalt/releases?per_page=10' -Headers $hdr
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
    # Size floor, like every sibling installer: a GitHub rate-limit or error
    # page comes back as a 200 with a few hundred bytes of HTML, and
    # Expand-Archive would then fail with a message about a corrupt zip instead
    # of naming the real problem.
    if ((Get-Item $zip).Length -lt 2MB) {
        throw "downloaded $($asset.name) is only $((Get-Item $zip).Length) bytes -- that is an error page, not the archive"
    }
    # Upstream publishes release.json with a sha256 per asset; nothing consumed it
    # until now. The size floor above catches an error page, but a truncated or
    # swapped archive unpacks fine and fails at launch. Same rule as the LocalAI
    # card: no digest for the exact file we are about to run, we do not run it.
    $manifest = $rel.assets | Where-Object { $_.name -eq 'release.json' } | Select-Object -First 1
    if (-not $manifest) {
        throw "release $($rel.tag_name) carries no release.json -- refusing to install an unverified archive"
    }
    $want = $null
    try {
        $man = Invoke-RestMethod $manifest.browser_download_url -Headers $hdr
        $entry = $man.assets | Where-Object { $_.name -eq $asset.name } | Select-Object -First 1
        if ($entry) { $want = "$($entry.sha256)".ToLower() }
    } catch { Write-Output "release.json unavailable: $($_.Exception.Message)" }
    if (-not $want) {
        throw "no sha256 for $($asset.name) in release.json -- refusing to install an unverified archive"
    }
    $got = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    if ($want -ne $got) { throw "checksum mismatch for $($asset.name): expected $want got $got" }
    Write-Output "checksum verified ($got)"
    Unblock-File -Path $zip -ErrorAction SilentlyContinue   # Mark-of-the-Web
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
# basalt serve runs a Python server (serve\) that needs its own packages; on
# Windows the default python3 is the Microsoft Store stub, so the manager
# passes --python <Dir>\.venv\Scripts\python.exe on Start.
# Native tools write notes to stderr: with 'Stop' PowerShell 5.1 would turn
# them into errors, so exit codes are checked instead.
$ErrorActionPreference = 'Continue'
$py = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($v in '3.12', '3.13', '3.11') {
        & py "-$v" --version *> $null
        if ($LASTEXITCODE -eq 0) { $py = @('py', "-$v"); break }
    }
}
if (-not $py -and (Get-Command python -ErrorAction SilentlyContinue)) { $py = @('python') }
if (-not $py) { Write-Error 'no Python 3.11+ found (install Python 3.12 from python.org)'; exit 1 }
$pyExe = $py[0]
$pyArgs = @($py | Select-Object -Skip 1)
$venvPy = Join-Path $Dir '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
    Write-Output "creating the server venv with $($py -join ' ')"
    & $pyExe @pyArgs -m venv (Join-Path $Dir '.venv')
    if ($LASTEXITCODE -ne 0) { Write-Error 'venv creation failed'; exit 1 }
}
Write-Output 'installing the server packages (requirements.txt)'
& $venvPy -m pip install -q -r (Join-Path $Dir 'requirements.txt') 2>&1 | ForEach-Object { "$_" }
if ($LASTEXITCODE -ne 0) { Write-Error 'pip install -r requirements.txt failed'; exit 1 }

$ver = (& (Join-Path $Dir 'bin\basalt.exe') --version 2>&1 | Select-Object -First 1) -as [string]
Write-Output "Basalt $($rel.tag_name) installed at $Dir ($ver)"
Write-Output "Put .basalt packs in $(Join-Path $Dir 'models'); the manager writes basalt_config.json on Start."
