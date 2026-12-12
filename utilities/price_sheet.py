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
rows, a filter, deleted rows). The chart tabs in CHART_TABS are deleted
and built again each night too: "daily" (the portfolio against the
market today, and today's change per holding in $ and %, and per
sector) and "total" (value per holding, at a gain or a loss, and the
sector allocation against the targets in config.ini). Needs [price_sheet] spreadsheet_id and key_file in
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
from models.settings import (
    get_positions_dir,
    get_price_sheet_settings,
    get_sector_settings,
)
from models.utils import now_local
from utilities.logger import setup_logger

TAB = "Portfolio"

# Chart tabs, in tab order after Portfolio: (title, fixed sheetId). The ids
# let a tab be deleted and rebuilt in one batch and let old names be found
# ("Chart" was the first chart tab's name).
CHART_TABS = [("daily", 1002), ("total", 1001)]
OLD_CHART_TAB_NAMES = {"Chart"}
ORANGE = {"red": 0.90, "green": 0.55, "blue": 0}
CHART_GAP = 24       # pixels between stacked charts
ROW_PX = 21          # default row height, to place charts by pixel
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
WHITE = {"red": 1, "green": 1, "blue": 1}
DARK_GREEN = {"red": 0, "green": 0.3, "blue": 0}
DARK_RED = {"red": 0.45, "green": 0, "blue": 0}
BAND = {"red": 0.85, "green": 0.85, "blue": 0.85}   # a target range not reached
LABEL = {"red": 0.2, "green": 0.2, "blue": 0.2}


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


def _col(i):
    """1-based column number -> letter(s)."""
    letters = ""
    while i:
        i, r = divmod(i - 1, 26)
        letters = chr(65 + r) + letters
    return letters


def _blank_zero(pattern):
    """The same number format with an empty zero section, so a 0 shows
    nothing (in the cell and in a chart's data label)."""
    parts = pattern.split(";")
    negative = parts[1] if len(parts) > 1 else "-" + parts[0]
    return f"{parts[0]};{negative};"


