# Registers the Windows Task Scheduler task "AutoTrade Control Panel".
#
# Run once from the project folder (normal PowerShell, no admin needed):
#     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\register_panel_task.ps1
#
# The task starts the control panel when YOU log on to Windows, in a hidden window
# (scripts\start_control_panel.ps1, which restarts the panel 30 s after a crash;
# Task Scheduler also restarts the task itself if it fails). Running this script
# again simply updates the task. Remove it with scripts\unregister_panel_task.ps1.
#
# Where the panel listens: http://127.0.0.1:8501 always, and http://<Tailscale 100.x>:8501
# if Tailscale runs and PANEL_PASSWORD is set (docs\LAPTOP_SETUP.md). Never on the
# home network or the internet. No password or credential is stored in the task:
# it runs as you, and Python reads .env itself. PAPER TRADING ONLY.

$ErrorActionPreference = 'Stop'

$TaskName = 'AutoTrade Control Panel'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$StartScript = Join-Path $ProjectRoot 'scripts\start_control_panel.ps1'
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'

foreach ($path in @($StartScript, $Python)) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Cannot find $path"
    }
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$StartScript`"" `
    -WorkingDirectory $ProjectRoot

$user = "$env:USERDOMAIN\$env:USERNAME"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user

# "Run only when user is logged on" = Interactive logon: no password is saved.
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description 'AutoTrade AI: control panel at logon (PAPER TRADING ONLY). Runs scripts\start_control_panel.ps1 hidden.' `
    -Force | Out-Null

Write-Host "Task '$TaskName' registered for $user."
Write-Host 'The panel starts hidden at every logon. To start it now without logging off:'
Write-Host "    Start-ScheduledTask -TaskName '$TaskName'"
Write-Host 'Then open http://127.0.0.1:8501 (and http://<your Tailscale 100.x address>:8501 on the phone).'
