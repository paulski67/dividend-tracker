from datetime import datetime, timedelta

from models.mongo import get_collection
from models.utils import now_local
#from models.database import (
#    get_collection
#)

from models.constants import (
    DIVIDEND_HISTORY_COLLECTION,
    FREE_CASH_FLOW_COLLECTION
)

dividend_history = get_collection(
    DIVIDEND_HISTORY_COLLECTION
)

free_cash_flow_metrics = get_collection(
    FREE_CASH_FLOW_COLLECTION
)

def get_recent_dividends(ticker, limit=8, valid_only=True):
    """
    valid_only=True (default) excludes records tagged "suspect"
    (magnitude jump that looks wrong) or "distribution" (spinoff /
    special distribution masquerading as a dividend) by
    save_dividend_history.py. Cut detection, growth detection, and
    annual-dividends-paid should all be computed from real cash
    dividends only - a spinoff payout showing up as a "cut" or a
    "raise" would be a false signal either way.
    """

    query = {"ticker": ticker}

    if valid_only:
        query["validation_status"] = "valid"

    dividends = dividend_history.find(
        query
    ).sort(
        "ex_dividend_date",
        -1
    ).limit(limit)

    return list(dividends)
    
def get_latest_dividend(ticker):

    dividends = get_recent_dividends(
        ticker,
        limit=1
    )

    if not dividends:
        return None

    return dividends[0]
        
# =========================================
# Dividend Cut Detection
# =========================================

def dividend_cut_detected(dividends):

    if len(dividends) < 2:
        return False

    previous = None

    for dividend in reversed(dividends):

        amount = float(
            dividend.get(
                "amount",
                0
            )
        )

        if previous is not None:

            if amount < previous:
                return True

        previous = amount

    return False

# =========================================
# Dividend Growth (one year)
# =========================================
# Compares the latest payment with the one paid about a year
# earlier, rather than summing two 12-month windows - a quarterly
# ex-date drifting across a window edge would count 3 or 5
# payments in a year and fake a cut or a big raise.
#
# Returns a fraction (0.025 = 2.5%), or None if there's no
# payment within 45 days of a year before the latest one.

def get_dividend_growth_1y(ticker):

    dividends = get_recent_dividends(
        ticker,
        limit=24
    )

    if len(dividends) < 2:
        return None

    latest = dividends[0]

    target = (
        latest["ex_dividend_date"] -
        timedelta(days=365)
    )

    year_ago = min(
        dividends[1:],
        key=lambda d: abs(
            (d["ex_dividend_date"] - target).days
        )
    )

    if abs((year_ago["ex_dividend_date"] - target).days) > 45:
        return None

    previous = float(
        year_ago.get(
            "amount",
            0
        )
    )

    if previous <= 0:
        return None

    return (
        float(latest.get("amount", 0)) /
        previous
    ) - 1


# =========================================
# Dividend Growth, year by year
# =========================================
# The same one-year comparison as get_dividend_growth_1y, stepped
# back a year at a time from the latest payment: entry 0 is the
# latest payment vs. a year before it (what the score uses), entry 1
# the year before that, and so on. Stops at the first year with no
# payment within 45 days of the date it needs.
#
# Returns fractions, newest year first (may be empty).

def get_dividend_growth_by_year(ticker, years=5):

    # 13 payments a year covers monthly payers, plus a year to compare against
    dividends = get_recent_dividends(
        ticker,
        limit=13 * (years + 1)
    )

    if len(dividends) < 2:
        return []

    latest_date = dividends[0]["ex_dividend_date"]

    def amount_near(target):
        nearest = min(
            dividends,
            key=lambda d: abs((d["ex_dividend_date"] - target).days)
        )
        if abs((nearest["ex_dividend_date"] - target).days) > 45:
            return None
        return float(nearest.get("amount", 0))

    growth = []
    newer = float(dividends[0].get("amount", 0))

    for k in range(1, years + 1):
        older = amount_near(latest_date - timedelta(days=365 * k))
        if older is None or older <= 0 or newer <= 0:
            break
        growth.append(newer / older - 1)
        newer = older

    return growth


