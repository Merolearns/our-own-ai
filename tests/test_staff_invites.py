"""Staff invites (docs/mail-design.md flow 3).

Creation works with mail off (owner copy-pastes the link); the email
sends only when mail is enabled. Tokens are hashed, single-use,
7-day, revocable, one pending per email per tenant. Accepting
requires signing in with the invited email and grants a staff
membership on the invite's tenant only.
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
    def __init__(self):
        self.sent = []

    def send(self, to_email, subject, body_text):
        self.sent.append((to_email, subject, body_text))
        return f"msg_{len(self.sent)}"


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.delenv("MAIL_ENABLED", raising=False)
    monkeypatch.delenv("MAIL_API_KEY", raising=False)
    monkeypatch.delenv("MAIL_FROM", raising=False)
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["WTF_CSRF_ENABLED"] = False
    application.config["TESTING"] = True
    return application


def make_business(db, slug="acme-yards", owner_email="owner@example.com"):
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
        email=owner_email,
    )
    store.add_membership(db, tenant_id, owner_id, "owner")
    return tenant_id, owner_id


def login(web, username, password="password123"):
    client = web.test_client()
    assert client.post(
        "/login", data={"username": username, "password": password},
        headers={"Host": SALES_HOST},
    ).status_code == 302
    return client


def invite_token_from(page_text):
    match = re.search(r"/invite/([A-Za-z0-9_-]+)", page_text)
    assert match, page_text[:500]
    return match.group(1)


# Store / mailer units ------------------------------------------------------


def test_invite_hash_stored_one_pending_and_single_use(db):
    tenant_id, owner_id = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    _id, first = mailer.create_staff_invite(
        db, tenant, "Staff@Example.com", invited_by=owner_id)
    _id, second = mailer.create_staff_invite(
        db, tenant, "staff@example.com", invited_by=owner_id)
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT token_hash, revoked_at FROM staff_invites ORDER BY id"
        ).fetchall()
    assert rows[0][0] == hashlib.sha256(first.encode()).hexdigest()
    assert first not in rows[0][0]
    assert rows[0][1] is not None  # first pending invite revoked
    assert mailer.lookup_staff_invite(db, first) is None
    invite = mailer.lookup_staff_invite(db, second)
    assert invite["email"] == "staff@example.com"
    assert invite["tenant_id"] == tenant_id
    staff_id = store.create_user(db, "staffer", "x",
                                 email="staff@example.com")
    outcome = mailer.accept_staff_invite(db, second, staff_id)
    assert outcome == {"tenant_id": tenant_id, "role": "staff",
                       "already_member": False}
    assert store.membership_role(db, tenant_id, staff_id) == "staff"
    # Single use: replay grants nothing and lookup is dead.
    other_id = store.create_user(db, "other", "x",
                                 email="staff2@example.com")
    assert mailer.accept_staff_invite(db, second, other_id) is None
    assert store.membership_role(db, tenant_id, other_id) is None
    assert mailer.lookup_staff_invite(db, second) is None


def test_invite_expiry_revoke_scope_and_owner_not_downgraded(db):
    tenant_id, owner_id = make_business(db)
    other_tenant, _ = make_business(db, slug="other-co",
                                    owner_email="o2@example.com")
    tenant = store.get_tenant_by_id(db, tenant_id)
    invite_id, raw = mailer.create_staff_invite(
        db, tenant, "owner@example.com", invited_by=owner_id)
    later = datetime.now(timezone.utc) + timedelta(days=8)
    assert mailer.lookup_staff_invite(db, raw, now=later) is None
    assert mailer.accept_staff_invite(db, raw, owner_id, now=later) is None
    # Cross-tenant revoke is impossible; same-tenant revoke works.
    assert not store.revoke_staff_invite(db, other_tenant, invite_id)
    assert mailer.lookup_staff_invite(db, raw) is not None
    assert store.revoke_staff_invite(db, tenant_id, invite_id)
    assert mailer.lookup_staff_invite(db, raw) is None
    # Owner accepting a staff invite stays owner.
    _id, raw2 = mailer.create_staff_invite(
        db, tenant, "owner@example.com", invited_by=owner_id)
    outcome = mailer.accept_staff_invite(db, raw2, owner_id)
    assert outcome["already_member"] and outcome["role"] == "owner"
    assert store.membership_role(db, tenant_id, owner_id) == "owner"


def test_invite_rate_cap_and_export_delete_purge(db):
    tenant_id, owner_id = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    for index in range(mailer.INVITE_CAP_PER_DAY):
        mailer.create_staff_invite(
            db, tenant, f"s{index}@example.com", invited_by=owner_id)
    assert not mailer.invite_rate_ok(db, tenant_id)
    exported = store.export_tenant_data(db, tenant_id)
    assert len(exported["staff_invites"]) == mailer.INVITE_CAP_PER_DAY
    assert "token_hash" not in exported["staff_invites"][0]
    # Purge removes only long-expired invites.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE staff_invites SET expires_at = ? WHERE id ="
            " (SELECT MIN(id) FROM staff_invites)",
            ((datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),),
        )
    counts = store.purge_expired(db)
    assert counts["staff_invites"] == 1
    counts = store.delete_tenant_data(db, tenant_id)
    assert counts["staff_invites"] == mailer.INVITE_CAP_PER_DAY - 1
    assert store.list_staff_invites(db, tenant_id) == []


# Routes --------------------------------------------------------------------


def test_owner_creates_copy_link_mail_off_invitee_accepts(web):
    db = web.config["DB_PATH"]
    tenant_id, _owner_id = make_business(db)
    owner = login(web, "owner-acme-yards")
    page = owner.post(
        "/onboarding/acme-yards/invite",
        data={"email": "NewStaff@Example.com"},
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert page.status_code == 200
    assert "mail is off" in page.text
    token = invite_token_from(page.text)
    assert store.list_mail_outbox(db) == []  # nothing queued while off
    # Invitee signs up with the invited email, then accepts.
    invitee = web.test_client()
    assert invitee.post(
        "/signup",
        data={"username": "newstaff", "password": "password123",
              "email": "newstaff@example.com", "agree_terms": "1",
              "age_18": "1"},
        headers={"Host": SALES_HOST},
    ).status_code == 302
    confirm = invitee.get(f"/invite/{token}", headers={"Host": SALES_HOST})
    assert confirm.status_code == 200
    assert "Acme Yards" in confirm.text
    # GET did not burn it.
    assert mailer.lookup_staff_invite(db, token) is not None
    accepted = invitee.post(
        f"/invite/{token}", headers={"Host": SALES_HOST},
        follow_redirects=True,
    )
    assert accepted.status_code == 200
    assert "can now work" in accepted.text
    user = store.get_user(db, "newstaff")
    assert store.membership_role(db, tenant_id, user["id"]) == "staff"
    # Replay is invalid.
    assert invitee.get(
        f"/invite/{token}", headers={"Host": SALES_HOST}
    ).status_code == 400


def test_accept_requires_invited_email_and_login(web):
    db = web.config["DB_PATH"]
    tenant_id, owner_id = make_business(db)
    tenant = store.get_tenant_by_id(db, tenant_id)
    _id, raw = mailer.create_staff_invite(
        db, tenant, "invited@example.com", invited_by=owner_id)
    # Anonymous POST redirects to login and does not burn the invite.
    anon = web.test_client()
    resp = anon.post(f"/invite/{raw}", headers={"Host": SALES_HOST})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    assert mailer.lookup_staff_invite(db, raw) is not None
    # Wrong-email account is refused and the invite survives.
    store.create_user(db, "wrong", auth.hash_password("password123"),
                      email="wrong@example.com")
    wrong = login(web, "wrong")
    resp = wrong.post(f"/invite/{raw}", headers={"Host": SALES_HOST})
    assert resp.status_code == 403
    assert "different email" in resp.text
    assert mailer.lookup_staff_invite(db, raw) is not None
    wrong_user = store.get_user(db, "wrong")
    assert store.membership_role(db, tenant_id, wrong_user["id"]) is None
    # Unknown token is a plain invalid page.
    assert anon.get(
        "/invite/nope", headers={"Host": SALES_HOST}).status_code == 400


def test_only_owner_creates_or_revokes_invites(web):
    db = web.config["DB_PATH"]
    tenant_id, owner_id = make_business(db)
    other_tenant, _ = make_business(db, slug="other-co",
                                    owner_email="o2@example.com")
    tenant = store.get_tenant_by_id(db, tenant_id)
    invite_id, _raw = mailer.create_staff_invite(
        db, tenant, "s@example.com", invited_by=owner_id)
    # Staff-role member of the same tenant: 404, nothing created.
    staff_id = store.create_user(
        db, "member", auth.hash_password("password123"),
        email="member@example.com")
    store.add_membership(db, tenant_id, staff_id, "staff")
    member = login(web, "member")
    assert member.post(
        "/onboarding/acme-yards/invite",
        data={"email": "x@example.com"}, headers={"Host": SALES_HOST},
    ).status_code == 404
    assert member.post(
        f"/onboarding/acme-yards/invite/{invite_id}/revoke",
        headers={"Host": SALES_HOST},
    ).status_code == 404
    # Owner of a different tenant: 404 on this slug, invite untouched.
    other_owner = login(web, "owner-other-co")
    assert other_owner.post(
        "/onboarding/acme-yards/invite",
        data={"email": "x@example.com"}, headers={"Host": SALES_HOST},
    ).status_code == 404
    assert other_owner.post(
        f"/onboarding/acme-yards/invite/{invite_id}/revoke",
        headers={"Host": SALES_HOST},
    ).status_code == 404
    assert len(store.list_staff_invites(db, tenant_id)) == 1
    assert store.list_staff_invites(db, other_tenant) == []
    # The owner can revoke; invalid email creates nothing.
    owner = login(web, "owner-acme-yards")
    page = owner.post(
        "/onboarding/acme-yards/invite", data={"email": "not-an-email"},
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert "valid email" in page.text
    assert len(store.list_staff_invites(db, tenant_id)) == 1
    page = owner.post(
        f"/onboarding/acme-yards/invite/{invite_id}/revoke",
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert "Invite revoked" in page.text
    assert store.list_staff_invites(db, tenant_id)[0]["revoked_at"]


def test_invite_email_sent_only_when_mail_on(web, monkeypatch):
    db = web.config["DB_PATH"]
    make_business(db)
    monkeypatch.setenv("MAIL_ENABLED", "1")
    monkeypatch.setenv("MAIL_API_KEY", "re_test")
    monkeypatch.setenv("MAIL_FROM", "Merolearns Studio <mail@example.com>")
    monkeypatch.setenv("APP_BASE_URL", "https://sales.example.com")
    fake = FakeProvider()
    monkeypatch.setattr(mailer, "ResendProvider", lambda *a, **k: fake)
    owner = login(web, "owner-acme-yards")
    page = owner.post(
        "/onboarding/acme-yards/invite",
        data={"email": "invited@example.com"},
        headers={"Host": SALES_HOST}, follow_redirects=True,
    )
    assert "Invite emailed to invited@example.com" in page.text
    token = invite_token_from(page.text)
    assert len(fake.sent) == 1
    assert fake.sent[0][0] == "invited@example.com"
    assert f"https://sales.example.com/invite/{token}" in fake.sent[0][2]
    row = store.list_mail_outbox(db)[0]
    assert row["template"] == "staff_invite" and row["status"] == "sent"
    assert token not in row["body_text"]  # redacted at rest
