# Keeps the AutoTrade AI control panel running (used by the "AutoTrade Control Panel" task).
#
# Started hidden at Windows logon by scripts\register_panel_task.ps1. Runs
# scripts\run_control_panel.py; if it stops with an error it is started again after
# 30 seconds. Exit codes 2 (Tailscale address problem) and 5 (PANEL_PASSWORD
# missing for a Tailscale address) are settings problems: no restart then.
# Output goes to logs\control_panel.log (newest start only).
# No secrets here: the Python program reads .env itself. PAPER TRADING ONLY.

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$Script = Join-Path $ProjectRoot 'scripts\run_control_panel.py'
$LogDir = Join-Path $ProjectRoot 'logs'
$NoRestartCodes = @(0, 2, 5)

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
Set-Location $ProjectRoot

while ($true) {
    $out = Join-Path $LogDir 'control_panel.log'
    $err = Join-Path $LogDir 'control_panel.err.log'
    $process = Start-Process -FilePath $Python -ArgumentList "`"$Script`"" -WorkingDirectory $ProjectRoot `
        -NoNewWindow -Wait -PassThru -RedirectStandardOutput $out -RedirectStandardError $err
    $code = $process.ExitCode
    Add-Content -Path (Join-Path $LogDir 'control_panel_starts.log') `
        -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') panel exited with code $code" -Encoding utf8
    if ($NoRestartCodes -contains $code) {
        exit $code
    }
    Start-Sleep -Seconds 30
}
