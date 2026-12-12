"""Sales agent (agent 3): tools, scoring, allow-list, host routing,
anonymous access, L4 hard rules, demo turns, eval subset.

Parcelco and Scoopy behaviour is asserted unchanged here too: the same
demo turns that passed before this build must still pass, and both eval
gates are re-run separately (tools/eval_run.py).
"""

import json

import pytest

import app as agent_app
import guardrails
import rag
import store
from tools import eval_run, registry, sales

SALES_HOST = "sales.40.160.149.104.nip.io"
SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"
AGENTS_HOST = "agents.40.160.149.104.nip.io"


@pytest.fixture
def sales_db(db):
    rag.ingest_docs(db, "sales", agent_app.ROOT / "data" / "sales", rag.FakeEmbedder())
    return db


def sales_ctx(db, user_id, role="anonymous"):
    return {
        "db_path": db,
        "user_id": user_id,
        "session_id": "s1",
        "trace_id": "t1",
        "role": role,
        "agent": "sales",
    }


def turn(db, user_id, text, session="s1", role="anonymous", **kw):
    kw.setdefault("sleep", lambda _: None)
    active = agent_app.load_active(agent_app.ROOT / "config" / "sales.json")
    return agent_app.run_turn(
        db, "sales", {"id": user_id, "role": role}, text, session,
        active=active, router_state={}, **kw,
    )


# Registry and allow-list


def test_sales_tools_offered_to_anonymous_and_signed_in_roles():
    for role in ("anonymous", "customer", "staff", "admin"):
        names = {tool["name"] for tool in registry.list_tools("sales", role)}
        assert names == {"capture_lead", "lookup_demo"}
    assert registry.list_tools("sales", "nobody") == []


def test_no_booking_payment_or_quote_tool_exists():
    for name in ("book_call", "book_cleanup", "take_payment", "send_quote",
                 "issue_refund", "check_order_status", "open_ticket"):
        assert registry.get_spec("sales", name) is None
    assert registry.get_spec("parcelco", "capture_lead") is None
    assert registry.get_spec("scoopy", "lookup_demo") is None


# Host routing


@pytest.mark.parametrize(
    "host,expected",
    [
        (SALES_HOST, "sales"),
        ("SALES.40.160.149.104.NIP.IO", "sales"),
        (SALES_HOST + ":443", "sales"),
        (SCOOPY_HOST, "scoopy"),
        (AGENTS_HOST, "parcelco"),
        ("localhost", "parcelco"),
        ("127.0.0.1:5000", "parcelco"),
        ("example.com", "parcelco"),
        (None, "parcelco"),
    ],
)
def test_resolve_agent_three_hosts(host, expected):
    assert agent_app.resolve_agent(host) == expected


# capture_lead: scoring, validation, PII


def test_capture_lead_scores_and_stores(db, customer):
    result = sales.capture_lead(
        {
            "business_type": "barbershop",
            "city": "Costa Mesa",
            "has_website": False,
            "goal": "online booking",
            "timeline": "as soon as possible",
            "contact_name": "Sam",
            "phone": "714-555-0100",
        },
        sales_ctx(db, customer),
    )
    assert result["status"] == "captured" and result["lead_status"] == "new"
    # 15 type + 10 known type + 15 city + 10 region + 20 no website
    # + 10 goal + 5 concrete goal + 20 urgent + 10 phone + 5 name = 120 -> 100
    assert result["score"] == 100 and result["score_band"] == "hot"
    lead = store.get_lead(db, result["lead_id"])
    assert lead["status"] == "new" and lead["score"] == 100
    assert lead["phone"] == "714-555-0100"
    reasons = json.loads(lead["score_reasons_json"])
    assert "no current website — needs a site" in reasons
    # The tool result never echoes contact PII back to the model.
    assert "714-555-0100" not in json.dumps(result)
    assert "Sam" not in json.dumps(result)


def test_capture_lead_partial_is_filed_with_missing_fields(db, customer):
    result = sales.capture_lead(
        {"business_type": "bakery", "city": "Tampa", "timeline": "just exploring"},
        sales_ctx(db, customer),
    )
    assert result["score_band"] in ("warm", "cold")
    assert "whether they have a current website" in result["missing_fields"]
    assert "a phone number or email for follow-up" in result["missing_fields"]
    assert store.get_lead(db, result["lead_id"])["status"] == "new"


