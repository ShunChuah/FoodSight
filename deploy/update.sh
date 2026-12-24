#!/usr/bin/env bash
# Puts the newest commit of main online on the server. Cron starts it every 5 minutes:
#   */5 * * * * bash /opt/foodsight/deploy/update.sh > /dev/null 2>&1
#
# Each turn it asks GitHub whether main has a new commit. Nothing new: it stops without a word.
# A new commit: it pulls it (fast-forward only), updates the pipeline's Python packages when
# requirements.txt changed, rebuilds and restarts what changed (docker compose up -d --build),
# checks that the website answers, and writes one line to LOG.
# - It waits while the nightly update (run_update.py) runs, so the pipeline's code never changes under it.
# - A commit that failed is logged once, not every 5 minutes; the next new commit is tried as usual.
# - Run by hand (bash deploy/update.sh) it also shows what it does, and tries a failed commit again.
# - It never runs a database migration: run those by hand (see "Server" in CLAUDE.md).
set -uo pipefail

STATE_DIR="${DEPLOY_STATE_DIR:-/var/lib/foodsight-deploy}"  # deployed: the commit online; failed: the last one that failed
LOG="${DEPLOY_LOG:-/var/log/foodsight-deploy.log}"
BRANCH=main
LOCK_STALE_HOURS=21          # the same as LOCK_STALE_HOURS in run_update.py: a lock this old was left by a crash
HEALTH_WAIT_SECONDS=120      # how long the website may take to answer after a restart

cd "$(dirname "$0")/.." || exit 1    # the project folder, with .env and docker-compose.prod.yml
mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR"
OUT="$STATE_DIR/last-output.txt"     # everything the last attempt printed (git, pip, docker)

by_hand=false
[ -t 1 ] && by_hand=true             # cron sends the output to /dev/null; a person sees a terminal

log()   { echo "$(date '+%F %H:%M') $*" | tee -a "$LOG"; }
about() { git log -1 --format='%h "%s"' "$1" 2>/dev/null || echo "${1:0:7}"; }
short() { git rev-parse --short "$1" 2>/dev/null || echo "${1:0:7}"; }
tidy()  { tr -s '\n\t' '  ' | sed 's/^ *//; s/[ .]*$//'; }   # a message on one line, without its last full stop

# One at a time: a turn that starts while the last one still builds stops at once.
exec 9> "$STATE_DIR/update.lock"
if ! flock -n 9; then
    echo "Another update is running: try again in a few minutes."
    exit 0
fi

# The nightly update's lock (data/state/run.lock, written by run_update.py): it counts while its
# process lives, for LOCK_STALE_HOURS at most, the same rule as run_update.py's.
nightly_running() {
    local lock=data/state/run.lock pid
    [ -f "$lock" ] || return 1
    [ $(( $(date +%s) - $(stat -c %Y "$lock") )) -lt $(( LOCK_STALE_HOURS * 3600 )) ] || return 1
    pid=$(grep -o '"pid": *[0-9]*' "$lock" | grep -o '[0-9]*$')
    [ -z "$pid" ] || kill -0 "$pid" 2>/dev/null
}
if nightly_running; then
    echo "The nightly update is running: the new version waits until it has finished."
    exit 0
fi

# Anything new on GitHub? A failure is logged once, not every 5 minutes, until GitHub answers again.
if ! err=$(git fetch --quiet origin "$BRANCH" 2>&1); then
    if [ ! -f "$STATE_DIR/fetch-failed" ] || $by_hand; then
        log "FAILED to ask GitHub for news: $( (echo "$err" | grep -m1 '^fatal:' || echo "$err" | tail -n1) | tidy)"
    fi
    touch "$STATE_DIR/fetch-failed"
    exit 1
fi
rm -f "$STATE_DIR/fetch-failed"

new=$(git rev-parse "origin/$BRANCH") || exit 1
online=$(cat "$STATE_DIR/deployed" 2>/dev/null)
if [ -z "$online" ]; then            # the first run: the server runs the code it has now
    online=$(git rev-parse HEAD)
    echo "$online" > "$STATE_DIR/deployed"
    log "watching $BRANCH; online now: $(about "$online")"
fi
if [ "$new" = "$online" ]; then
    echo "Nothing new: online is $(about "$online")."
    exit 0
fi
if [ "$new" = "$(cat "$STATE_DIR/failed" 2>/dev/null)" ] && ! $by_hand; then
    exit 0                           # this commit failed before and was logged then
fi

fail() {
    echo "$new" > "$STATE_DIR/failed"
    log "FAILED $(short "$online") -> $(about "$new"): $*. The website still runs $(short "$online"); everything printed is in $OUT"
    exit 1
}

started=$(date +%s)
: > "$OUT"
echo "New on GitHub: $(about "$new"). Putting it online..."

# 1. The code. Fast-forward only, so git refuses a commit that would overwrite a file changed on this
#    server (a decision file the admin page wrote, for example) instead of mixing the two.
if ! err=$(git merge --ff-only "origin/$BRANCH" 2>&1); then
    echo "$err" >> "$OUT"
    fail "git refused: $(echo "$err" | grep -v -e '^hint:' -e '^Please' -e '^Aborting' -e '^Updating ' | tidy)"
fi
echo "$err" >> "$OUT"

# 2. The pipeline's Python packages: the nightly update runs in .venv on this server.
if ! git diff --quiet "$online" "$new" -- requirements.txt 2>/dev/null; then
    echo "requirements.txt changed: updating the pipeline's Python packages..."
    .venv/bin/pip install -q -r requirements.txt 2>&1 | tee -a "$OUT" || fail "pip could not install requirements.txt"
fi

# 3. Rebuild and restart what changed (COMPOSE_FILE in .env picks docker-compose.prod.yml).
echo "Rebuilding and restarting what changed: this can take a few minutes..."
docker compose up -d --build 2>&1 | tee -a "$OUT" || fail "docker compose up --build failed: $(tail -n1 "$OUT" | tidy)"
# Caddy reads deploy/Caddyfile only when it starts, and compose does not restart it for a changed file.
if ! git diff --quiet "$online" "$new" -- deploy/Caddyfile 2>/dev/null; then
    docker compose restart caddy 2>&1 | tee -a "$OUT" || fail "Caddy did not restart with the new Caddyfile"
fi

# 4. Does the website answer? Asked on this server, through Caddy, as a visitor would.
domain=$(grep -E '^DOMAIN=' .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '\r"')
healthy=true
if [ -n "$domain" ]; then
    healthy=false
    for _ in $(seq $(( HEALTH_WAIT_SECONDS / 5 ))); do
        if curl -fsS --max-time 5 --resolve "$domain:443:127.0.0.1" "https://$domain/api/v1/health" > /dev/null 2>&1; then
            healthy=true
            break
        fi
        sleep 5
    done
fi

echo "$new" > "$STATE_DIR/deployed"
rm -f "$STATE_DIR/failed"
took=$(( $(date +%s) - started ))
count=$(git rev-list --count "$online..$new" 2>/dev/null)
more=""
[ "${count:-1}" -gt 1 ] && more=" ($count commits)"
if $healthy; then
    log "deployed $(short "$online") -> $(about "$new")$more in $took s"
else
    log "deployed $(short "$online") -> $(about "$new")$more, but the website did not answer for $HEALTH_WAIT_SECONDS s: see docker compose ps and docker compose logs backend"
fi

# 5. Free the disk: the images the new build replaced, and build steps not used for a week.
docker image prune -f > /dev/null 2>&1
docker builder prune -f --filter until=168h > /dev/null 2>&1
exit 0
