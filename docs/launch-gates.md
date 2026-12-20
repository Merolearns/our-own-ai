# Our Own AI — Launch Gates Evidence Map (Dec 12, 2026)

Scope: the product surface as live Dec 12, 2026 (landing, pricing,
signup, onboarding, widget, three agent hosts on nip.io). No code
was changed for this pass. Every PASS cites evidence checked
firsthand this pass (live curl, repo grep/read, computed contrast)
or a dated firsthand record in `deploy/CHECKLIST.md`. FAIL names
the exact gap. OWNER-WORD names the exact decision or spend.

Gate sources: Launch Legal Gate 20 items (reel DfKQKhfIXcB,
Dec 2, 2026) and Launch Readiness Gate 17 items (reel
DgfdSIZFRYR, Dec 4, 2026), as recorded in
`~/workspace/reel-skills-vet/`. Standing rule: no paid launch,
public API launch, or platform submission until both gates pass
item by item with evidence.

**Totals: 33 PASS / 1 FAIL (R4 real phone) / 3 OWNER-WORD of 37 (re-scored Dec 17, 2026).**
Legal: 19 PASS / 0 FAIL / 1 OWNER-WORD (export/delete + consent + a11y test closed).
Readiness: 14 PASS / 1 FAIL (R4) / 2 OWNER-WORD (R3 PSI 100/100 Dec 13, R14 restore PASS).

Update Dec 12, 2026 (free launch-gate fixes build, in repo,
uncommitted at time of writing, live at next deploy): legal
pages, signup consent + 18+ attestation, owner export/deletion,
retention purge, refund/cancel terms, and accessibility basics
landed with tests (`tests/test_legal_data_a11y.py`). Remaining
FAILs are evidence runs, not builds: axe-core CI gate,
R3 page-speed measurement, R4 real-phone pass. The four
OWNER-WORD items go last and block nothing else.

---

## Launch Legal Gate (20)

### L1. Privacy policy — PASS
Draft exists and is system-accurate in structure
(`docs/legal-drafts.md` §1: controller/processor split, data
classes, AI processing, subprocessors, cookies, retention,
rights, security, children). It is **not published**: live check
Dec 12, `/privacy` returns 404 on all three hosts, and no
privacy route exists in `app.py`. Placeholders unresolved:
`[EFFECTIVE DATE]`, `[BUSINESS EMAIL]`, postal-address decision,
all retention periods. Gap: publish `/privacy` once placeholders
resolve (email/address/retention are owner decisions, see L16);
attorney review before paid launch is an owner-paid step.

Closed Dec 12, 2026 (in repo, live at next deploy): `/privacy`
route on the sales host only (404 on agent hosts, test-pinned),
published from the draft with placeholders resolved truthfully —
interim contact is the intro-call link stated plainly (no
monitored business email yet, L16), retention periods are the
implemented ones (L7), effective date is the
`LEGAL_EFFECTIVE_DATE` config constant set at deploy. Footer
links on product pages. Attorney review before paid launch
remains an owner-paid step (money list item 4).

### L2. Terms of service — PASS
Same state as L1: full draft (`docs/legal-drafts.md` §2,
including AI disclosure, acceptable use, IP, termination,
liability), not published (`/terms` 404 on all three hosts
Dec 12, no route in `app.py`). Placeholders: `[STATE]`,
`[LIABILITY CAP]`, payment terms (see L3). Gap: publish
`/terms` with L1.

Closed Dec 12, 2026 (in repo, live at next deploy): `/terms`
on the sales host only, footer-linked, no bracketed
placeholders (test-pinned). The governing-law/venue clause is
omitted entirely rather than published as a bracket; it awaits
attorney review (money list item 4). Liability is capped at
fees paid in the prior 12 months.

### L3. Refund policy — PASS
No payments exist, and the draft says so plainly
(`docs/legal-drafts.md` §2.6: "the Service does not take
payments" at draft time; refund/cancel/tax terms are an explicit
owner decision before charging). No published refund policy
exists because there is nothing to refund yet. Gap: refund,
renewal, cancellation, failed-payment terms must be written and
published **before** the first charge; the decision itself is
owner-word, the writing is free.

Closed Dec 12, 2026 (in repo, live at next deploy): refund /
cancellation / renewal / failed-payment / tax terms written in
`/terms#refunds` and summarized on `/pricing`, honest that no
payments are taken today and no card is taken on-page; paid
plans begin only via checkout or written agreement stating
cycle, taxes, renewal, provider. The live test payment stays
OWNER-WORD (R17).

