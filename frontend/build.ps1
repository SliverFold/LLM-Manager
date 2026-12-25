# Windows version of build.sh: build the Next.js frontend, copy the static
# assets into the standalone tree (without them the UI is a white screen),
# restart the frontend and check that the page and its assets load.
#   .\frontend\build.ps1            build + restart + check
#   .\frontend\build.ps1 -NoRestart build only (used by windows\setup.ps1)
param([switch]$NoRestart)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$manager = Join-Path (Split-Path $PSScriptRoot -Parent) 'windows\manager.ps1'
. (Join-Path (Split-Path $manager -Parent) 'ports.ps1')
$frontendUrl = "http://127.0.0.1:$($ports.frontend)"

# The running server keeps native modules in .next\standalone loaded, and
# Windows won't overwrite loaded files: stop it before building.
if (-not $NoRestart) { & $manager stop -Component frontend }

# setup.ps1 installs deps once, but the updater path (git pull -> build) can land
# on a checkout that never had them: on a real Windows install with no
# frontend\node_modules, 'npx next build' answered "Could not find the Next.js
# package" and both updater routes still reported success. Install from the
# lockfile here so an update can rebuild the dashboard on its own.
if (-not (Test-Path 'node_modules') -and (Test-Path 'package-lock.json')) {
    Write-Output '==> installing frontend dependencies (node_modules missing)'
    & {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = -1
        & npm ci
    }
    if ($LASTEXITCODE -ne 0) {
        & {
            $ErrorActionPreference = 'Continue'
            $global:LASTEXITCODE = -1
            & npm install
        }
        if ($LASTEXITCODE -ne 0) {
            throw ("frontend dependencies could not be installed (npm exit $LASTEXITCODE) - " +
                  'the dashboard cannot be rebuilt without frontend\node_modules; install Node.js ' +
                  'or run windows\setup.ps1')
        }
    }
}

Write-Output '==> next build'
$previousApiUrl = $env:API_URL
try {
    if (-not $env:API_URL -and -not $env:NEXT_PUBLIC_API_URL) {
        $env:API_URL = "http://127.0.0.1:$($ports.backend)"
    }
    # npx/next write progress and warnings to stderr, which Windows PowerShell
    # 5.1 turns into a TERMINATING error under 'Stop': a good build aborts on a
    # notice before the exit-code check below can report the real result.
    & {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = -1
        & npx next build
    }
    if ($LASTEXITCODE -ne 0) { throw "next build failed (exit $LASTEXITCODE)" }
} finally {
    $env:API_URL = $previousApiUrl
}

# STATIC_EXPORT=1 (Rust shell path): 'output: export' wrote out\ - there is no
# standalone tree to decorate and nothing to restart. Same guard as build.sh:
# a local export build must never touch the live Next unit.
if ($env:STATIC_EXPORT -eq '1') {
    if (Test-Path 'out\index.html') { Write-Output 'OK (out/ ready for the Rust shell)'; exit 0 }
    throw 'STATIC_EXPORT=1 but out\index.html missing - next did not produce the export'
}

Write-Output '==> copying static assets into the standalone tree'
$sa = '.next\standalone'
Remove-Item -Recurse -Force "$sa\.next\static", "$sa\public" -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path "$sa\.next" | Out-Null
Copy-Item -Recurse '.next\static' "$sa\.next\static"
if (Test-Path 'public') { Copy-Item -Recurse 'public' "$sa\public" }

Write-Output '==> installing gateway wrapper (X-Manager-Remote socket stamp)'
# The swap frontend/build.sh does on Linux, and it is not optional: the wrapper
# stamps the TRUE client socket before Next sees it, which is how the backend
# tells the Manager's own browser (loopback behind this proxy) apart from a LAN
# device. With the stock server.js, pairing can never complete on Windows -
# verified on a real install: every /api call returned 403 once Networking was
# on, ?token= set no cookie, and the local dashboard was locked out too.
if ((Test-Path 'manager-server.js') -and (Test-Path "$sa\server.js")) {
    $head = Get-Content "$sa\server.js" -TotalCount 4 -ErrorAction SilentlyContinue | Out-String
    if ($head -notmatch 'server-real\.js') {
        Copy-Item -Force "$sa\server.js" "$sa\server-real.js"
    }
    Copy-Item -Force 'manager-server.js' "$sa\server.js"
}

if ($NoRestart) { Write-Output 'OK'; exit 0 }

Write-Output '==> starting frontend'
& $manager start -Component frontend
$page = $null
for ($i = 0; $i -lt 30 -and -not $page; $i++) {
    Start-Sleep -Seconds 1
    try { $page = Invoke-WebRequest "$frontendUrl/" -UseBasicParsing -TimeoutSec 5 } catch { }
}
if (-not $page) { throw "FAILED: frontend did not answer on $frontendUrl/" }

# White-screen detector: 200 on the page but 404 on its own JS/CSS.
$bad = 0
$chunks = [regex]::Matches($page.Content, '/_next/static/[^"]+\.(js|css)') |
    ForEach-Object { $_.Value } | Sort-Object -Unique | Select-Object -First 25
foreach ($c in $chunks) {
    try { Invoke-WebRequest "$frontendUrl$c" -UseBasicParsing -TimeoutSec 10 | Out-Null }
    catch { $bad++; Write-Output "  missing asset: $c" }
}
if ($bad -gt 0) { throw "FAILED: $bad asset(s) not loading (white-screen state)" }
Write-Output '==> frontend HTTP 200, all assets OK'
Write-Output 'OK'
