import json
import logging
import requests
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from models.settings import get_health_check_config

# Every timestamp and date bucket we store is Eastern wall-clock time
# (EST/EDT), saved as a naive datetime. A 7pm run then always lands on
# the same calendar day, whatever the DST offset.
LOCAL_TZ = ZoneInfo("America/New_York")


def now_local():

    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def today_local():

    return now_local().replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0
    )

def verify_internet_connection():

    try:

        settings = get_health_check_config()

        response = requests.get(
            settings["url"],
            timeout=settings["timeout"]
        )

        response.raise_for_status()

        logging.info(
            "Internet connection successful"
        )

        return True

    except Exception as e:

        logging.error(
            f"Internet connection failed: {e}"
        )

        return False
        
  

def get_timestamped_file(directory, base_name, extension="txt"):

    timestamp = datetime.now().strftime(
        "%Y%m%d_%H%M%S"
    )

    output_dir = Path(directory)
    output_dir.mkdir(exist_ok=True)

    return (
        output_dir /
        f"{base_name}_{timestamp}.{extension}"
    )

def safe_int(value, default=0):

    if value in [None, "", "None", "N/A"]:
        return default

    try:
        return int(value)

    except Exception:
        return default    
    
def safe_float(value, default=0.0):

    if value in [None, "", "None", "N/A"]:
        return default

    try:
        return float(value)

    except Exception:
        return default
        
def safe_percent(value, default=0.0):

    value = safe_float(value, default)

    if value > 1:
        return value / 100

    return value

def safe_date(value):

    if value in [None, "", "None", "N/A"]:
        return None

    try:
        return datetime.strptime(
            value,
            "%Y-%m-%d"
        )

    except Exception:

        return None


# Written by utilities/run_pipeline.ps1: one JSON object per line
# (at, step, exit_code) for each step that exited non-zero.
PIPELINE_FAILURES = Path("logs/pipeline_failures.jsonl")


def recent_pipeline_failures(days=7, now=None):
    """Pipeline steps that failed in the last `days` days, oldest first.

    Each item: {"at": datetime, "step": str, "exit_code": int}.
    An unreadable line is skipped; a missing file means no failures.
    """
    cutoff = (now or now_local()) - timedelta(days=days)
    try:
        lines = PIPELINE_FAILURES.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    failures = []
    for line in lines:
        try:
            item = json.loads(line)
            item["at"] = datetime.fromisoformat(item["at"])
        except (ValueError, KeyError, TypeError):
            continue
        if item["at"] >= cutoff:
            failures.append(item)
    return failures
