"""Daily price sheet: rewrite the Google Sheet that shows the portfolio
at today's prices.

The sheet's prices come from GOOGLEFINANCE formulas, so they update by
themselves during the day. This script supplies what Google can't know:
shares, cost basis and cash, from the newest brokerage export
(PortfolioDownload*.csv in [report] positions_dir, read the same way as
the weekly report). It rewrites the whole tab each time - values,
formulas and formatting in one atomic request - so a buy or a sale just
changes the number of rows.

Only stock rows sit below the frozen header; cash and the totals are in
the summary block above it, so "Sort sheet" on any column can't break a
total. Runs nightly from run_pipeline.ps1 and rewrites every time, which
also puts back anything changed by hand during the day (sorting, hidden
rows, a filter, deleted rows). The chart tabs in CHARTS are deleted and
built again each night too: bar charts per holding of today's change
("daily") and of total value ("total"), green or red by sign. Needs [price_sheet] spreadsheet_id and key_file in
config/secrets.ini (a Google service-account key the sheet is shared
with); without them it logs a note and exits 0.

The result is saved to STATUS_FILE, which the weekly report reads to
say whether the sheet is current.

Run from the project root:
    .venv\\Scripts\\python.exe -m utilities.price_sheet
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

# Chart tabs, in tab order after Portfolio. Each one charts `bar` (a
# Portfolio column) per holding, sorted largest first, green or red by the
# sign of `sign` (another Portfolio column). sheet_id and chart_id are
# fixed so a tab can be deleted and rebuilt in one batch, and the second
# request (see chart_requests) can find its chart. Old names are matched
# by sheet_id, so renaming a tab here just renames it in the sheet.
CHARTS = [
    {"tab": "daily", "sheet_id": 1002, "chart_id": 2002,
     "bar": ("G", "Day change ($)"), "sign": ("E", "Change %"),
     "groups": ("Up today", "Down today"),
     "money": '$#,##0.00;($#,##0.00);"-"', "sign_format": '0.00%;(0.00%);"-"',
     "title": "Today's Change by Holding",
     "subtitle": "Change since yesterday's close. Green: up. Red: down.",
     "axis": "Day change ($)"},
    {"tab": "total", "sheet_id": 1001, "chart_id": 2001,
     "bar": ("F", "Value"), "sign": ("I", "Gain/loss ($)"),
     "groups": ("Gaining", "Losing"),
     "money": '$#,##0;($#,##0);"-"', "sign_format": '$#,##0;($#,##0);"-"',
     "title": "Portfolio Value by Holding & Gain/Loss Status",
     "subtitle": "Green: at a gain. Red: at a loss.",
     "axis": "Value ($)"},
]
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
    """The tab's contents, row by row (1-based row r is rows[r-1]).

    Rows 1-5 are the summary (frozen with the header in row 6); stock rows
    start at FIRST and nothing else is below them, so sorting can't move a
    total. The sums use open ranges (F7:F) so they don't care about order.
    """
    holdings = sorted(positions["holdings"].items())
    last = FIRST + len(holdings) - 1
    f = FIRST
    rows = [
        ["Portfolio value at today's prices"],
        ["Total value", f"=SUM(F{f}:F)+B4", None,
         "Cost basis", f"=SUM(H{f}:H)", None,
         "Last trade", f'=GOOGLEFINANCE("{holdings[0][0]}","tradetime")'],
        ["Change today", f"=SUM(G{f}:G)", "=IF(B2-B3=0,0,B3/(B2-B3))",
         "Gain/loss", f"=SUM(I{f}:I)", "=IF(E2=0,0,E3/E2)"],
        ["Cash", round(positions["cash"], 2)],
        ["Prices from Google Finance, delayed up to 20 minutes. Blue cells come "
         f"from the brokerage export generated {stamp(positions['generated'])}. "
         "Sort freely: the pipeline rewrites this sheet every night."],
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


def requests_for(sid, rows, last, tab):
    """One batchUpdate that wipes the tab and writes it again.

    tab is find_tab()'s description of the tab as it is now, so anything
    done by hand during the day can be undone: conditional-format rules,
    a filter, hidden rows/columns, rows or columns deleted below the size
    this rewrite clears.
    """
    ncol = len(HEADERS)
    reqs = []
    if tab["rows"] < CLEAR_ROWS:
        reqs.append({"appendDimension": {"sheetId": sid, "dimension": "ROWS",
                                         "length": CLEAR_ROWS - tab["rows"]}})
    if tab["cols"] < CLEAR_COLS:
        reqs.append({"appendDimension": {"sheetId": sid, "dimension": "COLUMNS",
                                         "length": CLEAR_COLS - tab["cols"]}})
    if tab["filter"]:
        reqs.append({"clearBasicFilter": {"sheetId": sid}})
    reqs += [{"deleteConditionalFormatRule": {"sheetId": sid, "index": 0}}
             for _ in range(tab["rules"])]
    everything = _grid(sid, 1, CLEAR_ROWS, 1, CLEAR_COLS)
    reqs += [
        {"unmergeCells": {"range": everything}},
        {"updateCells": {"range": everything,
                         "fields": "userEnteredValue,userEnteredFormat,note"}},
        {"updateBorders": {"range": everything,
                           **{side: {"style": "NONE"} for side in
                              ("top", "bottom", "left", "right",
                               "innerHorizontal", "innerVertical")}}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "ROWS",
                      "startIndex": 0, "endIndex": CLEAR_ROWS},
            "properties": {"hiddenByUser": False, "pixelSize": 21},
            "fields": "hiddenByUser,pixelSize"}},
        {"updateDimensionProperties": {
            "range": {"sheetId": sid, "dimension": "COLUMNS",
                      "startIndex": 0, "endIndex": CLEAR_COLS},
            "properties": {"hiddenByUser": False, "pixelSize": 100},
            "fields": "hiddenByUser,pixelSize"}},
        {"updateCells": {"start": {"sheetId": sid, "rowIndex": 0, "columnIndex": 0},
                         "rows": [{"values": [_cell(v) for v in row]} for row in rows],
                         "fields": "userEnteredValue"}},
        _fmt(sid, 1, last, 1, ncol, font="Arial", size=10),
        # summary block
        _fmt(sid, 1, 1, 1, 1, bold=True, size=14),
        _fmt(sid, 2, 4, 1, 1, bold=True),
        _fmt(sid, 2, 3, 4, 4, bold=True),
        _fmt(sid, 2, 2, 7, 7, bold=True),
        _fmt(sid, 2, 3, 2, 2, bold=True, size=12, number=MONEY),
        _fmt(sid, 3, 3, 3, 3, bold=True, size=12, number=PCT2),
        _fmt(sid, 2, 3, 5, 5, bold=True, size=12, number=MONEY),
        _fmt(sid, 3, 3, 6, 6, bold=True, size=12, number=PCT1),
        _fmt(sid, 4, 4, 2, 2, fg=BLUE, number=MONEY),
        _fmt(sid, 2, 2, 8, 8, number="ddd mmm d, h:mm am/pm"),
        _fmt(sid, 5, 5, 1, 1, italic=True,
             fg={"red": 0.349, "green": 0.349, "blue": 0.349}),
        # header and stock rows
        _fmt(sid, 6, 6, 1, ncol, bold=True, fg={"red": 1, "green": 1, "blue": 1},
             bg={"red": 0.1216, "green": 0.2196, "blue": 0.3922},
             align="CENTER", wrap=True),
        _fmt(sid, FIRST, last, 2, 2, fg=BLUE, number="#,##0.000"),
        _fmt(sid, FIRST, last, 8, 8, fg=BLUE),
        _fmt(sid, FIRST, last, 3, 4, number=MONEY),
        _fmt(sid, FIRST, last, 11, 11, number=MONEY),
        _fmt(sid, FIRST, last, 5, 5, number=PCT2),
        _fmt(sid, FIRST, last, 10, 10, number=PCT1),
        _fmt(sid, FIRST, last, 12, 12, number=PCT1),
        _fmt(sid, FIRST, last, 6, 9, number=MONEY),
        {"updateBorders": {"range": _grid(sid, 6, last, 1, ncol),
                           **{side: {"style": "SOLID", "color": GREY} for side in
                              ("top", "bottom", "left", "right",
                               "innerHorizontal", "innerVertical")}}},
        {"updateSheetProperties": {
            "properties": {"sheetId": sid, "title": TAB, "index": 0, "hidden": False,
                           "gridProperties": {"frozenRowCount": 6,
                                              "frozenColumnCount": 1}},
            "fields": "title,index,hidden,gridProperties.frozenRowCount,"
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
    # total gain/loss, and the two change figures in the summary.
    changes = [_grid(sid, FIRST, last, 4, 5), _grid(sid, FIRST, last, 7, 7),
               _grid(sid, FIRST, last, 9, 10), _grid(sid, 3, 3, 2, 3),
               _grid(sid, 3, 3, 5, 6)]
    for i, (test, color) in enumerate((("NUMBER_LESS", RED), ("NUMBER_GREATER", GREEN))):
        reqs.append({"addConditionalFormatRule": {"index": i, "rule": {
            "ranges": changes,
            "booleanRule": {
                "condition": {"type": test, "values": [{"userEnteredValue": "0"}]},
                "format": {"textFormat": {"foregroundColor": color}}},
        }}})
    return reqs


def chart_requests(c, n, index):
    """Build one chart tab (main deletes the old ones first). Returns
    (requests, style): style is a second request to send afterwards.

    c is an entry of CHARTS, n the number of holdings (it sizes the chart
    range), index the tab's position.

    Sheets can't color one bar by another column, so a small table on the
    tab sorts the holdings (formulas over the Portfolio tab, so it doesn't
    matter how that tab is sorted) and splits each bar's amount into a
    positive and a negative column. Stacked, those two series give each
    bar one color. The table's columns are hidden; the chart is set to
    plot hidden data, which Sheets otherwise skips.
    """
    s, ncol = c["sheet_id"], 5
    p = f"'{TAB}'!"
    (bar_col, bar_name), (sign_col, sign_name) = c["bar"], c["sign"]
    up, down = c["groups"]
    rows = [
        ["Ticker", bar_name, sign_name, up, down],
        [f"=SORT(FILTER({{{p}A{FIRST}:A,{p}{bar_col}{FIRST}:{bar_col},"
         f"{p}{sign_col}{FIRST}:{sign_col}}},{p}A{FIRST}:A<>\"\"),2,FALSE)", None, None,
         '=ARRAYFORMULA(IF(A2:A="",,IF(C2:C>=0,B2:B,)))',
         '=ARRAYFORMULA(IF(A2:A="",,IF(C2:C<0,B2:B,)))'],
    ]
    reqs = [
        {"addSheet": {"properties": {
            "sheetId": s, "title": c["tab"], "index": index,
            "gridProperties": {"rowCount": 200, "columnCount": 26}}}},
        {"updateCells": {"start": {"sheetId": s, "rowIndex": 0, "columnIndex": 0},
                         "rows": [{"values": [_cell(v) for v in row]} for row in rows],
                         "fields": "userEnteredValue"}},
        _fmt(s, 1, n + 1, 1, ncol, font="Arial", size=10),
        _fmt(s, 1, 1, 1, ncol, bold=True, fg={"red": 1, "green": 1, "blue": 1},
             bg={"red": 0.1216, "green": 0.2196, "blue": 0.3922}, align="CENTER"),
        _fmt(s, 2, n + 1, 2, 2, number=c["money"]),
        _fmt(s, 2, n + 1, 3, 3, number=c["sign_format"]),
        _fmt(s, 2, n + 1, 4, 5, number=c["money"]),
        # the helper table stays, out of sight: unhide via the arrows
        # above column F if you want to see it
        {"updateDimensionProperties": {
            "range": {"sheetId": s, "dimension": "COLUMNS",
                      "startIndex": 0, "endIndex": ncol},
            "properties": {"hiddenByUser": True, "pixelSize": 95},
            "fields": "hiddenByUser,pixelSize"}},
    ]

    def col(i):
        return {"sourceRange": {"sources": [_grid(s, 1, n + 1, i, i)]}}

    def series(i, color):
        return {"series": col(i), "targetAxis": "BOTTOM_AXIS",
                "color": color, "colorStyle": {"rgbColor": color},
                "dataLabel": {"type": "DATA", "placement": "OUTSIDE_END"}}

    spec = {
        "title": c["title"],
        "subtitle": c["subtitle"],
        "fontName": "Arial",
        "hiddenDimensionStrategy": "SHOW_ALL",
        "basicChart": {
            "chartType": "BAR",
            "stackedType": "STACKED",
            "legendPosition": "TOP_LEGEND",
            "headerCount": 1,
            "axis": [{"position": "BOTTOM_AXIS", "title": c["axis"]},
                     {"position": "LEFT_AXIS", "title": "Ticker"}],
            "domains": [{"domain": col(1)}],
            # Red first: the chart draws an empty point as a zero-length
            # segment, a sliver of that series' color at the end of the
            # stack. Drawn first, it sits on the axis instead.
            "series": [series(5, RED), series(4, GREEN)],
        },
    }
    # Series colors and data labels are dropped while the series have no
    # data yet, which is the case for the whole batch that creates the tab
    # (seen through the REST API, Dec 2026). The same spec sent again in a
    # separate request, once the formulas have filled in, keeps them.
    reqs.append({"addChart": {"chart": {
        "chartId": c["chart_id"], "spec": spec,
        "position": {"overlayPosition": {
            "anchorCell": {"sheetId": s, "rowIndex": 0, "columnIndex": ncol},
            "offsetXPixels": 10, "offsetYPixels": 10,
            "widthPixels": 900, "heightPixels": max(400, 60 + 24 * n)}},
    }}})
    return reqs, {"updateChartSpec": {"chartId": c["chart_id"], "spec": spec}}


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
    """(sheetId, state) of the Portfolio tab, or of the first other tab if
    there's none by that name (renamed by hand). state has the grid size,
    the number of conditional-format rules, whether a filter is on, and
    the sheetIds of existing chart tabs."""
    meta = _check(api.get(f"{API}/{sheet_id}", params={
        "fields": "sheets(properties(sheetId,title,gridProperties),"
                  "conditionalFormats,basicFilter)"}, timeout=TIMEOUT),
        "Reading the sheet")
    tabs = meta.get("sheets", [])
    chart_ids = {c["sheet_id"] for c in CHARTS}
    chart_names = {c["tab"] for c in CHARTS} | {"Chart"}   # "Chart": the first chart tab's name
    charts = [t["properties"]["sheetId"] for t in tabs
              if t["properties"]["sheetId"] in chart_ids
              or t["properties"]["title"] in chart_names]
    others = [t for t in tabs if t["properties"]["sheetId"] not in charts] or tabs
    tab = next((t for t in others if t["properties"]["title"] == TAB), others[0])
    grid = tab["properties"].get("gridProperties", {})
    return tab["properties"]["sheetId"], {
        "rows": grid.get("rowCount", 0),
        "cols": grid.get("columnCount", 0),
        "rules": len(tab.get("conditionalFormats", [])),
        "filter": "basicFilter" in tab,
        "chart_sids": charts,
    }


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
    argparse.ArgumentParser(description="Rewrite the daily price sheet.").parse_args()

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

    try:
        if not Path(key_file).is_file():
            raise RuntimeError(f"key file not found: {key_file}")
        api = session(key_file)
        sid, tab = find_tab(api, sheet_id)
        rows, last = table(positions)
        reqs, styles = requests_for(sid, rows, last, tab), []
        reqs += [{"deleteSheet": {"sheetId": old}} for old in tab["chart_sids"]]
        for index, c in enumerate(CHARTS, start=1):
            chart, style = chart_requests(c, len(positions["holdings"]), index)
            reqs += chart
            styles.append(style)
        _check(api.post(f"{API}/{sheet_id}:batchUpdate",
                        json={"requests": reqs}, timeout=TIMEOUT),
               "Writing the sheet")
        # second request: chart colors and labels (see chart_requests)
        _check(api.post(f"{API}/{sheet_id}:batchUpdate",
                        json={"requests": styles}, timeout=TIMEOUT),
               "Coloring the charts")
    except Exception as exc:
        write_status(False, error=str(exc), previous=previous)
        logging.error(f"Price sheet not updated: {exc}")
        sys.exit(1)

    write_status(True, positions["generated"])
    logging.info(f"Price sheet rewritten from {positions['file']} "
                 f"(generated {stamp(positions['generated'])}): "
                 f"{len(positions['holdings'])} holdings, cash {positions['cash']:,.2f}")
    logging.info("DAILY PRICE SHEET COMPLETE")


if __name__ == "__main__":
    main()