def slow_growth_streak(growth, min_growth):
    """How many years in a row, newest first, growth stayed below min_growth."""

    streak = 0

    for g in growth:
        if g >= min_growth:
            break
        streak += 1

    return streak


#---- presentation layer   
def get_latest_ex_dividend_date(ticker):

    dividends = get_recent_dividends(
        ticker,
        limit=1
    )

    if not dividends:
        return "N/A"

    ex_date = dividends[0].get(
        "ex_dividend_date"
    )

    if not ex_date:
        return "N/A"

    return ex_date.strftime(
        "%Y-%m-%d"
    )
  
# -----------------------------------------------------
# INPUT:
#   daily_metrics document
#
# PURPOSE:
#   Determine if this stock is a REIT
#
# RETURNS:
#   True  -> REIT
#   False -> not a REIT
# -----------------------------------------------------

def is_reit(daily_metrics):

    industry = (
        (daily_metrics.get("industry") or "")
        .upper().strip()
    )

    return "REIT" in industry


# Banks report almost no capex, and their operating cash flow
# mostly reflects lending and deposits, so free-cash-flow checks
# say little about their dividend safety.
def is_bank(daily_metrics):

    industry = (
        (daily_metrics.get("industry") or "")
        .upper().strip()
    )

    return "BANK" in industry


# Trailing-four-quarter totals (whole-company dollars) of the
# cash-flow fields. None if fewer than four quarters are stored.
def get_ttm_cash_flow(
    ticker
):

    records = list(
        free_cash_flow_metrics.find(
            {
                "ticker": ticker
            }
        ).sort(
            "fiscal_date",
            -1
        ).limit(4)
    )

    if len(records) < 4:
        return None

    fields = [
        "operating_cash_flow",
        "capital_expenditures",
        "free_cash_flow",
        "dividend_payout"
    ]

    return {
        field: sum(
            r.get(field) or 0
            for r in records
        )
        for field in fields
    }



def get_latest_ttm_free_cash_flow(
    ticker
):

    records = list(

        free_cash_flow_metrics.find(
            {
                "ticker": ticker
            }
        ).sort(
            "fiscal_date",
            -1
        ).limit(4)
    )

    if not records:

        return None

    values = [

        r.get(
            "free_cash_flow"
        )

        for r in records

        if r.get(
            "free_cash_flow"
        ) is not None
    ]

    return (
        sum(values)
        if values
        else None
    )

def calc_reit_payout_ratio(
    annual_dividends_paid,
    ttm_free_cash_flow,
    shares_outstanding
):
    """
    annual_dividends_paid is PER SHARE (summed from dividend_history,
    where "amount" is always a per-share dollar figure).
    ttm_free_cash_flow is TOTAL company-wide dollars (summed from
    the free_cash_flow_metrics collection, which stores whole-company
    figures). Those can't be divided directly - shares_outstanding
    converts ttm_free_cash_flow into a per-share figure first so
    both sides of the ratio are in the same units.
    """

    if (
        annual_dividends_paid is None
        or ttm_free_cash_flow is None
        or shares_outstanding is None
    ):
        return None

    if ttm_free_cash_flow <= 0:
        return None

    if shares_outstanding <= 0:
        return None

    fcf_per_share = (
        ttm_free_cash_flow /
        shares_outstanding
    )

    if fcf_per_share <= 0:
        return None

    return (
        annual_dividends_paid /
        fcf_per_share
    )

def calc_standard_payout_ratio(
    dividend_per_share,
    eps
):

    if dividend_per_share is None:
        return None

    if eps is None:
        return None

    if eps <= 0:
        return None

    return (
        dividend_per_share /
        eps
    )                    
                    
