# Our Own AI — Multi-Tenant Design (Dec 11, 2026)

Status: DESIGN ONLY. No code ships from this doc until each step
in §8 passes its verification (tests + eval gates 25/25 x3 +
deploy smoke). Companion: `docs/product-plan.md` (Track 1).

## 0. Where we start (verified in code, Dec 11, 2026)

- One Flask process serves three agents. `app.resolve_agent(host)`
  maps Host → agent slug via the hardcoded `HOST_AGENTS` dict;
  every unknown host falls back to `parcelco`.
- Agent identity is already a string slug (`parcelco` / `scoopy` /
  `sales`) threaded through the whole engine: `chunks.agent_id`,
  `traces.agent_id`, `cache_entries.agent_id`, `leads.agent_id`,
  `bookings.agent_id`, `approvals.agent`, cache partition key,
  tool registry key, prompt map (`AGENT_PROMPTS`), brand map
  (`AGENT_BRANDS`). This is the single most valuable accident in
  the codebase: **multi-tenancy is mostly "make the slug come
  from the database instead of three dicts."**
- What is hardcoded today: `HOST_AGENTS`, `AGENTS`, `AGENT_PROMPTS`,
  `AGENT_BRANDS`, `tools/registry.REGISTRY` + `ALLOW_LIST`,
  `config/{active,scoopy,sales}.json`, prompt files in
  `config/prompts/`, corpora in `data/<agent>/*.md` ingested at
  startup (`rag.ensure_ingested` per agent in `create_app`),
  favicons in `static/icons/<agent>.ico`, chat starters in
  `templates/chat.html` picked by brand id.
- Auth: global `users` table (username unique, PBKDF2, `role` in
  customer/staff/admin/anonymous, `google_sub`). Staff surfaces
  (`/staff/leads`, `/staff/approvals`, `/traces`, `/security`,
  `/evals`, `/prompts`) are global: any staff login sees every
  agent's data. `list_leads`, `list_approvals`, `list_traces`
  (staff = `include_all`) have no agent filter.
- Known scoping gaps the design must close:
  - `tickets` has **no `agent_id`** — a Scoopy callback ticket and
    a Parcelco ticket are indistinguishable except by user.
  - `session_turns` scopes history by `(session_id, user_id)`
    only — the same signed-in user on two agent hosts with a
    reused session id would share history across agents.
  - Cache partition passes `"public"`/`"demo"` as the tenant
    component (`app.run_turn`), not the agent — partitions are
    separated by the leading agent component today, but the
    tenant slot is wasted and must become the tenant/agent slug.
  - Budget guard is global: `router.route` compares
    `store.total_spend(db)` (all traces, all time) to
    `budget_cap_usd` ($5). One tenant can exhaust everyone.
  - Rate-limit buckets are `anon-ip:<ip>` / `user:<id>` — not
    tenant-scoped; one tenant's flood locks a user out everywhere.
  - `/healthz` requires chunks > 0 for **all** agents in the
    hardcoded tuple; a draft tenant with no documents would take
    the whole platform's health check down.
  - No email sending exists anywhere (verified Dec 4,
    `docs/mail-auth.md`). Signup verification and password reset
    are blocked on a mail decision — see §9.

## 1. Tenant model

### 1.1 Concepts

- **Tenant** = one business (the paying customer). Owns agents,
  staff memberships, documents, leads, tickets, usage.
- **Agent** = one configured assistant belonging to a tenant,
  built from a **template**: `support` (Scoopy), `lead` (Sales),
  `showcase` (Parcelco, platform-owned, never sold). Schema
  allows several agents per tenant; the v1 UI offers one.
- **Agent slug** stays the engine's partition key everywhere it
  already is. Slugs are globally unique, immutable once
  published, `[a-z0-9-]{3,40}`, reserved words blocked
  (`www`, `api`, `admin`, `staff`, `login`, the three existing
  slugs, …). Existing slugs `parcelco`/`scoopy`/`sales` become
  the first three agent rows unchanged — no data rewrite.

