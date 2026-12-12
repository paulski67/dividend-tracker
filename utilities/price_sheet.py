"""Daily price sheet: rewrite the Google Sheet that shows the portfolio
at today's prices.

The sheet's prices come from GOOGLEFINANCE formulas, so they update by
themselves during the day. This script supplies what Google can't know:
shares, cost basis and cash, from the newest brokerage export
(PortfolioDownload*.csv in [report] positions_dir, read the same way as
the weekly report). It rewrites the whole tab each time - values,
formulas and formatting in one atomic request - so a buy or a sale just
changes the number of rows.

Runs nightly from run_pipeline.ps1. It does nothing when the newest
export is the one already written (see STATUS_FILE); --force rewrites
anyway. Needs [price_sheet] spreadsheet_id and key_file in
config/secrets.ini (a Google service-account key the sheet is shared
with); without them it logs a note and exits 0.

The result is saved to STATUS_FILE, which the weekly report reads to
say whether the sheet is current.

Run from the project root:
    .venv\\Scripts\\python.exe -m utilities.price_sheet
    .venv\\Scripts\\python.exe -m utilities.price_sheet --force
"""

import argparse
import json
import logging
import sys
from pathlib import Path

from analyzers.weekly_report import PRICE_SHEET_STATUS as STATUS_FILE, load_positions
from models.settings import get_positions_dir, get_price_sheet_settings
from models.utils import now_local
from utilities.logger import setup_logger

TAB = "Portfolio"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"
TIMEOUT = 60         # seconds per API call: a hung call must not stall the pipeline
CLEAR_ROWS = 200     # rows wiped before each rewrite
CLEAR_COLS = 26
FIRST = 7            # first holding row (1-based); row 6 is the header

HEADERS = ["Ticker", "Shares", "Price", "Change ($/sh)", "Change %", "Value",
           "Day change ($)", "Cost basis", "Gain/loss ($)", "Gain/loss %",
           "52-wk high", "Below high"]

MONEY = '$#,##0.00;($#,##0.00);"-"'
PCT2 = '0.00%;(0.00%);"-"'
PCT1 = '0.0%;(0.0%);"-"'
BLUE = {"red": 0, "green": 0, "blue": 1}
RED = {"red": 0.75, "green": 0, "blue": 0}
GREEN = {"red": 0, "green": 0.5, "blue": 0}
GREY = {"red": 0.749, "green": 0.749, "blue": 0.749}


def stamp(generated):
    """'Dec 11 2026 9:25 PM' - the export's own 'Generated at' style."""
    return f"{generated:%b} {generated.day} {generated.year} {generated:%I:%M %p}".replace(" 0", " ")


# ---------------------------------------------------------------------
# Building the tab
# ---------------------------------------------------------------------

def table(positions):
    """The tab's contents, row by row (1-based row r is rows[r-1])."""
    holdings = sorted(positions["holdings"].items())
    last = FIRST + len(holdings) - 1
    cash_row, total_row = last + 1, last + 2

    rows = [
        ["Portfolio value at today's prices"],
        ["Total value", f"=F{total_row}", None, "Last trade",
         f'=GOOGLEFINANCE("{holdings[0][0]}","tradetime")'],
        ["Change today", f"=G{total_row}",
         f"=IF(F{total_row}-G{total_row}=0,0,G{total_row}/(F{total_row}-G{total_row}))"],
        ["Prices from Google Finance, delayed up to 20 minutes. Blue cells come "
         f"from the brokerage export generated {stamp(positions['generated'])}; "
         "the nightly pipeline updates them when a newer export is saved."],
        [],
        HEADERS,
    ]
    for i, (symbol, h) in enumerate(holdings):
        r = FIRST + i
        cost = round(h["cost"], 2) if h.get("cost") is not None else None
        rows.append([
            symbol, h["shares"],
            f'=GOOGLEFINANCE(A{r},"price")', f'=GOOGLEFINANCE(A{r},"change")',
            f'=GOOGLEFINANCE(A{r},"changepct")/100', f"=B{r}*C{r}", f"=B{r}*D{r}",
            cost, f"=F{r}-H{r}", f"=IF(H{r}=0,0,I{r}/H{r})",
            f'=GOOGLEFINANCE(A{r},"high52")', f"=IF(K{r}=0,0,1-C{r}/K{r})",
        ])
    rows.append(["Cash", None, None, None, None, round(positions["cash"], 2)])
    rows.append(["Total", None, None, None, None,
                 f"=SUM(F{FIRST}:F{cash_row})", f"=SUM(G{FIRST}:G{last})",
                 f"=SUM(H{FIRST}:H{last})", f"=SUM(I{FIRST}:I{last})",
                 f"=IF(H{total_row}=0,0,I{total_row}/H{total_row})"])
    return rows, last


def _cell(value):
    if value is None:
        return {}
    if isinstance(value, str):
        key = "formulaValue" if value.startswith("=") else "stringValue"
        return {"userEnteredValue": {key: value}}
    return {"userEnteredValue": {"numberValue": value}}


