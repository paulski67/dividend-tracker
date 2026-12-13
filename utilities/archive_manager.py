"""Back up and restore the dividend_tracker MongoDB database.

    python -m utilities.archive_manager backup             # to [backup] backup_dir
    python -m utilities.archive_manager backup <folder>    # somewhere else
    python -m utilities.archive_manager restore <zip or folder>

A backup is one zip file, dividend-backup-<date>_<time>.zip, holding one
JSON file per collection (MongoDB extended JSON, so dates and ObjectIds
survive). The pipeline makes one every Sunday morning, after the weekly report, into
[backup] backup_dir
(set in config/secrets.ini: a Google Drive folder, because the path is
private) and keeps the newest KEEP there; older ones are deleted. The zip
is written under a temporary name and renamed when complete, so Google
Drive never syncs half a file.

restore also accepts a folder of JSON files, the format used before
Dec 2026. It deletes and replaces every collection found in the backup.
"""

import argparse
import logging
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

from bson import json_util

from models.constants import (
    BALANCE_SHEETS_COLLECTION,
    BETA_COLLECTION,
    DAILY_METRICS_COLLECTION,
    DIVIDEND_ANALYSIS_COLLECTION,
    DIVIDEND_HISTORY_COLLECTION,
    FREE_CASH_FLOW_COLLECTION,
    INCOME_STATEMENTS_COLLECTION,
    MONTHLY_PRICES_COLLECTION,
    PORTFOLIO_SCORECARD_COLLECTION,
    WEEKLY_SCORES_COLLECTION,
)
from models.mongo import get_collection
from models.settings import get_backup_dir
from models.utils import now_local
from utilities.logger import setup_logger

logger = logging.getLogger(__name__)

# Every collection the tracker writes. A new collection must be added
# here, or it won't be backed up.
COLLECTIONS = [
    DAILY_METRICS_COLLECTION,
    DIVIDEND_HISTORY_COLLECTION,
    FREE_CASH_FLOW_COLLECTION,
    INCOME_STATEMENTS_COLLECTION,
    DIVIDEND_ANALYSIS_COLLECTION,
    WEEKLY_SCORES_COLLECTION,
    PORTFOLIO_SCORECARD_COLLECTION,
    MONTHLY_PRICES_COLLECTION,
    BETA_COLLECTION,
    BALANCE_SHEETS_COLLECTION,
]

KEEP = 12                       # newest backups to keep in the folder
PREFIX = "dividend-backup-"


def backup(backup_dir):
    """Write one zip of every collection into backup_dir, then delete all
    but the newest KEEP backups there. Returns the zip's path."""
    folder = Path(backup_dir)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / f"{PREFIX}{now_local():%Y-%m-%d_%H%M}.zip"
    partial = final.with_name(final.name + ".partial")
    logger.info(f"Backing up MongoDB to {final}")

    counts = {}
    with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in COLLECTIONS:
            documents = list(get_collection(name).find())
            zf.writestr(f"{name}.json", json_util.dumps(documents, indent=1))
            counts[name] = len(documents)
            logger.info(f"Backed up {name:<25}{len(documents):>8} documents")
    os.replace(partial, final)

    size = final.stat().st_size / 1_000_000
    logger.info(f"Backup complete: {final.name}, {sum(counts.values())} documents, {size:.1f} MB")

    old = sorted(folder.glob(f"{PREFIX}*.zip"))[:-KEEP]
    for path in old:
        path.unlink()
    if old:
        logger.info(f"Removed {len(old)} old backup(s); keeping the newest {KEEP}.")
    return final


def _read_backup(source):
    """{collection: documents} from a backup zip or an old-style folder."""
    path = Path(source)
    found = {}
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            for name in COLLECTIONS:
                if f"{name}.json" in names:
                    with zf.open(f"{name}.json") as f:
                        found[name] = json_util.loads(io.TextIOWrapper(f, encoding="utf-8").read())
    elif path.is_dir():
        for name in COLLECTIONS:
            file = path / f"{name}.json"
            if file.exists():
                found[name] = json_util.loads(file.read_text(encoding="utf-8"))
    else:
        print(f"\nERROR: not a backup zip or folder:\n    {source}")
        sys.exit(1)
    return found


def restore(source):
    found = _read_backup(source)
    if not found:
        print(f"\nERROR: no collections found in:\n    {source}")
        sys.exit(1)

    print()
    print("=======================================================")
    print("                     WARNING")
    print("=======================================================")
    print()
    print("This DELETES these collections in the 'dividend_tracker'")
    print("database and replaces them with the backup at:")
    print()
    print(f"    {source}")
    print()
    for name in COLLECTIONS:
        note = f"{len(found[name]):>8} documents" if name in found else "    (not in backup, left alone)"
        print(f"   - {name:<25}{note}")
    print()
    print("Type RESTORE to continue.")
    print("Any other response will cancel the operation.")
    print()

    if input("> ").strip().upper() != "RESTORE":
        print("\nRestore cancelled.")
        return

    print()
    for name, documents in found.items():
        collection = get_collection(name)
        collection.delete_many({})
        if documents:
            collection.insert_many(documents)
        print(f"Restored {name:<25}{len(documents):>8} documents")
    print("\nRestore complete.")


def main():
    parser = argparse.ArgumentParser(description="Dividend Tracker archive manager")
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("location", nargs="?",
                        help="backup: folder to write to (default: [backup] backup_dir); "
                             "restore: the backup zip, or an old backup folder")
    args = parser.parse_args()
    setup_logger()

    if args.action == "backup":
        folder = args.location or get_backup_dir()
        if not folder:
            logger.error("No backup folder: set [backup] backup_dir in config/secrets.ini "
                         "or give one on the command line.")
            sys.exit(1)
        logger.info("===================================")
        logger.info("DATABASE BACKUP")
        logger.info("===================================")
        try:
            backup(folder)
        except Exception as e:
            logger.error(f"Backup failed: {e}")
            sys.exit(1)
        logger.info("DATABASE BACKUP COMPLETE")
    else:
        if not args.location:
            parser.error("restore needs the backup zip or folder")
        restore(args.location)


if __name__ == "__main__":
    main()
