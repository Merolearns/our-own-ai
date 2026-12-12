"""One registry for every tool, in the shape MCP's tools/list returns."""

import json
import logging
import time

from jsonschema import Draft202012Validator

import store
from tools import parcelco, sales, scoopy

log = logging.getLogger(__name__)

REGISTRY = {"parcelco": parcelco.TOOLS, "scoopy": scoopy.TOOLS, "sales": sales.TOOLS}

# Tools key by template (design section 1.5): a new tenant's agent gets
# its template's tool set, never another tenant's. The slug maps above
# stay as the fallback for the three seed agents and legacy callers
# that do not pass a template.
TEMPLATE_REGISTRY = {
    "showcase": parcelco.TOOLS,
    "support": scoopy.TOOLS,
    "lead": sales.TOOLS,
}
AGENT_TEMPLATES = {"parcelco": "showcase", "scoopy": "support", "sales": "lead"}

# Who may call what. A tool missing here does not exist for that role. Staff rule
# on refund proposals in the approval queue; they never call issue_refund.
ALLOW_LIST = {
    "parcelco": {
        "customer": {"check_order_status", "issue_refund", "open_ticket"},
        "staff": {"check_order_status", "open_ticket"},
        "admin": {"check_order_status", "open_ticket"},
    },
    # Scoopy Doog has no order system: no order lookup, no refund, no
    # scheduling, no payment tool exists for any role. Staff see the same
    # two tools as customers — the ticket queue is the shared inbox.
    "scoopy": {
        "customer": {"open_ticket", "check_service_area"},
        "staff": {"open_ticket", "check_service_area"},
        "admin": {"open_ticket", "check_service_area"},
        # Widget/path anonymous chat (design section 4): ticket capture
        # is the point. The Scoopy host itself keeps anonymous chat off,
        # so this only applies where a tenant enables it or embeds.
        "anonymous": {"open_ticket", "check_service_area"},
    },
    # Sales is the public, anonymous endpoint: strangers qualify
    # themselves and look up demos. There is no booking, payment, or
    # quote tool for any role — the agent links the Cal.com page and
    # staff work the lead queue by phone. Signed-in roles see the same
    # two tools; the lead queue itself is staff-only (app.py).
    "sales": {
        "anonymous": {"capture_lead", "lookup_demo"},
        "customer": {"capture_lead", "lookup_demo"},
        "staff": {"capture_lead", "lookup_demo"},
        "admin": {"capture_lead", "lookup_demo"},
    },
}


TEMPLATE_ALLOW_LIST = {
    "showcase": ALLOW_LIST["parcelco"],
    "support": ALLOW_LIST["scoopy"],
    "lead": ALLOW_LIST["sales"],
}


def _template(agent, template):
    return template or AGENT_TEMPLATES.get(agent)


def _tools_for(agent, template):
    template = _template(agent, template)
    if template in TEMPLATE_REGISTRY:
        return TEMPLATE_REGISTRY[template]
    return REGISTRY.get(agent, {})


def _allowed(agent, role, template=None):
    template = _template(agent, template)
    if template in TEMPLATE_ALLOW_LIST:
        return TEMPLATE_ALLOW_LIST[template].get(role, set())
    return ALLOW_LIST.get(agent, {}).get(role, set())


def get_spec(agent, name, template=None, config=None):
    if name not in _available(agent, template, config):
        return None
    return _tools_for(agent, template).get(name)


def _available(agent, template, config):
    """Tool names that exist for this agent. A lead tenant without a
    demo library has no lookup_demo tool at all (design section 1.5:
    absent, not broken). config=None keeps the legacy seed behaviour."""
    names = set(_tools_for(agent, template))
    if _template(agent, template) == "lead" and config is not None:
        facts = config.get("facts") or {}
        # Only a tenant config that actually carries facts (or an
        # explicit demo_library flag) can declare "no library"; a bare
        # legacy/eval config keeps the seed behaviour.
        declared = bool(facts) or "demo_library" in config
        if declared and not (
            facts.get("demo_library_url") or config.get("demo_library_url")
        ):
            names.discard("lookup_demo")
    return names


def list_tools(agent, role="customer", template=None, config=None):
    available = _available(agent, template, config)
    return [
        {
            "name": name,
            "description": spec["description"],
            "inputSchema": spec["inputSchema"],
        }
        for name, spec in _tools_for(agent, template).items()
        if name in available and name in _allowed(agent, role, template)
    ]


def to_openai_tools(tools):
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["inputSchema"],
            },
        }
        for tool in tools
    ]


def _gemini_schema(schema):
    """Gemini's functionDeclarations accept only part of JSON Schema."""
    drop = {"additionalProperties", "exclusiveMinimum", "minLength"}
    if isinstance(schema, dict):
        return {
            key: _gemini_schema(value)
            for key, value in schema.items()
            if key not in drop
        }
    return schema


def to_gemini_tools(tools):
    return [
        {
            "functionDeclarations": [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": _gemini_schema(tool["inputSchema"]),
                }
                for tool in tools
            ]
        }
    ]


def _validate(schema, args):
    return [
        f"#/{'/'.join(str(part) for part in error.absolute_path)}: {error.message}"
        for error in Draft202012Validator(schema).iter_errors(args)
    ]


def call_tool(name, args, ctx):
    """MCP tools/call equivalent. Always returns {"content": str, "isError": bool}."""
    started = time.monotonic()
    agent = ctx.get("agent", "parcelco")
    role = ctx.get("role", "customer")
    template = ctx.get("template")
    spec = get_spec(agent, name, template, ctx.get("config"))
    parsed = args

    def finish(content, is_error):
        _log_call(ctx, name, parsed, content, is_error, spec, started)
        return {"content": content, "isError": is_error}

    if spec is None:
        return finish(
            f"Unknown tool '{name}'. Available: {sorted(_allowed(agent, role, template))}", True
        )
    if name not in _allowed(agent, role, template):
        _audit(ctx, "tool-not-allowed", {"tool": name, "role": role})
        return finish(f"Tool '{name}' is not available to this user.", True)
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except json.JSONDecodeError:
            return finish("Arguments are not valid JSON, nothing was executed.", True)
    if not isinstance(parsed, dict):
        return finish("Arguments must be a JSON object, nothing was executed.", True)
    errors = _validate(spec["inputSchema"], parsed)
    if errors:
        return finish(
            "Invalid arguments, nothing was executed:\n- " + "\n- ".join(errors), True
        )
    try:
        result = spec["handler"](parsed, ctx)
    except parcelco.ToolError as exc:
        return finish(str(exc), True)
    except Exception:
        log.exception("tool %s failed", name)
        return finish("The tool failed unexpectedly. Nothing further was done.", True)
    return finish(json.dumps(result), False)


def _audit(ctx, trigger, detail):
    try:
        store.log_guardrail_event(
            ctx["db_path"], ctx.get("user_id"), "L6", "blocked", trigger, detail,
            agent_id=ctx.get("agent"),
        )
    except Exception:
        log.exception("could not write guardrail event")


def _log_call(ctx, name, args, content, is_error, spec, started):
    # Logging must never break a turn.
    try:
        store.log_tool_call(
            ctx["db_path"],
            ctx.get("trace_id") or "",
            name,
            args if isinstance(args, (dict, list)) else {"raw": str(args)},
            content,
            not is_error,
            bool(spec and spec["side_effect"]),
            int((time.monotonic() - started) * 1000),
        )
    except Exception:
        log.exception("could not log tool call")
