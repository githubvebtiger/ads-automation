# Runs the bot with auto-restart on crash.
# Used by the scheduled task (install-autostart.ps1) as a lightweight "service".
# Restart events are logged to logs\supervisor.log.
# NOTE: keep this file ASCII-only - Windows PowerShell 5.1 reads .ps1 without a
# BOM as the system ANSI codepage, and non-ASCII would corrupt parsing.

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot          # project root (ops\ -> ..)
Set-Location $root

$log = Join-Path $root 'logs\supervisor.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null

function Write-Log($msg) {
    $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $log -Value "$ts $msg" -Encoding utf8
}

# Tuning kept here so it ships with the code and survives a task reinstall.
# An environment variable set on the machine still wins - we only fill the blanks.
# Two logins at a time: the profiles are independent (own account, proxy and
# fingerprint), so VK has no shared limit between them; the real cost is one more
# Chrome. Raise only after checking login times in logs\bot.log.
if (-not $env:VK_LOGIN_CONCURRENCY) { $env:VK_LOGIN_CONCURRENCY = '2' }

# Prefer venv python if present, else system python.
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

Write-Log "supervisor: start ($py), login concurrency $env:VK_LOGIN_CONCURRENCY"
while ($true) {
    Write-Log 'starting bot.py'
    & $py bot.py
    $code = $LASTEXITCODE
    Write-Log "bot.py exited with code $code - restarting in 10s"
    Start-Sleep -Seconds 10
}
