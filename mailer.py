"""Transactional mail core (docs/mail-design.md free build steps 1-3).

Inert by default: sending requires MAIL_ENABLED=1 AND MAIL_API_KEY
AND MAIL_FROM in the environment, and the reset/verify routes 404
while the flag is off, so production behavior is unchanged today.
Unsetting MAIL_API_KEY is the kill switch.

Rules carried from the design:
- Fire-and-record: every message gets a mail_outbox row; sends are
  best-effort and never raise into a request or a capture path.
- Tokens are single-use, expiring, SHA-256-hashed at rest. The raw
  token lives only in the emailed link; outbox bodies for token
  mail are stored redacted, so they can never be re-sent.
- Recipients are only account emails or tenant members — never an
  arbitrary address from chat input, and never prospects/leads.
- Notification bodies carry no contact PII; details stay behind
  the staff login.
- Suppression (hard bounce / complaint) is checked at enqueue.
"""

import hashlib
import json
import logging
import os
import secrets
import urllib.request
from datetime import datetime, timedelta, timezone

import store

log = logging.getLogger(__name__)

PURPOSE_PASSWORD_RESET = "password_reset"
PURPOSE_EMAIL_VERIFY = "email_verify"
TOKEN_TTLS = {
    PURPOSE_PASSWORD_RESET: timedelta(hours=1),
    PURPOSE_EMAIL_VERIFY: timedelta(hours=24),
}
# Staff invite links live 7 days (docs/mail-design.md flow 3).
INVITE_TTL = timedelta(days=7)
# Invite creation cap per tenant per day (design abuse controls).
INVITE_CAP_PER_DAY = 20
# Notification cap per tenant per hour (design: overflow digest is
# later; for now overflow is dropped and logged, so a spammy widget
# cannot turn us into a mail cannon at the owner).
NOTIFY_CAP_PER_HOUR = 20
# Queued rows older than this are not flushed: a stale notification
# is worse than none, and token links have expired anyway.
FLUSH_MAX_AGE = timedelta(hours=24)

PRODUCT_NAME = "Merolearns Studio"


def enabled() -> bool:
    """MAIL_ENABLED=1 plus provider key and From address. Anything
    missing means fully off: routes 404, enqueue records only."""
    return (
        os.environ.get("MAIL_ENABLED") == "1"
        and bool(os.environ.get("MAIL_API_KEY"))
        and bool(os.environ.get("MAIL_FROM"))
    )


def base_url() -> str:
    """Absolute links in mail need the public origin. Set
    APP_BASE_URL when mail goes live; empty means path-only links
    (inert today, nothing is actually sent)."""
    return os.environ.get("APP_BASE_URL", "").rstrip("/")


# Provider ------------------------------------------------------------------
# One small interface: send(to, subject, text) -> provider message id.
# Resend is a single HTTPS POST; tests inject a fake and never touch
# the network.


