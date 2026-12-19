# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A personal dividend-safety tracker for a fixed watchlist of 22 dividend stocks (`STOCK_TICKERS` in `models/constants.py`). Collectors pull data from the Alpha Vantage free API into a local MongoDB (`dividend_tracker` database); analyzers score each ticker weekly and write a scorecard report. A dividend cut is the owner's sell signal.

There is no test suite, linter, or build step.

## Running things

Every script must be run **as a module from the project root**: `config/config.ini`, `config/secrets.ini` and `logs/` are opened by relative path.

```powershell
.venv\Scripts\python.exe -m utilities.health_check                  # internet + MongoDB + memory check
.venv\Scripts\python.exe -m collectors.save_daily_metrics ADP  # one ticker
.venv\Scripts\python.exe -m collectors.save_daily_metrics --dry-run ADP   # print, no insert
.venv\Scripts\python.exe -m analyzers.dividend_safety_analyzer
.venv\Scripts\python.exe -m analyzers.dividend_safety_analyzer --dry-run   # score + log, save nothing
.venv\Scripts\python.exe -m analyzers.portfolio_scorecard
.venv\Scripts\python.exe -m analyzers.weekly_report             # printable HTML report to Google Drive
.venv\Scripts\python.exe -m analyzers.weekly_report --out <dir> --positions <dir>   # test elsewhere
.venv\Scripts\python.exe -m utilities.price_sheet               # rewrite the daily price sheet (Google Sheet)
.venv\Scripts\python.exe -m utilities.archive_manager backup             # zip to [backup] backup_dir; or: backup <folder>
.venv\Scripts\python.exe -m utilities.archive_manager restore <zip>      # asks you to type RESTORE
```

Only `save_daily_metrics`, `save_monthly_prices` (always adds SPY) and `save_balance_sheet` accept ticker args; those three and `dividend_safety_analyzer` accept `--dry-run`; the other collectors always process the full watchlist. Scripts do their work at module level (no `main()`), so importing one runs it.

**Collectors spend Alpha Vantage calls** (free tier: daily cap, `THROTTLE_SECONDS = 15` between calls). Don't rerun them casually; ask first. Analyzers and `/portfolio-check` only read MongoDB.

## Pipeline

`utilities/run_pipeline.ps1` runs via Task Scheduler (task `\Dividends\dividend-tracker`, exported to `utilities/dividend-tracker.xml`) at 7pm Mon–Sat and 7am Sunday, so the weekly report is ready Sunday morning. It runs the health check, then `utilities.price_sheet` (every night; see below), then one job per weekday:

| Day | Job | Writes to |
|---|---|---|
| Mon | `collectors.save_income_statements` | `income_statements` |
| Tue, Thu | `collectors.save_daily_metrics` | `daily_metrics` |
| Wed | first Wednesday of the month: `collectors.save_monthly_prices`; second Wednesday: `collectors.save_balance_sheet`; other Wednesdays: `collectors.save_daily_metrics` | `monthly_prices` + `beta_history`, `balance_sheets`, or `daily_metrics` |
| Fri | `collectors.save_dividend_history` | `dividend_history` |
| Sat | `collectors.save_free_cash_flow` | `free_cash_flow_metrics` |
| Sun | `analyzers.dividend_safety_analyzer`, then `analyzers.portfolio_scorecard`, then `analyzers.weekly_report`, then `utilities.archive_manager backup` | `weekly_scores`, `portfolio_scorecards`, `reports/*.txt`, `dividend_report_<date>.html`, a backup zip |

Logs: `logs/pipeline.log` (daily rotation, via `utilities.logger.setup_logger`) and `logs/run_pipeline_<stamp>.log` transcripts.

Every step runs through `Invoke-Step` in `run_pipeline.ps1`, which checks its exit code. A failed step is appended to `logs/pipeline_failures.jsonl` (`at`, `step`, `exit_code`; newest 200 kept), the remaining steps still run, and the run exits 1. The weekly report and `/portfolio-check` read it via `models.utils.recent_pipeline_failures()`. A collector stopped by an API refusal still exits 0, so the data staleness checks remain the backstop.

## Architecture notes

