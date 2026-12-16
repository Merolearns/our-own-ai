# Zero-key MCP / BYO-agent mode + agent queue/calendar (Dec 15, 2026)
Pattern applied where it fits; no Postiz.
## Zero-key MCP mode
Expose tenant tools (capture_lead, open_ticket, check_service_area,
lookup_demo) as an MCP server endpoint per tenant slug, authenticated
by tenant API token (hashed at rest, rotatable). Customer's own agent
(Claude/ChatGPT/custom) calls tools with zero platform LLM key: we
never pay inference, they bring their model. Guardrails L1/L6 run
server-side on every tool call; red-team suite gates it.
Pricing fit: included in Lead tier, or BYO-only tier below Support.
## In-house agent queue/calendar
Staff inbox already queues leads/tickets with follow-up cadence.
Add calendar view of follow_up_due + ticket due dates (read-only
month/week grid from existing tables, no new service). Queue order
stays overdue-first.
## Build order (free)
1. Tenant API tokens table + auth middleware (hashed, scoped).
2. MCP JSON-RPC endpoint /mcp/<slug> tools/list + tools/call.
3. Calendar page /staff/calendar from leads+tickets.
4. Red-team + isolation tests before publish.
