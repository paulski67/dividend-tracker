"""
Sector allocation settings for the weekly report.

Copied from the SectorPercentage sheet of sectorPercentage.xlsx
(Oct 2026). Sector names follow that sheet, not Alpha Vantage.

TICKER_SECTORS splits each holding across sectors by weight (the
weights for one ticker add up to 1.0). It covers everything held in
the brokerage account, including funds the tracker doesn't score.
A holding missing from here is reported as "Unassigned" until it is
added.

SECTOR_TARGETS is the target range for each sector, as a fraction of
the whole account (cash included).
"""

SECTOR_TARGETS = [
    # (sector, low, high)
    ("Basic Materials", 0.03, 0.06),
    ("Consumer Cyclicals", 0.08, 0.12),
    ("Consumer Non-Cyclicals", 0.08, 0.12),
    ("Energy", 0.08, 0.12),
    ("Financials", 0.10, 0.15),
    ("Health Care", 0.10, 0.15),
    ("Industrials", 0.10, 0.15),
    ("Real Estate", 0.05, 0.08),
    ("Technology", 0.15, 0.20),
    ("Utilities", 0.05, 0.08),
    ("Communication Services", 0.03, 0.06),
]

TICKER_SECTORS = {
    "ABBV": {"Health Care": 0.8, "Consumer Non-Cyclicals": 0.2},
    "ABT": {"Health Care": 1.0},
    "ADP": {"Industrials": 0.6, "Financials": 0.2, "Technology": 0.2},
    "APD": {"Basic Materials": 1.0},
    "AWK": {"Utilities": 1.0},
    "CVX": {"Energy": 1.0},
    "HZN": {"Utilities": 1.0},  # was BKH
    "IRM": {"Real Estate": 0.75, "Technology": 0.25},
    "JNJ": {"Health Care": 1.0},
    "KO": {"Consumer Non-Cyclicals": 1.0},
    "LMT": {"Industrials": 1.0},
    "LOW": {"Consumer Cyclicals": 1.0},
    "MMM": {"Industrials": 0.75, "Basic Materials": 0.25},
    "NEE": {"Utilities": 0.7, "Energy": 0.3},
    "O": {"Real Estate": 1.0},
    "PG": {"Consumer Non-Cyclicals": 1.0},
    "PNC": {"Financials": 1.0},
    "TGT": {"Consumer Cyclicals": 1.0},
    "TROW": {"Financials": 1.0},
    "USB": {"Financials": 1.0},
    "VZ": {"Communication Services": 1.0},
    "XOM": {"Energy": 1.0},
    # Held but not on the scored watchlist
    "ANT": {"Technology": 1.0},  # software / IT services
    "SPCX": {"Technology": 1.0},
    "VGT": {"Technology": 1.0},
    "VOO": {"Technology": 1.0},  # as the spreadsheet had it
}
