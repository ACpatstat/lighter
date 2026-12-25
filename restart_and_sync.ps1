$ErrorActionPreference = 'Continue'
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

Write-Host "Stopping old Lighter and OpenRGB processes..."
Get-Process -Name OpenRGB -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -match 'app\.main' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 800

# v2.3: trim OpenRGB session logs - keep only the newest 3 (OpenRGB is stopped here, so none are locked)
function Remove-OldOpenRgbLogs {
    param([string]$LogDir = (Join-Path $env:APPDATA "OpenRGB\logs"), [int]$Keep = 3)
    if (-not (Test-Path -LiteralPath $LogDir)) { return }
    $logs = @(Get-ChildItem -LiteralPath $LogDir -Filter "*.log" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending)
    $deleted = 0; $skipped = 0
    if ($logs.Count -gt $Keep) {
        foreach ($f in ($logs | Select-Object -Skip $Keep)) {
            try { Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop; $deleted++ }
            catch { $skipped++ }  # locked by a running OpenRGB: skip silently
        }
    }
    Write-Host ("OpenRGB log prune: found " + $logs.Count + ", deleted " + $deleted + ", skipped(locked) " + $skipped + ", keeping latest " + $Keep)
}
try { Remove-OldOpenRgbLogs } catch { Write-Host "OpenRGB log prune skipped: $_" }

$OpenRgb = Join-Path $AppDir "vendor\OpenRGB\OpenRGB.exe"
if (Test-Path $OpenRgb) {
    Write-Host "Starting OpenRGB minimized in server mode..."
    Start-Process -FilePath $OpenRgb -ArgumentList "--server --startminimized --noautoconnect --loglevel 1" -WorkingDirectory (Split-Path $OpenRgb)
}

Write-Host "Waiting for OpenRGB to finish scanning all RGB devices..."
Start-Sleep -Seconds 8

$VenvPy = Join-Path $AppDir ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $VenvPy)) { $VenvPy = Join-Path $AppDir ".venv\Scripts\python.exe" }
Write-Host "Starting Lighter backend..."
Start-Process -FilePath $VenvPy -ArgumentList "-m app.main" -WorkingDirectory $AppDir

$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:8742/api/health" -TimeoutSec 2
        if ($h.ok) { $ready = $true; break }
    } catch {}
    Start-Sleep -Milliseconds 500
}

if (-not $ready) {
    Write-Host "ERROR: Lighter backend did not respond on http://127.0.0.1:8742/api/health"
    exit 1
}

# Wait briefly for device scan to stabilize
Start-Sleep -Seconds 3
$devs = Invoke-RestMethod -Uri "http://127.0.0.1:8742/api/devices" -TimeoutSec 10
Write-Host ("Connected: " + $devs.openrgb.connected + " | Device count: " + $devs.openrgb.device_count)
foreach ($d in $devs.devices) {
    Write-Host ("  - [" + $d.id + "] " + $d.name + " (" + $d.type + ", mode=" + $d.active_mode + ")")
}

$body = @{ mode = "theme"; theme_id = "christmas_eve"; use_custom_colors = $false; style = "wave"; brightness = 100; speed = 0.45 } | ConvertTo-Json
$res = Invoke-RestMethod -Uri "http://127.0.0.1:8742/api/mode" -Method Post -ContentType "application/json" -Body $body -TimeoutSec 10
Write-Host ("Applied mode: " + $res.mode + " / " + $res.theme_id + " | style: " + $res.style + " | brightness: " + $res.brightness + " | speed: " + $res.speed + " | error: " + $res.openrgb.last_error)

# Global hotkeys status
try {
    $hk = Invoke-RestMethod -Uri "http://127.0.0.1:8742/api/hotkeys" -TimeoutSec 10
    Write-Host ("Global hotkeys: supported=" + $hk.supported + " running=" + $hk.running + " registered=" + $hk.registered_count + "/" + $hk.total + " all_registered=" + $hk.all_registered)
    foreach ($k in $hk.hotkeys) {
        $st = if ($k.registered) { "REGISTERED" } else { "FAILED: " + $k.error }
        Write-Host ("  - " + $k.combo + " -> " + $k.label + " [" + $st + "]")
    }
    Write-Host "HOTKEYS_JSON:"
    $hk | ConvertTo-Json -Depth 5
} catch {
    Write-Host "Global hotkeys status unavailable: $_"
}

# Register in Master Local AI Apps Hub if present
$RegScript = "C:\Users\donta\AI-Apps\register-app.ps1"
if (Test-Path $RegScript) {
    try {
        & $RegScript -Id "openrgb-lighting" -Name "Lighter (OpenRGB Studio)" -Type "url" -Root $AppDir -Url "http://127.0.0.1:8742/" -Status "ready" 2>$null
        Write-Host "Updated Master Local AI Apps Hub entry."
    } catch {
        Write-Host "Hub registration skipped: $_"
    }
}

Write-Host "Lighter sync complete!"
