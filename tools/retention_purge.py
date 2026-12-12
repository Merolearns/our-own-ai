"""Enforce the published data-retention periods.

Run nightly from deploy/backup.sh after the verified backup upload and
backup prune, inside the app container:

    python -m tools.retention_purge --db /data/agent.db

Use --dry-run to preview counts without deleting. Periods live in
store.RETENTION_DAYS and are the same numbers the privacy policy
states; change them together.
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import store  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.environ.get("AGENT_DB", "data/agent.db"),
        help="SQLite database path (default: $AGENT_DB or data/agent.db)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be deleted, delete nothing",
    )
    options = parser.parse_args(argv)
    store.init_db(options.db)
    counts = store.purge_expired(options.db, dry_run=options.dry_run)
    print(json.dumps(
        {"dry_run": options.dry_run, "deleted": counts}, sort_keys=True
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
