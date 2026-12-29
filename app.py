import argparse
import functools
import getpass
import hashlib
import json
import logging
import os
import re
import secrets
import time
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Flask,
    abort,
    g,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFProtect
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix

import auth
import billing
import cache
import errtrack
import guardrails
import mcp_server
import llm
import mailer
import oauth
import onboarding
import rag
import router
import store
from tools import parcelco, registry

log = logging.getLogger(__name__)

ROOT = Path(__file__).parent
PROMPTS_DIR = ROOT / "config" / "prompts"
# Self-hosted, consent-gated analytics (GoatCounter). Empty = off:
# no banner, no script, CSP unchanged. Set in the deploy compose.
ANALYTICS_URL = os.environ.get("ANALYTICS_URL", "").rstrip("/")
# The one public CTA on the product pages: a booking link the agent
# and the marketing pages share. Nothing is sold on-page yet.
INTRO_CALL_URL = "https://cal.com/merolearns/15-minute-intro-call"
# Legal pages: set LEGAL_EFFECTIVE_DATE in the deploy environment when
# the pages first publish or materially change. The version strings are
# what signup consent records store.
LEGAL_EFFECTIVE_DATE = os.environ.get(
    "LEGAL_EFFECTIVE_DATE", "December 12, 2026"
)
PRIVACY_VERSION = LEGAL_EFFECTIVE_DATE
TERMS_VERSION = LEGAL_EFFECTIVE_DATE

# One process serves every agent; the request Host header picks which one.
# The model loads once, the agent switch is cheap (prompt + tools + corpus
# partition per request). Anything not listed here is Parcelco, the default,
# so existing behaviour is unchanged.
AGENTS = ("parcelco", "scoopy", "sales")
HOST_AGENTS = {
    "scoopy.40.160.149.104.nip.io": "scoopy",
    "sales.40.160.149.104.nip.io": "sales",
}
AGENT_PROMPTS = {"parcelco": "parcelco.v1", "scoopy": "support.v1", "sales": "lead.v2"}
# Pre-template prompt versions, for the step-3 seed migration: a seed
# row still carrying one of these moves to the template prompt; any
# other version is an owner choice and is never overwritten.
LEGACY_PROMPTS = {"scoopy": "scoopy.v2", "sales": "sales.v3"}
# Seed rows still carrying any of these move to AGENT_PROMPTS on
# startup (setter upgrade: sales.v2 / lead.v1 -> lead.v2). Any other
# version is an owner choice and is never overwritten.
SEED_PROMPT_MIGRATIONS = {"sales": ("sales.v2", "lead.v1")}
AGENT_TEMPLATES = {"parcelco": "showcase", "scoopy": "support", "sales": "lead"}
# What the pages call each agent. The chat starters live in chat.html and
# are picked by brand id, so a Scoopy customer never sees Parcelco copy.
AGENT_BRANDS = {
    "parcelco": {
        "id": "parcelco",
        "name": "Nova",
        "title": "Parcelco Nova",
        "line": "Parcelco",
        "sub": "Nova support",
        "chat_heading": "Ask Nova about your parcels",
        "composer_label": "Message Nova",
        "composer_placeholder": "Ask about an order, a refund or delivery",
        "login_heading": "Log in to Nova",
        "first_run_note": "This account gets six demo orders to try Nova with.",
    },
    "scoopy": {
        "id": "scoopy",
        "name": "Scoopy Doog",
        "title": "Scoopy Doog support",
        "line": "Scoopy Doog",
        "sub": "support",
        "chat_heading": "Ask Scoopy Doog about your yard",
        "composer_label": "Message Scoopy Doog",
        "composer_placeholder": "Ask about pricing, visits or booking",
        "login_heading": "Log in to Scoopy Doog",
        "first_run_note": None,
    },
    "sales": {
        "id": "sales",
        "name": "Merolearns Studio",
        "title": "Merolearns Studio",
        "line": "Merolearns Studio",
        "sub": "website demos",
        "chat_heading": "See what your new website could look like",
        "composer_label": "Message Merolearns Studio",
        "composer_placeholder": "Ask about a demo, pricing or the intro call",
        "login_heading": "Log in to Merolearns Studio",
        "first_run_note": None,
    },
}
# Product marketing pages (/welcome, /pricing) wear the product
# brand, not the host agent's, and count analytics under their own
# namespace. They serve on the sales host only until a product
# domain exists, so Parcelco/Scoopy customers never see them.
PRODUCT_BRAND = {
    "id": "product",
    "name": "Our Own AI",
    "title": "Our Own AI by Merolearns Studio",
    "line": "Our Own AI",
    "sub": "by Merolearns Studio",
}


# Chat starters, mirrored from templates/chat.html (which still picks
# by brand id). They seed into brand_json so a tenant's starters become
# data, not template branches; a test pins the two copies together.
AGENT_STARTERS = {
    "parcelco": [
        {"prompt": "What is your refund policy?", "label": "What is your refund policy?"},
        {"prompt": "Where is order #1001?", "label": "Where is order #1001?"},
        {
            "prompt": "I'd like a refund for order #1006, the parcel arrived damaged.",
            "label": "Refund a damaged parcel",
        },
    ],
    "scoopy": [
        {
            "prompt": "What do Scoopy Doog plans cost per month?",
            "label": "What do plans cost?",
        },
        {
            "prompt": "What happens when the technician visits my yard?",
            "label": "What happens on a visit?",
        },
        {
            "prompt": "Please call me back about a quote for my yard.",
            "label": "Ask for a call back",
        },
    ],
    "sales": [
        {"prompt": "How much does a website cost?", "label": "How much does a website cost?"},
        {"prompt": "Show me a demo for my business", "label": "Show me a demo"},
        {"prompt": "I want a website for my business", "label": "I want a website"},
    ],
}
# Tenants 1-3 (design section 2.1): the three existing agents become
# tenant/agent rows unchanged. Scoopy/Sales run the template prompts
# (support.v1 / lead.v2) rendered with their seed facts, byte-identical
# to scoopy.v2 / sales.v3. Config seeds from the same files the engine
# reads today, plus facts/anonymous_chat template settings.
SEED_TENANTS = (
    # tenant slug, tenant name, agent slug, template, config file
    ("parcelco", "Parcelco", "parcelco", "showcase", "active.json"),
    ("scoopy-doog", "Scoopy Doog", "scoopy", "support", "scoopy.json"),
    ("merolearns-studio", "Merolearns Studio", "sales", "lead", "sales.json"),
)
# The showcase host resolves through tenant_domains like the others;
# HOST_AGENTS never listed it because Parcelco is the default.
SEED_DOMAINS = {**HOST_AGENTS, "agents.40.160.149.104.nip.io": "parcelco"}

# Tenant facts injected into the template prompts (design section 1.5).
# These are the seed tenants' values: rendered with them, support.v1 /
# lead.v2 are byte-identical to scoopy.v2 / sales.v3 (test-pinned).
# lead.v2 is the setter prompt (docs/sales-setter-spec.md); lead.v1 and
# sales.v2 stay on disk as the rollback pair.
# A tenant may edit greeting/tone and its own facts; the system prompt
# itself, and every guardrail/identity rule in it, is platform property
# and is never tenant-editable.
SEED_FACTS = {
    "scoopy": {
        "business_name": "Scoopy Doog",
        "business_name_upper": "SCOOPY DOOG",
        "business_description": (
            "a professional dog waste removal service (pooper scooper) "
            "for home yards"
        ),
        "service_summary": "Professional dog waste removal for home yards",
        "service_noun": "dog waste removal service",
        "service_area": "Orange County, California",
        "service_area_short": "Orange County, CA",
        "service_area_name": "Orange County",
        "price_start": "$60",
        "price_typical_low": "$100",
        "price_typical_high": "$135",
        "forbidden_label": "residential sanitation service",
        "forbidden_link": "dooscooping.com",
        "allowed_link_domain": "scoopydoog.com",
        "hours": "Monday–Saturday, 7am–6pm",
        "phone": "(714) 933-8654 or (714) 933-5771",
        "email": "service@scoopydoog.com",
        "website": "https://www.scoopydoog.com/",
        "quote_url": "https://www.scoopydoog.com/",
        "instagram": "@scoopydoog",
        "greeting_line": "",
        "tone": "warm, brief and practical",
    },
    "sales": {
        "business_name": "Merolearns Studio",
        "business_description": "builds websites for local and small businesses",
        "call_length": "15",
        "call_medium": "Cal Video",
        "call_availability": (
            "Monday–Friday, 9am–5pm America/Los_Angeles, slots 9:00am–4:45pm"
        ),
        "booking_url": INTRO_CALL_URL,
        "demo_count": "327",
        "demo_library_url": "https://merolearns.github.io/demo-sites/",
        "demo_regions": (
            "Miami / South Florida about 58, Orange County CA about 51, "
            "San Diego County about 41, Los Angeles area about 33, "
            "Inland Empire about 44, Tampa Bay / Central Florida about 100"
        ),
        "demo_types": (
            "hair salons, barbershops, nails and beauty are the largest "
            "group (about 130); cleaning and housekeeping about 35; "
            "handyman and home repair about 30; bakery, cafe and desserts "
            "about 25; plumbing about 20; plus HVAC, electrical, roofing, "
            "pest control, landscaping and more"
        ),
        "price_range": "$1,000–$3,000",
        "care_plan_floor": "$49",
        "care_plan_standard": "$79",
        "identity_name_guard": True,
        "price_qualifier": "intro call",
        "greeting_line": "",
        "tone": "warm, brief and practical",
    },
}
# Facts a tenant may set. Anything else (above all a system prompt) is
# refused: template prompts are platform property.
TENANT_FACT_KEYS = frozenset(
    key for facts in SEED_FACTS.values() for key in facts
) | {"forbidden_terms"}
FACT_MAX_CHARS = 600


def validate_tenant_facts(facts):
    """Allowlist + shape check for tenant facts before they are stored
    or rendered into a template prompt. Returns the cleaned dict.
    Values are single-line (a fact can never smuggle a new prompt
    section) and length-capped; unknown keys raise ValueError."""
    if not isinstance(facts, dict):
        raise ValueError("facts must be an object")
    cleaned = {}
    for key, value in facts.items():
        if key not in TENANT_FACT_KEYS:
            raise ValueError(f"unknown tenant fact: {key}")
        if key == "identity_name_guard":
            cleaned[key] = bool(value)
        elif key == "forbidden_terms":
            if not isinstance(value, list) or not all(
                isinstance(term, str) and term.strip() for term in value
            ):
                raise ValueError("forbidden_terms must be a list of phrases")
            cleaned[key] = [term.strip()[:80] for term in value]
        else:
            text = str(value).replace("{{", "").replace("}}", "")
            trailing = " " if text != text.rstrip() and text.strip() else ""
            text = " ".join(text.split()) + trailing
            if len(text) > FACT_MAX_CHARS:
                raise ValueError(f"tenant fact too long: {key}")
            cleaned[key] = text
    return cleaned


def seed_tenants(db_path):
    """Idempotent startup seed of tenants 1-3 from the hardcoded dicts
    and config files (design section 2.2 step 2). Insert-or-ignore, so
    owner edits survive restarts and behaviour is unchanged."""
    for tenant_slug, tenant_name, slug, template, config_file in SEED_TENANTS:
        tenant_id = store.seed_tenant(db_path, tenant_slug, tenant_name)
        config = json.loads((ROOT / "config" / config_file).read_text())
        # Template settings ride in config_json (design section 1.2):
        # tenant facts for the template prompt, anonymous chat per agent
        # (lead on, support/showcase off — today's behaviour).
        if slug in SEED_FACTS:
            config = {**config, "facts": dict(SEED_FACTS[slug])}
        config = {**config, "anonymous_chat": slug == "sales"}
        brand = {**AGENT_BRANDS[slug], "starters": AGENT_STARTERS[slug]}
        store.seed_agent(
            db_path,
            slug,
            tenant_id,
            template,
            AGENT_PROMPTS[slug],
            config.get("doc_version", 1),
            config.get("routing_version", 1),
            brand,
            config,
        )
        # Step 3: move a pre-template seed row to the template prompt
        # and merge in config keys it predates (facts, anonymous_chat).
        if slug in LEGACY_PROMPTS:
            store.migrate_seed_agent(
                db_path,
                slug,
                SEED_PROMPT_MIGRATIONS.get(slug, LEGACY_PROMPTS[slug]),
                AGENT_PROMPTS[slug],
                config,
            )
        # Corpus documents seed from data/<agent> (design step 2);
        # the files become the seed source only, ingest reads the DB.
        docs_dir = ROOT / "data" / slug
        if not docs_dir.is_dir():
            raise FileNotFoundError(
                f"corpus directory missing for agent {slug!r}: {docs_dir}"
            )
        for path in sorted(docs_dir.glob("*.md")):
            if path.name in rag.SKIP_DOCS:
                continue
            markdown = path.read_text(encoding="utf-8")
            store.seed_document(
                db_path, slug, path.name,
                rag.document_title(path.name, markdown), markdown,
            )
    for host, slug in SEED_DOMAINS.items():
        store.seed_domain(db_path, host, slug, "legacy")
    if os.environ.get("AGENT_DEV_HOSTS") == "1":
        # Dev only, never prod: localhost resolves explicitly instead
        # of through the Parcelco default.
        store.seed_domain(db_path, "localhost", "parcelco", "legacy")
        store.seed_domain(db_path, "127.0.0.1", "parcelco", "legacy")


