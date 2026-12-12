# Our Own AI — Product Plan (Dec 11, 2026)

Owner order: develop into a professional, sellable product with
real users. Truthful claims only: no invented users or revenue.
Money over $5 needs the owner's word each time.

## Audit — current state (verified firsthand Dec 11, 2026)

Live: all three agents answer 200 in ~1.3s (agents / scoopy /
sales on nip.io). Repo Merolearns/our-own-ai; ~4,300 lines of
Python across app/auth/cache/guardrails/llm/oauth/rag/router/
store; 298 test functions in 15 files (386 tests with
parametrization at last full run, Dec 4); eval baselines 25/25
for each agent.

### What is real

- Live model path: DeepSeek + Gemini behind a cost-aware router
  with a budget guard; demo mode only when no keys are set.
- RAG over per-agent documents with citations; hybrid retrieval
  (FTS5 BM25 + dense + reranker).
- Tools with server-side policy: order lookup, refunds under a
  coded policy with staff-approval proposals, tickets, lead
  capture with deterministic scoring, demo lookup.
- Guardrails: input blocklist + normalization, untrusted-data
  delimiters, output validation, cross-model judge on risky
  actions, policy engine. Injection in order notes is blocked.
- Auth: PBKDF2 accounts, lockout, CSRF, RBAC
  (customer/staff/admin + anonymous sales), Google OAuth code
  built (hidden until configured).
- Staff surfaces: lead queue, approvals, traces, evals,
  security pages. Every turn traced with tokens and cost.
- Operations: deploy pipeline with 19-check smoke test, nightly
  backups to R2, two independent external uptime checks every
  10 min, consent-gated self-hosted analytics, CWV measured
  (Performance 100, LCP ~0.25s, CLS 0), Launch Readiness Gate
  passed Dec 4.

### What is demo / missing for a sellable product

- Parcelco is fictional (showcase). Scoopy is a real business
  but the agent has no real users: it is not linked from
  scoopydoog.com. The sales agent is live with a real offer but
  no traffic path drives prospects to it.
- Agents are hardcoded (host map + config files + data folders).
  There is no multi-tenancy: a new business cannot sign up and
  configure its own agent.
- No landing page, no pricing page, no billing, no legal pages
  (privacy/terms), nip.io addresses instead of custom domains.
- No embeddable widget for customer websites.
- Backup restore drill not yet evidenced; no error tracking
  wired into the app; no load test on record.

## Product definition

A hosted AI agent platform for local service businesses, built
on the two proven templates:

1. **Support agent** (Scoopy template): answers pricing/service
   questions from the business's own facts, takes callback and
   quote requests into a staff inbox.
2. **Lead agent** (Sales template): qualifies prospects, shows
   proof, captures and scores leads, links booking.

A business signs up, enters its facts (services, prices, area,
hours, policies), and gets a hosted chat page plus an embeddable
widget for its website. Staff get one inbox for tickets, leads,
and approvals. Parcelco stays the public showcase.

## Tracks

### Track 1 — Productize (multi-tenant core)
- Tenant model in SQLite: business, agent config (prompt
  template + facts), documents, staff users; host/subdomain
  routing by tenant with the three existing agents migrated as
  tenants 1-3 (behavior unchanged, eval gates stay green).
- Signup + onboarding flow: account, business facts form,
  document ingest with the existing secret screen, instant
  preview chat, publish.
- Embeddable widget: one script tag, iframe chat, consent-gated
  analytics carried over.
- Per-tenant rate limits, budget guard, and trace isolation.

### Track 2 — Real users
- Landing page + pricing page (honest pricing, one CTA,
  consent-gated analytics, CWV budgets).
- Scoopy: link the agent from scoopydoog.com (chat button /
  support page) so real customers use it; measure real
  conversations and tickets.
- Sales: route demo-site visitors to the sales agent; measure
  captured leads in the staff queue.
- First external businesses: onboard through the sales-machine
  pipeline (demo first, agent as the upsell).

### Track 3 — Polish and trust
- Custom domains (packet ready: support.scoopydoog.com free;
  merolearnsstudio.com + parcelco-demo.com $11.17/yr each —
  owner's word required).
- Legal pages: privacy policy, terms, data-deletion path;
  Launch Legal Gate items for the product surface.
- Billing design first (plans, trial, usage caps); Stripe
  account + live keys need the owner's word. No charge path
  ships before the $1 live test payment passes.

### Track 4 — Reliability
- Backup restore drill with evidence; error tracking wired in
  (Sentry account exists); load test at realistic concurrency;
  status visibility from the existing uptime checks.

### Track 5 — Launch gates
- Launch Legal 20/20 + Launch Readiness 17/17 on the product
  surface with firsthand evidence per item, then launch:
  pricing live, signup open, first paying businesses.

## Money gates (owner's word, each time)

- Domains: $22.34/yr for both .coms (packet ready).
- Stripe: account creation + any live billing.
- Any paid tier, ads, or tool over $5.
- LLM usage stays inside the existing budget guard until
  revenue covers it.

## Valuation honesty

Owner correction Dec 11, 2026: the target is millions — a
business that can plausibly reach seven-figure value, not
$100k. Millions is the target, never a claim until revenue and
users prove it. Scale math at launch pricing (Support $79/mo,
Lead $149/mo, blended ~$115/mo): $1M ARR needs roughly 725
paying businesses; $100k ARR needs roughly 73. The wedge is
local service businesses reached through the sales-machine
pipeline (free demo first, agent as the recurring-revenue
layer); expansion comes from multiple agents per business,
the embeddable widget on every client site, and vertical
templates. What makes it acquisition-ready: paying businesses,
retained usage, clean multi-tenancy, and the moat already
built (guardrails, evals gate, policy engine, traces). Every
milestone report states real users, real leads, and real
revenue only.