class ChartTab:
    """One chart tab: helper tables side by side in columns that end up
    hidden, and charts stacked down the first visible column.

    Sheets can't color one bar by another column, so each chart's table
    splits its amount into one column per color; stacked, those series
    give each bar one color. The other colors' cells hold 0, not blank:
    Sheets drops a series with no data at all from the chart and shifts
    the remaining colors onto the wrong series (seen Dec 2026), and a
    day with every holding up would empty the red one. The zeros are
    formatted to show nothing, so they get no data label. The charts are
    set to plot hidden data, which Sheets otherwise skips.
    """

    def __init__(self, title, sid, index):
        self.title, self.sid, self.index = title, sid, index
        self.cells = {}        # (row, col), both 1-based -> value
        self.formats = []      # (col, pattern)
        self.charts = []       # (spec, height)
        self.next_col = 1

    def block(self, rows, formats=None):
        """Place a table at row 1 in the next free columns. formats maps a
        column offset to a number pattern. Returns the first column."""
        c = self.next_col
        for r, row in enumerate(rows, start=1):
            for j, value in enumerate(row):
                if value is not None:
                    self.cells[(r, c + j)] = value
        for j, pattern in (formats or {}).items():
            self.formats.append((c + j, pattern))
        self.next_col = c + max(len(row) for row in rows) + 1
        return c

    def _range(self, col, n):
        return {"sourceRange": {"sources": [_grid(self.sid, 1, n + 1, col, col)]}}

    def chart(self, title, subtitle, axis, label_col, n, series, height=None,
              legend=True):
        """series: [(column, color)] or [(column, color, labels)], drawn in
        that order. labels is "data" (the default: the bar's value), None
        (no label) or a column of label text. Each bar should have a
        nonzero value in only one series of a color: a zero point is drawn
        as a zero-length sliver of its series' color at the end of the
        stack, so list the series least likely to be filled first."""
        def one(col, color, labels="data"):
            s = {"series": self._range(col, n), "targetAxis": "BOTTOM_AXIS",
                 "color": color, "colorStyle": {"rgbColor": color}}
            if labels == "data":
                s["dataLabel"] = {"type": "DATA", "placement": "OUTSIDE_END"}
            elif labels is not None:
                # custom labels otherwise take the series' color
                s["dataLabel"] = {"type": "CUSTOM", "placement": "OUTSIDE_END",
                                  "customLabelData": self._range(labels, n),
                                  "textFormat": {"foregroundColor": LABEL,
                                                 "foregroundColorStyle": {"rgbColor": LABEL}}}
            return s
        spec = {
            "title": title,
            "subtitle": subtitle,
            "fontName": "Arial",
            "hiddenDimensionStrategy": "SHOW_ALL",
            "basicChart": {
                "chartType": "BAR",
                "stackedType": "STACKED",
                "legendPosition": "TOP_LEGEND" if legend else "NO_LEGEND",
                "headerCount": 1,
                "axis": [{"position": "BOTTOM_AXIS", "title": axis}],
                "domains": [{"domain": self._range(label_col, n)}],
                "series": [one(*s) for s in series],
            },
        }
        self.charts.append((spec, height or max(400, 90 + 24 * n)))

    def signed(self, title, subtitle, axis, headers, source, n, number,
               sign_number=None, groups=("Up today", "Down today"), height=None):
        """A chart of one amount per row, green when the sign column is >= 0
        and red when it's below. source is a formula (or array) giving
        label, amount and sign columns, in the order to draw them."""
        c = self.next_col
        lab, amt, sgn = _col(c), _col(c + 1), _col(c + 2)
        self.block([
            [headers[0], headers[1], headers[2], groups[0], groups[1]],
            [source, None, None,
             f'=ARRAYFORMULA(IF({lab}2:{lab}="",,IF({sgn}2:{sgn}>=0,{amt}2:{amt},0)))',
             f'=ARRAYFORMULA(IF({lab}2:{lab}="",,IF({sgn}2:{sgn}<0,{amt}2:{amt},0)))'],
        ], {1: number, 2: sign_number or number,
            3: _blank_zero(number), 4: _blank_zero(number)})
        self.chart(title, subtitle, axis, c, n,
                   [(c + 4, RED), (c + 3, GREEN)], height)

    def requests(self):
        """(requests that build the tab, request that styles its charts)."""
        s = self.sid
        nrows = max(r for r, _ in self.cells)
        ncols = max(c for _, c in self.cells)
        grid = [[_cell(self.cells.get((r, c))) for c in range(1, ncols + 1)]
                for r in range(1, nrows + 1)]
        hidden = self.next_col - 1      # every helper column
        reqs = [
            {"addSheet": {"properties": {
                "sheetId": s, "title": self.title, "index": self.index,
                "gridProperties": {"rowCount": 200, "columnCount": max(26, hidden + 12)}}}},
            {"updateCells": {"start": {"sheetId": s, "rowIndex": 0, "columnIndex": 0},
                             "rows": [{"values": row} for row in grid],
                             "fields": "userEnteredValue"}},
            _fmt(s, 1, 100, 1, hidden, font="Arial", size=10),
            _fmt(s, 1, 1, 1, hidden, bold=True),
        ]
        reqs += [_fmt(s, 2, 100, col, col, number=pattern) for col, pattern in self.formats]
        # the tables stay, out of sight: unhide them with the arrows above
        # the first visible column
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": s, "dimension": "COLUMNS",
                      "startIndex": 0, "endIndex": hidden},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})

        styles, y = [], 10
        for k, (spec, height) in enumerate(self.charts):
            chart_id = s * 10 + k
            # Series colors and data labels are dropped while the series
            # have no data yet, which is the case for the whole batch that
            # creates the tab (seen through the REST API, Dec 2026). The
            # same spec sent again in a separate request keeps them.
            reqs.append({"addChart": {"chart": {
                "chartId": chart_id, "spec": spec,
                "position": {"overlayPosition": {
                    "anchorCell": {"sheetId": s, "rowIndex": y // ROW_PX,
                                   "columnIndex": hidden},
                    "offsetXPixels": 10, "offsetYPixels": y % ROW_PX,
                    "widthPixels": 900, "heightPixels": height}},
            }}})
            styles.append({"updateChartSpec": {"chartId": chart_id, "spec": spec}})
            y += height + CHART_GAP
        return reqs, styles


