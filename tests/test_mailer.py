"""Inert mailer core (docs/mail-design.md free build steps 1-3).

Flag off is production today: reset/verify routes 404, signup and
login behave exactly as before, notification hooks only enqueue.
Flag on (fake provider, no network): tokens are hashed, single-use,
expiring; request answers never reveal whether an email has an
account; notification bodies carry no contact PII.
"""

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import app as agent_app
import auth
import mailer
import store

SALES_HOST = "sales.40.160.149.104.nip.io"


class FakeProvider:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def send(self, to_email, subject, body_text):
        if self.fail:
            raise RuntimeError("provider down")
        self.sent.append((to_email, subject, body_text))
        return f"msg_{len(self.sent)}"


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["WTF_CSRF_ENABLED"] = False
    application.config["TESTING"] = True
    return application


@pytest.fixture
def mail_on(monkeypatch):
    monkeypatch.setenv("MAIL_ENABLED", "1")
    monkeypatch.setenv("MAIL_API_KEY", "re_test")
    monkeypatch.setenv("MAIL_FROM", "Merolearns Studio <mail@example.com>")
    monkeypatch.setenv("APP_BASE_URL", "https://sales.example.com")


def make_user(db, username="owner", email="owner@example.com",
              password="correct horse", verified=False):
    user_id = store.create_user(
        db, username, auth.hash_password(password), email=email
    )
    if verified:
        store.mark_email_verified(db, user_id)
    return user_id


def make_tenant_with_member(db, verified=True, notify=1):
    tenant_id = store.create_tenant(db, "acme-yards", "Acme Yards")
    brand = {**agent_app.AGENT_BRANDS["sales"], "id": "acme-yards",
             "name": "Acme Yards", "title": "Acme Yards",
             "line": "Acme Yards", "sub": "support"}
    store.create_agent(
        db, "acme-yards", tenant_id, "support", "support.v1", brand,
        {"anonymous_chat": True, "allowed_origins": []}, status="published",
    )
    user_id = make_user(db, verified=verified)
    if not notify:
        with sqlite3.connect(db) as conn:
            conn.execute(
                "UPDATE users SET notify_email = 0 WHERE id = ?", (user_id,)
            )
    store.add_membership(db, tenant_id, user_id, "owner")
    return tenant_id, user_id


# Flag gate ---------------------------------------------------------------


def test_enabled_requires_flag_key_and_from(monkeypatch):
    monkeypatch.delenv("MAIL_ENABLED", raising=False)
    monkeypatch.delenv("MAIL_API_KEY", raising=False)
    monkeypatch.delenv("MAIL_FROM", raising=False)
    assert not mailer.enabled()
    monkeypatch.setenv("MAIL_ENABLED", "1")
    assert not mailer.enabled()
    monkeypatch.setenv("MAIL_API_KEY", "re_test")
    assert not mailer.enabled()
    monkeypatch.setenv("MAIL_FROM", "a@example.com")
    assert mailer.enabled()
    monkeypatch.setenv("MAIL_ENABLED", "0")
    assert not mailer.enabled()


def test_flag_off_routes_404_and_auth_unchanged(web, tmp_path):
    client = web.test_client()
    db = str(tmp_path / "web.db")
    make_user(db)
    for path in ("/forgot-password", "/reset-password/x",
                 "/verify-email/request", "/verify-email/x"):
        assert client.get(path).status_code == 404, path
        assert client.post(path, data={"email": "owner@example.com"}).status_code == 404
    # Login page shows no forgot link; login itself still works.
    page = client.get("/login")
    assert b"Forgot your password" not in page.data
    resp = client.post(
        "/login", data={"username": "owner", "password": "correct horse"}
    )
    assert resp.status_code == 302
    # Signup copy still states no mail; signup still works, no outbox.
    client2 = web.test_client()
    page = client2.get("/signup", headers={"Host": SALES_HOST})
    assert b"does not send mail" in page.data
    resp = client2.post(
        "/signup",
        data={"username": "newbie", "password": "correct horse",
              "email": "newbie@example.com", "agree_terms": "1",
              "age_18": "1"},
        headers={"Host": SALES_HOST},
    )
    assert resp.status_code == 302
    assert store.list_mail_outbox(db) == []


