"""Inert billing core (docs/billing-design.md, free build steps 1-2).

Everything here is behind BILLING_ENABLED: with the flag off (the
default, and production today) entitlement always passes and the
webhook route refuses, so serving behavior is exactly what it was
before billing existed. No Stripe account, keys, SDK, or network:
webhook signatures are verified with stdlib HMAC per Stripe's
documented scheme, and subscription state is mirrored from webhook
events into store.billing_subscriptions. Stripe stays the source of
truth; this module only decides whether a published agent may serve.
"""

import hashlib
import hmac
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import store

log = logging.getLogger(__name__)

# Published launch pricing (templates/pricing.html). Amounts identify
# a plan when a webhook carries a price but no plan metadata; the
# Stripe Price IDs themselves live in env, never in code.
PLANS = {
    "support": {"label": "Support agent", "amount_cents": 7900},
    "lead": {"label": "Lead agent", "amount_cents": 14900},
}
PRICE_ENV = {"support": "STRIPE_PRICE_SUPPORT", "lead": "STRIPE_PRICE_LEAD"}

# Failed payment: the agent keeps serving through the grace window,
# then pauses (design state machine). Grace ends 7 days after the
# period end, or when Stripe moves the subscription to
# unpaid/canceled, whichever comes first.
GRACE_DAYS = 7

SERVING_STATUSES = ("trialing", "active")
KNOWN_STATUSES = SERVING_STATUSES + (
    "past_due",
    "unpaid",
    "canceled",
    "incomplete",
    "incomplete_expired",
    "paused",
)

SIGNATURE_TOLERANCE_SECONDS = 300


def enabled() -> bool:
    """BILLING_ENABLED=1 turns the entitlement gate on. Anything else
    (unset, 0) is off: today's behavior exactly."""
    return os.environ.get("BILLING_ENABLED") == "1"


