# Cleanly restart the AdsBot AND AdsWebApp tasks (use after a git pull).
# Stops each task, kills any lingering python still running it (orphans from an
# old wrapper or a manual run) so ports/locks are free, then starts it again and
# shows the latest bot log lines.
#
# Both, not just the bot: the web panel is a separate process that imports
# bot.py and worker.py at start. Restarting only the bot left the panel on old
# code - new statuses showed up raw and were not counted as problems.
#
#   powershell -ExecutionPolicy Bypass -File ops\restart-bot.ps1
#
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 / no BOM).

$root = Split-Path -Parent $PSScriptRoot

function Restart-AdsTask($task, $pattern) {
    Write-Host "Stopping $task task..."
    try { Stop-ScheduledTask -TaskName $task -ErrorAction Stop } catch {}
    $procs = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match $pattern }
    foreach ($p in $procs) {
        Write-Host "Killing lingering python PID $($p.ProcessId) ($task)"
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch {}
    }
    Start-Sleep -Seconds 2
    Write-Host "Starting $task task..."
    Start-ScheduledTask -TaskName $task
}

Restart-AdsTask 'AdsBot' 'bot\.py'
Restart-AdsTask 'AdsWebApp' 'uvicorn\s+webapp:app'

Start-Sleep -Seconds 3
foreach ($t in 'AdsBot', 'AdsWebApp') {
    $info = Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
    if ($info) { Write-Host ("{0}: {1}" -f $t, $info.State) }
}
Write-Host '--- logs\bot.log (tail) ---'
# -Encoding utf8: the log file is UTF-8; without this PS 5.1 prints mojibake.
Get-Content (Join-Path $root 'logs\bot.log') -Tail 6 -Encoding utf8
