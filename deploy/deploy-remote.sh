#!/usr/bin/env bash
# Agent platform — VPS-side deploy, run ON the VPS via SSH by the deploy
# workflow (.github/workflows/deploy.yml). Never run from the dev VM.
#
# Usage: deploy-remote.sh <expected-sha>
#
# Steps, each failing loudly (set -euo pipefail; a failure aborts the run
# and the workflow reports it — never silently serve a broken deploy):
#   0. RAM gate: refuse unless >= 5 GB is free (app needs ~2.9-3.4 GB RSS);
#      a running agent-platform container's RAM counts, since the redeploy
#      frees it before the new container starts.
#   1. Ensure AGENT_SECRET exists in /srv/agent-platform/.env (generated
#      on first install, persisted in the .env, never printed).
#   2. docker compose build (from /srv/agent-platform/repo) && up -d.
#   3. Poll /healthz from inside the VPS for up to 10 minutes (first boot
#      downloads ~2.3 GB of models into the /data volume).
#   4. End-to-end smoke: deploy/smoke-test.py (login + refund-policy
#      question, $50 answer with sources, demo banner).
#   5. Install the nightly backup cron if absent.
#   6. Disk guard: refuse to finish if / drops below 5 GB free.
#
# Never touches SLATE's files, routes, or env. Never prints a secret.
# The Caddy route is NOT touched here — one-time manual append, see
# deploy/caddy-snippet and deploy/CHECKLIST.md.

set -euo pipefail

APP_DIR="/srv/agent-platform"
REPO_DIR="$APP_DIR/repo"
COMPOSE_FILE="$APP_DIR/docker-compose.yml"
ENV_FILE="$APP_DIR/.env"
EXPECTED_SHA="${1:-}"

log() { echo "[agent-deploy $(date -u +%FT%TZ)] $*"; }

[ -n "$EXPECTED_SHA" ] || { log "ERROR: expected SHA not given"; exit 1; }
[ -f "$COMPOSE_FILE" ] || { log "ERROR: $COMPOSE_FILE not found (did the workflow copy it?)"; exit 1; }
[ -f "$ENV_FILE" ] || { log "ERROR: $ENV_FILE not found (did the workflow write it from secrets?)"; exit 1; }
[ -d "$REPO_DIR/.git" ] || { log "ERROR: $REPO_DIR is not a git checkout"; exit 1; }
for cmd in docker git python3 openssl; do
  command -v "$cmd" >/dev/null || { log "ERROR: $cmd not found on the VPS"; exit 1; }
done

# --- 0. RAM gate ------------------------------------------------------------
# A redeploy replaces the running agent-platform container, so the RAM it
# holds now is freed before the new one starts — count it toward the gate.
# (Run 3 tripped the gate at 3340 MB free while the run-2 container held
# 1.664 GiB; without the reclaim the gate double-counts the app's own
# memory on every redeploy.)
FREE_MB="$(free -m | awk '/^Mem:/ {print $7}')"
RECLAIM_MB=0
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'agent-platform'; then
  USAGE="$(docker stats --no-stream --format '{{.MemUsage}}' agent-platform 2>/dev/null | awk '{print $1}')"
  RECLAIM_MB="$(echo "${USAGE:-0}" | awk '/GiB$/ {printf "%d", $1 * 1024; exit} /MiB$/ {printf "%d", $1; exit} /KiB$/ {printf "%d", $1 / 1024; exit} {print 0}')"
  log "running agent-platform container holds ${USAGE:-unknown} (${RECLAIM_MB} MB) — freed on recreate, counted toward the gate"
fi
EFFECTIVE_MB=$((FREE_MB + RECLAIM_MB))
log "free RAM: ${FREE_MB} MB (+ ${RECLAIM_MB} MB reclaimable = ${EFFECTIVE_MB} MB effective; need >= 5120 MB for the app + SLATE headroom)"
if [ "$EFFECTIVE_MB" -lt 5120 ]; then
  log "ERROR: not enough free RAM to start the app (free=${FREE_MB} MB + reclaimable=${RECLAIM_MB} MB = ${EFFECTIVE_MB} MB, need 5120 MB)."
  log "Do not lower the limit to force it — report the numbers instead."
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' 2>/dev/null || true
  exit 1
fi
log "disk free on /: $(df -h / --output=avail | tail -1)"

# --- 0b. The checkout must be exactly the commit being deployed -------------
ACTUAL_SHA="$(git -C "$REPO_DIR" rev-parse HEAD)"
[ "$ACTUAL_SHA" = "$EXPECTED_SHA" ] || {
  log "ERROR: checkout is $ACTUAL_SHA, expected $EXPECTED_SHA (did the pull race?)"
  exit 1
}
log "deploying $ACTUAL_SHA"