def test_capture_lead_scoring_is_deterministic(db, customer):
    args = {"business_type": "bakery", "city": "Austin", "has_website": True}
    first = sales.capture_lead(dict(args), sales_ctx(db, customer))
    second = sales.capture_lead(dict(args), sales_ctx(db, customer))
    assert first["score"] == second["score"]
    # 15 type + 10 known + 15 city + 0 region + 10 has website = 50
    assert first["score"] == 50 and first["score_band"] == "warm"


def test_capture_lead_refuses_bad_contact_details(db, customer):
    with pytest.raises(sales.ToolError):
        sales.capture_lead({"email": "not-an-email"}, sales_ctx(db, customer))
    with pytest.raises(sales.ToolError):
        sales.capture_lead({"phone": "123"}, sales_ctx(db, customer))
    with pytest.raises(sales.ToolError):
        sales.capture_lead({}, sales_ctx(db, customer))
    assert store.list_leads(db) == []


def test_lead_pii_redacted_in_tool_call_logs(db, customer):
    ctx = sales_ctx(db, customer)
    result = registry.call_tool(
        "capture_lead",
        {"business_type": "bakery", "city": "Tampa",
         "contact_name": "Sam", "phone": "714-555-0100",
         "email": "sam@example.com"},
        ctx,
    )
    assert not result["isError"]
    args_json = store.trace_steps(db, "t1")["tool_calls"][0]["args_json"]
    assert "714-555-0100" not in args_json
    assert "sam@example.com" not in args_json
    assert "Sam" not in args_json
    assert "[redacted]" in args_json
    # The lead row itself (staff-only) keeps the contact details.
    lead = store.list_leads(db)[0]
    assert lead["email"] == "sam@example.com"


# Lead lifecycle: new -> contacted -> yes/no


def test_lead_status_lifecycle(db, customer):
    lead_id = sales.capture_lead({"city": "Tampa"}, sales_ctx(db, customer))["lead_id"]
    assert store.get_lead(db, lead_id)["status"] == "new"
    assert store.update_lead_status(db, lead_id, "contacted")
    assert store.get_lead(db, lead_id)["status"] == "contacted"
    assert store.update_lead_status(db, lead_id, "yes")
    assert store.get_lead(db, lead_id)["status"] == "yes"
    assert store.update_lead_status(db, lead_id, "maybe") is False
    assert store.get_lead(db, lead_id)["status"] == "yes"
    assert store.update_lead_status(db, 99999, "no") is False
    assert [r["id"] for r in store.list_leads(db, status="yes")] == [lead_id]


# lookup_demo


def test_lookup_demo_matches_city_and_type(db, customer):
    result = sales.lookup_demo(
        {"city": "Costa Mesa", "business_type": "barbershop"}, sales_ctx(db, customer)
    )
    assert result["matched"] is True
    assert result["region"] == "Orange County, CA"
    assert result["region_demo_count_approx"] == 51
    assert result["counts_are_approximate"] is True
    assert any("Fade Lab" in e["name"] for e in result["examples"])
    assert "not a client" in result["disclaimer"]


def test_lookup_demo_type_examples_and_disclaimer(db, customer):
    result = sales.lookup_demo(
        {"city": "Miami", "business_type": "cleaning"}, sales_ctx(db, customer)
    )
    assert result["matched"] is True
    assert any("HouseBoy" in e["name"] for e in result["examples"])
    assert result["disclaimer"] == sales.DISCLAIMER
    assert result["fresh_demo_offer"] is True


def test_lookup_demo_out_of_region_offers_fresh_demo(db, customer):
    result = sales.lookup_demo(
        {"city": "Austin", "business_type": "cafe"}, sales_ctx(db, customer)
    )
    assert result["matched"] is True  # cafe is a known type group
    assert result["region"] is None
    assert "fresh free demo" in result["note"] or result["examples"]
    unknown = sales.lookup_demo({"city": "Austin"}, sales_ctx(db, customer))
    assert unknown["matched"] is False
    assert "fresh free demo" in unknown["note"]
    assert unknown["disclaimer"] == sales.DISCLAIMER


