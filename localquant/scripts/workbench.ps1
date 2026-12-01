<#
.SYNOPSIS
   研究工作台（web/server.py）的启停与状态检查。

.DESCRIPTION
    存在的理由：8777 端口曾被多个残留 `web.server` 进程反复抢占，
    导致服务实际运行的是改动前的代码——代码对、界面错、还不报错。

    约定：
      * 启动时把「启动器 PID + 实际监听 PID」写入 web/.server.pid
        （Windows 上 venv 的 python.exe 会再拉起基座解释器，监听的是子进程）；
      * stop 只终止 pidfile 里记录、且命令行匹配的进程，绝不误杀他人；
      * start 发现端口被占时**不抢占**，只报告占用者与代码版本。

.EXAMPLE
    pwsh scripts/workbench.ps1 status
    pwsh scripts/workbench.ps1 start
    pwsh scripts/workbench.ps1 stop
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('status', 'start', 'stop')]
    [string]$Action = 'status',

    [int]$Port = 8777
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$pidFile = Join-Path $root 'web\.server.pid'

function Get-Listener {
    param([int]$Port)
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
        [pscustomobject]@{
            Pid         = $c.OwningProcess
            Created     = $proc.CreationDate
            CommandLine = $proc.CommandLine
        }
    }
}

function Test-Http {
    param([int]$Port)
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:$Port/api/events?size=1" -TimeoutSec 5 -UseBasicParsing
        $fields = ($r.Content | ConvertFrom-Json).items[0].PSObject.Properties.Name
        [pscustomobject]@{ Ok = $true; Status = $r.StatusCode; Fields = $fields }
    } catch {
        [pscustomobject]@{ Ok = $false; Status = $null; Fields = @() }
    }
}

function Test-CurrentCode {
    param($Http)
    if (-not $Http.Ok) { return $false }
    return ($Http.Fields -contains 'has_outcome')
}

switch ($Action) {
    'status' {
        $listeners = @(Get-Listener -Port $Port)
        if ($listeners.Count -eq 0) {
            Write-Output "端口 $Port：无监听。用 start 启动。"
            break
        }
        foreach ($l in $listeners) {
            Write-Output "端口 $Port 被 PID $($l.Pid) 占用（启动于 $($l.Created)）"
            Write-Output "  命令行: $($l.CommandLine)"
        }
        $http = Test-Http -Port $Port
        if ($http.Ok) {
            Write-Output "接口: HTTP $($http.Status)，字段 $($http.Fields.Count) 个"
            $state = if (Test-CurrentCode $http) { '当前（含 has_outcome）' } else { '**过期**（缺 has_outcome），需要重启' }
            Write-Output "代码版本: $state"
        } else {
            Write-Output "接口: 无响应（进程在监听但不服务）"
        }
    }

    'start' {
        if (-not (Test-Path $python)) { throw "找不到解释器: $python" }
        $listeners = @(Get-Listener -Port $Port)
        if ($listeners.Count -gt 0) {
            Write-Output "端口 $Port 已被占用，未启动（不抢占别人）。占用者："
            $listeners | ForEach-Object { Write-Output "  PID $($_.Pid) $($_.CommandLine)" }
            $http = Test-Http -Port $Port
            if (Test-CurrentCode $http) {
                Write-Output "现有服务已是当前代码，可直接使用。"
            } else {
                Write-Output "现有服务可能过期：确认后再决定是否 stop 后重启。"
            }
            break
        }

        # 必须重定向 stdout/stderr：否则子进程继承调用方的输出管道，
        # 调用方会一直等这个句柄关闭，表现为"启动命令卡死"。
        $logFile = Join-Path $root 'web\server.log'
        $errFile = Join-Path $root 'web\server.err.log'
        $proc = Start-Process -FilePath $python `
            -ArgumentList @('-u', '-m', 'web.server', '--port', "$Port") `
            -WorkingDirectory $root -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $logFile -RedirectStandardError $errFile
        Start-Sleep -Seconds 2

        # 记录启动器与实际监听者：venv 的 python.exe 会再拉起基座解释器。
        $pids = @($proc.Id)
        $pids += @(Get-Listener -Port $Port | ForEach-Object { $_.Pid })
        $pids = $pids | Select-Object -Unique
        Set-Content -Path $pidFile -Value ($pids -join "`n") -Encoding ascii

        $http = Test-Http -Port $Port
        if ($http.Ok) {
            Write-Output "已启动：PID $($pids -join ', ')，http://127.0.0.1:$Port（HTTP $($http.Status)）"
        } else {
            Write-Output "已尝试启动 PID $($pids -join ', ')，但接口无响应；检查端口占用。"
        }
    }

    'stop' {
        if (-not (Test-Path $pidFile)) {
            Write-Output "没有 $pidFile，无法确认归属，不终止任何进程。"
            $listeners = @(Get-Listener -Port $Port)
            if ($listeners.Count -gt 0) {
                Write-Output "当前占用者（请人工确认后再处理）："
                $listeners | ForEach-Object { Write-Output "  PID $($_.Pid) $($_.CommandLine)" }
            }
            break
        }

        $pids = (Get-Content -Path $pidFile) |
            Where-Object { $_ -match '^\d+$' } |
            ForEach-Object { [int]$_ }
        if (-not $pids) {
            Write-Output "pidfile 内容无效，已清理；请用 status 人工确认。"
            Remove-Item $pidFile -Force
            break
        }

        $stopped = @()
        foreach ($serverPid in $pids) {
            $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$serverPid" -ErrorAction SilentlyContinue
            if (-not $proc) { continue }
            if ($proc.CommandLine -notmatch 'web\.(server|server\.py)') {
                Write-Output "PID $serverPid 的命令行不是工作台服务，跳过：$($proc.CommandLine)"
                continue
            }
            Stop-Process -Id $serverPid -Force -ErrorAction SilentlyContinue
            $stopped += $serverPid
        }
        Remove-Item $pidFile -Force
        if ($stopped) {
            Write-Output "已停止 PID $($stopped -join ', ')。"
        } else {
            Write-Output "没有可停止的进程（可能已退出）。"
        }
    }
}
