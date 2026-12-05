from pymongo import MongoClient
import configparser

config = configparser.ConfigParser()
config.read("config/config.ini")   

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
    return config["api_key"]["alpha_advantage"]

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


# Weekly HTML report (analyzers.weekly_report). Both are optional;
# set them in [report] in config.ini, e.g. a Google Drive folder:
#   report_dir = G:\My Drive\Dividend Tracker
#   positions_dir = G:\My Drive\Dividend Tracker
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
