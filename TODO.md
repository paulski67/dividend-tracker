# dividend-tracker TODO

## Open
- [ ] Add dividend yield threshold warning (flag high yield vs. historical avg or absolute >6-7%)
- [ ] Weight negative EPS as its own warning, not just "missing payout ratio" (ties into income statement work)
- [ ] Verify the first live balance sheet runs: Wed 2026-12-09 `save_balance_sheet` should fill `balance_sheets` for all 22 tickers; Thu 2026-12-10 `daily_metrics` should show `shares_source` "balance_sheets" (no "shares outstanding changed" warnings expected)
- [ ] Score REIT payout against operating cash flow (~AFFO) instead of free cash flow (deferred 2026-11-02)
  - Alpha Vantage counts REIT property acquisitions as capex: O's Jun-2026 quarter showed $1.96B "capex" (normal ~$30-50M), pushing its payout to 158% and score to WARNING; dividends vs OCF are ~72%
  - IRM's "Negative free cash flow" is likely the same cause (data-centre build)
  - Do it on a feature branch and compare with `--dry-run` first
- [ ] Prioritize the 2026-11-09 adversarial review findings (after Dec 6 beta checks); verify each against current code first, since line numbers weren't checked
  - Top three:
    1. ~~A suspended dividend never registers as a cut~~ (done 2026-12-06)
    2. The scorecard report omits status/warnings; a cut only drops a score to 60/"D"; `STATUS_CUT` is unused
    3. One bad ticker (KeyError on a no-metrics result, `None.upper()` on a null industry) crashes the Sunday analyzer, and `portfolio_scorecard` then reports stale scores
  - Others:
    - `run_pipeline.ps1` ignores exit codes and has no alerting
    - No staleness checks on analyzer inputs
    - Negative EPS only costs 5 points
    - Backup from 2026-08-16 misses `beta_history`/`monthly_prices`
    - False-cut paths: specials under 2×, a frequency change, the `safe_float` default of 0.0
    - No timeouts on `requests` calls
    - MMM Q2-2026 FCF `dividend_payout` looks like an Alpha Vantage data error

## Done
- [x] Overdue-payment check: a ticker with nothing paid or announced within 1.5x its usual gap between ex-dates gets "Dividend payment overdue" (-40, same as a cut) and an urgent line in the weekly report (2026-12-06)
- [x] Replaced frozen shares_outstanding with a monthly `collectors.save_balance_sheet` (second Wednesday; BALANCE_SHEET `commonStockSharesOutstanding`); sector/industry hard-coded in `TICKER_PROFILES` (2026-12-06)
- [x] Verified monthly beta end to end: Dec 2 calculation matched an independent recompute; Sunday scoring uses it (2026-12-06)
- [x] `utilities/dividend-tracker.xml` re-exported from the live task (Sunday 7am schedule) (2026-12-06)
- [x] Turned off Task Scheduler catch-up runs (`StartWhenAvailable`) in the registered task and `utilities/dividend-tracker.xml` (2026-11-30)
  - On 2026-11-28 the PC slept Thu-Sat; the catch-up ran at 12:16 Sat, but `run_pipeline.ps1` picks the job by current weekday, so it ran Saturday's cash-flow job (not Friday's missed dividend history), and the 7pm run then hit the API limit
  - Catch-ups can't recover a missed job, they only spend the day's quota early; missed jobs get rerun by hand
- [x] Store all timestamps and daily_metrics "date" buckets in Eastern time, not UTC
- [x] Fixed dividend_amount/amount field mismatch
- [x] Fixed REIT payout ratio unit mismatch (shares_outstanding)
- [x] ...