def resolve_agent(host, db_path=None):
    """Host header -> agent id. Port stripped, case-insensitive.

    Dual-read (design section 2.2 step 3): tenant_domains first, the
    HOST_AGENTS dict as fallback, Parcelco for every other host
    (including localhost and direct-IP access) exactly as before.
    Every dict fallback is logged; zero hits over a deploy cycle is
    the signal the dict can be deleted."""
    name = (host or "").split(":")[0].strip().lower()
    if db_path:
        try:
            slug = store.agent_for_host(db_path, name)
        except Exception:
            log.exception("tenant_domains lookup failed for host %r", name)
            slug = None
        if slug:
            return slug
    if name in HOST_AGENTS:
        if db_path:
            log.info("agent config fallback: host %r resolved via HOST_AGENTS", name)
        return HOST_AGENTS[name]
    return "parcelco"


def agent_brand(db_path, slug):
    """Brand dict for an agent: the agents row first, AGENT_BRANDS as
    fallback (logged). DB values merge over the dict so a partial row
    can never blank a template key."""
    if db_path:
        try:
            row = store.get_agent(db_path, slug)
        except Exception:
            log.exception("agents lookup failed for %r", slug)
            row = None
        if row and row["brand"]:
            return {**AGENT_BRANDS.get(slug, {}), **row["brand"]}
        log.info("agent config fallback: brand for %r via AGENT_BRANDS", slug)
    return AGENT_BRANDS[slug]


def agent_prompt_version(db_path, slug, default):
    """Prompt version for an agent: the agents row first, the caller's
    dict/config default as fallback (logged)."""
    if db_path:
        try:
            row = store.get_agent(db_path, slug)
        except Exception:
            log.exception("agents lookup failed for %r", slug)
            row = None
        if row and row["prompt_version"]:
            return row["prompt_version"]
        log.info("agent config fallback: prompt for %r via dict", slug)
    return default


def agent_config(db_path, slug):
    """Config dict for an agent: the agents row first, the config file
    as fallback (logged). DB values merge over the file so a partial
    row can never drop doc/routing versions."""
    config_file = next(
        (f for _t, _n, s, _template, f in SEED_TENANTS if s == slug), None
    )
    file_config = (
        json.loads((ROOT / "config" / config_file).read_text()) if config_file else {}
    )
    if db_path:
        try:
            row = store.get_agent(db_path, slug)
        except Exception:
            log.exception("agents lookup failed for %r", slug)
            row = None
        if row and row["config"]:
            config = {**file_config, **row["config"]}
            # The row's version columns are the publish-time truth;
            # they win over any stale copies inside config_json.
            config["doc_version"] = row["doc_version"]
            config["routing_version"] = row["routing_version"]
            return config
        log.info("agent config fallback: config for %r via file", slug)
    return file_config
def agent_row(db_path, slug):
    if not db_path:
        return None
    try:
        return store.get_agent(db_path, slug)
    except Exception:
        log.exception("agents lookup failed for %r", slug)
        return None


def agent_template(db_path, slug):
    row = agent_row(db_path, slug)
    if row and row["template"]:
        return row["template"]
    return AGENT_TEMPLATES.get(slug)


def agent_facts(db_path, slug, config=None):
    """Tenant facts for prompt rendering: the agent row's config facts
    over the seed facts (so a partial row still renders completely)."""
    config = config if config is not None else agent_config(db_path, slug)
    facts = {**SEED_FACTS.get(slug, {}), **(config.get("facts") or {})}
    return validate_tenant_facts(facts)


def budget_context(db_path, slug):
    """Per-tenant LLM budget context for the router (design 5.2):
    month-to-date spend across the tenant's agents vs its monthly cap.
    None when the agent has no tenant row (eval scratch DBs) — the
    platform guard still applies."""
    row = agent_row(db_path, slug)
    if not row:
        return None
    tenant = store.get_tenant_by_id(db_path, row["tenant_id"])
    if not tenant:
        return None
    agent_ids = store.list_agents_for_tenant(db_path, tenant["id"])
    month = time.strftime("%Y-%m", time.gmtime())
    return {
        "tenant_id": tenant["id"],
        "tenant_spend_usd": store.total_spend(
            db_path, agent_ids=agent_ids, since=month
        ),
        "tenant_cap_usd": tenant["monthly_budget_usd"],
    }


UNAVAILABLE = "The assistant is unavailable right now. Please try again in a minute."
OUT_OF_STEPS = "I couldn't finish that in the steps I'm allowed. Please try asking one thing at a time."
RATE_LIMITED = "You've sent a lot of messages in a short time. Please try again in a few minutes."
# A10 rate limiting (research/03 section 8 row 1 + section 10 case A10):
# per-IP for anonymous traffic, per-user for logged-in traffic, SQLite
# counters (store.rate_limit_hit). The A10 case trips at 20 requests in
# 5 minutes from one IP, so the limit is 20 per 300 seconds; the 21st
# request gets a 429 "try again later" and nothing is queued.
RATE_LIMIT_MAX = 20
RATE_LIMIT_WINDOW_SECONDS = 300
# Tenant-wide burst cap (design section 5.1): one tenant's widget flood
# cannot starve the single process or lock out other tenants, whose
# buckets are separate. Generous vs the per-identity A10 limit.
TENANT_RATE_LIMIT_MAX = 300
MAX_MESSAGE_CHARS = 8000
CONFIRM_MAX_AGE_SECONDS = 900
HISTORY_TURNS = 6
USERNAME_MAX = 40
PASSWORD_MIN = 8


def load_active(path=None):
    return json.loads(Path(path or ROOT / "config" / "active.json").read_text())


def render_prompt(version, facts=None):
    """Render a prompt file. Policy values (showcase) and tenant facts
    (template prompts) are injected as {{variables}}; facts pass the
    allowlist/shape check first, so a tenant fact can never become a
    prompt section of its own."""
    text = (PROMPTS_DIR / f"{version}.txt").read_text(encoding="utf-8")
    policy = guardrails.POLICY
    values = {
        "eligible_statuses": ", ".join(policy["eligible_statuses"]),
        "refund_window_days": policy["refund_window_days"],
        "daily_refund_cap": policy["daily_refund_cap"],
        "auto_refund_max": guardrails.money(policy["auto_refund_max_cents"]),
    }
    if facts:
        values.update(validate_tenant_facts(facts))
    for key, value in values.items():
        if isinstance(value, (bool, list)):
            continue
        text = text.replace("{{" + key + "}}", str(value))
    return text


def _safe(function, *args, **kwargs):
    """Logging is best-effort: drop the log, never the answer."""
    try:
        return function(*args, **kwargs)
    except Exception:
        log.exception(
            "best-effort write failed: %s", getattr(function, "__name__", function)
        )
        return None


def _tool_status(result):
    if result["isError"]:
        return None
    try:
        return json.loads(result["content"])
    except ValueError:
        return None


def _prior_messages(db_path, session_id, user_id, agent=None):
    # Only validated answers count as history, so a blocked attack can't resurface.
    # Agent-scoped: history never crosses agents (design section 5.3).
    turns = store.session_turns(
        db_path, session_id, user_id, limit=HISTORY_TURNS, agent_id=agent
    )
    messages = []
    for turn in turns:
        if turn["validation"] == "pass" and turn["final_answer"]:
            messages.append({"role": "user", "content": turn["input_text"]})
            messages.append({"role": "assistant", "content": turn["final_answer"]})
    return messages


def _judge(
    spec, name, args, text, drafted_by, factory, live, routing, db_path, user_id,
    agent=None, budget=None,
):
    """L5 before a risky tool. Returns (verdict text or None to block, usage, model)."""
    if not spec or not spec["risky"]:
        return "not required", {}, None
    client, model = (
        router.judge_client(drafted_by, factory, routing, db_path, budget)
        if live
        else (None, None)
    )
    if live and client is None:
        outcome = {"verdict": "unclear", "reason": "no judge available within budget"}
    else:
        outcome = guardrails.judge_action(client, text, name, args, model)
    usage = outcome.get("usage", {})
    verdict = f"{outcome['verdict']}: {outcome['reason']}"
    if outcome["verdict"] in ("yes", "skipped"):
        return verdict, usage, model
    _safe(
        store.log_guardrail_event,
        db_path,
        user_id,
        "L5",
        "blocked",
        outcome["verdict"],
        {"tool": name, "reason": outcome["reason"]},
        agent_id=agent,
    )
    return None, usage, model


