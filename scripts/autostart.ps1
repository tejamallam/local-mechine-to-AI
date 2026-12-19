# Start localmcp automatically when you sign in to Windows (a shortcut in your own Startup folder;
# no admin rights, no system settings).
#
#   scripts\autostart.cmd -On
#   scripts\autostart.cmd -Off

param([switch]$On, [switch]$Off)

$ErrorActionPreference = 'Stop'
$startup = [Environment]::GetFolderPath('Startup')
$link = Join-Path $startup 'localmcp.lnk'
$target = Join-Path $PSScriptRoot 'start.cmd'

if ($On -eq $Off) {
    $state = if (Test-Path $link) { 'on' } else { 'off' }
    Write-Host "Autostart is $state. Use -On or -Off."
    exit 0
}
if ($On) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($link)
    $shortcut.TargetPath = $target
    $shortcut.Arguments = '-Quiet'
    $shortcut.WorkingDirectory = Split-Path -Parent $PSScriptRoot
    $shortcut.WindowStyle = 7  # minimized
    $shortcut.Save()
    Write-Host "Autostart on: localmcp starts when you sign in ($link)."
} else {
    if (Test-Path $link) { Remove-Item -LiteralPath $link }
    Write-Host 'Autostart off.'
}
