"""
weekly_report.py

Builds the printable weekly report: a self-contained HTML page saved to
the folder in config.ini [report] report_dir (a Google Drive folder, so
it syncs and can be printed or read on a phone), or reports/ if unset.

    python -m analyzers.weekly_report               # write the report
    python -m analyzers.weekly_report --out DIR     # write it to DIR instead
    python -m analyzers.weekly_report --positions DIR   # read exports from DIR

Runs on Sundays after dividend_safety_analyzer and portfolio_scorecard.
Read-only: it never writes to MongoDB and never calls Alpha Vantage.

Sections:
  1. Action summary - cuts, status and score changes, new or cleared
     warnings, pipeline problems (stale data, or a step that exited with
     an error: logs/pipeline_failures.jsonl), stale positions file,
     dividend raises under min_dividend_growth several years running.
  2. Holdings - every watchlist ticker, worst score first.
  3. Payout calendar - ex-dividend and payment dates in the next 6 weeks.
  4. Sector allocation - each sector's share of the account against its
     target range ([sector_targets] / [sector_splits] in config.ini).

Position values come from the newest brokerage export
(PortfolioDownload*.csv, the "sectorPercentageDownload" view) in
[report] positions_dir. Without one, the report leaves out dollar
amounts and the sector section.
"""
import argparse
import csv
import html
import json
import logging
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from models.api_utils import verify_database_connection
from models.constants import (
    BETA_COLLECTION,
    DAILY_METRICS_COLLECTION,
    DIVIDEND_HISTORY_COLLECTION,
    FREE_CASH_FLOW_COLLECTION,
    INCOME_STATEMENTS_COLLECTION,
    STOCK_TICKERS,
    WEEKLY_SCORES_COLLECTION,
)
from models.mongo import get_collection
from models.settings import (
    get_min_dividend_growth,
    get_positions_dir,
    get_price_sheet_settings,
    get_report_dir,
    get_sector_settings,
)
from models.utils import now_local, recent_pipeline_failures, today_local
from utilities.dividend_helper import get_dividend_growth_by_year, slow_growth_streak
from utilities.logger import setup_logger

CALENDAR_DAYS = 42
OFF_HIGH_NOTE = 0.20   # mention a watchlist stock this far below its 52-week high
# Mention a ticker whose raises stayed under [thresholds] min_dividend_growth
# this many years in a row. The score only looks at the latest year, so a
# run of token raises (3M's pattern before its 2024 cut) scores like one.
SLOW_STREAK_NOTE = 2
SLOW_STREAK_YEARS = 5   # how far back to look
MIN_DIVIDEND_GROWTH = get_min_dividend_growth()
POSITIONS_STALE_DAYS = 8   # a fresh export is saved every weekend
# Written nightly by utilities.price_sheet (the Google Sheet of today's prices)
PRICE_SHEET_STATUS = Path("logs/price_sheet_status.json")
PRICE_SHEET_STALE_DAYS = 2
STATUS_ORDER = {"WARNING": 0, "CAUTION": 1, "HEALTHY": 2}
# Warnings that get their own urgent line instead of a "new warning" note
URGENT_WARNINGS = {"Dividend cut detected", "Dividend payment overdue"}
# Sector targets and splits, from [sector_targets] / [sector_splits] in config.ini
SECTOR_TARGETS, TICKER_SECTORS, SECTOR_PROBLEMS = get_sector_settings()

# What each collection is and how stale is too stale on a Sunday.
# max_age_days = schedule gap + 1 day of grace.
PIPELINE = [
    ("Income statements", "Monday", INCOME_STATEMENTS_COLLECTION, "last_updated", 8),
    ("Prices and metrics", "Tue-Thu", DAILY_METRICS_COLLECTION, "created_at", 5),
    ("Dividend history", "Friday", DIVIDEND_HISTORY_COLLECTION, "updated_at", 8),
    ("Free cash flow", "Saturday", FREE_CASH_FLOW_COLLECTION, "updated_at", 8),
    ("Safety scores", "Sunday", WEEKLY_SCORES_COLLECTION, "run_date", 8),
    ("Beta", "First Wednesday", BETA_COLLECTION, "created_at", 36),
]


# =====================================================================
# Gathering the data
# =====================================================================

def load_scores():
    """Latest and previous weekly score per watchlist ticker."""
    scores = get_collection(WEEKLY_SCORES_COLLECTION)
    rows = []
    for ticker in STOCK_TICKERS:
        last_two = list(
            scores.find({"ticker": ticker}).sort("run_date", -1).limit(2)
        )
        if not last_two:
            rows.append({"ticker": ticker, "missing": True})
            continue
        cur = last_two[0]
        prev = last_two[1] if len(last_two) > 1 else {}
        growth = get_dividend_growth_by_year(ticker, SLOW_STREAK_YEARS)
        warnings = cur.get("warnings", [])
        prev_warnings = prev.get("warnings", []) if prev else warnings
        score, prev_score = cur.get("score"), prev.get("score")
        rows.append({
            "ticker": ticker,
            "score": score,
            "change": (score - prev_score)
                      if isinstance(score, (int, float))
                      and isinstance(prev_score, (int, float)) else None,
            "status": cur.get("status"),
            "prev_status": prev.get("status"),
            "warnings": warnings,
            "new_warnings": [w for w in warnings if w not in prev_warnings],
            "cleared_warnings": [w for w in prev_warnings if w not in warnings],
            "payout_ratio": cur.get("payout_ratio"),
            "payout_method": cur.get("payout_ratio_method"),
            "dividend_yield": cur.get("dividend_yield"),
            "beta": cur.get("beta"),
            "growth_by_year": growth,
            "slow_streak": slow_growth_streak(growth, MIN_DIVIDEND_GROWTH),
            "run_date": cur.get("run_date"),
            "error": cur.get("status") == "ERROR",
        })
    # A ticker the newest analyzer run did not reach still has last
    # week's score, which is only 7 days old and so passes the
    # pipeline age check. Compare against the newest run instead.
    newest_run = max(
        (r["run_date"] for r in rows if isinstance(r.get("run_date"), datetime)),
        default=None,
    )
    for r in rows:
        when = r.get("run_date")
        r["not_rescored"] = (
            newest_run is not None and isinstance(when, datetime)
            and newest_run - when > timedelta(hours=12)
        )
    rows.sort(key=lambda r: (
        not (r.get("missing") or r.get("error")),
        r.get("score") if isinstance(r.get("score"), (int, float)) else 999,
        r["ticker"],
    ))
    return rows