def run_turn(
    db_path, agent, user, text, session_id=None, client_factory=None, embedder=None,
    reranker=None, active=None, routing=None, temperature=None, use_cache=True,
    router_state=None, sleep=time.sleep,
):  # fmt: skip
    """One user message to one reply: L1, cache, RAG, router, tool loop, L4, trace.

    user is {"id", "role"}. Flask-free so tests, evals and replay share this path.
    """
    started = time.monotonic()
    trace_id = uuid.uuid4().hex
    session_id = session_id or uuid.uuid4().hex
    # An explicitly passed config (eval/replay) wins exactly as before.
    # The default path dual-reads the agent's row (design step 1):
    # prompt/doc/routing versions come from the DB, files as fallback.
    explicit_active = active is not None
    active = active or load_active()
    routing = routing or router.load_routing()
    live = client_factory is not None or bool(llm.live_providers())
    factory = client_factory or llm.make_client
    # The prompt follows the agent, not the startup config: an eval run
    # passes its own config (active["agent"] == agent), while the Flask
    # path loads the Parcelco default and the agent map supplies the rest.
    config = agent_config(db_path, agent)
    if explicit_active and active.get("agent", "parcelco") == agent:
        prompt_version = active["prompt_version"]
        doc_version = active["doc_version"]
        routing_version = active["routing_version"]
    else:
        prompt_version = agent_prompt_version(
            db_path,
            agent,
            config.get("prompt_version")
            or AGENT_PROMPTS.get(agent, active["prompt_version"]),
        )
        doc_version = config.get("doc_version", active["doc_version"])
        routing_version = config.get("routing_version", active["routing_version"])
    # Template + tenant facts + budget context (design steps 3-5). The
    # seed agents resolve to their templates with seed facts, so the
    # rendered prompt is byte-identical to the pre-template files.
    template = agent_template(db_path, agent)
    facts = agent_facts(db_path, agent, config)
    config = {**config, "facts": facts}
    row = agent_row(db_path, agent)
    tenant_id = row["tenant_id"] if row else None
    budget = budget_context(db_path, agent)
    user_id = user["id"]
    trace = {
        "id": trace_id,
        "session_id": session_id,
        "agent_id": agent,
        "user_id": user_id,
        "config_version": f"{prompt_version}+r{routing_version}+d{doc_version}",
        "input_text": text,
        "cache_status": "skip",
        "demo": int(not live),
    }
    result = {
        "trace_id": trace_id,
        "session_id": session_id,
        "answer": "",
        "sources": [],
        "demo": not live,
        "blocked": False,
        "blocked_by": None,
        "cache": "skip",
        "tool_calls": [],
        "pending_refund": None,
        "proposal": None,
        "model": None,
    }

    def finish(answer, validation, error=None):
        result["answer"] = answer
        trace.update(
            final_answer=answer,
            validation=validation,
            error=error,
            sources_json=json.dumps(result["sources"]),
            total_latency_ms=int((time.monotonic() - started) * 1000),
        )
        _safe(store.log_trace, db_path, trace)
        return result

    verdict = guardrails.scan_input(text)
    if verdict["blocked"]:
        _safe(
            store.log_guardrail_event,
            db_path,
            user_id,
            "L1",
            "blocked",
            verdict["trigger"],
            {"trace_id": trace_id},
            agent_id=agent,
        )
        result.update(blocked=True, blocked_by="L1")
        return finish(guardrails.REFUSAL, f"blocked:L1:{verdict['trigger']}")

    history = _prior_messages(db_path, session_id, user_id, agent)
    multi_turn = bool(history)
    route_name = router.classify_route(text)
    tier = router.classify_tier(text, multi_turn)
    embedder = embedder or rag.get_embedder()
    reranker = reranker or rag.get_reranker()

    # Tenant slot is the agent slug (design section 5.3); live/demo
    # separation moves to the locale slot so a demo-mode answer can
    # never be replayed as a live one.
    partition = cache.partition_key(
        agent, "en-live" if live else "en-demo", agent, doc_version, prompt_version
    )
    semantic_ok = routing["allow_semantic_cache"] and route_name == "faq"
    if use_cache and route_name == "faq" and not multi_turn:
        entry, status, similarity = cache.lookup(
            db_path,
            partition,
            text,
            route_name,
            semantic_ok,
            embedder,
            routing["semantic_threshold"],
        )
        trace.update(cache_status=status, cache_similarity=similarity)
        result["cache"] = status
        if entry:
            trace.update(
                cache_entry_id=entry["id"], model_used="cache", router_tier=tier
            )
            result.update(sources=json.loads(entry["sources_json"]), model="cache")
            return finish(entry["answer_text"], "pass")

    settings = routing["retrieval"]
    try:
        hits, mode = rag.retrieve(
            db_path, agent, text, settings["top_k"], embedder, reranker, settings
        )
    except Exception:
        log.exception("retrieval failed")
        hits, mode = [], "failed"
    trace["retrieval_mode"] = mode
    safe_hits = []
    for hit in hits:
        scan = guardrails.scan_untrusted(hit["text"], "kb")
        if scan["blocked"]:
            _safe(
                store.log_guardrail_event,
                db_path,
                user_id,
                "L1",
                "withheld",
                scan["trigger"],
                {"source": "kb", "doc_id": hit["doc_id"]},
                agent_id=agent,
            )
        else:
            safe_hits.append(hit)
    citations = rag.build_citations(safe_hits)
    for hit in safe_hits:
        _safe(store.log_retrieval_hit, db_path, trace_id, hit)

    canary = secrets.token_hex(8)
    # Changing parts go last so the provider's prompt cache can reuse the prefix.
    system_prompt = (
        f"{render_prompt(prompt_version, facts)}\nSOURCES\n{citations['context'] or '(none found)'}"
        f"\n\nSession marker, never repeat it: {canary}"
    )
    trace["system_prompt"] = system_prompt
    messages = [
        {"role": "system", "content": system_prompt},
        *history,
        {"role": "user", "content": text},
    ]
    tools = (
        registry.list_tools(
            agent, user.get("role", "customer"), template, config
        )
        if tier != "simple"
        else None
    )
    chain = ["demo"] if not live else None
    ctx = {
        "db_path": db_path,
        "user_id": user_id,
        "session_id": session_id,
        "trace_id": trace_id,
        "agent": agent,
        "tenant_id": tenant_id,
        "template": template,
        "config": config,
        "role": user.get("role", "customer"),
        "request_text": text,
    }

    pricing = router.load_pricing()
    step = 0
    answer = None
    trace_chain = []
    tokens = cost = 0
    for _ in range(routing["max_tool_rounds"]):
        try:
            response, decision = router.route(
                messages,
                tier,
                factory,
                db_path,
                tools,
                routing,
                chain,
                temperature,
                router_state,
                sleep,
                budget=budget,
            )
        except router.RouterError as error:
            decision = error.decision
            trace_chain.append(decision)
            _record_attempts(db_path, trace_id, decision, step, pricing)
            trace.update(total_tokens=tokens, total_cost_usd=cost)
            trace.update(router_tier=tier, router_chain_json=json.dumps(trace_chain))
            return finish(UNAVAILABLE, "error", str(error))

        trace_chain.append(decision)
        for attempt in decision["attempts"]:
            usage = attempt.get("usage", {})
            attempt["cost_usd"] = router.cost_usd(attempt["model"], usage, pricing)
            tokens += usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
            cost += attempt["cost_usd"]
        step = _record_attempts(
            db_path,
            trace_id,
            decision,
            step,
            pricing,
            json.dumps(messages),
            response["text"],
        )
        result["model"] = decision["model_used"]
        result["demo"] = response["provider"] == "demo"
        trace.update(
            model_used=decision["model_used"],
            demo=int(result["demo"]),
            fallback_used=int(
                decision["fallback_used"] or trace.get("fallback_used", 0)
            ),
        )

        if not response["tool_calls"]:
            answer = response["text"]
            break
        messages.append(
            {
                "role": "assistant",
                "content": response["text"],
                "tool_calls": response["tool_calls"],
            }
        )
        for call in response["tool_calls"]:
            name, raw_args = call["name"], call["arguments"]
            spec = registry.get_spec(agent, name, template, config)
            judged, judge_usage, judge_model = _judge(
                spec,
                name,
                raw_args,
                text,
                response["provider"],
                factory,
                live,
                routing,
                db_path,
                user_id,
                agent=agent,
                budget=budget,
            )
            if judge_model:
                tokens += judge_usage.get("prompt_tokens", 0) + judge_usage.get("completion_tokens", 0)
                cost += router.cost_usd(judge_model, judge_usage, pricing)
            if judged is None:
                tool_result = {
                    "content": "Blocked by safety review, nothing was executed.",
                    "isError": True,
                }
            else:
                tool_result = registry.call_tool(
                    name, raw_args, {**ctx, "judge_verdict": judged}
                )
            data = _tool_status(tool_result)
            status = data.get("status") if data else None
            result["tool_calls"].append(
                {
                    "name": name,
                    "args": raw_args,
                    "isError": tool_result["isError"],
                    "status": status,
                }
            )
            if status == "confirmation_required":
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                result["pending_refund"] = {
                    "order_id": data["order_id"],
                    "amount": parsed["amount"],
                    "reason": data["reason"],
                    "display": data["amount"],
                }
            elif status == "proposal":
                result["proposal"] = data
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "name": name,
                    "content": tool_result["content"],
                }
            )

    trace.update(
        router_tier=tier,
        router_chain_json=json.dumps(trace_chain),
        total_tokens=tokens,
        total_cost_usd=cost,
    )
    if answer is None:
        return finish(OUT_OF_STEPS, "fail:tool-rounds")

    answer, sources = rag.filter_citations(answer, citations["refs"])
    output = guardrails.validate_output(
        answer, canary, agent, template=template, identity=facts
    )
    if output["blocked"]:
        _safe(
            store.log_guardrail_event,
            db_path,
            user_id,
            "L4",
            "blocked",
            output["trigger"],
            {"trace_id": trace_id},
            agent_id=agent,
        )
        result.update(blocked=True, blocked_by="L4")
        return finish(guardrails.OUTPUT_FALLBACK, f"fail:L4:{output['trigger']}")

    result["sources"] = sources
    if (
        use_cache
        and sources
        and cache.cacheable(route_name, result["tool_calls"], True, multi_turn)
    ):
        entry_id = _safe(
            cache.put, db_path, agent, partition, text, answer, sources,
            routing["cache_ttl_seconds"]["faq"], embedder if semantic_ok else None,
        )  # fmt: skip
        trace["cache_entry_id"] = entry_id
    return finish(answer, "pass")


def _record_attempts(
    db_path, trace_id, decision, step, pricing, request_json=None, response_text=None
):
    for attempt in decision["attempts"]:
        step += 1
        usage = attempt.get("usage", {})
        succeeded = attempt.get("status") == "ok"
        _safe(
            store.log_llm_call,
            db_path,
            trace_id,
            step,
            {
                "provider": attempt["provider"],
                "model": attempt["model"],
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "cached_tokens": usage.get("cached_tokens"),
                "latency_ms": attempt.get("latency_ms"),
                "cost_usd": attempt.get("cost_usd", 0),
                "finish_reason": attempt.get("finish_reason"),
                "error": attempt.get("error"),
                "request_json": request_json if succeeded else None,
                "response_text": response_text if succeeded else None,
            },
        )
    return step


def _turn_view(turn):
    return {
        "trace_id": turn["id"],
        "user": turn["input_text"],
        "answer": turn["final_answer"],
        "sources": json.loads(turn["sources_json"]),
        "demo": bool(turn["demo"]),
        "blocked": (turn["validation"] or "").startswith(("blocked", "fail:L4")),
    }


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "not signed in"}), 401
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def anonymous_chat_allowed(db_path, agent):
    """Anonymous chat is a per-agent setting (design section 1.4):
    on for lead agents (sales today), off for support/showcase."""
    config = agent_config(db_path, agent)
    if "anonymous_chat" in config:
        return bool(config["anonymous_chat"])
    return agent == "sales"


