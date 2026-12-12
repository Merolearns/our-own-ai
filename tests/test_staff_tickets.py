"""Staff ticket inbox (/staff/tickets): membership scoping exactly
like leads/traces, status filter + transitions, CSRF on the POST,
anonymous/customer denied."""

import re

import pytest

import app as agent_app
import store

SCOOPY_HOST = "scoopy.40.160.149.104.nip.io"
SALES_HOST = "sales.40.160.149.104.nip.io"


@pytest.fixture
def web(tmp_path):
    application = agent_app.create_app(db_path=str(tmp_path / "web.db"))
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False
    return application


def _user(db, username, role="customer"):
    return store.create_user(
        db, username, agent_app.auth.hash_password("password123"), role
    )


def _login(web, username, host=SCOOPY_HOST):
    client = web.test_client()
    response = client.post(
        "/login",
        data={"username": username, "password": "password123"},
        headers={"Host": host},
    )
    assert response.status_code == 302
    return client


@pytest.fixture
def tickets(web):
    """One scoopy ticket (older), one newer scoopy ticket, one sales
    ticket — plus a scoopy tenant-staff login (tenant 2)."""
    db = web.config["DB_PATH"]
    requester = _user(db, "visitor")
    older = store.create_ticket(
        db, requester, None, "Older callback", "call me", "normal", "scoopy"
    )
    newer = store.create_ticket(
        db, requester, None, "Newer quote", "quote please", "urgent", "scoopy"
    )
    sales = store.create_ticket(
        db, requester, None, "Sales secret", "not yours", "normal", "sales"
    )
    staff_id = _user(db, "scoopy-staff")
    store.add_membership(db, 2, staff_id, "staff")
    return {"db": db, "older": older, "newer": newer, "sales": sales}


def test_tenant_staff_list_scoped_filtered_newest_first(web, tickets):
    client = _login(web, "scoopy-staff")
    page = client.get("/staff/tickets", headers={"Host": SCOOPY_HOST})
    assert page.status_code == 200
    assert "Newer quote" in page.text and "Older callback" in page.text
    assert "Sales secret" not in page.text
    # Newest first.
    assert page.text.index("Newer quote") < page.text.index("Older callback")
    # Nav link present for tenant staff.
    assert 'href="/staff/tickets"' in page.text

    store.update_ticket_status(tickets["db"], tickets["newer"], "in_progress")
    open_page = client.get(
        "/staff/tickets?status=open", headers={"Host": SCOOPY_HOST}
    )
    assert "Older callback" in open_page.text
    assert "Newer quote" not in open_page.text
    assert client.get(
        "/staff/tickets?status=bogus", headers={"Host": SCOOPY_HOST}
    ).status_code == 404

    detail = client.get(
        f"/staff/tickets/{tickets['newer']}", headers={"Host": SCOOPY_HOST}
    )
    assert detail.status_code == 200
    assert "quote please" in detail.text and "in progress" in detail.text


def test_cross_tenant_detail_and_status_are_404(web, tickets):
    client = _login(web, "scoopy-staff")
    assert client.get(
        f"/staff/tickets/{tickets['sales']}", headers={"Host": SCOOPY_HOST}
    ).status_code == 404
    assert client.post(
        f"/staff/tickets/{tickets['sales']}/status",
        data={"status": "closed"},
        headers={"Host": SCOOPY_HOST},
    ).status_code == 404
    assert store.get_ticket(tickets["db"], tickets["sales"])["status"] == "open"
    # On a host whose tenant they don't belong to, the inbox itself 404s.
    sales_client = _login(web, "scoopy-staff", SALES_HOST)
    assert sales_client.get(
        "/staff/tickets", headers={"Host": SALES_HOST}
    ).status_code == 404