def _sector_blocks(tab, positions):
    """The ticker->sector map (from [sector_splits]) and a per-sector table
    of value, today's change and share of the account. Returns the
    per-sector table's first column and its number of sectors."""
    targets, splits, _ = get_sector_settings()
    p, f = f"'{TAB}'!", FIRST
    pairs = []
    for symbol in sorted(positions["holdings"]):
        for sector, weight in (splits.get(symbol) or {"Unassigned": 1.0}).items():
            pairs.append([symbol, sector, weight])
    m = tab.next_col
    tk, sc, wt = _col(m), _col(m + 1), _col(m + 2)
    look = f"IFERROR(VLOOKUP({tk}2:{tk},{p}$A${f}:$G,{{}},FALSE),0)"
    tab.block(
        [["Ticker", "Sector", "Weight", "Value", "Day change"]] + [
            pair + ([f'=ARRAYFORMULA(IF({tk}2:{tk}="",,{wt}2:{wt}*{look.format(6)}))',
                     f'=ARRAYFORMULA(IF({tk}2:{tk}="",,{wt}2:{wt}*{look.format(7)}))']
                    if i == 0 else [])
            for i, pair in enumerate(pairs)],
        {2: "0%", 3: '$#,##0.00;($#,##0.00);"-"', 4: '$#,##0.00;($#,##0.00);"-"'})
    vals, days = _col(m + 3), _col(m + 4)

    sectors = [(name, low, high) for name, low, high in targets]
    if any(sector == "Unassigned" for _, sector, _ in pairs):
        sectors.append(("Unassigned", 0.0, 0.0))
    c = tab.next_col
    nm, val = _col(c), _col(c + 2)
    rng = f"{sc}$2:{sc}${len(pairs) + 1}"
    rows = [["Sector", "Label", "Value", "Day change", "Share", "Low", "High"]]
    for i, (name, low, high) in enumerate(sectors):
        # chart labels are cut off past about 26 characters
        short = name if len(name) <= 20 else f"{name.split()[0][:4]}. {' '.join(name.split()[1:])}"
        label = ("Unassigned (add to config)" if name == "Unassigned"
                 else f"{short} {low * 100:g}–{high * 100:g}%")
        rows.append([name, label] + (
            [f'=ARRAYFORMULA(IF({nm}2:{nm}="",,SUMIF({rng},{nm}2:{nm},{vals}$2:{vals}${len(pairs) + 1})))',
             f'=ARRAYFORMULA(IF({nm}2:{nm}="",,SUMIF({rng},{nm}2:{nm},{days}$2:{days}${len(pairs) + 1})))',
             f'=ARRAYFORMULA(IF({nm}2:{nm}="",,IF({p}$B$2=0,0,{val}2:{val}/{p}$B$2)))']
            if i == 0 else [None, None, None]) + [low, high])
    tab.block(rows, {2: '$#,##0;($#,##0);"-"', 3: '$#,##0.00;($#,##0.00);"-"',
                     4: "0.0%", 5: "0%", 6: "0%"})
    return c, len(sectors)


