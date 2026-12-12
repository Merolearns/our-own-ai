#!/usr/bin/env python3
"""Prune old R2 backups for the agent platform (retention: 30 days).

Called by deploy/backup.sh AFTER a verified upload. Also runnable
standalone on the VPS:

    BACKUP_R2_ENDPOINT=... BACKUP_R2_BUCKET=... \
    AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... \
    python3 deploy/backup_prune.py [--dry-run] [--retention-days 30]

Safety rails (a prune bug must never delete the backups it protects):
- Only keys matching exactly agent-platform/backups/<UTC TS>/app.db
  are ever candidates; anything else in the bucket is ignored.
- Age comes from the timestamp IN THE KEY (the backup's own time),
  never from object metadata.
- The newest backup is always kept, however old it is — if backups
  stop running, retention must not erase the last copy.
- Refuses (exit non-zero) if the selection would delete every backup
  or more than MAX_DELETE_PER_RUN objects: both mean something is
  wrong upstream, and a loud failure beats a quiet mass delete.
- Any aws CLI failure exits non-zero so the cron log shows it.

Credentials: environment only (AWS_ACCESS_KEY_ID /
AWS_SECRET_ACCESS_KEY, exported by backup.sh from the BACKUP_R2_*
pair). Never in this file or the repo.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

PREFIX = "agent-platform/backups/"
KEY_PATTERN = re.compile(
    r"^agent-platform/backups/(\d{8}T\d{6}Z)/app\.db$"
)
DEFAULT_RETENTION_DAYS = 30
MAX_DELETE_PER_RUN = 90


def parse_backup_time(key):
    """UTC datetime from a backup key, or None if not a backup key."""
    match = KEY_PATTERN.match(key or "")
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def select_prunable(keys, now, retention_days=DEFAULT_RETENTION_DAYS):
    """Keys safe to delete: backups older than the retention window.

    Pure function (unit-tested offline). `now` must be timezone-aware
    UTC. The newest backup overall is never selected.
    """
    backups = []
    for key in keys:
        when = parse_backup_time(key)
        if when is not None:
            backups.append((when, key))
    if not backups:
        return []
    backups.sort()
    newest_key = backups[-1][1]
    cutoff = now - timedelta(days=retention_days)
    return [
        key for when, key in backups
        if when < cutoff and key != newest_key
    ]


def _aws(endpoint, *args):
    cmd = ["aws", "--endpoint-url", endpoint, *args]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"{' '.join(cmd[:4])} ... failed: {result.stderr.strip()}"
        )
    return result.stdout


def list_backup_keys(endpoint, bucket):
    keys = []
    token = None
    while True:
        args = [
            "s3api", "list-objects-v2",
            "--bucket", bucket,
            "--prefix", PREFIX,
            "--output", "json",
        ]
        if token:
            args += ["--continuation-token", token]
        page = json.loads(_aws(endpoint, *args) or "{}")
        keys += [obj["Key"] for obj in page.get("Contents", [])]
        if not page.get("IsTruncated"):
            return keys
        token = page.get("NextContinuationToken")
        if not token:
            raise RuntimeError("truncated listing without continuation token")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be deleted, delete nothing")
    parser.add_argument("--retention-days", type=int,
                        default=int(os.environ.get(
                            "BACKUP_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)))
    args = parser.parse_args(argv)
    if os.environ.get("BACKUP_PRUNE_DRY_RUN") == "1":
        args.dry_run = True

    endpoint = os.environ.get("BACKUP_R2_ENDPOINT", "")
    bucket = os.environ.get("BACKUP_R2_BUCKET", "")
    if not endpoint or not bucket:
        print("ERROR: BACKUP_R2_ENDPOINT / BACKUP_R2_BUCKET not set",
              file=sys.stderr)
        return 1
    if args.retention_days < 1:
        print("ERROR: retention days must be >= 1", file=sys.stderr)
        return 1

    try:
        keys = list_backup_keys(endpoint, bucket)
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"ERROR: listing backups failed: {exc}", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    prunable = select_prunable(keys, now, args.retention_days)
    total_backups = sum(1 for k in keys if parse_backup_time(k))
    print(f"retention: {total_backups} backups, "
          f"{len(prunable)} older than {args.retention_days}d")

    if prunable and len(prunable) >= total_backups:
        print("ERROR: prune selection covers every backup; refusing",
              file=sys.stderr)
        return 1
    if len(prunable) > MAX_DELETE_PER_RUN:
        print(f"ERROR: {len(prunable)} deletions exceeds per-run cap "
              f"{MAX_DELETE_PER_RUN}; refusing", file=sys.stderr)
        return 1

    for key in prunable:
        if args.dry_run:
            print(f"dry-run: would delete s3://{bucket}/{key}")
            continue
        try:
            _aws(endpoint, "s3api", "delete-object",
                 "--bucket", bucket, "--key", key)
        except RuntimeError as exc:
            print(f"ERROR: deleting {key} failed: {exc}", file=sys.stderr)
            return 1
        print(f"deleted s3://{bucket}/{key}")
    print("retention ok" + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
