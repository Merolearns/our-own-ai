"""Merolearns Studio sales tools. Handlers take (args, ctx) and return
JSON-able dicts; a ToolError becomes an isError result the model can read.

The studio has NO booking backend and NO Cal.com API integration, so
there is deliberately no booking, payment, or quote tool here. The agent
LINKS the intro-call booking page; it never books. The two tools below
are the whole set:

- capture_lead: record a qualified lead (the five qualification answers
  plus contact details). Staff follow up by phone until the lead
  resolves yes or no. This is the main tool — it is how a chat with a
  stranger becomes a staff phone call. Partial information is still
  filed. The lead is scored deterministically in code (never by the
  model) so staff can work the queue hottest-first; the score is
  internal and is never told to the prospect. Contact details are PII:
  they are stored only in the leads table (staff-only), the tool result
  never echoes them back, and structured copies in tool-call logs redact
  the contact keys (store._redact).
- lookup_demo: match a prospect's city + business type against the demo
  library data file (data/sales/demo-sites.md — the file, not the live
  site) and return matching free concept mockups with the disclaimer
  attached. A demo is a mockup concept, never a client and never an
  affiliation; the disclaimer rides on every result so no caller can
  drop it. A city outside the demo regions matches nothing in the
  library and still gets the fresh-demo offer.
"""

import re
from pathlib import Path

import store
from tools.parcelco import ToolError

BOOKING_URL = "https://cal.com/merolearns/15-minute-intro-call"
LIBRARY_URL = "https://merolearns.github.io/demo-sites/"
DISCLAIMER = (
    "Every demo is a free concept mockup built to show what a website "
    "could look like. Demos are not affiliated with the business, and "
    "the business is not a client."
)
DATA_FILE = Path(__file__).parent.parent / "data" / "sales" / "demo-sites.md"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_DIGITS = re.compile(r"\d")

REGION_LINE = re.compile(r"- (.+?) \(([^)]*)\): \*\*(\d+) demos\*\*")
TYPE_LINE = re.compile(
    r"- (.+?): (?:the largest group \(about (\d+)\)|about (\d+))\. Examples: (.+?)\.(?= - | ##|$)"
)
OC_EXAMPLES_LINE = re.compile(r"Orange County examples: (.+?)\.(?= Category counts|$)")

# Business-type keywords -> the type-group label words in demo-sites.md.
TYPE_KEYWORDS = {
    "barber": "hair",
    "salon": "hair",
    "hair": "hair",
    "nail": "hair",
    "beauty": "hair",
    "clean": "cleaning",
    "housekeep": "cleaning",
    "handyman": "handyman",
    "home repair": "handyman",
    "bakery": "bakery",
    "cafe": "bakery",
    "coffee": "bakery",
    "dessert": "bakery",
    "plumb": "plumbing",
}
# Types the library covers without named examples in the data file.
KNOWN_TYPES_WITHOUT_EXAMPLES = ("hvac", "electrical", "electrician", "roofing",
                                "roofer", "pest", "landscap")
