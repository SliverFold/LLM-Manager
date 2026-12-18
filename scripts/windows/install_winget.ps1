# Install or update a Windows app with winget (Ollama, LM Studio).
#   install_winget.ps1 -Id Ollama.Ollama -Name Ollama [-Uninstall] [-DryRun]
# Installs when missing, upgrades when present ("no update" counts as success).
param(
    [Parameter(Mandatory)][string]$Id,
    [Parameter(Mandatory)][string]$Name,
    [string]$FallbackUrl = '',
    [switch]$Uninstall,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$winget = Get-Command winget -ErrorAction SilentlyContinue
if (-not $winget) {
    $hint = if ($FallbackUrl) { " - download it from $FallbackUrl" } else { '' }
    throw "winget is not available (App Installer from the Microsoft Store)$hint"
}
$common = @('--id', $Id, '--exact', '--source', 'winget', '--disable-interactivity')

# winget list's exit code is not the answer: a missing package can exit 0 and say
# so in the table instead, and this line decides whether the next step installs,
# upgrades or does nothing. The id appearing in the output is the evidence.
$out = & winget list @common 2>&1 | Out-String
$installed = ($LASTEXITCODE -eq 0) -and ($out -match [regex]::Escape($Id))
Write-Output "$Name ($Id): $(if ($installed) { 'installed' } else { 'not installed' })"
if ($DryRun) { exit 0 }

if ($Uninstall) {
    if (-not $installed) { Write-Output "$Name is not installed"; exit 0 }
    & winget uninstall @common --silent
} elseif ($installed) {
    & winget upgrade @common --silent --accept-package-agreements --accept-source-agreements
} else {
    & winget install @common --silent --accept-package-agreements --accept-source-agreements
}
$rc = $LASTEXITCODE
# 0x8A15002B: no applicable upgrade; 0x8A150061: already installed
if ($rc -eq 0 -or $rc -eq -1978335189 -or $rc -eq -1978335135) {
    Write-Output "${Name}: done"
    exit 0
}
throw "winget failed with exit code $rc"
