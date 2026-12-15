# Hidden-cost safety audit — Dec 14, 2026
1. Spend caps/rate limits/CDN-WAF: PASS rate limits (20/5min IP+user, tenant burst, signup 5/hr, mail caps), per-tenant monthly budget guard falls back free chain, platform budget guard. GAP: no CDN/WAF in front (Caddy direct on VPS); free route = Cloudflare proxy once domains bought (owner word). Hard stop: over-cap tenant serves free chain only, never paid.
2. Accessibility gate: PASS keyboard pass Dec 12, PSI a11y 100 Dec 13, focus rings, labels, skip link, contrast AAA buttons. GAP: axe-core CI gate residual.
3. Access tests/no client secrets: PASS membership-scoped staff surfaces, cross-tenant 404 tests, RLS-equivalent scoping in SQLite app layer, secrets env-only, output redaction. GAP: none known.
4. TCPA consent: PASS no marketing texts/calls/emails sent; lead capture is inbound only; mail notifications transactional to verified staff; consent records stored at signup. No outbound marketing without written consent — standing rule.
5. Loop guards: PASS router max 2 retries backoff/jitter 60s cooldown, never retry 401/400; webhook idempotency 3 layers; checkout idempotency keys; mail outbox expiry; no self-triggering functions (cron backup/retention bounded, prune caps).
Owner gaps: Cloudflare WAF after domains (his word), axe CI (free, queued).
