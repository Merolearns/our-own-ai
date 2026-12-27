"""Launch-gate free fixes: legal pages, signup consent, owner export /
deletion, retention purge, accessibility basics.

Deletion is tenant-scoped by construction; the cross-tenant test here
proves another workspace's rows survive and another owner (or a staff
member) cannot reach the controls at all.
"""

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import app as agent_app
import auth
import store

SALES_HOST = "sales.40.160.149.104.nip.io"
SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"
AGENTS_HOST = "agents.40.160.149.104.nip.io"
ROOT = Path(__file__).resolve().parent.parent

SUPPORT_FORM = {
    "template": "support",
    "business_name": "Acme Yards",
    "business_description": "a yard cleanup service",
    "service_area": "Travis County, Texas",
    "price_start": "$60",
    "price_typical_low": "$100",
    "price_typical_high": "$135",
    "hours": "Monday-Friday, 8am-5pm",
    "phone": "(512) 555-0100",
    "email": "hi@acmeyards.example",
    "website": "https://acmeyards.example/",
    "doc:services.md": "Weekly yard cleanup for home yards in Travis County.",
    "doc:pricing.md": "Plans start at $60 per month.",
}


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def signup(client, username, **extra):
    data = {"username": username, "password": "password123",
            "agree_terms": "1", "age_18": "1"}
    data.update(extra)
    return client.post("/signup", data=data, headers={"Host": SALES_HOST})


def owner_with_business(web, username="owner1", form=None):
    client = web.test_client()
    assert signup(client, username).status_code == 302
    response = client.post(
        "/onboarding/business", data=form or SUPPORT_FORM,
        headers={"Host": SALES_HOST},
    )
    assert response.status_code == 302
    return client


def sql(db, query, params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(query, params).fetchall()
    conn.commit()
    conn.close()
    return rows


def seed_tenant_rows(db, slug, tenant_id, marker):
    """Lead, ticket, trace, cache, guardrail, usage for one tenant."""
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO leads (agent_id, contact_name, status, created_at,"
        " updated_at) VALUES (?, ?, 'new', ?, ?)",
        (slug, marker, now, now),
    )
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, role, tenant_id,"
        " created_at) VALUES (?, 'x', 'customer', ?, ?)",
        (f"anon-{slug}", tenant_id, now),
    )
    conn.execute(
        "INSERT INTO tickets (user_id, subject, description, priority,"
        " created_at) VALUES (?, ?, 'help', 'normal', ?)",
        (cur.lastrowid, marker, now),
    )
    conn.execute(
        "INSERT INTO traces (id, session_id, agent_id, config_version,"
        " input_text, system_prompt, final_answer, created_at)"
        " VALUES (?, 's1', ?, 'v1', ?, 'SECRET PROMPT', 'hi', ?)",
        (f"trace-{slug}", slug, marker, now),
    )
    conn.execute(
        "INSERT INTO cache_entries (agent_id, partition_key, query_text,"
        " query_hash, answer_text, ttl_seconds, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, 'a', 3600, ?, ?)",
        (slug, slug, marker, f"hash-{slug}", now, now),
    )
    conn.execute(
        "INSERT INTO guardrail_events (created_at, layer, decision,"
        " trigger, agent_id) VALUES (?, 'input', 'block', ?, ?)",
        (now, marker, slug),
    )
    conn.execute(
        "INSERT INTO usage_monthly (tenant_id, month, turns)"
        " VALUES (?, '2026-12', 3)",
        (tenant_id,),
    )
    conn.execute(
        "INSERT INTO rate_limit_events (bucket_key, created_at)"
        " VALUES (?, ?)",
        (f"t:{slug}:ip:1.2.3.4", now),
    )
    conn.commit()
    conn.close()


# Legal pages ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["/privacy", "/terms", "/refund", "/cookies"])
def test_legal_pages_platform_hosts(web, path):
    client = web.test_client()
    assert client.get(path, headers={"Host": SALES_HOST}).status_code == 200
    assert client.get(path, headers={"Host": AGENTS_HOST}).status_code == 200
    assert client.get(path, headers={"Host": SCOOPY_HOST}).status_code == 404


