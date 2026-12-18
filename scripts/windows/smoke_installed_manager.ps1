# Does an install someone ACTUALLY did work end to end?
#
# Run this on a machine that has the manager installed by install-manager.ps1
# (default location). CI does exactly that on a Windows runner nightly, because
# up to now the Windows asset had only ever been WRITTEN by CI -- the .ps1 files
# were parsed and their logic unit-tested, but nothing ever downloaded the zip,
# installed it, booted both halves and asked them questions.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\smoke_installed_manager.ps1
#
# Exit 0 = every check passed. Failures print the tail of the manager's own logs,
# which is what a bug report's diagnostics bundle carries anyway.
param(
    [string]$To = (Join-Path $env:LOCALAPPDATA 'Programs\llm-manager')
)
$ErrorActionPreference = 'Stop'
$failures = @()

function Invoke-Check {
    param([string]$Name, [scriptblock]$Body)
    try {
        $detail = & $Body
        Write-Output "PASS  $Name$(if ($detail) { "  ($detail)" })"
    } catch {
        $script:failures += "$Name : $($_.Exception.Message)"
        Write-Output "FAIL  $Name : $($_.Exception.Message)"
    }
}

function Get-Json {
    param([string]$Url, [int]$TimeoutSec = 10)
    $r = Invoke-WebRequest $Url -UseBasicParsing -TimeoutSec $TimeoutSec
    if ($r.StatusCode -ne 200) { throw "HTTP $($r.StatusCode) from $Url" }
    return ($r.Content | ConvertFrom-Json)
}

function Wait-Port {
    # The backend is waitress, started by a scheduled task; it can take a few
    # seconds after `restart`, and a smoke that races it reports a false failure.
    param([string]$Url, [int]$Seconds = 60)
    for ($i = 0; $i -lt $Seconds; $i++) {
        try { Invoke-WebRequest $Url -UseBasicParsing -TimeoutSec 5 | Out-Null; return $true }
        catch { Start-Sleep -Seconds 1 }
    }
    return $false
}

Write-Output "smoke: installed tree at $To"
if (-not (Test-Path (Join-Path $To 'windows\manager.ps1'))) {
    throw "no installed manager at $To - run install-manager.ps1 first (or pass -To)"
}

# Ports come from the same place the installed manager reads them, so an edited
# config\windows-ports.json cannot make this assert against a port nothing runs on.
. (Join-Path $To 'windows\ports.ps1')
$backendUrl = "http://127.0.0.1:$($ports.backend)"
$frontendUrl = "http://127.0.0.1:$($ports.frontend)"

Invoke-Check 'VERSION file present and readable' {
    $v = (Get-Content (Join-Path $To 'VERSION') -ErrorAction Stop | Select-Object -First 1).Trim()
    if (-not $v) { throw 'VERSION is empty' }
    return "v$v"
}

Invoke-Check "backend answers on $($ports.backend)" {
    if (-not (Wait-Port "$backendUrl/api/manager/version")) { throw "no answer on $backendUrl within 60s" }
    return 'http 200'
}

Invoke-Check "backend reports its version" {
    $j = Get-Json "$backendUrl/api/manager/version"
    $expected = (Get-Content (Join-Path $To 'VERSION') | Select-Object -First 1).Trim()
    $found = ($j | ConvertTo-Json -Compress)
    if ($found -notmatch [regex]::Escape($expected)) {
        throw "endpoint does not mention $expected : $found"
    }
    return $expected
}

Invoke-Check "frontend serves on $($ports.frontend)" {
    if (-not (Wait-Port "$frontendUrl/")) { throw "no answer on $frontendUrl within 60s" }
    return 'http 200'
}

Invoke-Check 'start-at-logon tasks registered and enabled' {
    $names = 'LLM-Manager Backend', 'LLM-Manager Frontend'
    $states = foreach ($n in $names) {
        $t = Get-ScheduledTask -TaskName $n -ErrorAction Stop
        if ($t.State -eq 'Disabled') { throw "$n is disabled - start at logon will not happen" }
        "$n=$($t.State)"
    }
    return ($states -join ' ')
}

Invoke-Check 'the diagnostics bundle a user would attach really builds' {
    $zip = Join-Path $env:TEMP ("smoke-bundle-" + [Guid]::NewGuid().ToString('N') + ".zip")
    Invoke-WebRequest "$backendUrl/api/diagnostics/bundle" -OutFile $zip -UseBasicParsing -TimeoutSec 60
    $size = (Get-Item $zip).Length
    if ($size -lt 1000) { throw "bundle is only $size bytes" }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::OpenRead($zip)
    try {
        $members = @($archive.Entries | ForEach-Object { $_.FullName })
    } finally { $archive.Dispose(); Remove-Item $zip -Force -ErrorAction SilentlyContinue }
    foreach ($needed in 'meta.json', 'config/services.json') {
        if ($needed -notin $members) { throw "bundle has no $needed (members: $($members -join ', '))" }
    }
    if (-not ($members | Where-Object { $_ -like 'logs/*' })) { throw 'bundle carries no logs/ member' }
    return "$size B, $($members.Count) members"
}

Invoke-Check 'manager.ps1 stop closes both ports' {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $To 'windows\manager.ps1') stop | Out-Null
    Start-Sleep -Seconds 3
    foreach ($u in "$backendUrl/api/manager/version", "$frontendUrl/") {
        try { Invoke-WebRequest $u -UseBasicParsing -TimeoutSec 5 | Out-Null }
        catch { continue }
        throw "$u still answered after stop"
    }
    return 'both closed'
}

if ($failures) {
    Write-Output ''
    Write-Output "== the manager's own log tails (same thing the diagnostics bundle carries) =="
    foreach ($log in Get-ChildItem (Join-Path $env:USERPROFILE 'logs') -Filter 'llm-manager-*.log' -ErrorAction SilentlyContinue) {
        Write-Output "--- $($log.FullName)"
        Get-Content $log.FullName -Tail 60 | ForEach-Object { Write-Output $_ }
    }
    Write-Output ''
    Write-Output "SMOKE FAILED ($($failures.Count)): " + ($failures -join '; ')
    exit 1
}
Write-Output ''
Write-Output 'SMOKE PASSED - install, both halves, logon tasks, diagnostics bundle, clean stop.'
