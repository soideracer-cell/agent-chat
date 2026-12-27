<#
.SYNOPSIS
    AgentChat Windows 后台常驻管理脚本（启动 / 停止 / 重启 / 状态 / 日志 / 日志轮转）

.USAGE
    .\scripts\agentchat.ps1 start
    .\scripts\agentchat.ps1 stop
    .\scripts\agentchat.ps1 restart
    .\scripts\agentchat.ps1 status
    .\scripts\agentchat.ps1 logs [-LogName server|agy_bridge|supervisor] [-Tail 40]
    .\scripts\agentchat.ps1 rotate-logs
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("start", "stop", "restart", "status", "logs", "rotate-logs")]
    [string]$Action = "status",

    [string]$ConfigPath = "",
    [string]$LogName = "server",
    [int]$Tail = 40,
    [int]$WaitSeconds = 15,
    [string]$ProxyUrl = $env:AGENTCHAT_PROXY
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $ProjectRoot "data\config.json"
} else {
    $ConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    throw "Config file not found: $ConfigPath"
}

$ConfigJson = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$HostAddr = if ($ConfigJson.host) { [string]$ConfigJson.host } else { "127.0.0.1" }
$Port = if ($ConfigJson.port) { [int]$ConfigJson.port } else { 8780 }
$DataDirRaw = if ($ConfigJson.data_dir) { [string]$ConfigJson.data_dir } else { "data" }
if ([System.IO.Path]::IsPathRooted($DataDirRaw)) {
    $DataDir = $DataDirRaw
} else {
    $DataDir = Join-Path $ProjectRoot $DataDirRaw
}
$ProbeHost = if ($HostAddr -eq "0.0.0.0" -or $HostAddr -eq "::") { "127.0.0.1" } else { $HostAddr }
$HealthUrl = "http://${ProbeHost}:${Port}/api/health"

$RunDir = Join-Path $DataDir "run"
$LogsDir = Join-Path $DataDir "logs"
$StateFile = Join-Path $RunDir "state.json"
$StopFlag = Join-Path $RunDir "stop.flag"
$RotateFlag = Join-Path $RunDir "rotate.flag"
$SupervisorScript = Join-Path $PSScriptRoot "supervisor.py"

function Get-PythonW {
    $pyw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($pyw -and $pyw.Source -notmatch "WindowsApps") {
        return $pyw.Source
    }
    $py = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($py -and $py.Source -notmatch "WindowsApps") {
        $sibling = Join-Path (Split-Path $py.Source -Parent) "pythonw.exe"
        if (Test-Path -LiteralPath $sibling) { return $sibling }
        return $py.Source
    }
    throw "pythonw.exe / python.exe not found in PATH"
}