def latest_prices():
    """Newest price per ticker from daily_metrics."""
    coll = get_collection(DAILY_METRICS_COLLECTION)
    prices = {}
    for ticker in STOCK_TICKERS:
        doc = coll.find_one(
            {"ticker": ticker, "price": {"$gt": 0}},
            sort=[("date", -1)],
        )
        if doc:
            prices[ticker] = doc["price"]
    return prices


def load_calendar(today):
    """Declared dividends whose ex-date or pay date falls in the window."""
    coll = get_collection(DIVIDEND_HISTORY_COLLECTION)
    end = today + timedelta(days=CALENDAR_DAYS)
    docs = coll.find({
        "ticker": {"$in": STOCK_TICKERS},
        "validation_status": {"$ne": "suspect"},
        "$or": [
            {"ex_dividend_date": {"$gte": today, "$lte": end}},
            {"payment_date": {"$gte": today, "$lte": end}},
        ],
    })
    rows = []
    for d in docs:
        ex, pay = d.get("ex_dividend_date"), d.get("payment_date")
        rows.append({
            "ticker": d["ticker"],
            "amount": d.get("amount"),
            "ex_date": ex,
            "pay_date": pay,
            # not yet ex-dividend: buying before this date still gets it
            "ex_upcoming": isinstance(ex, datetime) and ex >= today,
        })
    rows.sort(key=lambda r: (r["pay_date"] or r["ex_date"] or end, r["ticker"]))
    return rows


def pipeline_health(now):
    """One line per collection: newest write and tickers behind."""
    rows = []
    for label, schedule, name, field, max_age in PIPELINE:
        coll = get_collection(name)
        newest_by_ticker = {
            r["_id"]: r["newest"]
            for r in coll.aggregate([{"$group": {
                "_id": "$ticker",
                "newest": {"$max": {"$ifNull": [f"${field}", "$created_at"]}},
            }}])
        }
        behind = []
        newest = None
        for ticker in STOCK_TICKERS:
            when = newest_by_ticker.get(ticker)
            if not isinstance(when, datetime):
                behind.append(ticker)
                continue
            newest = when if newest is None or when > newest else newest
            if (now - when).days > max_age:
                behind.append(ticker)
        ok = newest is not None and not behind
        rows.append({
            "label": label,
            "schedule": schedule,
            "newest": newest,
            "behind": behind,
            "ok": ok,
        })
    return rows


GENERATED_RE = re.compile(r"Generated at (\w{3} \d{1,2} \d{4} \d{1,2}:\d{2} [AP]M)")


def _number(text):
    text = (text or "").strip().replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


RANGE_RE = re.compile(r"([\d.,]+)\s*-\s*([\d.,]+)")


def _range(text):
    """'190.75 - 302.98' -> (190.75, 302.98); (None, None) if missing."""
    match = RANGE_RE.search(text or "")
    if not match:
        return None, None
    low, high = _number(match.group(1)), _number(match.group(2))
    if not low or not high or high < low:
        return None, None
    return low, high


def off_high(h):
    """How far the price is below its 52-week high (0.2 = 20%), or None."""
    if not h or not h.get("high") or not h.get("price"):
        return None
    # rounded to a whole percent so the table and the summary agree
    return round(max(0.0, (h["high"] - h["price"]) / h["high"]), 2)


def parse_positions(path):
    """Read one brokerage export. Returns None if it isn't one.

    Columns are found by name, so any saved view works as long as it has
    Symbol and Value $. Optional: Qty #, Annual Dividend, Cost/Share,
    Last Price $, Est. Annual Income, 52-Week Range ("low - high").
    """
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = raw.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines)
            if line.startswith("Symbol,") and "Value $" in line
        )
    except StopIteration:
        return None

    holdings, cash, total = {}, 0.0, None
    for row in csv.DictReader(lines[start:]):
        symbol = (row.get("Symbol") or "").strip().upper()
        if not symbol:
            break
        value = _number(row.get("Value $"))
        if symbol == "CASH":
            cash = value or 0.0
        elif symbol == "TOTAL":
            total = value
        elif value is not None:
            qty = _number(row.get("Qty #"))
            annual = _number(row.get("Annual Dividend"))
            income = _number(row.get("Est. Annual Income"))
            if income is None and qty is not None:
                income = qty * (annual or 0.0)
            low, high = _range(row.get("52-Week Range"))
            holdings[symbol] = {
                "price": _number(row.get("Last Price $")),
                "low": low,
                "high": high,
                "value": value,
                "income": income,
                "shares": qty,
                "cost": qty * _number(row.get("Cost/Share"))
                        if qty is not None and _number(row.get("Cost/Share")) else None,
            }

    match = GENERATED_RE.search(raw)
    generated = (
        datetime.strptime(match.group(1), "%b %d %Y %I:%M %p")
        if match else datetime.fromtimestamp(path.stat().st_mtime)
    )
    if total is None:
        total = sum(h["value"] for h in holdings.values()) + cash
    return {
        "file": path.name,
        "generated": generated,
        "holdings": holdings,
        "cash": cash,
        "total": total,
    }


