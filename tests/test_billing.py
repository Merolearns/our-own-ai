"""Inert billing core (docs/billing-design.md free build steps 1-2).

Flag off is production today: entitlement always passes, the webhook
refuses, and public routes answer byte-identically whether or not a
canceled subscription row exists. Flag on: a published agent serves
only while its tenant is entitled. No Stripe account, keys, SDK, or
network anywhere here; signatures are stdlib HMAC fixtures.
"""

import hashlib
import hmac
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import app as agent_app
import billing
import store

SALES_HOST = "sales.40.160.149.104.nip.io"
NOW = datetime(2027, 1, 15, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())
DAY = 86400


def make_tenant(db, slug="acme-yards", template="support", status="published",
                config=None):
    tenant_id = store.create_tenant(db, slug, "Acme Yards")
    brand = {**agent_app.AGENT_BRANDS["sales"], "id": slug,
             "name": "Acme Yards", "title": "Acme Yards",
             "line": "Acme Yards", "sub": "support"}
    store.create_agent(
        db, slug, tenant_id, template, "support.v1", brand,
        config or {"anonymous_chat": True, "allowed_origins": []},
        status=status,
    )
    return tenant_id


def sub_event(event_id="evt_1", status="active", created=EPOCH,
              tenant_id=None, subscription_id="sub_1",
              customer_id="cus_1", period_end=EPOCH + 30 * DAY,
              cancel_at_period_end=False, plan="support",
              event_type="customer.subscription.created"):
    obj = {
        "id": subscription_id,
        "customer": customer_id,
        "status": status,
        "current_period_end": period_end,
        "cancel_at_period_end": cancel_at_period_end,
        "metadata": {"plan": plan},
        "items": {"data": [{"price": {
            "id": "price_support", "unit_amount": 7900}}]},
    }
    if tenant_id is not None:
        obj["metadata"]["tenant_id"] = str(tenant_id)
    return {"id": event_id, "type": event_type, "created": created,
            "data": {"object": obj}}


