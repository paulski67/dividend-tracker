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

& $python -m utilities.health_check

if ($LASTEXITCODE -ne 0)
{
    Write-Host "Health checks failed. Exiting pipeline."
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
& $python -m utilities.price_sheet

switch ($day)
{
    "Monday" {
       & $python -m collectors.save_income_statements
    }

    "Tuesday" {
       & $python -m collectors.save_daily_metrics
    }

    # Rotating night: first Wednesday of the month collects monthly
    # prices and recalculates beta; second Wednesday loads balance
    # sheets (shares outstanding); other Wednesdays collect prices.
    "Wednesday" {
       if ($localNow.Day -le 7) {
          & $python -m collectors.save_monthly_prices
       }
       elseif ($localNow.Day -le 14) {
          & $python -m collectors.save_balance_sheet
       }
       else {
          & $python -m collectors.save_daily_metrics
       }
    }

    "Thursday" {
       & $python -m collectors.save_daily_metrics
    }

    "Friday" {
       & $python -m collectors.save_dividend_history
    }

    "Saturday" {
       & $python  -m collectors.save_free_cash_flow
    }

    "Sunday" {
       & $python -m analyzers.dividend_safety_analyzer
       & $python -m analyzers.portfolio_scorecard
       # Printable HTML report to [report] report_dir (Google Drive)
       & $python -m analyzers.weekly_report
       # Weekly backup, last, so it has the whole week: one zip of the
       # database to [backup] backup_dir (Google Drive), newest 12 kept.
       & $python -m utilities.archive_manager backup
    }
}
Stop-Transcript

Write-Host ""
Write-Host "==================================="
Write-Host "PIPELINE COMPLETE"
Write-Host "Finished: $(Get-Date)"
Write-Host "==================================="