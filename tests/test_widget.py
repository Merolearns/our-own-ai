"""Embed widget (design section 4, step 7): /embed/<slug> is the only
frameable route family, frame-ancestors is the tenant's exact allowed
origins, chat is anonymous-only and works with cookies blocked
(sessionStorage chat id + signed embed token)."""

import html
import re

import pytest

import app as agent_app
import onboarding
import store
from tests.test_onboarding import SALES_HOST, create_business, signup


@pytest.fixture
def published(web):
    client = web.test_client()
    signup(client)
    create_business(client)
    client.post("/onboarding/acme-yards/publish", headers={"Host": SALES_HOST})
    assert store.get_agent(
        web.config["DB_PATH"], "acme-yards"
    )["status"] == "published"
    return client


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def allow_origins(owner, origins):
    return owner.post(
        "/onboarding/acme-yards/embed",
        data={"allowed_origins": origins},
        headers={"Host": SALES_HOST},
    )


def embed_token(client):
    page = client.get("/embed/acme-yards", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    return re.search(r'data-embed-token="([^"]+)"', page.text).group(1), page


def test_widget_disabled_without_allowed_origins(web, published):
    page = web.test_client().get(
        "/embed/acme-yards", headers={"Host": SALES_HOST}
    )
    assert page.status_code == 404
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]


def test_frame_ancestors_exact_allowed_origins(web, published, monkeypatch):
    monkeypatch.setattr(agent_app, "ANALYTICS_URL", "https://analytics.example")
    allow_origins(published, "https://www.acmeyards.example\nhttps://acmeyards.example")
    page = web.test_client().get(
        "/embed/acme-yards", headers={"Host": SALES_HOST}
    )
    assert page.status_code == 200
    csp = page.headers["Content-Security-Policy"]
    assert (
        "frame-ancestors 'self' https://www.acmeyards.example "
        "https://acmeyards.example"
    ) in csp
    # Consent banner inside the iframe; analytics path is /<slug>/embed,
    # and nothing loads before Allow.
    assert "consent-banner" in page.text
    assert "/acme-yards/embed" in page.text
    # Every other route keeps frame-ancestors 'none'.
    other = web.test_client().get("/welcome", headers={"Host": SALES_HOST})
    assert "frame-ancestors 'none'" in other.headers["Content-Security-Policy"]
    tenant_page = web.test_client().get(
        "/t/acme-yards", headers={"Host": SALES_HOST}
    )
    assert "frame-ancestors 'none'" in tenant_page.headers[
        "Content-Security-Policy"
    ]


def test_allowed_origins_validation():
    assert onboarding.validate_allowed_origins(
        "https://www.example.com/\nhttp://localhost:5000"
    ) == ["https://www.example.com", "http://localhost:5000"]
    for bad in (
        "https://example.com/path",
        "http://example.com",
        "example.com",
        "https://user@example.com",
        "javascript:alert(1)",
    ):
        with pytest.raises(ValueError):
            onboarding.validate_allowed_origins(bad)


def test_embed_chat_anonymous_ticket_capture(web, published):
    allow_origins(published, "https://www.acmeyards.example")
    visitor = web.test_client()  # no cookies carried: fresh client
    token, _page = embed_token(visitor)
    response = visitor.post(
        "/api/embed/acme-yards/chat",
        json={
            "message": "Please call me back about a quote.",
            "embed_token": token,
            "chat_id": "chat-12345",
        },
        headers={
            "Host": SALES_HOST,
            "X-Embed-Chat": "1",
            "Origin": "https://www.acmeyards.example",
        },
    )
    assert response.status_code == 200
    assert "ticket" in response.get_json()["answer"]
    tickets = store.list_tickets_for_agents(
        web.config["DB_PATH"], {"acme-yards"}
    )
    assert len(tickets) == 1


def test_embed_chat_rejects_unlisted_origin_and_missing_marker(web, published):
    allow_origins(published, "https://www.acmeyards.example")
    visitor = web.test_client()
    token, _page = embed_token(visitor)
    body = {"message": "hi", "embed_token": token, "chat_id": "chat-12345"}
    # Unlisted origin.
    assert visitor.post(
        "/api/embed/acme-yards/chat",
        json=body,
        headers={
            "Host": SALES_HOST,
            "X-Embed-Chat": "1",
            "Origin": "https://evil.example",
        },
    ).status_code == 403
    # No embed marker header (a cross-site form cannot set it).
    assert visitor.post(
        "/api/embed/acme-yards/chat",
        json=body,
        headers={"Host": SALES_HOST, "Origin": "https://www.acmeyards.example"},
    ).status_code == 403
    # Forged token.
    assert visitor.post(
        "/api/embed/acme-yards/chat",
        json={**body, "embed_token": "forged"},
        headers={
            "Host": SALES_HOST,
            "X-Embed-Chat": "1",
            "Origin": "https://www.acmeyards.example",
        },
    ).status_code == 403


def test_widget_js_and_snippet(web, published):
    script = web.test_client().get("/widget.js", headers={"Host": SALES_HOST})
    assert script.status_code == 200
    assert "data-agent" in script.text and "/embed/" in script.text
    page = published.get(
        "/onboarding/acme-yards/embed", headers={"Host": SALES_HOST}
    )
    assert page.status_code == 200
    assert 'data-agent="acme-yards"' in html.unescape(page.text)
    assert "/t/acme-yards" in page.text


def test_draft_agent_embed_unavailable(web):
    client = web.test_client()
    signup(client)
    create_business(client)
    allow = client.post(
        "/onboarding/acme-yards/embed",
        data={"allowed_origins": "https://www.acmeyards.example"},
        headers={"Host": SALES_HOST},
    )
    assert allow.status_code == 302
    page = web.test_client().get(
        "/embed/acme-yards", headers={"Host": SALES_HOST}
    )
    assert page.status_code == 404
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