### 1.2 New tables (additive; SQLite, same DB file)

```sql
CREATE TABLE tenants (
    id INTEGER PRIMARY KEY,
    slug TEXT UNIQUE NOT NULL,          -- business slug, URL-safe
    name TEXT NOT NULL,                 -- display name
    status TEXT NOT NULL DEFAULT 'active',  -- active|suspended|deleted
    plan TEXT NOT NULL DEFAULT 'trial',     -- trial|starter|pro (billing later)
    monthly_budget_usd REAL NOT NULL DEFAULT 5.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE agents (
    id TEXT PRIMARY KEY,                -- slug; the engine partition key
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    template TEXT NOT NULL,             -- support|lead|showcase
    status TEXT NOT NULL DEFAULT 'draft',   -- draft|published|paused
    prompt_version TEXT NOT NULL,       -- e.g. support.v1 (template prompt)
    doc_version INTEGER NOT NULL DEFAULT 1, -- bumps on every publish
    routing_version INTEGER NOT NULL DEFAULT 1,
    brand_json TEXT NOT NULL DEFAULT '{}',  -- name/title/line/sub/headings/
                                            -- composer copy/starters/icon
    config_json TEXT NOT NULL DEFAULT '{}', -- template settings: booking_url,
                                            -- service_area, quote_url,
                                            -- anonymous_chat (bool),
                                            -- allowed_origins (widget),
                                            -- greeting, tone
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_agents_tenant ON agents(tenant_id);

CREATE TABLE tenant_domains (
    host TEXT PRIMARY KEY,              -- lowercased, no port
    agent_id TEXT NOT NULL REFERENCES agents(id),
    kind TEXT NOT NULL,                 -- platform|custom|legacy
    verified_at TEXT,                   -- custom domains only
    created_at TEXT NOT NULL
);

CREATE TABLE memberships (
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    role TEXT NOT NULL,                 -- owner|staff
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    doc_id TEXT NOT NULL,               -- filename-style id, e.g. pricing.md
    title TEXT NOT NULL,
    source TEXT NOT NULL,               -- form|upload|seed
    markdown TEXT NOT NULL,
    content_hash TEXT NOT NULL,         -- sha256; ingest diffing
    updated_at TEXT NOT NULL,
    UNIQUE (agent_id, doc_id)
);

CREATE TABLE usage_monthly (
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    month TEXT NOT NULL,                -- YYYY-MM (UTC)
    turns INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, month)
);
```

`brand_json` replaces `AGENT_BRANDS[slug]` one-for-one (same
keys: `name`, `title`, `line`, `sub`, `chat_heading`,
`composer_label`, `composer_placeholder`, `login_heading`,
`first_run_note`, plus `starters` moved out of `chat.html`).
`config_json` replaces `config/<agent>.json` and carries the
template settings that are today implicit in tool code (Scoopy's
Free Quote link, Sales' Cal.com link + demo library, anonymous
chat on/off).

### 1.3 Changes to existing tables (additive columns + backfill)

| Table | Change | Backfill |
|---|---|---|
| `users` | `tenant_id INTEGER` (home tenant for customer accounts created on a tenant host; NULL = platform account), `email TEXT` (unique where present; needed for signup/reset), keep global `role` for platform staff/admin only | existing rows NULL |
| `tickets` | `agent_id TEXT` + index | Parcelco tickets (order_id NOT NULL) → `parcelco`; the rest → `scoopy` (only other ticket source); verify counts before/after |
| `chunks` | `document_id INTEGER` (nullable; seed chunks keep NULL until first re-ingest from `documents`) | NULL |
| `traces` | index `(agent_id, created_at)`; `session_turns` gains agent filter (query change, no column) | — |
| `guardrail_events` | `agent_id TEXT` (rate-limit/L1/L4 events become attributable) | NULL = platform |
| `eval_runs` | already has `agent_id`; template suites keyed by template (see §2.3) | — |
| `orders`, `refunds` | none — Parcelco-only, tenant 1 showcase; generic tenants get no order tools | — |
| `leads`, `bookings`, `approvals`, `cache_entries` | none — `agent_id`/`agent` already present; queries gain the filter | — |