function Get-SupervisorState {
    if (-not (Test-Path -LiteralPath $StateFile)) {
        return $null
    }
    try {
        return (Get-Content -LiteralPath $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Get-LiveProcessByPid([int]$TargetPid, [string]$MustContain = "") {
    if ($TargetPid -le 0) { return $null }
    try {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $TargetPid" -ErrorAction SilentlyContinue
        if (-not $proc) { return $null }
        if ($MustContain -and ([string]$proc.CommandLine -notlike "*$MustContain*")) {
            return $null
        }
        return $proc
    } catch {
        return $null
    }
}

function Get-SupervisorProcess {
    $state = Get-SupervisorState
    if ($state -and $state.supervisor_pid) {
        $p = Get-LiveProcessByPid -TargetPid ([int]$state.supervisor_pid) -MustContain "supervisor.py"
        if ($p) { return $p }
    }
    $matches = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*$SupervisorScript*" }
    return ($matches | Select-Object -First 1)
}

function Test-Health {
    try {
        # Bypass system HTTP proxy by default when probing local or private-network IPs.
        # Pass -ProxyUrl or set $env:AGENTCHAT_PROXY only if you explicitly need a proxy.
        $req = [System.Net.HttpWebRequest]::Create($HealthUrl)
        $req.Method = "GET"
        $req.Accept = "application/json"
        if ([string]::IsNullOrWhiteSpace($ProxyUrl)) {
            $req.Proxy = $null
        } else {
            $req.Proxy = New-Object System.Net.WebProxy($ProxyUrl)
        }
        $req.Timeout = 3000
        $req.ReadWriteTimeout = 3000
        $httpResp = [System.Net.HttpWebResponse]$req.GetResponse()
        try {
            $reader = New-Object System.IO.StreamReader($httpResp.GetResponseStream(), [System.Text.Encoding]::UTF8)
            try {
                $body = $reader.ReadToEnd()
            } finally {
                $reader.Dispose()
            }
            $resp = $body | ConvertFrom-Json
            return @{ ok = ($resp.status -eq "ok"); data = $resp; error = $null }
        } finally {
            $httpResp.Dispose()
        }
    } catch {
        return @{ ok = $false; data = $null; error = $_.Exception.Message }
    }
}

function Get-TailscaleStatus {
    $ts = Get-Command tailscale.exe -ErrorAction SilentlyContinue
    if (-not $ts) {
        foreach ($p in @("C:\Program Files\Tailscale\tailscale.exe", "C:\Program Files (x86)\Tailscale\tailscale.exe")) {
            if (Test-Path -LiteralPath $p) { $ts = @{ Source = $p }; break }
        }
    }
    if (-not $ts) {
        return @{ installed = $false; ip = $null }
    }
    try {
        $ipOut = & $ts.Source ip -4 2>$null | Select-Object -First 1
        $ipText = if ($ipOut) { $ipOut.ToString().Trim() } else { $null }
        return @{ installed = $true; ip = $ipText }
    } catch {
        return @{ installed = $true; ip = $null }
    }
}

function Invoke-Start {
    New-Item -ItemType Directory -Force -Path $RunDir, $LogsDir | Out-Null
    $existing = Get-SupervisorProcess
    if ($existing) {
        Write-Host "[AgentChat] Supervisor is already running (PID $($existing.ProcessId))." -ForegroundColor Yellow
        Invoke-Status
        return
    }
    if (Test-Path -LiteralPath $StopFlag) {
        Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    }

    $pythonW = Get-PythonW
    $cmdLine = "`"$pythonW`" `"$SupervisorScript`" --config `"$ConfigPath`""
    $launchedPid = $null
    try {
        $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }
        $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine = $cmdLine
            CurrentDirectory = $ProjectRoot
            ProcessStartupInformation = $startup
        } -ErrorAction Stop
        if ($res.ReturnValue -eq 0 -and $res.ProcessId) {
            $launchedPid = [int]$res.ProcessId
        }
    } catch {
        $launchedPid = $null
    }
    if (-not $launchedPid) {
        $argsList = @("`"$SupervisorScript`"", "--config", "`"$ConfigPath`"")
        $proc = Start-Process -FilePath $pythonW -ArgumentList $argsList -WorkingDirectory $ProjectRoot -WindowStyle Hidden -PassThru
        $launchedPid = $proc.Id
    }
    Write-Host "[AgentChat] Launched headless supervisor (PID $launchedPid) via $([System.IO.Path]::GetFileName($pythonW))." -ForegroundColor Cyan

    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    $healthy = $false
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        $h = Test-Health
        if ($h.ok) {
            $healthy = $true
            break
        }
    }
    if ($healthy) {
        Write-Host "[AgentChat] Health check OK: $HealthUrl" -ForegroundColor Green
    } else {
        Write-Host "[AgentChat] Supervisor started, waiting for server health ($HealthUrl). Check logs if bind IP is not up yet." -ForegroundColor Yellow
    }
    Invoke-Status
}

function Invoke-Stop {
    $sup = Get-SupervisorProcess
    $state = Get-SupervisorState
    if (-not $sup) {
        Write-Host "[AgentChat] Supervisor is not running." -ForegroundColor DarkGray
        if (Test-Path -LiteralPath $StopFlag) {
            Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
        }
        return
    }

    New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
    Set-Content -LiteralPath $StopFlag -Value (Get-Date -Format "o") -Encoding UTF8
    Write-Host "[AgentChat] Signaling graceful stop to supervisor (PID $($sup.ProcessId))..." -ForegroundColor Cyan

    $deadline = (Get-Date).AddSeconds(12)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 300
        if (-not (Get-LiveProcessByPid -TargetPid ([int]$sup.ProcessId))) {
            break
        }
    }

    if (Get-LiveProcessByPid -TargetPid ([int]$sup.ProcessId) -MustContain "supervisor.py") {
        Write-Host "[AgentChat] Supervisor did not exit in time; force-terminating tracked PIDs..." -ForegroundColor Yellow
        if ($state -and $state.workers) {
            foreach ($w in $state.workers) {
                if ($w.pid) {
                    $wp = Get-LiveProcessByPid -TargetPid ([int]$w.pid) -MustContain "agent-chat"
                    if (-not $wp) {
                        $wp = Get-LiveProcessByPid -TargetPid ([int]$w.pid) -MustContain "adapters.agy_bridge"
                    }
                    if (-not $wp) {
                        $wp = Get-LiveProcessByPid -TargetPid ([int]$w.pid) -MustContain "-m server"
                    }
                    if ($wp) {
                        Stop-Process -Id ([int]$w.pid) -Force -ErrorAction SilentlyContinue
                    }
                }
            }
        }
        Stop-Process -Id ([int]$sup.ProcessId) -Force -ErrorAction SilentlyContinue
    }

    if (Test-Path -LiteralPath $StopFlag) {
        Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[AgentChat] Stopped." -ForegroundColor Green
}

function Invoke-Status {
    $sup = Get-SupervisorProcess
    $state = Get-SupervisorState
    $health = Test-Health
    $ts = Get-TailscaleStatus

    Write-Host "=== AgentChat Status ===" -ForegroundColor Cyan
    Write-Host ("Config     : {0} (bind {1}:{2})" -f $ConfigPath, $HostAddr, $Port)
    if ($ts.installed) {
        $tsIpText = if ($ts.ip) { $ts.ip } else { "installed, not logged in / offline" }
        Write-Host ("Tailscale  : {0}" -f $tsIpText)
    } else {
        Write-Host "Tailscale  : not installed" -ForegroundColor Yellow
    }

    if ($sup) {
        Write-Host ("Supervisor : RUNNING (PID {0})" -f $sup.ProcessId) -ForegroundColor Green
    } else {
        Write-Host "Supervisor : STOPPED" -ForegroundColor DarkGray
    }

    if ($health.ok) {
        Write-Host ("Health API : OK ({0}, uptime={1}s, stt={2})" -f $HealthUrl, $health.data.uptime_seconds, $health.data.stt_enabled) -ForegroundColor Green
    } else {
        Write-Host ("Health API : FAIL ({0} - {1})" -f $HealthUrl, $health.error) -ForegroundColor Red
    }

    if ($state -and $state.workers) {
        $stateNote = if ($sup) { "state updated: $($state.updated_at)" } else { "STALE snapshot from $($state.updated_at) - supervisor stopped" }
        Write-Host "--- Workers ($stateNote) ---"
        foreach ($w in $state.workers) {
            $isActuallyRunning = ($null -ne $sup) -and [bool]$w.running
            $statusLabel = if ($isActuallyRunning) { "RUN" } else { "STOP" }
            $color = if ($isActuallyRunning) { "Green" } else { "Yellow" }
            $pidText = if ($isActuallyRunning -and $w.pid) { $w.pid } else { "-" }
            $line = "  [{0}] {1,-22} pid={2,-7} restarts={3} uptime={4}s" -f $statusLabel, $w.name, $pidText, $w.restart_count, $w.uptime_seconds
            if ($w.last_error) { $line += " | last_error: $($w.last_error)" }
            Write-Host $line -ForegroundColor $color
        }
    }

    if (Test-Path -LiteralPath $LogsDir) {
        $logs = Get-ChildItem -LiteralPath $LogsDir -Filter "*.log*" -File | Sort-Object Name
        if ($logs) {
            Write-Host "--- Logs ($LogsDir) ---"
            foreach ($f in $logs) {
                $kb = [math]::Round($f.Length / 1KB, 1)
                Write-Host ("  {0,-28} {1,8} KB  {2}" -f $f.Name, $kb, $f.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss"))
            }
        }
    }
}

function Invoke-Logs {
    $fileName = if ($LogName -like "*.log") { $LogName } else { "$LogName.log" }
    $target = Join-Path $LogsDir $fileName
    if (-not (Test-Path -LiteralPath $target)) {
        Write-Host "[AgentChat] Log file not found: $target" -ForegroundColor Yellow
        return
    }
    Get-Content -LiteralPath $target -Tail $Tail -Encoding UTF8
}

function Invoke-RotateLogs {
    $sup = Get-SupervisorProcess
    if ($sup) {
        New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
        Set-Content -LiteralPath $RotateFlag -Value (Get-Date -Format "o") -Encoding UTF8
        Write-Host "[AgentChat] Requested live log rotation via supervisor (PID $($sup.ProcessId))." -ForegroundColor Cyan
        Start-Sleep -Milliseconds 900
        if (Test-Path -LiteralPath $RotateFlag) {
            Write-Host "[AgentChat] Rotate flag still pending; supervisor will apply on next tick." -ForegroundColor Yellow
        } else {
            Write-Host "[AgentChat] Live log rotation completed." -ForegroundColor Green
        }
        return
    }

    if (-not (Test-Path -LiteralPath $LogsDir)) {
        Write-Host "[AgentChat] No log directory yet." -ForegroundColor DarkGray
        return
    }
    $backupCount = 5
    foreach ($f in (Get-ChildItem -LiteralPath $LogsDir -Filter "*.log" -File)) {
        if ($f.Length -eq 0) { continue }
        for ($i = $backupCount - 1; $i -ge 1; $i--) {
            $src = "$($f.FullName).$i"
            $dst = "$($f.FullName).$($i + 1)"
            if (Test-Path -LiteralPath $src) {
                Move-Item -LiteralPath $src -Destination $dst -Force
            }
        }
        Move-Item -LiteralPath $f.FullName -Destination "$($f.FullName).1" -Force
        Write-Host "[AgentChat] Rotated $($f.Name) -> $($f.Name).1" -ForegroundColor Green
    }
}

switch ($Action) {
    "start"       { Invoke-Start }
    "stop"        { Invoke-Stop }
    "restart"     { Invoke-Stop; Invoke-Start }
    "status"      { Invoke-Status }
    "logs"        { Invoke-Logs }
    "rotate-logs" { Invoke-RotateLogs }
}
