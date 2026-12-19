# Supervisor: keeps the server and the ngrok tunnel running, restarting either one if it stops
# (crash, Wi-Fi drop that kills ngrok, etc.). start.ps1 launches this hidden; stop.ps1 ends it.
# Works in Windows PowerShell 5.1 and PowerShell 7.

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$dataDir = (& $python -m localmcp config-get home).Trim()
$port = (& $python -m localmcp config-get port).Trim()
$publicHost = (& $python -m localmcp config-get public_host).Trim()
$logFile = Join-Path $dataDir 'supervisor.log'

function Write-Log([string]$message) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message
    Add-Content -Path $logFile -Value $line -Encoding UTF8
}

function Start-Server {
    Write-Log 'starting server'
    Start-Process -FilePath $python -ArgumentList '-m', 'localmcp', 'serve' -WorkingDirectory $root `
        -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $dataDir 'server.out.log') `
        -RedirectStandardError (Join-Path $dataDir 'server.err.log') |
        ForEach-Object { $null = $_.Handle; $_ }  # keep a handle so ExitCode is known later
}

function Start-Tunnel {
    Write-Log "starting ngrok for https://$publicHost"
    $ngrokArgs = @('http', "127.0.0.1:$port", "--url=https://$publicHost", '--inspect=false',
        '--log', (Join-Path $dataDir 'ngrok.log'), '--log-format', 'logfmt')
    Start-Process -FilePath 'ngrok' -ArgumentList $ngrokArgs -WindowStyle Hidden -PassThru |
        ForEach-Object { $null = $_.Handle; $_ }
}

Set-Content -Path (Join-Path $dataDir 'supervisor.pid') -Value $PID -Encoding ASCII
Write-Log "supervisor $PID up (port $port, host $publicHost)"

$server = $null
$tunnel = $null
$serverRestarts = @()
$tunnelRestarts = @()

while ($true) {
    $now = Get-Date
    if (-not $server -or $server.HasExited) {
        if ($server) { Write-Log "server stopped (exit $($server.ExitCode))" }
        # Back off if it keeps crashing: at most 5 restarts in 5 minutes.
        $serverRestarts = @($serverRestarts | Where-Object { $_ -gt $now.AddMinutes(-5) })
        if ($serverRestarts.Count -ge 5) { Write-Log 'server keeps stopping; waiting 60s'; Start-Sleep 60; continue }
        $serverRestarts += $now
        $server = Start-Server
    }
    if (-not $tunnel -or $tunnel.HasExited) {
        if ($tunnel) { Write-Log "ngrok stopped (exit $($tunnel.ExitCode))" }
        $tunnelRestarts = @($tunnelRestarts | Where-Object { $_ -gt $now.AddMinutes(-5) })
        if ($tunnelRestarts.Count -ge 5) { Write-Log 'ngrok keeps stopping (network down? see ngrok.log); waiting 60s'; Start-Sleep 60; continue }
        $tunnelRestarts += $now
        $tunnel = Start-Tunnel
    }
    Set-Content -Path (Join-Path $dataDir 'children.pid') -Value @($server.Id, $tunnel.Id) -Encoding ASCII
    Start-Sleep -Seconds 5
}
