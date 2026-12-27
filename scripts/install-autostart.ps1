<#
.SYNOPSIS
    注册 AgentChat Windows 计划任务（当前用户登录时无弹窗自启）

.NOTE
    默认使用 -WhatIf 不会改动系统；确认注册时请执行：
    .\scripts\install-autostart.ps1
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "AgentChat-Supervisor",
    [string]$ConfigPath = "",
    [int]$DelaySeconds = 15
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $ProjectRoot "data\config.json"
} else {
    $ConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)
}

$SupervisorScript = Join-Path $PSScriptRoot "supervisor.py"
if (-not (Test-Path -LiteralPath $SupervisorScript)) {
    throw "supervisor.py not found: $SupervisorScript"
}
if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "Config file not found: $ConfigPath"
}

$pyw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if ($pyw -and $pyw.Source -notmatch "WindowsApps") {
    $PythonW = $pyw.Source
} else {
    $py = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $py -or $py.Source -match "WindowsApps") {
        throw "pythonw.exe / python.exe not found in PATH"
    }
    $sibling = Join-Path (Split-Path $py.Source -Parent) "pythonw.exe"
    $PythonW = if (Test-Path -LiteralPath $sibling) { $sibling } else { $py.Source }
}

$Arguments = "`"$SupervisorScript`" --config `"$ConfigPath`""
$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

Write-Host "Task Name   : $TaskName"
Write-Host "User        : $CurrentUser (LogonType: Interactive)"
Write-Host "Executable  : $PythonW"
Write-Host "Arguments   : $Arguments"
Write-Host "WorkingDir  : $ProjectRoot"
Write-Host "Delay       : PT${DelaySeconds}S"

if ($PSCmdlet.ShouldProcess($TaskName, "Register Windows Scheduled Task at user logon")) {
    $action = New-ScheduledTaskAction -Execute $PythonW -Argument $Arguments -WorkingDirectory $ProjectRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
    if ($DelaySeconds -gt 0) {
        $trigger.Delay = "PT${DelaySeconds}S"
    }
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -Hidden
    $principal = New-ScheduledTaskPrincipal -UserId $CurrentUser -LogonType Interactive -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description "AgentChat headless supervisor (server + agy_bridge)" `
        -Force | Out-Null

    Write-Host "[AgentChat] Registered scheduled task '$TaskName'." -ForegroundColor Green
    Write-Host "To remove later: .\scripts\uninstall-autostart.ps1 -TaskName `"$TaskName`"" -ForegroundColor DarkGray
}