def test_privacy_content_truthful_and_complete(web):
    page = web.test_client().get(
        "/privacy", headers={"Host": SALES_HOST}).text
    assert agent_app.LEGAL_EFFECTIVE_DATE in page
    assert "Merolearns Studio" in page
    assert "15-minute intro call" in page
    assert "monitored business email" in page
    for provider in ["DeepSeek", "Google Gemini", "OVHcloud",
                     "Cloudflare R2", "Cal.com", "GoatCounter"]:
        assert provider in page
    assert "180 days" in page
    assert "12 months" in page and "24 months" in page
    assert "90 days" in page and "30 days" in page
    assert "at least 18" in page and "under 13" in page
    assert "does not currently send email or take payments" in page
    assert "JSON" in page  # self-serve export described


def test_terms_content_truthful_and_complete(web):
    page = web.test_client().get("/terms", headers={"Host": SALES_HOST}).text
    assert agent_app.LEGAL_EFFECTIVE_DATE in page
    assert "generated by AI" in page
    assert "fictional demonstration" in page
    assert "not client work" in page
    assert "does not currently take payments" in page
    assert "No card is taken" in page
    assert "Cancel before the next renewal" in page or \
        "cancel before the next renewal" in page
    assert "at least 18" in page
    assert "export" in page.lower() and "delete" in page.lower()


@pytest.mark.parametrize("path", ["/privacy", "/terms", "/pricing",
                                  "/welcome", "/signup"])
def test_no_placeholders_or_personal_identity(web, path):
    page = web.test_client().get(path, headers={"Host": SALES_HOST}).text
    assert not re.search(r"\[[A-Z][A-Z /_-]{2,}\]", page), path
    assert "Amr" not in page and "Mahmoud" not in page
    assert "Placentia" not in page


def test_footer_and_banner_legal_links(web, monkeypatch):
    monkeypatch.setattr(agent_app, "ANALYTICS_URL",
                        "https://analytics.example")
    # layout context reads the module constant at request time via closure
    client = web.test_client()
    for path in ["/welcome", "/pricing", "/privacy", "/terms"]:
        page = client.get(path, headers={"Host": SALES_HOST}).text
        assert 'href="/privacy"' in page, path
        assert 'href="/terms"' in page, path
        assert 'aria-label="Legal"' in page, path
    page = client.get("/welcome", headers={"Host": SALES_HOST}).text
    assert 'href="/privacy#cookies"' in page


def test_pricing_refund_section(web):
    page = web.test_client().get(
        "/pricing", headers={"Host": SALES_HOST}).text
    assert "Cancellation and refunds" in page
    assert "No payments are taken today" in page
    assert 'href="/terms#refunds"' in page


# Signup consent ------------------------------------------------------------


def test_signup_page_unticked_consent_boxes(web):
    page = web.test_client().get(
        "/signup", headers={"Host": SALES_HOST}).text
    assert 'name="agree_terms"' in page and 'name="age_18"' in page
    assert 'href="/terms"' in page and 'href="/privacy"' in page
    assert "at least 18" in page
    for box in re.findall(r'<input[^>]*type="checkbox"[^>]*>', page):
        assert "checked" not in box


@pytest.mark.parametrize("missing", ["agree_terms", "age_18"])
def test_signup_refuses_without_consent(web, missing):
    client = web.test_client()
    data = {"username": "noconsent", "password": "password123",
            "agree_terms": "1", "age_18": "1"}
    del data[missing]
    response = client.post("/signup", data=data,
                           headers={"Host": SALES_HOST})
    assert response.status_code == 400
    db = web.config["DB_PATH"]
    assert store.get_user(db, "noconsent") is None
    assert sql(db, "SELECT * FROM consent_records") == []