class ResendProvider:
    def __init__(self, api_key=None, from_addr=None):
        self.api_key = api_key or os.environ.get("MAIL_API_KEY", "")
        self.from_addr = from_addr or os.environ.get("MAIL_FROM", "")

    def send(self, to_email, subject, body_text):
        payload = json.dumps({
            "from": self.from_addr,
            "to": [to_email],
            "subject": subject,
            "text": body_text,
        }).encode("utf-8")
        request = urllib.request.Request(
            "https://api.resend.com/emails",
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8")).get("id")


def _provider(provider=None):
    return provider if provider is not None else ResendProvider()


# Enqueue / send --------------------------------------------------------------


def enqueue(db_path, to_email, template, subject, body_text,
            tenant_id=None, user_id=None, sensitive=False, provider=None):
    """Record one message and, when mail is enabled, try to send it.

    Returns the outbox row id. Suppressed addresses are recorded as
    suppressed and never sent. While disabled the row stays queued
    (enqueue-only) and nothing leaves the box. Sensitive (token)
    bodies are redacted in the stored row.
    """
    to_email = (to_email or "").strip()
    stored_body = "[redacted: token link]" if sensitive else body_text
    if store.email_suppressed(db_path, to_email):
        return store.enqueue_mail(
            db_path, to_email, template, subject, stored_body,
            tenant_id=tenant_id, user_id=user_id, status="suppressed",
        )
    outbox_id = store.enqueue_mail(
        db_path, to_email, template, subject, stored_body,
        tenant_id=tenant_id, user_id=user_id,
    )
    if enabled():
        _attempt_send(db_path, outbox_id, to_email, subject, body_text,
                      provider=provider)
    return outbox_id


def _attempt_send(db_path, outbox_id, to_email, subject, body_text,
                  provider=None):
    try:
        provider_id = _provider(provider).send(to_email, subject, body_text)
    except Exception as error:  # provider down must never break a request
        log.warning("mail send failed for outbox %s: %s", outbox_id, error)
        store.update_mail_outbox(
            db_path, outbox_id, "failed", error=type(error).__name__
        )
        return False
    store.update_mail_outbox(
        db_path, outbox_id, "sent", provider_id=provider_id
    )
    return True


def flush_outbox(db_path, provider=None, now=None):
    """Send queued/failed non-sensitive rows (e.g. after the flag
    flips on). Rows past FLUSH_MAX_AGE expire unsent. Returns
    {sent, failed, expired} counts. No-op while disabled."""
    counts = {"sent": 0, "failed": 0, "expired": 0}
    if not enabled():
        return counts
    now = now or datetime.now(timezone.utc)
    cutoff = (now - FLUSH_MAX_AGE).isoformat(timespec="microseconds")
    for row in store.list_mail_outbox(db_path, limit=500):
        if row["status"] not in ("queued", "failed"):
            continue
        if row["body_text"].startswith("[redacted"):
            continue  # token mail is never re-sent; request a fresh link
        if row["created_at"] < cutoff:
            store.update_mail_outbox(db_path, row["id"], "expired")
            counts["expired"] += 1
        elif _attempt_send(db_path, row["id"], row["to_email"],
                           row["subject"], row["body_text"],
                           provider=provider):
            counts["sent"] += 1
        else:
            counts["failed"] += 1
    return counts


# Tokens ----------------------------------------------------------------------


def _hash_token(raw_token) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_token(db_path, user_id, purpose, now=None) -> str:
    """Mint a single-use token; only its hash is stored. A new token
    invalidates the previous live one for the same purpose."""
    now = now or datetime.now(timezone.utc)
    raw = secrets.token_urlsafe(32)
    expires = (now + TOKEN_TTLS[purpose]).isoformat(timespec="microseconds")
    store.create_mail_token(db_path, user_id, purpose, _hash_token(raw), expires)
    return raw


def lookup_token(db_path, raw_token, purpose, now=None):
    """User id for a live token without burning it (form display),
    else None. The POST consumes."""
    if not raw_token:
        return None
    row = store.get_mail_token(db_path, _hash_token(raw_token), purpose)
    if row is None or row["used_at"] is not None:
        return None
    now = now or datetime.now(timezone.utc)
    if row["expires_at"] <= now.isoformat(timespec="microseconds"):
        return None
    return row["user_id"]


def consume_token(db_path, raw_token, purpose, now=None):
    """Burn a token exactly once; returns user_id or None."""
    if not raw_token:
        return None
    now_iso = (now or datetime.now(timezone.utc)).isoformat(
        timespec="microseconds"
    )
    return store.consume_mail_token(
        db_path, _hash_token(raw_token), purpose, now=now_iso
    )


# Account flows -----------------------------------------------------------------
# Both request functions are enumeration-resistant by construction:
# they return None either way and the route answers one uniform
# sentence. Rate limiting lives in the route (per IP + per email).


def request_password_reset(db_path, email, provider=None):
    user = store.get_user_by_email(db_path, email)
    if user is None or not user.get("password_hash"):
        return  # unknown email or OAuth-only account: same silence
    raw = create_token(db_path, user["id"], PURPOSE_PASSWORD_RESET)
    link = f"{base_url()}/reset-password/{raw}"
    enqueue(
        db_path, user["email"], "password_reset",
        f"Reset your {PRODUCT_NAME} password",
        "Someone asked to reset the password for this account.\n\n"
        f"Set a new password within 1 hour:\n{link}\n\n"
        "If that was not you, ignore this email; your password "
        "stays the same.\n",
        user_id=user["id"], sensitive=True, provider=provider,
    )


def password_changed_notice(db_path, user, provider=None):
    if not user.get("email"):
        return
    enqueue(
        db_path, user["email"], "password_changed",
        f"Your {PRODUCT_NAME} password was changed",
        "The password for this account was just changed, and other "
        "signed-in sessions were signed out.\n\n"
        "If that was not you, reset your password right away and "
        "contact us through the intro call link on the site.\n",
        user_id=user["id"], provider=provider,
    )


def request_email_verification(db_path, email, provider=None):
    user = store.get_user_by_email(db_path, email)
    if user is None or user.get("email_verified_at"):
        return
    raw = create_token(db_path, user["id"], PURPOSE_EMAIL_VERIFY)
    link = f"{base_url()}/verify-email/{raw}"
    enqueue(
        db_path, user["email"], "email_verify",
        f"Verify your email for {PRODUCT_NAME}",
        "Confirm this email address for your account within "
        f"24 hours:\n{link}\n\n"
        "Verified email is how we send lead and ticket "
        "notifications and password resets.\n",
        user_id=user["id"], sensitive=True, provider=provider,
    )


# Staff invites -----------------------------------------------------------------
# Owner invites staff by email (docs/mail-design.md flow 3). Creation
# works with mail off — the owner copy-pastes the link meanwhile —
# and the email is sent only when mail is enabled. The token is
# hashed at rest, single-use, 7-day expiry, revocable, one pending
# per email per tenant; accepting grants a staff membership on the
# invite's tenant only.


def create_staff_invite(db_path, tenant, email, invited_by=None,
                        provider=None, now=None):
    """Mint an invite; returns (invite_id, raw_token).

    Sends the invite email only when mail is enabled; while disabled
    nothing is queued, so no stale token link can flush later. The
    caller shows the copy-link to the owner either way."""
    email = (email or "").strip().lower()
    now = now or datetime.now(timezone.utc)
    raw = secrets.token_urlsafe(32)
    expires = (now + INVITE_TTL).isoformat(timespec="microseconds")
    invite_id = store.create_staff_invite(
        db_path, tenant["id"], email, _hash_token(raw), expires,
        invited_by=invited_by,
    )
    if enabled():
        link = f"{base_url()}/invite/{raw}"
        enqueue(
            db_path, email, "staff_invite",
            f"You are invited to help run {tenant['name']}",
            f"The owner of {tenant['name']} invited you to work its "
            "agent inbox (tickets and leads) on "
            f"{PRODUCT_NAME}.\n\n"
            "Open this link within 7 days, sign up or sign in with "
            f"this email address, and accept:\n{link}\n\n"
            "If you were not expecting this, ignore this email; "
            "nothing happens without accepting.\n",
            tenant_id=tenant["id"], sensitive=True, provider=provider,
        )
    return invite_id, raw


def lookup_staff_invite(db_path, raw_token, now=None):
    """Live invite row for a token without burning it (confirm page
    display; scanner prefetch must not consume), else None."""
    if not raw_token:
        return None
    row = store.get_staff_invite(db_path, _hash_token(raw_token))
    if row is None or row["accepted_at"] is not None \
            or row["revoked_at"] is not None:
        return None
    now = now or datetime.now(timezone.utc)
    if row["expires_at"] <= now.isoformat(timespec="microseconds"):
        return None
    return row


def accept_staff_invite(db_path, raw_token, user_id, now=None):
    """Burn the invite and grant the membership; outcome dict or
    None. Email matching is the route's job; tenant scoping and
    single-use are enforced atomically in the store."""
    if not raw_token:
        return None
    now_iso = (now or datetime.now(timezone.utc)).isoformat(
        timespec="microseconds"
    )
    return store.accept_staff_invite(
        db_path, _hash_token(raw_token), user_id, now=now_iso
    )


def invite_rate_ok(db_path, tenant_id, now=None) -> bool:
    """Per-tenant daily invite cap, counted from invite rows."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=1)).isoformat(timespec="microseconds")
    return store.count_recent_staff_invites(
        db_path, tenant_id, since
    ) < INVITE_CAP_PER_DAY


# Lead/ticket notifications ------------------------------------------------------
# Minimal bodies, no contact PII: business, subject/score, inbox
# link. Full details stay behind the staff login.


def _notify_members(db_path, tenant, template, subject, body, provider=None):
    since = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    ).isoformat(timespec="microseconds")
    already = store.count_recent_tenant_mail(db_path, tenant["id"], since)
    recipients = store.tenant_notification_recipients(db_path, tenant["id"])
    for recipient in recipients:
        if already >= NOTIFY_CAP_PER_HOUR:
            log.warning(
                "mail notification cap hit for tenant %s; dropping",
                tenant["id"],
            )
            return
        enqueue(
            db_path, recipient["email"], template, subject, body,
            tenant_id=tenant["id"], user_id=recipient["user_id"],
            provider=provider,
        )
        already += 1


def notify_new_lead(db_path, lead_id, provider=None):
    lead = store.get_lead(db_path, lead_id)
    if lead is None:
        return
    agent = store.get_agent(db_path, lead["agent_id"])
    if agent is None:
        return
    tenant = store.get_tenant_by_id(db_path, agent["tenant_id"])
    if tenant is None:
        return
    body = (
        f"Your agent captured a new lead for {tenant['name']}.\n\n"
        f"Score: {lead['score']} ({lead['score_band']})\n"
        f"Open the lead queue: {base_url()}/staff/leads\n\n"
        "Contact details stay in the queue behind your login. "
        "You get this because email notifications are on for "
        "your account.\n"
    )
    _notify_members(
        db_path, tenant, "lead_notification",
        f"New lead for {tenant['name']}", body, provider=provider,
    )


def notify_new_ticket(db_path, ticket_id, provider=None):
    ticket = store.get_ticket(db_path, ticket_id)
    if ticket is None or not ticket.get("agent_id"):
        return
    agent = store.get_agent(db_path, ticket["agent_id"])
    if agent is None:
        return
    tenant = store.get_tenant_by_id(db_path, agent["tenant_id"])
    if tenant is None:
        return
    body = (
        f"Your agent filed a ticket for {tenant['name']}.\n\n"
        f"Subject: {ticket['subject']}\n"
        f"Priority: {ticket['priority']}\n"
        f"Open the ticket: {base_url()}/staff/tickets/{ticket_id}\n\n"
        "Full details stay in the inbox behind your login. "
        "You get this because email notifications are on for "
        "your account.\n"
    )
    _notify_members(
        db_path, tenant, "ticket_notification",
        f"New ticket for {tenant['name']}", body, provider=provider,
    )
