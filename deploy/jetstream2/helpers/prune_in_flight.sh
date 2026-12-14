#!/usr/bin/env bash
# prune_in_flight.sh — drive the expired in-flight-claim prune
# (POST /v1/admin/maintenance/prune-in-flight). Cron-friendly: silent on
# empty runs, lockfile-guarded so overlapping invocations are skipped cleanly.
#
# What the API does per run (policy lives server-side, IN_FLIGHT_* in .env.api
# and the app_settings overrides):
#   - every row in msa_in_flight_claims whose expires_at has passed is deleted.
#     A claim expires 24 h after it started if it never heartbeats, or 60 min
#     after its last heartbeat;
#   - expired claims are already hidden from every read, so this is only the
#     physical cleanup. A missed run costs table bloat, never a wrong answer.
#
# Cron entry (every 15 min):
#   */15 * * * * /opt/af3-cache/deploy/jetstream2/helpers/prune_in_flight.sh >> /mnt/pgdata/backups/prune_in_flight.log 2>&1
#
# PRUNE_DRY_RUN=1 asks the API to report what it WOULD delete without touching rows.
# Exits: 0 success or nothing-to-do; 1 transient error; 2 misconfiguration.

set -euo pipefail

# ---- config (override via env if needed) ------------------------------------
DEPLOY_DIR="${DEPLOY_DIR:-/opt/af3-cache/deploy/jetstream2}"
ENV_FILE="${ENV_FILE:-${DEPLOY_DIR}/.env.api}"
LOG_FILE="${LOG_FILE:-/mnt/pgdata/backups/prune_in_flight.log}"
LOCK_FILE="${LOCK_FILE:-/tmp/prune_in_flight.lock}"
CURL_TIMEOUT="${CURL_TIMEOUT:-60}"
PRUNE_DRY_RUN="${PRUNE_DRY_RUN:-0}"

# ---- preflight ---------------------------------------------------------------
[ -r "$ENV_FILE" ] || { echo "prune_in_flight: missing $ENV_FILE" >&2; exit 2; }
KEY=$(grep -E '^ADMIN_API_KEY=' "$ENV_FILE" | cut -d= -f2-)
HOST=$(grep -E '^PUBLIC_HOST='   "$ENV_FILE" | cut -d= -f2-)
[ -n "$KEY"  ] || { echo "prune_in_flight: no ADMIN_API_KEY in $ENV_FILE" >&2; exit 2; }
[ -n "$HOST" ] || { echo "prune_in_flight: no PUBLIC_HOST in $ENV_FILE"   >&2; exit 2; }
BASE_URL="${BASE_URL:-https://${HOST}}"   # override for local testing (http://127.0.0.1:PORT)

# ---- single-instance lock (silent skip if another run is active) -------------
exec 9>"$LOCK_FILE"
flock -n 9 || exit 0

ts()  { date -u '+%Y-%m-%dT%H:%M:%SZ'; }
log() { printf '%s %s\n' "$(ts)" "$*" >> "$LOG_FILE"; }

body='{}'
[ "$PRUNE_DRY_RUN" = "1" ] && body='{"dry_run": true}'

resp=$(curl -sk --max-time "$CURL_TIMEOUT" -w $'\n%{http_code}' -X POST \
            "${BASE_URL}/v1/admin/maintenance/prune-in-flight" \
            -H "X-API-Key: ${KEY}" -H 'content-type: application/json' \
            -d "$body" 2>/dev/null) || resp=$'\n000'
http=$(printf '%s' "$resp" | tail -n1)
json=$(printf '%s' "$resp" | sed '$d')

if [ "$http" != "200" ]; then
  log "ERROR: http=${http} body=$(printf '%s' "$json" | head -c 300)"
  echo "prune_in_flight: http=${http}" >&2
  exit 1
fi

# One summary line. Quiet when no claim was past its expiry.
summary=$(PRUNE_JSON="$json" python3 - <<'PY'
import json, os, sys
d = json.loads(os.environ["PRUNE_JSON"])
if d["expired"] == 0:
    sys.exit(0)
print("expired=%d deleted=%d dry_run=%s" % (d["expired"], d["deleted"], d["dry_run"]))
PY
) || { log "ERROR: could not parse response"; exit 1; }

[ -z "$summary" ] && exit 0            # nothing expired -> cron stays silent

log "$summary"
# stdout -> cron mails only when something happened
printf 'prune_in_flight: %s\n' "$summary"