GOAL_KEYWORDS = ("booking", "appointment", "order", "call", "lead", "customer",
                 "menu", "gallery", "quote")


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _parse_library():
    """Read data/sales/demo-sites.md into regions + type groups.

    The data file is the source of truth (read Nov 8, 2026; counts are
    approximate tallies from the index titles, never exact). Parsing it
    at call time means a corrected data file corrects the tool.
    """
    # The markdown wraps long lines; collapse whitespace so the list
    # entries parse as single logical lines. Parse inside each section
    # so preamble bullets can never bleed into a region or type label.
    text = re.sub(r"\s+", " ", DATA_FILE.read_text(encoding="utf-8"))
    region_text = text.split("## Demos by region", 1)[-1].split("## Business types", 1)[0]
    type_text = text.split("## Business types covered", 1)[-1]
    regions = []
    for name, cities, count in REGION_LINE.findall(region_text):
        regions.append(
            {
                "name": name.strip(),
                "cities": [c.strip() for c in cities.split(",")],
                "demo_count_approx": int(count),
            }
        )
    type_groups = []
    for label, largest, about, examples in TYPE_LINE.findall(type_text):
        type_groups.append(
            {
                "label": label.strip(),
                "count_approx": int(largest or about),
                "examples": [e.strip() for e in examples.split(",")],
            }
        )
    oc_examples = []
    match = OC_EXAMPLES_LINE.search(type_text)
    if match:
        # Entries are "Name (City)" joined by ", " — but one entry
        # (Irvine Plumbing and Drain) carries no city, so regroup by
        # the closing parenthesis instead of splitting blindly.
        pending = []
        for token in match.group(1).split(", "):
            pending.append(token)
            if token.endswith(")"):
                joined = ", ".join(pending)
                name, _sep, city = joined.rpartition(" (")
                oc_examples.append(
                    {"name": name.strip(), "city": city.rstrip(")").strip()}
                )
                pending = []
        for token in pending:  # trailing entry without a city
            oc_examples.append({"name": token.strip(), "city": None})
    return regions, type_groups, oc_examples


def _match_region(regions, city):
    wanted = _norm(city)
    if not wanted:
        return None
    for region in regions:
        if wanted == _norm(region["name"]):
            return region
        if any(wanted == _norm(c) for c in region["cities"]):
            return region
    return None


def _match_type(type_groups, business_type):
    wanted = _norm(business_type)
    if not wanted:
        return None, False
    for keyword, label_word in TYPE_KEYWORDS.items():
        if keyword in wanted:
            for group in type_groups:
                if label_word in _norm(group["label"]):
                    return group, True
    if any(word in wanted for word in KNOWN_TYPES_WITHOUT_EXAMPLES):
        return None, True
    return None, False


def lookup_demo(args, ctx):
    """Match city + business type against the demo library data file."""
    city = (args.get("city") or "").strip()
    business_type = (args.get("business_type") or "").strip()
    if not city and not business_type:
        raise ToolError(
            "I need a city or a business type to look up a demo. "
            "Ask the prospect for both."
        )
    regions, type_groups, oc_examples = _parse_library()
    region = _match_region(regions, city)
    group, type_known = _match_type(type_groups, business_type)

    examples = []
    if region and _norm(region["name"]).startswith("orange county") and city:
        examples = [
            e for e in oc_examples if _norm(e["city"]) == _norm(city)
        ]
    if group:
        for name in group["examples"]:
            if not any(_norm(e["name"]) == _norm(name) for e in examples):
                examples.append({"name": name, "city": None})
    examples = examples[:3]

    facts = (ctx.get("config") or {}).get("facts") or {}
    business = facts.get("business_name") or "Merolearns Studio"
    matched = bool(region or group)
    if matched:
        note = (
            "These are free concept mockups from the demo library. "
            f"On the intro call, {business} walks through a demo "
            "built for the prospect's own business."
        )
    else:
        note = (
            "No library demo matches yet — that is fine. "
            f"{business} builds a fresh free demo for the prospect's own "
            "business before the intro call."
        )
    return {
        "matched": matched,
        "city": city or None,
        "business_type": business_type or None,
        "region": region["name"] if region else None,
        "region_demo_count_approx": region["demo_count_approx"] if region else None,
        "counts_are_approximate": True,
        "type_known": type_known,
        "examples": examples,
        "disclaimer": DISCLAIMER,
        "library_url": facts.get("demo_library_url") or LIBRARY_URL,
        "booking_url": facts.get("booking_url") or BOOKING_URL,
        "fresh_demo_offer": True,
        "note": note,
    }


