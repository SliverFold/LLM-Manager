# LLM Manager on Windows: the one-line installer (release bootstrap).
#
#   powershell -ExecutionPolicy Bypass -Command "iex (irm https://github.com/SliverFold/LLM-Manager/releases/latest/download/install-manager.ps1)"
#
#   irm, not iwr: Windows PowerShell's Invoke-WebRequest renders through the
#   Internet Explorer COM engine, and IE is gone from current Windows. The old
#   'iwr ... | iex' line died with 'Object reference not set to an instance of an
#   object' on a up-to-date Windows 11 image before downloading anything, which
#   the nightly windows-smoke.yml run hit and now proves fixed on a real runner.
#
# ...or downloaded and run with switches:
#   Right-click the file and choose "Run with PowerShell" -- double-clicking opens
#   it in Notepad instead, which is why a hand-downloaded install can look like it
#   did nothing. If a PowerShell window opens and closes at once, the execution
#   policy blocked it; use the -Command line above or -File with Bypass below.
#   install-manager.ps1 [-To <path>] [-Tag latest] [-Lan] [-NoAutostart]
#                       [-WithPrereqs] [-DryRun] [-TakeoverTasks]
#   -TakeoverTasks only matters for a second install into a second directory:
#   the autostart task names are shared (the ports are shared), so by default a
#   second install leaves the first one's tasks alone instead of silently
#   stealing them. See setup.ps1.
#
# What it does: download the release's LLM-Manager-windows.zip, unpack it under
# %LOCALAPPDATA%\Programs\llm-manager (default), then run the repo's own
# windows\setup.ps1 there (Python venv, Next.js frontend build, two autostart
# scheduled tasks - boot and logon - and start). Nothing needs administrator
# rights.
#
# Updating is the same command: files are copied over the existing tree, and the
# .venv is left in place because the archive never contains one. Re-running is
# also the update path IN GENERAL -- the in-app self-update button only exists
# for git checkouts, so a zip install updates by re-running this.
#
# Why a zip and not an .exe: the app is a Flask backend plus a Next.js standalone
# frontend, which wants a real Node runtime and a build on the target machine --
# the Linux side's AppImage has no single-file Windows equivalent that would not
# fight that. SmartScreen will warn once on the downloaded script (no code
# signing yet); right-click > Properties > Unblock, or run it through the
# -Command line above.
param(
    [string]$To = (Join-Path $env:LOCALAPPDATA 'Programs\llm-manager'),
    [string]$Tag = 'latest',
    [switch]$Lan,
    [switch]$NoAutostart,
    [switch]$NoBootStart,
    [switch]$TakeoverTasks,
    [switch]$WithPrereqs,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Keep in step with .github/workflows/windows-package.yml -- the asset name is a
# contract between the bootstrap and CI (tests/test_windows_package_contract.py).
$repoOwner = 'SliverFold'
$repoName = 'LLM-Manager'
$asset = 'LLM-Manager-windows.zip'
$base = "https://github.com/$repoOwner/$repoName/releases"
$zipUrl = if ($Tag -eq 'latest') { "$base/latest/download/$asset" } else { "$base/download/$Tag/$asset" }

Write-Output "install dir: $To"
Write-Output "package:     $zipUrl"

# --- prerequisites (setup.ps1 needs a working python, node, npm) ---
# Same rule as windows/prereqs.ps1, carried here on purpose: this bootstrap runs
# before the package is unpacked, so it cannot dot-source that file. The contract
# test keeps the two copies of the probe agreeing.
#
# Get-Command alone is not enough. On a stock Windows 11 image 'python' resolves
# to the Microsoft Store app-execution alias in ...\Microsoft\WindowsApps, a stub
# that prints "Python was not found; run without arguments to install from the
# Microsoft Store ..." and exits 9009. Accepting that stub is exactly what made
# -WithPrereqs skip Python and the install die two steps later at
# 'python -m venv failed' (clean Windows 11 26100 VM; GitHub's runner images ship
# a real Python, so CI never sees it).
function Test-NativeTool {
    param([string]$Name)
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if (-not $cmd) { return $false }
    if ($cmd.Source -like '*\Microsoft\WindowsApps\*') { return $false }
    # Only the Python family is run-and-checked; node and npm are not stub-prone
    # and probing them invents failures (this probe reported 'missing npm' on a
    # box where npm 11.21.3 was on PATH and working).
    if ($Name -notin @('python', 'py')) { return $true }
    $probe = if ($Name -eq 'py') { @('-3', '-c', 'import sys; print(sys.executable)') }
             else { @('-c', 'import sys; print(sys.executable)') }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = -1
        $out = & $Name @probe 2>&1
    } finally {
        $ErrorActionPreference = $prev
    }
    if ($LASTEXITCODE -ne 0) { return $false }
    if (($out -join ' ') -match 'Python was not found') { return $false }
    return $true
}

