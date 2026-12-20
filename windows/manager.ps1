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
    backend  = Join-Path $repo 'app.py'
    frontend = Join-Path $repo 'frontend\.next\standalone\server.js'
}
. (Join-Path $PSScriptRoot 'ports.ps1')

function Get-Task($c) {
    Get-ScheduledTask -TaskName $taskNames[$c] -ErrorAction SilentlyContinue
}

function Get-ComponentProcess($c) {
    $target = $targets[$c].ToLower()
    $sup = "-component $c"
    Get-CimInstance Win32_Process | Where-Object {
        $cl = "$($_.CommandLine)".ToLower()
        $_.ProcessId -ne $PID -and (
            $cl.Contains($target) -or ($cl.Contains('launcher.ps1') -and $cl.Contains($sup)))
    }
}

function Stop-Component($c) {
    $t = Get-Task $c
    if ($t -and $t.State -eq 'Running') { Stop-ScheduledTask -TaskName $taskNames[$c] }
    Get-ComponentProcess $c | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

function Start-Component($c) {
    $t = Get-Task $c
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
            $t = Get-Task $c
            $task = if ($t) { "$($t.State)" } else { 'not installed' }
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
