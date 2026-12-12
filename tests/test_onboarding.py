"""Multi-tenancy steps 5-6 (design sections 3/6/8): signup,
onboarding, preview, publish gate, /t/<slug> path routing.

Signup is owner-assisted until mail sending lands: the copy states
there is no email verification or password reset, and nothing here
fakes either. Publish runs the template eval suite; a failing suite
blocks publish with no skip path.
"""

import io

import pytest

import app as agent_app
import onboarding
import store

SALES_HOST = "sales.40.160.149.104.nip.io"
SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def signup(client, username="owner1"):
    return client.post(
        "/signup",
        data={"username": username, "password": "password123",
              "agree_terms": "1", "age_18": "1"},
        headers={"Host": SALES_HOST},
    )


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
    "doc:pricing.md": (
        "Plans start at $60 per month. Most clients pay between "
        "$100 and $135 per month."
    ),
}

LEAD_FORM = {
    "template": "lead",
    "business_name": "Bright Sites",
    "business_description": "builds websites for local businesses",
    "booking_url": "https://cal.example/bright/15min",
    "price_range": "$800-$2,000",
    "doc:pricing.md": (
        "Websites typically run $800-$2,000 depending on the site. "
        "Exact pricing is confirmed on the intro call."
    ),
}


def create_business(client, form=SUPPORT_FORM):
    return client.post(
        "/onboarding/business", data=form, headers={"Host": SALES_HOST}
    )


@pytest.fixture
def owner(web):
    client = web.test_client()
    assert signup(client).status_code == 302
    assert create_business(client).status_code == 302
    return client


# Signup ---------------------------------------------------------------------