- **`models/`**: shared plumbing. `mongo.get_collection()`, `settings` (reads `config/config.ini`: thresholds, report and sector settings; the API key comes from `config/secrets.ini`), `constants` (collection names, ticker list), `utils.safe_float/safe_int/safe_date` (Alpha Vantage returns `"None"`/`"N/A"` strings), `api_utils.check_api_response()` (detects rate-limit / premium messages, which come back as HTTP 200 with a `Note`/`Information` field).
- **`utilities/dividend_helper.py`**: the domain logic shared by analyzers and collectors: cut detection, growth check, REIT detection (`"REIT"` in `industry`), standard vs. REIT payout ratio (REITs use TTM free cash flow, normalized by `shares_outstanding`).
- **OVERVIEW went premium on 2026-10-06.** `save_daily_metrics.py` no longer calls it: it derives price from GLOBAL_QUOTE, dividend/share from `dividend_history`, EPS from `income_statements` net income ÷ shares; **shares_outstanding** from the newest quarter in `balance_sheets` (loaded monthly by `save_balance_sheet` from BALANCE_SHEET; falls back to carried forward, `shares_source` says which); **sector and industry** from `TICKER_PROFILES` in `models/constants.py` (a new ticker must be added there to get REIT/bank detection). Beta comes from the newest `beta_history` doc, which `save_monthly_prices` calculates from 60 months of TIME_SERIES_MONTHLY_ADJUSTED returns against SPY (falls back to carried forward; `beta_source` says which). Its module docstring has the full field-source map.
- On an API refusal, collectors stop the whole run rather than burning remaining daily calls. A collector can exit 0 having inserted nothing, so check the data, not exit codes.
- `dividend_history` records carry `validation_status`; `suspect` ones (e.g. a >2× jump) are excluded from cut detection (`get_recent_dividends(valid_only=True)`).
- Safety score starts at 100 with deductions per warning (payout ratio vs. `[thresholds]` in config, beta, cut, overdue payment (`get_overdue_dividend`: nothing paid or announced within 1.5x the ticker's usual gap between ex-dates, which is how a suspension shows up; counts the same as a cut), dividend frozen / growth below `min_dividend_growth`, dividends exceeding TTM free cash flow, negative FCF - softer when capex-driven, except for REITs; banks skip FCF checks); `weekly_scores` is append-only history, `portfolio_scorecards` is one upserted doc per ticker. A ticker that can't be scored (exception or no daily metrics) is still saved, with `status: "ERROR"`, `score: None` and the error in `warnings`; the analyzer then exits 1, and the weekly report lists it, along with any ticker the newest run didn't reach.
- **Weekly report** (`analyzers/weekly_report.py`, read-only): a two-page printable HTML page written to `[report] report_dir` in config.ini (a Google Drive folder synced by Google Drive for Desktop, set in `config/secrets.ini` because the path is private; falls back to `reports/`). Position values come from the newest brokerage export (`PortfolioDownload*.csv`, by its "Generated at" line) in `[report] positions_dir` (same folder as the report; the owner saves a fresh "divvyDownload" view there every weekend; columns are read by name); without one, dollar amounts and sectors are left out. Sector target ranges and per-ticker splits live in `[sector_targets]` / `[sector_splits]` in config.ini, in percent (originally from the owner's `sectorPercentage` sheet; read by `settings.get_sector_settings()`); a held ticker missing there, or whose line can't be parsed, shows as "Unassigned" with a note in the report.
- **Daily price sheet** (`utilities/price_sheet.py`): the owner can't log in to the brokerage at work, so a Google Sheet in Drive shows the holdings at live `GOOGLEFINANCE` prices. Every night it rewrites the whole tab (values, formulas, formatting, one atomic batchUpdate) from the newest brokerage export, read with `weekly_report.load_positions`. That rewrite also undoes anything changed by hand during the day: sorting, filters, hidden or deleted rows. Cash and the totals sit in the frozen summary rows above the header, with open-range sums, so sorting the stock rows can't break them. Two chart tabs follow it, both deleted and rebuilt in the same run (`build_chart_tabs`): `daily` (portfolio vs. S&P 500 and Dow today; today's change per holding in $ and %; today's change per sector) and `total` (value per holding, green at a gain and red at a loss; sector allocation against `[sector_targets]`, computed like the weekly report: share of the whole account, holdings split by `[sector_splits]`; each bar is cut at its target range's ends into stacked segments so the range shows on the bar in grey, with the share as a custom label on the last segment). Each chart has a helper table in hidden columns that sorts and splits the Portfolio tab with formulas; the chart stacks one series per color because Sheets can't color one bar by another column, and plots hidden data. Sheets API quirks that shaped it: series colors and data labels are dropped unless set by a separate `updateChartSpec` request after the data exists; a series with no data is dropped and its color shifts onto the next series, so the other-color cells hold 0 (formatted to show nothing) instead of blank; a zero point is drawn as a 1px line of its series' color, the last one drawn at a spot showing, so series order puts red first (and white last at the allocation chart's joins); custom data labels take the series' color unless given a text color. It writes through the Sheets REST API with a Google service-account key (`google-auth` only): `[price_sheet] spreadsheet_id` and `key_file` in `secrets.ini`. The key is kept outside the repo and outside Drive. Without those settings it's skipped. Its result goes to `logs/price_sheet_status.json`, and the weekly report adds a note when the sheet failed, is stale, or holds an older export.
- **Backups** (utilities/archive_manager.py): every Sunday after the report, one zip of every collection in COLLECTIONS (MongoDB extended JSON, one file per collection) to [backup] backup_dir in secrets.ini (a Drive folder), named dividend-backup-<date>_<time>.zip; the newest 12 are kept. A new collection must be added to COLLECTIONS. estore takes a zip or an old-style folder and replaces only the collections in it.
- **Backups** (`utilities/archive_manager.py`): every Sunday after the report, one zip of every collection in `COLLECTIONS` (MongoDB extended JSON, one file per collection) to `[backup] backup_dir` in secrets.ini (a Drive folder), named `dividend-backup-<date>_<time>.zip`; the newest 12 are kept. A new collection must be added to `COLLECTIONS`. `restore` takes a zip or an old-style folder and replaces only the collections in it.
- **All stored timestamps and date buckets are Eastern wall-clock time** (America/New_York, naive datetimes). Use `models.utils.now_local()` / `today_local()`, never `datetime.utcnow()`. Calendar dates from Alpha Vantage (ex-dividend, fiscal dates) are stored as-is.

## Repo conventions

- `config/config.ini` is checked in (the repo is public: nothing private in it). `config/secrets.ini` (the Alpha Vantage key and the private Drive folder paths; overrides config.ini; template in `secrets.ini.example`), `notes/`, `logs/`, `backups/`, `archive/`, and `reports/*.txt` are gitignored.
- A single change gets a plainly named branch off `main` (e.g. `annual-dividends-window`, no prefix), merged via PR on GitHub (`paulski67/dividend-tracker`). A `feature/*` branch is only for multi-story work: story branches merge into it, and it merges to `main` when done.
- Project skill: `.claude/skills/portfolio-check`, a read-only status report of pipeline freshness and portfolio signals.
