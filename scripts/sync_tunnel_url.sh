#!/usr/bin/env bash
# Keeps the bot in step with the Cloudflare quick-tunnel URL of THIS app (port 8085 only).
#
#   1. /healthz of the local webhook server must answer 200 (otherwise nothing to publish).
#   2. The dedicated tunnel service ($TUNNEL_SERVICE, default cloudflared-lifeos) is restarted ONLY if it is
#      inactive. Never kill cloudflared processes by name: another bot's tunnel (port 8000) runs on the same machine.
#   3. The newest https://<name>.trycloudflare.com in the tunnel service's journal is the candidate URL; its
#      /healthz must answer 200 too.
#   4. If it differs from data/webapp_url.txt (or from PUBLIC_URL in .env): write data/webapp_url.txt, update
#      PUBLIC_URL= in .env (ownership and mode preserved), point the Telegram menu button at
#      <url>/webapp?v=<app_version>&secret=<WEBHOOK_SECRET>, and restart the bot.
#
# Runs as root from deploy/lifeos_tunnel_sync.timer (root can read the journal and restart services).
# Secrets (bot token, webhook secret) are never printed and never put on a command line.

set -uo pipefail

WEBAPP_PORT="${WEBAPP_PORT:-8085}"
REPO_DIR="${REPO_DIR:-/home/opc/life_os_bot}"
TUNNEL_SERVICE="${TUNNEL_SERVICE:-cloudflared-lifeos}"
BOT_SERVICE="${BOT_SERVICE:-life_os_bot}"
FILE_OWNER="${FILE_OWNER:-opc:opc}"

DATA_DIR="${REPO_DIR}/data"
URL_FILE="${DATA_DIR}/webapp_url.txt"
VERSION_FILE="${DATA_DIR}/app_version.txt"
ENV_FILE="${REPO_DIR}/.env"
LOCAL_BASE="http://127.0.0.1:${WEBAPP_PORT}"

log() { printf '[lifeos-tunnel-sync] %s\n' "$*"; }
die() { log "ERROR: $*"; exit 1; }

# Never run two syncs at once (timer run + manual run).
if command -v flock >/dev/null 2>&1; then
  exec 9>"${LOCK_FILE:-/tmp/lifeos_tunnel_sync.lock}"
  flock -n 9 || { log "another sync is running, skipping"; exit 0; }
fi

http_code() { curl -s -o /dev/null -w '%{http_code}' --max-time "${2:-5}" "$1" 2>/dev/null || true; }

# Value of KEY= from .env without sourcing it (values may contain shell metacharacters).
env_get() {
  [ -f "$ENV_FILE" ] || return 0
  grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" "$ENV_FILE" | tail -n 1 \
    | sed -E "s/^[^=]*=//; s/^[\"']//; s/[\"'][[:space:]]*\$//"
}

# --- 1. the app itself must be up ------------------------------------------------------------------
[ "$(http_code "${LOCAL_BASE}/healthz")" = "200" ] \
  || die "${LOCAL_BASE}/healthz is not 200 - is ${BOT_SERVICE} running?"

# --- 2. the dedicated tunnel service ---------------------------------------------------------------
if ! systemctl is-active --quiet "${TUNNEL_SERVICE}"; then
  log "${TUNNEL_SERVICE} is inactive, restarting it"
  systemctl restart "${TUNNEL_SERVICE}" || die "could not restart ${TUNNEL_SERVICE}"
  sleep 10   # a quick tunnel needs a few seconds to print its URL
fi

# --- 3. newest tunnel URL --------------------------------------------------------------------------
NEW_URL="$(journalctl -u "${TUNNEL_SERVICE}" -n 200 --no-pager 2>/dev/null \
  | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -n 1)"
[ -n "${NEW_URL}" ] || die "no trycloudflare.com URL in the last 200 lines of ${TUNNEL_SERVICE}"

ok=""
for _ in 1 2 3 4 5; do   # a fresh hostname needs a moment before DNS and the edge answer
  if [ "$(http_code "${NEW_URL}/healthz" 10)" = "200" ]; then ok=1; break; fi
  sleep 4
done
[ -n "$ok" ] || die "${NEW_URL}/healthz is not 200 (tunnel not ready or pointing elsewhere)"

# --- 4. publish it if it changed -------------------------------------------------------------------
CURRENT_FILE_URL="$(cat "${URL_FILE}" 2>/dev/null | head -n 1 | tr -d '[:space:]')"
CURRENT_ENV_URL="$(env_get PUBLIC_URL | tr -d '[:space:]')"
if [ "${NEW_URL}" = "${CURRENT_FILE_URL}" ] && [ "${NEW_URL}" = "${CURRENT_ENV_URL}" ]; then
  exit 0   # nothing changed: stay quiet
fi
log "tunnel URL changed: ${CURRENT_FILE_URL:-<none>} -> ${NEW_URL}"

