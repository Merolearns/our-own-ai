# Sales Traffic Path — how prospects reach the agent (Dec 12, 2026)

Track 2 (real users) design. Docs only; nothing here is wired
yet unless marked live. Truthful-claims rule applies: every
number below is read from a named source, never estimated.

## Baseline (measured Dec 12, 2026, read-only from R2 backup)

Latest backup `agent-platform/backups/20261212T033001Z/app.db`
(Dec 12, 03:30 UTC; predates the multi-tenant deploy):

- Leads: **17**, all status `new`, latest Dec 4, 2026
  (Dec 1: 1, Dec 3: 5, Dec 4: 11). These are deploy-smoke and
  verification captures, not prospect leads.
- Tickets: **10**, all `open`, latest Dec 4, 2026. Test/demo
  tickets, not customer tickets.
- Traces (agent turns): **303** — sales 226, scoopy 40,
  parcelco 37; 235 live-model, 68 demo-mode; latest Dec 4,
  2026. This is build/verification traffic, not user traffic.
- Users: **4** (1 staff, 2 customer, 1 anonymous) — demo and
  staff accounts.

Honest zero: **0 real prospect conversations, 0 real leads,
0 intro calls booked through the agent, $0 revenue.** The
traffic path below is how that changes.

## Destinations (live now)

- Landing: https://sales.40.160.149.104.nip.io/welcome
- Pricing: https://sales.40.160.149.104.nip.io/pricing
  (Support $79/mo, Lead $149/mo, confirmed on intro call)
- Sales agent chat: https://sales.40.160.149.104.nip.io/
- Signup (owner-assisted): https://sales.40.160.149.104.nip.io/signup
- Intro call: https://cal.com/merolearns/15-minute-intro-call
- Demo library: https://merolearns.github.io/demo-sites/
  (327 free concept mockups; never described as client work)

Custom domains replace the nip.io addresses when the owner
gives the word (packet ready, $22.34/yr for both .coms); every
link below then updates in one pass.

## Entry points, in priority order

### 1. Demo-sites index link (highest intent)
The demo library is what outreach recipients already open.
Add one clear banner/link on the index page: "Want an agent
like this on your site? Talk to ours" → sales agent chat, and
a secondary text link "See pricing" → /pricing. One CTA,
no popups. The concept-mockup disclaimer stays.

### 2. Widget embed on demo sites
Embed the sales agent widget on demo-site pages so a prospect
viewing their concept mockup can ask questions without
leaving. Setup: sales tenant `allowed_origins` =
`https://merolearns.github.io` (exact origin; the embed route
refuses every other origin), script tag with
`data-agent="sales"` per the owner snippet page
(`/onboarding/sales/embed` once the seed tenant is editable
there, else set config directly). Consent banner renders
inside the iframe; nothing loads before Allow. Anonymous-only
chat; lead capture files into the staff queue as today.

Honest note: demo-site visitors are overwhelmingly the
outreach recipients the demos were built for, plus anyone
they forward the link to. That is the point — warm,
named prospects — but it is not organic traffic and must
never be reported as such. Volume is bounded by outreach
volume until another channel exists.

### 3. LinkedIn profile + posts
- Profile Featured/website link → /welcome (landing), so a
  profile visitor lands on the offer, not a raw chat.
- Project posts (video-first, per standing rule) end with
  the landing link and one line naming what it is. No
  invented results in copy; the walkthrough video already
  shows the real product.
- Certificate posts stay certificate posts; no agent pitch
  bolted on.

### 4. Portfolio site link
merolearns.github.io project section: Our Own AI entry links
to /welcome (product) and the repo (proof of work). Portfolio
visitors are mostly employers/peers, not buyers — this entry
point is credibility, and any lead from it is a bonus, not
the plan.

### 5. Scoopy (separate, real-customer path)
Linking the Scoopy agent from scoopydoog.com is the support
template's first real-user surface and is tracked separately
(needs site access check). Its numbers (conversations,
tickets) measure the support product; they are never mixed
into sales funnel numbers.

## Weekly measurement (one pass, same sources every week)

| Metric | Source of truth | How read |
|---|---|---|
| Landing/pricing visits | GoatCounter `/product` namespace | Dashboard, consenting visitors only; report as consenting visits, never total traffic |
| Sales conversations | `traces` where agent = sales, excluding smoke/verification windows | Count distinct sessions in the week from a backup snapshot or staff traces page |
| Leads captured | `leads` table / `/staff/leads` | New rows in the week, minus deploy-smoke test leads (mark those `no` at deploy time so the queue stays clean) |
| Intro calls booked | Cal.com bookings for the 15-minute intro call | Cal.com dashboard; agent-linked vs other source noted when the booking answer shows it |
| Signups started/finished | `tenants`/`agents` rows beyond the 3 seeds | Count new tenants; draft vs published split |
| Revenue | Payment provider (none yet) | $0 until billing exists; never inferred from leads |

Rules:
- Report the funnel as counts with dates, e.g. "week of
  Dec 14: 12 consenting landing visits, 3 conversations,
  1 lead, 0 calls booked." No conversion-rate claims until
  the denominator is real and named.
- Deploy-smoke artifacts (test lead each deploy, smoke
  traces) are excluded by marking/identifying them, never
  silently included.
- A week with zeros is reported as zeros. The fix for zeros
  is more outreach/entry points, not softer counting.

## What would make this real (sequence)

1. Demo-sites index link + widget embed (needs demo-sites
   repo edit + allowed_origins config; no spend).
2. LinkedIn Featured link to /welcome (browser step).
3. Portfolio project link (portfolio repo edit).
4. First weekly measurement pass the Monday after 1–3 land,
   against the baseline above.
5. Custom domains at the owner's word, then update every
   link in this doc and on the entry points in one pass.