# setup.ps1 drives either 'python' or the python.org 'py' launcher, and the alias
# cannot shadow 'py', so Python counts as present when either one runs.
$pythonOk = (Test-NativeTool 'python') -or (Test-NativeTool 'py')
$missing = @('node', 'npm') | Where-Object { -not (Test-NativeTool $_) }
if (-not $pythonOk) { $missing = @('python') + $missing }
if ($missing) {
    Write-Output "missing on PATH: $($missing -join ', ')"
    if (('python' -in $missing) -and (Get-Command python -ErrorAction SilentlyContinue)) {
        Write-Output ("note: the 'python' on PATH is the Microsoft Store alias " +
                      "($((Get-Command python).Source)), which is not an interpreter. -WithPrereqs " +
                      'installs a real one; you can also turn the alias off under Settings > Apps > ' +
                      'Advanced app settings > App execution aliases.')
    }
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($WithPrereqs -and $winget) {
        # winget installs per-user here (no admin). PATH is not refreshed for the
        # current process, so after installing we stop and ask for a re-run --
        # silently patching $env:PATH to point at a fresh install is how people
        # end up with two Pythons and a broken venv.
        if ('python' -in $missing) {
            # winget writes its progress and notices to stderr, which Windows
            # PowerShell 5.1 makes a TERMINATING error under 'Stop': the
            # prereq install would die on a notice, and the user would never see
            # the "run this again" instruction below.
            & {
                $ErrorActionPreference = 'Continue'
                $global:LASTEXITCODE = -1
                & winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
            }
        }
        if ('node' -in $missing) {
            & {
                $ErrorActionPreference = 'Continue'
                $global:LASTEXITCODE = -1
                & winget install -e --id OpenJS.NodeJS.LTS --accept-source-agreements --accept-package-agreements
            }
        }
        Write-Output 'Prerequisites installed. Close this PowerShell window and run the same command again (PATH is only refreshed for new processes).'
        exit 0
    }
    if (-not $winget) {
        throw "missing: $($missing -join ', ') - install them manually (python.org, nodejs.org), then re-run."
    }
    throw "missing: $($missing -join ', ') - re-run with -WithPrereqs to install them with winget."
} else {
    # Saying nothing here read as though -WithPrereqs had done nothing at all: a
    # user dry-running a first install cannot otherwise tell that the
    # prerequisites were checked and found on PATH.
    Write-Output 'prerequisites on PATH: python, node, npm (nothing to install)'
}

if ($DryRun) { Write-Output 'dry run: nothing downloaded, nothing installed'; exit 0 }

