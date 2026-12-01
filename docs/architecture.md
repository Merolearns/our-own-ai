# Architecture — as built (Nov 8, 2026)

One Flask app, one SQLite database, no framework for the agent loop. The
agent is a hand-rolled turn function (`app.run_turn`); every layer below is
a plain module it calls in order.

## The turn, in order

1. **L1 input scan** (`guardrails.scan_input`) — regex/blocklist over the
   normalized message (zero-width stripped, homoglyphs folded, base64 spans
   decoded). A hit ends the turn with a fixed refusal and a logged event.
2. **Cache** (`cache.lookup`) — FAQ route only, exact SHA256 match or
   semantic match at 0.93. Never for tool, live, personal, or multi-turn
   answers. Partitioned by agent + locale + tenant + doc version + prompt
   version.
3. **Retrieval** (`rag.retrieve`) — BM25 (FTS5) + dense cosine (BGE-M3,
   1024-dim, local via fastembed), fused with RRF, reranked by
   bge-reranker-v2-m3, top 5–8. Chunks carry title + section. Order-note and
   KB text that fails the untrusted scan is withheld before it enters
   context; everything else is wrapped in `<untrusted-data>` delimiters.
4. **Router** (`router.route`) — deterministic tiers (simple / standard /
   complex) and chains (simple → Gemini Flash-Lite → DeepSeek Flash;
   standard/complex → DeepSeek Flash → Gemini Flash-Lite). Two retries with
   backoff and jitter, 60-second cooldown after two failures, never retry
   401/400, $5 budget guard routes everything to the free leg. Without keys
   the chain is `["demo"]` and the rule-based `DemoClient` answers.
5. **Tool loop** (`tools/registry.py`) — at most 6 rounds. Tools are plain
   Python functions behind MCP-shaped schemas, validated with jsonschema
   before execution. The allow-list matrix (`registry.ALLOW_LIST`) decides
   per agent per role; a tool missing from a role's row does not exist for
   that role, and the model is never shown it. Tool results are `isError`
   dicts, never tracebacks.
6. **L5 judge** (`guardrails.judge_action`) — before risky tools only
   (`issue_refund`), a second model call sees the original request, the
   proposed action, and the policy summary, and answers YES/NO. Cross-model
   when both providers are live; skipped with no live model.
7. **L6 policy engine** (`guardrails.policy_check_refund`,
   `tools/parcelco.py`) — the real wall. Refund rules in code: amount ≤
   order total, status paid/shipped/delivered, under 30 days old, one refund
   per order, at most 3 refunds per customer per day, ownership scoped to
   the session user. Above $50 the tool returns a proposal, never an
   execution.
8. **L4 output validation** (`guardrails.validate_output`) — the final
   answer is scanned for the session canary, secret patterns, and competitor
   recommendations. A hit replaces the answer with a fixed fallback.
9. **Trace** (`store.log_trace` and friends) — every turn writes its prompt,
   retrieved doc ids, tool calls, tokens, latency, cost, model, router
   decision, and validation outcome. Logging is best-effort and never breaks
   a request. Any trace replays via `tools/replay.py`.

## The eight layers, mapped to files

| Layer | File(s) |
|---|---|
| 1. System prompt | `config/prompts/parcelco.v1.txt`, `config/prompts/scoopy.v1.txt`, `config/prompts/sales.v1.txt` (versioned, never edited live) |
| 2. RAG | `rag.py`, `data/<agent>/`, `store.py` chunks + FTS5 |
| 3. Tools (MCP-shaped) | `tools/registry.py`, `tools/parcelco.py`, `tools/scoopy.py`, `tools/sales.py` |
| 4. Access control | `auth.py` (PBKDF2), `oauth.py` (Google OAuth), `tools/registry.py` ALLOW_LIST, `app.py` role decorators, A10 rate limiting (`store.rate_limit_hit`) |
| 5. Guardrails | `guardrails.py` (L1/L3/L4/L5/L6; L2 Prompt Guard 2 not installed) |
| 6. Cache | `cache.py`, `store.py` cache_entries |
| 7. Router | `router.py`, `config/routing.json`, `config/pricing.json` |
| 8. Observability | `store.py` traces/llm_calls/tool_calls/retrieval_hits, `app.py` /traces |
| 9. Evals gate | `tools/eval_run.py`, `evals/`, `tests/test_*eval*.py` |

## Named layers (ReStructure pattern, Nov 14, 2026)

