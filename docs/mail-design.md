# Our Own AI — Transactional Mail Design (Dec 12, 2026)

Design only. The platform sends no mail today (verified:
launch-gates L18/R13; signup copy states it plainly). No
provider account, no domain purchase, no DNS change is
authorized by this doc. Provider signup and the custom
domain are owner-word items (R12/R13, money list items
2 and 5). `docs/mail-auth.md` remains the record-level
precondition: SPF + DKIM + DMARC published and aligned
before the first send.

## What mail unlocks, in priority order

1. **Password reset** — today a forgotten password is a
   support incident with no self-serve path. Highest value.
2. **Email verification** — signup email is optional and
   unverified today; verification makes it a real contact
   and recovery channel, and gates owner notifications.
3. **Lead/ticket notifications** — staff get emailed when
   the agent captures a lead or files a ticket instead of
   polling the inbox. This is the feature businesses will
   feel daily; it is also the highest-volume sender.
4. **Staff invites** — owner invites staff by email instead
   of owner-assisted account creation.
5. **Billing notices** — past-due/grace warnings from us
   (Stripe dunning covers payment failure meanwhile; see
   `docs/billing-design.md`).
6. **Privacy/legal contact** — a monitored business email
   closes L16 and replaces the interim intro-call contact
   route in `/privacy` and `/terms`.

Not in scope: marketing/newsletter mail. If it ever exists
it needs its own subdomain, unsubscribe + List-Unsubscribe
build, and consent records first (L18 re-arms).

## Provider comparison (free tiers, Dec 2026 — re-verify at signup)

Transactional volume estimate: password resets + invites
are a trickle; lead/ticket notifications scale with tenant
activity — even 100 tenants at 5 notifications/day is
15k/mo. Free tiers cover the launch phase; the decision is
mostly deliverability + domain-auth ergonomics, not price.

| Provider | Free tier | Then | Notes |
|---|---|---|---|
| Resend | 3,000/mo, 100/day, 1 domain | $20/mo for 50k | Modern API, React-email friendly, DKIM/SPF records given in dashboard, good docs. Daily cap bites first. |
| Amazon SES | 3,000/mo for first 12 months (from EC2/EB; otherwise $0.10/1k from first mail) | $0.10/1k | Cheapest at scale, worst ergonomics: sandbox exit request, IAM, bounce/complaint handling is DIY (SNS). Needs an AWS account. |
| Brevo | 300/day (~9k/mo), unlimited contacts | ~$9/mo starter | Generous free daily cap; transactional API fine; brand is marketing-first, templates heavier than needed. |
| Postmark | 100/mo developer trial only | $15/mo for 10k | Best transactional deliverability reputation and support; effectively no free tier. |

Recommendation: **Resend** for launch — free tier covers
early volume, one-domain limit matches the single product
domain, API is a single HTTPS POST (no SMTP credentials to
manage), and bounce/complaint webhooks are built in.
Revisit SES only if notification volume passes ~50k/mo,
where its per-mail price wins and the DIY overhead is
worth it. Postmark is the fallback if deliverability
problems appear on Resend's shared IPs.

Whichever provider: sending is one small module
(`mailer.py`) behind `MAIL_PROVIDER`/`MAIL_API_KEY` env,
disabled entirely when unset — same pattern as Sentry
(`errtrack.py`) and analytics. No mail code path may break
a request: sends are fire-and-record (outbox row + best
effort), never inline-blocking on provider latency.

## Domains and authentication records

Prerequisite: the product domain decision (R12:
`merolearnsstudio.com` proposed, $11.17/yr). Mail must
never send from nip.io. Records per sending domain,
published before first send, using the provider's exact
values (extends `docs/mail-auth.md`):

1. **SPF** — TXT on the sending subdomain:
   `v=spf1 include:<provider> -all`. Send from a subdomain
   (`mail.merolearnsstudio.com` for the envelope/return
   path, `From:` on the root or `notifications@` root) so
   transactional reputation is isolated from any future
   marketing or human mail.
2. **DKIM** — provider selector CNAME/TXT records (Resend:
   one DKIM TXT + MX/TXT for the return path), signing on,
   2048-bit where offered.
3. **DMARC** — TXT at `_dmarc.merolearnsstudio.com`:
   start `v=DMARC1; p=none; rua=mailto:<monitored mailbox>`,
   read aggregate reports for 2–4 weeks, then
   `p=quarantine`, then `p=reject` once only legitimate
   senders appear. Alignment: SPF and DKIM domains must
   align with the `From:` domain (relaxed alignment is
   fine with a subdomain envelope).
