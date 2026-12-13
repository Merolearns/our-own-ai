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
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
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


# Checkout / portal / reconciliation (design free build steps 3-4) -------
# Still inert: creating links requires BILLING_ENABLED=1 AND
# STRIPE_SECRET_KEY (and the plan's Price ID in env). No account or
# keys exist today, so every route built on this fails closed. The
# client is a thin stdlib form-encoded HTTPS wrapper — no SDK — and
# tests inject a fake, so nothing here touches the network in tests.
# Entitlement still comes only from webhooks, never from a redirect
# or from creating a checkout session.


class BillingError(Exception):
    """A billing action could not be completed. Messages are safe to
    show staff; they never carry the secret key or card data."""


def secret_key():
    return os.environ.get("STRIPE_SECRET_KEY", "")


def checkout_configured(plan=None) -> bool:
    """Flag on + secret key present (+ the plan's Price ID when a
    plan is named). Anything missing: checkout/portal fail closed."""
    if not enabled() or not secret_key():
        return False
    if plan is not None:
        return bool(os.environ.get(PRICE_ENV.get(plan, ""), ""))
    return True


def _flatten_params(params, prefix=""):
    """Stripe's form encoding: nested dicts/lists become
    line_items[0][price]=... pairs."""
    pairs = []
    if isinstance(params, dict):
        items = params.items()
    elif isinstance(params, (list, tuple)):
        items = enumerate(params)
    else:
        return [(prefix, params)]
    for key, value in items:
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, (dict, list, tuple)):
            pairs.extend(_flatten_params(value, name))
        elif value is not None:
            pairs.append((name, value))
    return pairs


