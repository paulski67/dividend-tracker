from pymongo import MongoClient
import configparser

config = configparser.ConfigParser()
# secrets.ini (gitignored) is read second: it holds the API key and the
# private Drive folder paths, and overrides anything in config.ini.
config.read(["config/config.ini", "config/secrets.ini"])

def get_health_check_config():

    return {
        "url": config.get(
            "health_checks",
            "INTERNET_TEST_URL"
        ),
        "timeout": config.getint(
            "health_checks",
            "REQUEST_TIMEOUT"
        )
    }

def get_api_key():
    # The key lives in config/secrets.ini (gitignored), not config.ini
    secrets = configparser.ConfigParser()
    secrets.read("config/secrets.ini")
    try:
        return secrets["api_key"]["alpha_advantage"]
    except KeyError:
        raise RuntimeError(
            "Alpha Vantage key missing: copy config/secrets.ini.example "
            "to config/secrets.ini and fill in [api_key] alpha_advantage"
        ) from None

def get_max_payout_ratio():

    return float(
        config["thresholds"][
            "max_payout_ratio"
        ]
    )
    
def get_max_beta():

    return float(
        config["thresholds"][
            "max_beta"
        ]
    )

def get_min_dividend_growth():

    return float(
        config["thresholds"][
            "min_dividend_growth"
        ]
    )


# Weekly HTML report (analyzers.weekly_report). Both are optional and
# private, so they go in [report] in config/secrets.ini, e.g.:
#   report_dir = G:\My Drive\<some folder>
#   positions_dir = G:\My Drive\<some folder>
def get_report_dir():

    return config.get("report", "report_dir", fallback="reports")


def get_positions_dir():
    # Where brokerage PortfolioDownload*.csv exports are saved;
    # defaults to the report folder.
    return config.get(
        "report",
        "positions_dir",
        fallback=get_report_dir()
    )


# Daily price sheet (utilities.price_sheet). Private, so in [price_sheet]
# in config/secrets.ini:
#   spreadsheet_id = <id from the sheet's URL>
#   key_file = C:\Users\<you>\.dividend-tracker\google-sheets-key.json
# Returns (None, None) when not set up.
def get_backup_dir():
    # Where the weekly database backup zips go (utilities.archive_manager);
    # set in secrets.ini because the Drive path is private. None if unset.
    return config.get("backup", "backup_dir", fallback=None)


def get_price_sheet_settings():

    return (
        config.get("price_sheet", "spreadsheet_id", fallback=None),
        config.get("price_sheet", "key_file", fallback=None),
    )


def get_sector_settings():
    """Sector targets and per-ticker splits for the weekly report.

    Read from [sector_targets] and [sector_splits] in config.ini, in
    percent (see the comments there for the format). Returns
    (targets, splits, problems):
      targets  - [(sector, low, high)] as fractions, in file order
      splits   - {TICKER: {sector: weight}}, weights adding up to 1.0
      problems - readable messages for lines that were skipped
    A ticker whose line can't be read is left out of splits, so the
    report shows it as unassigned rather than failing.
    """
    # Own parser: sector names must keep their capitals, and the
    # shared parser lower-cases keys.
    parser = configparser.ConfigParser()
    parser.optionxform = str
    parser.read("config/config.ini")

    targets, problems = [], []
    if parser.has_section("sector_targets"):
        for sector, value in parser.items("sector_targets"):
            try:
                low, high = (float(x) for x in value.split("-"))
            except ValueError:
                problems.append(f"[sector_targets] {sector}: expected 'low - high', got '{value}'")
                continue
            targets.append((sector, low / 100, high / 100))
    known = {s for s, _, _ in targets}

    splits = {}
    if parser.has_section("sector_splits"):
        for ticker, value in parser.items("sector_splits"):
            ticker = ticker.strip().upper()
            parts = [p.strip() for p in value.split(",") if p.strip()]
            split, error = {}, None
            for part in parts:
                name, _, last = part.rpartition(" ")
                try:
                    sector, pct = name.strip(), float(last)
                except ValueError:
                    sector, pct = part, 100.0
                if not sector or sector not in known:
                    error = f"unknown sector '{sector or part}'"
                    break
                split[sector] = split.get(sector, 0.0) + pct
            if not error and abs(sum(split.values()) - 100) > 0.01:
                error = f"percents add up to {sum(split.values()):g}, not 100"
            if error or not split:
                problems.append(f"[sector_splits] {ticker}: {error or 'empty'}")
                continue
            splits[ticker] = {s: pct / 100 for s, pct in split.items()}

    return targets, splits, problems