mkdir -p "${DATA_DIR}" && chown "${FILE_OWNER}" "${DATA_DIR}" 2>/dev/null || true

# 4a. data/webapp_url.txt (atomic, owned by opc)
TMP_URL="$(mktemp "${DATA_DIR}/.webapp_url.XXXXXX")" || die "cannot write in ${DATA_DIR}"
printf '%s\n' "${NEW_URL}" > "${TMP_URL}"
chmod 644 "${TMP_URL}"
chown "${FILE_OWNER}" "${TMP_URL}" 2>/dev/null || log "warning: chown ${FILE_OWNER} failed on webapp_url.txt"
mv -f "${TMP_URL}" "${URL_FILE}"

# 4b. PUBLIC_URL= in .env (same directory temp file, ownership and mode copied from the original)
if [ -f "${ENV_FILE}" ]; then
  TMP_ENV="$(mktemp "${REPO_DIR}/.env.sync.XXXXXX")" || die "cannot write in ${REPO_DIR}"
  if grep -qE '^[[:space:]]*PUBLIC_URL=' "${ENV_FILE}"; then
    awk -v url="${NEW_URL}" '
      /^[[:space:]]*PUBLIC_URL=/ { if (!done) { print "PUBLIC_URL=" url; done = 1 } ; next }
      { print }' "${ENV_FILE}" > "${TMP_ENV}"
  else
    { cat "${ENV_FILE}"; [ -n "$(tail -c1 "${ENV_FILE}")" ] && echo; echo "PUBLIC_URL=${NEW_URL}"; } > "${TMP_ENV}"
  fi
  chown --reference="${ENV_FILE}" "${TMP_ENV}" 2>/dev/null || chown "${FILE_OWNER}" "${TMP_ENV}" 2>/dev/null || true
  chmod --reference="${ENV_FILE}" "${TMP_ENV}" 2>/dev/null || chmod 600 "${TMP_ENV}"
  mv -f "${TMP_ENV}" "${ENV_FILE}"
else
  log "warning: ${ENV_FILE} not found, PUBLIC_URL not updated"
fi

# 4c. Telegram menu button -> <url>/webapp?v=<app_version>&secret=<WEBHOOK_SECRET>
BOT_TOKEN="$(env_get BOT_TOKEN)"
ADMIN_ID="$(env_get ADMIN_ID)"
SECRET="$(env_get WEBHOOK_SECRET)"
if [ -n "${BOT_TOKEN}" ] && [ -n "${ADMIN_ID}" ] && command -v python3 >/dev/null 2>&1; then
  APP_VERSION="$(head -n 1 "${VERSION_FILE}" 2>/dev/null | tr -d '[:space:]')"
  [ -n "${APP_VERSION}" ] || APP_VERSION="$(stat -c %Y "${REPO_DIR}/webapp/index.html" 2>/dev/null || echo 0)"
  PAYLOAD="$(NEW_URL="${NEW_URL}" APP_VERSION="${APP_VERSION}" SECRET="${SECRET}" ADMIN_ID="${ADMIN_ID}" python3 - <<'PY'
import json, os
from urllib.parse import quote
url = "%s/webapp?v=%s" % (os.environ["NEW_URL"], quote(os.environ["APP_VERSION"], safe=""))
if os.environ.get("SECRET"):
    url += "&secret=" + quote(os.environ["SECRET"], safe="")
print(json.dumps({
    "chat_id": int(os.environ["ADMIN_ID"]),
    "menu_button": {"type": "web_app", "text": "\U0001F4CA LifeOS", "web_app": {"url": url}},
}))
PY
)"
  if [ -n "${PAYLOAD}" ]; then
    # Neither the bot token (curl config on stdin) nor the secret in the URL (private temp file) ever
    # appears on a command line, so `ps` cannot show them.
    PAYLOAD_FILE="$(mktemp)" && printf '%s' "${PAYLOAD}" > "${PAYLOAD_FILE}"
    CODE="$(printf 'url = "https://api.telegram.org/bot%s/setChatMenuButton"\n' "${BOT_TOKEN}" \
      | curl -s -K - -o /dev/null -w '%{http_code}' --max-time 15 \
          -H 'Content-Type: application/json' --data-binary "@${PAYLOAD_FILE}" 2>/dev/null || true)"
    rm -f "${PAYLOAD_FILE}"
    if [ "${CODE}" = "200" ]; then log "Telegram menu button updated"; else log "warning: setChatMenuButton answered HTTP ${CODE:-none}"; fi
  fi
else
  log "warning: BOT_TOKEN/ADMIN_ID missing in .env or python3 unavailable: menu button not updated (the bot sets it at startup)"
fi

# 4d. restart the bot so its buttons carry the new URL
systemctl restart "${BOT_SERVICE}" || die "could not restart ${BOT_SERVICE}"
log "done: ${BOT_SERVICE} restarted with ${NEW_URL}"