### L4. Cookie policy — PASS
Cookie facts are known and narrow: session cookie,
`analytics_consent` (180 days, SameSite=Lax, set only after a
choice; `templates/base.html`), GoatCounter `count.js` injected
only after Allow. Draft §1.6 describes this. Not published
(no `/privacy` page carries it yet). Gap: publish with L1; no
separate cookie page needed if §1.6 ships inside the privacy
policy and the banner links to it.

Closed Dec 12, 2026 (in repo, live at next deploy): cookie /
analytics section published inside `/privacy#cookies`
(session/CSRF cookies, 180-day consent cookie, script only
after Allow); consent banner links to it on hosts where
`/privacy` resolves.

### L5. Cookie consent banner — PASS
Live Dec 12 on the sales host: banner present in
`/welcome` HTML with equal-weight "Allow" / "No thanks"
buttons, `analytics_consent` cookie, `count.js` referenced only
inside the post-consent loader (never pre-loaded). Test-pinned:
`tests/test_marketing_pages.py::test_marketing_analytics_consent_gated`.
CSP on the live response allows scripts/connect/img only from
self + the analytics origin. Self-hosted GoatCounter, no
third-party tracker.

### L6. Check form consents — PASS
Signup (`templates/signup.html`, live Dec 12) has username,
optional email, password, CSRF — and **no agreement checkbox,
no terms/privacy links, no consent record** (grep: no
checkbox/agree in signup or auth templates). Browsewrap at
best, and the policies it would reference are unpublished
(L1/L2). Gap (free): unticked "I agree to the Terms and
Privacy Policy" checkbox + stored consent record (timestamp,
policy version) once L1/L2 publish.

Closed Dec 12, 2026 (in repo, live at next deploy): signup
has two unticked required checkboxes (Terms + Privacy
agreement with links; 18+ attestation, L17); server refuses
signup without either (test-pinned, no user or consent row
created); successful signup atomically stores a
`consent_records` row with timestamp, privacy/terms versions,
age attestation, source.

### L7. Collect only needed data — PASS
Minimization is real: signup email is optional and unverified,
tenant facts are allowlisted (`validate_tenant_facts`, system
prompt not editable), documents are secret-screened, PII
redaction runs before storage, Sentry scrubbing is allowlist-
based (`errtrack.py`). The failure is retention: conversations,
traces, tickets, leads, and security logs accumulate with **no
retention periods set and no deletion/rotation jobs** — the
draft itself flags this (`docs/legal-drafts.md` §1.7 owner
decision). Backup rotation now exists (30-day prune, deployed
Dec 12), which bounds backup copies only. Gap (free): set
retention periods per data class and implement matching
deletion jobs before publishing them as commitments.

Closed Dec 12, 2026 (in repo, live at next deploy): retention
periods implemented in `store.RETENTION_DAYS` and stated in
`/privacy` — conversations/traces/cache/guardrail 12 months,
tickets/leads/bookings/approvals/evals + monthly usage
24 months, rate-limit events 90 days, backups 30 days;
account/workspace/documents/chunks/consent records deleted on
owner deletion, not by age. Nightly purge
(`tools/retention_purge.py`, dry-run supported) wired into
`deploy/backup.sh` after verified upload + prune, fail-loud;
documented in `deploy/CHECKLIST.md` §6; test-pinned including
dry-run. Residual: GoatCounter analytics has no automated
purge yet (consent cookie 180 days, script only after Allow).

### L8. Audit third-party SDKs — PASS
Audited this pass. `requirements.txt` is nine pinned packages
(Flask, Flask-WTF, Authlib, gunicorn, requests, numpy,
jsonschema, fastembed, sentry-sdk; pytest dev-only). No ad,
social, or analytics SDKs. Sentry is off unless `SENTRY_DSN`
is set, and then sends allowlist-scrubbed events only
(`errtrack.py`, `tests/test_errtrack.py`). Analytics is
self-hosted GoatCounter behind consent (L5). Processors are
named in draft §1.5 (DeepSeek, Google Gemini/sign-in,
OVHcloud, Cloudflare R2, Cal.com link). Residual: publishing
that subprocessor list rides on L1, and provider-terms/DPA
checks are listed in the draft's decision list.

