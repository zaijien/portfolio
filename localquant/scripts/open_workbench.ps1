param([switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$url = 'http://127.0.0.1:8777/strategy'

function Test-Workbench {
    try {
        $request = [System.Net.HttpWebRequest]::Create($url)
        $request.Proxy = $null
        $request.Timeout = 1000
        $response = $request.GetResponse()
        try {
            $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
            try { return ($reader.ReadToEnd() -match '<title>[^<]*LocalQuant</title>') }
            finally { $reader.Dispose() }
        }
        finally { $response.Dispose() }
    }
    catch [System.Net.WebException] { return $false }
}

try {
    if (-not (Test-Workbench)) {
        $venv = Join-Path $root '.venv'
        $config = Get-Content -LiteralPath (Join-Path $venv 'pyvenv.cfg')
        $homeLine = $config | Where-Object { $_ -match '^home\s*=' } | Select-Object -First 1
        if (-not $homeLine) { throw 'Python environment configuration is missing.' }
        $python = Join-Path (($homeLine -split '=', 2)[1].Trim()) 'python.exe'
        $site = Join-Path $venv 'Lib\site-packages'
        if (-not (Test-Path -LiteralPath $python) -or -not (Test-Path -LiteralPath $site)) {
            throw 'LocalQuant Python environment could not be found.'
        }
        $oldPath = $env:PYTHONPATH
        try {
            $env:PYTHONPATH = $site
            $server = Start-Process -FilePath $python -ArgumentList @(
                '-X', 'utf8', '-u', '-m', 'web.server', '--host', '127.0.0.1', '--port', '8777'
            ) -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput (Join-Path $root 'web\server.log') `
                -RedirectStandardError (Join-Path $root 'web\server.err.log')
        }
        finally { $env:PYTHONPATH = $oldPath }

        $ready = $false
        for ($attempt = 0; $attempt -lt 15; $attempt++) {
            if (Test-Workbench) { $ready = $true; break }
            if ($server.HasExited) { break }
            Start-Sleep -Milliseconds 250
        }
        if (-not $ready) { throw 'Workbench did not start. See web\server.err.log in the project folder.' }
        if (-not $server.HasExited) {
            Set-Content -LiteralPath (Join-Path $root 'web\.server.pid') -Value $server.Id -Encoding ascii
        }
    }
    if (-not $NoBrowser) { Start-Process -FilePath $url }
    Write-Output $url
}
catch {
    if (-not $NoBrowser) {
        $popup = New-Object -ComObject WScript.Shell
        [void]$popup.Popup($_.Exception.Message, 0, 'LocalQuant', 16)
    }
    throw
}
