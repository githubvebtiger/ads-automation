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

# Prefer venv python if present, else system python.
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }

Write-Log "supervisor: start ($py)"
while ($true) {
    Write-Log 'starting bot.py'
    & $py bot.py
    $code = $LASTEXITCODE
    Write-Log "bot.py exited with code $code - restarting in 10s"
    Start-Sleep -Seconds 10
}
