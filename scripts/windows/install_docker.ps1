# Install or check Docker Desktop, the engine the Manager's container-backed
# cards run on (Paiton, SearXNG, radiance).
#   install_docker.ps1            install when missing, then report the engine
#   install_docker.ps1 -Check     print state + prerequisites, change nothing
#   install_docker.ps1 -DryRun    the same, plus the command it would run
#   install_docker.ps1 -Uninstall remove the package (leaves WSL/Hyper-V alone)
#
# Docker Desktop is a machine-level install: winget raises a UAC prompt, so an
# SSH session or a scheduled task with no desktop cannot finish it. The script
# says that plainly with the exact command rather than reporting a success that
# never happened. It also checks the virtualization prereqs up front, because
# inside a VM they fail three steps later as a winget error nobody can read.
param([switch]$Check, [switch]$DryRun, [switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$Id = 'Docker.DockerDesktop'
$Common = @('--id', $Id, '--exact', '--source', 'winget', '--disable-interactivity')
$InstallCmd = "winget install -e --id $Id --silent --accept-package-agreements --accept-source-agreements"
$script:NATIVE_RC = 0

function Invoke-NativeProbe {
    # Run a native command, return its output as one line, leave the exit code in
    # $script:NATIVE_RC. The preference has to come down for the call: docker.exe
    # writes a real failure ("no daemon") to stderr, and PowerShell 5.1 with
    # $ErrorActionPreference = 'Stop' turns that first stderr line into a
    # terminating NativeCommandError. A probe must read the failure, not die on it.
    param([string]$Exe, [string[]]$Rest = @())
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $out = ''
    try {
        # PowerShell 5.1 merges a native command's stderr in as ErrorRecord
        # objects, so `2>&1 | Out-String` prints the whole decoration
        # ('+ CategoryInfo : NotSpecified ...') around the one line that matters.
        # Unwrap the records to their message: the daemon-down and no-WSL2
        # sentences then read the way the card shows them.
        $out = & $Exe @Rest 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }
        } | Out-String
        $script:NATIVE_RC = $LASTEXITCODE
    } catch {
        $script:NATIVE_RC = 1
        $out = $_.Exception.Message
    } finally {
        $ErrorActionPreference = $prev
    }
    # wsl.exe writes UTF-16LE and PowerShell 5.1 decodes native output through the
    # console codepage, which leaves a NUL between every character. They are
    # invisible in a terminal but turn the block into control characters in the job
    # log the dashboard renders -- and they break -match, so decisions must not be
    # taken from this text (see $WslRc below). Drop them before collapsing runs.
    $out = $out.Replace([string][char]0, '')
    return (($out -replace "`r", ' ' -replace "`n", ' ') -replace '\s+', ' ').Trim()
}

function Get-DockerCli {
    # Docker Desktop's CLI sits in its install folder and only reaches PATH once
    # the desktop app has run under this account, so a PATH-only probe calls a
    # real install 'not installed' (the same mistake the status card made).
    $c = Get-Command docker -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    foreach ($base in @($Env:ProgramFiles, ${Env:ProgramFiles(x86)}, $Env:LOCALAPPDATA)) {
        if (-not $base) { continue }
        $p = Join-Path $base 'Docker\Docker\resources\bin\docker.exe'
        if (Test-Path $p) { return $p }
    }
    return ''
}

$Cli = Get-DockerCli
$Engine = ''
if ($Cli) {
    $Engine = Invoke-NativeProbe -Exe $Cli -Rest @('version', '--format', '{{.Server.Version}}')
    if ($script:NATIVE_RC -ne 0) { $Engine = '' }
}

Write-Output '== Docker state =='
if (-not $Cli) {
    Write-Output 'cli:    not installed'
} else {
    Write-Output "cli:    $Cli"
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Write-Output '        (found in the Docker Desktop folder, not on this PATH - start Docker Desktop once, or add that folder to PATH)'
    }
}
if ($Engine) { Write-Output "engine: $Engine" } else { Write-Output 'engine: not reachable' }

$Winget = Get-Command winget -ErrorAction SilentlyContinue
$PkgInstalled = $false
if ($Winget) {
    # winget list's exit code is not the answer: a missing package can exit 0 and
    # say so in the table instead. The id appearing in the output is the evidence.
    $List = Invoke-NativeProbe -Exe 'winget' -Rest (@('list') + $Common)
    $PkgInstalled = ($script:NATIVE_RC -eq 0) -and ($List -match [regex]::Escape($Id))
    Write-Output "winget: present, $Id $(if ($PkgInstalled) { 'in the package table' } else { 'not in the package table' })"
} else {
    Write-Output 'winget: not available (App Installer from the Microsoft Store)'
}

$Elevated = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Output "session: $(if ($Elevated) { 'elevated' } else { 'not elevated' })"

