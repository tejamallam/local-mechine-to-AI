# Kill switch: stops the supervisor, the server, ngrok and any background jobs, right away.
# Safe to run any time, even if nothing is running.

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$dataDir = if (Test-Path $python) { (& $python -m localmcp config-get home 2>$null) } else { $null }
if (-not $dataDir) { $dataDir = Join-Path $env:LOCALAPPDATA 'localmcp' }
$dataDir = "$dataDir".Trim()

$pids = @()
foreach ($file in 'supervisor.pid', 'children.pid') {
    $path = Join-Path $dataDir $file
    if (Test-Path $path) { $pids += Get-Content $path | Where-Object { $_ -match '^\d+$' } }
}
# Also catch copies left behind by a crashed supervisor or server, matched by command line. Every command
# and job the agent starts carries the same encoded wrapper, so leftover jobs are found by it too.
$port = if (Test-Path $python) { (& $python -m localmcp config-get port 2>$null) } else { '8765' }
$marker = if (Test-Path $python) {
    (& $python -c "from localmcp.shell import LOADER, encode_command; print(encode_command(LOADER)[:80])" 2>$null)
} else { $null }
$pids += Get-CimInstance Win32_Process | Where-Object {
    ($_.CommandLine -match '-m localmcp serve') -or
    ($_.CommandLine -match 'scripts\\run\.ps1') -or
    ($_.Name -like 'ngrok*' -and $_.CommandLine -match "127\.0\.0\.1:$port") -or
    ($marker -and $_.CommandLine -and $_.CommandLine.Contains("$marker".Trim()))
} | ForEach-Object { $_.ProcessId }

$stopped = 0
foreach ($id in ($pids | Sort-Object -Unique)) {
    if ($id -eq $PID) { continue }
    if (Get-Process -Id $id -ErrorAction SilentlyContinue) {
        taskkill /T /F /PID $id *> $null
        $stopped++
    }
}
Write-Host "localmcp stopped ($stopped process tree(s) ended). Nothing can reach the laptop through it now."
