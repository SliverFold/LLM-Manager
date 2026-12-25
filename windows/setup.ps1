# LLM Manager on Windows: first-run installer (the setup.sh equivalent).
# Installs the Python venv, builds the frontend, registers two scheduled
# tasks that start the manager at boot AND at logon, and starts it.
#   powershell -ExecutionPolicy Bypass -File windows\setup.ps1
#   ... -Lan            listen on all interfaces (LAN access; inbound needs a
#                       firewall rule - Windows does not prompt for a task that
#                       starts unattended, see the hint at the end)
#   ... -NoAutostart    install and start, but never autostart
#   ... -NoBootStart    autostart at logon only (the pre-0.5.586 shape)
# No administrator rights needed: the tasks run as you. Starting them with
# nobody signed in is attempted, and skipped with a plain-language reason when
# the account cannot do it - see the S4U note in step 3.
param([switch]$Lan, [switch]$NoAutostart, [switch]$NoBootStart, [switch]$TakeoverTasks)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'ports.ps1')
. (Join-Path $PSScriptRoot 'prereqs.ps1')
$frontendUrl = "http://127.0.0.1:$($ports.frontend)"
$repo = Split-Path $PSScriptRoot -Parent
Set-Location $repo
$bind = if ($Lan) { '0.0.0.0' } else { '127.0.0.1' }
$launcher = Join-Path $PSScriptRoot 'launcher.ps1'
$manager = Join-Path $PSScriptRoot 'manager.ps1'

