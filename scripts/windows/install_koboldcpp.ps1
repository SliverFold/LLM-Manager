# Install or update KoboldCpp on Windows from the latest GitHub release
# (LostRuins/koboldcpp). NVIDIA gets koboldcpp.exe (CUDA); every other box gets
# koboldcpp-nocuda.exe, whose Vulkan backend covers AMD and Intel -- the manager
# adds --usevulkan on Start, exactly like scripts/install_koboldcpp.sh does for
# CPU boxes on POSIX.
#   install_koboldcpp.ps1 [-Dir <path>] [-DryRun]
# One file lands in <Dir> (default %USERPROFILE%\koboldcpp): the .exe itself.
# No venv, no checkout. GGUF models go in <Dir>\models; re-running this updates
# the binary in place (that is also how Update works).
param([string]$Dir = (Join-Path $env:USERPROFILE 'koboldcpp'), [switch]$DryRun)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest crawls with the progress bar on
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Same vendor rule as the POSIX installer: nvidia-smi present means the CUDA
# build, absent means nocuda plus Vulkan.
$asset = 'koboldcpp-nocuda.exe'
$why = 'no nvidia-smi found: CPU/Vulkan build'
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $asset = 'koboldcpp.exe'
    $why = 'nvidia-smi found: CUDA build'
}
Write-Output "build: $asset ($why)"

$hdr = @{ 'User-Agent' = 'llm-manager' }
# api.github.com serves 60 requests/hour per IP unauthenticated; CI runners share
# IPs, and a 403 there reads exactly like a broken installer. Honour a
# caller-supplied GITHUB_TOKEN (which also helps users behind shared NATs).
if ($env:GITHUB_TOKEN) { $hdr['Authorization'] = "Bearer $env:GITHUB_TOKEN" }

$rel = Invoke-RestMethod 'https://api.github.com/repos/LostRuins/koboldcpp/releases/latest' -Headers $hdr
$names = @($rel.assets | ForEach-Object { $_.name })
if ($names -notcontains $asset) {
    throw "release $($rel.tag_name) ships no $asset asset (found: $($names -join ', '))"
}
$dst = Join-Path $Dir $asset
Write-Output "latest release: $($rel.tag_name)"
Write-Output "target: $dst"
if ($DryRun) { Write-Output 'dry run: nothing downloaded'; exit 0 }

New-Item -ItemType Directory -Force $Dir | Out-Null
# A running koboldcpp.exe cannot be overwritten: the copy would fail half-way
# and leave a binary that is neither the old version nor the new one.
$running = Get-Process koboldcpp* -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($Dir, [StringComparison]::OrdinalIgnoreCase) }
if ($running) { throw "KoboldCpp from $Dir is running (pid $($running.Id -join ', ')): stop it first" }

# Download to .part and move, so an interrupted transfer never looks installed
# (the manager's tell is simply "the .exe exists").
$part = $dst + '.part'
Write-Output 'downloading...'
Invoke-WebRequest "https://github.com/LostRuins/koboldcpp/releases/download/$($rel.tag_name)/$asset" `
    -OutFile $part -UseBasicParsing
$size = (Get-Item $part).Length
if ($size -lt 10MB) {
    Remove-Item $part -Force -ErrorAction SilentlyContinue
    throw "downloaded $asset is only $size bytes -- that is not a binary"
}
Move-Item $part $dst -Force
New-Item -ItemType Directory -Force (Join-Path $Dir 'models') | Out-Null
# The version comes from the release tag, not from running the binary: KoboldCpp
# is a GUI app, and --help on the Windows build opens its window instead of
# printing the banner the POSIX installer greps for. The Manager reads this stamp
# for the card's version line (installer.WIN_VERSION_STAMPS).
Set-Content -Path (Join-Path $Dir 'koboldcpp.version') -Value $rel.tag_name -Encoding ASCII -NoNewline
Write-Output "KoboldCpp $($rel.tag_name) installed at $dst -- GGUF models go in $(Join-Path $Dir 'models')"
