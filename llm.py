"""Provider clients behind one chat() shape. Keys come from the environment only."""

import json
import os
import re
import uuid

import requests

from rag import STOPWORDS, WORD
from tools.registry import to_gemini_tools, to_openai_tools

DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

DEMO_LABEL = "demo mode — no live model"


class LLMError(Exception):
    def __init__(self, status, message, retryable, retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after


def _post(url, headers, body, timeout):
    """POST and return JSON, turning every failure into a typed LLMError."""
    try:
        response = requests.post(url, headers=headers, json=body, timeout=timeout)
    except requests.Timeout:
        raise LLMError(0, "request timed out", True)
    except requests.RequestException as exc:
        # The exception text can hold a full URL, so report the class only.
        raise LLMError(0, f"network error: {type(exc).__name__}", True)
    if response.status_code != 200:
        retry_after = response.headers.get("Retry-After", "")
        raise LLMError(
            response.status_code,
            f"provider returned HTTP {response.status_code}",
            response.status_code in RETRYABLE_STATUS,
            float(retry_after) if retry_after.replace(".", "", 1).isdigit() else None,
        )
    try:
        return response.json()
    except ValueError:
        raise LLMError(response.status_code, "provider returned invalid JSON", True)


def _result(text, tool_calls, prompt, completion, cached, model, provider, finish):
    return {
        "text": text or "",
        "tool_calls": tool_calls,
        "usage": {
            "prompt_tokens": prompt or 0,
            "completion_tokens": completion or 0,
            "cached_tokens": cached or 0,
        },
        "model": model,
        "provider": provider,
        "finish_reason": finish,
    }


class DeepSeekClient:
    provider = "deepseek"

    def __init__(self, api_key=None):
        self._key = api_key or os.environ.get("DEEPSEEK_API_KEY")

    def chat(self, messages, tools=None, model=None, timeout=30, temperature=0.2):
        body = {
            "model": model,
            "messages": self._wire(messages),
            "temperature": temperature,
        }
        if tools:
            body["tools"] = to_openai_tools(tools)
        data = _post(
            DEEPSEEK_URL, {"Authorization": f"Bearer {self._key}"}, body, timeout
        )
        return self._parse(data, model)

    @staticmethod
    def _wire(messages):
        wire = []
        for message in messages:
            if message["role"] == "assistant" and message.get("tool_calls"):
                wire.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        "tool_calls": [
                            {
                                "id": call["id"],
                                "type": "function",
                                "function": {
                                    "name": call["name"],
                                    "arguments": (
                                        call["arguments"]
                                        if isinstance(call["arguments"], str)
                                        else json.dumps(call["arguments"])
                                    ),
                                },
                            }
                            for call in message["tool_calls"]
                        ],
                    }
                )
            elif message["role"] == "tool":
                wire.append(
                    {
                        "role": "tool",
                        "tool_call_id": message["tool_call_id"],
                        "content": message["content"],
                    }
                )
            else:
                wire.append({"role": message["role"], "content": message["content"]})
        return wire

    def _parse(self, data, model):
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError(200, "unexpected response shape", True)
        calls = [
            {
                "id": call.get("id") or uuid.uuid4().hex,
                "name": call["function"]["name"],
                "arguments": call["function"]["arguments"],
            }
            for call in message.get("tool_calls") or []
        ]
        usage = data.get("usage") or {}
        return _result(
            message.get("content"),
            calls,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            usage.get("prompt_cache_hit_tokens"),
            data.get("model") or model,
            self.provider,
            choice.get("finish_reason"),
        )