4. **MX** — only if receiving mail on the domain (the L16
   monitored business email). Receiving is a separate
   decision from sending: a mailbox host (e.g. the
   registrar's mail, Google Workspace, or forwarding) with
   its own MX; do not let the sending provider's return-path
   MX be mistaken for inbox MX.

Per-tenant sending domains (agent emails as the business)
are explicitly out of v1: one platform sending domain,
`From:` display name carries the business name for
notifications, `Reply-To:` is the business's own address
where they set one. Tenant-domain DKIM is a later,
paid-tier feature with its own verification flow.

Verification gate before enabling: provider dashboard
shows domain verified + a test message to an external
mailbox passes SPF/DKIM/DMARC alignment (check
Authentication-Results), recorded in `deploy/CHECKLIST.md`.
The deploy must not set `MAIL_API_KEY` until that passes.

## Flows

All tokens: single-use, hashed at rest (SHA-256 of a
32-byte urlsafe token), expiring, bound to user + purpose,
invalidated on use or on password change. New table
`mail_tokens` (user_id, purpose, token_hash, expires_at,
used_at) and `mail_outbox` (to, template, payload refs,
status, provider id, created/sent) for audit + retry.

1. **Password reset**: request form (always answers "if
   that email has an account, a reset link is on its way" —
   no account enumeration), 1-hour token, reset sets new
   PBKDF2 password, kills other sessions + outstanding
   tokens, confirmation email after change.
2. **Email verification**: on signup or email change,
   24-hour token; unverified accounts work as today but
   cannot receive notifications/invites and dashboard shows
   a verify banner. Changing email re-verifies and notifies
   the old address.
3. **Staff invites**: owner enters email + role; invitee
   gets 7-day token link → creates account (or signs in)
   → membership granted. Invite is tenant-scoped, revocable,
   one pending invite per email per tenant.
4. **Lead/ticket notifications**: on capture/file, email
   tenant members who opted in (default on for owner,
   per-user toggle in dashboard). Content is minimal:
   business name, lead/ticket subject, score/priority,
   link to the staff inbox — **no contact PII in the email
   body** beyond what the lead chose to share in the subject
   line the agent wrote; full details stay behind login.
   Digest option later if volume annoys.
5. **Billing notices**: past-due start, grace-ending,
   paused, reactivated — to tenant owner only, mirroring
   the state machine in `docs/billing-design.md`.

Templates: plain-text + minimal HTML from the existing
template system, product brand, no tracking pixels, no
external images. Every non-transactional-looking footer
states why the recipient got it and where to turn it off
(notifications) — account-security mail (reset/verify)
has no opt-out, by design.

## Abuse controls

- **Rate limits**: reset/verify requests per IP and per
  email (reuse `rate_limit_events`); invite sends per
  tenant per day; notification sends capped per tenant per
  hour with overflow rolled into a digest, so a spammy
  widget can't turn us into a mail cannon at the owner.
- **No open relay**: recipients are only account emails,
  invited emails, or tenant members — never arbitrary
  addresses from chat input. The agent never emails
  prospects/leads (unchanged hard rule).
- **Bounce/complaint webhooks**: hard bounce → mark email
  undeliverable, stop notifications to it, banner in
  dashboard; complaint → suppress + staff alert.
- **Enumeration resistance**: reset/verify/invite responses
  are uniform; timing kept flat by queuing sends.
- **Content safety**: notification subjects pass the same
  redaction as storage; no secrets, no full transcripts.
- **Kill switch**: unsetting `MAIL_API_KEY` disables all
  sending instantly; flows degrade to today's stated
  no-mail behavior (signup copy already handles it).

## Owner-word items vs free build order

Needs Amr's word (money/identity, do last):

1. Product domain purchase (R12) — mail has no home
   without it.
2. Provider account signup (Resend recommended; free tier,
   but account creation is his) + API key into deploy
   secrets.
3. Monitored business mailbox decision (L16): provider,
   address to publish, who reads DMARC reports.
4. DNS record publication on the domain (free, but follows
   1–2; Cloudflare DNS if the registrar packet is used).

Free build order (all inert until keys/domain exist):

1. `mailer.py` + outbox + provider webhook handler,
   disabled-by-default, unit tests with a fake provider.
2. `mail_tokens` + password-reset and verification flows,
   feature-flagged off; signup copy switches only when
   mail is live.
3. Notification preferences + lead/ticket notification
   sends (flagged), invite flow.
4. Bounce/complaint suppression + dashboard banners.
5. When domain + provider land: publish SPF/DKIM/DMARC,
   alignment test, record evidence, flip the flag, watch
   DMARC reports, tighten policy on schedule.

## Implementation status (Dec 13, 2026)

Free build steps 1-3 landed inert behind `MAIL_ENABLED=0`
(+ `MAIL_API_KEY` + `MAIL_FROM` required to enable; unsetting the
key is the kill switch): `mailer.py` outbox/provider interface
(Resend-shaped, fake in tests), hashed single-use tokens,
forgot/reset/verify routes (404 while off, uniform answers,
per-IP + per-email rate limits), session-version kill on reset,
lead/ticket notification enqueue hooks (verified members only,
no contact PII, 20/hour/tenant cap), suppression check at
enqueue, retention purge (tokens 7d past expiry, outbox 90d),
export/delete cascade. Token-mail outbox bodies are stored
redacted and never re-sent. Staff invites landed Dec 13, 2026:
owner-only create/revoke on the onboarding embed page, hashed
single-use 7-day token, one pending per email per tenant, 20/day
per-tenant cap, copy-link shown to the owner while mail is off and
the email sent only when mail is enabled; accept at `/invite/<token>`
(GET confirm, scanner-safe) requires signing in with the invited
email and grants a staff membership on that tenant only.
Not built: provider bounce/complaint
webhook, digest overflow, notification prefs UI
(`users.notify_email` column exists, default on). Signup copy and
the login forgot-password link switch only when mail is enabled.
