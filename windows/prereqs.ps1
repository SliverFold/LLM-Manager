# Shared prerequisite probes for the Windows install path.
#
# 'Get-Command python' is not proof that Python exists. A stock Windows 11 image
# puts the Microsoft Store app-execution alias
# (%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe) on PATH, and that file is a
# stub, not an interpreter: it resolves, prints "Python was not found; run
# without arguments to install from the Microsoft Store, or disable this shortcut
# from Settings > Apps > Advanced app settings > App execution aliases." and
# exits 9009. A prereq check built on Get-Command alone therefore accepts the
# stub, -WithPrereqs never installs Python, and the install dies two steps later
# at 'python -m venv failed' with the Store's sentence as the only clue.
#
# Reproduced on a clean Windows 11 26100 VM. The nightly windows-smoke job cannot
# see it: GitHub's windows-latest images ship a real Python, so 'python' there is
# never a stub.
#
# Both windows/install-manager.ps1 (which runs before the repo is unpacked, so it
# carries its own copy) and windows/setup.ps1 (which dot-sources this file) apply
# the same rule; tests/test_windows_package_contract.py keeps them in step.

function Test-NativeTool {
    <#
        True only when the tool exists AND actually runs. Prefix lets a caller ask
        about a specific flavour ('py' with '-3').
    #>
    param([string]$Name, [string[]]$Prefix = @())
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue
    if (-not $cmd) { return $false }
    # The Store alias lives in WindowsApps; treat that as absent whatever it prints.
    if ($cmd.Source -like '*\Microsoft\WindowsApps\*') { return $false }
    # Only the Python family is run-and-checked. The stub problem is specific to
    # python/python3; node and npm are not stub-prone, and driving them as health
    # checks invents failures (a freshly winget-installed Node reported
    # 'missing npm' to this probe while npm 11.21.3 was on PATH and working),
    # which sends people off to install something they already have.
    if ($Name -notin @('python', 'py')) { return $true }
    $probe = if ($Name -eq 'py') { @('-3', '-c', 'import sys; print(sys.executable)') }
             else { @('-c', 'import sys; print(sys.executable)') }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # Sentinel: a command that dies before setting an exit code must not read
        # as the previous step's success.
        $global:LASTEXITCODE = -1
        $out = & $Name @($Prefix + $probe) 2>&1
    } finally {
        $ErrorActionPreference = $prev
    }
    if ($LASTEXITCODE -ne 0) { return $false }
    if (($out -join ' ') -match 'Python was not found') { return $false }
    return $true
}

function Get-UsablePython {
    <#
        The interpreter setup.ps1 should drive: @{ Exe; Pre }, or $null when the
        machine has no real Python. 'py' is the python.org launcher and is not
        shadowed by the Store alias, so an install that put Python on disk but
        lost the PATH race still gets a working interpreter here.
    #>
    if (Test-NativeTool 'python') { return @{ Exe = 'python'; Pre = @() } }
    if (Test-NativeTool 'py') { return @{ Exe = 'py'; Pre = @('-3') } }
    return $null
}