def load_positions(folder):
    """The newest brokerage export in folder, by its 'Generated at' line."""
    folder = Path(folder)
    if not folder.is_dir():
        logging.warning(f"Positions folder not found: {folder}")
        return None
    exports = []
    for path in folder.glob("PortfolioDownload*.csv"):
        try:
            parsed = parse_positions(path)
        except OSError as exc:
            logging.warning(f"Could not read {path}: {exc}")
            continue
        if parsed:
            exports.append(parsed)
    if not exports:
        logging.warning(f"No PortfolioDownload*.csv export in {folder}")
        return None
    return max(exports, key=lambda p: p["generated"])


def sector_allocation(positions):
    """Dollar value and share of the account per sector."""
    totals = {sector: 0.0 for sector, _, _ in SECTOR_TARGETS}
    unassigned = []
    for symbol, h in positions["holdings"].items():
        split = TICKER_SECTORS.get(symbol)
        if not split:
            unassigned.append(symbol)
            continue
        for sector, weight in split.items():
            totals[sector] = totals.get(sector, 0.0) + h["value"] * weight

    account = positions["total"] or 1.0
    rows = []
    for sector, low, high in SECTOR_TARGETS:
        share = totals.get(sector, 0.0) / account
        rows.append({
            "sector": sector,
            "value": totals.get(sector, 0.0),
            "share": share,
            "low": low,
            "high": high,
            "flag": "under" if share < low else "over" if share > high else "ok",
        })
    unassigned_value = sum(positions["holdings"][s]["value"] for s in unassigned)
    return rows, sorted(unassigned), unassigned_value


# =====================================================================
# Plain-language summary
# =====================================================================

def build_actions(scores, health, positions, unassigned, today):
    """Returns (urgent, notes): lists of (kind, html) sentences."""
    urgent, notes = [], []

    for r in scores:
        if r.get("missing"):
            urgent.append(("bad", f"<b>{r['ticker']}</b> has no safety score."))
            continue
        if r["error"]:
            urgent.append((
                "bad",
                f"<b>{r['ticker']}</b> could not be scored this week: "
                + _esc("; ".join(r["warnings"]) or "unknown error") + ".",
            ))
            continue
        if r["not_rescored"]:
            urgent.append((
                "warn",
                f"<b>{r['ticker']}</b> was not rescored in the latest run; "
                f"its score is from {_day(r['run_date'])}.",
            ))
        if "Dividend cut detected" in r["warnings"]:
            urgent.append((
                "bad",
                f"<b>{r['ticker']}: dividend cut detected.</b> "
                f"This is your sell signal; check the announcement.",
            ))
        if "Dividend payment overdue" in r["warnings"]:
            urgent.append((
                "bad",
                f"<b>{r['ticker']}: dividend payment overdue.</b> "
                f"No payment on its usual schedule and none announced; "
                f"check whether the dividend was suspended.",
            ))

    for r in scores:
        if r.get("missing") or r["error"]:
            continue
        t = r["ticker"]
        before, after = r.get("prev_status"), r.get("status")
        if before and after and before != after:
            # an unknown status (ERROR last week) counts as worst
            worse = STATUS_ORDER.get(after, -1) < STATUS_ORDER.get(before, -1)
            notes.append((
                "bad" if worse else "good",
                f"<b>{t}</b> moved from {_esc(before.title())} to "
                f"{_esc(after.title())} (score {r['score']}).",
            ))
        elif r["change"]:
            notes.append((
                "bad" if r["change"] < 0 else "good",
                f"<b>{t}</b> score {'fell' if r['change'] < 0 else 'rose'} "
                f"{abs(r['change'])} points to {r['score']}.",
            ))
        if r["new_warnings"]:
            notes.append((
                "bad",
                f"<b>{t}</b> new warning: "
                + _esc(", ".join(w for w in r["new_warnings"]
                                 if w not in URGENT_WARNINGS) or
                       "dividend cut or missed payment") + ".",
            ))
        if r["cleared_warnings"]:
            notes.append((
                "good",
                f"<b>{t}</b> no longer flagged: "
                + _esc(", ".join(r["cleared_warnings"])) + ".",
            ))
        streak = r["slow_streak"]
        if streak >= SLOW_STREAK_NOTE:
            raises = ", ".join(f"{g * 100:.1f}%" for g in r["growth_by_year"][:streak])
            notes.append((
                "warn",
                f"<b>{t}</b> dividend raises have been under "
                f"{MIN_DIVIDEND_GROWTH * 100:g}% for {streak} years running "
                f"({raises}, newest first). The score counts only the latest "
                f"year; token raises year after year can come before a cut.",
            ))

    for h in health:
        if h["ok"]:
            continue
        if h["newest"] is None:
            msg = f"{h['label']} has no data yet."
        else:
            n = len(h["behind"])
            who = ", ".join(h["behind"]) if n <= 5 else f"{n} of {len(STOCK_TICKERS)} tickers"
            msg = (f"{h['label']} ({h['schedule']}) is out of date for {who}; "
                   f"last update {_day(h['newest'])}.")
        urgent.append(("warn", _esc(msg) + " Scores may be using old data."))

    # Steps run_pipeline.ps1 saw exit with an error since last Sunday's
    # report (8 days back from today's midnight covers last Sunday's run).
    failed = {}
    for f in recent_pipeline_failures(days=8, now=today):
        failed.setdefault(f["step"], []).append(f["at"])
    for step, times in failed.items():
        when = ", ".join(_day(t) for t in times)
        urgent.append((
            "warn",
            f"The nightly pipeline step <b>{_esc(step)}</b> failed ({when}). "
            "See logs/pipeline.log or that night's run_pipeline log.",
        ))

    if positions is not None:
        slid = sorted(
            ((t, off_high(positions["holdings"].get(t))) for t in STOCK_TICKERS),
            key=lambda x: -(x[1] or 0),
        )
        slid = [(t, d) for t, d in slid if d is not None and d >= OFF_HIGH_NOTE]
        if slid:
            listed = ", ".join(f"<b>{t}</b> {d * 100:.0f}%" for t, d in slid)
            notes.append((
                "warn",
                f"Well below their 52-week high: {listed}. "
                "A long slide can come before a dividend cut.",
            ))

    if positions is None:
        notes.append((
            "warn",
            "No brokerage export found, so dollar amounts and sectors are left out. "
            "Save a PortfolioDownload CSV in the report folder.",
        ))
    else:
        age = (today - positions["generated"].replace(hour=0, minute=0)).days
        if age > POSITIONS_STALE_DAYS:
            notes.append((
                "warn",
                f"Position values are {age} days old "
                f"({_esc(positions['generated'].strftime('%b %d'))}). "
                "Download a fresh export for current sector percentages.",
            ))
        if unassigned:
            notes.append((
                "warn",
                f"{_esc(', '.join(unassigned))} "
                f"{'has' if len(unassigned) == 1 else 'have'} no sector yet; "
                "add to [sector_splits] in config.ini.",
            ))
        for problem in SECTOR_PROBLEMS:
            notes.append(("warn", "Sector setting skipped: " + _esc(problem) + "."))
    note = price_sheet_note(positions, today)
    if note:
        notes.append(("warn", note))
    return urgent, notes