# Tokens --------------------------------------------------------------------


def test_token_hash_stored_single_use_and_expiry(db):
    user_id = make_user(db)
    raw = mailer.create_token(db, user_id, mailer.PURPOSE_PASSWORD_RESET)
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT token_hash, used_at FROM mail_tokens"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == hashlib.sha256(raw.encode()).hexdigest()
    assert raw not in rows[0][0]
    assert mailer.lookup_token(db, raw, mailer.PURPOSE_PASSWORD_RESET) == user_id
    # Wrong purpose never matches.
    assert mailer.lookup_token(db, raw, mailer.PURPOSE_EMAIL_VERIFY) is None
    assert mailer.consume_token(db, raw, mailer.PURPOSE_PASSWORD_RESET) == user_id
    # Single use: second consume and lookup both fail.
    assert mailer.consume_token(db, raw, mailer.PURPOSE_PASSWORD_RESET) is None
    assert mailer.lookup_token(db, raw, mailer.PURPOSE_PASSWORD_RESET) is None


def test_new_token_invalidates_previous_and_expiry(db):
    user_id = make_user(db)
    first = mailer.create_token(db, user_id, mailer.PURPOSE_EMAIL_VERIFY)
    second = mailer.create_token(db, user_id, mailer.PURPOSE_EMAIL_VERIFY)
    assert mailer.lookup_token(db, first, mailer.PURPOSE_EMAIL_VERIFY) is None
    assert mailer.lookup_token(db, second, mailer.PURPOSE_EMAIL_VERIFY) == user_id
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    assert mailer.lookup_token(
        db, second, mailer.PURPOSE_EMAIL_VERIFY, now=later
    ) is None
    assert mailer.consume_token(
        db, second, mailer.PURPOSE_EMAIL_VERIFY, now=later
    ) is None


# Enqueue / suppression / flush ----------------------------------------------


def test_enqueue_disabled_queues_without_sending(db, monkeypatch):
    monkeypatch.delenv("MAIL_ENABLED", raising=False)
    fake = FakeProvider()
    outbox_id = mailer.enqueue(
        db, "a@example.com", "lead_notification", "Hi", "body",
        provider=fake,
    )
    assert fake.sent == []
    row = store.list_mail_outbox(db)[0]
    assert row["id"] == outbox_id and row["status"] == "queued"


def test_enqueue_enabled_sends_and_redacts_token_body(db, mail_on):
    fake = FakeProvider()
    mailer.enqueue(
        db, "a@example.com", "password_reset", "Reset",
        "link https://x/reset-password/SECRETTOKEN",
        sensitive=True, provider=fake,
    )
    assert len(fake.sent) == 1
    assert "SECRETTOKEN" in fake.sent[0][2]
    row = store.list_mail_outbox(db)[0]
    assert row["status"] == "sent" and row["provider_id"] == "msg_1"
    assert "SECRETTOKEN" not in row["body_text"]


def test_suppressed_address_never_sent(db, mail_on):
    store.suppress_email(db, "Bounce@Example.com", "hard_bounce")
    fake = FakeProvider()
    mailer.enqueue(db, "bounce@example.com", "lead_notification",
                   "Hi", "body", provider=fake)
    assert fake.sent == []
    assert store.list_mail_outbox(db)[0]["status"] == "suppressed"


def test_provider_failure_recorded_not_raised(db, mail_on):
    mailer.enqueue(db, "a@example.com", "lead_notification", "Hi",
                   "body", provider=FakeProvider(fail=True))
    row = store.list_mail_outbox(db)[0]
    assert row["status"] == "failed" and row["attempts"] == 1