def _grid(sid, r1, r2, c1, c2):
    """1-based inclusive rows/columns -> 0-based exclusive grid range."""
    return {"sheetId": sid, "startRowIndex": r1 - 1, "endRowIndex": r2,
            "startColumnIndex": c1 - 1, "endColumnIndex": c2}


def _fmt(sid, r1, r2, c1, c2, **f):
    """repeatCell for one block. Keys: number, bold, italic, size, fg, bg,
    font, align, wrap."""
    fmt, fields, text = {}, [], {}
    if "number" in f:
        kind = "DATE_TIME" if "mmm" in f["number"] else "NUMBER"
        fmt["numberFormat"] = {"type": kind, "pattern": f["number"]}
        fields.append("numberFormat")
    for key, api in (("bold", "bold"), ("italic", "italic"),
                     ("size", "fontSize"), ("font", "fontFamily"),
                     ("fg", "foregroundColor")):
        if key in f:
            text[api] = f[key]
            fields.append(f"textFormat.{api}")
    if text:
        fmt["textFormat"] = text
    if "bg" in f:
        fmt["backgroundColor"] = f["bg"]
        fields.append("backgroundColor")
    if "align" in f:
        fmt["horizontalAlignment"] = f["align"]
        fields.append("horizontalAlignment")
    if "wrap" in f:
        fmt["wrapStrategy"] = "WRAP"
        fields.append("wrapStrategy")
    return {"repeatCell": {
        "range": _grid(sid, r1, r2, c1, c2),
        "cell": {"userEnteredFormat": fmt},
        "fields": ",".join("userEnteredFormat." + x for x in fields),
    }}


def requests_for(sid, rows, last, old_rules):
    """One batchUpdate that wipes the tab and writes it again."""
    cash_row, total_row = last + 1, last + 2
    ncol = len(HEADERS)
    reqs = [{"deleteConditionalFormatRule": {"sheetId": sid, "index": 0}}
            for _ in range(old_rules)]
    reqs += [
        {"unmergeCells": {"range": _grid(sid, 1, CLEAR_ROWS, 1, CLEAR_COLS)}},
        {"updateCells": {"range": _grid(sid, 1, CLEAR_ROWS, 1, CLEAR_COLS),
                         "fields": "userEnteredValue,userEnteredFormat,note"}},
        {"updateBorders": {"range": _grid(sid, 1, CLEAR_ROWS, 1, CLEAR_COLS),
                           **{side: {"style": "NONE"} for side in
                              ("top", "bottom", "left", "right",
                               "innerHorizontal", "innerVertical")}}},
        {"updateCells": {"start": {"sheetId": sid, "rowIndex": 0, "columnIndex": 0},
                         "rows": [{"values": [_cell(v) for v in row]} for row in rows],
                         "fields": "userEnteredValue"}},
        _fmt(sid, 1, total_row, 1, ncol, font="Arial", size=10),
        _fmt(sid, 1, 1, 1, 1, bold=True, size=14),
        _fmt(sid, 2, 3, 1, 1, bold=True),
        _fmt(sid, 2, 2, 4, 4, bold=True),
        _fmt(sid, 2, 3, 2, 2, bold=True, size=12, number=MONEY),
        _fmt(sid, 3, 3, 3, 3, bold=True, size=12, number=PCT2),
        _fmt(sid, 2, 2, 5, 5, number="ddd mmm d, h:mm am/pm"),
        _fmt(sid, 4, 4, 1, 1, italic=True,
             fg={"red": 0.349, "green": 0.349, "blue": 0.349}),
        _fmt(sid, 6, 6, 1, ncol, bold=True, fg={"red": 1, "green": 1, "blue": 1},
             bg={"red": 0.1216, "green": 0.2196, "blue": 0.3922},
             align="CENTER", wrap=True),
        _fmt(sid, FIRST, last, 2, 2, fg=BLUE, number="#,##0.000"),
        _fmt(sid, FIRST, last, 8, 8, fg=BLUE),
        _fmt(sid, cash_row, cash_row, 6, 6, fg=BLUE),
        _fmt(sid, FIRST, last, 3, 4, number=MONEY),
        _fmt(sid, FIRST, last, 11, 11, number=MONEY),
        _fmt(sid, FIRST, total_row, 5, 5, number=PCT2),
        _fmt(sid, FIRST, total_row, 10, 10, number=PCT1),
        _fmt(sid, FIRST, last, 12, 12, number=PCT1),
        _fmt(sid, FIRST, total_row, 6, 9, number=MONEY),
        _fmt(sid, total_row, total_row, 1, ncol, bold=True,
             bg={"red": 0.851, "green": 0.882, "blue": 0.949}),
        {"updateBorders": {"range": _grid(sid, 6, total_row, 1, ncol),
                           **{side: {"style": "SOLID", "color": GREY} for side in
                              ("top", "bottom", "left", "right",
                               "innerHorizontal", "innerVertical")}}},
        {"updateSheetProperties": {
            "properties": {"sheetId": sid, "title": TAB,
                           "gridProperties": {"frozenRowCount": 6,
                                              "frozenColumnCount": 1}},
            "fields": "title,gridProperties.frozenRowCount,"
                      "gridProperties.frozenColumnCount"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "COLUMNS",
                      "startIndex": 0, "endIndex": 1},
            "properties": {"pixelSize": 90}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "COLUMNS",
                      "startIndex": 1, "endIndex": ncol},
            "properties": {"pixelSize": 105}, "fields": "pixelSize"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "ROWS",
                      "startIndex": 5, "endIndex": 6},
            "properties": {"pixelSize": 36}, "fields": "pixelSize"}},
    ]
    # Red for losses, green for gains: per-share and % change, day change,
    # total gain/loss, and the summary line at the top.
    changes = [_grid(sid, FIRST, total_row, 4, 5), _grid(sid, FIRST, total_row, 7, 7),
               _grid(sid, FIRST, total_row, 9, 10), _grid(sid, 3, 3, 2, 3)]
    for i, (test, color) in enumerate((("NUMBER_LESS", RED), ("NUMBER_GREATER", GREEN))):
        reqs.append({"addConditionalFormatRule": {"index": i, "rule": {
            "ranges": changes,
            "booleanRule": {
                "condition": {"type": test, "values": [{"userEnteredValue": "0"}]},
                "format": {"textFormat": {"foregroundColor": color}}},
        }}})
    return reqs