def price_sheet_note(positions, today):
    """A sentence if the daily price sheet isn't up to date, else None."""
    if not get_price_sheet_settings()[0]:
        return None          # not set up
    try:
        status = json.loads(PRICE_SHEET_STATUS.read_text(encoding="utf-8"))
        checked = datetime.fromisoformat(status["checked_at"])
    except (OSError, ValueError, KeyError):
        return "The daily price sheet has not been updated yet; check logs/pipeline.log."
    if not status.get("ok"):
        return (f"The daily price sheet could not be updated ({_day(checked)}): "
                f"{_esc(status.get('error') or 'unknown error')}. "
                "Its share counts may be out of date.")
    if (today - checked.replace(hour=0, minute=0, second=0)).days > PRICE_SHEET_STALE_DAYS:
        return (f"The daily price sheet was last checked {_day(checked)}; "
                "the nightly update may not be running.")
    if positions and status.get("export_generated") != \
            positions["generated"].isoformat(timespec="minutes"):
        return ("The daily price sheet has shares from an older export than this report; "
                "it updates on the next nightly run.")
    return None


# =====================================================================
# HTML
# =====================================================================

def _esc(value):
    return html.escape(str(value), quote=True)


def _day(value):
    if not isinstance(value, datetime):
        return "—"
    return f"{value:%a %b} {value.day}"


def _money(value, cents=False):
    if value is None:
        return "—"
    return f"${value:,.2f}" if cents else f"${value:,.0f}"


def _pct(value, digits=1):
    if not isinstance(value, (int, float)):
        return "—"
    return f"{value * 100:.{digits}f}%"


STATUS_MARK = {"HEALTHY": "●", "CAUTION": "▲", "WARNING": "■"}