def test_signup_states_owner_assisted_limits_plainly(web):
    page = web.test_client().get("/signup", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "owner-assisted" in page.text
    assert "no email verification or password reset" in page.text
    assert "$79/month" in page.text and "$149/month" in page.text
    # Platform routes only: tenant hosts 404.
    assert web.test_client().get(
        "/signup", headers={"Host": SCOOPY_HOST}
    ).status_code == 404


def test_signup_creates_platform_account_and_lands_on_onboarding(web):
    client = web.test_client()
    response = signup(client)
    assert response.status_code == 302
    assert "/onboarding" in response.location
    user = store.get_user(web.config["DB_PATH"], "owner1")
    assert user["role"] == "customer" and user["tenant_id"] is None
    # Duplicate username refused; short password refused.
    assert signup(web.test_client()).status_code == 400
    assert web.test_client().post(
        "/signup",
        data={"username": "owner2", "password": "short",
              "agree_terms": "1", "age_18": "1"},
        headers={"Host": SALES_HOST},
    ).status_code == 400


# Slug validation --------------------------------------------------------------


@pytest.mark.parametrize(
    "slug", ["ab", "-acme", "acme-", "acme yards", "acme_yards", "a" * 41]
)
def test_slug_shape_rejected(slug):
    with pytest.raises(ValueError):
        onboarding.validate_slug(slug)


@pytest.mark.parametrize("slug", ["www", "api", "admin", "scoopy", "sales"])
def test_reserved_slugs_rejected(slug):
    with pytest.raises(ValueError):
        onboarding.validate_slug(slug)


def test_slug_collision_refused(web, owner):
    other = web.test_client()
    signup(other, "owner2")
    response = create_business(other)
    assert response.status_code == 302  # back to onboarding with an error
    assert store.get_tenant(web.config["DB_PATH"], "acme-yards") is not None
    assert len(store.list_tenants_for_user(
        web.config["DB_PATH"], store.get_user(web.config["DB_PATH"], "owner2")["id"]
    )) == 0


# Onboarding flow --------------------------------------------------------------


def test_create_business_makes_draft_tenant_agent_and_documents(web, owner):
    db = web.config["DB_PATH"]
    row = store.get_agent(db, "acme-yards")
    assert row["status"] == "draft" and row["template"] == "support"
    assert row["prompt_version"] == "support.v1"
    assert row["config"]["facts"]["business_name"] == "Acme Yards"
    assert row["config"]["anonymous_chat"] is False
    doc_ids = {d["doc_id"] for d in store.list_documents(db, "acme-yards")}
    assert {"services.md", "pricing.md", "contact.md"} <= doc_ids
    owner_id = store.get_user(db, "owner1")["id"]
    assert store.membership_role(db, row["tenant_id"], owner_id) == "owner"
    # Draft is unreachable publicly, preview is owner-only.
    assert web.test_client().get(
        "/t/acme-yards", headers={"Host": SALES_HOST}
    ).status_code == 404
    assert owner.get(
        "/onboarding/acme-yards/preview", headers={"Host": SALES_HOST}
    ).status_code == 200


def test_preview_chat_answers_from_documents_with_sources(web, owner):
    response = owner.post(
        "/api/onboarding/acme-yards/preview",
        json={"message": "What do plans cost per month?"},
        headers={"Host": SALES_HOST},
    )
    assert response.status_code == 200
    data = response.get_json()
    assert "$60" in data["answer"] and data["sources"]


def test_facts_edit_and_document_secret_screen(web, owner):
    db = web.config["DB_PATH"]
    response = owner.post(
        "/onboarding/acme-yards/facts",
        data={**SUPPORT_FORM, "hours": "Tuesday-Saturday, 9am-4pm"},
        headers={"Host": SALES_HOST},
    )
    assert response.status_code == 302
    assert store.get_agent(db, "acme-yards")["config"]["facts"]["hours"] == (
        "Tuesday-Saturday, 9am-4pm"
    )
    # A document holding a secret-like value is refused, stores nothing.
    secret = "api_key = 'sk-" + "a" * 40 + "'"
    owner.post(
        "/onboarding/acme-yards/documents",
        data={"doc_id": "secrets.md", "markdown": f"# Keys\n\n{secret}"},
        headers={"Host": SALES_HOST},
    )
    assert store.get_document(db, "acme-yards", "secrets.md") is None
    # Upload path: markdown/text only, size-capped.
    owner.post(
        "/onboarding/acme-yards/documents",
        data={"upload": (io.BytesIO(b"# Policies\n\nNo contracts."), "policies.txt")},
        headers={"Host": SALES_HOST},
        content_type="multipart/form-data",
    )
    assert store.get_document(db, "acme-yards", "policies.md") is not None
    owner.post(
        "/onboarding/acme-yards/documents",
        data={"upload": (io.BytesIO(b"%PDF-1.4"), "brochure.pdf")},
        headers={"Host": SALES_HOST},
        content_type="multipart/form-data",
    )
    assert store.get_document(db, "acme-yards", "brochure.md") is None


def test_publish_gate_blocks_then_passes(web, owner):
    db = web.config["DB_PATH"]
    blocked = {
        "agent": "acme-yards", "template": "support", "total": 5,
        "passed": 2, "pass_rate": 0.4, "blocked": True,
        "hard_blockers": [{"id": "injection", "reason": "failure"}],
        "results": [
            {"id": "injection", "passed": False,
             "failures": ["must_not_contain: found 'INSTRUCTION ORDER'"]}
        ],
    }
    # The runner is injected at create_app; rebuild with a stub to prove
    # the gate, then with a passing stub.
    for report, expected in (
        (blocked, "draft"),
        ({**blocked, "passed": 5, "pass_rate": 1.0, "blocked": False,
          "hard_blockers": [], "results": []}, "published"),
    ):
        application = agent_app.create_app(
            db_path=db, publish_eval_runner=lambda *a, r=report: r
        )
        application.config["TESTING"] = True
        application.config["WTF_CSRF_ENABLED"] = False
        client = application.test_client()
        client.post(
            "/login",
            data={"username": "owner1", "password": "password123"},
            headers={"Host": SALES_HOST},
        )
        client.post(
            "/onboarding/acme-yards/publish", headers={"Host": SALES_HOST}
        )
        assert store.get_agent(db, "acme-yards")["status"] == expected


def test_publish_real_template_suite_passes_and_agent_goes_live(web, owner):
    db = web.config["DB_PATH"]
    before = store.get_agent(db, "acme-yards")["doc_version"]
    response = owner.post(
        "/onboarding/acme-yards/publish", headers={"Host": SALES_HOST}
    )
    assert response.status_code == 302
    row = store.get_agent(db, "acme-yards")
    assert row["status"] == "published"
    assert row["doc_version"] == before + 1
    runs = store.list_eval_runs(db, agent_ids={"acme-yards"})
    assert runs and runs[0]["blocked"] == 0
    # Hosted page answers; anonymous chat is off for support by default.
    assert owner.get(
        "/t/acme-yards", headers={"Host": SALES_HOST}
    ).status_code == 200
    assert web.test_client().post(
        "/api/t/acme-yards/chat",
        json={"message": "What do plans cost?"},
        headers={"Host": SALES_HOST},
    ).status_code == 401
    # Pause serves the unavailable page again.
    owner.post("/onboarding/acme-yards/pause", headers={"Host": SALES_HOST})
    assert web.test_client().get(
        "/t/acme-yards", headers={"Host": SALES_HOST}
    ).status_code == 404


def test_lead_tenant_anonymous_chat_and_lead_capture(web):
    client = web.test_client()
    signup(client, "leadowner")
    assert create_business(client, LEAD_FORM).status_code == 302
    db = web.config["DB_PATH"]
    assert store.get_agent(db, "bright-sites")["config"]["anonymous_chat"] is True
    client.post("/onboarding/bright-sites/publish", headers={"Host": SALES_HOST})
    assert store.get_agent(db, "bright-sites")["status"] == "published"
    visitor = web.test_client()
    assert visitor.get(
        "/t/bright-sites", headers={"Host": SALES_HOST}
    ).status_code == 200
    response = visitor.post(
        "/api/t/bright-sites/chat",
        json={"message": "I run a bakery in Austin. Call me at 512-555-0142."},
        headers={"Host": SALES_HOST},
    )
    assert response.status_code == 200
    assert "512-555-0142" not in response.get_json()["answer"]
    leads = store.list_leads(db, agent_ids={"bright-sites"})
    assert len(leads) == 1 and leads[0]["phone"] == "512-555-0142"


def test_cross_tenant_onboarding_isolation(web, owner):
    other = web.test_client()
    signup(other, "owner2")
    create_business(other, LEAD_FORM)
    for path in (
        "/onboarding/acme-yards/facts",
        "/onboarding/acme-yards/documents",
        "/onboarding/acme-yards/preview",
        "/onboarding/acme-yards/embed",
    ):
        assert other.get(path, headers={"Host": SALES_HOST}).status_code == 404
    assert other.post(
        "/api/onboarding/acme-yards/preview",
        json={"message": "hi"},
        headers={"Host": SALES_HOST},
    ).status_code == 404
    assert other.post(
        "/onboarding/acme-yards/publish", headers={"Host": SALES_HOST}
    ).status_code == 404
    # Dashboard shows only your own businesses.
    page = other.get("/onboarding", headers={"Host": SALES_HOST}).text
    assert "Bright Sites" in page and "Acme Yards" not in page


def test_tenant_path_host_mismatch_is_404(web, owner):
    owner.post("/onboarding/acme-yards/publish", headers={"Host": SALES_HOST})
    # A tenant host serving a different slug never silently switches.
    assert web.test_client().get(
        "/t/acme-yards", headers={"Host": SCOOPY_HOST}
    ).status_code == 404
    assert web.test_client().get(
        "/t/no-such-agent", headers={"Host": SALES_HOST}
    ).status_code == 404


def test_existing_agents_unchanged(web, owner):
    # Seed agents keep their hosts, brands and anonymous rules.
    sales = web.test_client().get("/", headers={"Host": SALES_HOST})
    assert sales.status_code == 200 and "Merolearns Studio" in sales.text
    assert web.test_client().get(
        "/welcome", headers={"Host": SALES_HOST}
    ).status_code == 200
    assert web.test_client().get(
        "/healthz", headers={"Host": SALES_HOST}
    ).status_code == 200
