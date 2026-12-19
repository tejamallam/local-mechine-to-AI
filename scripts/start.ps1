# Start localmcp: checks everything, starts the supervisor (server + ngrok) hidden, waits until the
# public address answers, then prints the address to paste into ChatGPT.
#
#   scripts\start.cmd                                  first time: add -Domain your-name.ngrok-free.app
#   scripts\start.cmd -Domain your-name.ngrok-free.app
#   scripts\start.cmd -Quiet                           used by autostart; prints less

param(
    [string]$Domain = '',
    [switch]$Quiet
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Stop-WithError([string]$message) {
    Write-Host "ERROR: $message" -ForegroundColor Red
    exit 1
}
function Say([string]$message) { if (-not $Quiet) { Write-Host $message } }

function Test-Health([string]$url) {
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5 -Headers @{ 'ngrok-skip-browser-warning' = '1' }
        return ($r.StatusCode -eq 200 -and $r.Content -match '"ok"')
    } catch { return $false }
}

# 1. Not as admin: the agent is meant to have your normal rights only.
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if ($identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Stop-WithError 'This window is running as administrator. Open a normal PowerShell window and run it again.'
}

# 2. Python environment.
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Stop-WithError 'uv is not installed. Install it: winget install astral-sh.uv' }
Say 'Checking the Python environment...'
uv sync --quiet
if ($LASTEXITCODE -ne 0) { Stop-WithError 'uv sync failed (see above).' }
$python = Join-Path $root '.venv\Scripts\python.exe'

# 3. Config and secret.
& $python -m localmcp init | Out-Null
if ($Domain) { & $python -m localmcp set-public-host $Domain; if ($LASTEXITCODE -ne 0) { exit 1 } }
$publicHost = (& $python -m localmcp config-get public_host).Trim()
$port = (& $python -m localmcp config-get port).Trim()
$dataDir = (& $python -m localmcp config-get home).Trim()

# 4. ngrok.
if (-not (Get-Command ngrok -ErrorAction SilentlyContinue)) { Stop-WithError 'ngrok is not installed. Install it: winget install ngrok.ngrok' }
ngrok config check *> $null
if ($LASTEXITCODE -ne 0) { Stop-WithError 'ngrok is not set up. Run: ngrok config add-authtoken <your token from dashboard.ngrok.com>' }

if (-not $publicHost) {
    # Free ngrok accounts get one fixed address, used automatically when no --url is given.
    # Start ngrok once, read that address from its log, stop it, and save the address.
    Say 'No ngrok address saved yet; asking ngrok for your fixed address...'
    $probeLog = Join-Path $dataDir ("ngrok-probe-{0}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
    $probe = Start-Process -FilePath 'ngrok' -WindowStyle Hidden -PassThru -ArgumentList @(
        'http', "127.0.0.1:$port", '--inspect=false', '--log', $probeLog, '--log-format', 'logfmt')
    $deadline = (Get-Date).AddSeconds(25)
    $found = $null
    while (-not $found -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $probeLog) {
            $m = Select-String -Path $probeLog -Pattern 'url=https://([A-Za-z0-9.-]+)' | Select-Object -First 1
            if ($m) { $found = $m.Matches[0].Groups[1].Value }
        }
    }
    taskkill /T /F /PID $probe.Id *> $null
    if (-not $found) {
        Stop-WithError ("Couldn't get an address from ngrok (see $probeLog). Find yours at " +
            'https://dashboard.ngrok.com/domains and run: scripts\start.cmd -Domain your-name.ngrok-free.app')
    }
    & $python -m localmcp set-public-host $found | Out-Null
    $publicHost = $found
    Say "Your fixed address: $publicHost"
    Start-Sleep -Seconds 2  # let ngrok's cloud release the address before the real tunnel claims it
}

# 5. Already running?
if (Test-Health "http://127.0.0.1:$port/healthz") {
    Say 'localmcp is already running.'
} else {
    Say 'Starting the server and the ngrok tunnel...'
    $runner = Join-Path $PSScriptRoot 'run.ps1'
    Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden -ArgumentList @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', "`"$runner`"") | Out-Null

    $deadline = (Get-Date).AddSeconds(45)
    while (-not (Test-Health "http://127.0.0.1:$port/healthz")) {
        if ((Get-Date) -gt $deadline) {
            Stop-WithError "The server did not start. See $dataDir\server.err.log and $dataDir\supervisor.log"
        }
        Start-Sleep -Milliseconds 500
    }
}

# 6. Check the public side, through ngrok, end to end.
Say "Checking https://$publicHost ..."
$deadline = (Get-Date).AddSeconds(45)
while (-not (Test-Health "https://$publicHost/healthz")) {
    if ((Get-Date) -gt $deadline) {
        Write-Host ("WARNING: the server runs, but https://$publicHost doesn't answer yet. Check $dataDir\ngrok.log " +
            '(wrong domain, no internet, or the domain is already in use by another ngrok session).') -ForegroundColor Yellow
        break
    }
    Start-Sleep -Seconds 1
}

$url = (& $python -m localmcp url).Trim()
if ($Quiet) { exit 0 }
Write-Host ''
Write-Host 'localmcp is running.' -ForegroundColor Green
Write-Host 'Paste this address into ChatGPT (Settings > Apps > Create, authentication: No authentication):'
Write-Host ''
Write-Host "  $url" -ForegroundColor Cyan
Write-Host ''
Write-Host 'Keep it private: anyone with this address can run commands on this laptop.'
Write-Host 'Stop everything any time with: scripts\stop.cmd'
