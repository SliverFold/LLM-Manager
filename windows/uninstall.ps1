# LLM Manager on Windows: stop the manager, remove its scheduled tasks and the
# LAN firewall rule the Phone-access toggle opened.
# Leaves the repo, .venv, the frontend build, logs and running model servers alone.
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'manager.ps1') stop
foreach ($name in 'LLM-Manager Backend', 'LLM-Manager Frontend') {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Write-Output "removed task: $name"
    }
}
# The inbound allow rule is not part of the tasks and nothing else takes it away:
# a box that had Phone access switched on went on accepting LAN connections to
# the dashboard ports after the Manager itself was gone. Name and group are the
# ones platform_compat.WIN_FW_RULE_NAME / WIN_FW_GROUP create (a test pins that
# the two do not drift). Removing a rule needs elevation, and $ErrorActionPreference
# is Stop, so this is guarded: without administrator the uninstall still
# finishes, and says exactly what is left and how to finish it.
try {
    Remove-NetFirewallRule -Name 'LLM-Manager-LAN' -ErrorAction Stop
    Write-Output 'removed firewall rule: LLM-Manager-LAN'
} catch {
    $left = Get-NetFirewallRule -DisplayGroup 'LLM Manager' -ErrorAction SilentlyContinue
    if (-not $left) {
        Write-Output 'no firewall rule to remove'
    } else {
        Write-Warning 'A firewall rule was left behind: removing it needs administrator.'
        Write-Output ("Paste into elevated PowerShell: Remove-NetFirewallRule -DisplayGroup " +
                      "'LLM Manager'")
    }
}
Write-Output 'LLM Manager stopped and removed from startup.'