CSS = """
:root {
  --surface: #ffffff;
  --text: #0b0b0b;
  --text-2: #52514e;
  --rule: #e2e1dc;
  --navy: #13365e;
  --navy-2: #2a78d6;
  --accent-1: #2a78d6;   /* blue */
  --accent-2: #1baf7a;   /* aqua */
  --accent-3: #6250d6;   /* violet */
  --accent-4: #eb6834;   /* orange */
  --good: #0a7d0a;  --good-bg: #e4f5e4;  --good-bar: #2fa84f;
  --warn: #8a5a00;  --warn-bg: #fff0c7;  --warn-bar: #eda100;
  --bad:  #b42828;  --bad-bg:  #fde3e3;  --bad-bar:  #d03b3b;
  --band: #eceae4;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 16px; background: var(--surface); color: var(--text);
  font: 13px/1.4 "Segoe UI", system-ui, -apple-system, sans-serif;
}
main { max-width: 7.6in; margin: 0 auto; }
.masthead {
  background: linear-gradient(90deg, var(--navy), var(--navy-2));
  color: #fff; border-radius: 8px; padding: 10px 14px; margin-bottom: 10px;
}
.masthead h1 { font-size: 20px; margin: 0; }
.masthead .sub { color: #dbe7f7; margin: 2px 0 0; font-size: 12px; }
h2 {
  font-size: 14px; margin: 16px 0 6px; padding: 3px 8px;
  color: var(--navy); background: #eaf2fc; border-left: 5px solid var(--navy-2);
  border-radius: 0 4px 4px 0; text-transform: uppercase; letter-spacing: .04em;
}
.tiles { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
.tile {
  border: 1px solid var(--rule); border-top: 5px solid var(--accent-1);
  border-radius: 6px; padding: 5px 10px;
}
.tile:nth-child(2) { border-top-color: var(--accent-2); }
.tile:nth-child(3) { border-top-color: var(--accent-3); }
.tile:nth-child(4) { border-top-color: var(--accent-4); }
.tile .label { color: var(--text-2); font-size: 11px; }
.tile .value { font-size: 19px; font-weight: 700; font-variant-numeric: tabular-nums; color: var(--navy); }
.tile .note { color: var(--text-2); font-size: 11px; }
.healthbar { display: flex; gap: 2px; height: 7px; margin: 3px 0 2px; }
.healthbar span { border-radius: 2px; }
.healthbar .h { background: var(--good-bar); }
.healthbar .c { background: var(--warn-bar); }
.healthbar .w { background: var(--bad-bar); }
ul.actions { list-style: none; padding: 0; margin: 0; }
ul.actions li { padding: 3px 0 3px 22px; position: relative; }
ul.actions li::before { position: absolute; left: 2px; font-weight: 700; }
li.bad::before { content: "✖"; color: var(--bad); }
li.warn::before { content: "!"; color: var(--warn-bar); left: 6px; }
li.good::before { content: "✔"; color: var(--good); }
li.ok::before { content: "✔"; color: var(--good); }
.urgent {
  background: var(--bad-bg); border-left: 5px solid var(--bad-bar);
  border-radius: 0 6px 6px 0; padding: 4px 8px; margin-bottom: 6px;
}
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
th, td { padding: 3px 5px; text-align: left; border-bottom: 1px solid var(--rule); vertical-align: middle; }
th { font-size: 11px; color: var(--navy); font-weight: 700; border-bottom: 2px solid var(--navy-2); }
td.num, th.num { text-align: right; white-space: nowrap; }
tr { break-inside: avoid; }
tr.WARNING td { background: #fff5f5; }
tr.CAUTION td { background: #fffaeb; }
.pill {
  display: inline-block; white-space: nowrap; font-weight: 600; font-size: 11px;
  padding: 0 7px; border-radius: 9px; border: 1px solid;
}
.pill.HEALTHY { color: var(--good); background: var(--good-bg); border-color: var(--good-bar); }
.pill.CAUTION { color: var(--warn); background: var(--warn-bg); border-color: var(--warn-bar); }
.pill.WARNING { color: var(--bad); background: var(--bad-bg); border-color: var(--bad-bar); }
.score {
  display: inline-block; min-width: 30px; text-align: center; font-weight: 700;
  border-radius: 4px; padding: 0 4px; color: #fff;
}
.score.HEALTHY { background: var(--good-bar); }
.score.CAUTION { background: var(--warn-bar); color: #3b2700; }
.score.WARNING { background: var(--bad-bar); }
.warnings { font-size: 11px; color: var(--text-2); }
.up { color: var(--good); font-weight: 700; } .down { color: var(--bad); font-weight: 700; }
.muted { color: var(--text-2); }
.exsoon {
  display: inline-block; background: #e3eefc; color: var(--navy);
  border-radius: 4px; padding: 0 5px; font-weight: 600;
}
.bar { position: relative; height: 12px; min-width: 150px; }
.bar .track { position: absolute; inset: 5px 0; background: var(--rule); border-radius: 1px; }
.bar .band { position: absolute; top: 0; bottom: 0; background: var(--band); border: 1px dashed var(--text-2); }
.bar .fill { position: absolute; top: 3px; bottom: 3px; left: 0; border-radius: 0 4px 4px 0; }
.fill.ok { background: var(--accent-1); }
.fill.over, .fill.under { background: var(--warn-bar); }
.flag { white-space: nowrap; font-weight: 600; }
.flag.over, .flag.under { color: var(--warn); }
.flag.ok { color: var(--good); }
.legend { font-size: 11px; color: var(--text-2); margin-top: 4px; }
.key { display: inline-block; width: 18px; height: 8px; vertical-align: middle; margin-right: 3px; border-radius: 2px; }
td.rngcell { white-space: nowrap; }
.warnings { line-height: 1.25; }
.rng { position: relative; display: inline-block; width: 38px; height: 10px; vertical-align: middle; }
.rng-track { position: absolute; left: 0; right: 0; top: 4px; height: 2px; background: #b9c9de; border-radius: 1px; }
.rng-dot {
  position: absolute; top: 1px; width: 8px; height: 8px; margin-left: -4px;
  border-radius: 50%; background: var(--accent-1); border: 1px solid #fff;
}
.rng-dot.near, .rng-dot.far { background: var(--warn-bar); }
.rng-dot.far { background: var(--bad-bar); }
.rng-pct { display: inline-block; width: 30px; text-align: right; font-size: 11px; color: var(--text-2); }
.rng-pct.far { color: var(--bad); font-weight: 700; }
.fresh { display: grid; grid-template-columns: repeat(2, 1fr); gap: 2px 16px; }
footer { margin-top: 14px; font-size: 11px; color: var(--text-2); border-top: 1px solid var(--rule); padding-top: 4px; }
.page-break { break-before: page; }
@media (max-width: 600px) {
  .tiles { grid-template-columns: repeat(2, 1fr); }
}
@page { size: letter; margin: 0.45in; }
@media print {
  body { padding: 0; font-size: 11px; }
  main { max-width: none; }
  h2 { break-after: avoid; }
  * { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  th, td { padding-top: 2px; padding-bottom: 2px; }
  .warnings { font-size: 10px; }
  .tiles { margin-bottom: -4px; }
}
"""