# Get the trailing twelve months of dividends paid, per share.
#
# Counts one year of payments ending at the most recent ex-dividend
# date that has already passed:
#   - Announced future payments are left out. Counting them (with a
#     window reaching back 370 days from today) caught 13 monthly
#     payments for O or 5 quarterly ones for IRM in some weeks.
#   - The year is anchored on the latest paid ex-date and is 350 days
#     long, so a payment from the same period a year earlier is left
#     out even when ex-dates drift by up to ~2 weeks year to year,
#     while monthly, quarterly, semi-annual and annual payers all get
#     exactly one year of payments.
# Returns None if nothing has been paid in the last 370 days (e.g. a
# suspended dividend).
def get_annual_dividends_paid(
    ticker
):

    now = now_local()

    paid = list(
        dividend_history.find(
            {
                "ticker": ticker,
                "validation_status": "valid",
                "ex_dividend_date": {
                    "$lte": now
                }
            }
        ).sort(
            "ex_dividend_date",
            -1
        )
    )

    if not paid:
        return None

    latest = paid[0]["ex_dividend_date"]

    if latest < now - timedelta(days=370):
        return None

    year_start = latest - timedelta(days=350)

    total = sum(
        dividend.get("amount", 0)
        for dividend in paid
        if dividend["ex_dividend_date"] > year_start
    )

    return round(
        total,
        4
    )    

# =========================================
# Overdue Dividend (suspension check)
# =========================================
# Cut detection compares payments that have arrived, so a company
# that simply stops paying never shows up as a cut. This flags a
# ticker whose next payment is well past its usual schedule:
#   - usual gap = median days between the last (up to 9) paid
#     ex-dates, so monthly, quarterly, semi-annual and annual payers
#     all work; quarterly ex-dates drift between ~77 and ~105 days
#   - overdue once 1.5x the usual gap has passed since the latest
#     paid ex-date (~137 days for quarterly, ~46 for monthly)
#   - an announced (future-dated) payment means it isn't overdue
#   - skipped when dividend_history hasn't been refreshed for this
#     ticker in OVERDUE_FRESHNESS_DAYS, so a broken Friday collector
#     doesn't look like a suspension (the weekly report flags stale
#     data separately)
# Needs at least three paid dividends to know the schedule.
#
# Returns None if not overdue, else a dict:
#   last_ex_date, usual_gap_days, days_since, expected_by

OVERDUE_GAP_MULTIPLE = 1.5
OVERDUE_FRESHNESS_DAYS = 14


def get_overdue_dividend(
    ticker,
    now=None
):

    now = now or now_local()

    records = list(
        dividend_history.find(
            {
                "ticker": ticker,
                "validation_status": "valid"
            }
        ).sort(
            "ex_dividend_date",
            -1
        ).limit(12)
    )

    if not records:
        return None

    # A declared payment that hasn't gone ex yet
    if records[0]["ex_dividend_date"] > now:
        return None

    newest_refresh = max(
        (r.get("updated_at") or r.get("created_at")
         for r in records
         if r.get("updated_at") or r.get("created_at")),
        default=None
    )

    if (
        newest_refresh is None
        or newest_refresh < now - timedelta(days=OVERDUE_FRESHNESS_DAYS)
    ):
        return None

    paid = [
        r["ex_dividend_date"]
        for r in records[:9]
    ]

    if len(paid) < 3:
        return None

    gaps = sorted(
        (paid[i] - paid[i + 1]).days
        for i in range(len(paid) - 1)
    )

    middle = len(gaps) // 2

    usual_gap = (
        gaps[middle]
        if len(gaps) % 2
        else (gaps[middle - 1] + gaps[middle]) / 2
    )

    if usual_gap <= 0:
        return None

    days_since = (now - paid[0]).days

    if days_since <= usual_gap * OVERDUE_GAP_MULTIPLE:
        return None

    return {
        "last_ex_date": paid[0],
        "usual_gap_days": usual_gap,
        "days_since": days_since,
        "expected_by": paid[0] + timedelta(days=usual_gap)
    }