def test_flush_sends_fresh_queued_and_expires_stale(db, mail_on, monkeypatch):
    monkeypatch.delenv("MAIL_ENABLED")
    mailer.enqueue(db, "a@example.com", "lead_notification", "Hi", "body")
    mailer.enqueue(db, "b@example.com", "lead_notification", "Hi", "body")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE mail_outbox SET created_at = ? WHERE to_email = ?",
            ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
             "b@example.com"),
        )
    monkeypatch.setenv("MAIL_ENABLED", "1")
    fake = FakeProvider()
    counts = mailer.flush_outbox(db, provider=fake)
    assert counts == {"sent": 1, "failed": 0, "expired": 1}
    assert [s[0] for s in fake.sent] == ["a@example.com"]


# Enumeration resistance + flows ----------------------------------------------


def test_reset_request_uniform_for_known_and_unknown(web, tmp_path, mail_on,
                                                      monkeypatch):
    db = str(tmp_path / "web.db")
    make_user(db)
    fake = FakeProvider()
    monkeypatch.setattr(mailer, "ResendProvider", lambda *a, **k: fake)
    client = web.test_client()
    known = client.post("/forgot-password",
                        data={"email": "owner@example.com"})
    unknown = client.post("/forgot-password",
                          data={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    strip = lambda b: re.sub(rb'csrf[-_]token"[^>]*', b"csrf", b)
    assert strip(known.data) == strip(unknown.data)
    assert b"If that email has an account" in known.data
    # Only the real account produced mail, with a working link.
    assert len(fake.sent) == 1
    assert fake.sent[0][0] == "owner@example.com"
    token = re.search(r"/reset-password/(\S+)", fake.sent[0][2]).group(1)
    # Stored outbox body is redacted.
    assert token not in store.list_mail_outbox(db)[0]["body_text"]


def test_reset_flow_end_to_end_and_session_kill(web, tmp_path, mail_on,
                                                monkeypatch):
    db = str(tmp_path / "web.db")
    make_user(db)
    fake = FakeProvider()
    monkeypatch.setattr(mailer, "ResendProvider", lambda *a, **k: fake)
    # Existing session that must die after the reset.
    old_session = web.test_client()
    assert old_session.post(
        "/login", data={"username": "owner", "password": "correct horse"}
    ).status_code == 302
    client = web.test_client()
    client.post("/forgot-password", data={"email": "owner@example.com"})
    token = re.search(r"/reset-password/(\S+)", fake.sent[0][2]).group(1)
    assert client.get(f"/reset-password/{token}").status_code == 200
    resp = client.post(f"/reset-password/{token}",
                       data={"password": "brand new password"})
    assert resp.status_code == 302
    # Token burned; confirmation notice sent.
    assert client.get(f"/reset-password/{token}").status_code == 400
    assert any("password was changed" in s[1] for s in fake.sent)
    # Old password dead, new one works.
    assert web.test_client().post(
        "/login", data={"username": "owner", "password": "correct horse"}
    ).status_code == 401
    assert web.test_client().post(
        "/login",
        data={"username": "owner", "password": "brand new password"},
    ).status_code == 302
    # Pre-reset session was signed out by the version bump.
    resp = old_session.get("/onboarding", headers={"Host": SALES_HOST})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_verify_flow_get_does_not_burn_token(web, tmp_path, mail_on,
                                             monkeypatch):
    db = str(tmp_path / "web.db")
    user_id = make_user(db)
    fake = FakeProvider()
    monkeypatch.setattr(mailer, "ResendProvider", lambda *a, **k: fake)
    client = web.test_client()
    known = client.post("/verify-email/request",
                        data={"email": "owner@example.com"})
    unknown = client.post("/verify-email/request",
                          data={"email": "nobody@example.com"})
    strip = lambda b: re.sub(rb'csrf[-_]token"[^>]*', b"csrf", b)
    assert strip(known.data) == strip(unknown.data)
    token = re.search(r"/verify-email/(\S+)", fake.sent[0][2]).group(1)
    # Scanner prefetch (GET) shows confirm, does not verify.
    assert client.get(f"/verify-email/{token}").status_code == 200
    assert store.get_user_by_id(db, user_id)["email_verified_at"] is None
    assert client.post(f"/verify-email/{token}").status_code == 302
    assert store.get_user_by_id(db, user_id)["email_verified_at"] is not None
    assert client.get(f"/verify-email/{token}").status_code == 400


def test_reset_rate_limit_still_uniform(web, tmp_path, mail_on, monkeypatch):
    db = str(tmp_path / "web.db")
    make_user(db)
    fake = FakeProvider()
    monkeypatch.setattr(mailer, "ResendProvider", lambda *a, **k: fake)
    client = web.test_client()
    bodies = set()
    for _ in range(6):
        resp = client.post("/forgot-password",
                           data={"email": "owner@example.com"})
        bodies.add(re.sub(rb'csrf[-_]token"[^>]*', b"csrf", resp.data))
    assert len(bodies) == 1
    assert len(fake.sent) <= 3  # per-email cap 3/hour


# Notification hooks ------------------------------------------------------------


def test_lead_notification_no_pii_and_verified_only(db):
    make_tenant_with_member(db, verified=True)
    lead_id = store.create_lead(db, {
        "agent_id": "acme-yards", "business_type": "cleaning",
        "contact_name": "Pat Prospect", "phone": "555-0100",
        "email": "pat@prospect.example", "score": 80,
        "score_band": "hot",
    })
    rows = store.list_mail_outbox(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["to_email"] == "owner@example.com"
    assert row["status"] == "queued"  # disabled: enqueue only
    for pii in ("Pat Prospect", "555-0100", "pat@prospect.example"):
        assert pii not in row["body_text"] and pii not in row["subject"]
    assert "80" in row["body_text"] and "/staff/leads" in row["body_text"]
    assert lead_id


def test_ticket_notification_and_unverified_member_gets_nothing(db):
    _, member_id = make_tenant_with_member(db, verified=False)
    store.create_ticket(db, member_id, None, "Callback please", "details",
                        "normal", agent_id="acme-yards")
    assert store.list_mail_outbox(db) == []


def test_ticket_notification_enqueues_for_verified(db):
    _, member_id = make_tenant_with_member(db, verified=True)
    ticket_id = store.create_ticket(
        db, member_id, None, "Callback please", "secret details",
        "high", agent_id="acme-yards",
    )
    rows = store.list_mail_outbox(db)
    assert len(rows) == 1
    assert "Callback please" in rows[0]["body_text"]
    assert "secret details" not in rows[0]["body_text"]
    assert f"/staff/tickets/{ticket_id}" in rows[0]["body_text"]


def test_notification_opt_out_and_cap(db):
    tenant_id, _ = make_tenant_with_member(db, verified=True, notify=0)
    store.create_lead(db, {"agent_id": "acme-yards", "score": 10})
    assert store.list_mail_outbox(db) == []
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE users SET notify_email = 1")
    for _ in range(mailer.NOTIFY_CAP_PER_HOUR + 5):
        store.create_lead(db, {"agent_id": "acme-yards", "score": 10})
    assert len(store.list_mail_outbox(db, limit=500)) == \
        mailer.NOTIFY_CAP_PER_HOUR
    assert tenant_id


def test_delete_tenant_cascade_removes_mail_rows(db):
    tenant_id, _ = make_tenant_with_member(db, verified=True)
    store.create_lead(db, {"agent_id": "acme-yards", "score": 10})
    assert store.list_mail_outbox(db)
    exported = store.export_tenant_data(db, tenant_id)
    assert len(exported["mail_outbox"]) == 1
    assert "body_text" not in exported["mail_outbox"][0]
    store.delete_tenant_data(db, tenant_id)
    assert store.list_mail_outbox(db) == []