Foreign keys: SQLite FK enforcement is off by default and the
current schema declares none. Keep that posture (declare
`REFERENCES` for documentation, enforce in `store.py` functions
with explicit tenant checks) rather than flipping
`PRAGMA foreign_keys` under a live database.

### 1.4 Identity and roles after the change

- **Platform roles** stay on `users.role`: `admin` (owner —
  sees everything), `staff` (platform support), `customer`,
  `anonymous`.
- **Tenant roles** live in `memberships`: `owner` (billing,
  settings, publish, staff invites) and `staff` (inbox:
  tickets/leads/approvals, traces for their agents).
- Every staff surface resolves *(user, agent)* first: the agent
  comes from the host (or an explicit agent switcher for
  multi-agent tenants), then access = platform admin/staff OR a
  membership on that agent's tenant. No membership → 404 (same
  "isn't yours to see" posture as the current 404 page), never a
  data-bearing 403.
- End customers: accounts created on a tenant host get
  `users.tenant_id` set and can only sign in on that tenant's
  hosts (plus platform hosts if they later become owners — the
  membership check, not the login, gates staff data). Username
  uniqueness stays global in v1 (simpler; revisit if collisions
  bite — see §9). Google OAuth: one platform OAuth client,
  callback per host as today; `google_sub` stays the link key.
- Anonymous chat becomes a per-agent setting
  (`config_json.anonymous_chat`), default **on** for `lead`,
  **off** for `support` — matching today's sales-only behavior.
  The shared anonymous identity becomes one per agent
  (`anonymous:<slug>` username) so histories and rate limits
  never mix.

### 1.5 Prompts and tools by template

- Prompt files become template prompts: `support.v1` (from
  `scoopy.v2`), `lead.v1` (from `sales.v2`), `showcase` keeps
  `parcelco.v1` verbatim. Tenant facts are injected as rendered
  variables (business name, area, hours, booking/quote URLs,
  identity rules) the same way `render_prompt` already injects
  refund-policy values. Tenants may edit greeting/tone strings
  in `config_json`; they may **not** edit the system prompt —
  guardrail and identity rules are platform property.
