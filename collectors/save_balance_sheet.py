"""
Quarterly balance sheets, run on the second Wednesday of each month.

Shares outstanding used to come from the OVERVIEW endpoint, which went
premium on 2026-10-06; since then save_daily_metrics carried the last
OVERVIEW value forward. BALANCE_SHEET is still free and reports
commonStockSharesOutstanding for every quarter, so save_daily_metrics
now reads shares outstanding from here (newest quarter that has it).

One BALANCE_SHEET call per ticker returns ~20 years of annual and
quarterly reports, so the run costs 22 calls. Balance sheets only
change once a quarter; running monthly picks up a new quarter within
a few weeks of the filing.

Writes:
    balance_sheets   one document per ticker (replaced each run) holding
                     the cleaned annual_reports and quarterly_reports,
                     the same shape as income_statements. All fields are
                     kept (debt, equity, cash) for future checks.

Usage:

    python -m collectors.save_balance_sheet                 all tickers
    python -m collectors.save_balance_sheet ABT KO          only these
    python -m collectors.save_balance_sheet --dry-run ABT   print, save nothing
"""

from datetime import datetime
import sys
import requests
import time
import logging
from utilities.logger import setup_logger

from models.mongo import get_collection
from models.settings import get_api_key
from models.utils import safe_int, now_local
from models.api_utils import verify_database_connection
from models.api_utils import check_api_response
from models.constants import (
    STOCK_TICKERS,
    BALANCE_SHEETS_COLLECTION,
    THROTTLE_SECONDS
)

# =========================================================
# Logging
# =========================================================

setup_logger()

# =========================================================
# Command line
# =========================================================

args = sys.argv[1:]
DRY_RUN = "--dry-run" in args
requested_tickers = [a.upper() for a in args if not a.startswith("--")]
tickers = requested_tickers or STOCK_TICKERS

# =========================================
# Check Mongo DB is up
# =========================================

if not verify_database_connection():
    sys.exit(1)

# =========================================
# API Key
# =========================================

API_KEY = get_api_key()

# =========================================================
# MONGODB CONNECTION
# =========================================================

balance_sheets = get_collection(BALANCE_SHEETS_COLLECTION)

# =========================================================
# HELPERS
# =========================================================

def clean_report(report):
    """
    Alpha Vantage sends every value as a string ("None" for missing).
    Dates become datetimes, the currency stays a string, everything
    else becomes an int (or None).
    """

    cleaned = {}

    for key, value in report.items():

        if value in (None, "None", ""):
            cleaned[key] = None

        elif key == "fiscalDateEnding":
            try:
                cleaned[key] = datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                cleaned[key] = None

        elif key == "reportedCurrency":
            cleaned[key] = value

        else:
            cleaned[key] = safe_int(value)

    return cleaned


def get_balance_sheet(ticker):
    """
    Pull BALANCE_SHEET from Alpha Vantage.

    Returns the JSON dict, a status string ("LIMIT_REACHED" /
    "API_MESSAGE") if the API refused the call, or None if this one
    ticker should be skipped.
    """

    url = (
        "https://www.alphavantage.co/query"
        f"?function=BALANCE_SHEET"
        f"&symbol={ticker}"
        f"&apikey={API_KEY}"
    )

    response = requests.get(url, timeout=30)

    if response.status_code != 200:
        logging.error(f"HTTP ERROR for {ticker}: {response.status_code}")
        return None

    data = response.json()

    # check_api_response only looks at "Note" / "Information"
    if "Error Message" in data:
        logging.error(f"API ERROR for {ticker}: {data['Error Message']}")
        return None

    status = check_api_response(data)

    if status != "OK":
        return status

    if not data.get("quarterlyReports"):
        logging.warning(f"No quarterly balance sheets returned for {ticker}")
        return None

    return data


def latest_shares(quarterly_reports):
    """
    (shares, fiscal date) from the newest quarter that reports
    commonStockSharesOutstanding, or (None, None).
    """

    for report in sorted(
        (r for r in quarterly_reports if r.get("fiscalDateEnding")),
        key=lambda r: r["fiscalDateEnding"],
        reverse=True
    ):
        if report.get("commonStockSharesOutstanding"):
            return (
                report["commonStockSharesOutstanding"],
                report["fiscalDateEnding"]
            )

    return None, None


# =========================================================
# MAIN
# =========================================================

logging.info("===================================")
logging.info("STARTING BALANCE SHEET LOAD")
logging.info("===================================")

if DRY_RUN:
    logging.info("DRY RUN - nothing will be saved")

total_saved = 0

for ticker in tickers:

    logging.info(f"Processing {ticker}...")

    called_api = False

    try:

        called_api = True
        data = get_balance_sheet(ticker)

        # Any refusal (rate limit, premium message) applies to every
        # ticker, so stop rather than burn the rest of the daily calls.
        if isinstance(data, str):
            logging.error(f"Stopping script: API returned {data}")
            called_api = False
            break

        if not data:
            logging.warning(f"Skipping {ticker}")
            continue

        annual_reports = [
            clean_report(r) for r in data.get("annualReports", [])
        ]
        quarterly_reports = [
            clean_report(r) for r in data.get("quarterlyReports", [])
        ]

        shares, shares_date = latest_shares(quarterly_reports)

        logging.info(
            f"{ticker}: {len(quarterly_reports)} quarters, "
            f"shares outstanding {shares} "
            f"(quarter ended {shares_date:%Y-%m-%d})"
            if shares else
            f"{ticker}: {len(quarterly_reports)} quarters, "
            f"no shares outstanding reported"
        )

        if DRY_RUN:
            continue

        existing = balance_sheets.find_one({"ticker": ticker})

        balance_sheets.replace_one(
            {"ticker": ticker},
            {
                "ticker": ticker,
                "annual_reports": annual_reports,
                "quarterly_reports": quarterly_reports,
                "source": "alphavantage",
                "last_updated": now_local(),
                "created_at":
                    existing["created_at"]
                    if existing and "created_at" in existing
                    else now_local()
            },
            upsert=True
        )

        total_saved += 1

    except Exception as e:

        logging.error(f"ERROR processing {ticker}")

        logging.exception(e)

    finally:

        # -----------------------------------------------------
        # API THROTTLE PROTECTION (only after a real API call)
        # -----------------------------------------------------

        if called_api:
            time.sleep(THROTTLE_SECONDS)

logging.info("")
logging.info("===================================")
logging.info(f"Tickers saved: {total_saved}")
logging.info("BALANCE SHEET LOAD COMPLETE")
logging.info("===================================")