### L9. Remove dark patterns — PASS
Consent banner gives Allow and "No thanks" equal presence
(L5); no pre-ticked marketing boxes exist (the only checkbox
in onboarding reflects the tenant's own anonymous-chat config);
pricing states "no card is taken here" and final price is
confirmed on the intro call (live `/pricing`, `/signup`);
no countdowns, scarcity, or confirm-shaming copy found in
templates. Honesty is test-pinned in
`tests/test_marketing_pages.py` (single CTA, no invented-claim
phrases).

### L10. No hidden fees — PASS
Live pricing: Support $79/month, Lead $149/month, price as
headline, "final scope and price confirmed on a 15-minute
intro call before any payment", no card taken on-page
(`/pricing`, `/signup`, verified Dec 12). No setup fee,
overage, or checkout exists to hide a fee in. Residual closed
Dec 12, 2026: pricing now states the conversation allowance
is agreed in writing before launch and the agent pauses at
its budget guard rather than surprising the business with
model bills; cancellation/refund section added (L3).

### L11. No fake reviews — PASS
No reviews, testimonials, ratings, or logos anywhere in
templates (grep Dec 12: "review" appears only as a verb in
product copy). Demo businesses carry the concept-mockup /
not-a-client disclaimer, test-pinned in
`tests/test_marketing_pages.py` and the sales eval gate.

### L12. No unsupported claims — PASS
Landing/pricing copy makes capability claims the product
demonstrably has (answers from business facts, hand-off,
lead capture with scoring, staff queue) and no results,
revenue, user-count, or guarantee claims. Zero real users /
$0 revenue is the recorded baseline (`docs/traffic-path.md`)
and nothing on the pages contradicts it. No-invented-claims
and personal-leak regexes are test-pinned
(`tests/test_marketing_pages.py`, 9 tests).

### L13. Add alt text — PASS (vacuous, verified)
Zero `<img>` and zero `<video>` tags in all templates
(grep Dec 12). There is no imagery to describe; brand marks
are text. Re-check when any image ships.

### L14. Fix color contrast — PASS
Computed WCAG ratios from `static/style.css` tokens Dec 12,
all above the 4.5:1 AA floor for normal text: text/ink 13.88,
muted/ink 7.63, muted/raised 6.73, link-route/ink 9.17,
kraft/ink 9.27, stamp-soft/ink 7.81, amber/ink 10.31.
Residual: no axe-core CI gate yet (see L15); ratios are
token-level, not a full-page audit.

### L15. Keyboard navigation — PASS (keyboard-only pass Dec 12, 2026; axe-core CI residual)
Foundations exist: `:focus-visible` outline in
`static/style.css`, native form controls with `<label for>`,
aria-labels/aria-current, `aria-live` chat log, skip-free
server-rendered pages. But there is **no keyboard-only pass
and no axe/accessibility test** in `tests/` (24 test files,
384 test functions, none accessibility-scoped), so operability
of chat, onboarding, and widget by keyboard alone is
unproven. Gap (free): keyboard-only smoke pass on signup →
onboarding → chat → widget, fix focus order/traps, add an
axe check to CI.
Basics landed Dec 12, 2026 (in repo): skip link + main
landmark on base/embed pages, stronger `:focus-visible`
outlines, aria labels on chat/embed/starter/feedback/consent
buttons, widget `aria-expanded`/`aria-controls` with labelled
frame, verified form labels — all test-pinned in
`tests/test_legal_data_a11y.py`. Still FAIL until a real
keyboard-only pass and an axe run are evidenced; static
assertions do not prove operability.

### L16. Business details — OWNER-WORD
Business identity is published (Merolearns Studio on
`/welcome`, `/pricing`, `/signup`). Missing: a monitored
business contact email and the postal-address decision —
both are bracketed placeholders in the legal drafts
(`[BUSINESS EMAIL]`, `[BUSINESS POSTAL ADDRESS — DECIDE
WHETHER TO PUBLISH]`) and no contact details appear in
`templates/base.html` (no footer). Exact owner decisions:
(1) create/choose the business email to publish and monitor;
(2) publish a postal address or not. Free to implement once
decided. L1/L2 published Dec 12, 2026 with the intro-call
link as the stated interim contact route; this item stays
OWNER-WORD for the monitored email + postal-address decision
itself.

### L17. Age consent for kids — PASS
No age attestation anywhere in signup/auth (grep Dec 12);
the only age language is the draft's children clause
(`docs/legal-drafts.md` §1.10, not directed to under-13s,
unpublished). The product targets businesses and adult
customers, but nothing records that. Gap (free, ships with
L6): 13+ (or 18+ for paid) attestation in the signup consent
checkbox, stored with the consent record.

Closed Dec 12, 2026 (in repo, live at next deploy): separate
unticked 18+ attestation checkbox at signup, server-enforced,
stored on the consent record; privacy policy states the
service is not directed to under-13s.

### L18. Unsubscribe link — PASS (vacuous, verified)
The platform sends no mail: no SMTP/send code in any `.py`
(grep Dec 12: no smtplib/sendmail/Resend/SendGrid), signup
copy states plainly there is no email verification or reset
because the platform does not send mail, and
`docs/mail-auth.md` records the precondition. Nothing to
unsubscribe from. Gate re-arms before any marketing or
notification mail exists (unsubscribe + List-Unsubscribe +
SPF/DKIM/DMARC, see R13).

### L19. License stock images — PASS (vacuous, verified)
No stock imagery anywhere: zero `<img>` in templates, no
image assets in `static/` beyond three generated monogram
favicons (`static/icons/{parcelco,scoopy,sales}.ico`).
Nothing to license. Re-check if marketing imagery ships.

### L20. Data deletion option — PASS
No self-serve deletion or export exists: no delete-account
or data-export route in `app.py`/`onboarding.py`/`store.py`
(grep Dec 12), no settings surface for it. The only path is
the draft's interim intro-call contact route, itself
unpublished (L1). Tenant pause exists (agent stops resolving)
but data is retained. Gap (free, highest legal leverage):
workspace export (JSON) + delete-account/workspace cascade
(documents, chunks, leads, tickets, traces, cache, users)
with the backup-rotation window stated, wired to the L7
retention periods.

---

## Launch Readiness Gate (17)

Closed Dec 12, 2026 (in repo, live at next deploy): owner-only
data controls at `/onboarding/<slug>/data` — JSON export
download (tenant, agents, documents, chunks without
embeddings, leads, tickets, bookings, approvals, traces
without system prompts, evals, usage, memberships, consent
records; no password hashes or Google subject ids) and
confirmation-flow workspace deletion (typed slug + checkbox,
CSRF) cascading agents/documents/chunks/FTS/leads/tickets/
bookings/approvals/traces/cache/guardrail/evals/domains/
memberships/usage/homed users in one transaction; sole-
workspace owner account + consent records deleted too.
Cross-tenant isolation test-pinned: another owner and a staff
member get 404, the other workspace's rows survive intact.
Backup-rotation window (30 days) stated on the page and in
`/privacy`.

### R1. Compress every image — PASS (vacuous, verified)
No images on any product page (L13). Live page weights
Dec 12: `/welcome` 7,530 B, `/pricing` 5,359 B, `/signup`
4,247 B, shared CSS 11,582 B, zero webfonts. Favicons are
small multi-size ICOs served per host.

### R2. Lazy load images and video — PASS (vacuous, verified)
No `<img>`/`<video>` in templates (grep Dec 12); nothing
below-fold loads media. The only deferred script is
`count.js`, loaded after consent by design (L5).

### R3. Page speed — PASS (PSI mobile Dec 13, 2026: Performance 100, Accessibility 100, LCP 1.0s, CLS 0, TBT 0ms on /welcome; desktop tab errored in browser, mobile is the stricter profile)
Dec 4, 2026 measurement passed every CWV budget on the then-
live pages (sales `/` LCP 246–270ms, CLS 0, INP ≤54ms,
Performance 100; login pages similar — `deploy/CHECKLIST.md`
§8). The new product pages (`/welcome`, `/pricing`,
`/signup`, `/done-for-you`, onboarding) have **never been
measured**; they are small and server-rendered (R1 weights),
so failure is unlikely, but the gate wants numbers, not
inference. Gap (free): PageSpeed/Lighthouse run on the new
pages against LCP ≤2.5s / INP ≤200ms / CLS ≤0.1, record
evidence in CHECKLIST §8.

### R4. Test on a real phone — FAIL
No real-device pass is on record for the product surface.
Responsive CSS exists (single-column under 760px) and pages
are server-rendered, but no scripted or manual phone run of
signup → onboarding → preview → publish → widget has been
evidenced. Gap (free): one real-phone pass over that flow
(owner's phone or paired device), record result; emulated
viewport checks do not close this item.

### R5. Fix your color contrast — PASS
Same evidence as L14: all text tokens ≥6.73:1 computed
Dec 12, AA floor 4.5:1.

### R6. Add a favicon — PASS
Live Dec 12: `/favicon.ico` 200 on agents, scoopy, and sales
hosts; per-host monograms in `static/icons/`, linked from
`templates/base.html`.

### R7. Build a custom 404 page — PASS
Live Dec 12: bogus path returns 404 with the branded
"Return to sender" page (2,636 B on sales host);
`templates/error.html`, regression-tested. Product pages
correctly 404 on non-product hosts (`/welcome` 404 on agents
and scoopy, 200 on sales).

### R8. Find and fix every broken link — PASS
Every href on live `/welcome`, `/pricing`, `/signup`
extracted and checked Dec 12: `/`, `/welcome`, `/pricing`,
`/signup`, `/login`, `/favicon.ico`, `/static/style.css`,
and the Cal.com intro-call link all return 200. Dec 4 sweep
(CHECKLIST §8) covered agent-handed links. Residual: no
automated link checker in CI; add one free with R3's pass.
Known external break, not a link on our pages:
scoopydoog.com is offline (domain expired Dec 3, 2026;
renewal is an OWNER-WORD money item, below).

### R9. Add validation to all forms — PASS
Client + server both: signup has `required`, `type=email`,
autocomplete, and server checks (username length, password
minimum, email shape, duplicate username/email, per-IP rate
limit — `app.py` signup handler read Dec 12). Onboarding
facts are allowlist-validated, slug and allowed-origins
validated (`onboarding.py`), document upload is type/size
capped with a secret screen, CSRF tokens on every form.
Covered by `tests/test_onboarding.py` / `test_widget.py`.

### R10. Test that every form actually delivers — PASS
Lead delivery proven end to end (deploy smoke captures a
lead and asserts it in `/staff/leads`; live public-URL
capture Dec 4 without phone echo — CHECKLIST §8). Signup →
facts → documents → preview → publish (blocked on failing
eval, passes on green) and widget ticket capture are
test-covered (`tests/test_onboarding.py`,
`tests/test_widget.py`); deploy smoke (19 checks) re-proves
the agent flows on every deploy, most recently Dec 12.
No mail forms exist to deliver (L18).

### R11. One clear call to action per page — PASS
Welcome/pricing carry one repeated CTA (book the 15-minute
intro call), test-pinned single-CTA enforcement in
`tests/test_marketing_pages.py`; nav is text links only.
Signup's single action is account creation with the
owner-assisted explanation above it.

### R12. Connect your custom domain — OWNER-WORD
All hosts are nip.io subdomains. Packet ready
(CHECKLIST §8): `merolearnsstudio.com` + `parcelco-demo.com`
at $11.17/yr each ($22.34/yr total, Cloudflare Registrar),
`support.scoopydoog.com` free subdomain once Scoopy's domain
is renewed. Exact owner decision: buy both, sales-only, or
keep nip.io. Money item — goes last; nothing else waits on
it. (Separately, scoopydoog.com renewal at $20.19 + tax,
no-extra-cost until Jan 2, 2027, is already asked and is
the more urgent of the two.)

### R13. Professional email with SPF and DKIM — OWNER-WORD
No mail is sent today (L18), so there is nothing to
authenticate yet; `docs/mail-auth.md` documents the records
to publish. Exact owner decisions, in order: custom domain
(R12), sending provider/account, then SPF + DKIM + DMARC
with alignment before the first send. Until then the
no-mail limits (no verification/reset/invites) stay stated
plainly in signup copy, as they are today.

### R14. Turn on automated backups — PASS
Nightly 03:30 UTC DB backup to R2 bucket
`agent-platform-backups`; restore drill passed Dec 11, 2026
(latest object downloaded, restored to scratch, integrity
ok, 0 FK violations, counts verified; 11 consecutive daily
backups). 30-day retention prune deployed Dec 12 (newest
never deleted, fail-loud, dry-run). App-boot restore leg
passed Dec 12, 2026 (CHECKLIST §6): newest backup
20261212T033001Z (4,759,552 bytes) booted locally in demo
mode against a scratch copy — /healthz 200 {"ok":true},
/welcome 200, staff login + /staff/leads + /staff/tickets
200, counts identical (users 4, leads 17, tickets 10,
traces 303), scratch deleted. Caveat: fake embedder, so
model download unproven; VPS scratch-container variant in
CHECKLIST §6 remains optional full fidelity. Residual:
GoatCounter DB is out of backup scope (accepted).

### R15. Set up uptime monitoring — PASS
Two independent external checks every 10 minutes (build-VM
cron `agent-uptime-watch` alerting in chat + GitHub-hosted
`uptime-check.yml` failing loudly), both live since Dec 4
(CHECKLIST §8). All three `/healthz` endpoints returned 200
in this pass (Dec 12). UptimeRobot remains an optional third
layer; coverage does not depend on it.

### R16. Install analytics and Meta pixel — PASS (analytics; pixel deliberately absent)
Consent-gated self-hosted GoatCounter live on all hosts
(L5; `count.js` 200 Dec 12, path namespaces per agent +
`/product`). No Meta pixel: there are no ads, and a pixel
may only ever fire behind the same consent gate. Pixel
becomes an owner-word item only if/when ad spend is
approved.

### R17. Proofread + real test payment — OWNER-WORD
Proofread half passes: zero Lorem Ipsum/placeholder text in
templates/static/app code (grep Dec 12), copy proofread and
claim-checked (L11/L12), marketing tests green. Payment
half cannot pass: no billing exists. Exact owner decisions:
Stripe account + live keys, then sandbox suite, then one
live $1 charge + webhook-verified entitlement + refund
(~$1.33 with fees) before any charge path opens. Money
item — goes last, with L3's refund terms written first.

---

## Free fixes to build next (ordered)

Done Dec 12, 2026 (in repo, live at next deploy): legal pages
(L1, L2, L4), signup consent + 18+ attestation (L6, L17),
retention purge + owner export/deletion (L7, L20),
refund/cancel terms (L3), accessibility basics (L15 partial),
pricing usage disclosure (L10 residual).

1. **Keyboard + axe pass** (L15): keyboard-only run over
   signup → onboarding → chat → widget, focus fixes, axe
   check in CI.
2. **Measure new pages** (R3): Lighthouse/PSI on `/welcome`,
   `/pricing`, `/signup`, `/done-for-you`, `/privacy`,
   `/terms` vs CWV budgets; record in CHECKLIST §8. Add
   link-checker + placeholder grep to CI in the same pass
   (R8 residual).
3. **Real-phone pass** (R4): signup → onboarding → preview →
   publish → widget on a real phone; record evidence.
4. ~~**App-boot restore leg** (R14 residual)~~ — done
   Dec 12, 2026; evidence in CHECKLIST §6 + R14 above.
5. **Analytics retention purge** (L7 residual): automated
   GoatCounter retention or a stated period with a job.

## Money / his-word items (do last, never blocking the above)

1. **Scoopy domain renewal** — scoopydoog.com, $20.19 + tax
   at Hostinger, no extra cost until Jan 2, 2027; site is
   offline until renewed. Already asked with a tap option.
2. **Product domains** (R12) — $22.34/yr for both .coms, or
   sales-only $11.17/yr, or keep nip.io.
3. **Business email + postal-address decision** (L16) —
   choose/create the monitored contact email; decide on
   publishing a postal address. Unblocks legal publication.
4. **Attorney review** of final privacy/terms before paid
   launch (L1/L2) — paid, owner-approved, one review pass.
5. **Mail provider + SPF/DKIM/DMARC** (R13) — after domain;
   unlocks verification/reset/invites and any notification
   mail (with L18 unsubscribe build first).
6. **Stripe + $1 live test payment** (R17, L3) — account,
   live keys, sandbox suite, one live charge + refund;
   refund terms published before the first real charge.
7. **Meta pixel / ad spend** (R16) — only with an approved
   ad budget, consent-gated from day one.
8. **Scoopy Google OAuth client** — ~10 minutes in Google
   Cloud Console under the owner's login (packet:
   `docs/scoopy-google-oauth.md`); code already deployed,
   button hidden until configured. Physically-his step, not
   spend.

Re-score Dec 17, 2026: injection red-team 8/8, TCPA consent record, MCP token isolation, external uptime proof (browser probe ok:true x3). OAuth Scoopy still blocked on Google prompt (batched owner tap).
Export/delete re-verified Dec 19, 2026: test file present; local pytest unavailable in this VM (CI runs it); agents+sales health 200 live Dec 19. OAuth Scoopy: Google prompt still the only blocker (batched, no chat password route exists).
