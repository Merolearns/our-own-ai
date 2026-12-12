"""Optional Sentry error tracking, off unless SENTRY_DSN is set.

Privacy posture (this app holds leads, tickets, and chat content):
- No DSN in the environment = fully disabled: sentry_sdk is not even
  imported, nothing phones home, behaviour is byte-identical.
- With a DSN: send_default_pii=False, request bodies never captured
  (max_request_body_size="never"), breadcrumbs dropped at the source,
  and every event passes scrub_event, which rebuilds it from an
  allowlist — exception type + stack frames (file/function/line, no
  locals), request method + path (no query, headers, cookies), and
  redacted message text. User, extra, contexts, and tags are dropped
  wholesale, so lead/ticket/chat content has no field to ride in on.
- No performance tracing (traces_sample_rate=0): errors only.

The DSN itself is a secret-ish credential: it lives in the VPS .env
like every other key, never in the repo, and is never logged here.
"""

import logging
import os
import re

log = logging.getLogger(__name__)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# Phone-ish runs: 7+ digits with common separators. Deliberately broad —
# over-redacting an error message costs nothing, under-redacting a
# customer's phone number costs trust.
_PHONE = re.compile(r"\+?\d[\d\s().-]{6,}\d")
# Secret shapes, mirroring store.REDACT_VALUE_PATTERNS (kept local so
# this module stays importable without the store).
_SECRET = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|sk-ant-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{30,})",
    re.IGNORECASE,
)
_NAMED_SECRET = re.compile(
    r"(\b(?:api[_-]?key|apikey|authorization|bearer|token|password|passwd"
    r"|secret|client_secret|access_token|refresh_token|cookie|sessionid)"
    r"\b\s*[:=]\s*)\S+",
    re.IGNORECASE,
)


def _redact(value):
    if not isinstance(value, str):
        return value
    value = _SECRET.sub("[REDACTED]", value)
    value = _NAMED_SECRET.sub(r"\1[REDACTED]", value)
    value = _EMAIL.sub("[REDACTED]", value)
    return _PHONE.sub("[REDACTED]", value)


def _scrub_exception(exception):
    values = []
    for item in (exception or {}).get("values", []):
        frames = []
        for frame in (item.get("stacktrace") or {}).get("frames", []):
            frames.append({
                key: frame[key]
                for key in ("filename", "function", "lineno", "in_app")
                if key in frame
            })
        values.append({
            "type": item.get("type"),
            "module": item.get("module"),
            "value": _redact(item.get("value")),
            "stacktrace": {"frames": frames},
        })
    return {"values": values}


def scrub_event(event, hint=None):
    """Rebuild a Sentry event from an allowlist. See module docstring."""
    scrubbed = {
        key: event[key]
        for key in ("event_id", "timestamp", "platform", "level",
                    "logger", "transaction", "release", "environment",
                    "fingerprint")
        if key in event
    }
    if "exception" in event:
        scrubbed["exception"] = _scrub_exception(event["exception"])
    message = event.get("message")
    if isinstance(message, dict):
        scrubbed["message"] = {
            "formatted": _redact(message.get("formatted")),
        }
    elif message:
        scrubbed["message"] = _redact(message)
    request = event.get("request") or {}
    if request:
        # Path only: no host (tenant-identifying), no query string
        # (can carry tokens), no headers/cookies/body ever.
        url = request.get("url") or ""
        path = "/" + url.split("://", 1)[-1].split("/", 1)[-1] \
            if "://" in url else url
        scrubbed["request"] = {
            "method": request.get("method"),
            "url": path.split("?", 1)[0],
        }
    return scrubbed


def init_error_tracking():
    """Enable Sentry iff SENTRY_DSN is set. Returns True if enabled."""
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        send_default_pii=False,
        traces_sample_rate=0.0,
        max_request_body_size="never",
        before_send=scrub_event,
        before_breadcrumb=lambda crumb, hint: None,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
    )
    log.info("error tracking enabled (Sentry, scrubbed events only)")
    return True
