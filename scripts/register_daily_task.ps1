# Registers the Windows Task Scheduler task "AutoTrade AI Paper".
#
# Run once from the project folder (normal PowerShell, no admin needed):
#     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\register_daily_task.ps1
#
# The task runs scripts\start_trading_day.ps1 Monday-Friday at 08:55 (this
# computer's clock; it should be set to India time), only while you are
# logged on, and "as soon as possible after a missed start" (for example if
# the PC was asleep at 08:55). Running it again simply updates the task.
# No password or credential is stored in the task: it runs as you, and the
# Python programs keep reading .env themselves. PAPER TRADING ONLY.

$ErrorActionPreference = 'Stop'

$TaskName = 'AutoTrade AI Paper'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$StartScript = Join-Path $ProjectRoot 'scripts\start_trading_day.ps1'

if (-not (Test-Path -LiteralPath $StartScript)) {
    throw "Cannot find $StartScript"
}

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$StartScript`"" `
    -WorkingDirectory $ProjectRoot

$trigger = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 `
    -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At '08:55'

# "Run only when user is logged on" = Interactive logon: no password is saved.
$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 9)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description 'AutoTrade AI: daily PAPER trading start (no real orders). Runs scripts\start_trading_day.ps1.' `
    -Force | Out-Null

Write-Host "Task '$TaskName' registered for $user."
Write-Host 'Runs Monday-Friday at 08:55, only while you are logged on; a missed start runs as soon as possible.'
Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo |
    Select-Object TaskName, NextRunTime, LastRunTime, LastTaskResult | Format-List