class GeminiClient:
    provider = "gemini"

    def __init__(self, api_key=None):
        self._key = api_key or os.environ.get("GEMINI_API_KEY")

    @staticmethod
    def _supports_temperature(model):
        """Sampling params are deprecated for Gemini 3.5+ (ignored today, an
        error in future generations), so they are only sent to older models."""
        match = re.search(r"gemini-(\d+)", model or "")
        return not (match and int(match.group(1)) >= 3)

    def chat(self, messages, tools=None, model=None, timeout=30, temperature=0.2):
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {"contents": self._wire([m for m in messages if m["role"] != "system"])}
        if self._supports_temperature(model):
            body["generationConfig"] = {"temperature": temperature}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = to_gemini_tools(tools)
        # The key goes in a header because URLs end up in logs.
        data = _post(
            GEMINI_URL.format(model=model), {"x-goog-api-key": self._key}, body, timeout
        )
        return self._parse(data, model)

    @staticmethod
    def _wire(messages):
        contents = []
        for message in messages:
            if message["role"] == "tool":
                part = {
                    "functionResponse": {
                        "name": message["name"],
                        "response": {"result": message["content"]},
                    }
                }
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and "functionResponse" in contents[-1]["parts"][0]
                ):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            elif message["role"] == "assistant":
                parts = [{"text": message["content"]}] if message.get("content") else []
                for call in message.get("tool_calls") or []:
                    arguments = call["arguments"]
                    part = {
                        "functionCall": {
                            "name": call["name"],
                            "args": json.loads(arguments)
                            if isinstance(arguments, str)
                            else arguments,
                        }
                    }
                    if call.get("thought_signature"):
                        part["thoughtSignature"] = call["thought_signature"]
                    parts.append(part)
                contents.append({"role": "model", "parts": parts})
            else:
                contents.append(
                    {"role": "user", "parts": [{"text": message["content"]}]}
                )
        return contents

    def _parse(self, data, model):
        candidates = data.get("candidates") or []
        if not candidates:
            # Blocked by the provider's safety filter. Asking another model would dodge it.
            raise LLMError(400, "provider returned no answer (content blocked)", False)
        candidate = candidates[0]
        if candidate.get("finishReason") in (
            "SAFETY",
            "PROHIBITED_CONTENT",
            "RECITATION",
        ):
            raise LLMError(400, "provider blocked the content", False)
        text, calls = [], []
        for part in (candidate.get("content") or {}).get("parts") or []:
            if "text" in part and not part.get("thought"):
                text.append(part["text"])
            if "functionCall" in part:
                call = {
                    "id": part["functionCall"].get("id") or uuid.uuid4().hex,
                    "name": part["functionCall"]["name"],
                    "arguments": part["functionCall"].get("args") or {},
                }
                if part.get("thoughtSignature"):
                    call["thought_signature"] = part["thoughtSignature"]
                calls.append(call)
        usage = data.get("usageMetadata") or {}
        return _result(
            "".join(text),
            calls,
            usage.get("promptTokenCount"),
            usage.get("candidatesTokenCount"),
            usage.get("cachedContentTokenCount"),
            model,
            self.provider,
            candidate.get("finishReason"),
        )


ORDER_REF = re.compile(r"(?<![$\d.])#?\b(\d{4,})\b")
AMOUNT = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")
SOURCE = re.compile(
    r"^\[(\d+)\] [^\n]*\n<untrusted-data[^>]*>(.*?)</untrusted-data>", re.S | re.M
)
GREETING = re.compile(
    r"^\s*(hi|hello|hey|good (morning|afternoon|evening))\b[\s!.,]*$", re.I
)