class StripeClient:
    """Minimal Stripe API client (stdlib only). One method per call
    the design needs; tests inject a fake with the same surface."""

    base_url = "https://api.stripe.com/v1"

    def __init__(self, key=None):
        self.key = key or secret_key()

    def _request(self, method, path, params=None, idempotency_key=None):
        if not self.key:
            raise BillingError("Stripe secret key is not configured")
        pairs = _flatten_params(params or {})
        url = f"{self.base_url}{path}"
        data = None
        if method == "GET":
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)
        else:
            data = urllib.parse.urlencode(pairs).encode("utf-8")
        headers = {"Authorization": f"Bearer {self.key}"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(
            url, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                body = json.loads(error.read().decode("utf-8"))
                detail = (body.get("error") or {}).get("message", "")
            except Exception:
                pass
            raise BillingError(
                f"Stripe request failed ({error.code})"
                + (f": {detail}" if detail else "")
            ) from None
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            raise BillingError(
                f"Stripe request failed: {type(error).__name__}"
            ) from None

    def create_customer(self, tenant):
        return self._request("POST", "/customers", {
            "name": tenant.get("name"),
            "metadata": {"tenant_id": str(tenant["id"])},
        })

    def create_checkout_session(self, params, idempotency_key):
        return self._request(
            "POST", "/checkout/sessions", params,
            idempotency_key=idempotency_key,
        )

    def create_portal_session(self, customer_id, return_url):
        return self._request("POST", "/billing_portal/sessions", {
            "customer": customer_id,
            "return_url": return_url,
        })

    def list_subscriptions(self):
        """Every subscription, all statuses, paged. Reconciliation
        compares this against the local mirror."""
        subscriptions = []
        starting_after = None
        while True:
            params = {"status": "all", "limit": 100}
            if starting_after:
                params["starting_after"] = starting_after
            page = self._request("GET", "/subscriptions", params)
            data = page.get("data") or []
            subscriptions.extend(data)
            if not page.get("has_more") or not data:
                return subscriptions
            starting_after = data[-1].get("id")


def _client(client=None):
    return client if client is not None else StripeClient()


def create_checkout_link(db_path, tenant, plan, success_url, cancel_url,
                         setup_fee_cents=None, client=None, today=None):
    """Staff-generated Checkout link for one tenant (design checkout
    flow v1). Creates/reuses the Stripe Customer, then a
    subscription-mode session: plan Price + optional one-time
    done-for-you setup line item at the agreed amount. Returns the
    session dict (id, url). Writes nothing but the customer link;
    entitlement arrives by webhook or not at all."""
    if plan not in PLANS:
        raise BillingError(f"unknown plan: {plan}")
    price_id = os.environ.get(PRICE_ENV[plan], "")
    if not price_id:
        raise BillingError(
            f"{PRICE_ENV[plan]} is not configured; create the catalog "
            "Price first"
        )
    if setup_fee_cents is not None:
        try:
            setup_fee_cents = int(setup_fee_cents)
        except (TypeError, ValueError):
            raise BillingError("setup fee must be a whole number of cents")
        if setup_fee_cents < 0 or setup_fee_cents > 10_000_000:
            raise BillingError("setup fee is out of range")
        if setup_fee_cents == 0:
            setup_fee_cents = None
    client = _client(client)
    customer_id = tenant.get("stripe_customer_id")
    if not customer_id:
        customer = client.create_customer(tenant)
        customer_id = customer.get("id")
        if not customer_id or not store.link_stripe_customer(
            db_path, tenant["id"], customer_id
        ):
            raise BillingError(
                "could not link the Stripe customer to this business"
            )
    line_items = [{"price": price_id, "quantity": 1}]
    if setup_fee_cents:
        line_items.append({
            "quantity": 1,
            "price_data": {
                "currency": "usd",
                "unit_amount": setup_fee_cents,
                "product_data": {"name": "Done-for-you setup"},
            },
        })
    metadata = {"tenant_id": str(tenant["id"]), "plan": plan}
    if setup_fee_cents:
        metadata["setup_fee_cents"] = str(setup_fee_cents)
    params = {
        "mode": "subscription",
        "customer": customer_id,
        "client_reference_id": str(tenant["id"]),
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items": line_items,
        "metadata": metadata,
        "subscription_data": {"metadata": metadata},
    }
    # Idempotency (design layer 3): a double-click on the same day
    # mints one session, not two.
    day = today or datetime.now(timezone.utc).date().isoformat()
    session = client.create_checkout_session(
        params, idempotency_key=f"checkout-{tenant['id']}-{plan}-{day}"
    )
    if not session.get("url"):
        raise BillingError("Stripe returned no checkout URL")
    return session


def create_portal_link(db_path, tenant, return_url, client=None):
    """Owner-only Billing Portal session (update card, invoices,
    cancel at period end). Authorization is the route's job; this
    refuses a tenant with no linked customer."""
    customer_id = tenant.get("stripe_customer_id")
    if not customer_id:
        raise BillingError(
            "no billing account yet; a checkout link comes first"
        )
    session = _client(client).create_portal_session(customer_id, return_url)
    if not session.get("url"):
        raise BillingError("Stripe returned no portal URL")
    return session


def reconcile(db_path, client=None, apply=False):
    """Diff Stripe subscriptions against the local mirror.

    Report-only by default (dry-run): drift is listed, nothing is
    written. With apply=True the only writes are status mirroring
    for matched subscriptions (and creating a missing mirror row
    when its tenant resolves) — design: never silently auto-fix
    beyond status mirroring. A local row with no provider twin is
    reported, never deleted."""
    provider = _client(client).list_subscriptions()
    local_rows = store.list_all_billing_subscriptions(db_path)
    local = {row["stripe_subscription_id"]: row for row in local_rows}
    drift = []
    mirrored = 0
    seen = set()
    for obj in provider:
        subscription_id = obj.get("id")
        if not subscription_id:
            continue
        seen.add(subscription_id)
        row = local.get(subscription_id)
        if row is None:
            tenant_id = _tenant_id_from(
                obj, db_path, subscription_id=subscription_id,
                customer_id=obj.get("customer"),
            )
            drift.append({
                "kind": "missing_local",
                "stripe_subscription_id": subscription_id,
                "tenant_id": tenant_id,
                "provider_status": obj.get("status"),
            })
            if apply and tenant_id is not None:
                _mirror_subscription(
                    db_path, obj, int(time.time()),
                    deleted=obj.get("status") == "canceled",
                )
                mirrored += 1
            continue
        differences = {}
        if row["status"] != obj.get("status"):
            differences["status"] = {
                "local": row["status"], "provider": obj.get("status"),
            }
        provider_period_end = _period_end_from(obj)
        if provider_period_end and \
                row.get("current_period_end") != provider_period_end:
            differences["current_period_end"] = {
                "local": row.get("current_period_end"),
                "provider": provider_period_end,
            }
        provider_cancel = 1 if obj.get("cancel_at_period_end") else 0
        if (row.get("cancel_at_period_end") or 0) != provider_cancel:
            differences["cancel_at_period_end"] = {
                "local": row.get("cancel_at_period_end"),
                "provider": provider_cancel,
            }
        if differences:
            drift.append({
                "kind": "mismatch",
                "stripe_subscription_id": subscription_id,
                "tenant_id": row["tenant_id"],
                "differences": differences,
            })
            if apply:
                fields = {
                    "status": obj.get("status") or row["status"],
                    "cancel_at_period_end": provider_cancel,
                }
                if provider_period_end:
                    fields["current_period_end"] = provider_period_end
                price_id = _price_id_from(obj, row)
                if price_id:
                    fields["stripe_price_id"] = price_id
                plan = _plan_from(obj, row)
                if plan:
                    fields["plan"] = plan
                if fields["status"] in SERVING_STATUSES:
                    fields["past_due_since"] = None
                store.save_billing_subscription(
                    db_path, subscription_id, **fields
                )
                mirrored += 1
    for subscription_id, row in local.items():
        if subscription_id not in seen:
            drift.append({
                "kind": "missing_provider",
                "stripe_subscription_id": subscription_id,
                "tenant_id": row["tenant_id"],
                "local_status": row["status"],
            })
    return {
        "checked_provider": len(provider),
        "checked_local": len(local_rows),
        "drift": drift,
        "applied": bool(apply),
        "mirrored": mirrored,
    }
