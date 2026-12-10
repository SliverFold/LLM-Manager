# Pull a Hugging Face GGUF into Ollama (Windows counterpart of
# scripts/download_ollama_model.sh).
#   download_ollama_model.ps1 -Repo bartowski/Foo-GGUF [-Quant Q4_K_M]
# Finds ollama.exe on PATH or in the per-user install (winget / OllamaSetup),
# which the backend's PATH may not include yet. When no Ollama server answers
# (tray app not running), starts a temporary hidden `ollama serve` for the
# pull and stops it afterwards.
param(
    [Parameter(Mandatory)][string]$Repo,
    [string]$Quant = ''
)
$ErrorActionPreference = 'Stop'
function Write-Log($msg) { Write-Output "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $msg" }

$ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
if (-not $ollama) {
    $candidate = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
    if (Test-Path $candidate) { $ollama = $candidate }
}
if (-not $ollama) { throw 'ollama not found - install Ollama first.' }

function Test-Ollama {
    & $ollama list *> $null
    return $LASTEXITCODE -eq 0
}

$temp = $null
try {
    if (-not (Test-Ollama)) {
        Write-Log 'Ollama is not running - starting a temporary server for the pull...'
        $log = Join-Path $env:TEMP 'ollama_pull_daemon.log'
        $temp = Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $log -RedirectStandardError "$log.err"
        foreach ($i in 1..30) {
            Start-Sleep -Milliseconds 500
            if (Test-Ollama) { break }
        }
        if (-not (Test-Ollama)) { throw "temporary Ollama server did not come up (see $log.err)" }
    }
    $name = "hf.co/$Repo"
    if ($Quant) { $name = "${name}:$Quant" }
    Write-Log "Pulling $name into Ollama..."
    & $ollama pull $name
    if ($LASTEXITCODE -ne 0) { throw "ollama pull $name failed (exit $LASTEXITCODE)" }
    Write-Log "Done - '$name' is listed in ollama list and selectable on any Ollama service card."
} finally {
    if ($temp -and -not $temp.HasExited) { Stop-Process -Id $temp.Id -Force -ErrorAction SilentlyContinue }
}