# ---------------------------------------------------------------------
# Google API
# ---------------------------------------------------------------------

def session(key_file):
    # imported here so the rest of the pipeline doesn't need google-auth
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    creds = service_account.Credentials.from_service_account_file(key_file, scopes=SCOPES)
    return AuthorizedSession(creds)


def _check(resp, what):
    if resp.status_code != 200:
        try:
            message = resp.json()["error"]["message"]
        except (ValueError, KeyError):
            message = resp.text[:300]
        hint = (" (is the sheet shared with the service account as an editor?)"
                if resp.status_code in (403, 404) else "")
        raise RuntimeError(f"{what} failed: HTTP {resp.status_code} {message}{hint}")
    return resp.json()


def find_tab(api, sheet_id):
    """(sheetId, number of conditional format rules) of the Portfolio tab,
    or of the first tab if there's none by that name."""
    meta = _check(api.get(f"{API}/{sheet_id}", params={
        "fields": "sheets(properties(sheetId,title),conditionalFormats)"}, timeout=TIMEOUT),
        "Reading the sheet")
    tabs = meta.get("sheets", [])
    tab = next((t for t in tabs if t["properties"]["title"] == TAB), tabs[0])
    return tab["properties"]["sheetId"], len(tab.get("conditionalFormats", []))


# ---------------------------------------------------------------------
# Status file
# ---------------------------------------------------------------------

def read_status():
    try:
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_status(ok, generated=None, error=None, previous=None):
    status = {
        "ok": ok,
        "checked_at": now_local().isoformat(timespec="seconds"),
        # the export the sheet holds now: this one on success, otherwise
        # whatever the last successful run wrote
        "export_generated": (generated.isoformat(timespec="minutes") if ok and generated
                             else (previous or {}).get("export_generated")),
        "error": error,
    }
    STATUS_FILE.parent.mkdir(exist_ok=True)
    STATUS_FILE.write_text(json.dumps(status, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Update the daily price sheet.")
    parser.add_argument("--force", action="store_true",
                        help="rewrite even if the sheet already has the newest export")
    args = parser.parse_args()

    setup_logger()
    logging.info("===================================")
    logging.info("DAILY PRICE SHEET")
    logging.info("===================================")

    sheet_id, key_file = get_price_sheet_settings()
    if not sheet_id or not key_file:
        logging.info("No [price_sheet] spreadsheet_id/key_file in secrets.ini; skipped.")
        return

    previous = read_status()
    positions = load_positions(get_positions_dir())
    if not positions or not positions["holdings"]:
        write_status(False, error="no brokerage export found", previous=previous)
        logging.error("No brokerage export to update the price sheet from.")
        sys.exit(1)

    generated = positions["generated"].isoformat(timespec="minutes")
    if (not args.force and previous and previous.get("ok")
            and previous.get("export_generated") == generated):
        logging.info(f"Price sheet already has {positions['file']} "
                     f"(generated {stamp(positions['generated'])}); nothing to do.")
        write_status(True, positions["generated"])
        return

    try:
        if not Path(key_file).is_file():
            raise RuntimeError(f"key file not found: {key_file}")
        api = session(key_file)
        sid, old_rules = find_tab(api, sheet_id)
        rows, last = table(positions)
        _check(api.post(f"{API}/{sheet_id}:batchUpdate",
                        json={"requests": requests_for(sid, rows, last, old_rules)},
                        timeout=TIMEOUT),
               "Writing the sheet")
    except Exception as exc:
        write_status(False, error=str(exc), previous=previous)
        logging.error(f"Price sheet not updated: {exc}")
        sys.exit(1)

    write_status(True, positions["generated"])
    logging.info(f"Price sheet updated from {positions['file']} "
                 f"(generated {stamp(positions['generated'])}): "
                 f"{len(positions['holdings'])} holdings, cash {positions['cash']:,.2f}")
    logging.info("DAILY PRICE SHEET COMPLETE")


if __name__ == "__main__":
    main()
