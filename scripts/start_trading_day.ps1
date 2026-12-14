# AutoTrade AI - daily start (PAPER TRADING ONLY, no real orders).
#
# Started by the Windows Task Scheduler task "AutoTrade AI Paper" at 08:55,
# Monday-Friday (see scripts\register_daily_task.ps1). You can also run it by hand:
#     powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_trading_day.ps1
#
# What it does:
#   1. Saturday/Sunday (India time): writes "weekend" to the log and stops.
#   2. If a paper trader is already running (another window), says so and stops:
#      never two traders at once.
#   3. Runs scripts\check_setup.py --alert. If any check FAILS, Python sends a
#      Telegram alert with the failed check names (and, for MongoDB, the
#      Atlas hint plus this computer's public IP). The checks are then tried
#      again every 2 minutes (at most 15 times, never after 15:30 IST) instead
#      of giving up: on 10 Dec 2026 a temporary failure at 12:50 left the
#      trader stopped until it was started by hand at 13:04.
#   4. Runs scripts\run_paper_trader.py. If it stops with an error before
#      15:30 IST, waits 60 s and starts it again: at most 5 restarts per day,
#      with a Telegram alert on each restart. No restarts after 15:30 IST.
#      Exit code 4 = the trader stopped itself because its main loop was stuck
#      (it is restarted like any error). Exit code 5 = the trader stopped itself
#      cleanly because the live price feed was down for 30 minutes (restarted
#      like any error; open paper positions are reloaded). Exit code 3 = another
#      trader is already running (not restarted).
#   5. Writes what happened to logs\start_trading_day_<date>.log.
#
# No passwords, keys or tokens are in this file or in the scheduled task.
# The Python programs read them from .env themselves; this script never does.

$ErrorActionPreference = 'Continue'

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$LogDir = Join-Path $ProjectRoot 'logs'

$MaxRestartsPerDay = 5
$RestartWaitSeconds = 60
$MaxSetupAttempts = 15
$SetupRetryWaitSeconds = 120
$AlreadyRunningExitCode = 3
$StallExitCode = 4
$FeedLostExitCode = 5
$MarketCloseIst = New-TimeSpan -Hours 15 -Minutes 30

$env:PYTHONIOENCODING = 'utf-8'   # so Python can print any character to this window

function Get-IstNow {
    $zone = [System.TimeZoneInfo]::FindSystemTimeZoneById('India Standard Time')
    return [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $zone)
}

$Today = (Get-IstNow).ToString('yyyy-MM-dd')
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "start_trading_day_$Today.log"
$RestartCountFile = Join-Path $LogDir "start_trading_day_$Today.restarts"
# Written by the control panel's Stop button: stop cleanly, do not restart.
$StopFlag = Join-Path $LogDir 'stop_requested.flag'

function Write-Log([string]$Message) {
    $line = '{0} IST  {1}' -f (Get-IstNow).ToString('HH:mm:ss'), $Message
    Write-Host $line
    Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
}

function Test-AfterMarketClose {
    return (Get-IstNow).TimeOfDay -ge $MarketCloseIst
}

function Send-Alert([string]$Text) {
    # Python reads the Telegram settings from .env; a failed alert never stops this script.
    $output = & $Python 'scripts\send_alert.py' $Text 2>&1 | ForEach-Object { "$_" }
    Write-Log ("  alert: " + (($output | Select-Object -Last 1) -join ''))
}

function Test-StopRequested {
    return (Test-Path -LiteralPath $StopFlag)
}

function Wait-OrStop([int]$Seconds) {
    # Sleep in 5-second steps; returns $true as soon as a stop is requested.
    $waited = 0
    while ($waited -lt $Seconds) {
        if (Test-StopRequested) { return $true }
        Start-Sleep -Seconds 5
        $waited += 5
    }
    return (Test-StopRequested)
}

function Get-RestartCount {
    if (Test-Path -LiteralPath $RestartCountFile) {
        return [int](Get-Content -LiteralPath $RestartCountFile -TotalCount 1)
    }
    return 0
}

# ---------------------------------------------------------------- start
Write-Log '=== AutoTrade AI daily start (PAPER TRADING ONLY) ==='
Write-Log "Project folder: $ProjectRoot"

if (-not (Test-Path -LiteralPath $Python)) {
    Write-Log "ERROR: Python not found at .venv\Scripts\python.exe. Nothing started."
    exit 1
}

$day = (Get-IstNow).DayOfWeek
if ($day -eq 'Saturday' -or $day -eq 'Sunday') {
    Write-Log "Today is $day (weekend). Market closed, nothing to do."
    exit 0
}
if (Test-AfterMarketClose) {
    Write-Log 'It is after 15:30 IST; the market has closed. Nothing to do.'
    exit 0
}

