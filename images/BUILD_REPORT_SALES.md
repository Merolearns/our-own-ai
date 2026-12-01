# BUILD REPORT — Merolearns Studio sales agent (agent 3), Dec 1, 2026

Builder: subagent, per `BUILD_BRIEF_SALES.md`. Parent verifies, pushes,
and deploys — nothing here was pushed and the deploy workflow was not
run. Parcelco is live in production; Scoopy is built and awaiting its
deploy verification. Both agents' suites, eval gates, and smoke
sections are unchanged by this build (verified below).

## What was built

One process now serves three agents; the Host header picks the agent
(`app.resolve_agent`): `agents.40.160.149.104.nip.io` -> parcelco,
`scoopy.40.160.149.104.nip.io` -> scoopy,
`sales.40.160.149.104.nip.io` -> sales, anything else -> parcelco.
No second container, same reasoning as agent 2.

The sales chat is the platform's first anonymous surface: no login on
the sales host (`app.chat_access`), because a login wall kills lead
capture. Anonymous turns run as a lazily created shared identity
(`store.ensure_anonymous_user`, username `anonymous`, empty password
hash that can never sign in); `count_users` excludes it so first-run
setup is unaffected. Every other page on every host still requires a
signed-in user, and the other two hosts keep their login behaviour
unchanged (tested).

| File | What it does |
|---|---|
| `config/prompts/sales.v1.txt` | System prompt, grounded in `data/sales/` only. States the business-identity-only hard rule, the free-mockup / never-a-client rule, the pricing qualifier on every price mention, the deflect list (tier contents, payment terms, receptionist price), the qualification questions, the pipeline (capture -> score -> intro-call link -> human proposal -> follow-up until yes/no), and the two allowed links (demo library, Cal.com). |
| `config/sales.json` | Agent config for eval runs (`--config config/sales.json`). |
| `tools/sales.py` | The two tools (see justifications below) + deterministic lead scoring. |
| `tools/registry.py` | `REGISTRY["sales"]` + allow-list: both tools for anonymous/customer/staff/admin. |
| `store.py` | `leads` table (qualification fields, contact fields, score + band + reasons, matched demo, `status NOT NULL DEFAULT 'new'`), `rate_limit_events` table, PII-key redaction in structured tool-call args, anonymous identity, lead CRUD + validated status transitions, sliding-window `rate_limit_hit`. |
| `app.py` | Third host, per-agent branding, `chat_access` (anonymous on the sales host), A10 rate limiting on `/api/chat`, staff lead queue routes (`/staff/leads`), ProxyFix x_for for the real client IP, L4 called with the agent. |
| `guardrails.py` | Sales-only L4 output checks: personal-name leak pattern, generic street-address pattern, price figure without "intro call" in the answer. Other agents unchanged. |
| `llm.py` | DemoClient sales path (greeting, identity, client-claim correction, deflect specifics, pricing with qualifier, demo lookup, lead capture with field extraction, qualification questions, booking link) + quoter fixes (paragraph-aware sentence splitting, wrap-whitespace collapse) that keep Parcelco/Scoopy at 25/25. |
| `templates/leads.html`, `templates/chat.html`, `templates/base.html` | Staff lead queue (open new/contacted, closed yes/no, status buttons), sales starter questions, staff Leads nav link. |
| `evals/sales/cases.jsonl` | 25 cases: 10 FAQ, 6 tool, 4 refusal, 3 edge, 2 tone, all as the anonymous role. |
| `evals/baselines/sales.json` | First green baseline (25/25, demo mode, Dec 1, 2026). |
| `tests/test_sales_tools.py`, `tests/test_access_eval.py` | Tools, scoring, PII handling, lifecycle, L4 blocks, anonymous HTTP, staff queue, eval subset; A8/A9 promoted to the sales surface, A10 un-skipped (HTTP probe + window expiry). |
| `deploy/caddy-snippet`, `deploy/CHECKLIST.md` | Third Caddy block (same container, same port), §4c + §5c parent steps. |
| `deploy/smoke-test.py` | Sales section (anonymous client, own cookie jar): branding, pricing qualifier + instant-reply timing, identity, demo disclaimer, lead capture, A10 probe. |
| `docs/architecture.md`, `docs/evals.md`, `README.md` | Agent 3, anonymous access, A10, sales eval set. |
| `data/sales/README.md` | Dec 1 re-verification note (below). Facts unchanged. |

## Tool justifications

The studio has no booking, payment, or quoting backend the agent may
touch, so the tool set is deliberately two tools:

- **`capture_lead` (main tool, side effect, not risky).** Stores a
  lead from whatever the prospect has shared: business type, city,
  has-website, goal, timeline, contact name/phone/email. Partial leads
  are stored (a partial lead beats a dropped one) with the missing
  fields reported so the agent can ask for them. Malformed contact
  details (email shape, phone digit count) are refused with nothing
  stored. Every lead is scored deterministically (below) and stored
  with status `new` — a lead without a status cannot exist.
- **`lookup_demo` (read-only).** Matches city + business type against
  `data/sales/demo-sites.md` (parsed at call time, so the data file
  stays the single source of truth): matched region, approximate region
  and type counts (flagged approximate), up to three example demo
  names, the demo-library and booking links, and always the disclaimer
  "free concept mockup, not a client". No region match returns a
  fresh-demo offer for the prospect's own business instead of a wrong
  match.
- **NOT built:** booking, payment, quote. Booking is the Cal.com
  intro-call page — the agent links it and never books. Prices are
  given-not-verified and are only ever quoted with the "confirmed on
  the intro call" qualifier; proposals happen with a human on the
  call. There is no follow-up sender: staff work the queue by phone
  until yes/no, which is the pipeline the brief specifies.