def score_lead(args, region_matched):
    """Deterministic lead score 0-100 from the five qualification answers
    plus contact reachability. Code, never the model: the same answers
    always score the same, and every point carries its reason so staff
    can see why a lead ranks where it does. Bands: hot >= 70 (call
    first), warm >= 40, cold below that. The score is internal
    prioritization — the agent never tells a prospect their score."""
    score = 0
    reasons = []
    business_type = (args.get("business_type") or "").strip()
    if business_type:
        score += 15
        reasons.append("business type given")
        _group, type_known = _match_type(_parse_library()[1], business_type)
        if type_known:
            score += 10
            reasons.append("business type matches demo library categories")
    if (args.get("city") or "").strip():
        score += 15
        reasons.append("city given")
        if region_matched:
            score += 10
            reasons.append("city is in a demo region")
    has_website = args.get("has_website")
    if has_website is False:
        score += 20
        reasons.append("no current website — needs a site")
        reasons.append("has_website: no")
    elif has_website is True:
        score += 10
        reasons.append("has a website — redesign candidate")
        reasons.append("has_website: yes")
    # Setter alignment (spec section 4): stored reason only, no score
    # change. Q3 answer: yes / unclear / no.
    decision_maker = args.get("decision_maker")
    if decision_maker in ("yes", "unclear", "no"):
        reasons.append(f"decision_maker: {decision_maker}")
    goal = _norm(args.get("goal"))
    if goal:
        score += 10
        reasons.append("goal given")
        if any(word in goal for word in GOAL_KEYWORDS):
            score += 5
            reasons.append("goal is concrete (bookings, orders, calls or leads)")
    timeline = _norm(args.get("timeline"))
    if timeline:
        if any(w in timeline for w in ("asap", "as soon", "immediately",
                                        "right away", "this week", "this month",
                                        "urgent")):
            score += 20
            reasons.append("timeline is urgent")
        elif any(w in timeline for w in ("next month", "soon", "few weeks",
                                          "few months", "1-3", "couple")):
            score += 12
            reasons.append("timeline is near-term")
        elif any(w in timeline for w in ("exploring", "just looking",
                                          "no rush", "later", "someday")):
            score += 5
            reasons.append("timeline is exploratory")
        else:
            score += 8
            reasons.append("timeline given")
    if (args.get("phone") or "").strip():
        score += 10
        reasons.append("phone given — staff can call")
    if (args.get("email") or "").strip():
        score += 10
        reasons.append("email given")
    if (args.get("contact_name") or "").strip():
        score += 5
        reasons.append("contact name given")
    score = min(score, 100)
    band = "hot" if score >= 70 else "warm" if score >= 40 else "cold"
    return score, band, reasons


