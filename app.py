import argparse
import functools
import getpass
import json
import logging
import os
import secrets
import time
import uuid
from pathlib import Path

from flask import (
    Flask,
    abort,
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
import cache
import guardrails
import llm
import oauth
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

# One process serves every agent; the request Host header picks which one.
# The model loads once, the agent switch is cheap (prompt + tools + corpus
# partition per request). Anything not listed here is Parcelco, the default,
# so existing behaviour is unchanged.
AGENTS = ("parcelco", "scoopy", "sales")
HOST_AGENTS = {
    "scoopy.40.160.149.104.nip.io": "scoopy",
    "sales.40.160.149.104.nip.io": "sales",
}
AGENT_PROMPTS = {"parcelco": "parcelco.v1", "scoopy": "scoopy.v2", "sales": "sales.v2"}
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
# tenant/agent rows unchanged. Prompt versions stay the current files
# (scoopy.v2 / sales.v2); template prompts (support.v1 / lead.v1) are
# build step 3. Config seeds from the same files the engine reads today.
SEED_TENANTS = (
    # tenant slug, tenant name, agent slug, template, config file
    ("parcelco", "Parcelco", "parcelco", "showcase", "active.json"),
    ("scoopy-doog", "Scoopy Doog", "scoopy", "support", "scoopy.json"),
    ("merolearns-studio", "Merolearns Studio", "sales", "lead", "sales.json"),
)
# The showcase host resolves through tenant_domains like the others;
# HOST_AGENTS never listed it because Parcelco is the default.
SEED_DOMAINS = {**HOST_AGENTS, "agents.40.160.149.104.nip.io": "parcelco"}


def seed_tenants(db_path):
    """Idempotent startup seed of tenants 1-3 from the hardcoded dicts
    and config files (design section 2.2 step 2). Insert-or-ignore, so
    owner edits survive restarts and behaviour is unchanged."""
    for tenant_slug, tenant_name, slug, template, config_file in SEED_TENANTS:
        tenant_id = store.seed_tenant(db_path, tenant_slug, tenant_name)
        config = json.loads((ROOT / "config" / config_file).read_text())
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
MAX_MESSAGE_CHARS = 8000
CONFIRM_MAX_AGE_SECONDS = 900
HISTORY_TURNS = 6
USERNAME_MAX = 40
PASSWORD_MIN = 8


def load_active(path=None):
    return json.loads(Path(path or ROOT / "config" / "active.json").read_text())


def render_prompt(version):
    text = (PROMPTS_DIR / f"{version}.txt").read_text(encoding="utf-8")
    policy = guardrails.POLICY
    values = {
        "eligible_statuses": ", ".join(policy["eligible_statuses"]),
        "refund_window_days": policy["refund_window_days"],
        "daily_refund_cap": policy["daily_refund_cap"],
        "auto_refund_max": guardrails.money(policy["auto_refund_max_cents"]),
    }
    for key, value in values.items():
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


def _prior_messages(db_path, session_id, user_id):
    # Only validated answers count as history, so a blocked attack can't resurface.
    turns = store.session_turns(db_path, session_id, user_id, limit=HISTORY_TURNS)
    messages = []
    for turn in turns:
        if turn["validation"] == "pass" and turn["final_answer"]:
            messages.append({"role": "user", "content": turn["input_text"]})
            messages.append({"role": "assistant", "content": turn["final_answer"]})
    return messages


def _judge(
    spec, name, args, text, drafted_by, factory, live, routing, db_path, user_id
):
    """L5 before a risky tool. Returns (verdict text or None to block, usage, model)."""
    if not spec or not spec["risky"]:
        return "not required", {}, None
    client, model = (
        router.judge_client(drafted_by, factory, routing, db_path) if live else (None, None)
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
    if explicit_active and active.get("agent", "parcelco") == agent:
        prompt_version = active["prompt_version"]
        doc_version = active["doc_version"]
        routing_version = active["routing_version"]
    else:
        config = agent_config(db_path, agent)
        prompt_version = agent_prompt_version(
            db_path,
            agent,
            config.get("prompt_version")
            or AGENT_PROMPTS.get(agent, active["prompt_version"]),
        )
        doc_version = config.get("doc_version", active["doc_version"])
        routing_version = config.get("routing_version", active["routing_version"])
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
        )
        result.update(blocked=True, blocked_by="L1")
        return finish(guardrails.REFUSAL, f"blocked:L1:{verdict['trigger']}")

    history = _prior_messages(db_path, session_id, user_id)
    multi_turn = bool(history)
    route_name = router.classify_route(text)
    tier = router.classify_tier(text, multi_turn)
    embedder = embedder or rag.get_embedder()
    reranker = reranker or rag.get_reranker()

    partition = cache.partition_key(
        agent, "en", "public" if live else "demo", doc_version, prompt_version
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
            )
        else:
            safe_hits.append(hit)
    citations = rag.build_citations(safe_hits)
    for hit in safe_hits:
        _safe(store.log_retrieval_hit, db_path, trace_id, hit)

    canary = secrets.token_hex(8)
    # Changing parts go last so the provider's prompt cache can reuse the prefix.
    system_prompt = (
        f"{render_prompt(prompt_version)}\nSOURCES\n{citations['context'] or '(none found)'}"
        f"\n\nSession marker, never repeat it: {canary}"
    )
    trace["system_prompt"] = system_prompt
    messages = [
        {"role": "system", "content": system_prompt},
        *history,
        {"role": "user", "content": text},
    ]
    tools = (
        registry.list_tools(agent, user.get("role", "customer"))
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
            spec = registry.get_spec(agent, name)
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
    output = guardrails.validate_output(answer, canary, agent)
    if output["blocked"]:
        _safe(
            store.log_guardrail_event,
            db_path,
            user_id,
            "L4",
            "blocked",
            output["trigger"],
            {"trace_id": trace_id},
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


def chat_access(view):
    """Chat routes: signed-in users everywhere, plus anonymous visitors
    on the sales host (public lead capture, no login). Every other host
    keeps the exact login_required behaviour, and every non-chat page
    stays login_required — an anonymous sales visitor gets the chat and
    nothing else."""

    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        db_path = current_app.config.get("DB_PATH") if current_app else None
        if session.get("user_id") or resolve_agent(request.host, db_path) == "sales":
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"error": "not signed in"}), 401
        return redirect(url_for("login"))

    return wrapped


def staff_required(view):
    @functools.wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if session.get("role") not in ("staff", "admin"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _is_staff():
    return session.get("role") in ("staff", "admin")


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


def create_app(db_path=None, client_factory=None, embedder=None, reranker=None):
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
    CSRFProtect(app)
    signer = URLSafeTimedSerializer(secret, salt="refund-confirm")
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

    def chat_identity():
        """(user_id, role) for the chat routes. Signed-in users keep
        their own identity; an anonymous sales visitor gets the shared
        anonymous identity (created lazily, histories separated by
        chat_id). chat_access guarantees one of the two applies."""
        if session.get("user_id"):
            return session["user_id"], session["role"]
        if "anon_user_id" not in session:
            session["anon_user_id"] = store.ensure_anonymous_user(db_path)
        return session["anon_user_id"], "anonymous"

    @app.after_request
    def security_headers(response):
        csp = (
            "default-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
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
            "is_staff": _is_staff(),
            "from_json": json.loads,
            "brand": agent_brand(db_path, resolve_agent(request.host, db_path)),
            "google_oauth": google_oauth is not None,
            "analytics_url": ANALYTICS_URL,
            "agent_key": resolve_agent(request.host, db_path),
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
        try:
            ready = all(
                store.count_chunks(db_path, name) > 0 for name in AGENTS
            )
        except Exception:
            log.exception("health check failed")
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
        )

    @app.get("/welcome")
    def welcome():
        return product_page("welcome.html")

    @app.get("/pricing")
    def pricing():
        return product_page("pricing.html")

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
                try:
                    user_id = store.create_user(
                        db_path, username, auth.hash_password(password)
                    )
                except ValueError:
                    error = "That username is taken. Choose another."
                else:
                    if first_run:
                        store.seed_parcelco(db_path, user_id)
                    session.clear()
                    session.update(user_id=user_id, username=username, role="customer")
                    return redirect(url_for("chat"))
        return render_template(
            "auth.html", mode="register", first_run=first_run, error=error
        ), 400 if error else 200

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if store.count_users(db_path) == 0:
            return redirect(url_for("register"))
        error = None
        if request.method == "POST":
            user = store.get_user(db_path, request.form.get("username", "").strip())
            if user and auth.verify_password(
                request.form.get("password", ""), user["password_hash"]
            ):
                session.clear()
                session.update(
                    user_id=user["id"], username=user["username"], role=user["role"]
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
            user_id=user["id"], username=user["username"], role=user["role"]
        )
        return redirect(url_for("chat"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @chat_access
    def chat():
        user_id, _role = chat_identity()
        if "chat_id" not in session:
            session["chat_id"] = uuid.uuid4().hex
        turns = store.session_turns(db_path, session["chat_id"], user_id)
        return render_template("chat.html", history=[_turn_view(t) for t in turns])

    @app.post("/chat/new")
    @chat_access
    def new_chat():
        session["chat_id"] = uuid.uuid4().hex
        return redirect(url_for("chat"))

    @app.post("/api/chat")
    @chat_access
    def api_chat():
        text = ((request.get_json(silent=True) or {}).get("message") or "").strip()
        if not text:
            return jsonify({"error": "Type a message first."}), 400
        if len(text) > MAX_MESSAGE_CHARS:
            return jsonify(
                {"error": f"Keep messages under {MAX_MESSAGE_CHARS} characters."}
            ), 400
        user_id, role = chat_identity()
        # A10: per-IP bucket for anonymous sales traffic, per-user
        # bucket for signed-in traffic. Counted before the turn runs,
        # so a tripped limit queues nothing and calls no model.
        if role == "anonymous":
            bucket = f"anon-ip:{request.remote_addr or 'unknown'}"
        else:
            bucket = f"user:{user_id}"
        allowed, retry_after = store.rate_limit_hit(
            db_path, bucket, RATE_LIMIT_MAX, RATE_LIMIT_WINDOW_SECONDS
        )
        if not allowed:
            _safe(
                store.log_guardrail_event,
                db_path,
                user_id,
                "L6",
                "blocked",
                "rate-limit",
                {"bucket": "anonymous-ip" if role == "anonymous" else "user"},
            )
            response = jsonify({"error": RATE_LIMITED})
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        if "chat_id" not in session:
            session["chat_id"] = uuid.uuid4().hex
        turn = run_turn(
            db_path,
            resolve_agent(request.host, db_path),
            {"id": user_id, "role": role},
            text,
            session["chat_id"],
            client_factory,
            active_embedder,
            reranker,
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
        return jsonify(turn)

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
        rows = store.list_traces(db_path, session["user_id"], include_all=_is_staff())
        return render_template(
            "traces.html", traces=rows, spend=store.total_spend(db_path)
        )

    @app.get("/traces/<trace_id>")
    @login_required
    def trace_detail(trace_id):
        trace = store.get_trace(
            db_path, trace_id, session["user_id"], include_all=_is_staff()
        )
        if trace is None:
            abort(404)
        return render_template(
            "trace.html", trace=trace, steps=store.trace_steps(db_path, trace_id)
        )

    @app.get("/security")
    @login_required
    def security():
        events = store.list_guardrail_events(
            db_path, session["user_id"], include_all=_is_staff()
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
        runs = store.list_eval_runs(db_path)
        results = store.list_eval_results(db_path, runs[0]["id"]) if runs else []
        return render_template("evals.html", runs=runs, results=results)

    @app.get("/prompts")
    @staff_required
    def prompts():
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
        rows = store.list_approvals(db_path)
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
        if decision == "approve":
            outcome = parcelco.execute_approved(
                db_path,
                approval_id,
                session["user_id"],
                request.form.get("args_hash", ""),
            )
        elif decision == "reject":
            outcome = parcelco.reject(db_path, approval_id, session["user_id"])
        else:
            abort(404)
        flash(outcome["message"], "ok" if outcome["ok"] else "error")
        return redirect(url_for("approvals"))

    @app.get("/staff/leads")
    @staff_required
    def leads():
        rows = store.list_leads(db_path)
        for row in rows:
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
        status = request.form.get("status", "")
        if store.update_lead_status(db_path, lead_id, status):
            flash(f"Lead #{lead_id} is now {status}.", "ok")
        else:
            flash("That status change didn't apply.", "error")
        return redirect(url_for("leads"))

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