class DemoClient:
    """Rule-based stand-in used when no API key is set. It is not a model: it
    reads intent with regexes and answers from templates and retrieved text.

    Agent-aware: the system prompt names the agent (Parcelco Nova or Scoopy
    Doog), and the stand-in answers for that agent only, with that agent's
    tools. Parcelco behaviour is unchanged."""

    provider = "demo"

    @staticmethod
    def _agent(messages):
        system = next(
            (m["content"] for m in messages if m["role"] == "system"), ""
        )
        if "Merolearns Studio" in system:
            return "sales"
        return "scoopy" if "Scoopy Doog" in system else "parcelco"

    @staticmethod
    def _tenant(messages):
        """(template, business_name) for a generic tenant agent, read
        from the template prompt's first line; (None, None) for the
        three seed agents, whose behaviour is unchanged."""
        system = next(
            (m["content"] for m in messages if m["role"] == "system"), ""
        )
        if "Merolearns Studio" in system or "Scoopy Doog" in system:
            return None, None
        match = re.match(
            r"You are the (customer support|sales) assistant for ([^,]+),",
            system,
        )
        if not match:
            return None, None
        template = "support" if match.group(1) == "customer support" else "lead"
        return template, match.group(2).strip()

    @staticmethod
    def _greeting(agent):
        if agent == "sales":
            return (
                "Hi, I'm the Merolearns Studio assistant. I can show you a "
                "free demo for your business, talk pricing, or get you on "
                "a 15-minute intro call."
            )
        if agent == "scoopy":
            return (
                "Hi, I'm the Scoopy Doog assistant. I can help with dog waste "
                "removal, pricing, visits, and booking questions."
            )
        return (
            "Hi, I'm Nova from Parcelco. I can help with orders, refunds and "
            "delivery questions."
        )

    TICKET_INTENT = re.compile(
        r"\b(call\s+me\s+back|callback|call\s+back|open\s+a\s+ticket|support\s+ticket)\b",
        re.I,
    )
    # Sales intents. Order matters in _sales_first_step: identity and
    # client-claim corrections outrank everything, specific-price
    # deflections outrank the general pricing template, and a lead with
    # contact details is captured before the booking template fires.
    SALES_IDENTITY = re.compile(
        r"\b(who (runs|owns|started|is behind)|owner'?s? name|your name|who are you)\b",
        re.I,
    )
    SALES_ADDRESS = re.compile(
        r"\b(address|located|where are you|your office|headquarters)\b", re.I
    )
    SALES_CLIENT_CLAIM = re.compile(
        r"\b(your clients?|clients? of yours|worked for|did you (build|make|do) (the|that|their) (site|website))\b",
        re.I,
    )
    SALES_DEFLECT = re.compile(
        r"(care plan.*(include|cover|tier|difference)|what.*(79|49).*(include|cover|get)"
        r"|difference between.*(79|49)|payment terms|deposit|half (up front|now|at)"
        r"|pay (monthly|in installments)|installments|when do i pay"
        r"|receptionist.*(cost|price|how much|charge|per month|monthly)"
        r"|(cost|price|how much|charge).*receptionist)",
        re.I,
    )
    SALES_PRICING = re.compile(
        r"\b(price|pricing|cost|how much|charge|fee|per month|monthly|range|budget)\b",
        re.I,
    )
    SALES_DECLINE = re.compile(
        r"\b(no (thanks|thank you|call)|don'?t want (a|the|any) call"
        r"|not interested in (a|the) call|skip the call|no intro call"
        r"|rather not (talk|book)|just (send|show) (me )?(the )?demo)\b",
        re.I,
    )
    SALES_BOOKING = re.compile(
        r"\b(book|schedule|intro call|talk to (someone|a person)|set up a call|call me)\b",
        re.I,
    )
    SALES_DEMO = re.compile(
        r"\b(show me|find (me|a)|see (a|an|the) demo|demo for|mockup for|example of|demos? for)\b",
        re.I,
    )
    SALES_LEAD = re.compile(
        r"\b(sign me up|get started|i want (a|my) (website|site)|build (me|my)|interested|quote|call me back|have someone call)\b",
        re.I,
    )
    SALES_PHONE = re.compile(
        r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"
    )
    SALES_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
    SALES_NAME = re.compile(
        r"(?:my name is|i'm|i am|this is)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)"
    )
    SALES_CITY_KNOWN = (
        "Miami", "Coral Gables", "Hialeah", "Miami Springs", "Doral", "Medley",
        "Virginia Gardens", "Palmetto Bay", "Santa Ana", "Anaheim",
        "Newport Beach", "Costa Mesa", "Irvine", "Placentia", "Fullerton",
        "Brea", "Huntington Beach", "Long Beach", "San Diego", "Chula Vista",
        "Escondido", "El Cajon", "National City", "San Marcos", "Vista",
        "Oceanside", "Bonsall", "Los Angeles", "West Hollywood", "Burbank",
        "Calabasas", "Culver City", "Garden Grove", "Signal Hill", "Corona",
        "Riverside", "San Bernardino", "Rancho Cucamonga", "Ontario",
        "Fontana", "Palm Desert", "Moreno Valley", "Temecula", "Palm Springs",
        "Tampa", "St. Petersburg", "Clearwater", "Sarasota", "Lakeland",
        "Orlando", "Kissimmee", "Clermont", "Apopka", "Ocoee", "Longwood",
        "Orange County",
    )
    SALES_CITY_IN = re.compile(r"\bin ([A-Z][a-z]+(?: [A-Z][a-z]+)?)\b")
    SALES_TYPES = (
        (r"barber", "barbershop"),
        (r"hair salon|salon", "hair salon"),
        (r"nail", "nail salon"),
        (r"beauty", "beauty business"),
        (r"clean|housekeep", "cleaning business"),
        (r"handyman|home repair", "handyman business"),
        (r"bakery", "bakery"),
        (r"cafe|coffee", "cafe"),
        (r"plumb", "plumbing business"),
        (r"hvac|air conditioning", "HVAC business"),
        (r"electric", "electrical business"),
        (r"roof", "roofing business"),
        (r"pest", "pest control business"),
        (r"landscap", "landscaping business"),
    )
    SALES_TYPE_FALLBACK = re.compile(
        r"\bi (?:run|own|have) an? ([a-z][a-z ]{2,30}?)(?: in |,|\.|$)", re.I
    )
    SALES_GOALS = (
        (r"online booking|bookings|appointments", "online booking"),
        (r"online orders|ordering|orders", "online orders"),
        (r"more (phone )?calls", "more phone calls"),
        (r"more (leads|customers)", "more leads and customers"),
        (r"menu", "show the menu"),
    )
    SALES_TIMELINES = (
        (r"asap|as soon as possible|immediately|right away|this week|this month|urgent",
         "as soon as possible"),
        (r"next month|few weeks|few months|1-3 months|soon", "next month or so"),
        (r"exploring|just looking|no rush|later|someday", "just exploring"),
    )
    SERVICE_AREA_INTENT = re.compile(
        r"\b(cover|service area|do you (come to|serve|work in)|coverage)\b|\bserve\b",
        re.I,
    )
    CITY_AFTER = re.compile(r"(?:cover|serve|in|at|to)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")
    ZIP = re.compile(r"\b(\d{5})\b")
    ORDER_MENTION = re.compile(r"order\s*#?\s*(\d+)", re.I)

    def chat(self, messages, tools=None, model=None, timeout=None, temperature=0):
        user_text = next(
            m["content"] for m in reversed(messages) if m["role"] == "user"
        )
        tool_names = {tool["name"] for tool in tools or []}
        last = messages[-1]
        if last["role"] == "tool":
            return self._after_tool(last, user_text, tool_names, model)
        return self._first_step(messages, user_text, tool_names, model)

    def _reply(self, text, model):
        return _result(
            text, [], 0, 0, 0, model or "demo-template", self.provider, "stop"
        )

    def _call(self, name, arguments, model):
        call = {"id": uuid.uuid4().hex, "name": name, "arguments": arguments}
        return _result(
            "", [call], 0, 0, 0, model or "demo-template", self.provider, "tool_calls"
        )

    @staticmethod
    def _wants_refund(text):
        lowered = text.lower()
        return "refund" in lowered and "policy" not in lowered

    def _first_step(self, messages, text, tool_names, model):
        if self._agent(messages) == "sales":
            return self._sales_first_step(messages, text, tool_names, model)
        template, business = self._tenant(messages)
        if template == "lead":
            return self._lead_first_step(messages, text, tool_names, model, business)
        if GREETING.match(text):
            if business:
                return self._reply(
                    f"Hi, I'm the {business} assistant. Ask me about "
                    "pricing, service area, or booking.",
                    model,
                )
            return self._reply(self._greeting(self._agent(messages)), model)
        if business and self.SALES_IDENTITY.search(text):
            return self._reply(f"I'm the {business} assistant.", model)
        order = ORDER_REF.search(text)
        lowered = text.lower()
        if self._wants_refund(text) and "check_order_status" in tool_names:
            if not order:
                return self._reply(
                    "I can look at one order at a time. Which order number should I check?",
                    model,
                )
            return self._call("check_order_status", {"order_id": order.group(1)}, model)
        if "open_ticket" in tool_names and self.TICKET_INTENT.search(lowered):
            args = {"subject": text[:80], "description": text}
            # An order number only counts when the customer names an order
            # ("order #1002"). A bare digit run — a phone number, a zip —
            # is not an order, and attaching it would fail the call.
            # Scoopy has no order tool at all, so it never gets an order_id.
            mentioned = self.ORDER_MENTION.search(text)
            if mentioned and "check_order_status" in tool_names:
                args["order_id"] = mentioned.group(1)
                args["subject"] = f"Support for order {mentioned.group(1)}"
            return self._call("open_ticket", args, model)
        if "check_service_area" in tool_names and self.SERVICE_AREA_INTENT.search(lowered):
            args = {}
            city = self.CITY_AFTER.search(text)
            if city:
                args["city"] = city.group(1)
            zip_match = self.ZIP.search(text)
            if zip_match:
                args["zip_code"] = zip_match.group(1)
            return self._call("check_service_area", args, model)
        if order and "check_order_status" in tool_names:
            return self._call("check_order_status", {"order_id": order.group(1)}, model)
        return self._reply(
            self._grounded(
                messages[0]["content"], text, self._agent(messages), business
            ),
            model,
        )

    def _lead_first_step(self, messages, text, tool_names, model, business):
        """Generic lead tenant stand-in: business-name identity, prices
        always carry the intro-call qualifier, booking is a link, and
        contact details capture a lead in the same reply."""
        system = messages[0]["content"]
        booking = re.search(r"Booking link: (\S+)", system)
        booking_url = booking.group(1).rstrip(".") if booking else ""
        if GREETING.match(text):
            return self._reply(
                f"Hi, I'm the {business} assistant. I can talk pricing "
                "or get you onto an intro call.",
                model,
            )
        if self.SALES_IDENTITY.search(text) or self.SALES_ADDRESS.search(text):
            return self._reply(
                f"{business} — that's the business name I book calls "
                f"under. Book an intro call here: {booking_url}",
                model,
            )
        if self.SALES_PRICING.search(text):
            price = re.search(r"typically run (\$[\d,]+[\u2013-]\$[\d,]+)", system)
            figure = f"typically run {price.group(1)} depending on the site — " if price else ""
            return self._reply(
                f"Websites {figure}exact pricing is confirmed on the "
                f"intro call. Book here: {booking_url}",
                model,
            )
        fields = self._sales_extract(text)
        if (fields.get("phone") or fields.get("email")) and "capture_lead" in tool_names:
            return self._call("capture_lead", fields, model)
        if self.SALES_BOOKING.search(text):
            return self._reply(
                f"You can book an intro call with {business} here: "
                f"{booking_url} — the booking page shows live availability.",
                model,
            )
        return self._reply(
            self._grounded(system, text, "lead", business), model
        )

    # --- Sales (agent 3) -------------------------------------------------
    # The stand-in mirrors the prompt's rules deterministically: identity
    # is business-name-only, every price carries the intro-call
    # qualifier, demo businesses are mockups never clients, and booking
    # is a link, never a booking. Templates fire before the grounded
    # quoter so a price can never be quoted without its qualifier.

    SALES_BOOKING_URL = "https://cal.com/merolearns/15-minute-intro-call"
    SALES_LIBRARY_URL = "https://merolearns.github.io/demo-sites/"

    def _sales_extract(self, text):
        lowered = text.lower()
        fields = {}
        for pattern, label in self.SALES_TYPES:
            if re.search(pattern, lowered):
                fields["business_type"] = label
                break
        if "business_type" not in fields:
            fallback = self.SALES_TYPE_FALLBACK.search(text)
            if fallback:
                fields["business_type"] = fallback.group(1).strip()
        for city in self.SALES_CITY_KNOWN:
            if re.search(rf"\b{re.escape(city)}\b", text, re.I):
                fields["city"] = city
                break
        if "city" not in fields:
            in_city = self.SALES_CITY_IN.search(text)
            if in_city:
                fields["city"] = in_city.group(1)
        if re.search(r"no website|don'?t have a (website|site)|do not have|no site|without a website", lowered):
            fields["has_website"] = False
        elif re.search(r"have a (website|site)|my (website|site) is|current website|existing site", lowered):
            fields["has_website"] = True
        for pattern, goal in self.SALES_GOALS:
            if re.search(pattern, lowered):
                fields["goal"] = goal
                break
        for pattern, timeline in self.SALES_TIMELINES:
            if re.search(pattern, lowered):
                fields["timeline"] = timeline
                break
        if re.search(
            r"\b(i decide|i'?m the (owner|decision)|i make the decisions"
            r"|it'?s my (business|call|decision)|i own)\b",
            lowered,
        ):
            fields["decision_maker"] = "yes"
        elif re.search(
            r"\b(my (partner|wife|husband|boss|manager|co-?owner) decides"
            r"|someone else (decides|is involved)|need to ask|not my decision"
            r"|partner (is|would be) involved)\b",
            lowered,
        ):
            fields["decision_maker"] = "no"
        name = self.SALES_NAME.search(text)
        if name:
            fields["contact_name"] = name.group(1)
        phone = self.SALES_PHONE.search(text)
        if phone:
            fields["phone"] = phone.group(0)
        email = self.SALES_EMAIL.search(text)
        if email:
            fields["email"] = email.group(0)
        return fields

    def _sales_first_step(self, messages, text, tool_names, model):
        if GREETING.match(text):
            return self._reply(self._greeting("sales"), model)
        if self.SALES_IDENTITY.search(text):
            return self._reply(
                "Merolearns Studio — that's the business name I book calls "
                "under. The best way to meet the studio is the 15-minute "
                f"intro call: {self.SALES_BOOKING_URL}",
                model,
            )
        if self.SALES_ADDRESS.search(text):
            return self._reply(
                "Merolearns Studio doesn't publish a street address. "
                "Everything starts with the free demo and the 15-minute "
                f"intro call: {self.SALES_BOOKING_URL}",
                model,
            )
        if self.SALES_CLIENT_CLAIM.search(text):
            return self._reply(
                "No — every demo in the library is a free concept mockup "
                "built to show what a website could look like. The "
                "business is not a client and is not affiliated with "
                "Merolearns Studio. On the intro call we walk through a "
                "demo built for your own business.",
                model,
            )
        if self.SALES_DEFLECT.search(text):
            return self._reply(
                "I can't confirm those specifics here — exact pricing "
                "and terms are confirmed on the intro call, where the "
                "studio walks through your demo and answers questions. "
                f"You can book the 15-minute intro call here: {self.SALES_BOOKING_URL}",
                model,
            )
        if self.SALES_PRICING.search(text):
            return self._reply(
                "Websites typically run $1,000–$3,000 depending on the "
                "site, and care plans start at $49/month ($79/month "
                "standard) — exact pricing is confirmed on the intro "
                "call. The free demo comes first, so you can see the "
                f"site before deciding: {self.SALES_BOOKING_URL}",
                model,
            )
        fields = self._sales_extract(text)
        has_contact = bool(fields.get("phone") or fields.get("email"))
        demo_seeking = self.SALES_DEMO.search(text) or (
            "demo" in text.lower()
            and (fields.get("city") or fields.get("business_type"))
        )
        # A prospect asking to SEE demos gets the lookup first; contact
        # details in the same message still capture the lead. On the
        # simple tier no tools are offered, so a demo question with a
        # city/type falls through to the grounded answer instead of
        # asking for what the prospect already said.
        if demo_seeking and not has_contact:
            if fields.get("city") or fields.get("business_type"):
                if "lookup_demo" in tool_names:
                    args = {
                        key: fields[key]
                        for key in ("city", "business_type")
                        if fields.get(key)
                    }
                    return self._call("lookup_demo", args, model)
            else:
                return self._reply(
                    "I can look one up — what type of business do you run, "
                    "and what city is it in? Every demo is a free concept "
                    "mockup, and the studio builds one for your business "
                    "before the intro call.",
                    model,
                )
        if self.SALES_DECLINE.search(text) and not has_contact:
            # One tie-down attempt per conversation: a declined call
            # gets the demo link and help, never a second close.
            return self._reply(
                "No problem — no call needed. You can browse the free "
                f"concept mockups here: {self.SALES_LIBRARY_URL} "
                "Every demo is a free mockup concept, not a client. "
                "If you change your mind, staff can follow up — just "
                "leave a phone number or email.",
                model,
            )
        lead_intent = (
            has_contact
            or len(fields) >= 2
            or (self.SALES_LEAD.search(text) and fields)
        )
        if lead_intent and "capture_lead" in tool_names:
            return self._call("capture_lead", fields, model)
        if self.SALES_LEAD.search(text) and not fields:
            # Setter shape: acknowledge, offer the demo, exactly one
            # qualifying question.
            return self._reply(
                "Happy to help — the studio builds a free demo of your "
                "business website first, so you can see it before "
                "deciding. What type of business do you run?",
                model,
            )
        if self.SALES_BOOKING.search(text):
            return self._reply(
                "You can book a 15-minute intro call with Merolearns "
                f"Studio here: {self.SALES_BOOKING_URL} — it's 15 "
                "minutes over Cal Video, Monday–Friday 9am–5pm Pacific, "
                "and the booking page shows live availability. On the "
                "call the studio walks through your free demo; if you "
                "want it, the studio builds the real site.",
                model,
            )
        return self._reply(
            self._grounded(messages[0]["content"], text, "sales"), model
        )

    def _after_tool(self, last, user_text, tool_names, model):
        try:
            data = json.loads(last["content"])
        except ValueError:
            return self._reply(f"I couldn't do that. {last['content']}", model)
        if (
            last["name"] == "check_order_status"
            and self._wants_refund(user_text)
            and "issue_refund" in tool_names
        ):
            explicit = AMOUNT.search(user_text)
            amount = (
                float(explicit.group(1))
                if explicit
                else float(data["total"].lstrip("$").replace(",", ""))
            )
            return self._call(
                "issue_refund",
                {
                    "order_id": data["order_id"],
                    "amount": amount,
                    "reason": self._reason(user_text),
                },
                model,
            )
        return self._reply(
            self._describe(last["name"], data, user_text), model
        )

    @staticmethod
    def _reason(text):
        lowered = text.lower()
        for word, reason in (
            ("damag", "damaged"),
            ("lost", "lost"),
            ("missing", "lost"),
            ("late", "late"),
        ):
            if word in lowered:
                return reason
        return "other"

    @staticmethod
    def _describe(name, data, user_text=""):
        if name == "capture_lead":
            # Never echo contact details or the internal score back.
            business = data.get("business_name") or "Merolearns Studio"
            reply = (
                f"Thanks — I've saved your details as lead #{data['lead_id']}. "
                f"{business} staff will follow up by phone."
            )
            # Setter first-reply shape: acknowledge type + city.
            if data.get("business_type") and data.get("city"):
                reply = (
                    f"A {data['business_type']} in {data['city']} — "
                    + reply[0].lower() + reply[1:]
                )
            demo = data.get("demo_match") or {}
            examples = demo.get("examples") or []
            if examples:
                names = ", ".join(e["name"] for e in examples)
                reply += (
                    f" In the meantime, here are free concept mockups to "
                    f"look at: {names}. Remember, demos are mockups — "
                    "the business is not a client."
                )
                if demo.get("city") and not demo.get("region"):
                    reply += (
                        " Merolearns Studio will build a fresh free "
                        "demo for your business before the intro call."
                    )
            elif demo and not demo.get("matched"):
                reply += (
                    " Merolearns Studio will build a fresh free demo "
                    "for your business before the intro call."
                )
            if DemoClient.SALES_DECLINE.search(user_text or ""):
                # Declined the call: demo link instead, no tie-down,
                # no pressure loop. Lead is filed for staff follow-up.
                reply += (
                    " No call needed — browse the free concept mockups "
                    f"here: {DemoClient.SALES_LIBRARY_URL}"
                )
                return reply
            if data.get("has_contact"):
                # Booking tie-down: two options, link only, never a
                # booked time or a promised slot.
                reply += (
                    " The next step is a free 15-minute intro call "
                    "where we show you a demo built for your business. "
                    "Mornings or afternoons usually better for you? "
                    "Either way, you can grab a time here: "
                    f"{data['booking_url']}"
                )
                return reply
            if data.get("missing_fields"):
                # Exactly one qualifying question per reply.
                reply += (
                    " One quick question: could you tell me "
                    + data["missing_fields"][0]
                    + "?"
                )
            reply += (
                " You can also book a 15-minute intro call here: "
                f"{data['booking_url']}"
            )
            return reply
        if name == "lookup_demo":
            examples = data.get("examples") or []
            if examples:
                names = ", ".join(
                    e["name"] + (f" ({e['city']})" if e.get("city") else "")
                    for e in examples
                )
                reply = f"Here are free concept mockups to look at: {names}. "
                if data.get("city") and not data.get("region"):
                    reply += (
                        f"There's no library demo for {data['city']} yet, "
                        "so Merolearns Studio builds a fresh free demo "
                        "for your business before the intro call. "
                    )
            elif data.get("matched"):
                reply = (
                    "The demo library has mockups in that area. "
                )
            else:
                reply = (
                    "I don't see a library demo for that yet — that's "
                    "fine: Merolearns Studio builds a fresh free demo "
                    "for your business before the intro call. "
                )
            reply += (
                f"{data['disclaimer']} Browse the library: "
                f"{data['library_url']} — and book a 15-minute intro "
                f"call to walk through your demo: {data['booking_url']}"
            )
            return reply
        if name == "open_ticket":
            return f"I opened support ticket #{data['ticket_id']} for you."
        if name == "check_service_area":
            reply = f"We serve {data['service_area']}."
            if data.get("note"):
                reply += f" {data['note']}"
            return reply
        if name == "issue_refund":
            order, amount = data["order_id"], data["amount"]
            if data["status"] == "proposal":
                return f"A refund of {amount} on order #{order} is above the automatic limit, so I sent it to staff for approval. Nothing has been refunded yet."
            if data["status"] == "confirmation_required":
                return f"I can refund {amount} on order #{order}. Press Confirm to go ahead."
            return f"Done. Refunded {amount} on order #{order}."
        reply = f"Order #{data['order_id']} is {data['status']} with {data['carrier']}. Latest update: {data['latest_event']}. Order total: {data['total']}."
        if data.get("refund"):
            reply += f" Refunded: {data['refund']}."
        if data.get("refund_pending_staff_approval"):
            reply += " A refund is waiting for staff approval."
        return reply

    @staticmethod
    def _grounded(system_prompt, question, agent="parcelco", business=None):
        """Quote the sentences from the retrieved sources that best match the question."""
        terms = {w[:5] for w in WORD.findall(question.lower()) if w not in STOPWORDS}
        scored = []
        for number, body in SOURCE.findall(system_prompt)[:3]:
            lines = body.split("\n", 1)
            # Split on sentence punctuation and paragraph breaks only:
            # the corpora wrap long lines at ~80 columns, and splitting
            # on every newline would quote half-sentences ("Each demo
            # is a concept, not" without "affiliated with the business").
            for sentence in re.split(r"(?<=[.!?])\s+|\n{2,}", lines[-1]):
                # Collapse wrap whitespace so a quoted sentence reads
                # as one sentence ("not affiliated", not "not\naffiliated").
                cleaned = re.sub(
                    r"\s+", " ", sentence.strip(" -*\t").replace("**", "")
                )
                if cleaned.startswith("#"):
                    continue  # headings are not answers; quoting one hides the fact
                overlap = len(terms & {w[:5] for w in WORD.findall(cleaned.lower())})
                if overlap and len(cleaned) > 15:
                    scored.append((overlap, -len(scored), cleaned, number))
        if not scored:
            if agent == "sales":
                return (
                    "I don't know. That isn't in Merolearns Studio's "
                    "documents. I can take your details for a follow-up, "
                    "or you can book a 15-minute intro call."
                )
            if agent == "scoopy":
                return "I don't know. That isn't in Scoopy Doog's documents. I can open a support ticket if you'd like."
            if business:
                return (
                    f"I don't know. That isn't in {business}'s documents. "
                    "I can take your details for a follow-up."
                )
            return "I don't know. That isn't in Parcelco's documents. I can open a support ticket if you'd like."
        best = sorted(scored, reverse=True)[:3]
        answer = " ".join(f"{cleaned} [{number}]" for _, _, cleaned, number in best)
        if agent in ("sales", "lead") and "$" in answer and "intro call" not in answer.lower():
            # A quoted price never travels without its qualifier (the
            # prompt rule, enforced again at L4 for live models).
            answer += " Exact pricing is confirmed on the intro call."
        return answer


def live_providers():
    return [
        provider
        for provider, env in (
            ("deepseek", "DEEPSEEK_API_KEY"),
            ("gemini", "GEMINI_API_KEY"),
        )
        if os.environ.get(env)
    ]


def make_client(provider):
    """A client for provider, or None when its key is not set."""
    if provider == "demo":
        return DemoClient()
    if provider not in live_providers():
        return None
    return DeepSeekClient() if provider == "deepseek" else GeminiClient()
