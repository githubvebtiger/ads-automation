# Обновление проекта на VPS: подтянуть код из git, обновить зависимости, прогнать тесты.
# accounts.json не трогается — он в .gitignore и живёт только локально на сервере.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "→ git pull..." -ForegroundColor Cyan
git pull

Write-Host "→ Обновляю зависимости..." -ForegroundColor Cyan
python -m pip install -r requirements-dev.txt

Write-Host "→ Прогоняю тесты..." -ForegroundColor Cyan
python -m pytest -q

Write-Host "✅ Готово. accounts.json не изменялся." -ForegroundColor Green
