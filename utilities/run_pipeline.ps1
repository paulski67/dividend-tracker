$python = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "Virtual environment not found."
    Write-Host "Run:"
    Write-Host "    python -m venv .venv"
    Write-Host "    .\.venv\Scripts\Activate.ps1"
    Write-Host "    python -m pip install -r requirements.txt"
    exit 1
}

"Pipeline started $(Get-Date)" |
Out-File "logs\startup_check.log" -Append

Write-Host "==================================="
Write-Host "DIVIDEND TRACKER PIPELINE"
Write-Host "Started: $(Get-Date)"
Write-Host "==================================="

Set-Location "C:\Projects\dividend-tracker"

#Clean up logs\run_pipeline_$stamp
$logDir = ".\logs"

Get-ChildItem $logDir -File |
    Where-Object { $_.Name -like "run_pipeline_*.log" } |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 30 |
    Remove-Item -Force

# Automatically create a timestamped filename
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
Start-Transcript -Path ".\logs\run_pipeline_$stamp.log"

# Each step's exit code is checked. A failed step is written to
# logs\pipeline_failures.jsonl (one JSON object per line: at, step,
# exit_code), which the weekly report and /portfolio-check read, and the
# run then exits 1 so Task Scheduler shows it failed. The other steps
# still run: Sunday's report must go out even if the analyzer failed.
# A collector can still exit 0 having inserted nothing (an API refusal);
# the data staleness checks catch that.
$failureLog = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot "..\logs\pipeline_failures.jsonl"))
$utf8 = New-Object System.Text.UTF8Encoding $false
$script:failedSteps = @()

# Keep the newest 200 failure lines
if (Test-Path $failureLog) {
    $lines = [System.IO.File]::ReadAllLines($failureLog, $utf8)
    if ($lines.Count -gt 200) {
        [System.IO.File]::WriteAllLines($failureLog, ($lines | Select-Object -Last 200), $utf8)
    }
}

function Invoke-Step {
    # Module and its arguments, e.g. Invoke-Step utilities.archive_manager backup
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & $python -m @Arguments
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        $step = $Arguments -join " "
        Write-Host "STEP FAILED: $step (exit code $code)"
        $script:failedSteps += $step
        $line = [ordered]@{
            at        = Get-Date -Format "yyyy-MM-ddTHH:mm:ss"
            step      = $step
            exit_code = $code
        } | ConvertTo-Json -Compress
        [System.IO.File]::AppendAllText($failureLog, $line + "`n", $utf8)
    }
}

Invoke-Step utilities.health_check

if ($script:failedSteps.Count -gt 0)
{
    Write-Host "Health checks failed. Exiting pipeline."
    Stop-Transcript
    exit 1
}

$day = (Get-Date).DayOfWeek

$localNow = Get-Date
$localBucket = $localNow.Date

Write-Host "Current Day : $day"
Write-Host "Local Time  : $localNow"
Write-Host "Date Bucket : $localBucket"

# Every night: rewrite the daily price sheet (Google Sheet) from the
# newest brokerage export, which also undoes any hand edits. No Alpha Vantage
# calls. Runs before the day's job so Sunday's report sees its status.
Invoke-Step utilities.price_sheet

switch ($day)
{
    "Monday" {
       Invoke-Step collectors.save_income_statements
    }

    "Tuesday" {
       Invoke-Step collectors.save_daily_metrics
    }

    # Rotating night: first Wednesday of the month collects monthly
    # prices and recalculates beta; second Wednesday loads balance
    # sheets (shares outstanding); other Wednesdays collect prices.
    "Wednesday" {
       if ($localNow.Day -le 7) {
          Invoke-Step collectors.save_monthly_prices
       }
       elseif ($localNow.Day -le 14) {
          Invoke-Step collectors.save_balance_sheet
       }
       else {
          Invoke-Step collectors.save_daily_metrics
       }
    }

    "Thursday" {
       Invoke-Step collectors.save_daily_metrics
    }

    "Friday" {
       Invoke-Step collectors.save_dividend_history
    }

    "Saturday" {
       Invoke-Step collectors.save_free_cash_flow
    }

    "Sunday" {
       Invoke-Step analyzers.dividend_safety_analyzer
       Invoke-Step analyzers.portfolio_scorecard
       # Printable HTML report to [report] report_dir (Google Drive)
       Invoke-Step analyzers.weekly_report
       # Weekly backup, last, so it has the whole week: one zip of the
       # database to [backup] backup_dir (Google Drive), newest 12 kept.
       Invoke-Step utilities.archive_manager backup
    }
}

if ($script:failedSteps.Count -gt 0) {
    Write-Host ""
    Write-Host "FAILED STEPS: $($script:failedSteps -join ', ')"
    Write-Host "Recorded in $failureLog"
}
Stop-Transcript

Write-Host ""
Write-Host "==================================="
Write-Host "PIPELINE COMPLETE"
Write-Host "Finished: $(Get-Date)"
Write-Host "==================================="

if ($script:failedSteps.Count -gt 0) {
    exit 1
}