def sign(payload: bytes, secret="whsec_test", timestamp=EPOCH):
    digest = hmac.new(
        secret.encode(), str(timestamp).encode() + b"." + payload,
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


# Signature ---------------------------------------------------------------


def test_signature_accepts_stripe_scheme_and_rejects_tampering():
    payload = b'{"id":"evt_1"}'
    header = sign(payload)
    assert billing.verify_signature(payload, header, "whsec_test", now=EPOCH)
    assert not billing.verify_signature(
        payload + b" ", header, "whsec_test", now=EPOCH)
    assert not billing.verify_signature(payload, header, "wrong", now=EPOCH)
    assert not billing.verify_signature(payload, "", "whsec_test", now=EPOCH)
    assert not billing.verify_signature(payload, header, "", now=EPOCH)
    assert not billing.verify_signature(payload, "garbage", "whsec_test",
                                        now=EPOCH)


def test_signature_rejects_stale_timestamp_and_accepts_second_v1():
    payload = b"{}"
    stale = sign(payload, timestamp=EPOCH - 3600)
    assert not billing.verify_signature(payload, stale, "whsec_test", now=EPOCH)
    good = sign(payload).split("v1=")[1]
    header = f"t={EPOCH},v1={'0' * 64},v1={good}"
    assert billing.verify_signature(payload, header, "whsec_test", now=EPOCH)


# Entitlement state machine ----------------------------------------------


def _sub(status, period_end=NOW + timedelta(days=30), **kw):
    return {"status": status,
            "current_period_end": period_end.isoformat(),
            "cancel_at_period_end": 0, **kw}


@pytest.mark.parametrize("status,entitled", [
    ("trialing", True), ("active", True), ("past_due", True),
    ("unpaid", False), ("canceled", False), ("incomplete", False),
    ("incomplete_expired", False), ("paused", False),
    ("some_future_status", False),
])
def test_entitlement_by_status(status, entitled):
    result = billing.entitlement(_sub(status), now=NOW)
    assert result["entitled"] is entitled


def test_entitlement_no_subscription_and_grace_boundary():
    assert billing.entitlement(None, now=NOW)["reason"] == "no_subscription"
    period_end = NOW - timedelta(days=3)
    sub = _sub("past_due", period_end=period_end)
    grace = billing.entitlement(sub, now=NOW)
    assert grace["entitled"] and grace["reason"] == "past_due_grace"
    assert grace["grace_until"][:10] == (
        period_end + timedelta(days=7)).date().isoformat()
    expired = billing.entitlement(
        sub, now=period_end + timedelta(days=7, seconds=1))
    assert not expired["entitled"]
    assert expired["reason"] == "past_due_grace_expired"


def test_cancel_at_period_end_serves_until_period_end():
    sub = _sub("active", cancel_at_period_end=1)
    assert billing.entitlement(sub, now=NOW)["entitled"]
    after = billing.entitlement(sub, now=NOW + timedelta(days=31))
    assert not after["entitled"]
    assert after["reason"] == "canceled_period_ended"


# Schema ------------------------------------------------------------------


def test_billing_schema_additive_on_existing_database(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT UNIQUE"
        " NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT"
        " 'active', plan TEXT NOT NULL DEFAULT 'trial',"
        " monthly_budget_usd REAL NOT NULL DEFAULT 5.0,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO tenants (slug, name, created_at, updated_at)"
        " VALUES ('old-co', 'Old Co', 'x', 'x')")
    conn.commit()
    conn.close()
    store.init_db(path)
    store.init_db(path)  # idempotent on every startup
    conn = sqlite3.connect(path)
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    tenant_cols = {row[1] for row in conn.execute("PRAGMA table_info(tenants)")}
    conn.close()
    assert {"billing_subscriptions", "billing_events"} <= tables
    assert "stripe_customer_id" in tenant_cols
    assert store.get_tenant(path, "old-co")["stripe_customer_id"] is None


def test_link_stripe_customer_first_link_wins(db):
    one = make_tenant(db, "one-co")
    two = make_tenant(db, "two-co")
    assert store.link_stripe_customer(db, one, "cus_1")
    assert store.link_stripe_customer(db, one, "cus_1")
    assert not store.link_stripe_customer(db, one, "cus_other")
    assert not store.link_stripe_customer(db, two, "cus_1")
    assert store.tenant_by_stripe_customer(db, "cus_1")["id"] == one


# Webhook handling ----------------------------------------------------------


def test_subscription_created_mirrors_and_entitles(db, monkeypatch):
    tenant_id = make_tenant(db)
    outcome = billing.process_event(db, sub_event(tenant_id=tenant_id))
    assert outcome["handled"] and not outcome["duplicate"]
    row = store.latest_billing_subscription(db, tenant_id)
    assert row["status"] == "active" and row["plan"] == "support"
    assert store.get_tenant_by_id(db, tenant_id)["stripe_customer_id"] == "cus_1"
    monkeypatch.setenv("BILLING_ENABLED", "1")
    assert billing.agent_entitled(db, "acme-yards", now=NOW)


def test_duplicate_delivery_is_noop(db):
    tenant_id = make_tenant(db)
    event = sub_event(tenant_id=tenant_id)
    billing.process_event(db, event)
    again = billing.process_event(
        db, sub_event(tenant_id=tenant_id, status="canceled"))
    assert again["duplicate"]
    assert store.latest_billing_subscription(db, tenant_id)["status"] == "active"


def test_unprocessed_ledger_row_reprocesses_on_retry(db):
    tenant_id = make_tenant(db)
    event = sub_event(tenant_id=tenant_id)
    # Simulate a handler failure after the ledger insert.
    assert store.record_billing_event(db, "evt_1", event["type"])
    outcome = billing.process_event(db, event)
    assert not outcome["duplicate"] and outcome["handled"]
    assert store.latest_billing_subscription(db, tenant_id)["status"] == "active"


def test_out_of_order_event_does_not_rewind_state(db):
    tenant_id = make_tenant(db)
    billing.process_event(db, sub_event(
        "evt_new", status="canceled", created=EPOCH + DAY,
        tenant_id=tenant_id, event_type="customer.subscription.deleted"))
    stale = billing.process_event(db, sub_event(
        "evt_old", status="active", created=EPOCH, tenant_id=tenant_id,
        event_type="customer.subscription.updated"))
    assert stale["reason"] == "stale_event"
    assert store.latest_billing_subscription(db, tenant_id)["status"] == "canceled"


def test_checkout_links_without_granting_entitlement(db):
    tenant_id = make_tenant(db)
    event = {
        "id": "evt_co", "type": "checkout.session.completed",
        "created": EPOCH,
        "data": {"object": {
            "id": "cs_1", "customer": "cus_9", "subscription": "sub_9",
            "client_reference_id": str(tenant_id),
            "metadata": {"plan": "lead", "setup_fee_cents": "25000"},
        }},
    }
    outcome = billing.process_event(db, event)
    assert outcome["handled"]
    row = store.latest_billing_subscription(db, tenant_id)
    assert row["plan"] == "lead" and row["setup_fee_cents"] == 25000
    assert not billing.entitlement(row, now=NOW)["entitled"]
    # The subscription event then activates; checkout replayed after
    # (new event id) must not downgrade the mirrored status.
    billing.process_event(db, sub_event(
        "evt_sub", tenant_id=tenant_id, subscription_id="sub_9",
        customer_id="cus_9", plan="lead"))
    event["id"] = "evt_co2"
    billing.process_event(db, event)
    assert store.latest_billing_subscription(db, tenant_id)["status"] == "active"


def test_invoice_failure_grace_then_paid_clears(db):
    tenant_id = make_tenant(db)
    billing.process_event(db, sub_event(tenant_id=tenant_id))
    failed = {
        "id": "evt_fail", "type": "invoice.payment_failed",
        "created": EPOCH + 30 * DAY,
        "data": {"object": {"id": "in_1", "customer": "cus_1",
                            "subscription": "sub_1"}},
    }
    billing.process_event(db, failed)
    row = store.latest_billing_subscription(db, tenant_id)
    assert row["status"] == "past_due" and row["past_due_since"]
    paid = {
        "id": "evt_paid", "type": "invoice.paid",
        "created": EPOCH + 32 * DAY,
        "data": {"object": {
            "id": "in_1", "customer": "cus_1", "subscription": "sub_1",
            "lines": {"data": [{"period": {"end": EPOCH + 62 * DAY}}]},
        }},
    }
    billing.process_event(db, paid)
    row = store.latest_billing_subscription(db, tenant_id)
    assert row["status"] == "active" and row["past_due_since"] is None
    assert row["current_period_end"][:10] == datetime.fromtimestamp(
        EPOCH + 62 * DAY, tz=timezone.utc).date().isoformat()


def test_unknown_tenant_and_unknown_event_still_ledgered(db):
    outcome = billing.process_event(db, sub_event(tenant_id=99999))
    assert not outcome["handled"] and outcome["reason"] == "unknown_tenant"
    assert store.latest_billing_subscription(db, 99999) is None
    ignored = billing.process_event(db, {
        "id": "evt_x", "type": "payment_intent.created",
        "created": EPOCH, "data": {"object": {"id": "pi_1"}},
    })
    assert ignored["handled"] and ignored["reason"] == "ignored"


def test_refund_and_dispute_flag_for_review_not_pause(db):
    tenant_id = make_tenant(db)
    billing.process_event(db, sub_event(tenant_id=tenant_id))
    for event_id, event_type in (
            ("evt_r", "charge.refunded"),
            ("evt_d", "charge.dispute.created")):
        outcome = billing.process_event(db, {
            "id": event_id, "type": event_type, "created": EPOCH + DAY,
            "data": {"object": {"id": "ch_1", "customer": "cus_1"}},
        })
        assert outcome["handled"]
    row = store.latest_billing_subscription(db, tenant_id)
    assert row["flagged_for_review"] == 1
    assert row["flag_reason"] == "charge.dispute.created"
    assert billing.entitlement(row, now=NOW)["entitled"]


def test_export_and_delete_include_billing_rows(db):
    tenant_id = make_tenant(db)
    billing.process_event(db, sub_event(tenant_id=tenant_id))
    export = store.export_tenant_data(db, tenant_id)
    assert export["billing_subscriptions"][0]["status"] == "active"
    counts = store.delete_tenant_data(db, tenant_id)
    assert counts["billing_subscriptions"] == 1
    assert counts["billing_events"] == 1
    assert store.latest_billing_subscription(db, tenant_id) is None


# HTTP: flag off = today, flag on = gated -----------------------------------


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def test_flag_off_routes_byte_identical_with_canceled_subscription(web):
    db = web.config["DB_PATH"]
    tenant_id = make_tenant(db)
    client = web.test_client()
    paths = ["/welcome", "/pricing", "/t/acme-yards"]

    def normalized(path):
        # The CSRF token rotates per render, billing or not; normalize
        # only that, everything else must be byte-identical.
        data = client.get(path, headers={"Host": SALES_HOST}).data
        return re.sub(rb'(name="csrf[-_]token"[^>]*content=")[^"]+',
                      rb"\1TOKEN", re.sub(
                          rb'(name="csrf_token" value=")[^"]+',
                          rb"\1TOKEN", data))

    before = {p: normalized(p) for p in paths}
    billing.process_event(db, sub_event(
        tenant_id=tenant_id, status="canceled",
        event_type="customer.subscription.deleted"))
    after = {p: normalized(p) for p in paths}
    assert before == after
    assert client.get("/t/acme-yards",
                      headers={"Host": SALES_HOST}).status_code == 200
    # Webhook refuses entirely while the flag is off.
    payload = json.dumps(sub_event(tenant_id=tenant_id)).encode()
    response = client.post(
        "/billing/webhook", data=payload,
        headers={"Stripe-Signature": sign(payload),
                 "Content-Type": "application/json"})
    assert response.status_code == 404


def test_flag_on_gates_tenant_chat_embed_and_host(web, monkeypatch):
    db = web.config["DB_PATH"]
    tenant_id = make_tenant(db, config={
        "anonymous_chat": True,
        "allowed_origins": ["https://example.com"],
    })
    owner_id = store.create_user(
        db, "owner1", agent_app.auth.hash_password("password123"))
    store.add_membership(db, tenant_id, owner_id, "owner")
    monkeypatch.setenv("BILLING_ENABLED", "1")
    client = web.test_client()
    # No subscription: hosted page, chat API, and embed all pause.
    assert client.get("/t/acme-yards",
                      headers={"Host": SALES_HOST}).status_code == 404
    assert client.post("/api/t/acme-yards/chat", json={"message": "hi"},
                       headers={"Host": SALES_HOST}).status_code == 404
    assert client.get("/embed/acme-yards",
                      headers={"Host": SALES_HOST}).status_code == 404
    # The sales host agent has no subscription either: paused.
    assert client.get("/", headers={"Host": SALES_HOST}).status_code == 404
    # Owner preview still works; staff surfaces are not gated.
    owner = web.test_client()
    assert owner.post(
        "/login", data={"username": "owner1", "password": "password123"},
        headers={"Host": SALES_HOST}).status_code == 302
    assert owner.get("/t/acme-yards?preview=1",
                     headers={"Host": SALES_HOST}).status_code == 200
    # Active subscription: everything serves again.
    billing.process_event(db, sub_event(
        tenant_id=tenant_id, created=int(datetime.now(timezone.utc).timestamp()),
        period_end=int(datetime.now(timezone.utc).timestamp()) + 30 * DAY))
    assert client.get("/t/acme-yards",
                      headers={"Host": SALES_HOST}).status_code == 200
    assert client.get("/embed/acme-yards",
                      headers={"Host": SALES_HOST}).status_code == 200


def test_flag_on_showcase_never_billed(web, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "1")
    client = web.test_client()
    assert client.post(
        "/register",
        data={"username": "alice", "password": "password123"}).status_code == 302
    assert client.get("/").status_code == 200


def test_webhook_route_signature_and_mirroring(web, monkeypatch):
    db = web.config["DB_PATH"]
    tenant_id = make_tenant(db)
    monkeypatch.setenv("BILLING_ENABLED", "1")
    client = web.test_client()
    payload = json.dumps(sub_event(
        tenant_id=tenant_id,
        created=int(datetime.now(timezone.utc).timestamp()))).encode()
    # Enabled but no secret: fail closed.
    assert client.post(
        "/billing/webhook", data=payload,
        headers={"Content-Type": "application/json"}).status_code == 503
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    now = int(datetime.now(timezone.utc).timestamp())
    bad = client.post(
        "/billing/webhook", data=payload,
        headers={"Stripe-Signature": sign(payload, secret="wrong",
                                          timestamp=now),
                 "Content-Type": "application/json"})
    assert bad.status_code == 400
    good = client.post(
        "/billing/webhook", data=payload,
        headers={"Stripe-Signature": sign(payload, timestamp=now),
                 "Content-Type": "application/json"})
    assert good.status_code == 200
    assert store.latest_billing_subscription(db, tenant_id)["status"] == "active"
    replay = client.post(
        "/billing/webhook", data=payload,
        headers={"Stripe-Signature": sign(payload, timestamp=now),
                 "Content-Type": "application/json"})
    assert replay.status_code == 200


def test_staff_billing_panel_scoped_and_read_only(web):
    db = web.config["DB_PATH"]
    tenant_id = make_tenant(db)
    billing.process_event(db, sub_event(tenant_id=tenant_id))
    store.create_user(db, "sam", agent_app.auth.hash_password("password123"),
                      "staff")
    staff = web.test_client()
    assert staff.post(
        "/login", data={"username": "sam", "password": "password123"},
        headers={"Host": SALES_HOST}).status_code == 302
    page = staff.get("/staff/billing", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "Acme Yards" in page.text and "Billing is off" in page.text
    assert "Support agent" in page.text and "active" in page.text
    # Tenant staff on their own host see only their business: a sales
    # tenant member sees Merolearns Studio, never Acme Yards.
    sales_tenant = store.get_tenant(db, "merolearns-studio")
    member_id = store.create_user(
        db, "member1", agent_app.auth.hash_password("password123"))
    store.add_membership(db, sales_tenant["id"], member_id, "staff")
    member = web.test_client()
    assert member.post(
        "/login", data={"username": "member1", "password": "password123"},
        headers={"Host": SALES_HOST}).status_code == 302
    page = member.get("/staff/billing", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "Merolearns Studio" in page.text
    assert "Acme Yards" not in page.text
    # A plain customer with no membership is refused.
    anon = web.test_client()
    assert anon.get("/staff/billing",
                    headers={"Host": SALES_HOST}).status_code == 302
    store.create_user(db, "plain1", agent_app.auth.hash_password("password123"))
    plain = web.test_client()
    assert plain.post(
        "/login", data={"username": "plain1", "password": "password123"},
        headers={"Host": SALES_HOST}).status_code == 302
    assert plain.get("/staff/billing",
                     headers={"Host": SALES_HOST}).status_code == 403
