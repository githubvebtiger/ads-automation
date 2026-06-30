# Запуск бота с автоперезапуском при падении.
# Используется Планировщиком задач (install-autostart.ps1) как «служба».
# Логи перезапусков — в logs\supervisor.log.

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot          # корень проекта (ops\ -> ..)
Set-Location $root

$log = Join-Path $root 'logs\supervisor.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null

function Write-Log($msg) {
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $log -Value "$ts $msg" -Encoding utf8
}

# python из venv, если есть; иначе системный
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

Write-Log "supervisor: старт ($py)"
while ($true) {
    Write-Log 'запускаю bot.py'
    & $py bot.py
    $code = $LASTEXITCODE
    Write-Log "bot.py завершился с кодом $code — перезапуск через 10с"
    Start-Sleep -Seconds 10
}