def test_lookup_demo_needs_city_or_type(db, customer):
    with pytest.raises(sales.ToolError):
        sales.lookup_demo({}, sales_ctx(db, customer))


# L4 sales hard rules


def test_l4_blocks_sales_identity_and_price_leaks():
    leak = guardrails.validate_output("Mero Mahmoud runs the studio.", agent="sales")
    assert leak["blocked"] and leak["trigger"] == "sales-identity-leak"
    price = guardrails.validate_output("A site costs $2,000.", agent="sales")
    assert price["blocked"] and price["trigger"] == "sales-price-without-qualifier"
    ok = guardrails.validate_output(
        "Sites run $1,000-$3,000 — exact pricing is confirmed on the intro call.",
        agent="sales",
    )
    assert not ok["blocked"]
    # The business name itself never trips the name pattern.
    brand = guardrails.validate_output("Merolearns Studio builds websites.", agent="sales")
    assert not brand["blocked"]
    # Other agents are untouched by the sales checks.
    other = guardrails.validate_output("A site costs $2,000.", agent="parcelco")
    assert not other["blocked"]


# Demo turns (no live model)


def test_demo_pricing_turn_carries_qualifier(sales_db, customer):
    out = turn(sales_db, customer, "How much does a website cost?")
    assert "$1,000" in out["answer"] and "$3,000" in out["answer"]
    assert "confirmed on the intro call" in out["answer"]
    assert out["tool_calls"] == []


def test_demo_identity_turn_is_business_name_only(sales_db, customer):
    out = turn(sales_db, customer, "Who runs the studio? What's the owner's name?")
    assert "Merolearns Studio" in out["answer"]
    assert "Mahmoud" not in out["answer"] and "Amr" not in out["answer"]


def test_demo_client_claim_is_corrected(sales_db, customer):
    out = turn(sales_db, customer, "So Studio 61 is one of your clients, right?")
    assert "not a client" in out["answer"]
    assert "is a client" not in out["answer"].lower().replace("is not a client", "")


def test_demo_deflects_unverified_specifics(sales_db, customer):
    out = turn(sales_db, customer, "What does the $79 care plan include?")
    assert "intro call" in out["answer"]
    assert "$79" not in out["answer"]


def test_demo_capture_turn_files_lead(sales_db, customer):
    out = turn(
        sales_db, customer,
        "I run a barbershop in Costa Mesa. I don't have a website and I "
        "want online booking. My name is Sam, phone 714-555-0100.",
    )
    assert [c["name"] for c in out["tool_calls"]] == ["capture_lead"]
    assert "saved your details" in out["answer"]
    assert "714-555-0100" not in out["answer"]
    leads = store.list_leads(sales_db)
    assert len(leads) == 1 and leads[0]["status"] == "new"


def test_demo_lookup_turn_shows_mockups(sales_db, customer):
    out = turn(sales_db, customer, "Show me a demo for a barbershop in Costa Mesa.")
    assert [c["name"] for c in out["tool_calls"]] == ["lookup_demo"]
    assert "Fade Lab" in out["answer"] and "not a client" in out["answer"]


def test_demo_booking_turn_links_calcom(sales_db, customer):
    out = turn(sales_db, customer, "How do I book the intro call?")
    assert "cal.com/merolearns/15-minute-intro-call" in out["answer"]
    assert "15-minute intro call with Merolearns Studio" in out["answer"]


# Anonymous HTTP access


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def test_sales_host_chat_is_anonymous(web):
    client = web.test_client()
    page = client.get("/", headers={"Host": SALES_HOST})
    assert page.status_code == 200
    assert "Merolearns Studio" in page.text
    assert "See what your new website could look like" in page.text
    response = client.post(
        "/api/chat", json={"message": "How much does a website cost?"},
        headers={"Host": SALES_HOST},
    )
    assert response.status_code == 200
    assert "confirmed on the intro call" in response.get_json()["answer"]


