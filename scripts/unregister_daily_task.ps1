# Removes the Windows Task Scheduler task "AutoTrade AI Paper".
#
# Run from the project folder:
#     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\unregister_daily_task.ps1
#
# This only removes the daily auto-start. Nothing else is changed: your
# scripts, logs and .env stay as they are.

$TaskName = 'AutoTrade AI Paper'

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Task '$TaskName' removed. The trader will no longer start automatically."
} else {
    Write-Host "Task '$TaskName' is not registered. Nothing to remove."
}
