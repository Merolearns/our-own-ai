"""Nightly billing reconciliation (docs/billing-design.md).

Lists Stripe subscriptions and diffs them against the local
billing_subscriptions mirror, catching missed webhooks without
trusting them blindly. Dry-run is the default: drift is reported as
JSON, nothing is written. --apply mirrors status/period/cancel for
matched subscriptions (and creates a missing mirror row when its
tenant resolves); it never deletes a local row and never touches
entitlement directly — the mirror is the entitlement input.

Inert today: with BILLING_ENABLED unset or no STRIPE_SECRET_KEY the
job reports itself skipped and exits 0, so it is safe to wire into
the nightly cron family before billing exists.

    python -m tools.billing_reconcile --db /data/agent.db
    python -m tools.billing_reconcile --db /data/agent.db --apply
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import billing  # noqa: E402
import store  # noqa: E402


def main(argv=None, client=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default=os.environ.get("AGENT_DB", "data/agent.db"),
        help="SQLite database path (default: $AGENT_DB or data/agent.db)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="mirror provider status for drifted rows "
             "(default: dry-run report only)",
    )
    options = parser.parse_args(argv)
    if client is None and not billing.checkout_configured():
        print(json.dumps({
            "skipped": True,
            "reason": "billing not configured "
                      "(BILLING_ENABLED + STRIPE_SECRET_KEY required)",
            "dry_run": not options.apply,
        }, sort_keys=True))
        return 0
    store.init_db(options.db)
    try:
        report = billing.reconcile(
            options.db, client=client, apply=options.apply
        )
    except billing.BillingError as error:
        print(json.dumps(
            {"error": str(error), "dry_run": not options.apply},
            sort_keys=True,
        ))
        return 1
    report["dry_run"] = not options.apply
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
