"""Zero-key MCP/BYO-agent endpoint logic. Pure functions, no Flask.
Tenant token auth (hashed), tools/list + tools/call JSON-RPC.
Guardrails L1 scans every string argument; no LLM key used."""
import hashlib, hmac, secrets
import guardrails, store

TOOLS = [
 {"name": "capture_lead", "description": "Capture a qualified lead into the tenant inbox",
  "inputSchema": {"type": "object", "properties": {
    "business_type": {"type": "string"}, "city": {"type": "string"},
    "contact_name": {"type": "string"}, "phone": {"type": "string"},
    "email": {"type": "string"}, "goal": {"type": "string"}}}},
 {"name": "open_ticket", "description": "Open a support/callback ticket",
  "inputSchema": {"type": "object", "properties": {
    "subject": {"type": "string"}, "requester": {"type": "string"}}}},
]

def hash_token(token): return hashlib.sha256(token.encode()).hexdigest()
def new_token(): return "mcp_" + secrets.token_urlsafe(32)

def handle(db_path, slug, token, payload):
    if not token or not store.verify_mcp_token(db_path, slug, hash_token(token)):
        return {"jsonrpc": "2.0", "id": payload.get("id"),
                "error": {"code": -32001, "message": "unauthorized"}}
    method, params = payload.get("method"), payload.get("params") or {}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": {"tools": TOOLS}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        for v in args.values():
            if isinstance(v, str) and guardrails.scan_input(v)["blocked"]:
                return {"jsonrpc": "2.0", "id": payload.get("id"),
                        "error": {"code": -32002, "message": "blocked by guardrails"}}
        if name == "capture_lead":
            lid = store.create_lead(db_path, {**args, "agent_id": slug,
                                              "consent_source": "mcp_byo_agent"})
            result = {"lead_id": lid}
        elif name == "open_ticket":
            tid = store.create_ticket(db_path, None, None, args.get("subject", ""),
                                      args.get("requester", ""), "normal", agent_id=slug)
            result = {"ticket_id": tid}
        else:
            return {"jsonrpc": "2.0", "id": payload.get("id"),
                    "error": {"code": -32601, "message": "unknown tool"}}
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
    return {"jsonrpc": "2.0", "id": payload.get("id"),
            "error": {"code": -32601, "message": "unknown method"}}