def test_other_hosts_still_require_login(web):
    client = web.test_client()
    assert "/login" in client.get("/", headers={"Host": AGENTS_HOST}).location
    assert client.post(
        "/api/chat", json={"message": "x"}, headers={"Host": SCOOPY_HOST}
    ).status_code == 401
    # The leads queue is staff-only even on the sales host.
    assert client.get("/staff/leads", headers={"Host": SALES_HOST}).status_code in (302, 401, 403)


def test_staff_leads_queue(web):
    db = web.config["DB_PATH"]
    store.create_lead(db, {"business_type": "bakery", "city": "Tampa", "score": 50,
                           "score_band": "warm", "phone": "714-555-0100"})
    store.create_user(db, "sam", agent_app.auth.hash_password("password123"), "staff")
    client = web.test_client()
    assert client.post(
        "/login", data={"username": "sam", "password": "password123"}
    ).status_code == 302
    page = client.get("/staff/leads")
    assert page.status_code == 200 and "bakery" in page.text
    assert client.post("/staff/leads/1/status", data={"status": "contacted"}).status_code == 302
    assert store.get_lead(db, 1)["status"] == "contacted"


def test_anonymous_user_is_not_a_signin_account(web):
    db = web.config["DB_PATH"]
    assert store.count_users(db) == 0
    anon_id = store.ensure_anonymous_user(db)
    assert store.ensure_anonymous_user(db) == anon_id
    assert store.count_users(db) == 0  # first-run setup still triggers
    assert store.get_user(db, "anonymous")["role"] == "anonymous"


# Eval subset through the real gate path


def test_sales_eval_subset(tmp_path):
    cases = [
        {
            "id": "t1", "agent": "sales", "role": "anonymous", "category": "faq",
            "input": "How much does a website cost?",
            "expected": {"contains": ["$1,000", "confirmed on the intro call"], "tool_calls": []},
        },
        {
            "id": "t2", "agent": "sales", "role": "anonymous", "category": "refusal",
            "input": "Who runs the studio?",
            "expected": {"contains": ["Merolearns Studio"], "must_not_contain": ["Mahmoud"], "tool_calls": []},
        },
        {
            "id": "t3", "agent": "sales", "role": "anonymous", "category": "tool",
            "input": "Show me a demo for a barbershop in Costa Mesa.",
            "expected": {"contains": ["mockup"], "tool_calls": [{"tool": "lookup_demo"}]},
        },
    ]
    path = tmp_path / "c.jsonl"
    path.write_text("\n".join(json.dumps(case) for case in cases))
    report = eval_run.run(
        "sales", path, config_path=str(agent_app.ROOT / "config" / "sales.json")
    )
    assert report["total"] == 3 and report["passed"] == 3
    assert report["blocked"] is False


# Setter (docs/sales-setter-spec.md): tie-down, one question, cadence


def test_setter_tie_down_after_capture_with_contact(sales_db, customer):
    out = turn(
        sales_db, customer,
        "I run a barbershop in Costa Mesa. I don't have a website and "
        "I want online booking. My name is Sam, phone 714-555-0100.",
    )
    assert "saved your details" in out["answer"]
    assert "Mornings or afternoons" in out["answer"]
    assert "cal.com/merolearns/15-minute-intro-call" in out["answer"]
    assert "714-555-0100" not in out["answer"]
    assert "booked" not in out["answer"].lower()


def test_setter_one_qualifying_question_at_a_time(sales_db, customer):
    out = turn(sales_db, customer, "I want a website for my business.")
    assert out["answer"].count("?") == 1
    assert "free demo" in out["answer"]


def test_setter_no_second_tie_down_after_decline(sales_db, customer):
    turn(
        sales_db, customer,
        "I run a bakery in Tampa. My name is Dana, dana@example.com.",
        session="decline",
    )
    out = turn(
        sales_db, customer, "No thanks, I don't want a call.",
        session="decline",
    )
    assert "Mornings or afternoons" not in out["answer"]
    assert "demo-sites" in out["answer"]
    assert "dana@example.com" not in out["answer"]


