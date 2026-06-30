# Registers the AdsCaddy scheduled task: runs Caddy (reverse proxy + auto HTTPS)
# at system boot, fronting the Mini App backend (uvicorn on 127.0.0.1:8080).
#
# Prereqs:
#   - Caddy installed and on PATH (winget install CaddyServer.Caddy), reopen PowerShell.
#   - ops\Caddyfile created from ops\Caddyfile.example with your hostname.
#   - DNS A record (app.elarapro.com -> VPS IP) and inbound TCP 80/443 open.
#
# Run ONCE from an ADMIN PowerShell:
#   powershell -ExecutionPolicy Bypass -File ops\install-caddy.ps1
#
# Remove:
#   Unregister-ScheduledTask -TaskName AdsCaddy -Confirm:$false
#
# You can pass the caddy.exe path explicitly:
#   powershell -ExecutionPolicy Bypass -File ops\install-caddy.ps1 C:\caddy\caddy.exe
#
# NOTE: keep this file ASCII-only (Windows PowerShell 5.1 / no BOM).

param([string]$CaddyPath)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

# Find caddy.exe: explicit arg -> PATH -> common locations. The scheduled task runs
# as SYSTEM (no user PATH), so we resolve to a full path here and bake it in.
$caddy = $CaddyPath
if (-not $caddy) { $caddy = (Get-Command caddy -ErrorAction SilentlyContinue).Source }
if (-not $caddy) {
    foreach ($c in @("C:\caddy\caddy.exe",
                     "$root\caddy.exe",
                     "$env:LOCALAPPDATA\Microsoft\WinGet\Links\caddy.exe")) {
        if (Test-Path $c) { $caddy = $c; break }
    }
}
if (-not $caddy -or -not (Test-Path $caddy)) {
    Write-Host 'Caddy not found. Either:'
    Write-Host '  A) download caddy.exe and put it at C:\caddy\caddy.exe, then run this script again; or'
    Write-Host '  B) winget install CaddyServer.Caddy  (then REOPEN PowerShell so PATH refreshes); or'
    Write-Host '  C) pass the path: ops\install-caddy.ps1 C:\path\to\caddy.exe'
    exit 1
}
Write-Host "Using caddy: $caddy"

$cfg = Join-Path $root 'ops\Caddyfile'
if (-not (Test-Path $cfg)) {
    Write-Host "No Caddyfile found at $cfg"
    Write-Host 'Copy ops\Caddyfile.example to ops\Caddyfile and set your hostname.'
    exit 1
}

# Open firewall for HTTP (ACME challenge / redirect) and HTTPS.
foreach ($p in 80, 443) {
    if (-not (Get-NetFirewallRule -DisplayName "Caddy $p" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "Caddy $p" -Direction Inbound -Protocol TCP `
            -LocalPort $p -Action Allow | Out-Null
        Write-Host "Firewall: allowed inbound TCP $p"
    }
}

$action = New-ScheduledTaskAction -Execute $caddy `
    -Argument "run --config `"$cfg`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -RunLevel Highest

Register-ScheduledTask -TaskName 'AdsCaddy' -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

Write-Host "OK: task AdsCaddy registered (caddy run --config $cfg)."
Write-Host 'Reminder: also open ports 80 and 443 in your VPS provider firewall/panel.'
Write-Host 'Start now: Start-ScheduledTask -TaskName AdsCaddy'
