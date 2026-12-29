"""Product marketing pages: /welcome, /pricing and /done-for-you.

They serve on the sales host only (the public, anonymous surface)
so the sales root stays the anonymous chat and Parcelco/Scoopy
customers never see product copy. One CTA per page: the intro
call. No invented users, revenue, ratings or scarcity, and never
a personal name or address — business identity only.
"""

import re

import pytest

import app as agent_app

SALES_HOST = "sales.40.160.149.104.nip.io"
SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"
AGENTS_HOST = "agents.40.160.149.104.nip.io"
INTRO_CALL = "https://cal.com/merolearns/15-minute-intro-call"

# Personal identifiers that must never reach a public page.
LEAKS = re.compile(
    r"\bAmr\b|Mahmoud|Placentia|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b"
    r"|\b\d{3,5}\s+[A-Z][a-z]+\s+(?:St|Street|Ave|Avenue|Blvd|Rd|Road|Dr|Drive)\b"
)


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def get(web, path, host=SALES_HOST):
    return web.test_client().get(path, headers={"Host": host})


def test_welcome_serves_on_sales_host(web):
    response = get(web, "/welcome")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Our Own AI" in body
    assert "Merolearns Studio" in body
    assert INTRO_CALL in body
    assert 'href="/pricing"' in body
    assert 'href="/done-for-you"' in body
    # Demo businesses are concept mockups, never clients.
    assert "concept mockups" in body
    assert "not client work" in body
    # Marketing pages run no model: no demo-mode banner.
    assert "demo mode" not in body.lower()


def test_pricing_serves_with_price_headlines(web):
    response = get(web, "/pricing")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Support agent" in body and "$79" in body
    assert "Lead agent" in body and "$149" in body
    assert "/month" in body
    assert INTRO_CALL in body
    # Honest terms: confirmed on the call, nothing sold on-page.
    assert "confirmed on the intro call" in body
    assert "no card is taken on this page" in body
    assert 'href="/done-for-you"' in body


def test_done_for_you_serves_package_details(web):
    response = get(web, "/done-for-you")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Our Own AI" in body
    assert "Merolearns Studio" in body
    assert "What we set up for you" in body
    assert "Facts and documents" in body
    assert "Agent configuration" in body
    assert "Preview and publish checks" in body
    assert "Website widget and staff training" in body
    assert "How the setup runs" in body
    assert "First-week check" in body
    assert "What your business provides" in body
    assert "Support agent" in body and "$79" in body
    assert "Lead agent" in body and "$149" in body
    assert "/month" in body
    # No approved setup-fee figure exists in data/sales, so the page
    # must not invent one.
    assert "any setup fee" in body
    assert "confirmed on the intro call" in body
    assert "No card is taken on this page" in body
    assert "concept mockups, not client work" in body
    assert "demo mode" not in body.lower()


def test_marketing_pages_have_one_cta(web):
    for path in ("/welcome", "/pricing", "/done-for-you"):
        body = get(web, path).get_data(as_text=True)
        # The intro call is the single call to action, however
        # often it repeats; no other booking/checkout links.
        assert body.count('class="cta"') >= 1
        assert body.count(INTRO_CALL) == body.count('class="cta"')


def test_marketing_pages_make_no_invented_claims(web):
    for path in ("/welcome", "/pricing", "/done-for-you"):
        body = get(web, path).get_data(as_text=True).lower()
        for claim in (
            "most popular",
            "limited time",
            "only a few spots",
            "trusted by",
            "★",
            "testimonial",
            "guaranteed results",
        ):
            assert claim not in body


def test_marketing_pages_never_leak_personal_details(web):
    for path in ("/welcome", "/pricing", "/done-for-you"):
        body = get(web, path).get_data(as_text=True)
        assert not LEAKS.search(body)


def test_marketing_pages_404_on_agent_hosts(web):
    for host in (AGENTS_HOST, SCOOPY_HOST):
        for path in ("/welcome", "/done-for-you"):
            assert get(web, path, host=host).status_code == 404
    assert get(web, "/pricing", host=SCOOPY_HOST).status_code == 404


def test_pricing_serves_on_agents_host(web):
    response = get(web, "/pricing", host=AGENTS_HOST)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Support agent" in body and "$79" in body
    assert "Lead agent" in body and "$149" in body


def test_sales_root_stays_anonymous_chat(web):
    response = get(web, "/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "See what your new website could look like" in body
    assert 'id="composer"' in body


def test_marketing_pages_are_lightweight(web):
    for path in ("/welcome", "/pricing", "/done-for-you"):
        body = get(web, path).get_data(as_text=True)
        assert "<img" not in body
        assert "fonts.googleapis" not in body
        assert len(body.encode()) < 30_000


def test_marketing_analytics_consent_gated(web, monkeypatch):
    monkeypatch.setattr(
        agent_app, "ANALYTICS_URL", "https://analytics.example.test"
    )
    for path in ("/welcome", "/pricing", "/done-for-you"):
        body = get(web, path).get_data(as_text=True)
        assert "consent-banner" in body
        assert "Nothing is tracked until you allow it" in body
        # Count script is injected only after consent, never pre-loaded.
        assert 'src="https://analytics.example.test/count.js"' not in body
        # Product pages count under their own analytics namespace.
        assert '"/product" + p' in body
