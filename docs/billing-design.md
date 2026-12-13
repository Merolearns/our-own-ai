# Our Own AI — Billing Design (Dec 12, 2026)

Implementation status (Dec 13, 2026): free build steps 1–4 are
built and inert — additive schema
(`billing_subscriptions`, `billing_events`,
`tenants.stripe_customer_id`), the state machine + entitlement gate
behind `BILLING_ENABLED` (off = today's behavior exactly; the
showcase template is never billed), the signature-verified webhook
endpoint with the idempotency ledger (`billing.py`, stdlib HMAC, no
SDK), the staff panel at `/staff/billing` with platform-staff
checkout-link creation (plan + optional per-session setup fee,
idempotency key tenant+plan+date), the owner-only portal route
`POST /billing/portal/<slug>` (404 while billing is off,
cross-tenant/staff-role 404), and nightly reconciliation
(`tools/billing_reconcile.py`, dry-run default, `--apply` mirrors
status only, skipped cleanly while unconfigured). Checkout/portal
additionally require `STRIPE_SECRET_KEY` and the plan Price IDs in
env; the Stripe client is stdlib form-encoded HTTPS, fake-injected
in tests, never called live. Still owner-word: the Stripe account,
keys, catalog, tax posture, and the $1 live test below. Flipping
the flag before seed tenants (Scoopy, Sales) hold subscriptions
would pause their agents, so the flip is part of the live procedure,
not a standalone switch.

Design only beyond that. No Stripe account, no keys, no charge path exists.
Nothing in this doc authorizes spend: Stripe account creation,
live keys, and the first live charge are owner-word items
(`docs/launch-gates.md` R17, money list item 6). This doc is
the build order so that when the word comes, the work is
mechanical.

Grounding: launch pricing Support $79/mo, Lead $149/mo,
month-to-month, final scope/price confirmed on the intro call,
no card taken on the pricing page (`templates/pricing.html`).
Refund/cancel/failed-payment/tax terms are already published
(`/terms#refunds`, L3 PASS) — the build must match them, not
invent new policy. Tenants/agents/memberships tables exist;
agents already support pause (plain unavailable page, data
retained).

## Shape of the integration

Stripe Checkout (hosted) + Stripe Billing subscriptions +
Stripe Customer Portal (hosted). No card data ever touches
this app, no PCI scope beyond SAQ-A, no custom card form.
The app's job is: create Checkout sessions, verify webhooks,
mirror subscription state onto the tenant, gate agent serving
on that state, and hand off card/invoice/cancel management
to the portal.

Why hosted over embedded: zero card handling, Apple Pay /
Link / wallets free, tax and invoice PDFs handled by Stripe,
and the portal gives cancel/update-card/invoice-history
without building three screens. The cost is a redirect —
acceptable for a $79–$149/mo B2B plan sold after an intro
call, not an impulse buy.

## Catalog (created in Stripe, mirrored in config)

Products/Prices, created once per mode (test, then live) by a
setup script, IDs stored in env/config, never hardcoded in
templates:

| Item | Type | Price |
|---|---|---|
| Support agent | recurring monthly | $79 |
| Lead agent | recurring monthly | $149 |
| Done-for-you setup | one-time | confirmed on call — no published figure exists, so the amount is set per Checkout session (see below) |

- Currency USD. Prices are tax-exclusive or inclusive per the
  owner's tax decision (below); Checkout states taxes before
  payment either way, matching the published terms.
- DFY setup fee: since no approved figure exists, do not
  create a fixed Price. Use a one-time line item with
  `price_data` whose amount comes from the written order for
  that tenant (entered by staff when generating the checkout
  link, recorded on the tenant row). If a standard setup fee
  is approved later, promote it to a catalog Price then.
- Price changes: new Price object, existing subscriptions
  stay on the old price until renewal migration — matches
  "price changes apply only to a later renewal and will be
  announced before that renewal."

## Checkout flow

Owner-assisted first, self-serve later — the funnel already
confirms scope on the intro call, so v1 is a staff-generated
payment link per tenant, not a public buy button:

1. Tenant exists (signup + onboarding already live), agent
   drafted or published, plan + setup fee agreed in writing.