# --- 1. AGENT_SECRET (sessions) --------------------------------------------
if ! grep -q '^AGENT_SECRET=.\+' "$ENV_FILE"; then
  log "generating AGENT_SECRET (first install; persisted in the .env)"
  umask 077
  echo "AGENT_SECRET=$(openssl rand -hex 32)" >> "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

# --- 2. Build + start --------------------------------------------------------
log "building image on the VPS (pip install; models download at first boot, not here)"
docker compose -f "$COMPOSE_FILE" build
log "starting container"
# --- 2b. Host port must be free (SLATE's API owns 127.0.0.1:8000) -----------
# On a redeploy the running agent-platform container legitimately holds
# 8001 (its docker-proxy listener); compose recreates it and re-binds.
# Only a FOREIGN listener is an error — run 4 tripped on our own.
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx 'agent-platform'; then
  log "agent-platform container is running (redeploy) — it holds 127.0.0.1:8001, compose will re-bind it"
elif command -v ss >/dev/null; then
  if ss -ltn 2>/dev/null | grep -q '127.0.0.1:8001'; then
    log "ERROR: 127.0.0.1:8001 is already in use:"
    ss -ltnp 2>/dev/null | grep '8001' || true
    exit 1
  fi
  log "host port 127.0.0.1:8001 is free"
else
  log "WARNING: ss not found, skipping host-port check"
fi
docker compose -f "$COMPOSE_FILE" up -d --remove-orphans

# --- 3. Health poll (up to 10 min; first boot downloads the models) ---------
log "polling /healthz (up to 10 min)"
HEALTH_OK=0
for i in $(seq 1 120); do
  if curl -fsS -m 5 http://127.0.0.1:8001/healthz >/dev/null 2>&1; then
    HEALTH_OK=1
    log "healthz ok after ~$((i * 5))s"
    break
  fi
  sleep 5
done
if [ "$HEALTH_OK" -ne 1 ]; then
  log "ERROR: /healthz never came up in 10 min — container logs:"
  docker compose -f "$COMPOSE_FILE" logs --tail 50 agent-platform || true
  exit 1
fi

# --- 3b. Analytics (GoatCounter) site ensure --------------------------------
# The goatcounter service starts with compose. Its site + admin user are
# created once: the admin password is generated here, stored only in a
# 600 file on the VPS, and never printed. Re-running is a no-op once the
# site exists. The dashboard password can be reset by recreating the user
# (see deploy/CHECKLIST.md). A goatcounter failure is loud but does not
# abort the deploy: the agents are the product, analytics is a gate item
# that must never take them down.
GC_ADMIN_FILE="$APP_DIR/.goatcounter-admin"
GC_VHOST="analytics.40.160.149.104.nip.io"
# Explicit absolute DB path + explicit user/workdir on every CLI
# call. Runs 19-22 proved the bare CLI writes a different database
# than serve reads (exec's default user/workdir differ), so creates
# exited 0 into a throwaway DB while serve saw zero sites.
GC_DB="sqlite+/home/goatcounter/goatcounter-data/db.sqlite3"
gc_cli() {
  docker exec -u goatcounter -w /home/goatcounter agent-goatcounter \
    goatcounter "$@" -db "$GC_DB"
}
GC_OK=0
for i in $(seq 1 24); do
  if [ "$(docker inspect -f '{{.State.Running}}' agent-goatcounter 2>/dev/null)" = "true" ]; then
    GC_OK=1
    break
  fi
  sleep 5
done
gc_site_exists() {
  # Authoritative CLI probe: `db show site -find <vhost>` (singular
  # "site"; -find is required — bare `db show sites` errors with
  # "need at least one -find flag", runs 20-23). The HTTP sign-in
  # probe was dropped: the setup wizard page also carries a sign-in
  # link, so it reported a site that did not exist.
  gc_cli db show site -find "$GC_VHOST" 2>/dev/null | grep -q "$GC_VHOST"
}
if [ "$GC_OK" -ne 1 ]; then
  log "WARNING: agent-goatcounter is not running; analytics pending. Container logs:"
  docker logs --tail 30 agent-goatcounter 2>&1 || true
