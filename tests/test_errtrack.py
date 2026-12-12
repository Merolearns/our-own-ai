"""Sentry wiring: disabled by default, allowlist-scrubbed when on."""

import sys
import types

import errtrack


def test_disabled_without_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    # Even if sentry_sdk were importable, init must not touch it.
    fake = types.ModuleType("sentry_sdk")
    fake.init = lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("sentry init called without a DSN")
    )
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)
    assert errtrack.init_error_tracking() is False


def test_disabled_with_blank_dsn(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", "  ")
    assert errtrack.init_error_tracking() is False


def test_enabled_only_with_dsn_and_scrubbed(monkeypatch):
    calls = {}
    fake = types.ModuleType("sentry_sdk")
    fake.init = lambda **kwargs: calls.update(kwargs)
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    assert errtrack.init_error_tracking() is True
    assert calls["send_default_pii"] is False
    assert calls["traces_sample_rate"] == 0.0
    assert calls["max_request_body_size"] == "never"
    assert calls["before_send"] is errtrack.scrub_event
    # Breadcrumbs dropped at the source.
    assert calls["before_breadcrumb"]({"message": "x"}, {}) is None


def _dirty_event():
    return {
        "event_id": "abc",
        "level": "error",
        "logger": "app",
        "transaction": "/api/chat",
        "exception": {"values": [{
            "type": "ValueError",
            "module": "app",
            "value": "lead jane@example.com phone (714) 555-0134 "
                     "key sk-1234567890abcdefghij",
            "stacktrace": {"frames": [{
                "filename": "app.py", "function": "chat", "lineno": 42,
                "in_app": True,
                "vars": {"message": "my address is 1 Secret St"},
                "context_line": "raise ValueError(lead_email)",
            }]},
        }]},
        "request": {
            "method": "POST",
            "url": "https://sales.example.com/api/chat?token=sekret",
            "query_string": "token=sekret",
            "headers": {"Cookie": "session=sekret"},
            "cookies": {"session": "sekret"},
            "data": {"message": "call me at 714-555-0134"},
        },
        "user": {"id": 7, "email": "jane@example.com"},
        "extra": {"ticket_body": "gate code 1234"},
        "contexts": {"runtime": {"name": "CPython"}},
        "tags": {"tenant": "acme"},
        "breadcrumbs": {"values": [{"message": "POST /api/chat"}]},
        "message": {"formatted": "failed for jane@example.com"},
    }


def test_scrub_event_drops_pii_fields():
    scrubbed = errtrack.scrub_event(_dirty_event())
    blob = repr(scrubbed)
    for leaked in ("jane@example.com", "555-0134", "sekret",
                   "1 Secret St", "gate code", "acme", "lead_email",
                   "sk-1234567890"):
        assert leaked not in blob, leaked
    for dropped in ("user", "extra", "contexts", "tags", "breadcrumbs"):
        assert dropped not in scrubbed
    assert scrubbed["request"] == {"method": "POST", "url": "/api/chat"}
    frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert frame == {"filename": "app.py", "function": "chat",
                     "lineno": 42, "in_app": True}
    assert scrubbed["exception"]["values"][0]["type"] == "ValueError"
    assert scrubbed["transaction"] == "/api/chat"


def test_scrub_event_tolerates_minimal_events():
    assert errtrack.scrub_event({}) == {}
    assert errtrack.scrub_event({"level": "info"}) == {"level": "info"}
