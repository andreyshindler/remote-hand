#!/usr/bin/env bash
# RemoteHand auto-deploy for a VPS behind nginx (docker-compose.nginx.yml).
#
# Run it from cron every few minutes. When the branch on GitHub has new commits it
# fast-forwards the checkout, then:
#   - server/ or the compose file changed -> rebuilds and restarts the container
#   - only flows/ changed                 -> asks the running server to reload flows
#   - android/ changed                    -> tells you a new APK has to be installed
# and sends a short Telegram message to the allowed users (if the bot is configured).
#
# Install (see README "Auto-deploy"):
#   chmod +x deploy/autodeploy.sh
#   crontab -e   ->   */5 * * * * /path/to/remote-hand/deploy/autodeploy.sh >> /path/to/remote-hand/deploy/autodeploy.log 2>&1
#
# Settings (optional, as environment variables in the crontab line):
#   RH_BRANCH        branch to follow (default: the branch currently checked out)
#   RH_COMPOSE_FILE  compose file (default: docker-compose.nginx.yml)
#   RH_NOTIFY=0      no Telegram messages

set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export GIT_TERMINAL_PROMPT=0          # never hang waiting for a password under cron

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR" || exit 1

COMPOSE_FILE="${RH_COMPOSE_FILE:-docker-compose.nginx.yml}"
BRANCH="${RH_BRANCH:-$(git rev-parse --abbrev-ref HEAD)}"

FAILED_FILE="$REPO_DIR/deploy/.autodeploy.failed"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

# Read one value from .env without sourcing it (values may contain shell characters).
env_value() {
    local line
    line="$(grep -E "^$1=" .env 2>/dev/null | tail -n 1)" || true
    line="${line#*=}"
    line="${line%\"}"; line="${line#\"}"
    printf '%s' "$line"
}

notify() {
    [ "${RH_NOTIFY:-1}" = "0" ] && return 0
    local token users uid
    token="$(env_value TELEGRAM_BOT_TOKEN)"
    users="$(env_value TELEGRAM_ALLOWED_USERS)"
    [ -z "$token" ] || [ -z "$users" ] && return 0
    for uid in ${users//[,;]/ }; do
        curl -fsS -m 15 "https://api.telegram.org/bot${token}/sendMessage" \
            --data-urlencode "chat_id=${uid}" --data-urlencode "text=$1" >/dev/null 2>&1 || true
    done
}

# One run at a time (a slow build must not overlap with the next cron tick).
exec 9>"$REPO_DIR/deploy/.autodeploy.lock"
flock -n 9 || exit 0

if ! git fetch -q origin "$BRANCH" 2>/tmp/rh-autodeploy-fetch.err; then
    log "ERROR: git fetch failed: $(tr '\n' ' ' </tmp/rh-autodeploy-fetch.err)"
    exit 1
fi

OLD="$(git rev-parse HEAD)"
NEW="$(git rev-parse FETCH_HEAD)"
[ "$OLD" = "$NEW" ] && exit 0          # nothing new: stay quiet

if ! git merge -q --ff-only FETCH_HEAD; then
    log "ERROR: cannot fast-forward $BRANCH to ${NEW:0:7} (local edits to tracked files?). Run 'git status' in $REPO_DIR."
    # Tell Telegram once per commit, not on every cron tick.
    if [ "$(cat "$FAILED_FILE" 2>/dev/null)" != "$NEW" ]; then
        notify "❌ RemoteHand auto-deploy: cannot update to ${NEW:0:7} (local changes on the VPS). Check 'git status'."
        echo "$NEW" >"$FAILED_FILE"
    fi
    exit 1
fi

rm -f "$FAILED_FILE"
CHANGED="$(git diff --name-only "$OLD" "$NEW")"
SUMMARY="$(git log --format='• %s' "$OLD..$NEW" | head -n 5)"
log "updated ${OLD:0:7} -> ${NEW:0:7}"

needs_build=0; flows_changed=0; android_changed=0
grep -qE '^(server/|'"${COMPOSE_FILE//./\\.}"'$)' <<<"$CHANGED" && needs_build=1
grep -q '^flows/' <<<"$CHANGED" && flows_changed=1
grep -q '^android/' <<<"$CHANGED" && android_changed=1

PORT="$(env_value RH_PORT)"; PORT="${PORT:-8765}"
result=""

if [ $needs_build = 1 ]; then
    log "server changed: rebuilding"
    if docker compose -f "$COMPOSE_FILE" up -d --build; then
        ok=0
        for _ in $(seq 1 20); do
            if curl -fsS -m 5 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then ok=1; break; fi
            sleep 3
        done
        if [ $ok = 1 ]; then
            result="server rebuilt and healthy"
        else
            result="⚠️ server rebuilt but /health does not answer: check 'docker compose -f $COMPOSE_FILE logs server'"
        fi
    else
        result="❌ docker compose build failed (see $REPO_DIR/deploy/autodeploy.log)"
    fi
elif [ $flows_changed = 1 ]; then
    token="$(env_value API_TOKEN)"
    if curl -fsS -m 15 -X POST -H "Authorization: Bearer ${token}" \
            "http://127.0.0.1:${PORT}/flows/reload" >/tmp/rh-autodeploy-reload.out 2>&1; then
        result="flows reloaded: $(cat /tmp/rh-autodeploy-reload.out)"
    else
        result="⚠️ flow reload failed: $(cat /tmp/rh-autodeploy-reload.out). Send /reload in Telegram."
    fi
else
    result="no server or flow changes"
fi
log "$result"

msg="🚀 RemoteHand deployed ${NEW:0:7}
${SUMMARY}
${result}"
if [ $android_changed = 1 ]; then
    msg="${msg}
📱 The Android app changed: install the new APK on the tablet."
fi
notify "$msg"