def range_cell(h):
    """Tiny low-high track with a dot at today's price, plus % below the high."""
    if not h.get("high") or not h.get("price"):
        return "<span class='muted'>—</span>"
    span = h["high"] - h["low"]
    pos = 100.0 if span <= 0 else min(max((h["price"] - h["low"]) / span * 100, 0), 100)
    down = off_high(h)
    cls = "far" if down >= OFF_HIGH_NOTE else "near" if down >= 0.10 else ""
    tip = f"52-week {h['low']:.2f} - {h['high']:.2f}, now {h['price']:.2f}"
    return (f"<span class='rng' title='{_esc(tip)}'><span class='rng-track'></span>"
            f"<span class='rng-dot {cls}' style='left:{pos:.0f}%'></span></span>"
            f"<span class='rng-pct {cls}'>−{down * 100:.0f}%</span>")


def tile(label, value, note=""):
    return (f'<div class="tile"><div class="label">{_esc(label)}</div>'
            f'<div class="value">{value}</div>'
            f'<div class="note">{note}</div></div>')


def render(data):
    scores, positions = data["scores"], data["positions"]
    holdings = positions["holdings"] if positions else {}
    total = positions["total"] if positions else None
    week = data["week_of"]
    out = []
    w = out.append

    w("<!doctype html><html lang='en'><head><meta charset='utf-8'>")
    w("<meta name='viewport' content='width=device-width, initial-scale=1'>")
    w(f"<title>Dividend Report {week:%Y-%m-%d}</title><style>{CSS}</style></head><body><main>")

    # ---- header + tiles -------------------------------------------
    w("<header class='masthead'>")
    w(f"<h1>Dividend Safety Report — week of {week:%B} {week.day}, {week:%Y}</h1>")
    pos_note = (f"positions from {positions['generated']:%b} {positions['generated'].day}"
                if positions else "no positions file")
    w(f"<p class='sub'>Scores from {_day(data['scored_at'])} · "
      f"{_esc(pos_note)} · generated {_day(data['now'])} {data['now']:%I:%M %p} ET</p></header>")

    counts = {s: sum(1 for r in scores if r.get("status") == s) for s in STATUS_ORDER}
    tiles = []
    if positions:
        income = sum(h["income"] or 0 for h in holdings.values())
        tiles.append(tile("Account value", _money(total), f"incl. {_money(positions['cash'])} cash"))
        cost = sum(h["cost"] for h in holdings.values()
                   if h.get("cost") and h.get("income"))
        income_on_cost = sum(h["income"] for h in holdings.values()
                             if h.get("cost") and h.get("income"))
        yoc = f" · {_pct(income_on_cost / cost, 2)} on cost" if cost else ""
        tiles.append(tile("Est. annual income", _money(income),
                          f"{_pct(income / total if total else None, 2)} yield{yoc} · "
                          f"{_money(income / 12)}/mo"))
    healthbar = "<div class='healthbar'>" + "".join(
        f"<span class='{cls}' style='flex:{counts[s]}'></span>"
        for s, cls in (("HEALTHY", "h"), ("CAUTION", "c"), ("WARNING", "w")) if counts[s]
    ) + "</div>"
    tiles.append(tile("Watchlist safety",
                      f"{counts['HEALTHY']} / {len(scores)} healthy",
                      f"{healthbar}{counts['CAUTION']} caution · {counts['WARNING']} warning"))
    window_end = data["today"] + timedelta(days=CALENDAR_DAYS)
    paying = [c for c in data["calendar"]
              if c["pay_date"] and data["today"] <= c["pay_date"] <= window_end]
    cal_income = sum(c["income"] or 0 for c in paying)
    tiles.append(tile(f"Paying next {CALENDAR_DAYS // 7} weeks",
                      str(len(paying)),
                      f"≈ {_money(cal_income)}" if positions else "payments"))
    w(f"<div class='tiles'>{''.join(tiles)}</div>")

    # ---- action summary -------------------------------------------
    w("<h2>This week</h2>")
    urgent, notes = data["urgent"], data["notes"]
    if urgent:
        w("<div class='urgent'><ul class='actions'>")
        for kind, text in urgent:
            w(f"<li class='{kind}'>{text}</li>")
        w("</ul></div>")
    w("<ul class='actions'>")
    if not any(k == "bad" and "cut" in t for k, t in urgent):
        w("<li class='ok'>No dividend cuts detected.</li>")
    if not notes and not urgent:
        w("<li class='ok'>No score or status changes since last week, and the data pipeline is up to date.</li>")
    elif not any(k in ("bad", "good") for k, _ in notes):
        w("<li class='ok'>No score or status changes since last week.</li>")
    for kind, text in notes:
        w(f"<li class='{kind}'>{text}</li>")
    w("</ul>")

    # ---- holdings ---------------------------------------------------
    w("<h2>Holdings (worst first)</h2><div class='scroll'><table>")
    w("<tr><th>Ticker</th><th class='num'>Score</th><th class='num'>Chg</th><th>Status</th>"
      "<th class='num'>Payout</th><th class='num'>Yield</th><th class='num'>Beta</th>")
    if positions:
        w("<th class='num'>Value</th><th class='num'>% acct</th><th>52-wk range</th>")
    w("<th>Warnings</th></tr>")
    for r in scores:
        t = r["ticker"]
        if r.get("missing"):
            w(f"<tr><td><b>{t}</b></td><td colspan='9' class='muted'>no score</td></tr>")
            continue
        if r["error"]:
            w(f"<tr><td><b>{t}</b></td><td colspan='9' class='muted'>could not be scored: "
              f"{_esc('; '.join(r['warnings']))}</td></tr>")
            continue
        chg = r["change"]
        chg_html = ("<span class='muted'>—</span>" if not chg else
                    f"<span class='{'up' if chg > 0 else 'down'}'>{chg:+d}</span>")
        status = r.get("status") or ""
        payout = _pct(r["payout_ratio"], 0)
        if r["payout_method"] == "REIT_FCF" and r["payout_ratio"] is not None:
            payout += "<span class='muted'>*</span>"
        beta = f"{r['beta']:.2f}" if isinstance(r["beta"], (int, float)) else "—"
        w(f"<tr class='{_esc(status)}'><td><b>{t}</b></td>"
          f"<td class='num'><span class='score {_esc(status)}'>{r['score']}</span></td>"
          f"<td class='num'>{chg_html}</td>"
          f"<td><span class='pill {_esc(status)}'>{STATUS_MARK.get(status, '')} "
          f"{_esc(status.title())}</span></td>"
          f"<td class='num'>{payout}</td><td class='num'>{_pct(r['dividend_yield'])}</td>"
          f"<td class='num'>{beta}</td>")
        if positions:
            h = holdings.get(t)
            if h:
                w(f"<td class='num'>{_money(h['value'])}</td>"
                  f"<td class='num'>{_pct(h['value'] / total if total else None)}</td>"
                  f"<td class='rngcell'>{range_cell(h)}</td>")
            else:
                w("<td class='num muted'>not held</td><td></td><td></td>")
        labels = [
            f"{x} ({r['slow_streak']} yrs running)"
            if x == "Slow dividend growth" and r["slow_streak"] >= SLOW_STREAK_NOTE else x
            for x in r["warnings"]
        ]
        w(f"<td class='warnings'>{_esc(', '.join(labels)) or '—'}</td></tr>")
    w("</table></div>")
    w("<p class='legend'>● Healthy (85+) &nbsp; ▲ Caution (70–84) &nbsp; ■ Warning (under 70) · "
      "Payout = dividends ÷ earnings; * REITs use dividends ÷ free cash flow · "
      "Chg = score change since last week · 52-wk range: dot = today's price "
      "between the year's low and high, % = below the high.")
    others = sorted(s for s in holdings if s not in STOCK_TICKERS)
    if others:
        listed = ", ".join(f"{s} {_money(holdings[s]['value'])}" for s in others)
        w(f" Also held, not scored: {_esc(listed)}.")
    w("</p>")

    # ---- page 2: calendar -----------------------------------------
    w("<div class='page-break'></div>")
    w(f"<h2>Payout calendar — next {CALENDAR_DAYS // 7} weeks</h2>")
    if not data["calendar"]:
        w("<p class='muted'>No declared dividends in this window yet.</p>")
    else:
        w("<div class='scroll'><table><tr><th>Pay date</th><th>Ticker</th>"
          "<th class='num'>Per share</th><th>Ex-dividend</th>")
        if positions:
            w("<th class='num'>Shares</th><th class='num'>You receive</th>")
        w("</tr>")
        for c in data["calendar"]:
            ex = _day(c["ex_date"])
            if c["ex_upcoming"]:
                ex = f"<span class='exsoon'>{ex}</span> <span class='muted'>own before</span>"
            w(f"<tr><td>{_day(c['pay_date'])}</td><td><b>{c['ticker']}</b></td>"
              f"<td class='num'>{_money(c['amount'], cents=True) if c['amount'] else '—'}</td>"
              f"<td>{ex}</td>")
            if positions:
                shares = f"{c['shares']:,.1f}" if c["shares"] else "—"
                w(f"<td class='num'>{shares}</td>"
                  f"<td class='num'>{_money(c['income'], cents=True) if c['income'] else '—'}</td>")
            w("</tr>")
        w("</table></div>")
        if positions:
            w("<p class='legend'>Shares from the brokerage export (estimated from value ÷ price "
              "if missing); "
              "amounts are before tax.</p>")

    # ---- sectors ----------------------------------------------------
    if positions:
        rows, unassigned, unassigned_value = data["sectors"]
        scale = max(0.25, max(r["share"] for r in rows) * 1.1,
                    max(r["high"] for r in rows) * 1.1)
        w("<h2>Sector allocation vs target</h2><div class='scroll'><table>")
        w("<tr><th>Sector</th><th class='num'>Value</th><th class='num'>Share</th>"
          "<th class='num'>Target</th><th style='width:38%'>"
          f"0–{scale * 100:.0f}% of account</th><th>Check</th></tr>")
        for r in rows:
            left, width = r["low"] / scale * 100, (r["high"] - r["low"]) / scale * 100
            fill = min(r["share"] / scale * 100, 100)
            flag = {"ok": "✔ In range", "over": "▲ Over", "under": "▼ Under"}[r["flag"]]
            tip = (f"{r['sector']}: {_pct(r['share'])} of account, "
                   f"target {_pct(r['low'], 0)}–{_pct(r['high'], 0)}")
            w(f"<tr title='{_esc(tip)}'><td>{_esc(r['sector'])}</td>"
              f"<td class='num'>{_money(r['value'])}</td>"
              f"<td class='num'><b>{_pct(r['share'])}</b></td>"
              f"<td class='num'>{_pct(r['low'], 0)}–{_pct(r['high'], 0)}</td>"
              f"<td><div class='bar'><div class='track'></div>"
              f"<div class='band' style='left:{left:.1f}%;width:{width:.1f}%'></div>"
              f"<div class='fill {r['flag']}' style='width:{fill:.1f}%'></div></div></td>"
              f"<td class='flag {r['flag']}'>{flag}</td></tr>")
        w(f"<tr><td>Cash</td><td class='num'>{_money(positions['cash'])}</td>"
          f"<td class='num'>{_pct(positions['cash'] / total if total else None)}</td>"
          "<td></td><td></td><td></td></tr>")
        if unassigned:
            w(f"<tr><td>Unassigned ({_esc(', '.join(unassigned))})</td>"
              f"<td class='num'>{_money(unassigned_value)}</td>"
              f"<td class='num'>{_pct(unassigned_value / total if total else None)}</td>"
              "<td></td><td></td><td class='flag over'>! Add sector</td></tr>")
        w("</table></div>")
        w("<p class='legend'><span class='key' style='background:var(--accent-1)'></span>in range "
          "&nbsp; <span class='key' style='background:var(--warn-bar)'></span>outside range "
          "&nbsp; <span class='key' style='background:var(--band);border:1px dashed var(--text-2)'></span>"
          "target range · Split holdings (e.g. ABBV 80% Health Care / 20% Consumer Non-Cyclicals) "
          f"are set in config.ini · Source: {_esc(positions['file'])}, "
          f"generated {positions['generated']:%b} {positions['generated'].day}.</p>")

    # ---- footer -----------------------------------------------------
    w("<h2>Data freshness</h2><div class='fresh'>")
    for h in data["health"]:
        check = ("<span class='flag ok'>✔</span>" if h["ok"] else
                 f"<span class='flag over'>! {len(h['behind'])} behind</span>")
        w(f"<div>{check} <b>{_esc(h['label'])}</b> "
          f"<span class='muted'>({_esc(h['schedule'])}) last {_day(h['newest'])}</span></div>")
    w("</div>")
    w("<footer>Score starts at 100 with deductions for each warning. "
      "A dividend cut is the sell signal. Built by analyzers/weekly_report.py.</footer>")
    w("</main></body></html>")
    return "\n".join(out)