def test_signup_stores_consent_record(web):
    client = web.test_client()
    assert signup(client, "consented").status_code == 302
    db = web.config["DB_PATH"]
    user = store.get_user(db, "consented")
    records = store.list_consent_records(db, user["id"])
    assert len(records) == 1
    record = records[0]
    assert record["privacy_version"] == agent_app.PRIVACY_VERSION
    assert record["terms_version"] == agent_app.TERMS_VERSION
    assert record["age_attested"] == 1
    assert record["source"] == "signup"
    assert record["created_at"]


# Export / deletion ---------------------------------------------------------


def test_owner_export_json_scoped_and_clean(web):
    client = owner_with_business(web)
    db = web.config["DB_PATH"]
    tenant = store.get_tenant(db, "acme-yards")
    seed_tenant_rows(db, "acme-yards", tenant["id"], "AcmeMarker")
    page = client.get("/onboarding/acme-yards/data",
                      headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "Download JSON export" in page.text
    response = client.get("/onboarding/acme-yards/export",
                          headers={"Host": SALES_HOST})
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    assert "acme-yards-export.json" in \
        response.headers["Content-Disposition"]
    payload = json.loads(response.text)
    assert payload["tenant"]["slug"] == "acme-yards"
    assert payload["leads"][0]["contact_name"] == "AcmeMarker"
    assert payload["tickets"][0]["subject"] == "AcmeMarker"
    assert payload["traces"][0]["input_text"] == "AcmeMarker"
    assert payload["documents"]
    assert len(payload["consent_records"]) == 1
    assert "password_hash" not in response.text
    assert "google_sub" not in response.text
    assert "SECRET PROMPT" not in response.text
    assert "embedding_omitted" in response.text or payload["chunks"] == []


def test_export_delete_owner_only(web):
    owner_with_business(web)
    db = web.config["DB_PATH"]
    tenant = store.get_tenant(db, "acme-yards")
    # Another tenant's owner: 404 everywhere.
    other = owner_with_business(
        web, "owner2",
        {**SUPPORT_FORM, "business_name": "Other Yards",
         "doc:services.md": "Other cleanup."})
    for path in ["/onboarding/acme-yards/data",
                 "/onboarding/acme-yards/export"]:
        assert other.get(path, headers={"Host": SALES_HOST}
                         ).status_code == 404
    assert other.post(
        "/onboarding/acme-yards/delete",
        data={"confirm_slug": "acme-yards", "understand": "1"},
        headers={"Host": SALES_HOST}).status_code == 404
    # Staff member of the same tenant: also refused.
    staff_id = store.create_user(
        db, "staffer", auth.hash_password("password123"))
    store.add_membership(db, tenant["id"], staff_id, role="staff")
    staff = web.test_client()
    assert staff.post(
        "/login", data={"username": "staffer", "password": "password123"},
        headers={"Host": SALES_HOST}).status_code == 302
    assert staff.get("/onboarding/acme-yards/export",
                     headers={"Host": SALES_HOST}).status_code == 404
    assert staff.post(
        "/onboarding/acme-yards/delete",
        data={"confirm_slug": "acme-yards", "understand": "1"},
        headers={"Host": SALES_HOST}).status_code == 404
    assert store.get_tenant(db, "acme-yards") is not None


def test_delete_confirmation_and_cross_tenant_isolation(web):
    client = owner_with_business(web)
    other = owner_with_business(
        web, "owner2",
        {**SUPPORT_FORM, "business_name": "Other Yards",
         "doc:services.md": "Other cleanup."})
    db = web.config["DB_PATH"]
    acme = store.get_tenant(db, "acme-yards")
    other_tenant = store.get_tenant(db, "other-yards")
    seed_tenant_rows(db, "acme-yards", acme["id"], "AcmeMarker")
    seed_tenant_rows(db, "other-yards", other_tenant["id"], "OtherMarker")

    # Wrong slug and missing checkbox both refuse, nothing deleted.
    for data in [{"confirm_slug": "wrong", "understand": "1"},
                 {"confirm_slug": "acme-yards"}]:
        response = client.post("/onboarding/acme-yards/delete", data=data,
                               headers={"Host": SALES_HOST})
        assert response.status_code == 302
        assert store.get_tenant(db, "acme-yards") is not None

    response = client.post(
        "/onboarding/acme-yards/delete",
        data={"confirm_slug": "acme-yards", "understand": "1"},
        headers={"Host": SALES_HOST})
    assert response.status_code == 302
    # Acme gone everywhere; hosted route 404s.
    assert store.get_tenant(db, "acme-yards") is None
    assert store.get_agent(db, "acme-yards") is None
    for query in [
        "SELECT * FROM leads WHERE agent_id='acme-yards'",
        "SELECT * FROM traces WHERE agent_id='acme-yards'",
        "SELECT * FROM documents WHERE agent_id='acme-yards'",
        "SELECT * FROM chunks WHERE agent_id='acme-yards'",
        "SELECT * FROM cache_entries WHERE agent_id='acme-yards'",
        "SELECT * FROM guardrail_events WHERE agent_id='acme-yards'",
        "SELECT * FROM memberships WHERE tenant_id=?",
        "SELECT * FROM usage_monthly WHERE tenant_id=?",
        "SELECT * FROM users WHERE tenant_id=?",
    ]:
        params = (acme["id"],) if "?" in query else ()
        assert sql(db, query, params) == [], query
    assert web.test_client().get(
        "/t/acme-yards", headers={"Host": SALES_HOST}).status_code == 404
    # Sole-workspace owner account + consent deleted; session cleared.
    assert store.get_user(db, "owner1") is None
    assert sql(db, "SELECT * FROM consent_records WHERE user_id NOT IN"
                   " (SELECT id FROM users)") == []
    assert client.get("/onboarding", headers={"Host": SALES_HOST}
                      ).status_code == 302
    # Other tenant fully intact.
    assert store.get_tenant(db, "other-yards") is not None
    assert sql(db, "SELECT * FROM leads WHERE agent_id='other-yards'")
    assert sql(db, "SELECT * FROM traces WHERE agent_id='other-yards'")
    assert sql(db, "SELECT * FROM tickets WHERE subject='OtherMarker'")
    assert store.get_user(db, "owner2") is not None
    assert other.get("/onboarding/other-yards/data",
                     headers={"Host": SALES_HOST}).status_code == 200


def test_delete_keeps_account_with_other_workspace(web):
    client = owner_with_business(web)
    assert client.post(
        "/onboarding/business",
        data={**SUPPORT_FORM, "business_name": "Second Yards",
              "doc:services.md": "Second cleanup."},
        headers={"Host": SALES_HOST}).status_code == 302
    db = web.config["DB_PATH"]
    response = client.post(
        "/onboarding/acme-yards/delete",
        data={"confirm_slug": "acme-yards", "understand": "1"},
        headers={"Host": SALES_HOST})
    assert response.status_code == 302
    assert store.get_tenant(db, "acme-yards") is None
    assert store.get_tenant(db, "second-yards") is not None
    assert store.get_user(db, "owner1") is not None
    assert client.get("/onboarding", headers={"Host": SALES_HOST}
                      ).status_code == 200


# Retention purge -----------------------------------------------------------


def test_retention_purge_periods(web):
    db = web.config["DB_PATH"]
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=800)).isoformat()
    mid = (now - timedelta(days=400)).isoformat()
    recent = (now - timedelta(days=10)).isoformat()
    conn = sqlite3.connect(db)
    for trace_id, created in [("old-trace", mid), ("new-trace", recent)]:
        conn.execute(
            "INSERT INTO traces (id, session_id, agent_id, config_version,"
            " input_text, created_at) VALUES (?, 's', 'sales', 'v1', 'x', ?)",
            (trace_id, created))
        conn.execute(
            "INSERT INTO feedback (trace_id, rating, created_at)"
            " VALUES (?, 'up', ?)", (trace_id, created))
    conn.execute(
        "INSERT INTO leads (agent_id, status, created_at, updated_at)"
        " VALUES ('sales', 'new', ?, ?)", (old, old))
    conn.execute(
        "INSERT INTO leads (agent_id, status, created_at, updated_at)"
        " VALUES ('sales', 'new', ?, ?)", (mid, mid))  # 400d < 24mo: kept
    conn.execute(
        "INSERT INTO guardrail_events (created_at, layer, decision,"
        " agent_id) VALUES (?, 'input', 'block', 'sales')", (mid,))
    conn.execute(
        "INSERT INTO rate_limit_events (bucket_key, created_at)"
        " VALUES ('ip:x', ?)", (mid,))
    conn.execute(
        "INSERT INTO rate_limit_events (bucket_key, created_at)"
        " VALUES ('ip:y', ?)", (recent,))
    conn.execute(
        "INSERT INTO usage_monthly (tenant_id, month) VALUES (3, '2024-01')")
    conn.execute(
        "INSERT INTO usage_monthly (tenant_id, month) VALUES (3, ?)",
        (now.strftime("%Y-%m"),))
    conn.commit()
    conn.close()

    dry = store.purge_expired(db, now=now, dry_run=True)
    assert dry["traces"] == 1 and dry["leads"] == 1
    assert sql(db, "SELECT id FROM traces WHERE id='old-trace'")

    counts = store.purge_expired(db, now=now)
    assert counts["traces"] == 1 and counts["feedback"] == 1
    assert counts["leads"] == 1 and counts["guardrail_events"] == 1
    assert counts["rate_limit_events"] == 1
    assert counts["usage_monthly"] == 1
    assert sql(db, "SELECT id FROM traces WHERE id='new-trace'")
    assert len(sql(db, "SELECT * FROM leads")) == 1
    assert sql(db, "SELECT * FROM rate_limit_events WHERE bucket_key='ip:y'")