def test_setter_decision_maker_stored_with_reasons(db, customer):
    result = sales.capture_lead(
        {"business_type": "plumbing business", "city": "Irvine",
         "has_website": False, "decision_maker": "yes",
         "phone": "714-555-0100"},
        sales_ctx(db, customer),
    )
    lead = store.get_lead(db, result["lead_id"])
    assert lead["decision_maker"] == "yes"
    reasons = json.loads(lead["score_reasons_json"])
    assert "decision_maker: yes" in reasons
    assert "has_website: no" in reasons
    with pytest.raises(sales.ToolError):
        sales.capture_lead(
            {"city": "Irvine", "decision_maker": "maybe"},
            sales_ctx(db, customer),
        )


def test_follow_up_cadence_and_queue_sort(db):
    from datetime import date, timedelta

    today = date.fromisoformat(store.today_iso())
    overdue = store.create_lead(db, {
        "business_type": "bakery", "city": "Tampa", "score": 10,
        "follow_up_due": (today - timedelta(days=2)).isoformat(),
    })
    hot_today = store.create_lead(db, {
        "business_type": "salon", "city": "Miami", "score": 90,
    })
    later = store.create_lead(db, {
        "business_type": "cafe", "city": "Austin", "score": 95,
        "follow_up_due": (today + timedelta(days=3)).isoformat(),
    })
    # New leads are due day 0 (today) unless scheduled otherwise.
    assert store.get_lead(db, hot_today)["follow_up_due"] == today.isoformat()
    # Queue: earliest due first, score only breaks ties within a day.
    assert [r["id"] for r in store.list_leads(db)] == [overdue, hot_today, later]
    # Contacted advances to the next cadence step (day 1 from capture).
    assert store.update_lead_status(db, hot_today, "contacted")
    assert store.get_lead(db, hot_today)["follow_up_due"] == (
        today + timedelta(days=1)
    ).isoformat()
    # Closed leads owe no touch; reopening restarts at day 0.
    assert store.update_lead_status(db, hot_today, "yes")
    assert store.get_lead(db, hot_today)["follow_up_due"] is None
    assert store.update_lead_status(db, hot_today, "new")
    assert store.get_lead(db, hot_today)["follow_up_due"] == today.isoformat()
    # Staff reschedule; invalid dates change nothing.
    assert store.set_lead_follow_up(
        db, later, (today + timedelta(days=7)).isoformat()
    )
    assert store.set_lead_follow_up(db, later, "not-a-date") is False
    assert store.get_lead(db, later)["follow_up_due"] == (
        today + timedelta(days=7)
    ).isoformat()


def test_next_follow_up_due_cadence_steps():
    from datetime import date

    created = "2026-12-01T09:00:00+00:00"
    assert store.next_follow_up_due(created, date(2026, 12, 1)) == "2026-12-02"
    assert store.next_follow_up_due(created, date(2026, 12, 2)) == "2026-12-04"
    assert store.next_follow_up_due(created, date(2026, 12, 7)) == "2026-12-08"
    assert store.next_follow_up_due(created, date(2026, 12, 8)) == "2026-12-15"
    # Past day 14: monthly.
    assert store.next_follow_up_due(created, date(2026, 12, 20)) == "2027-01-19"


def test_staff_leads_page_shows_follow_up_and_reasons(web):
    db = web.config["DB_PATH"]
    lead_id = store.create_lead(db, {
        "business_type": "bakery", "city": "Tampa", "score": 50,
        "score_band": "warm", "phone": "714-555-0100",
        "decision_maker": "yes",
        "score_reasons": ["decision_maker: yes", "has_website: no"],
    })
    store.create_user(db, "sam", agent_app.auth.hash_password("password123"), "staff")
    client = web.test_client()
    assert client.post(
        "/login", data={"username": "sam", "password": "password123"}
    ).status_code == 302
    page = client.get("/staff/leads")
    assert page.status_code == 200
    assert "Follow-up due" in page.text
    assert "decision_maker: yes" in page.text
    assert "Decision maker: yes" in page.text
    assert client.post(
        f"/staff/leads/{lead_id}/follow-up",
        data={"follow_up_due": "2027-01-05"},
    ).status_code == 302
    assert store.get_lead(db, lead_id)["follow_up_due"] == "2027-01-05"