elif gc_site_exists; then
  log "goatcounter site already exists"
  gc_cli db show site -find "$GC_VHOST" 2>&1 | head -5 || true
  # Run 20 overwrote the admin file with a password its refused
  # create never set, so the file may not match the real admin
  # password. Reset it once (sentinel-gated) so the file is truthful.
  if [ ! -f "$GC_ADMIN_FILE.ok" ]; then
    GC_PASS="$(openssl rand -base64 24)"
    if gc_cli db update users \
      -find=merolearns@gmail.com -password "$GC_PASS" >/dev/null 2>&1; then
      umask 077
      printf 'email=merolearns@gmail.com\npassword=%s\n' "$GC_PASS" > "$GC_ADMIN_FILE"
      chmod 600 "$GC_ADMIN_FILE"
      touch "$GC_ADMIN_FILE.ok"
      log "goatcounter admin password reset (recorded in $GC_ADMIN_FILE, mode 600)"
    else
      log "WARNING: goatcounter admin password reset failed; dashboard login needs a manual reset"
    fi
    unset GC_PASS
  fi
else
  log "creating goatcounter site (first install)"
  GC_PASS="$(openssl rand -base64 24)"
  if gc_cli db create site \
    -vhost "$GC_VHOST" \
    -user.email "merolearns@gmail.com" \
    -password "$GC_PASS" >/dev/null 2>&1; then
    # Record the password only once the create actually set it; a
    # refused duplicate must never overwrite the real admin record.
    umask 077
    printf 'email=merolearns@gmail.com\npassword=%s\n' "$GC_PASS" > "$GC_ADMIN_FILE"
    chmod 600 "$GC_ADMIN_FILE"
    touch "$GC_ADMIN_FILE.ok"
    log "goatcounter site created (admin password in $GC_ADMIN_FILE, mode 600)"
  elif gc_site_exists; then
    log "goatcounter site already exists (create refused the duplicate)"
  else
    log "WARNING: goatcounter site creation failed; analytics pending. Container logs:"
    docker logs --tail 30 agent-goatcounter 2>&1 || true
  fi
  unset GC_PASS
fi
# The site must truly exist and the count script must answer before
# we call analytics live. count.js alone proves nothing (it serves
# 200 with zero sites configured — runs 19-22). Serve loads its
# site list at startup, so restart it after any create/reset, then
# verify over HTTP with the real Host header: a configured site
# sends / to the sign-in page; the setup wizard means no site.
docker restart agent-goatcounter >/dev/null 2>&1 || true
for i in $(seq 1 12); do
  if docker exec agent-goatcounter wget -qO- http://127.0.0.1:8081/count.js >/dev/null 2>&1; then
    break
  fi
  sleep 5
done
GC_HOME_HEADERS="$(docker exec agent-goatcounter wget -S -O /dev/null \
  --header="Host: $GC_VHOST" http://127.0.0.1:8081/ 2>&1 || true)"
if printf '%s' "$GC_HOME_HEADERS" | grep -qi "user/new"; then
  log "WARNING: goatcounter still serves the setup wizard; analytics pending. Sites:"
  gc_cli db show site -find "$GC_VHOST" 2>&1 | head -10 || true
elif gc_site_exists; then
  log "goatcounter site verified (serve answers for $GC_VHOST)"
else
  log "WARNING: goatcounter site missing after ensure; analytics pending"
fi
if docker exec agent-goatcounter wget -qO- http://127.0.0.1:8081/count.js >/dev/null 2>&1; then
  log "goatcounter count.js ok"
else
  log "WARNING: goatcounter count.js not answering yet (site may need a restart to load)"
fi

# --- 4. End-to-end smoke ------------------------------------------------------
log "running smoke test (login + refund-policy question)"
python3 "$REPO_DIR/deploy/smoke-test.py"

# --- 5. Nightly backup cron (idempotent) --------------------------------------
CRON_FILE="/etc/cron.d/agent-platform-backup"
CRON_LINE="30 3 * * * root /bin/bash $REPO_DIR/deploy/backup.sh >> /var/log/agent-platform-backup.log 2>&1"
if [ -f "$CRON_FILE" ] && grep -q "agent-platform-backup" "$CRON_FILE"; then
  log "backup cron already installed"
else
  log "installing nightly backup cron (03:30 UTC, offset from SLATE's 03:00)"
  printf '%s\n' "$CRON_LINE" > "$CRON_FILE"
  chmod 644 "$CRON_FILE"
fi

# --- 6. Disk guard -------------------------------------------------------------
FREE_GB="$(df -BG / --output=avail | tail -1 | tr -dc '0-9')"
if [ "$FREE_GB" -lt 5 ]; then
  log "ERROR: disk free on / is ${FREE_GB} GB (< 5 GB) after deploy — investigate before going live"
  exit 1
fi

log "deploy ok: $ACTUAL_SHA live on localhost:8001 (public URL needs the Caddy route — see deploy/CHECKLIST.md)"
