#!/bin/sh
# dockerctl-watchdog — host-side independent supervisor (design SS8.7).
#
# systemd timer (dockerctl-watchdog.timer) runs this script every 30 s;
# the script is deliberately INDEPENDENT of the daemon: it reads the
# agent container healthcheck state via `docker inspect` and, only on
# ~2 min of SUSTAINED failure for a container older than the compose
# start_period (120 s), recreates the agent from the recorded last-good tag
# (state/last-good.jsonl) through compose with the host-owned
# watchdog-override.yaml. It NEVER touches the docker daemon itself.
#
# Config knobs (exported before exec):
#   DOCKERCTL_STATE_DIR       (default /var/lib/dockerctl)
#   DOCKERCTL_COMPOSE_DIR     (pinned compose project dir)
#   DOCKERCTL_COMPOSE_FILE    (default compose.yaml)
#   DOCKERCTL_AGENT_SERVICE   (compose service = [compose] agent_service,
#                              default bob-the-agent)
#   DOCKERCTL_AGENT_NAME      (agent container name, default = the service)
#   DOCKERCTL_FAIL_THRESHOLD  (default 4 fails x 30 s ~ 2 min sustained)
#   DOCKERCTL_START_PERIOD_S  (default 120 — the compose start_period)
#   DOCKERCTL_PROJECT_NAME    (default bob-the-agent)
set -u

STATE_DIR="${DOCKERCTL_STATE_DIR:-/var/lib/dockerctl}"
COMPOSE_DIR="${DOCKERCTL_COMPOSE_DIR:-/opt/data/projects/bob-the-agent}"
COMPOSE_FILE="${DOCKERCTL_COMPOSE_FILE:-compose.yaml}"
SERVICE="${DOCKERCTL_AGENT_SERVICE:-bob-the-agent}"
AGENT="${DOCKERCTL_AGENT_NAME:-$SERVICE}"
THRESHOLD="${DOCKERCTL_FAIL_THRESHOLD:-4}"
START_PERIOD_S="${DOCKERCTL_START_PERIOD_S:-120}"
PROJECT_NAME="${DOCKERCTL_PROJECT_NAME:-bob-the-agent}"

# P3-fix blocker 3: create the watchdog state dir BEFORE its first use
# (fail-count truncate at skip_inflight/healthy/counting and the lock
# file). Without this a FIRST-INSTALL run under dash (/bin/sh) aborts or
# silently drops the writes before the recreate branch's own mkdir.
mkdir -p "$STATE_DIR/watchdog" 2>/dev/null || true

STATE_FILE="$STATE_DIR/last-good.jsonl"
INCIDENTS="$STATE_DIR/watchdog/incidents.jsonl"
OVERRIDE="$STATE_DIR/watchdog-override.yaml"
FAIL_FILE="$STATE_DIR/watchdog/fail-count"

log() {
    # NDJSON line to stdout (journald captures); ts ISO-8601 UTC
    printf '{"ts":"%s","event":"%s","fields":%s}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%S%z)" "$1" "$2"
}

# Flock diagnosis (P3 review major 9, verified empirically): not a lock bug.
# The script holds the flock for ZERO time after acquiring (no post-acquire
# hold section), so with 8 lab-harness probes spawned in a tight loop the
# mutual-exclusion window collapses and winner count scales with spawn spread
# (observed 6 POST-LOCK / 2 skip_busy at ~0 spread; hold-carrying probes at
# 40 ms and 500 ms hold always showed 1 winner / 7 skip_busy). In production
# the systemd timer fires every 30 s: two instances can only overlap during a
# slow recreate (the only section that holds the lock meaningfully), where
# the -n skip is the designed behavior. The 8-way race is a lab-harness
# lifetime artifact (probes living ~0 ms), not a script defect; repro kept
# at /tmp/p3-review/probe-flock-race.py.
# --- 1. single-writer: only ONE watchdog instance acts at a time ---
exec 9>"$STATE_DIR/watchdog.lock" 2>/dev/null || {
    log "lock_unavailable" '{"detail":"state dir unreadable"}'
    exit 0
}
flock -n 9 || {
    log "skip_busy" '{"detail":"another watchdog instance holds the flock"}'
    exit 0
}

# --- 2. in-flight/cool-down skip (the state file is the shared record) ---
# task 05 (RV-11): only the LAST inflight record counts (the self-update
# driver appends {"inflight": true} ... {"inflight": false}).
inflight=$(grep -o '"inflight": *\(true\|false\)' "$STATE_FILE" 2>/dev/null | tail -n 1)
case "$inflight" in *true) inflight=1 ;; *) inflight= ;; esac
if [ -n "$inflight" ]; then
    FAIL_FILE="$STATE_DIR/watchdog/fail-count"
    : > "$FAIL_FILE"
    log "skip_inflight" '{"detail":"update in flight per last-good.jsonl"}'
    exit 0
