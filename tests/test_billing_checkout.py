"""Checkout-link creation, owner portal, reconciliation.

All inert without BILLING_ENABLED + STRIPE_SECRET_KEY + plan Price
IDs. The Stripe client is fake-injected everywhere here; nothing
touches the network, no account or keys exist.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import app as agent_app
import auth
import billing
import store
from tools import billing_reconcile

SALES_HOST = "sales.40.160.149.104.nip.io"
NOW = datetime(2027, 1, 15, tzinfo=timezone.utc)
EPOCH = int(NOW.timestamp())
DAY = 86400


class FakeStripe:
    def __init__(self, subscriptions=None):
        self.calls = []
        self.subscriptions = subscriptions or []

    def create_customer(self, tenant):
        self.calls.append(("create_customer", tenant["id"]))
        return {"id": f"cus_{tenant['id']}"}

    def create_checkout_session(self, params, idempotency_key):
        self.calls.append(("checkout", params, idempotency_key))
        return {"id": "cs_test", "url": "https://checkout.example/cs_test"}

    def create_portal_session(self, customer_id, return_url):
        self.calls.append(("portal", customer_id, return_url))
        return {"id": "bps_test", "url": "https://portal.example/bps_test"}

    def list_subscriptions(self):
        self.calls.append(("list_subscriptions",))
        return self.subscriptions


@pytest.fixture
def billing_on(monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "1")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fake")
    monkeypatch.setenv("STRIPE_PRICE_SUPPORT", "price_support")
    monkeypatch.setenv("STRIPE_PRICE_LEAD", "price_lead")


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def make_business(db, slug="acme-yards"):
    tenant_id = store.create_tenant(db, slug, "Acme Yards")
    brand = {**agent_app.AGENT_BRANDS["sales"], "id": slug,
             "name": "Acme Yards", "title": "Acme Yards",
             "line": "Acme Yards", "sub": "support"}
    store.create_agent(
        db, slug, tenant_id, "support", "support.v1", brand,
        {"anonymous_chat": True, "allowed_origins": []},
        status="published",
    )
    owner_id = store.create_user(
        db, f"owner-{slug}", auth.hash_password("password123"),
        email=f"owner-{slug}@example.com",
    )
    store.add_membership(db, tenant_id, owner_id, "owner")
    return tenant_id, owner_id


def login(web, username):
    client = web.test_client()
    assert client.post(
        "/login", data={"username": username, "password": "password123"},
        headers={"Host": SALES_HOST},
    ).status_code == 302
    return client


def provider_sub(subscription_id="sub_1", status="active",
                 tenant_id=None, customer_id="cus_1",
                 period_end=EPOCH + 30 * DAY, cancel=False):
    obj = {
        "id": subscription_id,
        "customer": customer_id,
        "status": status,
        "current_period_end": period_end,
        "cancel_at_period_end": cancel,
        "metadata": {"plan": "support"},
        "items": {"data": [{"price": {
            "id": "price_support", "unit_amount": 7900}}]},
    }
    if tenant_id is not None:
        obj["metadata"]["tenant_id"] = str(tenant_id)
    return obj


# Checkout link units --------------------------------------------------------


def test_checkout_link_creates_customer_and_session(db, billing_on):
    tenant_id, _ = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    fake = FakeStripe()
    session = billing.create_checkout_link(
        db, tenant, "lead", "https://x/onboarding",
        "https://x/onboarding", setup_fee_cents=25000, client=fake,
        today="2027-01-15",
    )
    assert session["url"] == "https://checkout.example/cs_test"
    assert fake.calls[0] == ("create_customer", tenant_id)
    _kind, params, idempotency = fake.calls[1]
    assert idempotency == f"checkout-{tenant_id}-lead-2027-01-15"
    assert params["mode"] == "subscription"
    assert params["customer"] == f"cus_{tenant_id}"
    assert params["client_reference_id"] == str(tenant_id)
    assert params["metadata"] == {
        "tenant_id": str(tenant_id), "plan": "lead",
        "setup_fee_cents": "25000",
    }
    assert params["subscription_data"]["metadata"] == params["metadata"]
    assert params["line_items"][0] == {"price": "price_lead",
                                       "quantity": 1}
    setup = params["line_items"][1]
    assert setup["price_data"]["unit_amount"] == 25000
    assert setup["price_data"]["currency"] == "usd"
    # Customer linked; no subscription/entitlement invented locally.
    assert store.get_tenant_by_id(db, tenant_id)["stripe_customer_id"] \
        == f"cus_{tenant_id}"
    assert store.latest_billing_subscription(db, tenant_id) is None
    # Second link reuses the customer, no setup line when none agreed.
    tenant = store.get_tenant_by_id(db, tenant_id)
    billing.create_checkout_link(
        db, tenant, "support", "https://x/onboarding",
        "https://x/onboarding", client=fake, today="2027-01-15",
    )
    assert [c[0] for c in fake.calls].count("create_customer") == 1
    assert len(fake.calls[-1][1]["line_items"]) == 1


def test_checkout_link_refuses_bad_inputs(db, billing_on, monkeypatch):
    tenant_id, _ = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    fake = FakeStripe()
    with pytest.raises(billing.BillingError):
        billing.create_checkout_link(
            db, tenant, "enterprise", "https://x", "https://x",
            client=fake)
    with pytest.raises(billing.BillingError):
        billing.create_checkout_link(
            db, tenant, "support", "https://x", "https://x",
            setup_fee_cents=-5, client=fake)
    monkeypatch.delenv("STRIPE_PRICE_SUPPORT")
    assert not billing.checkout_configured("support")
    with pytest.raises(billing.BillingError):
        billing.create_checkout_link(
            db, tenant, "support", "https://x", "https://x", client=fake)
    assert fake.calls == []


def test_form_encoding_matches_stripe_shape():
    pairs = dict(billing._flatten_params({
        "mode": "subscription",
        "line_items": [{"price": "price_1", "quantity": 1},
                       {"price_data": {"unit_amount": 500}}],
        "metadata": {"tenant_id": "7"},
        "skip": None,
    }))
    assert pairs == {
        "mode": "subscription",
        "line_items[0][price]": "price_1",
        "line_items[0][quantity]": 1,
        "line_items[1][price_data][unit_amount]": 500,
        "metadata[tenant_id]": "7",
    }


def test_portal_link_requires_customer(db, billing_on):
    tenant_id, _ = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    fake = FakeStripe()
    with pytest.raises(billing.BillingError):
        billing.create_portal_link(
            db, tenant, "https://x/onboarding", client=fake)
    store.link_stripe_customer(db, tenant_id, "cus_42")
    tenant = store.get_tenant_by_id(db, tenant_id)
    session = billing.create_portal_link(
        db, tenant, "https://x/onboarding", client=fake)
    assert session["url"] == "https://portal.example/bps_test"
    assert fake.calls == [("portal", "cus_42", "https://x/onboarding")]


# Reconciliation ---------------------------------------------------------------


def test_reconcile_dry_run_reports_without_writing(db, billing_on):
    tenant_id, _ = make_business(db)
    store.save_billing_subscription(
        db, "sub_1", tenant_id=tenant_id, plan="support",
        status="active",
        current_period_end=billing._iso(EPOCH + 30 * DAY),
    )
    store.save_billing_subscription(
        db, "sub_gone", tenant_id=tenant_id, plan="support",
        status="active",
    )
    fake = FakeStripe(subscriptions=[
        provider_sub("sub_1", status="past_due", tenant_id=tenant_id),
        provider_sub("sub_new", tenant_id=tenant_id,
                     customer_id="cus_new"),
    ])
    report = billing.reconcile(db, client=fake)
    assert report["checked_provider"] == 2
    assert report["checked_local"] == 2
    assert report["mirrored"] == 0 and not report["applied"]
    kinds = {(d["kind"], d["stripe_subscription_id"])
             for d in report["drift"]}
    assert kinds == {("mismatch", "sub_1"),
                     ("missing_local", "sub_new"),
                     ("missing_provider", "sub_gone")}
    mismatch = next(d for d in report["drift"] if d["kind"] == "mismatch")
    assert mismatch["differences"]["status"] == {
        "local": "active", "provider": "past_due"}
    # Dry-run wrote nothing.
    assert store.get_billing_subscription(db, "sub_1")["status"] == "active"
    assert store.get_billing_subscription(db, "sub_new") is None


def test_reconcile_apply_mirrors_status_only(db, billing_on):
    tenant_id, _ = make_business(db)
    store.save_billing_subscription(
        db, "sub_1", tenant_id=tenant_id, plan="support",
        status="active",
        current_period_end=billing._iso(EPOCH + 30 * DAY),
    )
    store.save_billing_subscription(
        db, "sub_gone", tenant_id=tenant_id, plan="support",
        status="active",
    )
    fake = FakeStripe(subscriptions=[
        provider_sub("sub_1", status="canceled", cancel=True,
                     tenant_id=tenant_id),
        provider_sub("sub_new", tenant_id=tenant_id,
                     customer_id="cus_new"),
        provider_sub("sub_orphan", tenant_id=99999,
                     customer_id="cus_orphan"),
    ])
    report = billing.reconcile(db, client=fake, apply=True)
    assert report["applied"] and report["mirrored"] == 2
    row = store.get_billing_subscription(db, "sub_1")
    assert row["status"] == "canceled"
    assert row["cancel_at_period_end"] == 1
    assert store.get_billing_subscription(db, "sub_new")["status"] \
        == "active"
    # Unknown-tenant and missing-provider rows are reported, untouched.
    assert store.get_billing_subscription(db, "sub_orphan") is None
    assert store.get_billing_subscription(db, "sub_gone") is not None
    # Second run: only the two unfixable drifts remain.
    again = billing.reconcile(db, client=fake, apply=True)
    assert {d["kind"] for d in again["drift"]} == {
        "missing_local", "missing_provider"}


def test_reconcile_tool_skips_unconfigured_and_dry_runs(
        db, monkeypatch, capsys):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert billing_reconcile.main(["--db", db]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["skipped"] and out["dry_run"]
    fake = FakeStripe(subscriptions=[])
    assert billing_reconcile.main(["--db", db], client=fake) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] and out["drift"] == []
    assert billing_reconcile.main(
        ["--db", db, "--apply"], client=fake) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["applied"] and not out["dry_run"]


# Routes --------------------------------------------------------------------


def test_checkout_route_flag_off_and_platform_staff_only(web, billing_on):
    db = web.config["DB_PATH"]
    tenant_id, _ = make_business(db)
    store.create_user(db, "sam", auth.hash_password("password123"),
                      "staff")
    fake = FakeStripe()
    web.config["STRIPE_CLIENT"] = fake
    staff = login(web, "sam")
    # billing_on fixture set the flag; first prove the panel offers it.
    page = staff.get("/staff/billing", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "Create checkout link" in page.text
    page = staff.post(
        f"/staff/billing/{tenant_id}/checkout",
        data={"plan": "support", "setup_fee": "250.00"},
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert "https://checkout.example/cs_test" in page.text
    _kind, params, _key = fake.calls[-1]
    assert params["line_items"][1]["price_data"]["unit_amount"] == 25000
    # Bad setup fee creates nothing.
    calls_before = len(fake.calls)
    page = staff.post(
        f"/staff/billing/{tenant_id}/checkout",
        data={"plan": "support", "setup_fee": "12.345"},
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert "Setup fee must be" in page.text
    assert len(fake.calls) == calls_before
    # Tenant staff member cannot mint links (platform staff only).
    member_id = store.create_user(
        db, "member", auth.hash_password("password123"),
        email="member@example.com")
    store.add_membership(db, tenant_id, member_id, "staff")
    member = login(web, "member")
    assert member.post(
        f"/staff/billing/{tenant_id}/checkout",
        data={"plan": "support"}, headers={"Host": SALES_HOST},
    ).status_code == 404
    # Unknown tenant is 404 for platform staff too.
    assert staff.post(
        "/staff/billing/99999/checkout", data={"plan": "support"},
        headers={"Host": SALES_HOST},
    ).status_code == 404


def test_checkout_route_unconfigured_creates_nothing(web, monkeypatch):
    db = web.config["DB_PATH"]
    tenant_id, _ = make_business(db)
    store.create_user(db, "sam", auth.hash_password("password123"),
                      "staff")
    fake = FakeStripe()
    web.config["STRIPE_CLIENT"] = fake
    staff = login(web, "sam")
    # Flag off (web fixture): panel shows no enabled checkout, POST
    # refuses with a plain message and never calls Stripe.
    page = staff.post(
        f"/staff/billing/{tenant_id}/checkout",
        data={"plan": "support"}, headers={"Host": SALES_HOST},
        follow_redirects=True,
    )
    assert "not configured" in page.text
    assert fake.calls == []


def test_portal_route_owner_only_and_flag_gated(web, billing_on):
    db = web.config["DB_PATH"]
    tenant_id, _ = make_business(db)
    other_tenant, _ = make_business(db, slug="other-co")
    store.link_stripe_customer(db, tenant_id, "cus_42")
    fake = FakeStripe()
    web.config["STRIPE_CLIENT"] = fake
    owner = login(web, "owner-acme-yards")
    resp = owner.post("/billing/portal/acme-yards",
                      headers={"Host": SALES_HOST})
    assert resp.status_code == 302
    assert resp.headers["Location"] == "https://portal.example/bps_test"
    # Staff-role member: 404, no portal session.
    member_id = store.create_user(
        db, "member", auth.hash_password("password123"),
        email="member@example.com")
    store.add_membership(db, tenant_id, member_id, "staff")
    member = login(web, "member")
    assert member.post(
        "/billing/portal/acme-yards", headers={"Host": SALES_HOST}
    ).status_code == 404
    # Owner of another tenant: 404 cross-tenant.
    other_owner = login(web, "owner-other-co")
    assert other_owner.post(
        "/billing/portal/acme-yards", headers={"Host": SALES_HOST}
    ).status_code == 404
    assert [c[0] for c in fake.calls] == ["portal"]
    assert other_tenant
    # Flag off: the route does not exist.
    import os
    os.environ.pop("BILLING_ENABLED", None)
    try:
        assert owner.post(
            "/billing/portal/acme-yards", headers={"Host": SALES_HOST}
        ).status_code == 404
    finally:
        os.environ["BILLING_ENABLED"] = "1"
    # Owner with no billing account gets a plain message, no session.
    resp = other_owner.post(
        "/billing/portal/other-co", headers={"Host": SALES_HOST},
        follow_redirects=True,
    )
    assert "no billing account yet" in resp.text
    assert [c[0] for c in fake.calls] == ["portal"]


def test_reconcile_period_end_drift_uses_provider_value(db, billing_on):
    tenant_id, _ = make_business(db)
    store.save_billing_subscription(
        db, "sub_1", tenant_id=tenant_id, plan="support",
        status="active",
        current_period_end=billing._iso(EPOCH + 30 * DAY),
    )
    fake = FakeStripe(subscriptions=[
        provider_sub("sub_1", tenant_id=tenant_id,
                     period_end=EPOCH + 60 * DAY),
    ])
    report = billing.reconcile(db, client=fake, apply=True)
    assert report["mirrored"] == 1
    row = store.get_billing_subscription(db, "sub_1")
    expected = (NOW + timedelta(days=60)).isoformat(timespec="seconds")
    assert row["current_period_end"] == expected