$tmp = Join-Path $env:TEMP ("llm-manager-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $tmp | Out-Null
try {
    Write-Output 'downloading...'
    $zip = Join-Path $tmp $asset
    Invoke-WebRequest $zipUrl -OutFile $zip -UseBasicParsing
    if ((Get-Item $zip).Length -lt 1MB) {
        throw "downloaded $asset is only $((Get-Item $zip).Length) bytes -- that is an error page, not the package"
    }
    Unblock-File -Path $zip -ErrorAction SilentlyContinue   # Mark-of-the-Web

    Write-Output 'unpacking...'
    $src = Join-Path $tmp 'payload'
    Expand-Archive -LiteralPath $zip -DestinationPath $src
    # The archive holds the repo at its root, not a single wrapper folder. If a
    # future build wraps it, dig into that folder instead of nesting a level.
    $entries = @(Get-ChildItem -Force $src)
    if ($entries.Count -eq 1 -and $entries[0].PSIsContainer -and
        (Test-Path (Join-Path $entries[0].FullName 'windows\setup.ps1'))) {
        $src = $entries[0].FullName
    }
    if (-not (Test-Path (Join-Path $src 'windows\setup.ps1'))) {
        throw "package has no windows\setup.ps1 at its root -- refusing to unpack a package this installer does not understand"
    }

    if (Test-Path $To) {
        Write-Output "existing install found at $To - stopping it before replacing files"
        & (Join-Path $src 'windows\manager.ps1') stop 2>$null | Out-Null
    }
    New-Item -ItemType Directory -Force $To | Out-Null

    Write-Output "installing into $To (existing .venv is kept; the archive never contains one)"
    # Clear the Mark-of-the-Web on the PAYLOAD, before it is copied in. Sweeping
    # $To instead walked the PREVIOUS install's node_modules, and on a box with
    # LongPathsEnabled=0 -- the Windows default -- one path in there sat past
    # MAX_PATH: Unblock-File answered FileNotFound, 'Stop' made that fatal, and
    # the bootstrap had already stopped the running install three lines earlier.
    # A .d.ts five folders deep therefore left the user with nothing installed
    # and nothing running. The payload is also the only tree that can carry a
    # zone marker at all; npm's own output never did.
    $unblockSkipped = 0
    foreach ($f in Get-ChildItem -Path $src -Recurse -File -Force -ErrorAction SilentlyContinue) {
        try {
            Unblock-File -LiteralPath $f.FullName -ErrorAction Stop
        } catch {
            # One unreadable file is not a reason to abandon an install.
            $unblockSkipped++
        }
    }
    if ($unblockSkipped) { Write-Output "  ($unblockSkipped file(s) could not be unblocked; continuing)" }
    Copy-Item -Path (Join-Path $src '*') -Destination $To -Recurse -Force

    # setup.ps1 does the venv, the frontend build and the two autostart tasks.
    $setupArgs = @('-File', (Join-Path $To 'windows\setup.ps1'))
    if ($Lan) { $setupArgs += '-Lan' }
    if ($NoAutostart) { $setupArgs += '-NoAutostart' }
    if ($NoBootStart) { $setupArgs += '-NoBootStart' }
    if ($TakeoverTasks) { $setupArgs += '-TakeoverTasks' }
    Write-Output 'running windows\setup.ps1 ...'
    & {
        # powershell.exe is a native command here: setup.ps1's own pip/npm
        # output arrives on stderr, which 'Stop' would treat as fatal to the
        # bootstrap while the setup is still running fine.
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = -1
        & powershell @setupArgs
    }
    if ($LASTEXITCODE -ne 0) {
        # This bootstrap STOPPED a working install to replace its files. If setup
        # then fails, throwing alone leaves the machine with nothing running --
        # the user's dashboard is gone and the upgrade looked like a deletion.
        # Bring back what was there best-effort, then report the real failure.
        & (Join-Path $To 'windows\manager.ps1') start 2>$null | Out-Null
        throw "setup.ps1 failed (exit $LASTEXITCODE) - see its output above; the install was restarted if it could start"
    }

    $ver = try { (Get-Content (Join-Path $To 'VERSION') -ErrorAction Stop | Select-Object -First 1) } catch { 'unknown' }
    # Ask the installed tree which ports it actually runs on: config\windows-ports.json
    # is user-editable (and gitignored), so a printed 3000 can be a lie after an
    # override - ports.ps1 reads exactly what manager.ps1 and the launcher read.
    $fe = 3000
    try {
        . (Join-Path $To 'windows\ports.ps1')
        if ($ports -and $ports.frontend) { $fe = $ports.frontend }
    } catch { }
    Write-Output ""
    Write-Output "LLM Manager $ver installed at $To"
    Write-Output "Dashboard: http://127.0.0.1:$fe   (it starts at boot and at logon; stop it with windows\manager.ps1 stop)"
    Write-Output "Update later: run this same command again."
}
finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
