param(
    [ValidateSet('install', 'status')]
    [string]$Action = 'status'
)

$ErrorActionPreference = 'Stop'
$taskPrefix = 'LocalQuant-Sentiment-V2'
$root = Split-Path -Parent $PSScriptRoot
$launchScript = Join-Path $PSScriptRoot 'sentiment_forward_task.py'
$actions = @(
    @{ Name = "$taskPrefix-Collect"; Phase = 'collect'; Times = @('16:45','17:15','17:45') },
    @{ Name = "$taskPrefix-Finalize"; Phase = 'finalize'; Times = @('18:02') }
)

if ($Action -eq 'install') {
    $pythonLine = Get-Content -LiteralPath (Join-Path $root '.venv\pyvenv.cfg') |
        Where-Object { $_ -match '^executable\s*=' } | Select-Object -First 1
    if (-not $pythonLine) { throw 'Cannot locate the project base Python.' }
    $python = ($pythonLine -split '=', 2)[1].Trim()
    if (-not (Test-Path -LiteralPath $python)) { throw 'Project Python is missing.' }
    $pythonWindowless = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
    if (Test-Path -LiteralPath $pythonWindowless) { $python = $pythonWindowless }
    if ((Get-Date).ToString('zzz') -ne '+08:00') { throw 'Windows local time must match the configured Shanghai capture times.' }
    $owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
    $settingsArgs = @{
        StartWhenAvailable = $true
        MultipleInstances = 'IgnoreNew'
        AllowStartIfOnBatteries = $true
        DontStopIfGoingOnBatteries = $true
        ExecutionTimeLimit = (New-TimeSpan -Minutes 12)
    }
    $settings = New-ScheduledTaskSettingsSet @settingsArgs
    foreach ($item in $actions) {
        $taskArgs = @{ Execute = $python; Argument = ('"{0}" {1}' -f $launchScript, $item.Phase); WorkingDirectory = $root }
        $taskAction = New-ScheduledTaskAction @taskArgs
        $triggers = @($item.Times | ForEach-Object {
            $at = [datetime]::ParseExact($_, 'HH:mm', [System.Globalization.CultureInfo]::InvariantCulture)
            New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $at
        })
        $registerArgs = @{ TaskName = $item.Name; Action = $taskAction; Trigger = $triggers; Principal = $principal; Settings = $settings; Force = $true }
        Register-ScheduledTask @registerArgs | Out-Null
    }
}

foreach ($item in $actions) {
    $task = Get-ScheduledTask -TaskName $item.Name -ErrorAction SilentlyContinue
    if ($task) {
        $info = $task | Get-ScheduledTaskInfo
        [pscustomobject]@{ Name = $item.Name; State = $task.State; NextRun = $info.NextRunTime; LastResult = $info.LastTaskResult }
    } else {
        [pscustomobject]@{ Name = $item.Name; State = 'Not installed'; NextRun = $null; LastResult = $null }
    }
}