def capture_lead(args, ctx):
    """Record a qualified lead for staff phone follow-up.

    Partial information is still filed — a partial lead beats a dropped
    one, and staff ask for the rest on the call. Contact details are
    validated (a malformed email or phone is refused, never stored as
    if it worked) and never echoed in the result.
    """
    email = (args.get("email") or "").strip()
    if email and not EMAIL_RE.match(email):
        raise ToolError(
            "That email address doesn't look complete, so I haven't saved "
            "it. Ask the prospect to check it, or take a phone number instead."
        )
    phone = (args.get("phone") or "").strip()
    if phone and not 7 <= len(PHONE_DIGITS.findall(phone)) <= 15:
        raise ToolError(
            "That phone number doesn't look complete, so I haven't saved "
            "it. Ask the prospect to check it."
        )
    decision_maker = args.get("decision_maker")
    if decision_maker is not None and decision_maker not in (
        "yes", "unclear", "no"
    ):
        raise ToolError(
            "decision_maker must be 'yes', 'unclear' or 'no'. Ask whether "
            "the prospect decides on this or someone else is involved."
        )
    fields = {
        key: args.get(key)
        for key in ("business_type", "city", "has_website", "goal", "timeline",
                    "contact_name", "phone", "email")
    }
    if not any(v not in (None, "") for v in fields.values()):
        raise ToolError(
            "There is nothing to file yet. Ask the qualification questions "
            "first: business type, city, current website, goal, timeline, "
            "and a phone number or email."
        )

    demo = None
    region_matched = False
    if fields["city"] or fields["business_type"]:
        demo = lookup_demo(
            {"city": fields["city"] or "", "business_type": fields["business_type"] or ""},
            ctx,
        )
        region_matched = demo["region"] is not None
    score, band, reasons = score_lead(args, region_matched)

    lead_id = store.create_lead(
        ctx["db_path"],
        {
            "agent_id": ctx.get("agent", "sales"),
            "user_id": ctx.get("user_id"),
            "session_id": ctx.get("session_id"),
            "business_type": fields["business_type"],
            "city": fields["city"],
            "has_website": fields["has_website"],
            "goal": fields["goal"],
            "timeline": fields["timeline"],
            "contact_name": fields["contact_name"],
            "phone": fields["phone"],
            "email": fields["email"],
            "score": score,
            "score_band": band,
            "score_reasons": reasons,
            "matched_demo": demo,
            "decision_maker": decision_maker,
        },
    )
    missing = [
        label
        for key, label in (
            ("business_type", "what type of business they run"),
            ("city", "what city the business is in"),
            ("has_website", "whether they have a current website"),
            ("goal", "what they want the site to do"),
            ("timeline", "their timeline"),
        )
        if fields[key] in (None, "")
    ]
    if not fields["phone"] and not fields["email"]:
        missing.append("a phone number or email for follow-up")
    return {
        "status": "captured",
        "lead_id": lead_id,
        "lead_status": "new",
        "score": score,
        "score_band": band,
        "missing_fields": missing,
        "business_type": fields["business_type"],
        "city": fields["city"],
        "has_contact": bool(fields["phone"] or fields["email"]),
        "demo_match": demo,
        "business_name": ((ctx.get("config") or {}).get("facts") or {}).get(
            "business_name"
        )
        or "Merolearns Studio",
        "booking_url": ((ctx.get("config") or {}).get("facts") or {}).get(
            "booking_url"
        )
        or BOOKING_URL,
        "next_step": (
            f"{((ctx.get('config') or {}).get('facts') or {}).get('business_name') or 'Merolearns Studio'} "
            "staff will follow up by phone. The "
            "prospect can also book a 15-minute intro call at the "
            "booking link."
        ),
    }


TOOLS = {
    "capture_lead": {
        "description": (
            "Record a qualified sales lead for Merolearns Studio staff to "
            "follow up by phone. Use once the prospect has answered any of "
            "the qualification questions (business type, city, current "
            "website, goal, timeline) or given contact details. Partial "
            "information is still filed. The lead is scored in code for "
            "staff prioritization; never tell the prospect their score, "
            "and never repeat their phone number or email back to them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "business_type": {
                    "type": "string",
                    "description": "Type of business the prospect runs, if given.",
                },
                "city": {
                    "type": "string",
                    "description": "City the business is in, if given.",
                },
                "has_website": {
                    "type": "boolean",
                    "description": "True if they have a current website, false if not.",
                },
                "goal": {
                    "type": "string",
                    "description": "What they want the site to do, in their words.",
                },
                "timeline": {
                    "type": "string",
                    "description": "When they want it, in their words.",
                },
                "decision_maker": {
                    "type": "string",
                    "enum": ["yes", "unclear", "no"],
                    "description": (
                        "Whether the prospect decides on this: 'yes' if "
                        "they decide, 'no' if someone else is involved, "
                        "'unclear' if it has not come up."
                    ),
                },
                "contact_name": {
                    "type": "string",
                    "description": "Prospect's name, if they gave it.",
                },
                "phone": {
                    "type": "string",
                    "description": "Callback phone number, if they gave it.",
                },
                "email": {
                    "type": "string",
                    "description": "Email address, if they gave it.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        "handler": capture_lead,
        "side_effect": True,
        "risky": False,
    },
    "lookup_demo": {
        "description": (
            "Look up free demo mockups for a prospect's city and business "
            "type in the Merolearns Studio demo library. Returns matching "
            "mockups with the disclaimer that demos are free concept "
            "mockups, not clients. A city outside the demo regions matches "
            "nothing and still gets the fresh-demo offer — qualify the "
            "prospect normally either way."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "City the prospect's business is in, if given.",
                },
                "business_type": {
                    "type": "string",
                    "description": "Type of business, if given.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        "handler": lookup_demo,
        "side_effect": False,
        "risky": False,
    },
}