# =====================================================================
# Main
# =====================================================================

def main():
    parser = argparse.ArgumentParser(description="Write the weekly HTML report.")
    parser.add_argument("--out", help="folder to write to (default: [report] report_dir)")
    parser.add_argument("--positions",
                        help="folder holding PortfolioDownload*.csv (default: [report] positions_dir)")
    args = parser.parse_args()

    setup_logger()
    logging.info("===================================")
    logging.info("WEEKLY REPORT")
    logging.info("===================================")

    if not verify_database_connection():
        sys.exit(1)

    now, today = now_local(), today_local()
    scores = load_scores()
    scored_at = max((r["run_date"] for r in scores if r.get("run_date")), default=None)
    week_of = scored_at or now

    for problem in SECTOR_PROBLEMS:
        logging.warning(f"Sector setting skipped: {problem}")

    positions = load_positions(args.positions or get_positions_dir())
    if positions:
        logging.info(f"Positions: {positions['file']} "
                     f"(generated {positions['generated']:%Y-%m-%d %H:%M})")

    prices = latest_prices()
    calendar = load_calendar(today)
    for c in calendar:
        h = positions["holdings"].get(c["ticker"]) if positions else None
        price = prices.get(c["ticker"])
        if h and h.get("shares"):
            c["shares"] = h["shares"]          # exact, from the export
        else:
            c["shares"] = h["value"] / price if h and price else None
        c["income"] = c["shares"] * c["amount"] if c["shares"] and c["amount"] else None

    sectors = sector_allocation(positions) if positions else None
    health = pipeline_health(now)
    urgent, notes = build_actions(
        scores, health, positions, sectors[1] if sectors else [], today
    )

    page = render({
        "now": now,
        "today": today,
        "week_of": week_of,
        "scored_at": scored_at,
        "scores": scores,
        "positions": positions,
        "calendar": calendar,
        "sectors": sectors,
        "health": health,
        "urgent": urgent,
        "notes": notes,
    })

    out_dir = Path(args.out or get_report_dir())
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"dividend_report_{week_of:%Y-%m-%d}.html"
        out_file.write_text(page, encoding="utf-8")
    except OSError as exc:
        logging.error(f"Could not write the report to {out_dir}: {exc} "
                      "(is Google Drive running?)")
        sys.exit(1)

    logging.info(f"Report written to {out_file}")
    logging.info("WEEKLY REPORT COMPLETE")


if __name__ == "__main__":
    main()
