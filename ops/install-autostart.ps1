# Registers two Windows Scheduled Tasks:
#   1. AdsBot        - start the bot at system boot, with auto-restart (run-bot.ps1).
#   2. AdsBotBackup  - daily SQLite backup (backup_db.py) at 04:00.
#
# Run ONCE from an ADMIN PowerShell:
#   powershell -ExecutionPolicy Bypass -File ops\install-autostart.ps1
#
# Remove the tasks:
#   Unregister-ScheduledTask -TaskName AdsBot,AdsBotBackup -Confirm:$false
#
# NOTE: keep this file ASCII-only - Windows PowerShell 5.1 reads .ps1 without a
# BOM as the system ANSI codepage, and non-ASCII would corrupt parsing.

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runBot = Join-Path $root 'ops\run-bot.ps1'

$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

# --- Task 1: bot at boot (run-bot.ps1 restarts bot.py on crash) ---
$action1 = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runBot`""
$trigger1 = New-ScheduledTaskTrigger -AtStartup
# If the process dies outside our loop, the scheduler restarts the task too.
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -RunLevel Highest

Register-ScheduledTask -TaskName 'AdsBot' -Action $action1 -Trigger $trigger1 `
    -Settings $settings -Principal $principal -Force | Out-Null
Write-Host 'OK: task AdsBot (start bot at system boot) registered.'

# --- Task 2: daily DB backup at 04:00 ---
$action2 = New-ScheduledTaskAction -Execute $py -Argument 'backup_db.py --keep 30' `
    -WorkingDirectory $root
$trigger2 = New-ScheduledTaskTrigger -Daily -At 4am
Register-ScheduledTask -TaskName 'AdsBotBackup' -Action $action2 -Trigger $trigger2 `
    -Settings $settings -Principal $principal -Force | Out-Null
Write-Host 'OK: task AdsBotBackup (daily DB backup at 04:00) registered.'

Write-Host ''
Write-Host 'Done. Start the bot now without waiting for reboot:'
Write-Host '  Start-ScheduledTask -TaskName AdsBot'
