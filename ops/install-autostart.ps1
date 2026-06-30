# Регистрирует две задачи в Планировщике Windows:
#   1. AdsBot        — запуск бота при старте системы, с автоперезапуском (run-bot.ps1).
#   2. AdsBotBackup  — ежедневный бэкап БД (backup_db.py) в 04:00.
#
# Запускать ОДИН РАЗ из PowerShell от администратора:
#   powershell -ExecutionPolicy Bypass -File ops\install-autostart.ps1
#
# Снять задачи:
#   Unregister-ScheduledTask -TaskName AdsBot,AdsBotBackup -Confirm:$false

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runBot = Join-Path $root 'ops\run-bot.ps1'

$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

# --- Задача 1: бот при старте системы (run-bot.ps1 сам перезапускает при падении) ---
$action1 = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runBot`""
$trigger1 = New-ScheduledTaskTrigger -AtStartup
# Если процесс всё же умрёт мимо нашего цикла — Планировщик перезапустит задачу.
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -RunLevel Highest

Register-ScheduledTask -TaskName 'AdsBot' -Action $action1 -Trigger $trigger1 `
    -Settings $settings -Principal $principal -Force | Out-Null
Write-Host 'OK: задача AdsBot (автозапуск бота при старте системы) зарегистрирована.'

# --- Задача 2: ежедневный бэкап БД в 04:00 ---
$action2 = New-ScheduledTaskAction -Execute $py -Argument 'backup_db.py --keep 30' `
    -WorkingDirectory $root
$trigger2 = New-ScheduledTaskTrigger -Daily -At 4am
Register-ScheduledTask -TaskName 'AdsBotBackup' -Action $action2 -Trigger $trigger2 `
    -Settings $settings -Principal $principal -Force | Out-Null
Write-Host 'OK: задача AdsBotBackup (ежедневный бэкап БД 04:00) зарегистрирована.'

Write-Host ''
Write-Host 'Готово. Запустить бота сейчас, не дожидаясь перезагрузки:'
Write-Host '  Start-ScheduledTask -TaskName AdsBot'
