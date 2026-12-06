# Mongo collections

DAILY_METRICS_COLLECTION = "daily_metrics"

DIVIDEND_HISTORY_COLLECTION = "dividend_history"

INCOME_STATEMENTS_COLLECTION = "income_statements"

FREE_CASH_FLOW_COLLECTION = "free_cash_flow_metrics"

DIVIDEND_ANALYSIS_COLLECTION = "dividend_analysis"

WEEKLY_SCORES_COLLECTION = "weekly_scores"

PORTFOLIO_SCORECARD_COLLECTION = "portfolio_scorecards"

MONTHLY_PRICES_COLLECTION = "monthly_prices"

BETA_COLLECTION = "beta_history"

BALANCE_SHEETS_COLLECTION = "balance_sheets"


# Report names

WEEKLY_REPORT_FILE = "weekly_report.txt"


# Status values

STATUS_GROWING = "GROWING"

STATUS_STABLE = "STABLE"

STATUS_FROZEN = "FROZEN"

STATUS_CUT = "CUT"

# common parameters

THROTTLE_SECONDS = 15

# Stand-in for "the market" when calculating beta (S&P 500 ETF)
MARKET_TICKER = "SPY"

STOCK_TICKERS = [
    "ABBV",
    "ABT",
    "ADP",
    "APD",
    "AWK",
    "CVX",
    "HZN",  # was BKH until the Nov 2026 merger; records relabeled
    "IRM",
    "JNJ",
    "KO",
    "LOW",
    "LMT",
    "MMM",
    "NEE",
    "O",
    "PG",
    "PNC",
    "TGT",
    "TROW",
    "USB",
    "VZ",
    "XOM"
]


# Sector and industry per ticker (Alpha Vantage's names, as OVERVIEW
# last reported them before it went premium). save_daily_metrics writes
# these into every document; is_reit() looks for "REIT" in the industry
# and is_bank() for "BANK", so a new ticker must be added here to get
# REIT or bank treatment. A ticker missing here falls back to the
# values carried forward in daily_metrics.
TICKER_PROFILES = {
    # ticker: (sector, industry)
    "ABBV": ("HEALTHCARE", "DRUG MANUFACTURERS - GENERAL"),
    "ABT": ("HEALTHCARE", "MEDICAL DEVICES"),
    "ADP": ("TECHNOLOGY", "SOFTWARE - APPLICATION"),
    "APD": ("BASIC MATERIALS", "SPECIALTY CHEMICALS"),
    "AWK": ("UTILITIES", "UTILITIES - REGULATED WATER"),
    "CVX": ("ENERGY", "OIL & GAS INTEGRATED"),
    "HZN": ("UTILITIES", "UTILITIES - REGULATED GAS"),
    "IRM": ("REAL ESTATE", "REIT - SPECIALTY"),
    "JNJ": ("HEALTHCARE", "DRUG MANUFACTURERS - GENERAL"),
    "KO": ("CONSUMER DEFENSIVE", "BEVERAGES - NON-ALCOHOLIC"),
    "LOW": ("CONSUMER CYCLICAL", "HOME IMPROVEMENT RETAIL"),
    "LMT": ("INDUSTRIALS", "AEROSPACE & DEFENSE"),
    "MMM": ("INDUSTRIALS", "CONGLOMERATES"),
    "NEE": ("UTILITIES", "UTILITIES - REGULATED ELECTRIC"),
    "O": ("REAL ESTATE", "REIT - RETAIL"),
    "PG": ("CONSUMER DEFENSIVE", "HOUSEHOLD & PERSONAL PRODUCTS"),
    "PNC": ("FINANCIAL SERVICES", "BANKS - REGIONAL"),
    "TGT": ("CONSUMER DEFENSIVE", "DISCOUNT STORES"),
    "TROW": ("FINANCIAL SERVICES", "ASSET MANAGEMENT"),
    "USB": ("FINANCIAL SERVICES", "BANKS - REGIONAL"),
    "VZ": ("COMMUNICATION SERVICES", "TELECOM SERVICES"),
    "XOM": ("ENERGY", "OIL & GAS INTEGRATED"),
}
