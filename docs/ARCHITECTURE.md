# How the dividend tracker works

A personal tool that watches a fixed list of 22 dividend stocks and answers one question every week: **is each dividend still safe?** A dividend cut is the sell signal; everything else is an early warning.

It runs by itself every night. Data comes in from Alpha Vantage during the week, gets scored on Sunday morning, and lands as a printable report in Google Drive.

- [The big picture](#the-big-picture)
- [The weekly rhythm](#the-weekly-rhythm)
- [1. Collectors: getting the data](#1-collectors-getting-the-data)
- [2. MongoDB: where the data lives](#2-mongodb-where-the-data-lives)
- [3. Analyzers: scoring and reporting](#3-analyzers-scoring-and-reporting)
- [4. The daily price sheet](#4-the-daily-price-sheet)
- [5. Running it: pipeline, logs and safety nets](#5-running-it-pipeline-logs-and-safety-nets)
- [6. Configuration](#6-configuration)
- [7. Shared code](#7-shared-code)
- [Known limits](#known-limits)

---

## The big picture

```mermaid
flowchart LR
    subgraph outside["Outside sources"]
        AV["Alpha Vantage API<br/>(free tier: daily call cap)"]
        BROKER["Brokerage export<br/>PortfolioDownload*.csv<br/>(saved by hand each weekend)"]
    end

    subgraph win["Windows PC"]
        TS["Task Scheduler<br/>7pm Mon–Sat, 7am Sun"]
        PIPE["run_pipeline.ps1"]
        COL["Collectors<br/>(one per weeknight)"]
        DB[("MongoDB<br/>dividend_tracker")]
        ANA["Analyzers<br/>(Sunday)"]
        PS["price_sheet<br/>(nightly)"]
        ARC["archive_manager<br/>(Sunday backup)"]
        LOGS["logs/"]
        CFG["config.ini + secrets.ini"]
    end

    subgraph drive["Google Drive"]
        REPORT["Weekly HTML report"]
        SHEET["Daily price sheet<br/>(Google Sheet)"]
        ZIP["Backup zips"]
    end

    CLAUDE["Claude Code<br/>/portfolio-check"]

    TS --> PIPE
    PIPE --> COL
    PIPE --> ANA
    PIPE --> PS
    PIPE --> ARC
    AV --> COL
    COL --> DB
    DB --> ANA
    BROKER --> ANA
    BROKER --> PS
    ANA --> DB
    ANA --> REPORT
    PS --> SHEET
    DB --> ARC --> ZIP
    CFG -.-> COL
    CFG -.-> ANA
    CFG -.-> PS
    PIPE --> LOGS
    DB --> CLAUDE
    LOGS --> CLAUDE
```

Four layers, each only talking to the next:

| Layer | Folder | Job | Talks to |
|---|---|---|---|
| Collectors | `collectors/` | Fetch raw data, clean it, store it | Alpha Vantage → MongoDB |
| Storage | MongoDB | Keep history | — |
| Analyzers | `analyzers/` | Score, summarize, write the report | MongoDB (+ brokerage export) → MongoDB, Drive |
| Plumbing | `models/`, `utilities/` | Settings, database, logging, scheduling, backups, shared rules | everything |

Only the collectors spend Alpha Vantage calls. Everything else reads what's already stored, so it can be rerun freely.

---

## The weekly rhythm

The free Alpha Vantage tier limits calls per day, and each collector needs one call per ticker (with 15 seconds between calls). So the work is spread out: **one collector per night**, and the scoring on Sunday when everything is fresh.

```mermaid
flowchart LR
    MON["Mon<br/>income statements"] --> TUE["Tue<br/>daily metrics"]
    TUE --> WED["Wed<br/>1st: monthly prices + beta<br/>2nd: balance sheets<br/>else: daily metrics"]
    WED --> THU["Thu<br/>daily metrics"]
    THU --> FRI["Fri<br/>dividend history"]
    FRI --> SAT["Sat<br/>free cash flow"]
    SAT --> SUN["Sun 7am<br/>score → scorecard →<br/>report → backup"]
```

Every night, before that night's job, the pipeline also runs the **health check** (internet, MongoDB, memory) and rewrites the **daily price sheet**.

---

## 1. Collectors: getting the data

Each collector asks Alpha Vantage for one kind of data, one ticker at a time, and writes it to its own collection.

| Collector | Alpha Vantage call | Writes | When |
|---|---|---|---|
| `save_income_statements` | `INCOME_STATEMENT` | `income_statements` | Mon |
| `save_daily_metrics` | `GLOBAL_QUOTE` | `daily_metrics` | Tue, Thu, most Weds |
| `save_monthly_prices` | `TIME_SERIES_MONTHLY_ADJUSTED` (plus SPY) | `monthly_prices`, `beta_history` | 1st Wed |
| `save_balance_sheet` | `BALANCE_SHEET` | `balance_sheets` | 2nd Wed |
| `save_dividend_history` | `DIVIDENDS` | `dividend_history` | Fri |
| `save_free_cash_flow` | `CASH_FLOW` | `free_cash_flow_metrics` | Sat |

### `daily_metrics` is assembled, not downloaded

Alpha Vantage's `OVERVIEW` call (which used to supply most of these numbers) became premium-only in October 2026. So `save_daily_metrics` makes one cheap call for today's price and builds the rest from data already stored:

```mermaid
flowchart LR
    Q["GLOBAL_QUOTE<br/>(today's price)"] --> DM
    DH[("dividend_history")] -- "dividend per share" --> DM
    IS[("income_statements")] -- "net income → EPS" --> DM
    BS[("balance_sheets")] -- "shares outstanding" --> DM
    BH[("beta_history")] -- "beta" --> DM
    TP["TICKER_PROFILES<br/>(models/constants.py)"] -- "sector, industry" --> DM
    DM[("daily_metrics<br/>price, yield, EPS,<br/>payout ratio, beta…")]
```

- **Beta** is calculated by `save_monthly_prices` from 60 months of returns against the S&P 500 (SPY).
- **Shares outstanding** come from the newest quarterly balance sheet.
- **Sector and industry** are typed into `TICKER_PROFILES`, which is how the analyzer knows which tickers are REITs or banks.
- If a source is missing, the previous value is carried forward and a `*_source` field says so.

### Collector behavior worth knowing

- **API refusals stop the run.** Alpha Vantage reports a rate limit or premium-only endpoint as a normal-looking response with a `Note` or `Information` field. `models/api_utils.check_api_response()` spots it and the collector stops instead of wasting the rest of the day's calls. It still exits successfully, so **check the data, not the exit code**.
- **Messy values** like `"None"` and `"N/A"` are cleaned by `models/utils.safe_float` / `safe_int` / `safe_date`.
- **Suspicious dividends** (for example a sudden jump to more than double the last one, or a spinoff distribution) are stored with `validation_status: suspect` or `distribution` and left out of cut and growth checks.
- `save_daily_metrics`, `save_monthly_prices` and `save_balance_sheet` accept ticker names and `--dry-run`; the others always do the full list.

---

## 2. MongoDB: where the data lives

A local MongoDB database, `dividend_tracker`. Collections, grouped by who writes them:

| Collection | Written by | Shape |
|---|---|---|
| `income_statements` | collector | per ticker, quarterly and annual results |
| `balance_sheets` | collector | per ticker, quarterly; used for shares outstanding |
| `dividend_history` | collector | one record per dividend (ex-date, amount, pay date, `validation_status`) |
| `free_cash_flow_metrics` | collector | per ticker, quarterly operating cash flow, capex, dividends paid |
| `monthly_prices` | collector | per ticker, monthly adjusted closes |
| `beta_history` | collector | per ticker, one calculated beta per month |
| `daily_metrics` | collector | per ticker per run: price, yield, EPS, payout ratio, beta, sector |
| `weekly_scores` | analyzer | **append-only history**: one score per ticker per Sunday |
| `portfolio_scorecards` | analyzer | **one current doc per ticker** (overwritten each week) |

**Timestamps are Eastern time** (America/New_York, stored without a time zone) so a run lands on the calendar day it ran. Code uses `models.utils.now_local()` / `today_local()`. Dates that come from Alpha Vantage (ex-dividend dates, fiscal quarters) are stored as given.

---

## 3. Analyzers: scoring and reporting

Sunday morning, three steps in order:

```mermaid
flowchart TD
    DB[("MongoDB:<br/>daily_metrics, dividend_history,<br/>free_cash_flow_metrics…")] --> A
    A["dividend_safety_analyzer<br/>score each ticker 0–100"] --> WS[("weekly_scores")]
    WS --> B["portfolio_scorecard<br/>latest score per ticker"]
    B --> PSC[("portfolio_scorecards")]
    B --> TXT["reports/*.txt"]
    WS --> C["weekly_report"]
    CSV["Brokerage export"] --> C
    CFG["Sector targets<br/>(config.ini)"] --> C
    FAIL["logs/pipeline_failures.jsonl"] --> C
    PSS["logs/price_sheet_status.json"] --> C
    C --> HTML["dividend_report_DATE.html<br/>in Google Drive"]
```

### The safety score

Every ticker starts at **100** and loses points for each warning (`analyzers/dividend_safety_analyzer.py`):

| Check | Warning | Points |
|---|---|---|
| Payout ratio (dividend ÷ earnings) | over 60%: *Moderate payout ratio* | −10 |
| | over 80%: *High payout ratio* | −25 |
| | can't be calculated (e.g. a loss year): *Missing payout ratio* | −5 |
| Beta (how much it swings vs. the market) | over 1.0: *High beta* | −10 |
| | over 1.5: *Extremely high beta* | −15 |
| Free cash flow, trailing 12 months | negative, from a big building program: *Negative FCF (capex-driven)* | −10 |
| | negative otherwise: *Negative free cash flow* | −25 |
| | dividends paid > free cash flow: *Dividends exceed free cash flow* | −15 |
| | no data: *No free cash flow data* | −10 |
| Dividend history | a payment lower than the one before: **Dividend cut detected** | −40 |
| | nothing paid or announced within 1.5× the usual gap: **Dividend payment overdue** (how a suspension shows up) | −40 |
| | no dividend records at all | −25 |
| Growth (latest payment vs. a year earlier) | 0% or less: *Dividend frozen* | −15 |
| | under 2%: *Slow dividend growth* | −10 |

Then: **85+ Healthy, 70–84 Caution, under 70 Warning.**

Special cases, from `utilities/dividend_helper.py`:

- **REITs** (industry contains "REIT") pay out most of their cash by design, so their payout ratio uses free cash flow per share instead of earnings, and they don't get the softer capex-driven rule.
- **Banks** skip the free-cash-flow checks, which don't mean much for a bank. (So a bank's score doesn't measure loan losses.)
- The thresholds (60%, 1.0, 2%) live in `[thresholds]` in `config.ini`.

If a ticker can't be scored (an error, or no daily metrics), it's still saved with `status: ERROR` and the analyzer exits with an error, so the report and the pipeline both notice.

### The weekly report

`analyzers/weekly_report.py` builds a two-page printable HTML page (read-only, no API calls):

1. **Action summary**: cuts and overdue payments first, then status and score changes, new or cleared warnings, raises that have stayed slow several years running, stocks well below their 52-week high, pipeline problems, and stale files.
2. **Holdings**: every ticker, worst score first, with dollar values from the brokerage export.
3. **Payout calendar**: ex-dividend and payment dates in the next six weeks, with expected income.
4. **Sector allocation**: each sector's share of the whole account (cash included) against its target range. Funds and diversified companies can be split across sectors (for example ADP counts 60% Industrials, 20% Financials, 20% Technology).

The brokerage export is the newest `PortfolioDownload*.csv` in the report folder, picked by its "Generated at" line. Without one, dollar amounts and sectors are left out.

---

## 4. The daily price sheet

The brokerage can't be reached from work, so `utilities/price_sheet.py` keeps a Google Sheet that shows the holdings at live prices (`GOOGLEFINANCE` formulas).

```mermaid
flowchart LR
    CSV["Newest brokerage export"] --> PS["price_sheet.py"]
    CFG["sector targets + splits"] --> PS
    KEY["service-account key<br/>(outside the repo)"] -.-> PS
    PS -- "one batchUpdate<br/>(Sheets REST API)" --> SHEET
    subgraph SHEET["Google Sheet"]
        P["Portfolio tab<br/>holdings, live prices, totals"]
        D["daily tab<br/>today's moves vs. S&P / Dow,<br/>per holding, per sector"]
        T["total tab<br/>gain/loss per holding,<br/>sector allocation vs. targets"]
    end
    PS --> ST["logs/price_sheet_status.json"]
```

- Every night it **rewrites the whole sheet**, which also undoes any sorting or hiding done by hand during the day.
- The chart tabs use hidden helper columns, because Google Sheets charts can't color one bar by another column's value.
- It uses no Alpha Vantage calls, so it's safe to rerun any time: `python -m utilities.price_sheet`.
- If it fails or falls behind, the weekly report says so.

---

## 5. Running it: pipeline, logs and safety nets

```mermaid
flowchart TD
    TS["Task Scheduler<br/>\Dividends\dividend-tracker"] --> RP["run_pipeline.ps1"]
    RP --> HC["health_check"]
    HC --> PSH["price_sheet"]
    PSH --> JOB["today's job<br/>(see weekly rhythm)"]
    JOB --> DONE{"any step<br/>failed?"}
    DONE -- yes --> F["append to<br/>logs/pipeline_failures.jsonl<br/>exit 1"]
    DONE -- no --> OK["exit 0"]
```

- **Every step runs through `Invoke-Step`**, which checks its exit code. A failure is recorded in `logs/pipeline_failures.jsonl` and the remaining steps still run.
- **Logs:** `logs/pipeline.log` (rotated daily) and a full transcript per run, `logs/run_pipeline_<stamp>.log`.
- **Three ways problems surface:**
  1. Failed steps, from `pipeline_failures.jsonl`.
  2. Stale data: the weekly report and `/portfolio-check` look at how old each collection's newest record is, and which tickers are missing. This catches the quiet failure where a collector "succeeds" but stores nothing.
  3. `/portfolio-check`, a Claude Code skill (`.claude/skills/portfolio-check`) that reads MongoDB and the logs and summarizes pipeline health and portfolio signals on demand.
- **Backups:** every Sunday after the report, `utilities/archive_manager.py` zips every collection (one MongoDB extended-JSON file each) into a Drive folder and keeps the newest 12. `restore <zip>` puts them back, after you type `RESTORE`.

---

## 6. Configuration

| File | In git? | Holds |
|---|---|---|
| `config/config.ini` | yes (public) | thresholds, schedule, sector targets and splits |
| `config/secrets.ini` | **no** | Alpha Vantage API key, private Drive folder paths, Google Sheet id and key file location; overrides `config.ini` |
| `config/secrets.ini.example` | yes | template for `secrets.ini` |
| `models/constants.py` | yes | the ticker list (`STOCK_TICKERS`), each ticker's sector/industry (`TICKER_PROFILES`), collection names |

**Adding a ticker** means adding it to `STOCK_TICKERS`, `TICKER_PROFILES` (for REIT and bank detection) and `[sector_splits]`. Each ticker adds one Alpha Vantage call per collector night, so watch the daily cap.

---

## 7. Shared code

| Module | What it's for |
|---|---|
| `models/mongo.py` | `get_collection()`: the one way into MongoDB |
| `models/settings.py` | reads `config.ini` + `secrets.ini` |
| `models/constants.py` | tickers, profiles, collection names |
| `models/utils.py` | safe number/date parsing, Eastern-time clock, recent pipeline failures |
| `models/api_utils.py` | spots Alpha Vantage refusals; checks the database is up |
| `utilities/dividend_helper.py` | the business rules: cut detection, growth, overdue payments, REIT/bank detection, payout ratios |
| `utilities/logger.py` | `setup_logger()` for `logs/pipeline.log` |
| `utilities/health_check.py` | internet, MongoDB and memory check before each run |

Every script is run **as a module from the project root** (`python -m collectors.save_daily_metrics`), because config and logs are opened by relative path. Most scripts do their work at import time (no `main()`), so importing one runs it.

---

## Known limits

- **The score measures "can they pay it today", not trends.** A run of token raises shows as one 10-point warning; the report's "slow N years running" note fills part of that gap.
- **A loss year reads as "Missing payout ratio"** and can't tell a one-time legal charge from a real loss.
- **Banks' biggest risk (loan losses) isn't scored.**
- **REITs are scored on free cash flow**, which heavy property buying can distort; operating cash flow would be fairer.
- **Fundamentals lag**: they come from the latest filed quarter, so they can be up to ~3 months old.
- **Collectors can't run more often** without hitting the free-tier daily cap.