if ($Uninstall) {
    if (-not $Winget) { throw 'winget is not available - uninstall Docker Desktop from Windows Settings > Apps' }
    if (-not $PkgInstalled) { Write-Output "$Id is not installed"; exit 0 }
    if (-not $Elevated) {
        Write-Output "This session is not elevated; run this in an elevated PowerShell:"
        Write-Output "  winget uninstall @('--id', $Id, '--exact', '--source', 'winget')"
        exit 2
    }
    Invoke-NativeProbe -Exe 'winget' -Rest (@('uninstall') + $Common + @('--silent')) | Out-Null
    Write-Output "rc=$script:NATIVE_RC. $Id removed; WSL2 and the Hyper-V feature are left as they are, and the ~/.docker folder is left for you to delete."
    exit 0
}

# Prerequisites for the WSL2 backend (Docker Desktop's default), reported up
# front: inside a VM without nested virtualization winget fails later with a
# message that does not mention virtualization at all.
$Build = [System.Environment]::OSVersion.Version.Build
$Hypervisor = $false
$Firmware = $false
try { $Hypervisor = (Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).HypervisorPresent } catch { }
try { $Firmware = @((Get-CimInstance Win32_Processor -ErrorAction Stop).VirtualizationFirmwareEnabled) -contains $true } catch { }
$Wsl = Get-Command wsl -ErrorAction SilentlyContinue
if ($Wsl) {
    $WslState = Invoke-NativeProbe -Exe 'wsl' -Rest @('--status')
    $WslRc = $script:NATIVE_RC
} else {
    $WslState = 'wsl.exe not present'
    $WslRc = 1
}
# Presence comes from the exit code, not the wording. On the test guest the
# sentence '...is not installed' arrived with a NUL between characters, so
# -match 'not installed' was false while the line plainly said it: rc != 0 from
# --status is the same fact stated reliably. The text is printed for the human.
$WslMissing = (-not $Wsl) -or ($WslRc -ne 0)
Write-Output "prereq: OS build $Build (WSL2 needs 19041 or newer)"
Write-Output "prereq: hypervisor present $Hypervisor, virtualization enabled in firmware $Firmware"
Write-Output "prereq: wsl (rc=$WslRc) $WslState"

if ($Engine) {
    Write-Output 'Docker is installed and the engine answers; nothing to do.'
    exit 0
}
if ($Check -or $DryRun) {
    Write-Output "would run: $InstallCmd"
    if ($WslMissing) { Write-Output '  ...and WSL2 is missing here, so Docker Desktop would enable it, which costs a sign-out (sometimes a reboot) before any engine answers.' }
    if ($Check) { Write-Output '(--Check: nothing changed)' }
    exit 0
}
if (-not $Winget) {
    Write-Output 'winget is not available. Get App Installer from the Microsoft Store, or download Docker Desktop from https://www.docker.com/products/docker-desktop/ and run that installer in a terminal.'
    exit 2
}
if (-not $Elevated) {
    Write-Output 'This session is not elevated, and winget raises a UAC prompt an SSH session or a desktopless scheduled task cannot answer.'
    Write-Output 'Run this in an elevated PowerShell window, then refresh the card:'
    Write-Output "  $InstallCmd"
    exit 2
}
if (-not $Hypervisor -and -not $Firmware) {
    Write-Output 'No virtualization is visible to this OS. Docker Desktop needs WSL2 or Hyper-V, and inside a VM that means the host must expose nested virtualization to the guest.'
    Write-Output 'On a KVM host: pass cpu flags="vmx" (and load nested=1 in kvm_intel); on Hyper-V: Set-VMProcessor -ExposeVirtualizationExtensions $true. Then re-run.'
    exit 2
}

Write-Output "== Installing $Id (this is a large download) =="
if ($WslMissing) { Write-Output 'WSL2 is not installed here; Docker Desktop can enable it, and that needs a sign-out (sometimes a reboot) before the engine starts.' }
Invoke-NativeProbe -Exe 'winget' -Rest (@('install') + $Common + @('--silent')) | Out-Null
$Rc = $script:NATIVE_RC
# -1978335135: already installed (winget's 0x8A150061), which is a success here.
if ($Rc -ne 0 -and $Rc -ne -1978335135) { throw "winget failed with exit code $Rc" }

Write-Output 'Docker Desktop installed. Start it from the Start menu once to accept the terms and bring up the engine; if WSL2 was enabled by this install, sign out and back in first.'
$Cli2 = Get-DockerCli
$Engine2 = ''
if ($Cli2) {
    $Engine2 = Invoke-NativeProbe -Exe $Cli2 -Rest @('version', '--format', '{{.Server.Version}}')
    if ($script:NATIVE_RC -ne 0) { $Engine2 = '' }
}
Write-Output "engine now: $(if ($Engine2) { $Engine2 } else { 'not answering yet - open Docker Desktop, then refresh this card' })"
exit 0
