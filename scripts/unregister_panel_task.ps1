# Removes the Windows Task Scheduler task "AutoTrade Control Panel".
#
# Run from the project folder:
#     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\unregister_panel_task.ps1
#
# Stops the panel if the task is running and removes the logon start. Nothing else
# is changed: the trading bot, its daily task, logs and .env stay as they are.

$TaskName = 'AutoTrade Control Panel'

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Task '$TaskName' removed. The control panel no longer starts at logon."
    Write-Host 'If a panel is still open, close it with Task Manager (python.exe running run_control_panel.py).'
} else {
    Write-Host "Task '$TaskName' is not registered. Nothing to remove."
}