# The exit code leaves this function OUT OF BAND, in $script:NATIVE_RC.
# A PowerShell function's return value is its entire output stream, so a native
# command's stdout is part of what 'Invoke-Native ...' yields, and returning
# LASTEXITCODE simply appends the code to that stream. Callers here compared the
# call's result to 0 with -ne, and on an ARRAY -ne FILTERS instead of comparing: a
# non-empty result is true, so any command that prints to stdout "failed" no matter
# what it returned. That is how a clean Windows 11 VM reported 'npm install failed
# (exit  up to date in 469ms 0)' for an install that had just succeeded, and why the
# Windows installer never got past step 2: npm prints a summary line, while the steps
# that did pass (python -m venv) happen to print nothing.
$script:NATIVE_RC = 0
function Invoke-Native {
    # Run a native command (pip, npm, ...) and record its exit code in
    # $script:NATIVE_RC. Windows PowerShell 5.1 turns a native command's stderr
    # into a TERMINATING error while 'Stop' is in effect, and pip/npm write
    # notices and progress there every day: the setup would abort in the middle
    # of a good install, before the exit-code check below could say what really
    # happened. So drop to Continue for the call itself and judge the result by
    # exit code - the same shape install_llamacpp.ps1 uses for 'llama-server
    # --version', and the same shape Invoke-Checked uses in the install_* scripts.
    param([string]$Exe, [string[]]$Arguments)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # Sentinel first: a command that is not on PATH at all does not set
        # LASTEXITCODE, and a stale 0 from the previous step reads as success.
        $global:LASTEXITCODE = -1
        & $Exe @Arguments
        $script:NATIVE_RC = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

foreach ($tool in 'node', 'npm') {
    if (-not (Test-NativeTool $tool)) { throw "$tool is not on PATH - install it first" }
}
# 'python' needs more than Get-Command: on a stock Windows 11 image the name
# resolves to the Microsoft Store app-execution alias, a stub that prints
# "Python was not found..." and exits 9009. Run the interpreter instead of
# trusting the filename, and fall back to the python.org 'py' launcher, which the
# alias cannot shadow. (Reproduced on a clean Windows 11 26100 VM.)
$py = Get-UsablePython
if (-not $py) {
    throw ("python is not usable on this machine. If 'where python' points at " +
           '...\AppData\Local\Microsoft\WindowsApps\python.exe that is the Microsoft Store ' +
           'alias, not Python: run install-manager.ps1 -WithPrereqs, or install Python from ' +
           "python.org (its 'py' launcher works here with no PATH changes).")
}

Write-Output '[1/4] Python venv + dependencies'
if (-not (Test-Path '.venv\Scripts\python.exe')) {
    Invoke-Native $py.Exe ($py.Pre + @('-m', 'venv', '.venv'))
    if ($script:NATIVE_RC -ne 0) { throw "$($py.Exe) -m venv failed (exit $script:NATIVE_RC)" }
}
Invoke-Native '.venv\Scripts\python.exe' @('-m', 'pip', 'install', '-q', '-r', 'requirements.txt')
if ($script:NATIVE_RC -ne 0) { throw "pip install failed (exit $script:NATIVE_RC)" }

Write-Output '[2/4] Frontend build (Next.js standalone)'
# frontend\node_modules regularly passes 260 characters. Windows can lift the
# limit, but only where the machine opted in, and the failure it produces (a
# CreateFile error partway through npm install) never mentions the limit. Warn
# before the build rather than after a failed one; enabling it needs elevation,
# so this script does not try to change the machine.
$lp = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' `
       -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled
if ($lp -ne 1) {
    Write-Output 'note: LongPathsEnabled is off here. If the frontend build fails on a long'
    Write-Output "      path, run this from an elevated shell and re-run setup: Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -Value 1"
}
& $manager stop -Component frontend
Push-Location frontend
# npm's summary line goes to stdout, which is exactly the case the exit-code bug
# above could never survive - this step was Windows install death #1. A retry is
# still worth having: registry hiccups and antivirus holding a file mid-extract
# (EPERM/EBUSY in node_modules) are ordinary transients on Windows, and re-running
# is cheap because the venv and the unpacked files are kept.
$npmArgs = @('install', '--no-audit', '--no-fund')
Invoke-Native 'npm' $npmArgs
if ($script:NATIVE_RC -ne 0) {
    Write-Output "npm install failed (exit $script:NATIVE_RC) - retrying once"
    Invoke-Native 'npm' $npmArgs
}
if ($script:NATIVE_RC -ne 0) {
    Pop-Location
    throw ("npm install failed twice (exit $script:NATIVE_RC). npm's own error is above; re-running " +
           'this installer is safe (the venv and downloaded files are kept). If it mentions a path or ' +
           'CreateFile, this machine needs LongPathsEnabled=1 - the note above has the command.')
}
& .\build.ps1 -NoRestart
# MANAGER_SHELL=1 + shipped manager.exe: also bake the static export the Rust
# shell serves (second next build; the standalone tree stays as fallback).
if ($env:MANAGER_SHELL -eq '1' -and (Test-Path (Join-Path (Split-Path $PSScriptRoot -Parent) 'manager.exe'))) {
    Write-Output '  + static export for the Rust shell (STATIC_EXPORT=1)'
    $env:STATIC_EXPORT = '1'
    try { & .\build.ps1 -NoRestart } finally { Remove-Item Env:STATIC_EXPORT -ErrorAction SilentlyContinue }
}
Pop-Location

Write-Output '[3/4] Scheduled tasks (start at boot and at logon)'
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
# The task must be registered under the account Windows actually logged us into.
# $env:USERNAME is the shortcut, and it breaks on Microsoft-account and Azure-AD
# desktops, where it can carry a truncated or mapped form of the name: the task
# registers, shows as ready, and never fires at logon -- which is the silent
# version of "start at logon" failing, the one nobody can reproduce for you.
$me = try { [Security.Principal.WindowsIdentity]::GetCurrent().Name } catch { $env:USERNAME }
if (-not $me) { $me = $env:USERNAME }
# Two triggers: this user's logon, plus machine start. LogonType is the half
# that decides whether a trigger can actually fire: 'Interactive' means the
# task runs only inside a signed-in session, so after a cold reboot the
# Manager stayed DOWN until someone walked up and logged in - which is the
# wrong shape for a box parked in a corner serving models to the LAN.
# 'S4U' is Task Scheduler's "run whether the user is logged on or not" that
# stores no password; it needs the "Log on as a batch job" right, which every
# member of Administrators holds and a standard account may not. This
# installer promises to need no administrator rights, so S4U is attempted and
# the old interactive shape is the fallback - an install that worked before
# must not start failing here, it just keeps the older autostart.
$triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $me)
if (-not $NoBootStart) { $triggers += New-ScheduledTaskTrigger -AtStartup }
$logonTypes = if ($NoBootStart) { @('Interactive') } else { @('S4U', 'Interactive') }
foreach ($c in 'backend', 'frontend') {
    $name = if ($c -eq 'backend') { 'LLM-Manager Backend' } else { 'LLM-Manager Frontend' }
    $arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -Component $c -BindHost $bind"
    # The task names are shared, because the ports are shared: two installs on one
    # box cannot both serve 9000 and 3000. Register-ScheduledTask -Force used to
    # overwrite whatever was there, so installing to a second directory silently
    # moved the first install's autostart onto the new path - and with -NoAutostart
    # the task was then disabled, so at the next boot nothing started at all
    # (witnessed on the test guest: both tasks left pointing at the new dir, state
    # Disabled, the primary still answering only because it was already running).
    # Taking another install's task is now something the user asks for.
    $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($existing) {
        $other = ''
        foreach ($a in $existing.Actions) {
            if ($a.Arguments -match '-File "([^"]+)"') {
                # launcher.ps1 lives in <repo>\windows, so the install root is two
                # levels up from the file the task runs.
                $other = Split-Path -Parent (Split-Path -Parent $matches[1])
            }
        }
        if ($other -and ($other -ne $repo)) {
            if (-not $TakeoverTasks) {
                Write-Output "  ${name}: left alone. This box already autostarts an install at"
                Write-Output "  $other, and both installs use port $($ports.backend)/$($ports.frontend), so the"
                Write-Output "  one installed here ($repo) cannot listen while that one runs."
                Write-Output '  Remove the other install (windows\uninstall.ps1 in it), or re-run this'
                Write-Output '  installer with -TakeoverTasks to move the autostart here on purpose.'
                continue
            }
            Write-Output "  ${name}: moving autostart from $other to $repo (-TakeoverTasks)"
        }
    }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arg -WorkingDirectory $repo
    foreach ($lt in $logonTypes) {
        $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType $lt -RunLevel Limited
        try {
            Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $settings `
                -Principal $principal -Description "LLM Manager $c ($repo)" -Force | Out-Null
            if ($lt -ne 'S4U' -and -not $NoBootStart) {
                # ${name} and not $name: PowerShell reads "$name:" as a
                # drive/scope-qualified variable and refuses to parse the file.
                # tests/test_windows_script_hygiene.py::test_ps1_parses catches
                # this on both CI shards, but it should never reach CI - the
                # guest can ParseFile it for free (scp the file, run the parser).
                Write-Output "  ${name}: starting it with nobody signed in needs the 'Log on as a batch job'"
                Write-Output "  right, which this account does not have - it will start at logon instead."
            }
            break
        } catch {
            if ($lt -ne 'S4U') { throw }
            # Only the S4U attempt may be swallowed; the fallback's own errors
            # are real and must still reach the caller.
        }
    }
    if ($NoAutostart) { Disable-ScheduledTask -TaskName $name | Out-Null }
}

Write-Output '[4/4] Start'
& $manager restart -BindHost $bind
if ($Lan) {
    # The banner in the header used to promise that Windows asks about the
    # firewall. It does not: a scheduled task starting unattended is not an
    # interactive launch, so nothing prompts and inbound connections are simply
    # refused. Point at the one place that states the rule the box needs.
    Write-Output ''
    Write-Output 'Listening on all interfaces. Windows raised no firewall prompt for a task that'
    Write-Output 'starts unattended, so other machines will be refused until a rule exists: open the'
    Write-Output "dashboard at $frontendUrl, Networking card, and copy the command it shows."
}
$ok = $false
$listening = { [bool](Get-NetTCPConnection -LocalPort $ports.backend -State Listen -ErrorAction SilentlyContinue) }
$backendOk = & $listening
for ($i = 0; $i -lt 60 -and -not ($ok -and $backendOk); $i++) {
    Start-Sleep -Seconds 1
    if (-not $ok) {
        try { Invoke-WebRequest "$frontendUrl/" -UseBasicParsing -TimeoutSec 5 | Out-Null; $ok = $true } catch { }
    }
    if (-not $backendOk) { $backendOk = & $listening }
}
if ($ok -and -not $backendOk) {
    # The UI answering first is normal -- it is usually still running from the
    # install being upgraded. So the loop used to exit while the backend was
    # still importing, and the line printed next (manager.ps1 status) said
    # 'port 9000: closed' on a healthy install: a false alarm at exactly the
    # moment a user decides whether the upgrade worked. Give the backend its own
    # budget before its state is printed or judged.
    Write-Output 'waiting for the backend to listen...'
    for ($i = 0; $i -lt 30 -and -not $backendOk; $i++) {
        Start-Sleep -Seconds 1
        $backendOk = & $listening
    }
}
& $manager status
if (-not $ok) { throw "The UI did not answer on $frontendUrl - see $env:USERPROFILE\logs\llm-manager-*.log" }
if (-not $backendOk) { throw "the backend never listened on :$($ports.backend) - see $env:USERPROFILE\logs\llm-manager-backend.log" }
Write-Output ''
Write-Output "Done. UI: $frontendUrl  (backend :$($ports.backend))"
Write-Output "Logs: $env:USERPROFILE\logs\llm-manager-backend.log, llm-manager-frontend.log"
