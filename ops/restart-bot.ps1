# Cleanly restart the AdsBot task (use after a git pull).
# Stops the task, kills any lingering python running bot.py (orphans from an old
# wrapper or a manual `python bot.py`) so the single-instance port lock is free,
# then starts the task again and shows the latest log lines.
#
#   powershell -ExecutionPolicy Bypass -File ops\restart-bot.ps1
#
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 / no BOM).

$root = Split-Path -Parent $PSScriptRoot

Write-Host 'Stopping AdsBot task...'
try { Stop-ScheduledTask -TaskName AdsBot -ErrorAction Stop } catch {}

# Kill any python still running bot.py (covers orphans and manual sessions).
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match 'bot\.py' }
foreach ($p in $procs) {
    Write-Host "Killing lingering python PID $($p.ProcessId)"
    try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch {}
}
Start-Sleep -Seconds 2

Write-Host 'Starting AdsBot task...'
Start-ScheduledTask -TaskName AdsBot
Start-Sleep -Seconds 3
Write-Host '--- logs\bot.log (tail) ---'
# -Encoding utf8: the log file is UTF-8; without this PS 5.1 prints mojibake.
Get-Content (Join-Path $root 'logs\bot.log') -Tail 6 -Encoding utf8