2. Staff (platform admin) opens the tenant's billing panel,
   picks plan, enters setup fee if any, clicks "Create
   checkout link." App creates/reuses the Stripe Customer
   (`metadata.tenant_id`), creates a Checkout Session in
   `subscription` mode with the plan price + optional
   one-time setup line item, `client_reference_id=tenant_id`,
   success/cancel URLs back to the tenant dashboard.
3. Owner pays on Stripe's page. Redirect back shows
   "confirming payment" until the webhook lands — entitlement
   comes from the webhook, never from the redirect.
4. `checkout.session.completed` + `customer.subscription.created`
   set the tenant active (state machine below).

Self-serve upgrade path (later, same machinery): a "Start
plan" button on the tenant dashboard that creates the same
session for the signed-in owner. No new backend.

Trial: no public trial is published today, so v1 has none —
the preview/publish flow is the try-before-pay surface. If a
trial is approved later, use Stripe `trial_period_days` on
the subscription (card collected up front) and the
`trialing` state below; do not build a homegrown trial clock.

## Data model (additive, SQLite)

New table `billing_subscriptions`, one row per tenant
subscription, plus columns on `tenants`:

- `tenants.stripe_customer_id` (nullable, unique)
- `billing_subscriptions`: `id`, `tenant_id` FK,
  `stripe_subscription_id` unique, `stripe_price_id`,
  `plan` (`support`|`lead`), `status` (mirrored Stripe
  status), `current_period_end`, `cancel_at_period_end`
  bool, `setup_fee_cents` nullable, `created_at`,
  `updated_at`.
- `billing_events`: `stripe_event_id` primary key,
  `type`, `received_at`, `processed_at` — the idempotency
  ledger (below). Payload not stored whole; store the
  subscription/customer IDs extracted, to keep PII out.
- No card fields, ever. Last-4/brand display, if wanted,
  comes from the portal, not our DB.

Tenant's effective entitlement is derived, not stored
separately: latest subscription row's status + period end.
One active subscription per tenant in v1 (one agent per
plan, per pricing copy); a second agent = second
subscription row later, schema already allows it.

## Subscription state machine

Stripe status → tenant behavior. "Paused agent" reuses the
existing pause: hosted page and widget serve the plain
unavailable page, data retained, staff inbox still readable
so the business can export or fix payment.

| Stripe status | Agent serving | Notes |
|---|---|---|
| `trialing` | on | Only if trials are approved later |
| `active` | on | Normal |
| `past_due` | on during grace, then paused | Grace = until Stripe exhausts retries or 7 days after period end, whichever first; dashboard banner + (once mail exists) email |
| `unpaid` / `canceled` | paused | Data retained; export/delete still available; reactivation = new Checkout |
| `incomplete` / `incomplete_expired` | off (never activated) | Checkout abandoned or first payment failed |
| `paused` (Stripe pause) | paused | Only if pause-collection is offered later |

Cancellation: portal cancel sets `cancel_at_period_end`;
agent serves until period end, then `canceled` pauses it —
exactly the published "cancellation takes effect at the end
of the paid month." Cancelling never deletes data (terms
already say so); deletion stays the owner's separate action
in data controls.

Downgrade/upgrade Support↔Lead: portal plan switch with
proration, or staff-side subscription update; agent template
change is a separate onboarding action, billing only moves
the price. Keep v1 manual: staff-assisted switch, portal
handles payment method/invoices/cancel.

## Webhooks

Endpoint `POST /billing/webhook`, signature-verified with
the webhook secret, raw body, no CSRF (Stripe-signed
instead), returns 200 fast and processes inline (volume is
tiny; no queue needed).

Handled events:

- `checkout.session.completed` — link customer/subscription
  to tenant, record setup fee paid.
- `customer.subscription.created/updated/deleted` — mirror
  status, price, period end, cancel flag. This is the
  entitlement source of truth; `updated` covers renewals,
  plan switches, past_due transitions, cancel scheduling.
- `invoice.paid` — renewal succeeded; clear past_due grace.
- `invoice.payment_failed` — start grace clock, banner.
- `charge.refunded` — record against subscription; if a
  full-period refund, staff decides pause (terms: refund of
  unused portion on service failure — agent pause follows
  the written agreement, not automatic).
- `charge.dispute.created` — flag tenant for staff review,
  pause only on fraud disputes per staff judgment.

Everything else: 200 and ignore. Unknown tenant/customer:
log loudly (errtrack), still 200 so Stripe stops retrying a
poison event, staff reconciles by hand.