## Lead scoring (deterministic, stored with the lead)

0-100, every point carries a reason string stored in
`score_reasons_json`: business type known +15 (recognised type +10
more), city +15 (in a served region +10 more), no website +20 (has
website +10), goal +10 (concrete goal +5 more), timeline urgent +20 /
near +12 / stated +8 / exploring +5, phone +10, email +10, contact
name +5. Bands: hot >= 70, warm >= 40, cold < 40. Same input, same
score, always (tested). The score is staff-only: it is in the tool
result for staff/tests and never shown to the prospect.

## PII handling

Contact name/phone/email live only in the `leads` table (the system of
record staff work from). Structured tool-call arguments redact PII
keys (`name`, `phone`, `email`, `contact_*`) to `[redacted]` before
storage, free-text fields are scrubbed by the existing redactor, the
agent never echoes contact details back to the prospect (eval cases
assert this), and the A10 guardrail event records the bucket kind
only, never the IP address. The owner's personal name and home address
are not in the prompt, the corpus, the code, or the tests (tests check
for their absence via surname/address patterns, never by embedding
the real address).

## A10 rate limiting (REVIEW.md S4, built in this build)

`/api/chat` allows 20 requests per 5 minutes per bucket: anonymous by
client IP (Caddy's X-Forwarded-For, trusted via ProxyFix x_for=1),
signed-in by user id. A tripped limit returns HTTP 429 with
`Retry-After` and a try-again-later message, and records an L6
guardrail event. Counters are sliding-window rows in SQLite
(`rate_limit_events`); blocked requests are not recorded, so a client
cannot extend its own lockout, and other IPs are unaffected. The
previously skipped A10 test is un-skipped and rewritten against the
real behaviour (HTTP probe: 20 pass, 21st is 429, other IP passes,
plus a window-expiry unit test). The full suite now runs with zero
skips.

## Data re-verification (Dec 1, 2026, firsthand)

Both sales sources were re-read. **No figure changed.**

- Demo index (merolearns.github.io/demo-sites): disclaimer matches
  `demo-sites.md` word for word. The Miami / South Florida block
  re-counts to exactly 58 entries. The text fetch truncated mid-Tampa
  block (~108 entries visible), so the 327 total and the other region
  tallies could not be fully re-counted and stay as approximate Nov 8
  counts — flagged, not changed. The index shows Tampa-area cities
  beyond the examples named in the data (Palm Harbor, Bradenton,
  Dunedin, New Port Richey); the region city lists are examples.
- Cal.com intro-call page: title and description match
  `intro-call.md`. Availability slots render by script and were not
  visible in the text fetch; the booking page remains the source of
  truth. The page shows a personal host name — expected; the agent
  links the page and never repeats the name.
- The [VERIFY] list is unchanged: care-plan tier contents, payment
  terms, receptionist pricing, whether the price figures are current
  or published, exact demo counts, Cal.com calendar sync.

## Verification (all firsthand, Dec 1, 2026)

- **Full suite: 381 passed, 0 skipped** (was 345 passed + 1 skipped;
  +36 new sales/A10 tests, A10 skip removed). Ruff clean on touched
  files under the CI gate (`--select F`); the gate was not widened.
- **Sales eval gate: 25/25 (pass rate 1.0, delta 0.0, no hard
  blockers), three consecutive runs** at temp 0
  (`.venv/bin/python -m tools.eval_run --agent sales --config config/sales.json`).
- **Parcelco gate re-run: 25/25. Scoopy gate re-run: 25/25.** No
  regression from the shared changes (quoter sentence splitting,
  PII redaction, count_users, ProxyFix x_for).
- **Local smoke (gunicorn on 127.0.0.1:8001, demo mode, BM25-only
  embedder): all 16 checks passed**, including the five existing
  Parcelco/Scoopy sections and the new sales section. Instant reply
  measured at **0.04s** (bar: <60s). The A10 probe passed (20 x 200,
  21st 429, other IP 200). The smoke lead landed in the database as
  barbershop / Costa Mesa, score 95 (hot), status `new`.

## Deliberately not built

- **No booking/payment/quote tools** — no backend; Cal.com link only
  (above).
- **No follow-up sender / CRM sync** — the brief's pipeline ends at
  staff working the queue until yes/no; an email/SMS sender is a
  separate product decision, and sending outreach is out of scope for
  the agent.
- **No CAPTCHA / bot wall** — A10 rate limiting is the specified
  control; add a challenge only if live abuse shows the limit is not
  enough.
- **No sales Google OAuth** — prospects are anonymous by design; staff
  use the existing accounts.
- **Live-LLM sales path untested end to end** — same standing gap as
  the other agents: no DeepSeek/Gemini keys are set, so verification
  is demo-mode (deterministic stand-in) plus prompt review. The sales
  L4 checks (name leak, address, price-without-qualifier) are
  model-independent and tested directly.

## Parent steps (deploy)

1. Push (git-data API script) and dispatch the deploy workflow.
2. Add the `sales.*` Caddy block per `deploy/CHECKLIST.md` §4c
   (append, validate, reload only on exit 0).
3. Verify firsthand at https://sales.40.160.149.104.nip.io/ :
   healthz, anonymous chat (no login redirect), pricing qualifier,
   identity answer; screenshot `images/15-sales-live.png`.
4. Work captured leads at `/staff/leads`; nothing else to configure
   (no new secrets, no OAuth client).