def test_platform_staff_see_all_and_move_status(web, tickets):
    _user(tickets["db"], "sam", "staff")
    client = _login(web, "sam")
    page = client.get("/staff/tickets", headers={"Host": SCOOPY_HOST})
    assert page.status_code == 200 and "Sales secret" in page.text

    for status in ("in_progress", "resolved", "closed", "open"):
        response = client.post(
            f"/staff/tickets/{tickets['older']}/status",
            data={"status": status},
            headers={"Host": SCOOPY_HOST},
        )
        assert response.status_code == 302
        row = store.get_ticket(tickets["db"], tickets["older"])
        assert row["status"] == status and row["updated_at"]

    # Unknown status changes nothing.
    client.post(
        f"/staff/tickets/{tickets['older']}/status",
        data={"status": "bogus"},
        headers={"Host": SCOOPY_HOST},
    )
    assert store.get_ticket(tickets["db"], tickets["older"])["status"] == "open"
    assert client.get(
        "/staff/tickets/999999", headers={"Host": SCOOPY_HOST}
    ).status_code == 404


def test_anonymous_and_customer_denied(web, tickets):
    _user(tickets["db"], "plain-customer")
    anon = web.test_client()
    for path in ("/staff/tickets", f"/staff/tickets/{tickets['older']}"):
        response = anon.get(path, headers={"Host": SCOOPY_HOST})
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]
    assert anon.post(
        f"/staff/tickets/{tickets['older']}/status",
        data={"status": "closed"},
        headers={"Host": SCOOPY_HOST},
    ).status_code == 302

    customer = _login(web, "plain-customer")
    assert customer.get(
        "/staff/tickets", headers={"Host": SCOOPY_HOST}
    ).status_code == 403
    assert customer.get(
        f"/staff/tickets/{tickets['older']}", headers={"Host": SCOOPY_HOST}
    ).status_code == 403
    assert customer.post(
        f"/staff/tickets/{tickets['older']}/status",
        data={"status": "closed"},
        headers={"Host": SCOOPY_HOST},
    ).status_code == 403
    assert store.get_ticket(tickets["db"], tickets["older"])["status"] == "open"


def test_status_post_requires_csrf_token(web, tickets):
    client = _login(web, "scoopy-staff")
    web.config["WTF_CSRF_ENABLED"] = True
    assert client.post(
        f"/staff/tickets/{tickets['older']}/status",
        data={"status": "closed"},
        headers={"Host": SCOOPY_HOST},
    ).status_code == 400
    assert store.get_ticket(tickets["db"], tickets["older"])["status"] == "open"

    detail = client.get(
        f"/staff/tickets/{tickets['older']}", headers={"Host": SCOOPY_HOST}
    )
    token = re.search(
        r'name="csrf_token" value="([^"]+)"', detail.text
    ).group(1)
    assert client.post(
        f"/staff/tickets/{tickets['older']}/status",
        data={"status": "closed", "csrf_token": token},
        headers={"Host": SCOOPY_HOST},
    ).status_code == 302
    assert store.get_ticket(tickets["db"], tickets["older"])["status"] == "closed"


def test_store_scoping_and_counts(db, customer):
    mine = store.create_ticket(db, customer, None, "mine", "d", "normal", "scoopy")
    store.create_ticket(db, customer, None, "theirs", "d", "normal", "sales")
    assert [t["id"] for t in store.list_staff_tickets(db, agent_ids={"scoopy"})] == [mine]
    assert store.list_staff_tickets(db, agent_ids=set()) == []
    assert store.list_staff_tickets(db, status="bogus") == []
    assert store.count_staff_tickets(db, agent_ids={"scoopy"}) == {
        "open": 1, "in_progress": 0, "resolved": 0, "closed": 0,
    }
    # Scoped update cannot touch another tenant's ticket.
    assert not store.update_ticket_status(db, mine, "closed", agent_ids={"sales"})
    assert store.get_ticket(db, mine)["status"] == "open"
    assert not store.update_ticket_status(db, mine, "bogus")
    assert store.update_ticket_status(db, mine, "resolved", agent_ids={"scoopy"})
