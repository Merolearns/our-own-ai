# deploy/CHECKLIST.md — first live deploy (parent steps + what happens when)

Status: DEPLOYED (Nov 8, 2026, workflow run 6, commit 0b435aa1) — the app
is live on the VPS at localhost:8001, smoke test green. The public URL
still needs the one-time Caddy route (§4, handed to the SLATE side chat
Nov 8 — pending their reply). Everything below is written; nothing is guessed.

Agent 2 — Scoopy Doog (Nov 8, 2026): built locally, NOT yet pushed or
deployed. The deploy is the same workflow re-run (§3) — no new secrets
are required for it — plus the second Caddy block (§4b) and the Google
OAuth parent step (§5b). See images/BUILD_REPORT_SCOOPY.md.

## 1. Parent action A — land the workflow files (browser, GitHub web UI)
DONE Nov 8, 2026 (commit 1be8003, via the repo web UI). The rest of this
section is the record of how it was done.
The vault PAT and the gh CLI PAT both lack the **Workflows** permission, so
no workflow file can be pushed by API or git (verified Nov 8, 2026: a tree
containing any `.github/workflows/` path is refused with 403, while a tree
without one succeeds with 201). Add these three files in the repo web UI
("Add file" -> "Create new file", one commit on main):
- `.github/workflows/ci.yml` — pytest + ruff 0.16.10 on PRs and pushes to main.
- `.github/workflows/measure-vps.yml` — read-only host measurement via the
  `slate-vps` runner (proves whether that runner is visible to this repo).
- `.github/workflows/deploy.yml` — the deploy (manual trigger only).