fi

# --- 3. health signal (docker inspect; engine-side healthcheck) ---
health=$(docker inspect --format '{{.State.Health.Status}}' "$AGENT" 2>/dev/null)
started=$(docker inspect --format '{{.State.StartedAt}}' "$AGENT" 2>/dev/null)
if [ -z "$health" ]; then
    log "inspect_failed" '{"detail":"no health signal; no action (fail-closed)"}'
    exit 0
fi

case "$health" in
    healthy)
        : > "$FAIL_FILE" 2>/dev/null
        log "healthy" '{"health":"healthy"}'
        exit 0
        ;;
    starting|none)
        # start_period grace: a starting container is NEVER counted
        log "grace" "{\"health\":\"$health\"}"
        exit 0
        ;;
    unhealthy|failing) ;;
    *)
        log "unknown_state" "{\"health\":\"$health\"}"
        exit 0
        ;;
esac

# --- 4. start_period guard: uptime must exceed 120 s ---
now=$(date +%s)
start=$(date -u -d "$started" +%s 2>/dev/null \
    || python3 -c 'import sys,datetime; s=sys.argv[1].split(".")[0].rstrip("Z"); print(int(datetime.datetime.strptime(s,"%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()))' "$started" 2>/dev/null \
    || echo "$now")
uptime=$((now - start))
if [ "$uptime" -le "$START_PERIOD_S" ]; then
    log "grace_uptime" "{\"uptime_s\":$uptime,\"start_period_s\":$START_PERIOD_S}"
    exit 0
fi

# --- 5. sustained-failure counter (~4 fails at the 30 s cadence ~ 2 min) ---
count=0
[ -f "$FAIL_FILE" ] && count=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
count=$((count + 1))
echo "$count" > "$FAIL_FILE"
if [ "$count" -lt "$THRESHOLD" ]; then
    log "counting" "{\"failures\":$count,\"threshold\":$THRESHOLD}"
    exit 0
fi

# --- 6. last-good lookup from the state file (tag + digest) ---
last_good=$(grep -o '"tag":"[^"]*"' "$STATE_FILE" 2>/dev/null | tail -n 1 | cut -d'"' -f4)
digest=$(grep -o '"digest":"[^"]*"' "$STATE_FILE" 2>/dev/null | tail -n 1 | cut -d'"' -f4)
if [ -z "$last_good" ]; then
    log "no_last_good" '{"detail":"state file has no last-good record"}'
    exit 0
fi

# --- 7. last-good tag must still exist (image inspect), else the digest ---
tag="$last_good"
if ! docker image inspect "$tag" >/dev/null 2>&1; then
    if [ -n "$digest" ] && [ "$digest" != "unknown" ] \
        && docker image inspect "$digest" >/dev/null 2>&1; then
        tag="$digest"
        log "digest_fallback" "{\"tag\":\"$tag\"}"
    else
        # task 05 (RV-11): NO :latest fallback - an incident, no action
        log "no_last_good_image" "{\"tag\":\"$tag\",\"detail\":\"last-good tag AND digest missing; no action\"}"
        mkdir -p "$(dirname "$INCIDENTS")"
        printf '{"ts":"%s","event":"no_last_good_image","health_status":"%s","failures":%s,"action":"none","tag":"%s","digest":"%s"}\n' \
            "$(date -u +%Y-%m-%dT%H:%M:%S%z)" "$health" "$count" "$tag" "$digest" >> "$INCIDENTS"
        exit 0
    fi
fi

# --- 8. host-owned override pinning the last-good image ---
mkdir -p "$(dirname "$OVERRIDE")"
printf 'services:\n  %s:\n    image: %s\n' "$SERVICE" "$tag" > "$OVERRIDE"
chmod 0640 "$OVERRIDE"

# --- 9. recreate (compose -p <pinned project> with the override; --no-deps) ---
if docker compose -p "$PROJECT_NAME" \
        --project-directory "$COMPOSE_DIR" \
        -f "$COMPOSE_DIR/$COMPOSE_FILE" \
        -f "$OVERRIDE" \
        up -d --no-deps --force-recreate "$SERVICE"; then
    : > "$FAIL_FILE"
    log "recreate" "{\"tag\":\"$tag\",\"digest\":\"$digest\",\"failures\":$count}"
else
    log "recreate_failed" '{"rc":"nonzero"}'
fi

# --- 10. incident record (host-side JSONL, SS8.7) ---
mkdir -p "$(dirname "$INCIDENTS")"
printf '{"ts":"%s","event":"recreate","health_status":"%s","failures":%s,"action":"recreate-last-good","tag":"%s","digest":"%s"}\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%S%z)" "$health" "$count" "$tag" "$digest" \
    >> "$INCIDENTS"
exit 0