# ---------------------------------------------------------------- 1. already running?
$runningOutput = & $Python 'scripts\run_paper_trader.py' '--is-running' 2>&1 | ForEach-Object { "$_" }
if ($LASTEXITCODE -eq $AlreadyRunningExitCode) {
    Write-Log ("A paper trader is already running: " + (($runningOutput | Select-Object -Last 1) -join ''))
    Write-Log 'Nothing started (never two traders at once).'
    exit 0
}

# A stop request left over from earlier is cleared: this is a new, deliberate start.
if (Test-StopRequested) {
    Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    Write-Log 'Cleared an old stop request (logs\stop_requested.flag).'
}

# ---------------------------------------------------------------- 2. setup checks (retried)
$setupAttempt = 0
while ($true) {
    $setupAttempt += 1
    Write-Log "Running setup checks (scripts\check_setup.py), attempt $setupAttempt of $MaxSetupAttempts ..."
    if ($setupAttempt -eq 1) {
        # The first failure sends the Telegram alert; retries stay quiet.
        $checkOutput = & $Python 'scripts\check_setup.py' '--alert' 2>&1 | ForEach-Object { "$_" }
    } else {
        $checkOutput = & $Python 'scripts\check_setup.py' 2>&1 | ForEach-Object { "$_" }
    }
    $checkCode = $LASTEXITCODE
    foreach ($line in $checkOutput) { if ($line.Trim()) { Write-Log "  $line" } }
    if ($checkCode -eq 0) { break }
    if ($setupAttempt -ge $MaxSetupAttempts) {
        Write-Log "Setup checks FAILED $setupAttempt times. The paper trader was NOT started."
        Send-Alert "Setup checks failed $setupAttempt times; the paper trader was NOT started today. Check logs\start_trading_day_$Today.log."
        exit 1
    }
    if (Test-AfterMarketClose) {
        Write-Log 'Setup checks FAILED and it is after 15:30 IST. The paper trader was NOT started.'
        exit 1
    }
    Write-Log "Setup checks FAILED (exit code $checkCode). Trying again in $SetupRetryWaitSeconds seconds."
    if (Wait-OrStop $SetupRetryWaitSeconds) {
        Write-Log 'Stop requested (control panel). The paper trader was NOT started.'
        exit 0
    }
}
Write-Log 'Setup checks passed.'

# ---------------------------------------------------------------- 3. paper trader (with restarts)
while ($true) {
    if (Test-StopRequested) {
        Write-Log 'Stop requested (control panel). The paper trader is not started again.'
        break
    }
    Write-Log 'Starting the paper trader (scripts\run_paper_trader.py) ...'
    & $Python 'scripts\run_paper_trader.py'
    $code = $LASTEXITCODE

    if ($code -eq 0) {
        Write-Log 'The paper trader finished normally (exit code 0; also after a Stop from the control panel).'
        break
    }
    if ($code -eq $AlreadyRunningExitCode) {
        Write-Log 'Another paper trader is already running; this one was not started and is not restarted.'
        break
    }
    if ($code -eq $StallExitCode) {
        Write-Log 'The paper trader stopped itself because its main loop was stuck (see logs\stall_*.log).'
    }
    if ($code -eq $FeedLostExitCode) {
        Write-Log 'The paper trader stopped itself because the live price feed was down for 30 minutes; it is restarted for a fresh connection.'
    }
    Write-Log "The paper trader stopped with an ERROR (exit code $code). Details: logs\paper_trader_*.log"

    if (Test-AfterMarketClose) {
        Write-Log 'It is after 15:30 IST, so it is not restarted.'
        break
    }
    $restarts = Get-RestartCount
    if ($restarts -ge $MaxRestartsPerDay) {
        Write-Log "Already restarted $restarts times today (limit $MaxRestartsPerDay). Giving up for today."
        Send-Alert "Paper trader stopped with an error (exit code $code) and was NOT restarted: the limit of $MaxRestartsPerDay restarts per day is used up. Check logs\paper_trader_$Today.log."
        break
    }
    $restarts += 1
    Set-Content -LiteralPath $RestartCountFile -Value $restarts -Encoding ASCII
    Write-Log "Restart $restarts of $MaxRestartsPerDay in $RestartWaitSeconds seconds."
    Send-Alert "Paper trader stopped with an error (exit code $code). Restarting in $RestartWaitSeconds s (restart $restarts of $MaxRestartsPerDay today)."
    if (Wait-OrStop $RestartWaitSeconds) {
        Write-Log 'Stop requested (control panel), so the restart is cancelled.'
        break
    }

    if (Test-AfterMarketClose) {
        Write-Log 'It is now after 15:30 IST, so the restart is cancelled.'
        break
    }
}

Write-Log '=== Daily start finished ==='
exit 0
