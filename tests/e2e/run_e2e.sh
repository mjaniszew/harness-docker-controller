#!/usr/bin/env bash
# Real end-to-end test of dockerctl against the local Docker engine.
#
# Everything is throwaway: containers/networks prefixed dctl-e2e-* plus the
# test network bob-harness-network, a temp dir under /tmp, an image tag
# dctl-e2e-alpine:1, and any official image this script had to pull. The EXIT
# trap removes all of it and writes docs/review/e2e/99-cleanup.log.
#
# No image is BUILT: the docker CLI + compose plugin are copied out of the
# official docker:cli image (static Go binaries) into the temp dir and
# bind-mounted into a stock python:3.13-slim daemon container.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
LOG_DIR="${REPO}/docs/review/e2e"
PORT="${E2E_PORT:-18443}"
NET="bob-harness-network"
OTHER_NET="dctl-e2e-other"
DAEMON="dctl-e2e-daemon"
HARNESS="dctl-e2e-harness"
TARGET="dctl-e2e-target"
OUTSIDER="dctl-e2e-outsider"
CLI_SRC="dctl-e2e-cli-src"
PROJECT="dctl-e2e-harness"
RUN_TAG="dctl-e2e-alpine:1"
PY_IMG="python:3.13-slim"
CLI_IMG="docker:cli"
ALPINE_IMG="alpine:latest"
PULLED=""          # space-separated images pulled by THIS run (removed at exit)
TAGGED=""          # tags created by THIS run
TMP=""
EVENTS_PID=""

