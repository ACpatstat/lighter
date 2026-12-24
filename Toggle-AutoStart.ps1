# Toggle-AutoStart.ps1 - Lighter v2.1 zero-admin "Auto-Start with Windows"
# Usage:
#   .Toggle-AutoStart.ps1            # toggle current state
#   .Toggle-AutoStart.ps1 -Enable    # turn ON
#   .Toggle-AutoStart.ps1 -Disable   # turn OFF
#   .Toggle-AutoStart.ps1 -Status    # just show current state
# Creates/removes Lighter.lnk in the current user's Startup folder (no admin needed).
[CmdletBinding()]
param(
    [switch]$Enable,
    [switch]$Disable,
    [switch]$Status
)

$ErrorActionPreference = 'Stop'
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$StartupDir = [Environment]::GetFolderPath('Startup')
$Lnk = Join-Path $StartupDir 'Lighter.lnk'
$Vbs = Join-Path $AppDir 'launch_lighter.vbs'

function Get-LighterAutoStartEnabled { return (Test-Path -LiteralPath $Lnk) }

function Enable-LighterAutoStart {
    if (-not (Test-Path -LiteralPath $Vbs)) { throw "launch_lighter.vbs not found at $Vbs" }
    if (-not (Test-Path -LiteralPath $StartupDir)) { New-Item -ItemType Directory -Path $StartupDir -Force | Out-Null }
    $ws = New-Object -ComObject WScript.Shell
    $s = $ws.CreateShortcut($Lnk)
    $s.TargetPath = Join-Path $env:WINDIR 'System32wscript.exe'
    $s.Arguments = '"' + $Vbs + '"'
    $s.WorkingDirectory = $AppDir
    $s.WindowStyle = 7
    $s.Description = 'Start Lighter with Windows'
    $s.Save()
}

function Disable-LighterAutoStart {
    if (Test-Path -LiteralPath $Lnk) { Remove-Item -LiteralPath $Lnk -Force }
}

if ($Enable -and $Disable) { throw 'Use either -Enable or -Disable, not both.' }

if (-not $Status) {
    $turnOn = if ($Enable) { $true } elseif ($Disable) { $false } else { -not (Get-LighterAutoStartEnabled) }
    if ($turnOn) { Enable-LighterAutoStart } else { Disable-LighterAutoStart }
}

$on = Get-LighterAutoStartEnabled
$label = if ($on) { 'ON' } else { 'OFF' }
Write-Host ("Lighter Auto-Start with Windows: " + $label)
Write-Host ("Startup shortcut: " + $Lnk)
[pscustomobject]@{ supported = $true; enabled = $on; path = $Lnk }