def test_retention_cli_dry_run(web, capsys):
    from tools.retention_purge import main
    assert main(["--db", web.config["DB_PATH"], "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and "traces" in out["deleted"]


# Accessibility -------------------------------------------------------------


def test_skip_link_and_landmarks(web):
    client = web.test_client()
    for path in ["/welcome", "/pricing", "/signup", "/privacy"]:
        page = client.get(path, headers={"Host": SALES_HOST}).text
        assert 'class="skip-link" href="#main-content"' in page, path
        assert 'id="main-content"' in page, path


def test_chat_and_embed_aria_labels(web):
    client = owner_with_business(web)
    db = web.config["DB_PATH"]
    agent = store.get_agent(db, "acme-yards")
    config = json.loads(agent["config_json"])
    config["allowed_origins"] = ["https://x.example"]
    store.update_agent(db, "acme-yards", config=config, status="published")
    chat = client.get("/t/acme-yards", headers={"Host": SALES_HOST}).text
    assert 'aria-label="Send message"' in chat
    assert 'aria-label="Start a new chat"' in chat
    assert 'for="message"' in chat
    embed = web.test_client().get("/embed/acme-yards",
                                  headers={"Host": SALES_HOST}).text
    assert 'aria-label="Send message"' in embed
    assert 'class="skip-link"' in embed


def test_form_labels_on_signup_and_data_pages(web):
    client = owner_with_business(web)
    for path in ["/signup", "/onboarding/acme-yards/data"]:
        page = client.get(path, headers={"Host": SALES_HOST}).text
        labelled = set(re.findall(r'<label[^>]*for="([^"]+)"', page))
        for field_id in re.findall(
                r'<(?:input|textarea|select)[^>]*id="([^"]+)"', page):
            assert field_id in labelled, (path, field_id)


def test_css_and_widget_accessibility_hooks():
    css = (ROOT / "static/style.css").read_text()
    assert ".skip-link:focus" in css
    assert ":focus-visible" in css
    assert "outline: 3px solid" in css
    widget = (ROOT / "static/widget.js").read_text()
    assert "aria-expanded" in widget
    assert "aria-controls" in widget
    assert "our-own-ai-widget-frame" in widget
    assert "frame.title" in widget
    chat_js = (ROOT / "static/chat.js").read_text()
    assert "Mark this answer" in chat_js
