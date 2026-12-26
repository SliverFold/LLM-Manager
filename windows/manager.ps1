# Start/stop/restart the LLM Manager on Windows (the systemctl --user equivalent).
#   .\windows\manager.ps1 status
#   .\windows\manager.ps1 restart -Component backend
# Uses the scheduled tasks from windows\setup.ps1 when they exist, otherwise
# runs windows\launcher.ps1 directly. Model servers the backend started keep
# running: only the manager's own processes are stopped.
param(
    [Parameter(Mandatory)][ValidateSet('start', 'stop', 'restart', 'status')][string]$Action,
    [ValidateSet('backend', 'frontend', 'all')][string]$Component = 'all',
    [int]$DelaySeconds = 0,
    [string]$BindHost = '127.0.0.1'
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$launcher = Join-Path $PSScriptRoot 'launcher.ps1'
$taskNames = @{ backend = 'LLM-Manager Backend'; frontend = 'LLM-Manager Frontend' }
$targets = @{
    backend  = @( (Join-Path $repo 'app.py').ToLower() )
    # frontend runs EITHER Next (server.js) or the Rust shell (manager.exe
    # shell) - Get-ComponentProcess matches any candidate so stop/status
    # works for both shapes. launcher.ps1 starts the shell through cmd as
    # ""<repo>\manager.exe" "shell"" and cmd keeps those quotes in
    # Win32_Process.CommandLine, so the bare '<exe> shell' token can only match
    # if the quotes were dropped: try both shapes. The subcommand must stay in
    # the token either way - the chat shim is the SAME executable
    # ('manager.exe shim') and must never be stopped as if it were the frontend.
    frontend = @(
        (Join-Path $repo 'frontend\.next\standalone\server.js').ToLower(),
        ((Join-Path $repo 'manager.exe').ToLower() + ' shell'),
        ((Join-Path $repo 'manager.exe').ToLower() + '" "shell"')
    )
}
. (Join-Path $PSScriptRoot 'ports.ps1')

function Get-Task($c) {
    Get-ScheduledTask -TaskName $taskNames[$c] -ErrorAction SilentlyContinue
}

function Get-ComponentProcess($c) {
    $sup = "-component $c"
    Get-CimInstance Win32_Process | Where-Object {
        $cl = "$($_.CommandLine)".ToLower()
        $hit = $false
        foreach ($t in $targets[$c]) { if ($cl.Contains($t)) { $hit = $true; break } }
        $_.ProcessId -ne $PID -and (
            $hit -or ($cl.Contains('launcher.ps1') -and $cl.Contains($sup)))
    }
}

function Stop-Component($c) {
    $t = Get-OwnTask $c
    if ($t -and $t.State -eq 'Running') { Stop-ScheduledTask -TaskName $taskNames[$c] }
    Get-ComponentProcess $c | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

function Get-TaskOwner($t) {
    # The task names are fixed because the ports are fixed, so a second install on
    # this box finds the FIRST install's tasks sitting under the same names. Reading
    # the action's launcher path says whose task it is. Without that, 'manager.ps1
    # start' from the second install started the OTHER one, 'stop' stopped it, and
    # 'status' printed its state as if it were ours (seen on the test guest: a
    # second install reporting 'task: Ready' for a task that runs the primary).
    foreach ($a in $t.Actions) {
        if ($a.Arguments -match '-File "([^"]+)"') {
            # launcher.ps1 lives in <repo>\windows
            $other = Split-Path -Parent (Split-Path -Parent $matches[1])
            if ($other -and ($other -ne $repo)) { return $other }
        }
    }
    return ''
}

function Get-OwnTask($c) {
    # Only the task that actually runs THIS install. A foreign one is left alone:
    # it belongs to a different directory, and acting on it would start or stop
    # something the user did not mean to touch.
    $t = Get-Task $c
    if (-not $t) { return $null }
    if (Get-TaskOwner $t) { return $null }
    return $t
}

function Start-Component($c) {
    $t = Get-OwnTask $c
    if ($t -and $t.State -ne 'Disabled') {  # a disabled task can't be started
        Start-ScheduledTask -TaskName $taskNames[$c]
    } else {
        $a = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -Component $c -BindHost $BindHost"
        Start-Process -FilePath 'powershell.exe' -ArgumentList $a -WindowStyle Hidden
    }
}

function Test-Port($port) {
    [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

if ($DelaySeconds -gt 0) { Start-Sleep -Seconds $DelaySeconds }
$list = @(if ($Component -eq 'all') { 'backend', 'frontend' } else { $Component })

switch ($Action) {
    'stop' { [array]::Reverse($list); $list | ForEach-Object { Stop-Component $_ } }
    'start' { $list | ForEach-Object { Start-Component $_ } }
    'restart' {
        $rev = $list.Clone(); [array]::Reverse($rev)
        $rev | ForEach-Object { Stop-Component $_ }
        Start-Sleep -Seconds 1
        $list | ForEach-Object { Start-Component $_ }
    }
    'status' {
        foreach ($c in $list) {
            $t = Get-OwnTask $c
            # A task under our name that runs a DIFFERENT install must not be
            # reported as ours: on the test guest a second install printed
            # 'task: Ready' while the Ready task started the primary install.
            $foreign = Get-TaskOwner (Get-Task $c)
            $task = if ($t) { "$($t.State)" }
                elseif ($foreign) { "not ours: runs $foreign" }
                else { 'not installed' }
            $procs = @(Get-ComponentProcess $c | Where-Object { $_.Name -notin 'cmd.exe', 'powershell.exe' })
            $pids = if ($procs) { ($procs.ProcessId -join ', ') } else { '-' }
            # 'listening' has to mean THIS install is listening. The port alone
            # cannot say that: a second install, or any other process, holding it
            # used to print the same word on the line under 'pid: -', so a start
            # that never happened read as a success. Get-ComponentProcess matches
            # on this repo's own paths, so another install's process is not in
            # $procs and the distinction is real rather than assumed.
            $owners = @(Get-NetTCPConnection -LocalPort $ports[$c] -State Listen -ErrorAction SilentlyContinue |
                ForEach-Object { $_.OwningProcess } | Sort-Object -Unique)
            $mine = @($procs | ForEach-Object { $_.ProcessId })
            $ours = $false
            foreach ($o in $owners) {
                if ($mine -contains $o) { $ours = $true; break }
                $op = Get-Process -Id $o -ErrorAction SilentlyContinue
                if ($op -and $op.Path -and $op.Path.StartsWith($repo, [StringComparison]::OrdinalIgnoreCase)) {
                    $ours = $true; break
                }
            }
            $portTxt = if (-not $owners) { 'closed' }
                elseif ($ours) { 'listening' }
                else { "in use by pid $($owners -join ', ') - not this install" }
            '{0,-9} task: {1,-14} pid: {2,-12} port {3}: {4}' -f $c, $task, $pids, $ports[$c], $portTxt
        }
    }
}