def build_chart_tabs(positions):
    """The chart tabs, in order after Portfolio."""
    n = len(positions["holdings"])
    p, f = f"'{TAB}'!", FIRST
    money2, money0 = '$#,##0.00;($#,##0.00);"-"', '$#,##0;($#,##0);"-"'
    pct2 = '0.00%;(0.00%);"-"'
    holdings = f'{p}A{f}:A<>""'
    tabs = []

    # --- daily ----------------------------------------------------------
    daily = ChartTab(*CHART_TABS[0], index=1)
    mk = daily.block([
        ["Name", "Change %"],
        ["Your portfolio", f"={p}C3"],
        ["S&P 500", '=GOOGLEFINANCE(".INX","changepct")/100'],
        ["Dow Jones", '=GOOGLEFINANCE(".DJI","changepct")/100'],
    ], {1: pct2})
    a, b = _col(mk), _col(mk + 1)
    daily.signed("Your Portfolio vs. the Market Today",
                 "Percent change since yesterday's close. Your portfolio includes cash.",
                 "Change today (%)", ["Name", "Change %", "Change %"],
                 f"={{{a}2:{b}4,{b}2:{b}4}}", 3, pct2, height=230)
    daily.signed("Today's Change by Holding ($)",
                 "Change since yesterday's close. Green: up. Red: down.",
                 "Day change ($)", ["Ticker", "Day change ($)", "Day change ($)"],
                 f"=SORT(FILTER({{{p}A{f}:A,{p}G{f}:G,{p}G{f}:G}},{holdings}),2,FALSE)",
                 n, money2)
    daily.signed("Today's Change by Holding (%)",
                 "Percent change since yesterday's close, so small holdings count as much as large ones.",
                 "Change today (%)", ["Ticker", "Change %", "Change %"],
                 f"=SORT(FILTER({{{p}A{f}:A,{p}E{f}:E,{p}E{f}:E}},{holdings}),2,FALSE)",
                 n, pct2)
    sec, nsec = _sector_blocks(daily, positions)
    nm, dc = _col(sec), _col(sec + 3)
    daily.signed("Today's Change by Sector ($)",
                 "Holdings split across sectors by [sector_splits] in config.ini.",
                 "Day change ($)", ["Sector", "Day change ($)", "Day change ($)"],
                 f'=SORT(FILTER({{{nm}2:{nm},{dc}2:{dc},{dc}2:{dc}}},{nm}2:{nm}<>""),2,FALSE)',
                 nsec, money2)
    tabs.append(daily)

    # --- total ----------------------------------------------------------
    total = ChartTab(*CHART_TABS[1], index=2)
    total.signed("Portfolio Value by Holding & Gain/Loss Status",
                 "Green: at a gain. Red: at a loss.",
                 "Value ($)", ["Ticker", "Value", "Gain/loss ($)"],
                 f"=SORT(FILTER({{{p}A{f}:A,{p}F{f}:F,{p}I{f}:I}},{holdings}),2,FALSE)",
                 n, money0, groups=("Gaining", "Losing"))
    sec, nsec = _sector_blocks(total, positions)
    lb, sh, lo, hi = _col(sec + 1), _col(sec + 4), _col(sec + 5), _col(sec + 6)
    c = total.next_col
    L, S, LO, HI = _col(c), _col(c + 1), _col(c + 2), _col(c + 3)
    # Like the weekly report's bars: the target range drawn on each bar, so
    # you can see where its tip lands. A stacked bar can't draw a band
    # behind a bar, so each bar is cut at the range's ends into segments:
    # up to the range (status color), inside it (darker shade where the
    # bar covers it, grey where it doesn't), and past it (red). Below
    # target, a white gap separates the bar from the grey range. The
    # share is a custom label on each row's last segment (grey, or red
    # past the range), because a segment's own label would show only its
    # length; a zero-length point gets no custom label.
    #
    # A zero point is still drawn, as a 1px line of its color, and the
    # last one drawn at a spot shows. So the order below leaves only white
    # lines at the joins (where they read as dividers): the always-zero
    # "Divider" column covers dark red and red at the start of the range.
    def seg(expr):
        return f'=ARRAYFORMULA(IF({L}2:{L}="",,{expr}))'
    under, over = f"({S}2:{S}<{LO}2:{LO})", f"({S}2:{S}>{HI}2:{HI})"
    inside = f"(1-{under})*(1-{over})"
    total.block([
        ["Sector", "Share", "Low", "High",
         "Below target", "In range", "Above target", "Gap",
         "In range (in band)", "Above target (in band)", "Target range",
         "Above target (past band)", "Label (range)", "Label (past)", "Divider", "Room"],
        [f'=SORT(FILTER({{{lb}2:{lb},{sh}2:{sh},{lo}2:{lo},{hi}2:{hi}}},{lb}2:{lb}<>""),2,FALSE)',
         None, None, None,
         seg(f"{under}*{S}2:{S}"),                                   # orange to the tip
         seg(f"{inside}*{LO}2:{LO}"),                                # green to the range
         seg(f"{over}*{LO}2:{LO}"),                                  # red to the range
         seg(f"{under}*({LO}2:{LO}-{S}2:{S})"),                      # white gap
         seg(f"{inside}*({S}2:{S}-{LO}2:{LO})"),                     # dark green in range
         seg(f"{over}*({HI}2:{HI}-{LO}2:{LO})"),                     # dark red: the whole range
         seg(f"(1-{over})*({HI}2:{HI}-IF({under},{LO}2:{LO},{S}2:{S}))"),  # grey: range not reached
         seg(f"{over}*({S}2:{S}-{HI}2:{HI})"),                       # red past the range
         seg(f'IF({over},"",TEXT({S}2:{S},"0.0%"))'),
         seg(f'IF({over},TEXT({S}2:{S},"0.0%"),"")'),
         seg(f"0*{S}2:{S}"),
         seg(f"0*{S}2:{S}+0.03")],
    ], {1: "0.0%", 2: "0%", 3: "0%",
        **{k: _blank_zero("0.0%") for k in (4, 5, 6, 7, 8, 9, 10, 11, 14, 15)}})
    total.chart("Sector Allocation vs. Targets",
                "Share of the account, cash included, at today's prices. Grey: the target "
                "range. Darker: the part of a bar inside it.",
                "Share of account (%)", c, nsec,
                [(c + 5, GREEN, None), (c + 6, RED, None), (c + 9, DARK_RED, None),
                 (c + 14, WHITE, None), (c + 8, DARK_GREEN, None), (c + 4, ORANGE, None),
                 (c + 7, WHITE, None), (c + 10, BAND, c + 12), (c + 11, RED, c + 13),
                 (c + 14, WHITE, None),
                 # white space past every bar, so the axis leaves room
                 # for the longest label
                 (c + 15, WHITE, None)],
                legend=False)
    tabs.append(total)
    return tabs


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
    chart_ids = {sid for _, sid in CHART_TABS}
    chart_names = {title for title, _ in CHART_TABS} | OLD_CHART_TAB_NAMES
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
        for chart_tab in build_chart_tabs(positions):
            build, style = chart_tab.requests()
            reqs += build
            styles += style
        _check(api.post(f"{API}/{sheet_id}:batchUpdate",
                        json={"requests": reqs}, timeout=TIMEOUT),
               "Writing the sheet")
        # second request: chart colors and labels (see ChartTab.requests)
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
