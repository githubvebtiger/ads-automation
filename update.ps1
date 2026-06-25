# Update project on the VPS: pull code, refresh deps, run tests.
# accounts.json is gitignored and stays local on the server (never overwritten).
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI, so non-ASCII
# text without a BOM breaks parsing.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "-> git pull..." -ForegroundColor Cyan
git pull

Write-Host "-> Installing dependencies..." -ForegroundColor Cyan
python -m pip install -r requirements-dev.txt

Write-Host "-> Running tests..." -ForegroundColor Cyan
python -m pytest -q

Write-Host "OK. accounts.json was not touched." -ForegroundColor Green