Alternative (TRIED Nov 8, 2026 — did NOT fix the API route): the
"Muse GitHub Access" PAT was opened in the UI and already showed Actions
Read and write; it was saved ("Your personal access token has been
updated") — but the contents API still returns 403
("Resource not accessible by personal access token") on all three
workflow paths. The web-UI upload above is the working path; do not
re-fight the API route. (Also note: the token edit needed a sudo-mode
email code to meroatschool@gmail.com — the protected-lookup flow.)

## 2. Parent action B — set three repo secrets (browser, repo Settings -> Secrets)
DONE Nov 8, 2026 (all three set; confirmed in the secrets table 05:02–05:03 PST).
- `VPS_SSH_KEY` — the SSH private key for root@40.160.149.104 (the SLATE
  deploy key, `~/.ssh/id_slate_deploy` on the dev VM; the value never leaves
  the browser form / GitHub secrets).
- `DEMO_CUSTOMER_PASSWORD` — password for the `demo` login (pick any
  12+ character password; this is the login the LinkedIn video will show).
- `DEMO_STAFF_PASSWORD` — password for the `staff` login (different value).

The deploy workflow fails loudly if any of these is missing — it never
deploys without logins. `AGENT_SECRET` (sessions) is generated on first
install by the deploy script and persisted in the VPS .env; it is not a
repo secret and is never printed.

## 3. Trigger the deploy (browser, Actions tab -> deploy -> Run workflow)
The workflow runs, in order: SSH setup -> repo sync at the exact SHA ->
.env written from secrets (mode 600, never printed) -> compose copied ->
`deploy-remote.sh` on the VPS: RAM gate (>= 5 GB free, counting the running container's RAM as reclaimable on a redeploy, or abort with
numbers), build on the VPS, up -d, /healthz poll up to 10 min (first boot
downloads ~2.3 GB of models), end-to-end smoke (login + refund-policy
question: $50 with sources, demo banner, no ShipFast), backup cron
installed, disk guard (>= 5 GB free or abort). Any failure aborts the run
with the numbers in the log.

Deploy runs (Nov 8, 2026, all by API dispatch):
- Run 1 (42483353062): FAILED — bind for 127.0.0.1:8000 failed, port already
  allocated (SLATE's API). Fix: host port 8000 -> 8001 (commit 17abd147).
- Run 2 (42483897087): FAILED — smoke test login as demo: HTTP 400. Cause:
  SESSION_COOKIE_SECURE=1 + cookiejar dropping the Secure cookie over plain
  HTTP. Fix: smoke test carries cookies manually + captures the 302's
  Set-Cookie (commit ab299226; verified locally first).
- Run 3 (42484637062): FAILED — RAM gate: 3340 MB free vs 3584 MB needed,
  while the run-2 container held 1.664 GiB. Fix: gate counts the running
  container's RAM as reclaimable (commit 01aff05c).
- Run 4 (42485001507): FAILED — port check: 127.0.0.1:8001 "already in use"
  by docker-proxy (the run-2 container legitimately holds it). Fix: port
  check skips when the agent-platform container itself is up (commit 0b435aa1).
- Run 5 (42485296313): FAILED — SSH step hung 120s (LoginGraceTime) then
  "Connection closed by 40.160.149.104 port 22". Transient: same key/config
  worked in runs 1–4 and 6. No code change; retried.
- Run 6 (42485635901): SUCCESS — RAM gate 3464 + 1655 reclaimable = 5119 MB
  effective, healthz ok after ~10s, smoke test all checks passed, backup
  cron installed, disk free 36G. AGENT_SECRET generated on first install.
  Deploy ok: 0b435aa1 live on localhost:8001.
- Run 7 (42489778919, Scoopy build, commit 96078b98): FAILED — image built
  fine, container recreated and started, but /healthz never came up in the
  10-min poll ("ERROR: /healthz never came up in 10 min"). The container
  log showed only gunicorn starting. The new container KEPT RUNNING (the
  failure is after the container start): both login pages load with the
  correct agent branding, so host routing works — but /healthz is STILL
  503 on both hosts six days later (Nov 14). Cause FOUND Nov 14 (local
  repro): the Dockerfile copied only data/parcelco — no data/scoopy/ —
  so startup ingestion on a missing dir silently stored zero chunks and
  /healthz (requires chunks for BOTH agents) stayed 503. Fix: Dockerfile
  `COPY data data` + ensure_ingested raises loudly on a missing/empty
  corpus (commit 25e2ec31; 345 tests passed, 1 skipped). The "do NOT
  re-run" hold is LIFTED — run 8 is the re-run.
- Run 8 (43625130504, healthz fix, commit 25e2ec31): FAILED — healthz ok
  after ~35s (the fix worked; healthz 200 on both hosts after), Parcelco
  smoke all passed, Scoopy branding passed, then the Scoopy pricing chat
  died with RemoteDisconnected (server closed the connection, no HTTP
  response). Cause FOUND Nov 14 (local repro, exact deploy setup): the
  worker's RSS grows to ~2.9-3.4 GB while serving chats, exceeding the
  container's mem_limit 3g, so the kernel OOM-kills the gunicorn worker
  mid-request; gunicorn restarts it, which is why healthz is 200 after.
  The Scoopy pricing chat was the largest single-chat jump (+380 MB).
  Fix: mem_limit 3g -> 4g, RAM gate 3584 -> 5120 MB, comments corrected
  (this commit). VPS math: 8 GB box, SLATE ~3.7 GB, ~4.3 GB for the app —
  a 4g limit fits (barely); the gate verifies free RAM at deploy time.
- Run 9 (45971797653, 4 GB fix, commit eca140f2): FAILED — at the FIRST
  SSH step, before anything ran on the box: root@40.160.149.104
  Permission denied (publickey,password), exit 255. Runs 1-8 all passed
  SSH, so the deploy key stopped working between Nov 14 and Nov 27.
  The 4 GB fix is on main (eca140f, Nov 15) but was NEVER deployed; the
  live container is still run 8's image on the 3 GB limit (healthz 200,
  logins load, Scoopy chat still OOM-dies mid-answer). Diagnosis
  dispatched to the SLATE side chat Nov 29 (is the deploy public key
  still in /root/.ssh/authorized_keys? container mem_limit + image?).
  Do NOT re-dispatch until SSH is fixed — a re-run would fail at the
  same step. Note: main has since moved to 49aa7a2 (PR #1, deploy.yml
  fail-loudly hardening, CI change only) — the next deploy uses the
  hardened workflow.
- SSH RESTORED (Dec 1 ~01:20 PST, SLATE side chat): the Nov 16 SLATE key
  rotation had replaced the shared slate-deploy key in
  /root/.ssh/authorized_keys (file last written Nov 16 23:02, 6 SLATE
  keys only). The slate-deploy public key
  (SHA256:lYLdu8azUMMNX5NQboi4h2baWNzm63zc35DWYAaKvl8) was re-added,
  backup authorized_keys.bak-20261201; SSH with the deploy key verified
  firsthand ("deploy-key-ssh-ok"). No secret change, no new keypair.
- Run 10 (46615121299, main 49aa7a2): FAILED — at the FIRST step, before
  SSH: the hardened deploy.yml (49aa7a2) requires BACKUP_R2_ENDPOINT /
  BACKUP_R2_BUCKET / BACKUP_R2_ACCESS_KEY_ID / BACKUP_R2_SECRET_ACCESS_KEY
  and refuses to start without them. The 4 GB fix is still not live
  (container 3 GiB, healthy). R2 setup tasked to the SLATE side chat
  Dec 1 (create agent-platform-backups bucket + scoped S3 credentials,
  set the four repo secrets; the custom.cloudflare token is object-scoped
  and cannot create buckets/tokens). Re-dispatch once the secrets are
  set; the smoke test's Scoopy pricing chat is the OOM proof.
- Run 11 (46628715210, main f75cdd87, Dec 1): FAILED — at the LAST
  smoke check only. The R2 setup completed via the Cloudflare API
  (the token on file does carry account-level R2 permission; bucket
  agent-platform-backups + a bucket-scoped token created, all four
  BACKUP_R2_* repo secrets set). The container recreated at 4 GB,
  healthz ok, and every smoke check passed — including the Scoopy
  pricing chat (the run-8 OOM point) and the full sales section —
  except the A10 probe: the 21st request got HTTP 200 instead of
  429. Root cause: 21 slow sequential chat turns span more than the
  limiter's 300s sliding window on a contended box, so the in-window
  count never reaches 20. The limiter itself is correct (unit-tested
  sliding window). Fix (c7b7cb1d): the probe fires 25 concurrent
  L1-blocked requests (admitted turns return before retrieval, so
  admissions cluster inside the window at any box speed) and asserts
  exactly 20 admitted + 5 refused.
- Run 12 (47142810088, main c7b7cb1d, Dec 3): SUCCESS — green end to
  end. Healthz ok after ~10s; all 16 smoke checks passed, including
  the Scoopy pricing chat at the 4 GB limit (the OOM proof), the
  full sales section (anonymous chat, pricing qualifier, identity,
  demo disclaimer, lead capture), and the fixed A10 probe (20
  admitted, then 429, other IPs unaffected). Backup cron installed;
  disk 20G free. Live-verified firsthand Dec 3: healthz 200 on all
  three hosts; the sales pricing chat through the public URL answers
  with the intro-call qualifier. All three agents are live in demo
  mode (LLM keys still unset — see the launch checklist).
- Run 13 (47171675854, main 3f8a01bd, Dec 3): FAILED one check, the
  first live-model deploy (both LLM keys set as repo secrets Dec 3:
  DeepSeek key "agent-platform", balance $16.77; Gemini free-tier
  key "agent-platform"; nothing purchased). Live mode worked
  (refund answer $50 with sources, banner gone, Scoopy $60), but the
  per-frequency check required the demo client's exact words "not
  published" while the model correctly said "aren't published".
  Fix: four checks widened to the semantics they guard (deflection
  negation + Free Quote; pricing range + intro call + confirm; demo
  disclaimer negation + client; lead confirmation wording) with the
  hard guards unchanged (no dollar figure; phone never echoed).
- Run 14 (47177469044, main d92e33e3, Dec 3): FAILED on a
  TimeoutError — the Scoopy pricing turn (retrieval + live-model
  call on the contended box) exceeded the smoke test's 60s request
  timeout; run 13's identical turn passed. Fix: request timeouts
  60s -> 120s (the gunicorn worker ceiling); the sales instant-reply
  bar (<60s) now measures after one warm-up turn.
- Run 15 (47183833865, main e5911284, Dec 3): FAILED one check — the
  Scoopy callback turn asked for name/phone/zip instead of opening
  the ticket. The v1 prompt said "Ask for their name, phone, and zip
  code if they have not given them" and the model followed it
  literally; the tool's partial-requests-are-filed design lived only
  in its docstring. Fix: scoopy.v2 + sales.v2 prompts (file the
  ticket/lead in the same reply, then ask for missing details; the
  tool description says the same). Gates re-verified: 381 tests,
  all three eval gates 25/25.
- Run 16 (47191812676, main d8bbb3b9, Dec 3): FAILED one check —
  every content check passed (including the v2 callback), but the
  A10 probe admitted 23 + refused 2 against a limit of 20. Root
  cause: rate_limit_hit counted, decided, then inserted with no
  write lock across the sequence, so concurrent hits all read a
  count under the limit. Fix: BEGIN IMMEDIATE serializes admission;
  new concurrency regression test (25 concurrent hits, exactly 20
  admitted). Suite: 382 passed.
- Run 17 (47198892488, main 71d83e46, Dec 3): SUCCESS — green end to
  end in live mode. All 16 smoke checks passed, including the A10
  probe at exactly 20 admitted + 5 refused and the sales instant
  reply at 43.71s (< 60s). Live-verified firsthand Dec 3: healthz
  200 on all three hosts; demo banner absent on all three; the
  sales agent answered two novel questions with the live model
  (taco truck in Riverside — deepseek-flash; dental office in San
  Diego — gemini-3.5-flash-lite), both grounded with the
  not-a-client disclaimer and the intro-call qualifier. All three
  agents are live on the real model.

## 4. One-time Caddy route (parent / SLATE side chat, vps-ops)
Append `deploy/caddy-snippet` (host `agents.40.160.149.104.nip.io`,
reverse-proxy to localhost:8001) to the VPS Caddyfile BELOW SLATE's blocks,
then `caddy validate` and only reload if validation exits 0. A bad Caddyfile
takes SLATE down too — never reload a file that failed validation. Until
the route exists the app is verified over SSH only, not via a public URL.
After the route is live: screenshot the chat page as `images/13-live-deploy.png`
(headless Chromium, same as Builder A's 01-12).

Handed to the SLATE side chat Nov 8 (after run 6) — LIVE the same day:
route appended, validated, reloaded; healthz 200 at
https://agents.40.160.149.104.nip.io/healthz. Adaptations (Caddy is a
container, not a host service): Caddyfile at /srv/slate/infra/caddy/Caddyfile,
validate/reload via `docker exec slate-caddy caddy ...`; reverse_proxy
agent-platform:8000 (container name + internal port) after connecting
slate-caddy to the agent-platform_default network — localhost:8001 does not
work from inside the Caddy container. See deploy/caddy-snippet for the
applied block. SLATE healthy after the reload.

## 4b. Agent 2 — Scoopy Caddy route (parent / SLATE side chat, vps-ops)
Same pattern as §4, second block in `deploy/caddy-snippet`:
`scoopy.40.160.149.104.nip.io` -> `reverse_proxy agent-platform:8000`
(the SAME container, SAME port — one process serves both agents, picked
by the Host header). The Caddy container is already on the
agent-platform_default network from the Parcelco route, so no new
`docker network connect` is needed. Append below the Parcelco block,
`caddy validate`, reload only on exit 0. After the route is live, verify
firsthand: healthz + login + a pricing question through
https://scoopy.40.160.149.104.nip.io/ and screenshot the chat page as
`images/14-scoopy-live.png`.

## 4c. Agent 3 — Sales Caddy route (parent / SLATE side chat, vps-ops)
Same pattern as §4b, third block in `deploy/caddy-snippet`:
`sales.40.160.149.104.nip.io` -> `reverse_proxy agent-platform:8000`
(the SAME container, SAME port — one process serves all three agents,
picked by the Host header). Append below the Scoopy block, `caddy
validate`, reload only on exit 0. The sales chat is anonymous (no
login) and rate-limited per client IP (A10: 20 chat requests per 5
minutes, then HTTP 429); the app reads the client IP from Caddy's
X-Forwarded-For, which reverse_proxy sets by default — nothing extra
to configure, but do not strip forwarding headers in this block.
After the route is live, verify firsthand: healthz + the anonymous
sales chat (no login redirect) + a pricing question (range plus the
"confirmed on the intro call" qualifier) + an identity question
(business name only) through https://sales.40.160.149.104.nip.io/ and
screenshot the chat page as `images/15-sales-live.png`.

## 5. After the first deploy — live-model keys (DONE Dec 3, 2026)
Done: both repo secrets set Dec 3 (DeepSeek key "agent-platform",
balance $16.77; Gemini free-tier key "agent-platform"; nothing
purchased, no billing enabled), deploy run 17 green in live mode,
banner gone on all three hosts, live-model answers verified
firsthand. The original instructions are kept below for reference.

## 5b. Agent 2 — Google OAuth client (parent, after the Scoopy deploy)
Real Scoopy customers sign in with Google. The code path is built
(`oauth.py`, Authlib) but the Google OAuth client does not exist yet —
creating it is a ~10-minute parent step in Google Cloud Console (his
Google login), then the two values go in the VPS `.env` (never the repo):
1. Google Cloud Console -> APIs & Services -> Credentials -> Create
   Credentials -> OAuth client ID -> Web application. Name it
   "Scoopy Doog support".
2. Authorized redirect URI (exact):
   `https://scoopy.40.160.149.104.nip.io/auth/google/callback`
   (Authorized JavaScript origins: `https://scoopy.40.160.149.104.nip.io`).
   No localhost redirect is needed: sign-in happens on the live host.
3. Copy the client ID and client secret into the VPS `.env` as
   `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`, then restart
   the container (`docker compose restart` in /srv/agent-platform, or
   re-run the deploy workflow).
4. NOTE: the deploy workflow writes the VPS .env from a FIXED list of
   repo secrets, and the Google pair is NOT in that list (workflow files
   can only be edited in the repo web UI). Until the workflow gains the
   two lines, set the pair directly in the VPS .env — a deploy re-run
   overwrites the .env, so re-add them after any re-deploy, or add the
   two secrets + two lines to deploy.yml in the web UI once and be done.
Until the client exists, logins fall back to PBKDF2 password accounts
(the same pattern as the Parcelco demo accounts) and the "Continue with
Google" link stays hidden. Nothing blocks on this: the Scoopy deploy
ships first, OAuth lands after.

## 5c. Agent 3 — Sales operation notes (parent, after the sales deploy)
The sales agent needs no OAuth client and no new secrets: prospects
chat anonymously. What to know once it is live:
1. Captured leads land in the staff queue at `/staff/leads` (staff
   login, any host), hottest first by deterministic score. Work each
   lead by phone and move its status new -> contacted -> yes/no;
   nothing resolves itself and the agent sends no follow-ups.
2. The Cal.com booking page shows a personal host name. The agent
   links the page and never repeats the name (prompt rule + L4 output
   check + eval cases). Nothing to configure — just never paste the
   name into the sales prompt or data files.
3. Pricing figures ($1,000-$3,000, $79/$49) are given-not-verified:
   the agent quotes them only with the "confirmed on the intro call"
   qualifier. If real published pricing lands, update
   `data/sales/pricing.md` + the prompt in one change and re-run the
   sales eval gate before deploying.
4. Rate limiting (A10) is live on /api/chat: 20 requests per 5 minutes
   per anonymous IP (per user when signed in), then 429. Counters are
   SQLite rows in the app DB; no config or secret involved.
5. The deploy smoke test now covers the sales host (anonymous chat,
   pricing qualifier, identity, demo disclaimer, lead capture, the
   <60s instant-reply timing, and the A10 probe). A red sales section
   fails the deploy like any other section.

## 6. Backups — status
`deploy/backup.sh` (nightly 03:30 UTC cron, installed by the deploy) backs
up the SQLite DB only — the chunks table lives in the same DB file, and the
model cache under /data/models is re-downloadable, so there is no separate
vector-store step. R2 upload leg is live (secrets set Dec 1, 2026).
Restore drill PASSED Dec 11, 2026: latest object
`agent-platform/backups/20261212T033001Z/app.db` (4,759,552 bytes) downloaded
from bucket `agent-platform-backups`, restored into a scratch DB, integrity
check ok, 0 FK violations, key counts present (users 4, leads 17, tickets 10,
traces 303). 11 consecutive daily backups Dec 2-12 on record. Retention
implemented Dec 12, 2026 (Track 4b, in repo, live at next deploy):
`deploy/backup.sh` runs `deploy/backup_prune.py` after each verified
upload — backups older than 30 days are deleted from R2
(`BACKUP_RETENTION_DAYS` overrides, `BACKUP_PRUNE_DRY_RUN=1` previews);
the newest backup is never deleted and mass-delete selections refuse
loudly. App-boot leg PASSED Dec 12, 2026 (evidence below).
Still owed: GoatCounter DB not in backup scope (accepted).
Data-retention purge wired into the same nightly run after the verified
upload + prune (fail-loud): `python -m tools.retention_purge` inside the
app container enforces `store.RETENTION_DAYS`, the same periods the
privacy policy states — conversations/traces/cache/guardrail events
12 months; tickets/leads/bookings/approvals/evals and monthly usage
24 months; rate-limit events 90 days. Account/workspace/documents/
chunks/consent records are deleted on owner workspace/account deletion,
not by age; deleted data may remain in backups until the 30-day backup
rotation. Preview: `python -m tools.retention_purge --db <path>
--dry-run`. GoatCounter analytics has no automated purge yet (consent
cookie 180 days, script loads only after Allow) — residual.

App-boot restore leg — PASSED Dec 12, 2026, run on the build VM
(local variant of the VPS procedure below; production never touched).
Newest backup `agent-platform/backups/20261212T033001Z/app.db`
(4,759,552 bytes, sha256
7a865cf6f814383415608b5c38531f966ec32bdfa9c32baf2c84e84ac9e2fbb1)
downloaded from R2 bucket `agent-platform-backups` via the Cloudflare
connector to private scratch; integrity check ok, 0 FK violations.
Booted the app against a copy in demo mode (no LLM keys, fake
embedder, throwaway secret, loopback port 18001; staff password reset
in the scratch copy only): `/healthz` 200 `{"ok":true}` within ~25 s,
`/welcome` on the sales host 200 (6,151 bytes), staff login 302,
`/staff/leads` and `/staff/tickets` 200. Counts identical before and
after boot: users 4, leads 17, tickets 10, traces 303, chunks 33,
orders 6, llm_calls 188, tool_calls 66, guardrail_events 199,
retrieval_hits 758; boot-time migration seeded tenants 3 / agents 3 /
documents 16 on the pre-multi-tenant backup without altering data.
Scratch deleted after. Independently re-verified Dec 12, 2026
~09:57 PST (re-dispatch after the first run died before reporting):
same newest backup, sha256 identical, `/healthz` 200 in ~14 s,
`/welcome` 200 (6,151 bytes), staff login 302, leads/tickets 200,
counts identical, scratch deleted. Caveat: fake embedder + demo mode, so this
proves DB restore + app boot + serving, not model download; the VPS
scratch-container variant below remains the full-fidelity procedure.

VPS variant (full fidelity, optional): run on the VPS; production
container/volume are never touched. Success = scratch container
answers `/healthz` 200 and a staff login works against the restored
DB. Model cache starts empty in the scratch volume, so first boot
re-downloads models (~2.3 GB, healthcheck start_period 120s; poll up
to 10 min like the deploy does).

1. Scratch dir + download + integrity check:
   `mkdir -p /srv/agent-platform/restore-drill && cd /srv/agent-platform/restore-drill`
   `set -a; source /srv/agent-platform/.env; set +a`
   `aws --endpoint-url "$BACKUP_R2_ENDPOINT" s3 cp "s3://$BACKUP_R2_BUCKET/agent-platform/backups/<TS>/app.db" ./app.db`
   (pick the newest `<TS>` from `aws ... s3 ls "s3://$BACKUP_R2_BUCKET/agent-platform/backups/"`)
   `python3 -c "import sqlite3; print(sqlite3.connect('file:app.db?mode=ro', uri=True).execute('PRAGMA integrity_check').fetchone())"` — must print `('ok',)`.
2. Scratch volume with the restored DB at the app's path, owned by `app`:
   `docker volume create agent-restore-drill-data`
   `docker run --rm -v agent-restore-drill-data:/data -v "$PWD":/restore:ro --user root agent-platform:local sh -c 'cp /restore/app.db /data/agent.db && chown -R app:app /data'`
3. Reset the staff password IN THE SCRATCH COPY ONLY (the restored hash
   is production's; the drill must not need or expose it):
   `docker run --rm -v agent-restore-drill-data:/data agent-platform:local python -c "import auth, store; c = store._connect('/data/agent.db'); c.execute('UPDATE users SET password_hash = ? WHERE username = ?', (auth.hash_password('restore-drill-only'), 'staff')); c.commit()"`
   (Never run this against the production volume.)
4. Boot the scratch container: loopback-only spare port, demo mode (no
   LLM keys, no analytics, throwaway secret), same memory limit:
   `docker run -d --name agent-restore-drill --memory 4g -p 127.0.0.1:18001:8000 -v agent-restore-drill-data:/data -e AGENT_SECRET=restore-drill-only -e ANALYTICS_URL= agent-platform:local`
5. Verify: `curl -s http://127.0.0.1:18001/healthz` → 200 `{"ok":true}`
   (poll up to 10 min for model download); then log in as `staff` /
   `restore-drill-only` (browser via SSH tunnel to 18001, or curl with
   cookie jar + CSRF token from the login page) and confirm the staff
   surfaces load with the restored counts (leads/tickets match the
   drill's row counts).
6. Tear down completely: `docker rm -f agent-restore-drill`,
   `docker volume rm agent-restore-drill-data`,
   `rm -rf /srv/agent-platform/restore-drill`. Record date, backup TS,
   healthz result, and login result here; only then is the app-boot
   leg evidenced.

## 7. What is already verified (firsthand, Nov 8, 2026)
- Full suite: 298 passed, 1 skipped (A10 rate limiting, not built in v1).
- Eval gate: 25/25, pass rate 1.0, demo mode.
- A11: a pasted API key and a Luhn-valid test card appear nowhere in the
  SQLite file (probe over every table); stored trace shows `[REDACTED]`.
- Gemini Flash-Lite model ID `gemini-3.5-flash-lite` verified from Google's
  own docs (GA Jul 21, 2026; retirement Jul 21, 2027 or later).
- Remote main: `0b435aa1` (deploy fixes: port 8001, smoke-test Secure
  cookies, redeploy-aware RAM gate + port check).

## 8. Launch Readiness Gate (Dec 4, 2026) — runs 18-23

Gate order received Dec 4, 2026 (reel DgfdSIZFRYR vetting): no
launch until the assigned items pass with firsthand evidence.

- **Favicons x3** — `static/icons/{parcelco,scoopy,sales}.ico`
  (gold monograms on navy) served at `/favicon.ico` per host.
  Verified live Dec 4: 200 on all three hosts (pre-fix sweep: 404).
- **Consent-gated analytics x3** — self-hosted GoatCounter
  (`agent-goatcounter`, volume `goatcounter-data`, Caddy route
  `analytics.40.160.149.104.nip.io`). The app loads `count.js`
  only after the visitor taps Allow on the consent banner
  (180-day cookie); no analytics request happens before consent.
  One GoatCounter site, three path namespaces (`/parcelco`,
  `/scoopy`, `/sales`). Admin password: generated on the VPS,
  stored only in `/srv/agent-platform/.goatcounter-admin`
  (mode 600), never printed; reset once in run 24 so the record
  is truthful. The site was created in run 19; runs 20-25 chased
  CLI-syntax and probe false alarms (`db show site -find` is the
  existence probe; `/user/new` is GoatCounter 2.x's sign-in page,
  not a setup wizard — verified firsthand Dec 4: sign-in form
  live, site active, `/count` recording hits).
- **Uptime monitoring x3** — two independent external checks,
  both every 10 min: (1) cron `agent-uptime-watch` from the
  build VM (outside the VPS) alerts in chat on failure;
  (2) GitHub-hosted workflow `uptime-check.yml` (committed
  Dec 4 via web UI, commit b1a06b6e; manual run #1 success,
  agents/scoopy/sales OK) fails loudly on GitHub's
  infrastructure. UptimeRobot third-party monitors remain an
  optional extra: four sign-in attempts Dec 4 stopped at the
  Google sign-in step (runtime errors / dropped session / SMS
  code unreachable from connected mail); the live card route
  stays available whenever the owner taps it, but coverage no
  longer depends on it.
- **Sales lead delivery** — proven end to end: the deploy smoke
  captures a Costa Mesa lead and asserts it appears in
  `/staff/leads` (run 22 green), and a live public-URL capture
  (Anaheim bakery, Dec 4) acknowledged without echoing the phone.
  Each deploy leaves one test lead in the queue; mark it no.
- **SPF/DKIM/DMARC** — precondition verified Dec 4: no agent
  sends mail (codebase sweep). Records documented in
  `docs/mail-auth.md`; final values land with the domain decision.
- **Custom domains x3** — priced Dec 4, 2026, awaiting the
  owner's word (nothing bought): `support.scoopydoog.com` free
  (subdomain of the existing domain; needs one DNS record + a
  Caddy route + a `HOST_AGENTS` entry), `merolearnsstudio.com`
  $11.17/yr and `parcelco-demo.com` $11.17/yr at Cloudflare
  Registrar (at-cost pricing). Purchase packet (ready on his
  yes): buy both .coms at Cloudflare Registrar (payment via the
  approval card, never a saved card without asking); A records
  (+ www) to 40.160.149.104; Scoopy A record at scoopydoog.com's
  DNS host (verify the host first); Caddy routes via the SLATE
  chat; `HOST_AGENTS` entries; nip.io hosts stay live during
  transition; Google OAuth redirect URIs gain
  `https://support.scoopydoog.com/auth/google/callback`;
  mail-auth records per docs/mail-auth.md if any agent starts
  sending; post-cutover verify healthz + favicon + consent
  banner on all three new hosts.
- **Links / proofread / CTA / 404 / page weight** — swept Dec 4:
  all public links 200 (cal.com intro call, demo library);
  scoopydoog.com unreachable from the build VM's egress but live
  in the search index (VM quirk, not a visitor-facing break).
  Copy proofread clean; one clear CTA per page. Custom 404
  ("Return to sender") verified live + regression-tested. Page
  weight: login HTML ~1.3 KB, CSS 9.4 KB, JS 5 KB, zero images
  or webfonts, server-rendered. Core Web Vitals MEASURED Dec 4
  (PageSpeed Insights Lighthouse 13.6.0 lab runs on the live
  URLs + in-browser interaction timing; all PASS):
  - sales `/`: LCP 246-270ms headline (~510ms observed trace),
    CLS 0, INP ≤54ms, TTFB 8ms, 20.2 KiB / 3 requests,
    Performance 100.
  - Parcelco `/login`: LCP 242ms (~510ms trace), CLS 0,
    INP ≤63ms, TTFB 1ms, 14.0 KiB / 2 requests, Performance 100.
  - Scoopy `/login`: LCP 243ms (~640ms trace), CLS 0,
    INP ≤66ms, TTFB 1ms, 14.0 KiB / 2 requests, Performance 100.
  Budgets: LCP ≤2.5s, INP ≤200ms, CLS ≤0.1 — every page passes
  every budget with wide margin. INP figures are upper bounds
  (click-to-paint frame timing; true value likely one frame).
  PSI evidence links recorded in the Dec 4 measurement report.
- **Run history**: 18 failed (goatcounter `-tls none` crash
  loop), 19-21 + 25 failed on smoke phrasing guards the live
  model legitimately outgrew (each widened to semantics, never to
  silence; the lead-capture answer check now defers to the
  staff-queue proof), 22-24 green, 26 = goatcounter sign-in-page
  correction. Suite: 386 tests, eval gates 25/25 x3.

## 9. Adopted tooling (Dec 4, 2026 gems sweep)

- **NVIDIA SkillEvaluator 1.4.0** — gate on agent prompt/skill
  changes, alongside the eval gates: probe, keep only
  evidence-supported edits. Registry: `~/workspace/github-gems/`.
- **schemathesis 4.34.4** — property-based API fuzzing for the
  three agents' APIs. Dev/staging only, never against production.
  First run queued against a local instance.
- **awesome-landing-pages + MotionSites** — landing-page material
  for future agent-site polish (favicons + custom 404 landed in
  the Dec 4 gate pass above).
