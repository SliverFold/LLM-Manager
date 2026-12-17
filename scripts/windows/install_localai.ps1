# Install or update LocalAI on Windows from the latest GitHub release
# (mudler/LocalAI -- note the org: LocalAI/LocalAI does not exist, and every
# asset the POSIX installer uses lives under mudler/).
#   install_localai.ps1 [-Dir <path>] [-DryRun]
# One file lands in <Dir> (default %USERPROFILE%\localai): local-ai.exe, the
# server binary. Same one-file model as scripts/install_localai.sh, which
# downloads local-ai-<tag>-linux-amd64 and names it local-ai. No venv, no
# checkout; re-running this is also how Update works.
#
# Two things this does that the POSIX script does not: it verifies the download
# against the release's LocalAI-<tag>-checksums.txt, and it records the tag in
# local-ai.version instead of running the binary for --version. Running a
# 200 MB Go binary on every status poll to print a version string is not worth
# it, and a hung child would wedge the status route.
param([string]$Dir = (Join-Path $env:USERPROFILE 'localai'), [switch]$DryRun)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest crawls with the progress bar on
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$exe = 'local-ai.exe'
$hdr = @{ 'User-Agent' = 'llm-manager' }
# api.github.com serves 60 requests/hour per IP unauthenticated; CI runners share
# IPs, and a 403 there reads exactly like a broken installer. Honour a
# caller-supplied GITHUB_TOKEN (which also helps users behind shared NATs).
if ($env:GITHUB_TOKEN) { $hdr['Authorization'] = "Bearer $env:GITHUB_TOKEN" }

$rel = Invoke-RestMethod 'https://api.github.com/repos/mudler/LocalAI/releases/latest' -Headers $hdr
# LocalAI names the asset after the tag, so the name is derived, never pinned.
$asset = "local-ai-$($rel.tag_name)-windows-amd64.exe"
$names = @($rel.assets | ForEach-Object { $_.name })
if ($names -notcontains $asset) {
    throw "release $($rel.tag_name) ships no $asset asset (found: $($names -join ', '))"
}
$dst = Join-Path $Dir $exe
Write-Output "latest release: $($rel.tag_name)"
Write-Output "asset: $asset"
Write-Output "target: $dst"
if ($DryRun) { Write-Output 'dry run: nothing downloaded'; exit 0 }

# Idempotence: re-download only when the recorded tag differs. The Update job
# re-runs this same script, which is how a Windows box tracks upstream.
$stamp = Join-Path $Dir 'local-ai.version'
if ((Test-Path $dst) -and (Test-Path $stamp)) {
    $cur = (Get-Content $stamp -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($cur -eq $rel.tag_name) { Write-Output "already at $($rel.tag_name) -- nothing to do"; exit 0 }
    Write-Output "updating ($cur -> $($rel.tag_name))"
}

New-Item -ItemType Directory -Force $Dir | Out-Null

# A running local-ai.exe holds the file open: the copy would fail half-way and
# leave a binary that is neither the old version nor the new one.
$running = Get-Process 'local-ai*' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
if ($running) { throw "LocalAI from $Dir is running (pid $($running.Id -join ', ')): stop it first" }

# Download to .part and move, so an interrupted transfer never looks installed
# (the manager's tell is simply "local-ai.exe exists").
$part = $dst + '.part'
Write-Output 'downloading (about 220 MB)...'
Invoke-WebRequest "https://github.com/mudler/LocalAI/releases/download/$($rel.tag_name)/$asset" `
    -OutFile $part -UseBasicParsing

$size = (Get-Item $part).Length
if ($size -lt 50MB) {
    Remove-Item $part -Force -ErrorAction SilentlyContinue
    throw "downloaded $asset is only $size bytes -- that is not a binary"
}

# Verify against the release's own checksums file. Failing closed: a silent
# skip would let a truncated or swapped binary through the size check.
$sumsUrl = "https://github.com/mudler/LocalAI/releases/download/$($rel.tag_name)/LocalAI-$($rel.tag_name)-checksums.txt"
$line = $null
try {
    $sums = (Invoke-WebRequest $sumsUrl -UseBasicParsing -Headers $hdr).Content -split "`n"
    $line = ($sums | Where-Object { $_ -match [regex]::Escape($asset) } | Select-Object -First 1)
} catch {
    Write-Output "checksums file unavailable: $($_.Exception.Message)"
}
if (-not $line) {
    Remove-Item $part -Force -ErrorAction SilentlyContinue
    throw "no checksum line for $asset in $sumsUrl -- refusing to install an unverified binary"
}
$want = ($line -split '\s+')[0].ToLower()
$got = (Get-FileHash $part -Algorithm SHA256).Hash.ToLower()
if ($want -ne $got) {
    Remove-Item $part -Force -ErrorAction SilentlyContinue
    throw "checksum mismatch for ${asset}: expected $want got $got"
}
Write-Output "checksum verified ($got)"

Move-Item $part $dst -Force
Set-Content -Path $stamp -Value $rel.tag_name -Encoding ASCII -NoNewline
Write-Output "LocalAI $($rel.tag_name) installed at $dst -- gallery models land in the LocalAI data dir, models go with the backend on uninstall"