mkdir -p "${LOG_DIR}"
rm -f "${LOG_DIR}"/*.log

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "${LOG_DIR}/00-setup.log" >&2; }

cleanup() {
  local rc=$?
  set +e
  log "cleanup (script rc=${rc})"
  [ -n "${EVENTS_PID}" ] && kill "${EVENTS_PID}" >/dev/null 2>&1
  if docker ps -a --format '{{.Names}}' | grep -qx "${DAEMON}"; then
    docker logs "${DAEMON}" > "${LOG_DIR}/98-daemon-stdout.log" 2>&1
  fi
  if [ -n "${TMP}" ] && [ -f "${TMP}/state/audit/audit.jsonl" ]; then
    cp "${TMP}/state/audit/audit.jsonl" "${LOG_DIR}/98-daemon-audit.jsonl.log"
  fi
  if [ -n "${TMP}" ] && [ -f "${TMP}/${PROJECT}/compose.yaml" ]; then
    docker compose --project-directory "${TMP}/${PROJECT}" -f "${TMP}/${PROJECT}/compose.yaml" \
      down --timeout 1 >/dev/null 2>&1
  fi
  docker rm -f "${DAEMON}" "${HARNESS}" "${TARGET}" "${OUTSIDER}" "${CLI_SRC}" >/dev/null 2>&1
  # /v1/run leftovers: anything still attached to the throwaway networks
  for n in "${NET}" "${OTHER_NET}"; do
    ids="$(docker ps -aq --filter "network=${n}" 2>/dev/null)"
    [ -n "${ids}" ] && docker rm -f ${ids} >/dev/null 2>&1
  done
  docker network rm "${NET}" "${OTHER_NET}" >/dev/null 2>&1
  for t in ${TAGGED}; do docker rmi "${t}" >/dev/null 2>&1; done
  for i in ${PULLED}; do docker rmi "${i}" >/dev/null 2>&1; done
  [ -n "${TMP}" ] && rm -rf "${TMP}"
  {
    echo "# cleanup verification at $(date -u +%Y-%m-%dT%H:%M:%SZ) (script rc=${rc})"
    echo "# images pulled by this run (removed): ${PULLED:-<none>}"
    echo "# tags created by this run (removed): ${TAGGED:-<none>}"
    echo
    echo "\$ docker ps -a --filter name=dctl-e2e --filter name=dockerctl-run-"
    docker ps -a --filter name=dctl-e2e --filter name=dockerctl-run- 2>&1
    echo
    echo "\$ docker network ls --filter name=bob-harness-network --filter name=dctl-e2e"
    docker network ls --filter name=bob-harness-network --filter name=dctl-e2e 2>&1
    echo
    echo "\$ docker images --filter reference='dctl-e2e*' --filter reference='docker:cli'"
    docker images --filter "reference=dctl-e2e*" --filter "reference=docker:cli" 2>&1
    echo
    echo "\$ docker volume ls --filter name=dctl-e2e"
    docker volume ls --filter name=dctl-e2e 2>&1
    echo
    echo "\$ ls -d ${TMP:-<no tmp>}"
    ls -d "${TMP}" 2>&1
  } > "${LOG_DIR}/99-cleanup.log"
  cat "${LOG_DIR}/99-cleanup.log" >&2
  exit "${rc}"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ------------------------------------------------------------------ preflight
log "repo=${REPO}"
log "docker server $(docker version --format '{{.Server.Version}}') / $(docker info --format '{{.OperatingSystem}}')"
for n in "${DAEMON}" "${HARNESS}" "${TARGET}" "${OUTSIDER}"; do
  if docker ps -a --format '{{.Names}}' | grep -qx "${n}"; then
    log "FATAL: container ${n} already exists; refusing to touch it"; exit 1
  fi
done
for n in "${NET}" "${OTHER_NET}"; do
  if docker network inspect "${n}" >/dev/null 2>&1; then
    log "FATAL: network ${n} already exists; refusing to touch it"; exit 1
  fi
done

for img in "${PY_IMG}" "${CLI_IMG}" "${ALPINE_IMG}"; do
  if ! docker image inspect "${img}" >/dev/null 2>&1; then
    log "pulling ${img} (will be removed at exit)"
    docker pull -q "${img}" >/dev/null
    PULLED="${PULLED} ${img}"
  fi
done
if docker image inspect "${RUN_TAG}" >/dev/null 2>&1; then
  log "FATAL: ${RUN_TAG} already exists"; exit 1
fi
docker tag "${ALPINE_IMG}" "${RUN_TAG}"
TAGGED="${RUN_TAG}"
# task 02: two entrypoint variants for 06c/06d, made with `docker commit
# --change` from a never-started alpine container (no build cache left).
# The /v1/run argv ("echo x") still passes [argv_rules]; the entrypoint
# ignores it.
EXIT3_TAG="dctl-e2e-alpine:exit3"
SLEEPER_TAG="dctl-e2e-alpine:sleeper"
mk_variant() { # mk_variant <tag> <entrypoint-json>
  local tmpc
  tmpc="$(docker create "${ALPINE_IMG}" true)"
  docker commit --change "ENTRYPOINT $2" "${tmpc}" "$1" >/dev/null
  docker rm -f "${tmpc}" >/dev/null
  TAGGED="${TAGGED} $1"
}
mk_variant "${EXIT3_TAG}" '["sh","-c","echo err-marker >&2; exit 3"]'
mk_variant "${SLEEPER_TAG}" '["sh","-c","echo alive; sleep 30"]'

TMP="$(mktemp -d /tmp/dctl-e2e.XXXXXX)"
TMP="$(cd "${TMP}" && pwd -P)"
log "tmp=${TMP}"
mkdir -p "${TMP}/bin" "${TMP}/certs" "${TMP}/secrets" "${TMP}/state/tokens" \
  "${TMP}/harness/client" "${TMP}/shared" "${TMP}/${PROJECT}"
chmod 0777 "${TMP}/shared"

# docker CLI + compose plugin (static binaries) from the official image
docker create --name "${CLI_SRC}" "${CLI_IMG}" >/dev/null
docker cp "${CLI_SRC}:/usr/local/bin/docker" "${TMP}/bin/docker" >/dev/null
docker cp "${CLI_SRC}:/usr/local/libexec/docker/cli-plugins/docker-compose" \
  "${TMP}/bin/docker-compose" >/dev/null
docker rm -f "${CLI_SRC}" >/dev/null

# ------------------------------------------------------------------ networks
docker network create "${NET}" >/dev/null
docker network create "${OTHER_NET}" >/dev/null
GW="$(docker network inspect -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}' "${NET}")"
OTHER_GW="$(docker network inspect -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}' "${OTHER_NET}")"
log "${NET} gateway=${GW}; ${OTHER_NET} gateway=${OTHER_GW}"
BASE_URL="https://${GW}:${PORT}"

# ------------------------------------------------------------------ certs + token
(
  cd "${TMP}/certs"
  openssl req -x509 -newkey rsa:2048 -keyout ca.key -out ca.crt -days 1 -nodes \
    -subj "/CN=dctl-e2e-ca" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
  openssl req -newkey rsa:2048 -keyout server.key -out server.csr -nodes \
    -subj "/CN=${GW}" 2>/dev/null
  printf '%s\n' "subjectAltName=IP:${GW}" "keyUsage=critical,digitalSignature,keyEncipherment" \
    "extendedKeyUsage=serverAuth" > ext.cnf
  openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -out server.crt -days 1 -extfile ext.cnf 2>/dev/null
  openssl verify -x509_strict -CAfile ca.crt server.crt
) >> "${LOG_DIR}/00-setup.log" 2>&1
openssl rand -hex 32 > "${TMP}/secrets/token"
cp "${TMP}/certs/ca.crt" "${TMP}/secrets/ca.crt"
chmod 0644 "${TMP}/secrets/token" "${TMP}/secrets/ca.crt" "${TMP}/certs/server.key"
TOKEN="$(cat "${TMP}/secrets/token")"
log "agent token generated (prefix ${TOKEN:0:6}..., redacted)"

# ------------------------------------------------------------------ daemon config
cat > "${TMP}/state/dockerctl.ini" <<EOF
[server]
listen_port = ${PORT}
allow_loopback = false
state_dir = ${TMP}/state
cert_file = ${TMP}/certs/server.crt
key_file = ${TMP}/certs/server.key

[networks]
accept_from = ${NET}
operable = ${NET}
cache_refresh_s = 2
refresh_on_miss = true

[auth]
keys = ${TOKEN}
boot_fail_closed = true

[limits]
exec_start_per_min = 30
concurrent_execs = 4
compose_ops_per_min = 10
control_ops_per_min = 120
follow_timeout_s = 3
run_default_ttl_s = 60
run_ttl_cap_s = 120

[containers]
target = ^dctl-e2e-(target|outsider)$

[compose]
pinned_project_dir = ${TMP}/${PROJECT}
compose_files = compose.yaml
; task 07: the harness bind-mounts its client/secrets/shared dirs from TMP
bind_allow = ${TMP}

[images]
; task 07: compose service images are checked too (harness = python:3.13-slim)
allow = dctl-e2e-alpine
        python

[argv_rules]
exact = echo hi
prefix = uname
        echo
        cat
        ls
EOF
sed "s/${TOKEN}/${TOKEN:0:6}...(redacted)/" "${TMP}/state/dockerctl.ini" > "${LOG_DIR}/00-config.ini.log"

# ------------------------------------------------------------------ harness compose project
cp "${REPO}/client/dockerctl" "${REPO}/client/dockerctl_client.py" "${TMP}/harness/client/"
cp "${REPO}/tests/e2e/scenarios.py" "${TMP}/harness/scenarios.py"
cat > "${TMP}/${PROJECT}/compose.yaml" <<EOF
name: ${PROJECT}
services:
  harness:
    image: ${PY_IMG}
    container_name: ${HARNESS}
    init: true
    command: ["python", "-c", "import time; time.sleep(10**9)"]
    environment:
      E2E_BASE_URL: "${BASE_URL}"
      E2E_SHARED: "/e2e-shared"
      E2E_TARGET: "${TARGET}"
      E2E_OUTSIDER: "${OUTSIDER}"
      E2E_RUN_IMAGE: "${RUN_TAG}"
      PYTHONDONTWRITEBYTECODE: "1"
    volumes:
      - ${TMP}/harness/client:/opt/client:ro
      - ${TMP}/harness/scenarios.py:/opt/e2e/scenarios.py:ro
      - ${TMP}/secrets:/run/secrets/dockerctl:ro
      - ${TMP}/shared:/e2e-shared
    networks:
      - ${NET}
networks:
  ${NET}:
    external: true
EOF
cp "${TMP}/${PROJECT}/compose.yaml" "${LOG_DIR}/00-compose.yaml.log"

# ------------------------------------------------------------------ containers
docker run -d --name "${TARGET}" --network "${NET}" --init "${ALPINE_IMG}" \
  sh -c 'i=0; while :; do echo "tick $i"; i=$((i+1)); sleep 1; done' >/dev/null
docker run -d --name "${OUTSIDER}" --network "${OTHER_NET}" --init \
  -e E2E_BASE_URL="${BASE_URL}" -e E2E_TARGET="${TARGET}" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "${TMP}/harness/scenarios.py:/opt/e2e/scenarios.py:ro" \
  -v "${TMP}/secrets:/run/secrets/dockerctl:ro" \
  "${PY_IMG}" python -c "import time; time.sleep(10**9)" >/dev/null
docker compose --project-directory "${TMP}/${PROJECT}" -f "${TMP}/${PROJECT}/compose.yaml" \
  up -d >> "${LOG_DIR}/00-setup.log" 2>&1

docker run -d --name "${DAEMON}" --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "${REPO}:/repo:ro" \
  -v "${TMP}:${TMP}" \
  -v "${TMP}/bin/docker:/usr/local/bin/docker:ro" \
  -v "${TMP}/bin/docker-compose:/usr/local/libexec/docker/cli-plugins/docker-compose:ro" \
  -e PYTHONDONTWRITEBYTECODE=1 -w /repo \
  "${PY_IMG}" python -m dockerctl.dockerctl --config "${TMP}/state/dockerctl.ini" >/dev/null

{
  echo "\$ docker ps --filter name=dctl-e2e"
  docker ps --filter name=dctl-e2e --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Networks}}'
  for c in "${HARNESS}" "${TARGET}" "${OUTSIDER}"; do
    printf '%s ip: ' "${c}"
    docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}} {{end}}' "${c}"
  done
} >> "${LOG_DIR}/00-setup.log" 2>&1

# wait for the daemon to bind (or die)
DAEMON_UP=0
for _ in $(seq 1 40); do
  if [ "$(docker inspect -f '{{.State.Running}}' "${DAEMON}")" != "true" ]; then break; fi
  if docker logs "${DAEMON}" 2>&1 | grep -q '"daemon_started"'; then DAEMON_UP=1; break; fi
  sleep 0.5
done
docker logs "${DAEMON}" >> "${LOG_DIR}/00-setup.log" 2>&1
if [ "${DAEMON_UP}" != "1" ]; then
  log "FINDING: daemon did not start (state=$(docker inspect -f '{{.State.Status}} exit={{.State.ExitCode}}' "${DAEMON}"))"
  exit 1
fi
log "daemon started; listeners per log above; base url ${BASE_URL}"

hx() { docker exec "${HARNESS}" python /opt/e2e/scenarios.py "$@"; }
sc() { # sc <log-name> <scenario>  (scenario failures are RESULTS, not script errors)
  local f="${LOG_DIR}/$1.log"
  { echo "# scenario $2 run from container ${HARNESS} at $(date -u +%Y-%m-%dT%H:%M:%SZ)"; } >> "${f}"
  hx "$2" >> "${f}" 2>&1 || echo "(scenario driver rc=$?)" >> "${f}"
}

if ! hx ready >> "${LOG_DIR}/00-setup.log" 2>&1; then
  log "FINDING: harness could not reach ${BASE_URL}/health"
fi

sc 01-health-version 01
sc 02-bad-token 02
sc 03-client-jobs 03
sc 04-exec 04
sc 05-logs 05

# ---- 06 /v1/run ephemeral (+ host evidence)
F06="${LOG_DIR}/06-run-ephemeral.log"
# record the engine-side lifecycle of every dockerctl-owned container
docker events --filter type=container --filter label=dockerctl.owner=dockerctl \
  --format '{{.TimeNano}} {{.Action}} name={{.Actor.Attributes.name}} job={{index .Actor.Attributes "dockerctl.job_id"}}' \
  > "${TMP}/run-events.txt" 2>&1 &
EVENTS_PID=$!
sleep 1
sc 06-run-ephemeral 06a
sleep 3
RUN_JOB="$(cat "${TMP}/shared/run_job_id" 2>/dev/null || true)"
RUN_CID="$(cat "${TMP}/shared/run_container_id" 2>/dev/null || true)"
{
  echo
  echo "# HOST EVIDENCE ~5s after POST /v1/run (ttl_s=12), job=${RUN_JOB} cid=${RUN_CID:0:12}"
  echo "\$ docker ps -a --filter label=dockerctl.job_id=${RUN_JOB}"
  docker ps -a --filter "label=dockerctl.job_id=${RUN_JOB}" --format 'table {{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Command}}\t{{.Status}}'
  if [ -n "${RUN_CID}" ]; then
    echo "\$ docker inspect -f 'status={{.State.Status}} started_at={{.State.StartedAt}} exit={{.State.ExitCode}}' ${RUN_CID:0:12}"
    docker inspect -f 'status={{.State.Status}} started_at={{.State.StartedAt}} exit={{.State.ExitCode}}' "${RUN_CID}" 2>&1 || true
    echo "\$ docker logs ${RUN_CID:0:12}"
    docker logs "${RUN_CID}" 2>&1 || true
    echo "(end of docker logs)"
  fi
} >> "${F06}" 2>&1
sleep 12
sc 06-run-ephemeral 06b
sc 06-run-ephemeral 06c
sc 06-run-ephemeral 06d
SLEEPER_NAME="$(cat "${TMP}/shared/sleeper_container" 2>/dev/null || true)"
sleep 2
{
  echo
  echo "# HOST EVIDENCE after TTL"
  echo "\$ docker ps -a --filter label=dockerctl.job_id=${RUN_JOB}"
  docker ps -a --filter "label=dockerctl.job_id=${RUN_JOB}" --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'
  echo "\$ docker ps -a --filter name=dockerctl-run-"
  docker ps -a --filter name=dockerctl-run- --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'
  if [ -n "${SLEEPER_NAME}" ]; then
    if docker ps -a --format '{{.Names}}' | grep -qx "${SLEEPER_NAME}"; then
      echo "HOST RESULT 06d: FAIL -- cancelled run container ${SLEEPER_NAME} still exists"
    else
      echo "HOST RESULT 06d: PASS -- cancelled run container ${SLEEPER_NAME} was removed"
    fi
  fi
} >> "${F06}" 2>&1
kill "${EVENTS_PID}" >/dev/null 2>&1 || true
wait "${EVENTS_PID}" 2>/dev/null || true
EVENTS_PID=""
{
  echo
  echo "# HOST EVIDENCE: docker events (type=container, label dockerctl.owner=dockerctl) during scenario 06"
  echo "# format: <time-ns> <action> name=<name> job=<dockerctl.job_id>"
  cat "${TMP}/run-events.txt"
  ACTIONS="$(grep " job=${RUN_JOB}" "${TMP}/run-events.txt" | awk '{print $2}' | tr '\n' ' ' || true)"
  echo
  if [ -z "${RUN_JOB}" ]; then
    echo "HOST RESULT 06: FAIL -- /v1/run did not return a job id"
  elif grep " job=${RUN_JOB}" "${TMP}/run-events.txt" | awk '{print $2}' | grep -qx start; then
    echo "HOST RESULT 06: PASS -- container was started (events: ${ACTIONS})"
  else
    echo "HOST RESULT 06: BUG-CONFIRMED -- container created but NEVER started (events: ${ACTIONS}); API still reported state=exited exit_code=0 and no output"
  fi
} >> "${F06}" 2>&1

# ---- 07 compose self-restart
F07="${LOG_DIR}/07-compose-self-restart.log"
BEFORE="$(docker inspect -f '{{.State.StartedAt}}' "${HARNESS}")"
BEFORE_ID="$(docker inspect -f '{{.Id}}' "${HARNESS}")"
echo "# HOST: harness StartedAt BEFORE = ${BEFORE} id=${BEFORE_ID:0:12}" >> "${F07}"
sc 07-compose-self-restart 07a
AFTER="${BEFORE}"
for _ in $(seq 1 60); do
  AFTER="$(docker inspect -f '{{.State.StartedAt}}' "${HARNESS}" 2>/dev/null || echo gone)"
  RUNNING="$(docker inspect -f '{{.State.Running}}' "${HARNESS}" 2>/dev/null || echo false)"
  if [ "${AFTER}" != "${BEFORE}" ] && [ "${RUNNING}" = "true" ]; then break; fi
  sleep 1
done
AFTER_ID="$(docker inspect -f '{{.Id}}' "${HARNESS}" 2>/dev/null || echo gone)"
{
  echo "# HOST: harness StartedAt AFTER  = ${AFTER} id=${AFTER_ID:0:12} running=${RUNNING}"
  if [ "${AFTER}" != "${BEFORE}" ] && [ "${RUNNING}" = "true" ]; then
    echo "HOST RESULT 07: PASS -- StartedAt changed ${BEFORE} -> ${AFTER} (same container id: $([ "${AFTER_ID}" = "${BEFORE_ID}" ] && echo yes || echo no))"
  else
    echo "HOST RESULT 07: FAIL -- StartedAt unchanged (${AFTER})"
  fi
} >> "${F07}"
sleep 2
sc 07-compose-self-restart 07b

sc 08-confirm-gate 08
sc 08-confirm-gate 08b
sc 09-scope-denied 09

# ---- 10 out-of-network source
F10="${LOG_DIR}/10-source-network-denied.log"
echo "# scenario 10 run from container ${OUTSIDER} (network ${OTHER_NET}, ip $(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "${OUTSIDER}"))" >> "${F10}"
docker exec "${OUTSIDER}" python /opt/e2e/scenarios.py 10 >> "${F10}" 2>&1 || echo "(scenario driver rc=$?)" >> "${F10}"

# ---- 11 compose model validation (task 07): the host makes the pinned
#      compose file hostile, the harness tries `up`; then restore + clean up
F11="${LOG_DIR}/11-compose-model.log"
CFILE="${TMP}/${PROJECT}/compose.yaml"
cp "${CFILE}" "${CFILE}.orig"
awk '{print} /^  harness:$/{print "    privileged: true"}' "${CFILE}.orig" > "${CFILE}"
{ echo "# HOST: pinned compose.yaml now contains:"; grep -n "privileged" "${CFILE}"; } >> "${F11}"
sc 11-compose-model 11a
cp "${CFILE}.orig" "${CFILE}" && rm -f "${CFILE}.orig"
echo "# HOST: compose.yaml restored" >> "${F11}"
sc 11-compose-model 11b

# ---- 08c LAST: HOST-side approval (dockerctl-confirm inside the daemon container,
#      task 01: the only approval path), then the agent redeems + runs compose down
F08="${LOG_DIR}/08-confirm-gate.log"
INTENT="$(cat "${TMP}/shared/confirm_intent" 2>/dev/null || true)"
if [ -n "${INTENT}" ]; then
  {
    echo
    echo "# HOST: operator reviews + approves via dockerctl-confirm (no network call)"
    echo "\$ docker exec ${DAEMON} python3 /repo/confirm_helper.py list --state-dir ${TMP}/state"
    docker exec "${DAEMON}" python3 /repo/confirm_helper.py list --state-dir "${TMP}/state" 2>&1 || true
    echo "\$ docker exec ${DAEMON} python3 /repo/confirm_helper.py approve ${INTENT} --state-dir ${TMP}/state"
    set +e
    docker exec "${DAEMON}" python3 /repo/confirm_helper.py approve "${INTENT}" --state-dir "${TMP}/state" 2>&1
    echo "# exit=$?"
    set -e
  } >> "${F08}"
  sc 08-confirm-gate 08c
  GONE=no
  for _ in $(seq 1 30); do
    if ! docker ps -a --format '{{.Names}}' | grep -qx "${HARNESS}"; then GONE=yes; break; fi
    sleep 1
  done
  {
    echo
    echo "# HOST EVIDENCE after host-approved compose down: harness container removed = ${GONE}"
    echo "\$ docker ps -a --filter name=${HARNESS}"
    docker ps -a --filter "name=${HARNESS}" --format 'table {{.Names}}\t{{.Status}}'
  } >> "${F08}"
else
  echo "# 08c skipped: no intent id recorded by scenario 08" >> "${F08}"
fi

log "scenarios complete"
grep -h "^RESULT\|^HOST RESULT\|^OBSERVATION" "${LOG_DIR}"/[01]*.log | tee "${LOG_DIR}/90-summary.log" >&2 || true