def _parse_time(value):
    """ISO string / epoch seconds / datetime -> aware datetime or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(epoch):
    moment = _parse_time(epoch)
    return moment.isoformat(timespec="seconds") if moment else None


def entitlement(subscription, now=None):
    """State machine: mirrored subscription -> may the agent serve?

    Returns {"entitled": bool, "reason": str, "grace_until": iso|None}.
    Pure function of the row, so the staff panel can show what would
    happen with the flag on while it is still off."""
    now = _parse_time(now) or datetime.now(timezone.utc)
    if not subscription:
        return {"entitled": False, "reason": "no_subscription",
                "grace_until": None}
    status = subscription.get("status")
    period_end = _parse_time(subscription.get("current_period_end"))
    if status in SERVING_STATUSES:
        # Cancel-at-period-end serves until the paid month ends, then
        # pauses even if the deleted webhook is late (published terms).
        if (
            subscription.get("cancel_at_period_end")
            and period_end is not None
            and now > period_end
        ):
            return {"entitled": False, "reason": "canceled_period_ended",
                    "grace_until": None}
        return {"entitled": True, "reason": status, "grace_until": None}
    if status == "past_due":
        anchor = period_end or _parse_time(subscription.get("past_due_since"))
        grace_until = anchor + timedelta(days=GRACE_DAYS) if anchor else None
        if grace_until is not None and now <= grace_until:
            return {
                "entitled": True,
                "reason": "past_due_grace",
                "grace_until": grace_until.isoformat(timespec="seconds"),
            }
        return {
            "entitled": False,
            "reason": "past_due_grace_expired",
            "grace_until": (
                grace_until.isoformat(timespec="seconds") if grace_until else None
            ),
        }
    if status in KNOWN_STATUSES:
        return {"entitled": False, "reason": status, "grace_until": None}
    # Unknown mirrored status fails closed once billing is on; a new
    # Stripe status must be mapped deliberately, not served by default.
    return {"entitled": False, "reason": "unknown_status",
            "grace_until": None}


def tenant_entitlement(db_path, tenant_id, now=None):
    return entitlement(
        store.latest_billing_subscription(db_path, tenant_id), now=now
    )


def agent_entitled(db_path, slug, now=None) -> bool:
    """The serving gate. Flag off: always True, no database read, so
    production behavior is unchanged. Flag on: the agent's tenant
    must hold an entitled subscription. The showcase template is the
    public demo and is never billed; an agent with no tenant row
    (eval scratch databases) keeps legacy behavior."""
    if not enabled():
        return True
    row = store.get_agent(db_path, slug)
    if row is None or row.get("template") == "showcase":
        return True
    return tenant_entitlement(db_path, row["tenant_id"], now=now)["entitled"]


# Webhook signature (Stripe's documented scheme, stdlib only) ----------


def verify_signature(payload, header, secret, now=None,
                     tolerance=SIGNATURE_TOLERANCE_SECONDS) -> bool:
    """payload is the raw request body bytes; header is the
    Stripe-Signature value (t=<epoch>,v1=<hex>[,v1=<hex>...]). The
    signed content is "<t>.<payload>", HMAC-SHA256 with the webhook
    secret. Stale timestamps are rejected so a captured delivery
    cannot be replayed later."""
    if not secret or not header or payload is None:
        return False
    timestamp = None
    signatures = []
    for part in str(header).split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    current = int(now) if now is not None else int(time.time())
    if abs(current - sent_at) > tolerance:
        return False
    signed = timestamp.encode() + b"." + payload
    expected = hmac.new(
        secret.encode(), signed, hashlib.sha256
    ).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


# Webhook event handling -------------------------------------------------
# Handlers mirror state, never increment counters, so duplicate and
# out-of-order deliveries converge. The ledger row is written first;
# processed_at is stamped only after handling, so a handler failure
# leaves the event reprocessable on Stripe's retry.


def _metadata(obj):
    metadata = obj.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _tenant_id_from(obj, db_path, subscription_id=None, customer_id=None):
    """Resolve which tenant an event belongs to: explicit metadata /
    client reference first, then the mirrored subscription, then the
    linked Stripe customer. None means unknown: log loudly, still
    200, staff reconciles by hand (design)."""
    candidates = [
        _metadata(obj).get("tenant_id"),
        obj.get("client_reference_id"),
    ]
    for candidate in candidates:
        try:
            tenant_id = int(candidate)
        except (TypeError, ValueError):
            continue
        if store.get_tenant_by_id(db_path, tenant_id):
            return tenant_id
    if subscription_id:
        existing = store.get_billing_subscription(db_path, subscription_id)
        if existing:
            return existing["tenant_id"]
    if customer_id:
        tenant = store.tenant_by_stripe_customer(db_path, customer_id)
        if tenant:
            return tenant["id"]
    return None


def _plan_from(obj, existing=None):
    plan = _metadata(obj).get("plan")
    if plan in PLANS:
        return plan
    items = ((obj.get("items") or {}).get("data") or [])
    price = (items[0].get("price") or {}) if items else {}
    price_id = price.get("id")
    for name, env in PRICE_ENV.items():
        if price_id and os.environ.get(env) == price_id:
            return name
    for name, spec in PLANS.items():
        if price.get("unit_amount") == spec["amount_cents"]:
            return name
    return existing.get("plan") if existing else None


def _price_id_from(obj, existing=None):
    items = ((obj.get("items") or {}).get("data") or [])
    if items:
        price_id = (items[0].get("price") or {}).get("id")
        if price_id:
            return price_id
    return existing.get("stripe_price_id") if existing else None


def _period_end_from(obj, existing=None):
    epoch = obj.get("current_period_end")
    if epoch is None:
        items = ((obj.get("items") or {}).get("data") or [])
        if items:
            epoch = items[0].get("current_period_end")
    if epoch is not None:
        return _iso(epoch)
    return existing.get("current_period_end") if existing else None


def _is_stale(existing, event_created) -> bool:
    """Out-of-order guard: an event older than the last one mirrored
    for this subscription must not rewind its state."""
    if not existing or event_created is None:
        return False
    last = existing.get("last_event_created")
    return last is not None and event_created < last


def _mirror_subscription(db_path, obj, event_created, deleted=False):
    subscription_id = obj.get("id")
    customer_id = obj.get("customer")
    existing = store.get_billing_subscription(db_path, subscription_id)
    tenant_id = _tenant_id_from(
        obj, db_path, subscription_id=subscription_id,
        customer_id=customer_id,
    )
    if tenant_id is None:
        return {"handled": False, "reason": "unknown_tenant"}
    if _is_stale(existing, event_created):
        return {"handled": True, "reason": "stale_event",
                "tenant_id": tenant_id}
    if customer_id:
        store.link_stripe_customer(db_path, tenant_id, customer_id)
    status = "canceled" if deleted else (obj.get("status") or "incomplete")
    fields = {
        "tenant_id": tenant_id,
        "stripe_price_id": _price_id_from(obj, existing),
        "plan": _plan_from(obj, existing),
        "status": status,
        "current_period_end": _period_end_from(obj, existing),
        "cancel_at_period_end": 1 if obj.get("cancel_at_period_end") else 0,
        "last_event_created": event_created,
    }
    if status == "past_due":
        # Grace anchor: keep the first failure time, never extend it
        # by re-delivering later past_due updates.
        fields["past_due_since"] = (
            (existing or {}).get("past_due_since") or _iso(event_created)
        )
    elif status in SERVING_STATUSES:
        fields["past_due_since"] = None
    row = store.save_billing_subscription(db_path, subscription_id, **fields)
    return {"handled": True, "reason": "mirrored", "tenant_id": tenant_id,
            "subscription": row}


def _handle_checkout(db_path, obj, event_created):
    subscription_id = obj.get("subscription")
    customer_id = obj.get("customer")
    tenant_id = _tenant_id_from(
        obj, db_path, subscription_id=subscription_id,
        customer_id=customer_id,
    )
    if tenant_id is None:
        return {"handled": False, "reason": "unknown_tenant"}
    if customer_id:
        store.link_stripe_customer(db_path, tenant_id, customer_id)
    if not subscription_id:
        return {"handled": True, "reason": "customer_linked",
                "tenant_id": tenant_id}
    existing = store.get_billing_subscription(db_path, subscription_id)
    fields = {"tenant_id": tenant_id}
    plan = _metadata(obj).get("plan")
    if plan in PLANS and not (existing or {}).get("plan"):
        fields["plan"] = plan
    setup_fee = _metadata(obj).get("setup_fee_cents")
    try:
        setup_fee = int(setup_fee) if setup_fee is not None else None
    except (TypeError, ValueError):
        setup_fee = None
    if setup_fee is not None:
        fields["setup_fee_cents"] = setup_fee
    if existing is None:
        # Placeholder until customer.subscription.created mirrors the
        # real status; entitlement comes from that event, never from
        # the checkout redirect or this event alone.
        fields["status"] = "incomplete"
        fields["last_event_created"] = event_created
    row = store.save_billing_subscription(db_path, subscription_id, **fields)
    return {"handled": True, "reason": "checkout_linked",
            "tenant_id": tenant_id, "subscription": row}


def _subscription_for_invoice(db_path, obj):
    subscription_id = obj.get("subscription")
    if not subscription_id:
        lines = ((obj.get("lines") or {}).get("data") or [])
        if lines:
            subscription_id = lines[0].get("subscription")
    existing = (
        store.get_billing_subscription(db_path, subscription_id)
        if subscription_id else None
    )
    return subscription_id, existing


def _handle_invoice(db_path, obj, event_created, paid):
    subscription_id, existing = _subscription_for_invoice(db_path, obj)
    tenant_id = _tenant_id_from(
        obj, db_path, subscription_id=subscription_id,
        customer_id=obj.get("customer"),
    )
    if tenant_id is None or existing is None:
        return {"handled": False, "reason": "unknown_tenant",
                "tenant_id": tenant_id}
    if _is_stale(existing, event_created):
        return {"handled": True, "reason": "stale_event",
                "tenant_id": tenant_id}
    fields = {"last_event_created": event_created}
    if paid:
        fields["past_due_since"] = None
        if existing["status"] in ("past_due", "incomplete"):
            fields["status"] = "active"
        lines = ((obj.get("lines") or {}).get("data") or [])
        if lines:
            period_end = (lines[0].get("period") or {}).get("end")
            if period_end is not None:
                fields["current_period_end"] = _iso(period_end)
    else:
        if existing["status"] in SERVING_STATUSES:
            fields["status"] = "past_due"
        fields["past_due_since"] = (
            existing.get("past_due_since") or _iso(event_created)
        )
    row = store.save_billing_subscription(db_path, subscription_id, **fields)
    return {"handled": True,
            "reason": "invoice_paid" if paid else "invoice_payment_failed",
            "tenant_id": tenant_id, "subscription": row}


def _handle_flag(db_path, obj, event_created, reason):
    """Refunds and disputes flag the tenant for staff review; pausing
    follows the written agreement / staff judgment, never automatic."""
    subscription_id = _metadata(obj).get("subscription_id") or obj.get(
        "subscription"
    )
    existing = (
        store.get_billing_subscription(db_path, subscription_id)
        if subscription_id else None
    )
    tenant_id = _tenant_id_from(
        obj, db_path, subscription_id=subscription_id,
        customer_id=obj.get("customer"),
    )
    if tenant_id is None:
        return {"handled": False, "reason": "unknown_tenant"}
    target = existing or store.latest_billing_subscription(db_path, tenant_id)
    if target is None:
        return {"handled": True, "reason": "flagged_no_subscription",
                "tenant_id": tenant_id}
    row = store.save_billing_subscription(
        db_path, target["stripe_subscription_id"],
        flagged_for_review=1, flag_reason=reason,
    )
    return {"handled": True, "reason": reason, "tenant_id": tenant_id,
            "subscription": row}


def process_event(db_path, event):
    """Handle one signature-verified Stripe event. Returns an outcome
    dict; raises only on unexpected failure, leaving the ledger row
    unprocessed so Stripe's retry reprocesses it."""
    event_id = event.get("id")
    event_type = event.get("type") or ""
    event_created = event.get("created")
    obj = ((event.get("data") or {}).get("object") or {})
    subscription_id = obj.get("subscription") or (
        obj.get("id") if event_type.startswith("customer.subscription.")
        else None
    )
    customer_id = obj.get("customer")
    fresh = store.record_billing_event(
        db_path, event_id, event_type,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        event_created=event_created,
    )
    if not fresh:
        return {"handled": True, "duplicate": True, "reason": "duplicate"}
    if event_type == "checkout.session.completed":
        outcome = _handle_checkout(db_path, obj, event_created)
    elif event_type in (
        "customer.subscription.created",
        "customer.subscription.updated",
    ):
        outcome = _mirror_subscription(db_path, obj, event_created)
    elif event_type == "customer.subscription.deleted":
        outcome = _mirror_subscription(
            db_path, obj, event_created, deleted=True
        )
    elif event_type == "invoice.paid":
        outcome = _handle_invoice(db_path, obj, event_created, paid=True)
    elif event_type == "invoice.payment_failed":
        outcome = _handle_invoice(db_path, obj, event_created, paid=False)
    elif event_type == "charge.refunded":
        outcome = _handle_flag(db_path, obj, event_created, "charge.refunded")
    elif event_type == "charge.dispute.created":
        outcome = _handle_flag(
            db_path, obj, event_created, "charge.dispute.created"
        )
    else:
        outcome = {"handled": True, "reason": "ignored"}
    if not outcome.get("handled"):
        # Poison/unknown events still 200 at the route so Stripe stops
        # retrying; the loud log is the staff reconciliation signal.
        log.error(
            "billing webhook %s (%s) not handled: %s",
            event_id, event_type, outcome.get("reason"),
        )
    store.mark_billing_event_processed(
        db_path, event_id, tenant_id=outcome.get("tenant_id")
    )
    outcome["duplicate"] = False
    return outcome
