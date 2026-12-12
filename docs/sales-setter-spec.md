# Sales Agent — AI Setter Spec (design, Dec 4, 2026)

Status: BUILT Dec 12, 2026. Setter prompt is lead.v2 (template) /
sales.v3 (seed literal, byte-identical render); lead.v1 / sales.v2
are the rollback pair. Eval gate: 31/31 demo mode (25 existing + 6
setter cases), delta 0.0 vs baseline, zero hard blockers. A
SkillEvaluator pass on the changed prompt is still owed before the
next prompt change; live-model behaviour is not proven by the demo
stand-in.

Source: Owen Rensland AI-agency training adoption (relayed Dec 4,
2026): speed-to-lead, qualification, booking tie-down, follow-up
cadence. Adapted to this platform's hard rules — the sales agent
never books, never quotes outside the intro-call qualifier, never
uses the owner's personal name or home address, and never echoes
contact details.

## What the agent does today

- Answers questions about Merolearns Studio from the knowledge base
  (services, demo library, process).
- `lookup_demo`: finds a concept mockup for the prospect's business
  type/area, always with the not-a-client disclaimer.
- `capture_lead`: stores business name/type, city, contact name,
  phone/email when offered; deterministic 0-100 score with stored
  reasons; status `new` in the staff queue.
- Links the 15-minute intro call (Cal.com). Never books.

## Setter upgrades (in priority order)

### 1. Speed-to-lead posture (conversation-level)

The agent already replies instantly (sub-60s bar enforced by the
deploy smoke). The setter upgrade is conversational: the first
reply to a business-owner message should (a) acknowledge the
business by type + city, (b) show or offer the matching demo
immediately, and (c) ask exactly one qualifying question. No
multi-question interrogation in one turn.

Qualifying questions, one at a time, in this order:
1. Do you have a website today, or would this be your first?
2. What is the main thing you want the site to do (calls, bookings,
   orders, credibility)?
3. Are you the person who decides on this, or is someone else
   involved?

Stop asking when the prospect volunteers contact details; capture
immediately in the same reply (v2 file-in-same-reply behavior).

### 2. Booking tie-down (link, never book)

After capture (or after a demo lookup with clear interest), the
close is a two-option tie-down that still only LINKS the calendar:

> "The next step is a free 15-minute intro call where we show you
> a demo built for [business type] in [city]. Mornings or
> afternoons usually better for you? Either way, you can grab a
> time here: [intro-call link]."

Rules:
- The link is the only booking mechanism. The agent never states
  a specific time as booked, never promises availability.
- Prices appear only with the intro-call qualifier (existing L4
  rule, unchanged).
- If the prospect declines the call, offer the demo link instead
  and capture the lead for follow-up. No pressure loop: one
  tie-down attempt per conversation, then help normally.

### 3. Follow-up cadence (staff-side, not agent-sent)

The agent sends no email or SMS (mail-auth precondition: no mail
sending exists in the platform today). Follow-up is a staff-queue
discipline recorded here so the queue workflow matches the setter
model:

- New lead: first touch within 5 minutes during business hours
  (speed-to-lead), else next business morning.
- Cadence for uncontacted leads: day 0 (call + text), day 1,
  day 3, day 7, day 14, then monthly. Each touch references the
  prospect's own demo concept, never a generic pitch.
- Queue statuses already support this: new -> contacted -> yes/no.
  A `follow_up_due` date on the lead row is the one schema change
  worth making (see Build list).

### 4. Qualification scoring alignment

The deterministic scorer already weights contactability, business
fit, and intent signals. Setter alignment adds two stored reasons
(no score change without an eval-visible reason):
- `decision_maker`: yes / unclear / no (from qualifying Q3).
- `has_website`: yes / no (no-website prospects are the studio's
  core offer).

## Build list (each gated)

1. `sales.v3` prompt: first-reply shape (acknowledge + demo + one
   qualifying question), tie-down wording, one-attempt rule.
   Gate: sales eval 25/25 + SkillEvaluator pass. Rollback: prompt
   pointer flip to sales.v2.
2. Eval cases for the new behaviors: tie-down present after
   capture; no second tie-down after decline; qualifying questions
   one at a time; no booked-time claims; hard blockers unchanged
   (name/address leak, unqualified price, phone echo).
3. Lead schema: `follow_up_due` date + staff queue sort by it.
   Gate: full test suite + a staff-queue test.
4. Scorer reasons: `decision_maker`, `has_website` stored reasons.
   Gate: scorer unit tests + sales eval.

## Explicitly out of scope

- Agent-sent email/SMS follow-ups (needs the mail-auth records
  published and a sending service chosen; separate decision).
- Calendar booking by the agent (Cal.com link only, unchanged).
- Any price, scarcity, or results claim beyond the qualified
  intro-call framing (Launch Legal Gate rules apply to agent copy
  exactly as to ads).
