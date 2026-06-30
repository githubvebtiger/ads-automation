# Registers the AdsWebApp scheduled task: runs the Mini App backend (uvicorn)
# at system boot, bound to localhost (Cloudflare Tunnel publishes it over HTTPS).
# Direct process, so Stop-ScheduledTask kills it cleanly (no orphan).
#
# Run ONCE from an ADMIN PowerShell:
#   powershell -ExecutionPolicy Bypass -File ops\install-webapp.ps1
#
# Remove:
#   Unregister-ScheduledTask -TaskName AdsWebApp -Confirm:$false
#
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 / no BOM).

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

$port = if ($env:VK_WEBAPP_PORT) { $env:VK_WEBAPP_PORT } else { '8080' }

$action = New-ScheduledTaskAction -Execute $py `
    -Argument "-m uvicorn webapp:app --host 127.0.0.1 --port $port" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -RunLevel Highest

Register-ScheduledTask -TaskName 'AdsWebApp' -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

Write-Host "OK: task AdsWebApp (uvicorn on 127.0.0.1:$port) registered."
Write-Host 'Start now: Start-ScheduledTask -TaskName AdsWebApp'