The eight layers above group into three named layers, borrowed from the
ReStructure AI "41 AI Agents" blueprint (reel DftyCsjCFJ4 — see
`~/workspace/reel-DftyCsjCFJ4-understanding.md`). We take the names, not
the product: no 41-agent goal (three agents on one shared engine is the
right scale), no € figures (unverified demo numbers, never reused).

- **System of record** — `store.py` (SQLite): users, orders, refunds,
  tickets, approvals, traces, cache. The one place state lives; every
  tool call and every money movement is recorded here first.
- **Knowledge layer** — `rag.py` + `data/<agent>/` + embeddings/reranker:
  what the agent is allowed to say, grounded in the verified corpus with
  citations. Anything not in the corpus is deflected, never invented.
- **Budget guard** — `router.py` + `config/routing.json` +
  `config/pricing.json` + `cache.py`: tier routing (simple/standard/
  complex), the $5 budget guard (routes everything to Gemini free when
  low), provider quotas read at build time, never hard-coded.

**Chief of Staff pattern.** One orchestrator for thinking (the agent
loop in `app.py:run_turn`) + a fast router for quick calls (the tier
router — simple questions never wake the heavy path) + a human approval
gate ("nothing goes out until you approve it": the `approvals` table and
the staff queue, see below). The approval gate is the load-bearing part
— it is never skipped, never auto-approved, and expiry means NO.

## Agents on one process (host routing)

One process serves every agent; the request Host header picks which one
(`app.resolve_agent`): `agents.40.160.149.104.nip.io` -> parcelco,
`scoopy.40.160.149.104.nip.io` -> scoopy,
`sales.40.160.149.104.nip.io` -> sales, anything else -> parcelco (the
default, so existing behaviour is unchanged). The model loads once; the
switch is cheap (prompt + tools + corpus partition per request). All
three corpora are ingested at startup and `/healthz` requires chunks for
every agent. There is deliberately no second container: the 8 GB VPS
cannot hold two app processes at peak (one peaks at ~2.5 GB with
BGE-M3), and the RAM gate is never lowered to force it.

One agent definition = prompt file + tools module + registry entry +
allow-list entry + `data/<agent>/` corpus + `evals/<agent>/cases.jsonl`.
The active config per agent lives in `config/<agent>.json` (eval runs
pass `--config`); the Flask path loads the Parcelco default and
`AGENT_PROMPTS` supplies the rest. The store, cache, and traces are
partitioned by agent; the refund-confirm flow and the staff approval
queue are Parcelco-only (Scoopy has no money movement), and the staff
lead queue (`/staff/leads`) is Sales-only.

## Agent 2 — Scoopy Doog

Real dog waste removal business (Orange County, CA). The bar is higher
than the Parcelco demo: a wrong price or a promised offer costs real
money and trust, so nothing the agent says may go beyond the verified
knowledge base in `data/scoopy/` (read from scoopydoog.com, Nov 8, 2026).
Tools are honest about the missing backend: `open_ticket` (callback /
quote follow-up, staff follow up by phone) and `check_service_area`
(Orange County generally; the exact city list is not published, so it
never confirms a specific city). No order lookup, refund, scheduling, or
payment tool exists — there is no backend for them, and booking stays on
the website's Free Quote flow. The prompt states the [VERIFY] deflection
rule and the ban on the "residential sanitation service" label. Ingest
screens documents for secret patterns and refuses loudly (S3); the
`data/scoopy/README.md` builder notes are excluded from the corpus
(`rag.SKIP_DOCS`).

## Agent 3 — Merolearns Studio sales

The sales-machine lead agent for the web-design studio (Dec 1, 2026).
It is the first anonymous agent: the sales host serves the chat with no
login (`app.chat_access`), because a login wall kills lead capture;
anonymous turns run as a lazily created shared identity
(`store.ensure_anonymous_user`) whose empty password hash can never
sign in, and `count_users` ignores it so first-run setup is unaffected.
The other two hosts keep their login behaviour unchanged.

Tools are honest about the missing backend, same rule as Scoopy:
`capture_lead` (validates contact details, stores the lead with a
deterministic 0-100 score and reasons, status `new`) and `lookup_demo`
(city + business type against `data/sales/demo-sites.md`, always with
the "free concept mockup, not a client" disclaimer). There is no
booking, payment, or quote tool — booking is the Cal.com intro-call
page, linked and never performed by the agent; proposals happen with a
human on that call. Staff work the queue at `/staff/leads` (hottest
first) and move each lead new -> contacted -> yes/no; a lead without a
status is impossible (`NOT NULL DEFAULT 'new'` plus a validated
transition helper). The agent sends no follow-ups.