Idempotency, three layers:

1. `billing_events.stripe_event_id` insert-or-ignore —
   duplicate deliveries are no-ops.
2. Handlers are state-mirroring (set status/period from the
   event object), never incremental counters, so out-of-order
   delivery converges; ignore an event whose
   `created` is older than the row's `updated_at` for the
   same subscription.
3. Checkout session creation uses an idempotency key
   (`tenant_id + plan + date`) so a double-click can't mint
   two sessions; subscription creation itself is Stripe-side
   once per session.

Reconciliation: a nightly job (same cron family as backup/
retention) lists Stripe subscriptions and diffs against
`billing_subscriptions`; drift is reported, never silently
auto-fixed beyond status mirroring. This catches missed
webhooks without trusting them blindly.

## Customer portal

Stripe Billing Portal, configured in the dashboard: update
payment method, invoice history/download, cancel at period
end, (later) plan switch. App side is one route:
owner-only `POST /billing/portal` → create portal session
for the tenant's customer → redirect. Return URL = tenant
dashboard. No portal access for staff-role members, only
the tenant owner (membership role check, same pattern as
data controls; cross-tenant = 404).

## Refund/cancel alignment with published terms

Published (`/terms#refunds`, `/pricing`): month-to-month;
cancel before renewal, effective end of paid month; refund
for wrong amount, post-cancellation charge, or material
service failure (affected charge or unused portion); no
refund for a provided month merely unused/no leads; failed
payment may pause after notice + chance to update; taxes
stated before checkout; price changes next renewal with
notice. Build mapping:

- Cancel: portal, `cancel_at_period_end` — no immediate-
  cancel button anywhere.
- Refunds: staff-issued in Stripe dashboard (or API with
  reason recorded); partial refund = unused portion
  computed by staff, not auto-prorated by code in v1.
  Refund to original payment method (Stripe default).
- Failed payment: Stripe Smart Retries + dunning emails
  (Stripe-sent, so they work before our mail exists);
  grace + pause per state machine; "notice" = Stripe
  dunning + dashboard banner until our mail lands.
- Taxes: Stripe Tax or manual rates — owner decision
  below; either way Checkout displays before payment.

## Test plan and the $1 live test (R17)

Free, before any live key exists:

1. Unit tests with recorded webhook fixtures: every handled
   event, duplicate delivery, out-of-order delivery, bad
   signature, unknown tenant.
2. State-machine tests: each status → serving/paused,
   grace expiry, cancel-at-period-end serving until period
   end.
3. Test-mode end-to-end with Stripe test clocks: subscribe,
   renew, fail payment (test card 4000000000000341), retry
   success, cancel, refund — against a scratch tenant.
4. Portal session route: owner-only, cross-tenant 404.

Live, owner-word, in order: create Stripe account → live
keys into deploy secrets (same fixed-secret-list treatment
as other env; webhook secret likewise) → catalog setup
script in live mode → one real $1 charge on a test tenant
(temporary $1 price or 100%-off-then-$1 setup line),
webhook-verified entitlement flip, portal cancel, refund
(~$1.33 total cost with fees per launch-gates R17) → only
then generate the first customer checkout link. No charge
path opens before this passes (product plan Track 3).

## Owner-word items vs free build order

Needs Amr's word (money/identity, do last):

1. Stripe account creation (business details, bank account
   for payouts, identity verification — physically his).
2. Tax posture: Stripe Tax on/off, tax-exclusive vs
   inclusive pricing, any nexus registrations.
3. Live keys + webhook secret into deploy secrets.
4. The $1 live test charge + refund (~$1.33).
5. Any standard DFY setup-fee figure, trial offer, or
   annual-plan discount — none published today, none built
   until approved.
6. Attorney pass over final payment terms before first
   charge (already on the money list).

Free build order (no account needed until step 5):

1. Schema + state machine + entitlement gate on agent
   serving, behind `BILLING_ENABLED` env flag (off = today's
   behavior exactly).
2. Webhook endpoint + fixture tests + idempotency ledger.
3. Staff billing panel (create checkout link, see status)
   and owner portal route, both inert without keys.
4. Reconciliation job (dry-run report mode first).
5. Test-mode E2E once a test-mode key exists (free Stripe
   account still needs his signup — batch with live setup).
6. Flip flag in test mode, run test-clock suite, then the
   live $1 procedure above.
