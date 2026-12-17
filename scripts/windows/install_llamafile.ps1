# Install or update llamafile on Windows from the latest GitHub release
#   install_llamafile.ps1 [-Dir <path>] [-DryRun]
# One file lands in <Dir> (default %USERPROFILE%\llamafile): llamafile.exe.
# Same GitHub asset the POSIX installer downloads (llamafile-<tag>, plus its
# .zip), renamed -- llamafile is a Cosmopolitan/APE polyglot, so the identical
# bytes carry an MZ header that Windows runs natively; upstream's own Windows
# instruction is "rename the file by adding '.exe' on the end". Ironically the
# Manager marks this backend Experimental for a LINUX problem (no binfmt APE
# handler means the kernel hands the binary to Wine), not a Windows one.
#
# The binary bundles ggml-cuda.dll and ggml-vulkan.dll for x86_64 Windows, so
# there is no vendor branch here the way install_koboldcpp.ps1 needs one: NVIDIA
# and AMD/Intel all get the same file (driver-only, no SDK; ROCm would be a
# separate ggml-rocm.dll download and is not wired).
#
# Unlike LocalAI, upstream publishes no checksums asset, so this installer has
# only the size floor and the .part-then-move discipline -- say so out loud
# rather than pretending to verify.
param([string]$Dir = (Join-Path $env:USERPROFILE 'llamafile'), [switch]$DryRun)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest crawls with the progress bar on
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$exe = 'llamafile.exe'
$hdr = @{ 'User-Agent' = 'llm-manager' }
# api.github.com serves 60 requests/hour per IP unauthenticated; CI runners share
# IPs, and a 403 there reads exactly like a broken installer. Honour a
# caller-supplied GITHUB_TOKEN (which also helps users behind shared NATs).
if ($env:GITHUB_TOKEN) { $hdr['Authorization'] = "Bearer $env:GITHUB_TOKEN" }

$rel = Invoke-RestMethod 'https://api.github.com/repos/mozilla-ai/llamafile/releases/latest' -Headers $hdr
$asset = "llamafile-$($rel.tag_name)"      # the tag-derived asset name
$names = @($rel.assets | ForEach-Object { $_.name })
if ($names -notcontains $asset) {
    throw "release $($rel.tag_name) ships no $asset asset (found: $($names -join ', '))"
}
$dst = Join-Path $Dir $exe
Write-Output "latest release: $($rel.tag_name)"
Write-Output "asset: $asset -> $exe"
Write-Output "target: $dst"
if ($DryRun) { Write-Output 'dry run: nothing downloaded'; exit 0 }

# Idempotence via the tag the installer recorded; re-running this is Update.
$stamp = Join-Path $Dir 'llamafile.version'
if ((Test-Path $dst) -and (Test-Path $stamp)) {
    $cur = (Get-Content $stamp -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($cur -eq $rel.tag_name) { Write-Output "already at $($rel.tag_name) -- nothing to do"; exit 0 }
    Write-Output "updating ($cur -> $($rel.tag_name))"
}

New-Item -ItemType Directory -Force $Dir | Out-Null

# A running llamafile holds the file open, so overwriting in place would leave
# a binary that is neither version.
$running = Get-Process 'llamafile*' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
if ($running) { throw "llamafile from $Dir is running (pid $($running.Id -join ', ')): stop it first" }

# .part then move: an interrupted transfer must never look installed.
$part = $dst + '.part'
Write-Output 'downloading (about 350 MB)...'
Invoke-WebRequest "https://github.com/mozilla-ai/llamafile/releases/download/$($rel.tag_name)/$asset" `
    -OutFile $part -UseBasicParsing

# No upstream checksums asset to verify against, so the floor has to be firm:
# the real fat binary is ~367 MB (the -thin build is smaller and not what we
# download), and anything far under that is an error page or a truncated body.
$size = (Get-Item $part).Length
if ($size -lt 100MB) {
    Remove-Item $part -Force -ErrorAction SilentlyContinue
    throw "downloaded $asset is only $size bytes -- that is not the fat binary"
}

Move-Item $part $dst -Force
Set-Content -Path $stamp -Value $rel.tag_name -Encoding ASCII -NoNewline
New-Item -ItemType Directory -Force (Join-Path $Dir 'models') | Out-Null
Write-Output "llamafile $($rel.tag_name) installed at $dst -- GGUF models go in $Dir\models"