- Tool registry keys by template, not slug:
  - `support`: `open_ticket`, `check_service_area` (area list
    from tenant config; still never confirms a specific city
    unless the tenant's facts say so).
  - `lead`: `capture_lead`, `lookup_demo` (demo library optional
    per tenant; without one the tool is absent, not broken).
  - `showcase`: Parcelco tools unchanged.
  `ALLOW_LIST` becomes per-template. Tool `ctx` gains
  `tenant_id` + `agent` (slug) so every write is stamped.
- Output validation (`guardrails.validate_output`) takes the
  template + tenant identity rules instead of the slug; the
  sales-only checks (personal-name leak, unqualified price)
  become lead-template checks parameterized by tenant config.

## 2. Migration: parcelco / scoopy / sales → tenants 1–3

Behavior-unchanged is the contract. The three eval gates
(25/25 each) plus the 19-check deploy smoke are the regression
proof; both must be green before and after every step.

### 2.1 Seed data

- Tenant 1 `parcelco` (showcase, platform-owned), agent
  `parcelco`, template `showcase`, prompt `parcelco.v1`,
  brand/config transcribed from `AGENT_BRANDS` + `active.json`.
- Tenant 2 `scoopy-doog`, agent `scoopy`, template `support`,
  prompt `support.v1` rendered from `scoopy.v2` with Scoopy
  facts as variables — rendered output must be byte-identical
  to today's `scoopy.v2.txt` (assert in a test).
- Tenant 3 `merolearns-studio`, agent `sales`, template `lead`,
  prompt `lead.v1` from `sales.v2`, same byte-identical assert.
- `tenant_domains` rows for the three nip.io hosts (`legacy`)
  plus `agents.…` → parcelco; localhost/127.0.0.1 → parcelco in
  dev only (env-gated, never in prod).
- `documents` seeded from `data/<agent>/*.md` (minus
  `SKIP_DOCS`), `source='seed'`; chunks re-ingested from
  `documents` and diffed against the file-ingested chunks
  (same texts, same count) before the file path is retired.
- Memberships: platform `staff`/`demo` seed accounts keep
  working via platform role; owner account gets `owner`
  memberships on tenants 2–3 when created.

### 2.2 Dual-read, then cut over

1. Schema lands additive-only; nothing reads the new tables.
2. Seed runs idempotently at startup (same pattern as
   `seed_accounts`); a test asserts seed == hardcoded dicts.
3. `resolve_agent` reads `tenant_domains` with the dict as
   fallback; unknown host → parcelco (unchanged). Log every
   fallback hit; zero hits over a full deploy cycle = safe.
4. Brand/prompt/config reads switch to the `agents` row with
   dict fallback; byte-identical prompt assert + eval gates.
5. Staff queries gain agent filters; platform staff still see
   all (explicit `include_all`), tenant staff see only theirs.
   Cross-tenant access tests land here (§8 step 4).
6. Fallbacks and dicts are deleted in a later, separate change
   once a deploy cycle is clean. Unknown-host default flips
   from parcelco to the platform landing/404 **only** when
   custom domains land (Track 3) — until then the showcase
   keeps absorbing stray hosts exactly as today.

### 2.3 Evals per template

Golden sets stay per-agent for tenants 1–3 (25/25 each, the
regression proof). New tenants get the template suite with
their facts substituted (identity, pricing qualifier, service
area, ticket/lead filing) run at publish time; a failing suite
blocks publish, same no-skip-evals rule. Baselines move to
`evals/baselines/<template>.json` + per-agent overrides for
1–3. Prompt-template changes re-run all three gates +
SkillEvaluator (adopted tooling, CHECKLIST §9).

## 3. Signup + onboarding

Routes live on the platform host (landing/pricing, Track 2a);
tenant hosts keep serving chat + staff inbox only.

1. **Account**: email + password (PBKDF2 as today) or Google.
   Email verification + password reset need mail sending —
   blocked on the mail decision (§9); until then signup is
   invite/owner-assisted and the limitation is stated plainly
   on the page, never faked.
2. **Business**: name → slug (checked live, reserved words
   blocked), template choice (`support` / `lead`) with plain
   descriptions, service area, hours, phone, booking/quote URL.
3. **Facts**: structured form (services, prices, policies, FAQ
   pairs) that generates markdown documents (`services.md`,
   `pricing.md`, `faq.md`, `contact.md`) — the same shape as
   `data/scoopy/`. Optional paste/upload of extra markdown.
   Every document passes `rag._screen_chunks` (secret screen)
   at save time; a hit names the document and pattern and
   stores nothing. Uploads: markdown/text only, size-capped
   (`MAX_CONTENT_LENGTH` today is 256 KB — raise deliberately
   for this route only), no PDF parsing in v1.
4. **Preview**: draft agent chats in an owner-only preview
   (same `run_turn`, `status='draft'` blocks public hosts and
   the widget). Owner asks the questions customers will ask;
   citations show which document answered.
5. **Publish**: ingest (chunk + embed), template eval suite,
   then `status='published'`, `doc_version` bump, cache
   partition rolls. Publish is reversible (`paused` serves a
   plain "temporarily unavailable" page; data retained).
6. **Embed**: copy-paste snippet (§4) + hosted link
   (`<slug>.<platform-domain>` and `/t/<slug>`).
7. **Staff invites**: owner invites by email → membership row
   on accept (mail decision again; interim: owner creates the
   login and hands it over, recorded as such).

Onboarding state is resumable: tenant + draft agent rows exist
from step 2, so abandoning mid-flow loses nothing and the
dashboard shows the next unfinished step.

## 4. Embeddable widget

```html
<script src="https://<platform-domain>/widget.js"
        data-agent="<slug>" async></script>
```

- `widget.js` (static, versioned, cacheable) injects a chat
  button + an `<iframe src="https://<platform-domain>/embed/<slug>">`.
  No tenant code runs in the host page; no host-page data is
  read. Button styling from `brand_json` (color, label,
  position) fetched as JSON config with the script.
- **Framing**: `/embed/*` is the only route family allowed to be
  framed. Its CSP sets `frame-ancestors` to the tenant's
  `config_json.allowed_origins` (exact origins the owner lists;
  empty = widget disabled). Every other route keeps
  `frame-ancestors 'none'` exactly as today.
- **Cookies/CSRF**: the embed page is same-origin with the API,
  so the existing session + CSRF flow works inside the iframe.
  Cross-site iframe cookies need `SameSite=None; Secure` (and
  partitioning where browsers require it); anonymous chat must
  work with cookies blocked entirely — fall back to a
  `sessionStorage` chat id + CSRF token fetched from the embed
  page. Signed-in customer chat inside the widget is out of
  scope v1 (anonymous + lead/ticket capture only, which matches
  both templates).
- **Consent/analytics**: the existing consent banner renders
  inside the iframe; GoatCounter path becomes `/<slug>/embed`
  so widget traffic is separable from hosted-page traffic.
  Nothing loads before Allow — same rule as today.
- **Abuse surface**: widget chat is anonymous by design, so it
  inherits the strictest limits (§5): per-IP + per-tenant caps,
  message length cap, L1/L4 guardrails, template tools only.
  `allowed_origins` is also checked server-side on `/api/chat`
  when the request carries an embed marker (defense in depth;
  Origin headers are not authentication and are not treated
  as such).
- **Resize**: `postMessage` with a fixed message schema
  (open/close/height), origin-checked both ways.

## 5. Limits, budget, isolation, PII

### 5.1 Rate limits (extends A10)

Bucket keys become tenant-scoped; limits are per plan with
platform ceilings:

- `t:<slug>:anon-ip:<ip>` — 20 / 5 min (today's A10 number).
- `t:<slug>:user:<id>` — 20 / 5 min.
- `t:<slug>:all` — tenant-wide burst cap (plan-based; stops one
  tenant's widget flood from starving the single process).
- `platform:all` — global cap protecting the VPS; tripping it
  sheds anonymous traffic first, signed-in staff last.
Same `rate_limit_hit` mechanics (`BEGIN IMMEDIATE`, blocked
requests not recorded); guardrail event detail carries the
bucket kind + slug, never the IP.

### 5.2 LLM budget guard (per tenant + platform)

- `store.total_spend(db, agent_id=None, since=None)`; router
  receives a budget context `{tenant_id, agent, cap_usd,
  month}` instead of reading global spend.
- Tenant over its monthly cap → free-model chain only (today's
  over-budget behavior, scoped). Platform over its cap → same
  for everyone. Judge calls draw from the same tenant budget.
- `usage_monthly` is incremented in the same write path as the
  trace (best-effort `_safe` logging must not lose billing
  counts: usage increment is transactional with `log_trace`,
  or reconciled nightly from traces — pick transactional,
  reconcile as audit).
- Trial tenants get a small hard cap; hitting it shows the
  owner a plain upgrade prompt and visitors the free-model
  agent — never a silent dead chat.

### 5.3 Trace and data isolation

- Every read path takes an explicit scope: `agent_id` for
  tenant staff, `include_all` only for platform roles. This
  covers traces, trace detail, security events, leads,
  approvals, tickets, evals, prompts, spend totals.
- `session_turns` filters by `agent_id` (closes the
  cross-agent history gap). Cache partition tenant component
  becomes the slug; `doc_version`/`prompt_version` come from
  the agent row, so publishing invalidates exactly one tenant.
- Retrieval already partitions by `agent_id` in both FTS and
  dense paths; add a cross-tenant retrieval test (tenant A's
  question must never cite tenant B's document) as a permanent
  regression.
- Approvals: `approvals.agent` exists; decide/execute checks
  membership on that agent's tenant; approver ≠ requester rule
  unchanged.

### 5.4 PII boundaries

- Redaction at write stays (`store._redact_text` on every
  free-text write; card/secret patterns; tool-arg redaction).
  New write sites (documents, facts form, brand/config JSON)
  go through the same screen; documents additionally pass the
  ingest secret screen before chunking.
- Lead contact fields (name/phone/email) remain plaintext by
  design — they are the product — but are visible only to that
  tenant's members + platform admin, never echoed by the agent
  (existing rule + eval cases), and excluded from traces/cache
  (existing `cacheable` rules: no tool turns, no multi-turn).
- Tenant data export (documents, leads, tickets, traces as
  JSON/CSV) and deletion (tenant → agents → documents/chunks/
  leads/tickets/traces/cache, with backup-retention note) are
  owner actions from day one; deletion is soft (`status=
  'deleted'`, hosts stop resolving) with a hard purge job after
  a stated window. Legal pages (Track 3) describe exactly this.
- Backups stay whole-DB nightly to R2; restore drill (Track 4)
  must include a tenant-scoped restore check (one tenant's rows
  intact, another's absent after a purge).

## 6. Routing: subdomain vs path, custom domains

- **Canonical**: `<slug>.<platform-domain>` per agent (needs the
  platform domain decision + wildcard DNS/TLS in Caddy — one
  wildcard block replaces per-agent blocks; Caddy changes go
  through the SLATE chat as today, validate-then-reload).
- **Path fallback**: `/t/<slug>` on the platform host for
  preview, widget config, and pre-domain operation. Path
  routing is also how local dev and tests address tenants.
  Host wins when both are present; a mismatch is a 404, never a
  silent switch.
- **Custom domains**: `tenant_domains` row (`kind='custom'`)
  after DNS verification (TXT or CNAME check); Caddy on-demand
  TLS or per-domain blocks until volume justifies on-demand.
  The three legacy nip.io hosts and the Track 3 domains
  (`support.scoopydoog.com`, `merolearnsstudio.com`,
  `parcelco-demo.com`) are just rows in this table — the
  purchase packet in CHECKLIST §8 stays valid, with
  "`HOST_AGENTS` entry" now reading "tenant_domains row".
- **Resolution order**: exact host in `tenant_domains` →
  platform host + `/t/<slug>` → platform host root = landing →
  unknown host = 404 (after the §2.2 step-6 flip). Draft/paused
  agents resolve but serve the unavailable page to the public;
  owners preview via `/t/<slug>?preview` with membership check.
- **Health**: `/healthz` = platform process + tenants 1–3
  corpora (the uptime checks' contract unchanged);
  `/healthz/<slug>` per published agent for tenant-level
  monitoring. Draft tenants never affect platform health.

## 7. What deliberately does not change

- One process, one SQLite DB (WAL), models loaded once. No
  per-tenant containers. The 4 GB / RAM-gate deploy math in
  CHECKLIST stands; tenant count growth is a Track 4 load-test
  question, not a redesign.
- Guardrail layers, eval-gate rule (no skip path), approval
  semantics, refund policy engine, consent-gated analytics,
  deploy smoke shape (extended, not replaced).
- Parcelco showcase behavior, including seeded demo orders and
  the LinkedIn-video flows.

## 8. Build order (each step shippable, each verified)

1. **Schema + seed, dual-read.** New tables, additive columns,
   idempotent seed of tenants 1–3, `resolve_agent`/brand/prompt
   read DB with dict fallback + fallback logging.
   *Verify*: full suite green; seed==dicts test; prompt
   byte-identical assert; eval gates 25/25 x3; deploy smoke
   19/19; zero fallback hits in logs after deploy.
2. **Documents in DB + ingest from DB.** `documents` seeded
   from `data/`; ingest reads DB; file path kept as seed source
   only. *Verify*: chunk diff identical per agent; secret-screen
   test on DB ingest; healthz + smoke green; evals green.
3. **Template prompts + tools.** `support.v1`/`lead.v1` rendered
   with tenant variables; registry/allow-list by template;
   output validation parameterized. *Verify*: rendered prompts
   byte-identical for tenants 2–3; evals 25/25 x3;
   SkillEvaluator pass on the template prompts; smoke green.
4. **Scoped staff surfaces.** Agent filters on leads/approvals/
   traces/security/evals; membership checks; `session_turns`
   agent filter; tickets `agent_id` backfill.
   *Verify*: new cross-tenant access tests (tenant A staff get
   404 on tenant B lead/trace/approval; retrieval never cites
   across tenants); suite + evals + smoke green.
5. **Per-tenant limits + budget.** Tenant-scoped buckets,
   tenant/global caps, router budget context, `usage_monthly`.
   *Verify*: A10 probe still exactly 20+5 on sales; new tests:
   tenant A flood does not lock tenant B; tenant over budget
   falls to free chain, other tenant unaffected; smoke green.
6. **Signup + onboarding + preview/publish** (platform host;
   invite/owner-assisted until mail lands). Facts form →
   documents → screen → preview → template evals → publish.
   *Verify*: end-to-end test tenant created, previewed,
   published, chats with citations; secret in facts form is
   refused and stores nothing; draft agent unreachable publicly.
7. **Widget.** `widget.js` + `/embed/<slug>`, frame-ancestors
   allowlist, consent inside iframe, anonymous-only.
   *Verify*: embed on a test page (allowed origin works,
   unlisted origin cannot frame); CWV budgets on embed page;
   rate-limit + guardrail probes through the widget path.
8. **Routing cutover.** `/t/<slug>` live; wildcard subdomain
   when the platform domain exists; unknown-host flip;
   dicts/fallbacks deleted. *Verify*: legacy hosts unchanged
   (smoke), subdomain + path + custom-domain rows resolve,
   unknown host 404s, uptime checks green throughout.

Steps 1–5 are invisible to visitors. Step 6 is the first
sellable surface; step 7 makes it embeddable; step 8 is polish
that must not block first real users (path routing suffices).

## 9. Open questions (owner / later tracks)

1. **Platform domain + product name** — blocks wildcard
   subdomains and the widget snippet's final form. Interim:
   path routing on an existing host. (Money: domain purchase
   needs owner's word.)
2. **Mail sending** — provider + SPF/DKIM/DMARC
   (`docs/mail-auth.md`) blocks email verification, password
   reset, staff invites, lead notifications. Until decided,
   signup is owner-assisted and says so.
3. **Plans/pricing** — trial length, monthly caps (turns,
   budget), price points. Schema carries `plan` +
   `monthly_budget_usd`; numbers are a Track 2/3 decision,
   stated honestly on the pricing page when set.
4. **One agent per tenant in UI** vs several — schema allows
   several; UI v1 one. Revisit when a real business asks.
5. **Username uniqueness** global vs per-tenant; email-as-login
   for owners likely resolves this — decide with mail.
6. **Google OAuth** stays one platform client with per-host
   callbacks; custom domains each need a redirect URI added —
   automate or document as an owner step per domain.
7. **Data retention** windows for traces/leads of deleted
   tenants, stated in legal pages (Track 3) before signup opens.
8. **Billing** (Stripe) is Track 3; nothing here assumes it —
   `plan` is a label until the $1 live test payment passes.