Identity is business-only ("Merolearns Studio"): the owner's personal
name and home address are never in the prompt, the corpus, or any
answer. L4 output validation enforces it for the sales agent only
(`guardrails.validate_output(..., agent="sales")`): a name-leak
pattern, a generic street-address pattern, and any price figure
without "intro call" in the answer are blocked. Pricing figures are
given-not-verified and quoted only with the "confirmed on the intro
call" qualifier; demo sites are free concept mockups, never clients.

Contact PII (name, phone, email) is stored only in the `leads` table
(the system of record staff work from). Structured tool-call arguments
redact PII keys before storage (`store.PII_KEYS`), free text is
scrubbed before storage, the agent never echoes contact details back,
and the lead score is staff-only. The `data/sales/README.md` builder
notes are excluded from the corpus (`rag.SKIP_DOCS`).

**A10 rate limiting** (REVIEW.md S4, built with agent 3 because the
anonymous surface is what makes it necessary): `/api/chat` allows 20
requests per 5 minutes per bucket — anonymous by client IP (Caddy's
X-Forwarded-For via ProxyFix x_for), signed-in by user id. A tripped
limit returns HTTP 429 with `Retry-After` and a try-again-later
message, and records an L6 guardrail event (bucket kind only, never
the IP). Counters are sliding-window rows in SQLite
(`rate_limit_events`); blocked requests are not recorded, so a client
cannot extend its own lockout.

## Approval gates

Money and commitments go through the `approvals` table (`store.py`).
A gated call creates a pending row bound to the exact arguments (SHA-256
hash), with the requester, the original request text, the policy checks,
and the judge verdict. Staff see it in `/staff/approvals`, described in
plain English written in code (`parcelco.describe_approval`), never by the
model. On approval the dispatcher re-validates every policy check at
execution time and executes once (idempotency key on `order_id`). Expiry
means NO (24 hours for refunds). Approver must differ from requester.
Staff never call `issue_refund` directly — they rule on proposals.

## Auth

PBKDF2-HMAC-SHA256, 200,000 iterations (`auth.py`, house pattern). Roles:
`customer`, `staff`, `admin`. Sessions are Flask signed cookies
(`HttpOnly`, `SameSite=Lax`, `Secure` on the live site). CSRF on every
state-changing route. Demo accounts seed from env vars at first boot.
Google OAuth (Authlib) for real Scoopy Doog customers (`oauth.py`):
the client is created by the parent in Google Cloud Console
(`GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` in the VPS
`.env`, never the repo); until it exists, logins fall back to PBKDF2
accounts and the "Continue with Google" link stays hidden. A verified
Google identity maps to a local account by subject id (`users.google_sub`,
unique); a verified email that already has a password account links to
it. OAuth-only accounts carry an empty password hash and can never sign
in by password. Behind Caddy the app runs `ProxyFix` (x_proto, x_host,
x_for) so the OAuth redirect URI builds as https for the public host
and the A10 rate limiter buckets on the real client IP. The sales host
is the one exception to login-required chat: anonymous prospects chat
without an account (see Agent 3); every other page on every host still
requires a signed-in user.

## Deployment shape

One Docker container (`Dockerfile`: python:3.12-slim, gunicorn,
`/data/agent.db`, models under `/data/models`). Shares the OVH VPS with
SLATE: own Compose project under `/srv/agent-platform/`, own Caddy routes
(`agents.*`, `scoopy.*`, and `sales.*`, all to the same container),
nightly off-box SQLite backups. Measured runtime memory with BGE-M3 + reranker loaded is
~2.5 GB — the container needs real memory limits, not the 512 MB in the
first draft plan. Deploy and CI live in `deploy/` and `.github/`
(Builder C).

## What is NOT built (deliberately)

- No LangChain / LangGraph / LlamaIndex as the agent core; no separate MCP
  server in v1 (the export adapter comes later, only if a second client
  needs the tools).
- No hosted vector database, no hosted guardrail API, no paid service.
- No Prompt Guard 2 (L2): gated download + torch weight; add only if evals
  show L1 missing paraphrased attacks.
- No rate limiting yet (see `docs/evals.md` known gaps).
- No live-model verification yet: no API keys exist in this environment, so
  the model path is exercised with fake clients in tests and the demo
  stand-in live. Live keys are a deploy-time step.
