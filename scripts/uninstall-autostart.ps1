<#
.SYNOPSIS
    移除 AgentChat Windows 开机/登录自启计划任务
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "AgentChat-Supervisor"
)

$ErrorActionPreference = "Stop"

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $existing) {
    Write-Host "[AgentChat] Scheduled task '$TaskName' does not exist." -ForegroundColor DarkGray
    return
}

if ($PSCmdlet.ShouldProcess($TaskName, "Unregister Windows Scheduled Task")) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[AgentChat] Removed scheduled task '$TaskName'." -ForegroundColor Green
}