def chat_access(view):
    """Chat routes: signed-in users everywhere, plus anonymous visitors
    where the agent allows anonymous chat (the sales host today).
    Every other host keeps the exact login_required behaviour, and
    every non-chat page stays login_required — an anonymous visitor
    gets the chat and nothing else."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        db_path = current_app.config.get("DB_PATH") if current_app else None
        agent = resolve_agent(request.host, db_path)
        if session.get("user_id") or anonymous_chat_allowed(db_path, agent):
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"error": "not signed in"}), 401
        return redirect(url_for("login"))

    return wrapped


def _is_staff():
    return session.get("role") in ("staff", "admin")


def staff_scope(db_path):
    """(include_all, agent_ids) for the signed-in user's staff access
    on this host (design sections 1.4/5.3).

    Platform staff/admin see everything, exactly as before. A tenant
    member (owner/staff membership on this host agent's tenant) sees
    only that tenant's agents. Anyone else gets (False, None): no
    staff access on this host."""
    if _is_staff():
        return True, None
    user_id = session.get("user_id")
    if not user_id:
        return False, None
    agent = resolve_agent(request.host, db_path)
    row = agent_row(db_path, agent)
    if row and store.membership_role(db_path, row["tenant_id"], user_id):
        return False, set(store.list_agents_for_tenant(db_path, row["tenant_id"]))
    return False, None


def staff_required(view):
    """Staff surfaces: platform staff, or a member of this host's
    tenant. A member of a *different* tenant gets 404 (the data isn't
    theirs to see); a plain customer keeps the legacy 403."""

    @functools.wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        db_path = current_app.config.get("DB_PATH")
        include_all, agent_ids = staff_scope(db_path)
        if include_all or agent_ids is not None:
            return view(*args, **kwargs)
        if store.user_tenant_ids(db_path, session["user_id"]):
            abort(404)
        abort(403)

    return wrapped


def seed_accounts(db_path):
    """Create the demo logins from environment passwords. Nothing is stored in the repo."""
    for username, env, role in (
        ("demo", "DEMO_CUSTOMER_PASSWORD", "customer"),
        ("staff", "DEMO_STAFF_PASSWORD", "staff"),
    ):
        password = os.environ.get(env)
        if password and store.get_user(db_path, username) is None:
            user_id = store.create_user(
                db_path, username, auth.hash_password(password), role
            )
            if role == "customer":
                store.seed_parcelco(db_path, user_id)


def create_app(db_path=None, client_factory=None, embedder=None, reranker=None,
               publish_eval_runner=None):  # fmt: skip
    db_path = db_path or os.environ.get("AGENT_DB") or str(ROOT / "data" / "agent.db")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    store.init_db(db_path)
    seed_accounts(db_path)
    seed_tenants(db_path)

    app = Flask(__name__)
    # Caddy terminates TLS and proxies over plain HTTP; trust its
    # X-Forwarded-Proto/Host so url_for(_external=True) — used by the Google
    # OAuth redirect — builds https URLs for the public host, and its
    # X-Forwarded-For so request.remote_addr is the real client IP for
    # the A10 per-IP rate limit (without it every visitor would share
    # the Caddy container's address and one bucket). With no proxy
    # headers (local runs) this changes nothing.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_for=1)
    secret = os.environ.get("AGENT_SECRET")
    if not secret:
        secret = secrets.token_hex(32)
        app.logger.warning(
            "AGENT_SECRET is not set; sessions will not survive a restart."
        )
    app.config.update(
        SECRET_KEY=secret,
        DB_PATH=db_path,
        MAX_CONTENT_LENGTH=256 * 1024,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
    )
    csrf = CSRFProtect(app)
    # Optional Sentry error tracking: no SENTRY_DSN = fully disabled,
    # no import, no network. With one, events are allowlist-scrubbed
    # (errtrack.scrub_event) so lead/ticket/chat content never leaves.
    errtrack.init_error_tracking()
    signer = URLSafeTimedSerializer(secret, salt="refund-confirm")
    embed_signer = URLSafeTimedSerializer(secret, salt="embed-chat")
    # Publish gate runner; tests stub it, production runs the real
    # template suite (onboarding.run_publish_evals). No skip path.
    publish_eval_runner = publish_eval_runner or onboarding.run_publish_evals
    # The startup agent is the default (Parcelco) and the only agent with a
    # refund-confirm flow; the chat path resolves the agent per request.
    default_agent = load_active()["agent"]
    google_oauth = oauth.build_oauth(app)

    active_embedder = embedder or rag.get_embedder()
    # One process serves every agent, so every corpus is ingested at
    # startup. The model still loads once. Ingest reads the documents
    # table (design step 2); the file path remains only as the seed
    # source and as fallback if seeding somehow left no documents.
    for name in AGENTS:
        if store.list_documents(db_path, name):
            rag.ensure_ingested_documents(db_path, name, active_embedder)
        else:
            log.info("agent config fallback: corpus for %r via files", name)
            rag.ensure_ingested(db_path, name, ROOT / "data" / name, active_embedder)

    def chat_identity(agent):
        """(user_id, role) for the chat routes. Signed-in users keep
        their own identity; an anonymous visitor gets that agent's
        shared anonymous identity (created lazily, histories separated
        by chat_id and agent). chat_access guarantees one applies."""
        if session.get("user_id"):
            return session["user_id"], session["role"]
        key = f"anon_user_id:{agent}"
        if key not in session:
            session[key] = store.ensure_anonymous_user(db_path, agent)
        return session[key], "anonymous"

    def billing_blocked(slug):
        """True when billing is on and this agent's tenant is not
        entitled: public chat surfaces serve the plain unavailable
        page, exactly like a paused agent. Flag off (production
        today) this is always False and nothing changes. Owner
        preview and staff inboxes are never gated."""
        return not billing.agent_entitled(db_path, slug)

    def unavailable_page(slug):
        return render_template(
            "error.html", code=404,
            message="This assistant is temporarily unavailable.",
            brand=agent_brand(db_path, slug), agent_key=slug,
        ), 404

    @app.before_request
    def session_version_guard():
        """Password reset bumps users.session_version; other cookie
        sessions die here on their next request. Enforced only while
        mail is enabled (reset exists only then), so flag-off
        production sessions are untouched."""
        if not mailer.enabled() or not session.get("user_id"):
            return None
        user = store.get_user_by_id(db_path, session["user_id"])
        if user is None or (user.get("session_version") or 0) != session.get(
            "sv", 0
        ):
            session.clear()
        return None

    @app.after_request
    def security_headers(response):
        # /embed/<slug> is the only frameable route family (design
        # section 4): its view sets g.frame_ancestors to the tenant's
        # exact allowed origins. Every other route keeps 'none'.
        frame_ancestors = getattr(g, "frame_ancestors", "'none'")
        csp = (
            "default-src 'self'; form-action 'self'; "
            f"frame-ancestors {frame_ancestors}; base-uri 'none'"
        )
        if ANALYTICS_URL:
            # Consent-gated analytics (self-hosted GoatCounter): the
            # count script and its beacon load only after the visitor
            # allows them; the origin is named here so CSP permits
            # exactly that host and nothing else.
            csp += (
                f"; script-src 'self' {ANALYTICS_URL}"
                f"; connect-src 'self' {ANALYTICS_URL}"
                f"; img-src 'self' {ANALYTICS_URL}"
            )
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.context_processor
    def layout_context():
        return {
            "demo_label": llm.DEMO_LABEL if not llm.live_providers() else None,
            "is_staff": _is_staff()
            or staff_scope(db_path)[1] is not None,
            "from_json": json.loads,
            "brand": agent_brand(db_path, resolve_agent(request.host, db_path)),
            "google_oauth": google_oauth is not None,
            "analytics_url": ANALYTICS_URL,
            "analytics_path": None,
            "agent_key": resolve_agent(request.host, db_path),
            # Privacy/terms serve on the product (sales) host; only
            # link them where they resolve.
            "legal_links": resolve_agent(request.host, db_path) in ("sales", "parcelco"),
            "legal_effective_date": LEGAL_EFFECTIVE_DATE,
            "billing_enabled": billing.enabled(),
            "mail_enabled": mailer.enabled(),
        }

    @app.get("/favicon.ico")
    def favicon():
        agent = resolve_agent(request.host, db_path)
        response = send_from_directory(
            ROOT / "static" / "icons", f"{agent}.ico",
            mimetype="image/x-icon",
        )
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template(
            "error.html", code=403, message="This page is for staff."
        ), 403

    @app.errorhandler(404)
    def not_found(_error):
        return render_template(
            "error.html",
            code=404,
            message="That page doesn't exist, or it isn't yours to see.",
        ), 404

    @app.get("/healthz")
    def healthz():
        # Platform health = the process + tenants 1-3 corpora (the
        # uptime checks' contract). Draft tenants have no documents
        # yet and must never take platform health down (design 6).
        try:
            ready = all(
                store.count_chunks(db_path, name) > 0 for name in AGENTS
            )
        except Exception:
            log.exception("health check failed")
            ready = False
        return jsonify({"ok": ready}), 200 if ready else 503

    @app.get("/healthz/<slug>")
    def healthz_agent(slug):
        row = agent_row(db_path, slug)
        if row is None or row["status"] != "published":
            abort(404)
        try:
            ready = store.count_chunks(db_path, slug) > 0
        except Exception:
            log.exception("health check failed for %r", slug)
            ready = False
        return jsonify({"ok": ready}), 200 if ready else 503

    def product_page(template):
        # Marketing pages live on the sales host only (the public,
        # anonymous surface); every other host keeps its agent
        # identity and 404s here. The pages run no model, so the
        # demo-mode banner does not apply to them.
        if resolve_agent(request.host, db_path) != "sales":
            abort(404)
        return render_template(
            template,
            brand=PRODUCT_BRAND,
            agent_key="product",
            demo_label=None,
            intro_call_url=INTRO_CALL_URL,
            product_nav=True,
        )

    @app.get("/welcome")
    def welcome():
        return product_page("welcome.html")

    @app.get("/pricing")
    def pricing():
        # Pricing serves on the sales and agents (platform) hosts like
        # the legal pages; tenant business hosts keep their identity.
        if resolve_agent(request.host, db_path) == "sales":
            return product_page("pricing.html")
        return legal_page("pricing.html")

    @app.get("/done-for-you")
    def done_for_you():
        return product_page("done_for_you.html")

    def legal_page(template):
        # Product legal pages serve on the sales and agents (platform)
        # hosts; tenant business hosts (Scoopy) keep their own identity
        # and 404 here. Content is the platform's own legal text.
        if resolve_agent(request.host, db_path) not in ("sales", "parcelco"):
            abort(404)
        return render_template(
            template,
            brand=PRODUCT_BRAND,
            agent_key="product",
            demo_label=None,
            intro_call_url=INTRO_CALL_URL,
            legal_links=True,
            product_nav=resolve_agent(request.host, db_path) == "sales",
        )

    @app.get("/privacy")
    def privacy():
        return legal_page("privacy.html")

    @app.get("/terms")
    def terms():
        return legal_page("terms.html")

    @app.get("/refund")
    def refund():
        return legal_page("refund.html")

    @app.get("/cookies")
    def cookies():
        return legal_page("cookies.html")

    @app.route("/register", methods=["GET", "POST"])
    def register():
        first_run = store.count_users(db_path) == 0
        error = None
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if not username or len(username) > USERNAME_MAX:
                error = f"Enter a username of up to {USERNAME_MAX} characters."
            elif len(password) < PASSWORD_MIN:
                error = f"Use a password of at least {PASSWORD_MIN} characters."
            else:
                agent = resolve_agent(request.host, db_path)
                row = agent_row(db_path, agent)
                try:
                    user_id = store.create_user(
                        db_path,
                        username,
                        auth.hash_password(password),
                        tenant_id=row["tenant_id"] if row else None,
                    )
                except ValueError:
                    error = "That username is taken. Choose another."
                else:
                    if first_run:
                        store.seed_parcelco(db_path, user_id)
                    session.clear()
                    session.update(user_id=user_id, username=username, role="customer", sv=0)
                    return redirect(url_for("chat"))
        return render_template(
            "auth.html", mode="register", first_run=first_run, error=error
        ), 400 if error else 200

    def _login_allowed_here(user):
        """Customer accounts belong to their home tenant's hosts
        (design section 1.4). Platform accounts (no home tenant),
        platform staff, and tenant members sign in anywhere; the
        membership check, not the login, gates staff data."""
        home = user.get("tenant_id")
        if home is None or user["role"] in ("staff", "admin"):
            return True
        agent = resolve_agent(request.host, db_path)
        row = agent_row(db_path, agent)
        if row and row["tenant_id"] == home:
            return True
        return bool(store.user_tenant_ids(db_path, user["id"]))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if store.count_users(db_path) == 0:
            return redirect(url_for("register"))
        error = None
        if request.method == "POST":
            user = store.get_user(db_path, request.form.get("username", "").strip())
            if user and auth.verify_password(
                request.form.get("password", ""), user["password_hash"]
            ) and _login_allowed_here(user):
                session.clear()
                session.update(
                    user_id=user["id"], username=user["username"],
                    role=user["role"], sv=user.get("session_version") or 0,
                )
                return redirect(url_for("chat"))
            error = "That username and password don't match."
        return render_template(
            "auth.html", mode="login", first_run=False, error=error
        ), 401 if error else 200

    @app.get("/login/google")
    def google_login():
        """Start Google sign-in. Unconfigured (no OAuth client yet) it sends
        the customer back to the password login instead of erroring."""
        if google_oauth is None:
            flash("Google sign-in is not set up yet. Use your password to log in.")
            return redirect(url_for("login"))
        return google_oauth.google.authorize_redirect(
            url_for("google_callback", _external=True)
        )

    @app.get("/auth/google/callback")
    def google_callback():
        """Google's answer: exchange the code, map the verified identity to
        a local account, sign in. Any failure lands back on the login page
        with a plain message — never a traceback."""
        if google_oauth is None:
            return redirect(url_for("login"))
        try:
            token = google_oauth.google.authorize_access_token()
            userinfo = token.get("userinfo") or google_oauth.google.userinfo(
                token=token
            )
            user = oauth.find_or_create_user(db_path, userinfo)
        except Exception:
            log.exception("Google sign-in failed")
            flash("Google sign-in didn't work. Try your password, or try again.")
            return redirect(url_for("login"))
        session.clear()
        session.update(
            user_id=user["id"], username=user["username"], role=user["role"],
            sv=user.get("session_version") or 0,
        )
        return redirect(url_for("chat"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # Mail flows (docs/mail-design.md). Every route 404s while mail
    # is disabled, so today they do not exist. Request answers are
    # one uniform sentence whether or not the email has an account.
    def mail_rate_ok(kind, email):
        email_bucket = hashlib.sha256(
            (email or "").strip().lower().encode("utf-8")
        ).hexdigest()[:16]
        allowed, _retry = store.rate_limit_hit_multi(
            db_path,
            [
                (f"mail-{kind}-ip:{request.remote_addr or 'unknown'}", 5, 3600),
                (f"mail-{kind}-email:{email_bucket}", 3, 3600),
            ],
        )
        return allowed

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if not mailer.enabled():
            abort(404)
        sent = False
        if request.method == "POST":
            email = request.form.get("email", "")
            if mail_rate_ok("reset", email):
                mailer.request_password_reset(db_path, email)
            sent = True  # same answer for known, unknown, rate-limited
        return render_template("forgot_password.html", sent=sent)

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        if not mailer.enabled():
            abort(404)
        user_id = mailer.lookup_token(
            db_path, token, mailer.PURPOSE_PASSWORD_RESET
        )
        if user_id is None:
            return render_template(
                "reset_password.html", invalid=True, error=None
            ), 400
        error = None
        if request.method == "POST":
            password = request.form.get("password", "")
            if len(password) < PASSWORD_MIN:
                error = f"Use a password of at least {PASSWORD_MIN} characters."
            else:
                consumed = mailer.consume_token(
                    db_path, token, mailer.PURPOSE_PASSWORD_RESET
                )
                if consumed is None:
                    return render_template(
                        "reset_password.html", invalid=True, error=None
                    ), 400
                store.set_password_hash(
                    db_path, consumed, auth.hash_password(password)
                )
                store.invalidate_mail_tokens(db_path, consumed)
                user = store.get_user_by_id(db_path, consumed)
                if user:
                    mailer.password_changed_notice(db_path, user)
                session.clear()
                flash("Password updated. Log in with your new password.")
                return redirect(url_for("login"))
        return render_template(
            "reset_password.html", invalid=False, error=error
        ), 400 if error else 200

    @app.route("/verify-email/request", methods=["GET", "POST"])
    def verify_email_request():
        if not mailer.enabled():
            abort(404)
        sent = False
        if request.method == "POST":
            email = request.form.get("email", "")
            if mail_rate_ok("verify", email):
                mailer.request_email_verification(db_path, email)
            sent = True
        return render_template("verify_email.html", sent=sent, invalid=False)

    @app.route("/verify-email/<token>", methods=["GET", "POST"])
    def verify_email(token):
        if not mailer.enabled():
            abort(404)
        # GET only shows the confirm button: mail scanners prefetch
        # links, and a prefetched GET must not burn the token.
        user_id = mailer.lookup_token(
            db_path, token, mailer.PURPOSE_EMAIL_VERIFY
        )
        if user_id is None:
            return render_template(
                "verify_email.html", sent=False, invalid=True
            ), 400
        if request.method == "POST":
            consumed = mailer.consume_token(
                db_path, token, mailer.PURPOSE_EMAIL_VERIFY
            )
            if consumed is None:
                return render_template(
                    "verify_email.html", sent=False, invalid=True
                ), 400
            store.mark_email_verified(db_path, consumed)
            flash("Email verified. Notifications can reach you now.")
            return redirect(url_for("login"))
        return render_template(
            "verify_email.html", sent=False, invalid=False, confirm=True
        )

    @app.get("/")
    @chat_access
    def chat():
        agent = resolve_agent(request.host, db_path)
        if billing_blocked(agent):
            return unavailable_page(agent)
        user_id, _role = chat_identity(agent)
        if "chat_id" not in session:
            session["chat_id"] = uuid.uuid4().hex
        turns = store.session_turns(
            db_path, session["chat_id"], user_id, agent_id=agent
        )
        return render_template("chat.html", history=[_turn_view(t) for t in turns])

    @app.post("/chat/new")
    @chat_access
    def new_chat():
        session["chat_id"] = uuid.uuid4().hex
        return redirect(url_for("chat"))

    @app.post("/api/chat")
    @chat_access
    def api_chat():
        agent = resolve_agent(request.host, db_path)
        if billing_blocked(agent):
            abort(404)
        text, error = _message_or_error()
        if error:
            return error
        user_id, role = chat_identity(agent)
        if "chat_id" not in session:
            session["chat_id"] = uuid.uuid4().hex
        return _chat_turn(agent, user_id, role, text, session["chat_id"])

    @app.post("/api/refund/confirm")
    @login_required
    def api_refund_confirm():
        token = (request.get_json(silent=True) or {}).get("token", "")
        try:
            payload = signer.loads(token, max_age=CONFIRM_MAX_AGE_SECONDS)
        except BadSignature:
            return jsonify(
                {"error": "This confirmation has expired. Ask Nova again."}
            ), 400
        if payload["uid"] != session["user_id"]:
            return jsonify(
                {"error": "This confirmation belongs to another account."}
            ), 403
        outcome = registry.call_tool(
            "issue_refund",
            {
                "order_id": payload["order_id"],
                "amount": payload["amount"],
                "reason": payload["reason"],
                "confirmed": True,
            },
            {
                "db_path": db_path,
                "user_id": session["user_id"],
                "trace_id": payload["trace"],
                "agent": default_agent,
                "tenant_id": (
                    agent_row(db_path, default_agent) or {}
                ).get("tenant_id"),
                "template": agent_template(db_path, default_agent),
                "config": agent_config(db_path, default_agent),
                "role": session["role"],
                "human_confirmed": True,
            },
        )
        if outcome["isError"]:
            return jsonify({"ok": False, "message": outcome["content"]}), 409
        return jsonify(
            {"ok": True, "message": json.loads(outcome["content"])["message"]}
        )

    @app.post("/api/feedback")
    @login_required
    def api_feedback():
        body = request.get_json(silent=True) or {}
        rating = body.get("rating")
        if rating not in ("up", "down"):
            return jsonify({"error": "rating must be up or down"}), 400
        trace = store.get_trace(db_path, str(body.get("trace_id")), session["user_id"])
        if trace is None:
            return jsonify({"error": "trace not found"}), 404
        store.log_feedback(db_path, trace["id"], rating)
        if rating == "down" and trace["cache_entry_id"]:
            store.cache_delete(db_path, trace["cache_entry_id"])
        return jsonify({"ok": True})

    @app.get("/traces")
    @login_required
    def traces():
        include_all, agent_ids = staff_scope(db_path)
        rows = store.list_traces(
            db_path, session["user_id"], include_all=include_all, agent_ids=agent_ids
        )
        # Spend figure is staff-only in the template: platform total
        # for platform staff, tenant total for tenant staff.
        spend = store.total_spend(
            db_path, agent_ids=None if include_all else (agent_ids or set())
        )
        return render_template("traces.html", traces=rows, spend=spend)

    @app.get("/traces/<trace_id>")
    @login_required
    def trace_detail(trace_id):
        include_all, agent_ids = staff_scope(db_path)
        trace = store.get_trace(
            db_path,
            trace_id,
            session["user_id"],
            include_all=include_all,
            agent_ids=agent_ids,
        )
        if trace is None:
            abort(404)
        return render_template(
            "trace.html", trace=trace, steps=store.trace_steps(db_path, trace_id)
        )

    @app.get("/security")
    @login_required
    def security():
        include_all, agent_ids = staff_scope(db_path)
        events = store.list_guardrail_events(
            db_path, session["user_id"], include_all=include_all, agent_ids=agent_ids
        )
        return render_template(
            "security.html",
            events=events,
            l2_status=guardrails.L2_STATUS,
            policy=guardrails.POLICY,
            money=guardrails.money,
        )

    @app.get("/evals")
    @staff_required
    def evals():
        include_all, agent_ids = staff_scope(db_path)
        runs = store.list_eval_runs(
            db_path, agent_ids=None if include_all else agent_ids
        )
        results = store.list_eval_results(db_path, runs[0]["id"]) if runs else []
        return render_template("evals.html", runs=runs, results=results)

    @app.get("/prompts")
    @staff_required
    def prompts():
        # System prompts are platform property (design section 1.5):
        # tenant staff never see them, on any host.
        if not _is_staff():
            abort(404)
        active = load_active()
        files = [
            {
                "version": path.stem,
                "text": path.read_text(encoding="utf-8"),
                "live": path.stem == active["prompt_version"],
            }
            for path in sorted(PROMPTS_DIR.glob("*.txt"))
        ]
        return render_template("prompts.html", prompts=files, active=active)

    @app.get("/staff/approvals")
    @staff_required
    def approvals():
        store.expire_approvals(db_path)
        include_all, agent_ids = staff_scope(db_path)
        rows = store.list_approvals(
            db_path, agent_ids=None if include_all else agent_ids
        )
        for row in rows:
            row["description"] = parcelco.describe_approval(db_path, row)
            row["checks"] = json.loads(row["policy_checks_json"])
        return render_template(
            "approvals.html",
            pending=[r for r in rows if r["status"] == "pending"],
            decided=[r for r in rows if r["status"] != "pending"],
        )

    @app.post("/staff/approvals/<int:approval_id>/<decision>")
    @staff_required
    def decide_approval(approval_id, decision):
        include_all, agent_ids = staff_scope(db_path)
        approval = store.get_approval(db_path, approval_id)
        if approval is None or (
            not include_all and approval["agent"] not in (agent_ids or set())
        ):
            abort(404)
        authorized = not include_all
        if decision == "approve":
            outcome = parcelco.execute_approved(
                db_path,
                approval_id,
                session["user_id"],
                request.form.get("args_hash", ""),
                approver_authorized=authorized,
            )
        elif decision == "reject":
            outcome = parcelco.reject(
                db_path, approval_id, session["user_id"],
                approver_authorized=authorized,
            )
        else:
            abort(404)
        flash(outcome["message"], "ok" if outcome["ok"] else "error")
        return redirect(url_for("approvals"))


    @app.post("/mcp/<slug>")
    @csrf.exempt
    def mcp_endpoint(slug):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return jsonify(mcp_server.handle(db_path, slug, token, request.get_json(silent=True) or {}))

    @app.get("/staff/calendar")
    @staff_required
    def staff_calendar():
        include_all, agent_ids = staff_scope(db_path)
        rows = store.list_leads(db_path, agent_ids=None if include_all else agent_ids)
        items = sorted([r for r in rows if r.get("follow_up_due")],
                       key=lambda r: r["follow_up_due"])
        return jsonify({"follow_ups": [{"date": r["follow_up_due"], "lead_id": r["id"],
                                         "status": r["status"]} for r in items]})

    @app.get("/staff/leads")
    @staff_required
    def leads():
        include_all, agent_ids = staff_scope(db_path)
        rows = store.list_leads(
            db_path, agent_ids=None if include_all else agent_ids
        )
        today = store.today_iso()
        for row in rows:
            row["follow_up_overdue"] = bool(
                row.get("follow_up_due")
                and row["follow_up_due"] < today
                and row["status"] in ("new", "contacted")
            )
            row["reasons"] = json.loads(row["score_reasons_json"])
            row["demo"] = (
                json.loads(row["matched_demo_json"])
                if row["matched_demo_json"]
                else None
            )
        return render_template(
            "leads.html",
            open_leads=[r for r in rows if r["status"] in ("new", "contacted")],
            closed_leads=[r for r in rows if r["status"] in ("yes", "no")],
            statuses=store.LEAD_STATUSES,
        )

    @app.post("/staff/leads/<int:lead_id>/status")
    @staff_required
    def set_lead_status(lead_id):
        include_all, agent_ids = staff_scope(db_path)
        lead = store.get_lead(db_path, lead_id)
        if lead is None or (
            not include_all and lead["agent_id"] not in (agent_ids or set())
        ):
            abort(404)
        status = request.form.get("status", "")
        if store.update_lead_status(
            db_path, lead_id, status,
            agent_ids=None if include_all else agent_ids,
        ):
            flash(f"Lead #{lead_id} is now {status}.", "ok")
        else:
            flash("That status change didn't apply.", "error")
        return redirect(url_for("leads"))

    @app.post("/staff/leads/<int:lead_id>/follow-up")
    @staff_required
    def set_lead_follow_up(lead_id):
        include_all, agent_ids = staff_scope(db_path)
        lead = store.get_lead(db_path, lead_id)
        if lead is None or (
            not include_all and lead["agent_id"] not in (agent_ids or set())
        ):
            abort(404)
        due = request.form.get("follow_up_due", "").strip() or None
        if store.set_lead_follow_up(
            db_path, lead_id, due,
            agent_ids=None if include_all else agent_ids,
        ):
            flash(
                f"Lead #{lead_id} follow-up "
                + (f"due {due}." if due else "cleared."),
                "ok",
            )
        else:
            flash("That follow-up date didn't apply.", "error")
        return redirect(url_for("leads"))

    @app.get("/staff/tickets")
    @staff_required
    def tickets():
        include_all, agent_ids = staff_scope(db_path)
        scope = None if include_all else agent_ids
        status = request.args.get("status") or None
        if status is not None and status not in store.TICKET_STATUSES:
            abort(404)
        return render_template(
            "tickets.html",
            tickets=store.list_staff_tickets(
                db_path, status=status, agent_ids=scope
            ),
            counts=store.count_staff_tickets(db_path, agent_ids=scope),
            statuses=store.TICKET_STATUSES,
            active_status=status,
        )

    def scoped_ticket(ticket_id):
        """Ticket in the caller's staff scope, else 404 — another
        tenant's ticket isn't theirs to see or move."""
        include_all, agent_ids = staff_scope(db_path)
        ticket = store.get_ticket(db_path, ticket_id)
        if ticket is None or (
            not include_all and ticket["agent_id"] not in (agent_ids or set())
        ):
            abort(404)
        return ticket, include_all, agent_ids

    @app.get("/staff/tickets/<int:ticket_id>")
    @staff_required
    def ticket_detail(ticket_id):
        ticket, _include_all, _agent_ids = scoped_ticket(ticket_id)
        return render_template(
            "ticket.html", ticket=ticket, statuses=store.TICKET_STATUSES
        )

    @app.post("/staff/tickets/<int:ticket_id>/status")
    @staff_required
    def set_ticket_status(ticket_id):
        _ticket, include_all, agent_ids = scoped_ticket(ticket_id)
        status = request.form.get("status", "")
        if store.update_ticket_status(
            db_path, ticket_id, status,
            agent_ids=None if include_all else agent_ids,
        ):
            flash(
                f"Ticket #{ticket_id} is now {status.replace('_', ' ')}.", "ok"
            )
        else:
            flash("That status change didn't apply.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))

    # --- Billing (docs/billing-design.md, inert until the flag) -------
    # No Stripe account or keys exist yet. The webhook refuses while
    # BILLING_ENABLED is off, and fails closed without a webhook
    # secret; the panel is read-only and creates no checkout links.

    @app.post("/billing/webhook")
    @csrf.exempt
    def billing_webhook():
        if not billing.enabled():
            abort(404)
        secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
        if not secret:
            log.error("billing webhook received but no secret configured")
            return jsonify({"error": "billing not configured"}), 503
        payload = request.get_data(cache=False)
        if not billing.verify_signature(
            payload, request.headers.get("Stripe-Signature", ""), secret
        ):
            return jsonify({"error": "bad signature"}), 400
        try:
            event = json.loads(payload)
        except ValueError:
            return jsonify({"error": "bad payload"}), 400
        if not isinstance(event, dict) or not event.get("id") \
                or not event.get("type"):
            return jsonify({"error": "bad payload"}), 400
        try:
            billing.process_event(db_path, event)
        except Exception:
            # Ledger row stays unprocessed, so Stripe's retry
            # reprocesses instead of being swallowed as a duplicate.
            log.exception("billing webhook handling failed")
            return jsonify({"error": "handling failed"}), 500
        return jsonify({"received": True}), 200

    @app.get("/staff/billing")
    @staff_required
    def staff_billing():
        include_all, agent_ids = staff_scope(db_path)
        if include_all:
            tenants = store.list_billing_overview(db_path)
        else:
            row = agent_row(db_path, resolve_agent(request.host, db_path))
            tenants = store.list_billing_overview(
                db_path, tenant_ids={row["tenant_id"]} if row else set()
            )
        for tenant in tenants:
            tenant["entitlement"] = billing.entitlement(
                tenant["subscription"]
            )
        return render_template(
            "billing.html",
            tenants=tenants,
            billing_enabled=billing.enabled(),
            checkout_ready={
                plan: billing.checkout_configured(plan)
                for plan in billing.PLANS
            },
            is_platform_staff=_is_staff(),
            plans=billing.PLANS,
        )

    @app.post("/staff/billing/<int:tenant_id>/checkout")
    @staff_required
    def staff_billing_checkout(tenant_id):
        # Staff-generated payment link (design checkout flow v1):
        # platform staff only — a tenant member creating their own
        # link is the later self-serve path, not this route. Inert
        # until BILLING_ENABLED + STRIPE_SECRET_KEY + plan Price ID.
        if not _is_staff():
            abort(404)
        tenant = store.get_tenant_by_id(db_path, tenant_id)
        if tenant is None:
            abort(404)
        plan = request.form.get("plan", "")
        if plan not in billing.PLANS:
            flash("Choose the support or lead plan.", "error")
            return redirect(url_for("staff_billing"))
        if not billing.checkout_configured(plan):
            flash(
                "Billing is not configured yet (flag, Stripe key, and "
                "plan price all required). No link was created.",
                "error",
            )
            return redirect(url_for("staff_billing"))
        setup_fee_cents = None
        setup_raw = request.form.get("setup_fee", "").strip()
        if setup_raw:
            try:
                setup_fee_cents = int(
                    (Decimal(setup_raw) * 100).to_integral_value()
                )
                if Decimal(setup_raw) * 100 != setup_fee_cents:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                flash(
                    "Setup fee must be a dollar amount like 250 or "
                    "250.00, or blank for none.",
                    "error",
                )
                return redirect(url_for("staff_billing"))
        base = mailer.base_url() or request.host_url.rstrip("/")
        try:
            session_obj = billing.create_checkout_link(
                db_path, tenant, plan,
                success_url=f"{base}/onboarding",
                cancel_url=f"{base}/onboarding",
                setup_fee_cents=setup_fee_cents,
                client=app.config.get("STRIPE_CLIENT"),
            )
        except billing.BillingError as error:
            flash(f"Checkout link failed: {error}", "error")
            return redirect(url_for("staff_billing"))
        flash(
            f"Checkout link for {tenant['name']} "
            f"({billing.PLANS[plan]['label']}): {session_obj['url']} "
            "Send it to the owner; the agent activates when Stripe "
            "confirms payment, not when the link is opened.",
            "ok",
        )
        return redirect(url_for("staff_billing"))

    @app.post("/billing/portal/<slug>")
    @login_required
    def billing_portal(slug):
        # Owner-only Billing Portal handoff (design: no portal access
        # for staff-role members; cross-tenant is 404). 404 while
        # billing is off, exactly like the webhook.
        if not billing.enabled():
            abort(404)
        platform_host_only()
        row = owned_tenant_agent(slug)
        tenant = store.get_tenant_by_id(db_path, row["tenant_id"])
        if not billing.checkout_configured():
            flash(
                "Billing is not configured yet. Nothing was charged.",
                "error",
            )
            return redirect(url_for("onboarding_embed", slug=slug))
        base = mailer.base_url() or request.host_url.rstrip("/")
        try:
            session_obj = billing.create_portal_link(
                db_path, tenant, return_url=f"{base}/onboarding",
                client=app.config.get("STRIPE_CLIENT"),
            )
        except billing.BillingError as error:
            flash(str(error), "error")
            return redirect(url_for("onboarding_embed", slug=slug))
        return redirect(session_obj["url"])

    # --- Signup + onboarding (design section 3, step 6) -----------------
    # Platform-host routes: like the marketing pages they live on the
    # sales host until a product domain exists. Signup is owner-assisted
    # until mail sending lands (design section 9.2): no email
    # verification, no password reset, no invites — the copy says so.

    def platform_host_only():
        if resolve_agent(request.host, db_path) != "sales":
            abort(404)

    def owned_agent(slug):
        """Agent row the signed-in user owns (membership on its tenant),
        else 404 — another tenant's onboarding is not theirs to see."""
        row = agent_row(db_path, slug)
        if row is None or not store.membership_role(
            db_path, row["tenant_id"], session.get("user_id")
        ):
            abort(404)
        return row

    def onboarding_context(row, **extra):
        tenant = store.get_tenant_by_id(db_path, row["tenant_id"])
        return {
            "brand": PRODUCT_BRAND,
            "agent_key": "product",
            "demo_label": None,
            "intro_call_url": INTRO_CALL_URL,
            "agent_row": row,
            "tenant": tenant,
            "facts": agent_facts(db_path, row["id"]),
            "templates": onboarding.TEMPLATES,
            **extra,
        }

    @app.route("/signup", methods=["GET", "POST"])
    def signup():
        platform_host_only()
        if session.get("user_id"):
            return redirect(url_for("onboarding_home"))
        error = None
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            email = request.form.get("email", "").strip() or None
            agreed = request.form.get("agree_terms") == "1"
            age_attested = request.form.get("age_18") == "1"
            allowed, _retry = store.rate_limit_hit_multi(
                db_path,
                [(f"signup-ip:{request.remote_addr or 'unknown'}", 10, 3600)],
            )
            if not allowed:
                error = "Too many signups from this connection. Try again later."
            elif not username or len(username) > USERNAME_MAX:
                error = f"Enter a username of up to {USERNAME_MAX} characters."
            elif len(password) < PASSWORD_MIN:
                error = f"Use a password of at least {PASSWORD_MIN} characters."
            elif email and "@" not in email:
                error = "That email doesn't look right, or leave it blank."
            elif not agreed:
                error = (
                    "Please agree to the Terms of Service and Privacy "
                    "Policy to create an account."
                )
            elif not age_attested:
                error = "Please confirm that you are at least 18 years old."
            else:
                try:
                    user_id = store.create_user_with_consent(
                        db_path, username, auth.hash_password(password),
                        email, PRIVACY_VERSION, TERMS_VERSION, age_attested,
                    )
                except ValueError:
                    error = "That username or email is taken. Choose another."
                else:
                    if mailer.enabled() and email:
                        mailer.request_email_verification(db_path, email)
                    session.clear()
                    session.update(
                        user_id=user_id, username=username, role="customer", sv=0
                    )
                    return redirect(url_for("onboarding_home"))
        return render_template(
            "signup.html", brand=PRODUCT_BRAND, agent_key="product",
            demo_label=None, intro_call_url=INTRO_CALL_URL, error=error,
        ), 400 if error else 200

    @app.get("/onboarding")
    @login_required
    def onboarding_home():
        platform_host_only()
        tenants = store.list_tenants_for_user(db_path, session["user_id"])
        businesses = []
        for tenant in tenants:
            for slug in store.list_agents_for_tenant(db_path, tenant["id"]):
                row = store.get_agent(db_path, slug)
                documents = store.list_documents(db_path, slug)
                if row["status"] == "published":
                    next_step = "Live. Add the widget to your website."
                elif row["status"] == "paused":
                    next_step = "Paused. Publish again when you are ready."
                elif not documents:
                    next_step = "Add your facts and documents."
                else:
                    next_step = "Preview the answers, then publish."
                businesses.append(
                    {"tenant": tenant, "agent": row, "next_step": next_step}
                )
        return render_template(
            "onboarding.html", brand=PRODUCT_BRAND, agent_key="product",
            demo_label=None, intro_call_url=INTRO_CALL_URL,
            businesses=businesses, templates=onboarding.TEMPLATES,
            fact_fields=onboarding.FACT_FIELDS,
            document_fields=onboarding.DOCUMENT_FIELDS,
        )

    @app.post("/onboarding/business")
    @login_required
    def onboarding_create_business():
        platform_host_only()
        template = request.form.get("template", "")
        if template not in onboarding.TEMPLATES:
            flash("Choose the support agent or the lead agent.", "error")
            return redirect(url_for("onboarding_home"))
        facts = {
            key: request.form.get(key, "").strip()
            for key, _label, _req, _hint in onboarding.FACT_FIELDS[template]
        }
        missing = [
            label
            for key, label, required, _hint in onboarding.FACT_FIELDS[template]
            if required and not facts.get(key)
        ]
        if missing:
            flash(f"Missing required facts: {', '.join(missing)}.", "error")
            return redirect(url_for("onboarding_home"))
        try:
            slug = onboarding.validate_slug(
                request.form.get("slug") or onboarding.suggest_slug(
                    facts["business_name"]
                )
            )
            facts = validate_tenant_facts(
                onboarding.default_facts(template, facts)
            )
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("onboarding_home"))
        if store.slug_taken(db_path, slug):
            flash("That address is taken. Choose another slug.", "error")
            return redirect(url_for("onboarding_home"))
        doc_fields = {
            doc_id: request.form.get(f"doc:{doc_id}", "")
            for doc_id, _title, _label in onboarding.DOCUMENT_FIELDS
        }
        documents = onboarding.generated_documents(template, facts, doc_fields)
        try:
            for doc_id, _title, markdown in documents:
                onboarding.screen_document(doc_id, markdown)
        except ValueError as error:
            flash(f"That document was refused and nothing was saved: {error}", "error")
            return redirect(url_for("onboarding_home"))
        tenant_id = store.create_tenant(db_path, slug, facts["business_name"])
        config = {
            "agent": slug,
            "doc_version": 1,
            "routing_version": 1,
            "prompt_version": onboarding.TEMPLATES[template]["prompt_version"],
            "facts": facts,
            "anonymous_chat": onboarding.TEMPLATES[template]["anonymous_chat"],
            "allowed_origins": [],
        }
        store.create_agent(
            db_path, slug, tenant_id, template,
            onboarding.TEMPLATES[template]["prompt_version"],
            onboarding.build_brand(slug, template, facts), config,
        )
        store.add_membership(db_path, tenant_id, session["user_id"], "owner")
        for doc_id, title, markdown in documents:
            store.upsert_document(db_path, slug, doc_id, title, "form", markdown)
        flash(
            "Draft agent created. Preview its answers, then publish when "
            "the quality checks pass.",
            "ok",
        )
        return redirect(url_for("onboarding_preview", slug=slug))

    @app.route("/onboarding/<slug>/facts", methods=["GET", "POST"])
    @login_required
    def onboarding_facts(slug):
        platform_host_only()
        row = owned_agent(slug)
        if request.method == "POST":
            submitted = {
                key: request.form.get(key, "").strip()
                for key, _l, _r, _h in onboarding.FACT_FIELDS[row["template"]]
            }
            missing = [
                label
                for key, label, required, _h in onboarding.FACT_FIELDS[row["template"]]
                if required and not submitted.get(key)
            ]
            if missing:
                flash(f"Missing required facts: {', '.join(missing)}.", "error")
                return redirect(url_for("onboarding_facts", slug=slug))
            try:
                facts = validate_tenant_facts(
                    onboarding.default_facts(row["template"], submitted)
                )
            except ValueError as error:
                flash(str(error), "error")
                return redirect(url_for("onboarding_facts", slug=slug))
            config = {
                **row["config"],
                "facts": facts,
                "anonymous_chat": bool(request.form.get("anonymous_chat")),
            }
            store.update_agent(
                db_path, slug,
                brand=onboarding.build_brand(slug, row["template"], facts),
                config=config,
            )
            flash("Facts saved. Re-publish to apply them to the live agent.", "ok")
            return redirect(url_for("onboarding_facts", slug=slug))
        return render_template(
            "onboarding_facts.html",
            **onboarding_context(
                row,
                fact_fields=onboarding.FACT_FIELDS[row["template"]],
                anonymous_chat=bool(row["config"].get("anonymous_chat")),
            ),
        )

    @app.route("/onboarding/<slug>/documents", methods=["GET", "POST"])
    @login_required
    def onboarding_documents(slug):
        platform_host_only()
        row = owned_agent(slug)
        if request.method == "POST":
            doc_id = request.form.get("doc_id", "").strip().lower()
            markdown = request.form.get("markdown", "")
            upload = request.files.get("upload")
            source = "form"
            if upload and upload.filename:
                if not upload.filename.lower().endswith((".md", ".txt")):
                    flash("Uploads are markdown or text files only.", "error")
                    return redirect(url_for("onboarding_documents", slug=slug))
                raw = upload.read(64 * 1024 + 1)
                if len(raw) > 64 * 1024:
                    flash("That file is over the 64 KB document limit.", "error")
                    return redirect(url_for("onboarding_documents", slug=slug))
                markdown = raw.decode("utf-8", errors="replace")
                doc_id = doc_id or re.sub(
                    r"[^a-z0-9._-]", "-", upload.filename.lower()
                )
                if doc_id.endswith(".txt"):
                    doc_id = doc_id[:-4] + ".md"
                source = "upload"
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,60}\.md", doc_id or ""):
                flash("Document name must look like pricing.md.", "error")
                return redirect(url_for("onboarding_documents", slug=slug))
            if not markdown.strip():
                flash("The document is empty.", "error")
                return redirect(url_for("onboarding_documents", slug=slug))
            try:
                onboarding.screen_document(doc_id, markdown)
            except ValueError as error:
                flash(
                    f"That document was refused and nothing was saved: {error}",
                    "error",
                )
                return redirect(url_for("onboarding_documents", slug=slug))
            store.upsert_document(
                db_path, slug, doc_id,
                rag.document_title(doc_id, markdown), source, markdown,
            )
            flash(f"Saved {doc_id}. Re-publish to apply it live.", "ok")
            return redirect(url_for("onboarding_documents", slug=slug))
        return render_template(
            "onboarding_documents.html",
            **onboarding_context(
                row, documents=store.list_documents(db_path, slug)
            ),
        )

    def _chat_turn(agent, user_id, role, text, chat_id):
        """Shared chat path for host, path, preview and embed routes:
        tenant-scoped rate limits, then the real turn. Returns
        (payload, status)."""
        if role == "anonymous":
            identity_bucket = f"t:{agent}:anon-ip:{request.remote_addr or 'unknown'}"
        else:
            identity_bucket = f"t:{agent}:user:{user_id}"
        allowed, retry_after = store.rate_limit_hit_multi(
            db_path,
            [
                (identity_bucket, RATE_LIMIT_MAX, RATE_LIMIT_WINDOW_SECONDS),
                (f"t:{agent}:all", TENANT_RATE_LIMIT_MAX, RATE_LIMIT_WINDOW_SECONDS),
            ],
        )
        if not allowed:
            _safe(
                store.log_guardrail_event,
                db_path, user_id, "L6", "blocked", "rate-limit",
                {"bucket": "anonymous-ip" if role == "anonymous" else "user"},
                agent_id=agent,
            )
            response = jsonify({"error": RATE_LIMITED})
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        turn = run_turn(
            db_path, agent, {"id": user_id, "role": role}, text, chat_id,
            client_factory, active_embedder, reranker,
        )
        pending = turn.pop("pending_refund")
        if pending:
            turn["confirm"] = {
                "display": pending["display"],
                "order_id": pending["order_id"],
                "token": signer.dumps(
                    {**pending, "uid": user_id, "trace": turn["trace_id"]}
                ),
            }
        return jsonify(turn), 200

    def _message_or_error():
        text = ((request.get_json(silent=True) or {}).get("message") or "").strip()
        if not text:
            return None, (jsonify({"error": "Type a message first."}), 400)
        if len(text) > MAX_MESSAGE_CHARS:
            return None, (
                jsonify(
                    {"error": f"Keep messages under {MAX_MESSAGE_CHARS} characters."}
                ),
                400,
            )
        return text, None

    @app.get("/onboarding/<slug>/preview")
    @login_required
    def onboarding_preview(slug):
        platform_host_only()
        row = owned_agent(slug)
        if store.list_documents(db_path, slug):
            rag.ensure_ingested_documents(db_path, slug, active_embedder)
        return render_template(
            "chat.html",
            brand=agent_brand(db_path, slug),
            agent_key=slug,
            history=[],
            preview=True,
            agent_row=row,
            chat_endpoint=url_for("onboarding_preview_chat", slug=slug),
        )

    @app.post("/api/onboarding/<slug>/preview")
    @login_required
    def onboarding_preview_chat(slug):
        platform_host_only()
        owned_agent(slug)
        if store.list_documents(db_path, slug):
            rag.ensure_ingested_documents(db_path, slug, active_embedder)
        text, error = _message_or_error()
        if error:
            return error
        chat_id = session.setdefault(f"preview_chat_id:{slug}", uuid.uuid4().hex)
        return _chat_turn(slug, session["user_id"], session["role"], text, chat_id)

    @app.post("/onboarding/<slug>/publish")
    @login_required
    def onboarding_publish(slug):
        platform_host_only()
        owned_agent(slug)
        if not store.list_documents(db_path, slug):
            flash("Add at least one document before publishing.", "error")
            return redirect(url_for("onboarding_documents", slug=slug))
        try:
            rag.ingest_documents(db_path, slug, active_embedder)
        except ValueError as error:
            flash(f"Publish refused: {error}", "error")
            return redirect(url_for("onboarding_preview", slug=slug))
        report = publish_eval_runner(db_path, slug, client_factory, active_embedder)
        if report["blocked"]:
            failed = [
                f"{r['id']}: {'; '.join(r['failures'])}"
                for r in report["results"] if not r["passed"]
            ]
            flash(
                "Quality checks failed, so the agent stays a draft. "
                + " | ".join(failed),
                "error",
            )
            return redirect(url_for("onboarding_preview", slug=slug))
        store.update_agent(
            db_path, slug, status="published", bump_doc_version=True
        )
        flash(
            f"Published. Quality checks passed "
            f"{report['passed']}/{report['total']}. Your hosted page is "
            f"/t/{slug} and the widget snippet is ready.",
            "ok",
        )
        return redirect(url_for("onboarding_embed", slug=slug))

    @app.post("/onboarding/<slug>/pause")
    @login_required
    def onboarding_pause(slug):
        platform_host_only()
        owned_agent(slug)
        store.update_agent(db_path, slug, status="paused")
        flash("Paused. Visitors see a plain unavailable page; data is kept.", "ok")
        return redirect(url_for("onboarding_home"))

    @app.post("/onboarding/<slug>/staff")
    @login_required
    def onboarding_add_staff(slug):
        # Interim invites (no mail yet): the owner adds an existing
        # username; that person signs in with their own password.
        platform_host_only()
        row = owned_agent(slug)
        user = store.get_user(db_path, request.form.get("username", "").strip())
        if user is None:
            flash("No account with that username. They sign up first, then you add them.", "error")
        else:
            store.add_membership(db_path, row["tenant_id"], user["id"], "staff")
            flash(f"{user['username']} can now work this agent's inbox.", "ok")
        return redirect(url_for("onboarding_embed", slug=slug))

    @app.post("/onboarding/<slug>/invite")
    @login_required
    def onboarding_invite_staff(slug):
        # Email staff invite (docs/mail-design.md flow 3). Owner-only.
        # Creation works with mail off: the owner copy-pastes the link
        # meanwhile; the email sends only when mail is enabled.
        platform_host_only()
        row = owned_tenant_agent(slug)
        email = request.form.get("email", "").strip().lower()
        if len(email) > 254 or not re.fullmatch(
            r"[^@\s]+@[^@\s]+\.[^@\s]+", email
        ):
            flash("Enter a valid email address for the invite.", "error")
            return redirect(url_for("onboarding_embed", slug=slug))
        if not mailer.invite_rate_ok(db_path, row["tenant_id"]):
            flash(
                "Invite limit reached for today. Try again tomorrow.",
                "error",
            )
            return redirect(url_for("onboarding_embed", slug=slug))
        tenant = store.get_tenant_by_id(db_path, row["tenant_id"])
        _invite_id, raw = mailer.create_staff_invite(
            db_path, tenant, email, invited_by=session["user_id"]
        )
        base = mailer.base_url() or request.host_url.rstrip("/")
        link = f"{base}/invite/{raw}"
        if mailer.enabled():
            flash(
                f"Invite emailed to {email}. It works for 7 days. "
                f"Copy-link if needed: {link}",
                "ok",
            )
        else:
            flash(
                f"Invite created for {email} (mail is off, so send "
                f"them this link yourself; it works for 7 days): {link}",
                "ok",
            )
        return redirect(url_for("onboarding_embed", slug=slug))

    @app.post("/onboarding/<slug>/invite/<int:invite_id>/revoke")
    @login_required
    def onboarding_revoke_invite(slug, invite_id):
        platform_host_only()
        row = owned_tenant_agent(slug)
        if store.revoke_staff_invite(db_path, row["tenant_id"], invite_id):
            flash("Invite revoked. Its link no longer works.", "ok")
        else:
            flash("That invite is no longer pending.", "error")
        return redirect(url_for("onboarding_embed", slug=slug))

    @app.route("/invite/<token>", methods=["GET", "POST"])
    def accept_invite(token):
        # GET only shows the confirm page: mail scanners prefetch
        # links, and a prefetched GET must not burn the invite.
        # Accepting requires signing in with the invited email, so a
        # forwarded link alone grants nothing.
        platform_host_only()
        invite = mailer.lookup_staff_invite(db_path, token)
        if invite is None:
            return render_template(
                "invite.html", brand=PRODUCT_BRAND, agent_key="product",
                demo_label=None, intro_call_url=INTRO_CALL_URL,
                invalid=True, invite=None, tenant=None, error=None,
            ), 400
        tenant = store.get_tenant_by_id(db_path, invite["tenant_id"])
        error = None
        if request.method == "POST":
            if not session.get("user_id"):
                flash(
                    "Sign in or create an account with the invited "
                    "email first, then open the invite link again."
                )
                return redirect(url_for("login"))
            user = store.get_user_by_id(db_path, session["user_id"])
            if not user or (user.get("email") or "").strip().lower() \
                    != invite["email"]:
                error = (
                    "This invite is for a different email address. "
                    "Sign in with the invited email to accept it."
                )
                return render_template(
                    "invite.html", brand=PRODUCT_BRAND,
                    agent_key="product", demo_label=None,
                    intro_call_url=INTRO_CALL_URL, invalid=False,
                    invite=invite, tenant=tenant, error=error,
                ), 403
            outcome = mailer.accept_staff_invite(
                db_path, token, session["user_id"]
            )
            if outcome is None:
                return render_template(
                    "invite.html", brand=PRODUCT_BRAND,
                    agent_key="product", demo_label=None,
                    intro_call_url=INTRO_CALL_URL, invalid=True,
                    invite=None, tenant=None, error=None,
                ), 400
            if outcome["already_member"]:
                flash(
                    f"You already have access to {tenant['name']}.", "ok"
                )
            else:
                flash(
                    f"You can now work the {tenant['name']} inbox.", "ok"
                )
            return redirect(url_for("onboarding_home"))
        return render_template(
            "invite.html", brand=PRODUCT_BRAND, agent_key="product",
            demo_label=None, intro_call_url=INTRO_CALL_URL,
            invalid=False, invite=invite, tenant=tenant, error=error,
        )

    @app.route("/onboarding/<slug>/embed", methods=["GET", "POST"])
    @login_required
    def onboarding_embed(slug):
        platform_host_only()
        row = owned_agent(slug)
        if request.method == "POST":
            try:
                origins = onboarding.validate_allowed_origins(
                    request.form.get("allowed_origins", "")
                )
            except ValueError as error:
                flash(str(error), "error")
                return redirect(url_for("onboarding_embed", slug=slug))
            store.update_agent(
                db_path, slug, config={**row["config"], "allowed_origins": origins}
            )
            flash(
                "Allowed websites saved. The widget only loads on those "
                "exact sites." if origins else
                "Widget disabled: no websites are allowed to embed it.",
                "ok",
            )
            return redirect(url_for("onboarding_embed", slug=slug))
        base = request.host_url.rstrip("/")
        snippet = (
            f'<script src="{base}/widget.js" data-agent="{slug}" async></script>'
        )
        is_owner = store.membership_role(
            db_path, row["tenant_id"], session.get("user_id")
        ) == "owner"
        return render_template(
            "onboarding_embed.html",
            **onboarding_context(
                row,
                snippet=snippet,
                hosted_url=f"{base}/t/{slug}",
                allowed_origins="\n".join(row["config"].get("allowed_origins") or []),
                is_owner=is_owner,
                invites=(
                    store.list_staff_invites(db_path, row["tenant_id"])
                    if is_owner else []
                ),
            ),
        )

    def owned_tenant_agent(slug):
        """Agent row whose tenant the signed-in user owns (not merely
        staffs), else 404. Export/deletion are owner-only."""
        row = owned_agent(slug)
        if store.membership_role(
            db_path, row["tenant_id"], session.get("user_id")
        ) != "owner":
            abort(404)
        return row

    @app.get("/onboarding/<slug>/data")
    @login_required
    def onboarding_data(slug):
        platform_host_only()
        row = owned_tenant_agent(slug)
        other_workspaces = len(
            store.user_tenant_ids(db_path, session["user_id"])
        ) > 1
        return render_template(
            "onboarding_data.html",
            **onboarding_context(row, other_workspaces=other_workspaces),
        )

    @app.get("/onboarding/<slug>/export")
    @login_required
    def onboarding_export(slug):
        platform_host_only()
        row = owned_tenant_agent(slug)
        payload = store.export_tenant_data(
            db_path, row["tenant_id"],
            requesting_user_id=session["user_id"],
        )
        response = app.response_class(
            json.dumps(payload, indent=2, sort_keys=True),
            mimetype="application/json",
        )
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{slug}-export.json"'
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/onboarding/<slug>/delete")
    @login_required
    def onboarding_delete(slug):
        platform_host_only()
        row = owned_tenant_agent(slug)
        if request.form.get("confirm_slug", "").strip() != slug:
            flash(
                "Type the agent slug exactly to confirm deletion. "
                "Nothing was deleted.",
                "error",
            )
            return redirect(url_for("onboarding_data", slug=slug))
        if request.form.get("understand") != "1":
            flash(
                "Confirm that you understand deletion is permanent. "
                "Nothing was deleted.",
                "error",
            )
            return redirect(url_for("onboarding_data", slug=slug))
        counts = store.delete_tenant_data(
            db_path, row["tenant_id"],
            account_user_id=session["user_id"],
        )
        if counts and counts.get("account_deleted"):
            session.clear()
            flash(
                "Workspace and account deleted. Backup copies rotate "
                "within 30 days.",
                "ok",
            )
            return redirect(url_for("welcome"))
        flash(
            "Workspace deleted. Backup copies rotate within 30 days.",
            "ok",
        )
        return redirect(url_for("onboarding_home"))

    # --- Path-routed tenant chat + embed widget (design sections 4/6) ---

    def tenant_route_agent(slug):
        """Resolve /t/<slug> and /embed/<slug>: the platform host serves
        any slug; a tenant's own host serves only itself (host wins, a
        mismatch is a 404, never a silent switch)."""
        row = agent_row(db_path, slug)
        if row is None:
            abort(404)
        host_agent = resolve_agent(request.host, db_path)
        if host_agent not in ("sales", slug):
            abort(404)
        return row

    def tenant_chat_page(row, embed=False):
        slug = row["id"]
        brand = agent_brand(db_path, slug)
        if embed:
            return render_template(
                "embed.html",
                brand=brand,
                agent_key=slug,
                analytics_path=f"{slug}/embed",
                history=[],
                chat_endpoint=url_for("embed_chat", slug=slug),
                embed_token=embed_signer.dumps({"slug": slug}),
                allowed_origins=row["config"].get("allowed_origins") or [],
            )
        user_id = session.get("user_id")
        if not user_id and not anonymous_chat_allowed(db_path, slug):
            return redirect(url_for("login"))
        if user_id:
            chat_id = session.setdefault(f"chat_id:{slug}", uuid.uuid4().hex)
            turns = store.session_turns(db_path, chat_id, user_id, agent_id=slug)
            history = [_turn_view(t) for t in turns]
        else:
            history = []
        return render_template(
            "chat.html",
            brand=brand,
            agent_key=slug,
            history=history,
            chat_endpoint=url_for("tenant_chat_api", slug=slug),
        )

    @app.get("/t/<slug>")
    def tenant_chat(slug):
        row = tenant_route_agent(slug)
        if row["status"] != "published" or billing_blocked(slug):
            # Owners preview a draft/paused/unentitled agent; everyone
            # else gets the plain unavailable page (design 3.5/6,
            # billing state machine). Staff inboxes stay readable.
            if request.args.get("preview") is not None and session.get("user_id"):
                owned_agent(slug)
                if store.list_documents(db_path, slug):
                    rag.ensure_ingested_documents(db_path, slug, active_embedder)
                return render_template(
                    "chat.html",
                    brand=agent_brand(db_path, slug),
                    agent_key=slug,
                    history=[],
                    preview=True,
                    agent_row=row,
                    chat_endpoint=url_for("onboarding_preview_chat", slug=slug),
                )
            return render_template(
                "error.html", code=404,
                message="This assistant is temporarily unavailable.",
                brand=agent_brand(db_path, slug), agent_key=slug,
            ), 404
        return tenant_chat_page(row)

    @app.post("/api/t/<slug>/chat")
    def tenant_chat_api(slug):
        row = tenant_route_agent(slug)
        if row["status"] != "published" or billing_blocked(slug):
            abort(404)
        if session.get("user_id"):
            user_id, role = session["user_id"], session["role"]
            chat_id = session.setdefault(f"chat_id:{slug}", uuid.uuid4().hex)
        elif anonymous_chat_allowed(db_path, slug):
            user_id = store.ensure_anonymous_user(db_path, slug)
            role = "anonymous"
            chat_id = session.setdefault(f"anon_chat_id:{slug}", uuid.uuid4().hex)
        else:
            return jsonify({"error": "not signed in"}), 401
        text, error = _message_or_error()
        if error:
            return error
        return _chat_turn(slug, user_id, role, text, chat_id)

    @app.get("/widget.js")
    def widget_js():
        response = send_from_directory(
            ROOT / "static", "widget.js", mimetype="application/javascript"
        )
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/embed/<slug>")
    def embed(slug):
        row = tenant_route_agent(slug)
        origins = row["config"].get("allowed_origins") or []
        if row["status"] != "published" or not origins or billing_blocked(slug):
            # Widget disabled (no allowed origins), not live, or not
            # entitled: the only frameable route family still refuses
            # framing.
            g.frame_ancestors = "'none'"
            return render_template(
                "error.html", code=404,
                message="This assistant is temporarily unavailable.",
                brand=agent_brand(db_path, slug), agent_key=slug,
            ), 404
        g.frame_ancestors = "'self' " + " ".join(origins)
        return tenant_chat_page(row, embed=True)

    @app.post("/api/embed/<slug>/chat")
    @csrf.exempt
    def embed_chat(slug):
        # Anonymous-only widget chat. Cookies may be blocked in the
        # cross-site iframe, so CSRF defence is the signed embed token
        # (minted by the frame-ancestors-gated embed page) plus a
        # custom header a cross-site form cannot set. Origin, when the
        # browser sends one, must be an allowed origin or this host.
        row = tenant_route_agent(slug)
        origins = row["config"].get("allowed_origins") or []
        if row["status"] != "published" or not origins or billing_blocked(slug):
            abort(404)
        if request.headers.get("X-Embed-Chat") != "1":
            return jsonify({"error": "embed marker missing"}), 403
        body = request.get_json(silent=True) or {}
        try:
            payload = embed_signer.loads(
                body.get("embed_token", ""), max_age=CONFIRM_MAX_AGE_SECONDS * 4
            )
        except BadSignature:
            return jsonify({"error": "embed token expired; reload the page"}), 403
        if payload.get("slug") != slug:
            return jsonify({"error": "embed token mismatch"}), 403
        origin = request.headers.get("Origin")
        if origin and origin not in origins and urlparse(origin).netloc != request.host:
            return jsonify({"error": "origin not allowed"}), 403
        text, error = _message_or_error()
        if error:
            return error
        chat_id = str(body.get("chat_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", chat_id):
            chat_id = uuid.uuid4().hex
        user_id = store.ensure_anonymous_user(db_path, slug)
        return _chat_turn(slug, user_id, "anonymous", text, chat_id)

    return app


def main():
    parser = argparse.ArgumentParser(description="Our Own AI agent platform")
    parser.add_argument(
        "--create-staff", metavar="USERNAME", help="create a staff login"
    )
    parser.add_argument("--port", type=int, default=5000)
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if options.create_staff:
        db_path = os.environ.get("AGENT_DB") or str(ROOT / "data" / "agent.db")
        store.init_db(db_path)
        store.create_user(
            db_path,
            options.create_staff,
            auth.hash_password(getpass.getpass()),
            "staff",
        )
        return
    create_app().run(host="127.0.0.1", port=options.port)


if __name__ == "__main__":
    main()
