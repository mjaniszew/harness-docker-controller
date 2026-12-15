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
# task 09: E2E_DAEMON=image runs the packaged daemon image instead of the
# stock python image + repo bind mount (default: source)
E2E_DAEMON="${E2E_DAEMON:-source}"
DAEMON_IMAGE="dctl-e2e-dockerctl:t09"
if [ "${E2E_DAEMON}" = "image" ]; then CONFIRM_CMD="dockerctl-confirm"; else CONFIRM_CMD="python3 /repo/confirm_helper.py"; fi
PROJECT="dctl-e2e-harness"
RUN_TAG="dctl-e2e-alpine:1"
PY_IMG="python:3.13-slim"
CLI_IMG="docker:cli"
ALPINE_IMG="alpine:latest"
# task 03: local harness images (docker commit, no build cache)
HV1="dctl-e2e-harness:v1"
HV2="dctl-e2e-harness:v2"
HBAD="dctl-e2e-harness:bad"
HLAST="dctl-e2e-harness:last-good"   # created by the daemon's SelfUpdateDriver
BAD_SRC="dctl-e2e-badsrc"
SBX="dockerctl-sbx-e2e"
# task 04: confirm-gated removal target of 03b (matches [containers], on ${NET})
VICTIM="dctl-e2e-victim"
# task 04: sandboxes created (and deleted) by 03 / 03b
SBX_T04="dockerctl-sbx-py03 dockerctl-sbx-cli03 dockerctl-sbx-pai03b"
PULLED=""          # space-separated images pulled by THIS run (removed at exit)
TAGGED=""          # tags created by THIS run
TMP=""
EVENTS_PID=""
VEV_PID=""

mkdir -p "${LOG_DIR}"
# keep the separate systemd install proof (tests/e2e/install_systemd.sh)
find "${LOG_DIR}" -maxdepth 1 -name '*.log' ! -name '20-install-systemd.log' -delete

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "${LOG_DIR}/00-setup.log" >&2; }

cleanup() {
  local rc=$?
  set +e
  log "cleanup (script rc=${rc})"
  [ -n "${EVENTS_PID}" ] && kill "${EVENTS_PID}" >/dev/null 2>&1
  [ -n "${VEV_PID}" ] && kill "${VEV_PID}" >/dev/null 2>&1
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
  docker rm -f "${DAEMON}" "${HARNESS}" "${TARGET}" "${OUTSIDER}" "${CLI_SRC}" "${BAD_SRC}" "${SBX}" \
    "${VICTIM}" ${SBX_T04} >/dev/null 2>&1
  # /v1/run leftovers: anything still attached to the throwaway networks
  for n in "${NET}" "${OTHER_NET}"; do
    ids="$(docker ps -aq --filter "network=${n}" 2>/dev/null)"
    [ -n "${ids}" ] && docker rm -f ${ids} >/dev/null 2>&1
  done
  for f in reconcile_container idem_run_container; do
    if [ -n "${TMP}" ] && [ -f "${TMP}/shared/${f}" ]; then
      docker rm -f "$(cat "${TMP}/shared/${f}")" >/dev/null 2>&1
    fi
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
    echo "\$ docker ps -a --filter name=dctl-e2e --filter name=dockerctl-run- --filter name=dockerctl-sbx-"
    docker ps -a --filter name=dctl-e2e --filter name=dockerctl-run- --filter name=dockerctl-sbx- 2>&1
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
for n in "${DAEMON}" "${HARNESS}" "${TARGET}" "${OUTSIDER}" "${BAD_SRC}" "${SBX}" "${VICTIM}" ${SBX_T04}; do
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

# task 03: harness images for self-update (15) and the rollback drill (16).
# v1/v2: same filesystem as python:3.13-slim, distinct image ids (LABEL);
# bad: contains /BAD, so the compose healthcheck reports unhealthy.
for t in "${HV1}" "${HV2}" "${HBAD}" "${HLAST}"; do
  if docker image inspect "${t}" >/dev/null 2>&1; then
    log "FATAL: ${t} already exists"; exit 1
  fi
done
TAGGED="${TAGGED} ${HV1} ${HV2} ${HBAD} ${HLAST}"
tmpc="$(docker create "${PY_IMG}" true)"
docker commit --change 'LABEL dctl.e2e.variant=v1' "${tmpc}" "${HV1}" >/dev/null
docker commit --change 'LABEL dctl.e2e.variant=v2' "${tmpc}" "${HV2}" >/dev/null
docker rm -f "${tmpc}" >/dev/null
docker run --name "${BAD_SRC}" "${PY_IMG}" touch /BAD >/dev/null
docker commit --change 'LABEL dctl.e2e.variant=bad' "${BAD_SRC}" "${HBAD}" >/dev/null
docker rm -f "${BAD_SRC}" >/dev/null
V1_ID="$(docker image inspect -f '{{.Id}}' "${HV1}")"
V2_ID="$(docker image inspect -f '{{.Id}}' "${HV2}")"
BAD_ID="$(docker image inspect -f '{{.Id}}' "${HBAD}")"
log "harness images: v1=${V1_ID:7:12} v2=${V2_ID:7:12} bad=${BAD_ID:7:12}"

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
; task 06: >= 6 s so a tail=2 follow sees lines keep arriving after the window is full
follow_timeout_s = 6
run_default_ttl_s = 60
run_ttl_cap_s = 120

[containers]
; task 04: dctl-e2e-victim is the confirm-gated remove_container target of 03b
target = ^dctl-e2e-(target|outsider|victim)$
harness = ^dctl-e2e-harness$

[compose]
pinned_project_dir = ${TMP}/${PROJECT}
compose_files = compose.yaml
; task 07: the harness bind-mounts its client/secrets/shared dirs from TMP
bind_allow = ${TMP}
; task 03: /v1/self/update recreates this compose service (key, not container_name)
agent_service = harness
health_timeout_s = 60

[images]
; task 07: compose service images are checked too (harness = python:3.13-slim)
allow = dctl-e2e-alpine
        dctl-e2e-harness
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
cp "${REPO}/client/dockerctl" "${REPO}/client/dockerctl_client.py" \
  "${REPO}/client/pydantic_ai_dockerctl.py" "${TMP}/harness/client/"
cp "${REPO}/tests/e2e/scenarios.py" "${TMP}/harness/scenarios.py"
cat > "${TMP}/${PROJECT}/compose.yaml" <<EOF
name: ${PROJECT}
services:
  harness:
    image: ${HV1}
    container_name: ${HARNESS}
    init: true
    command: ["python", "-c", "import time; time.sleep(10**9)"]
    environment:
      E2E_BASE_URL: "${BASE_URL}"
      E2E_SHARED: "/e2e-shared"
      E2E_TARGET: "${TARGET}"
      E2E_OUTSIDER: "${OUTSIDER}"
      E2E_RUN_IMAGE: "${RUN_TAG}"
      E2E_VICTIM: "${VICTIM}"
      PYTHONDONTWRITEBYTECODE: "1"
    volumes:
      - ${TMP}/harness/client:/opt/client:ro
      - ${TMP}/harness/scenarios.py:/opt/e2e/scenarios.py:ro
      - ${TMP}/secrets:/run/secrets/dockerctl:ro
      - ${TMP}/shared:/e2e-shared
    healthcheck:
      test: ["CMD", "python", "-c", "import os,sys; sys.exit(1 if os.path.exists('/BAD') else 0)"]
      interval: 2s
      timeout: 2s
      retries: 1
      start_period: 2s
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
docker run -d --name "${VICTIM}" --network "${NET}" --init "${ALPINE_IMG}" sleep 100000 >/dev/null
docker run -d --name "${OUTSIDER}" --network "${OTHER_NET}" --init \
  -e E2E_BASE_URL="${BASE_URL}" -e E2E_TARGET="${TARGET}" -e PYTHONDONTWRITEBYTECODE=1 \
  -v "${TMP}/harness/scenarios.py:/opt/e2e/scenarios.py:ro" \
  -v "${TMP}/secrets:/run/secrets/dockerctl:ro" \
  "${PY_IMG}" python -c "import time; time.sleep(10**9)" >/dev/null
docker compose --project-directory "${TMP}/${PROJECT}" -f "${TMP}/${PROJECT}/compose.yaml" \
  up -d >> "${LOG_DIR}/00-setup.log" 2>&1

if [ "${E2E_DAEMON}" = "image" ]; then
  # task 09: the PACKAGED image (packaging/container/Dockerfile), not the repo bind mount
  log "E2E_DAEMON=image: building ${DAEMON_IMAGE}"
  docker build -q -f "${REPO}/packaging/container/Dockerfile" -t "${DAEMON_IMAGE}" "${REPO}" \
    >> "${LOG_DIR}/00-setup.log" 2>&1
  TAGGED="${TAGGED} ${DAEMON_IMAGE}"
  docker run -d --name "${DAEMON}" --network host \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "${TMP}:${TMP}" \
    "${DAEMON_IMAGE}" --config "${TMP}/state/dockerctl.ini" >/dev/null
else
docker run -d --name "${DAEMON}" --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "${REPO}:/repo:ro" \
  -v "${TMP}:${TMP}" \
  -v "${TMP}/bin/docker:/usr/local/bin/docker:ro" \
  -v "${TMP}/bin/docker-compose:/usr/local/libexec/docker/cli-plugins/docker-compose:ro" \
  -e PYTHONDONTWRITEBYTECODE=1 -w /repo \
  "${PY_IMG}" python -m dockerctl.dockerctl --config "${TMP}/state/dockerctl.ini" >/dev/null
fi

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
{
  echo
  echo "# HOST EVIDENCE after 03: sandboxes py03/cli03 and the replayed run container must be gone"
  echo "\$ docker ps -a --filter name=dockerctl-sbx- --filter name=dockerctl-run-"
  docker ps -a --filter name=dockerctl-sbx- --filter name=dockerctl-run- --format 'table {{.Names}}\t{{.Status}}'
  IDEM_RUN_JOB="$(cat "${TMP}/shared/idem_run_job" 2>/dev/null || true)"
  N_IDEM="$(docker ps -a --filter "label=dockerctl.job_id=${IDEM_RUN_JOB:-none}" -q | wc -l | tr -d ' ')"
  LEFT03=""
  for n in dockerctl-sbx-py03 dockerctl-sbx-cli03; do
    if docker ps -a --format '{{.Names}}' | grep -qx "${n}"; then LEFT03="${LEFT03} ${n}"; fi
  done
  if [ -n "${IDEM_RUN_JOB}" ] && [ "${N_IDEM}" = "0" ] && [ -z "${LEFT03}" ]; then
    echo "HOST RESULT 03: PASS -- py03/cli03 sandboxes deleted; replayed run job ${IDEM_RUN_JOB} has no container left (cancelled)"
  else
    echo "HOST RESULT 03: FAIL -- left sandboxes='${LEFT03}' idem run job='${IDEM_RUN_JOB}' containers=${N_IDEM}"
  fi
} >> "${LOG_DIR}/03-client-jobs.log" 2>&1

# ---- 03b pydantic-ai adapter (task 04): pip install INSIDE the throwaway
#      harness container only; phase 1 defers remove_container(victim), the
#      HOST approves with dockerctl-confirm, phase 2 resumes in the same process
F03B="${LOG_DIR}/03b-pydantic-ai.log"
# container state, or "absent" (docker inspect prints an empty line before failing)
cstate() { local st; st="$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null | tr -d '\n' || true)"; echo "${st:-absent}"; }
{
  echo "# HOST: pip install pydantic-ai-slim==2.81.0 inside ${HARNESS} (throwaway container; nothing on the host)"
  PIPRC=0
  docker exec "${HARNESS}" pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore \
    -q pydantic-ai-slim==2.81.0 2>&1 | tail -n 20 || PIPRC=$?
  echo "# pip exit=${PIPRC}"
  docker exec "${HARNESS}" pip show pydantic-ai-slim 2>&1 | head -n 2
} >> "${F03B}" 2>&1
rm -f "${TMP}/shared/pai_intent" "${TMP}/shared/pai_approved"
VICTIM_ID="$(docker inspect -f '{{.Id}}' "${VICTIM}")"
echo "# HOST: ${VICTIM} id=${VICTIM_ID:0:12} state=$(docker inspect -f '{{.State.Status}}' "${VICTIM}")" >> "${F03B}"
docker events --filter "container=${VICTIM_ID}" --filter event=destroy \
  --format '{{.TimeNano}} {{.Action}} name={{.Actor.Attributes.name}}' > "${TMP}/victim-events.txt" 2>&1 &
VEV_PID=$!
sleep 1
sc 03b-pydantic-ai 03b &
PAI_PID=$!
PAI_INTENT=""
for _ in $(seq 1 240); do
  PAI_INTENT="$(cat "${TMP}/shared/pai_intent" 2>/dev/null || true)"
  [ -n "${PAI_INTENT}" ] && break
  kill -0 "${PAI_PID}" 2>/dev/null || break
  sleep 0.5
done
if [ -n "${PAI_INTENT}" ] && [ "${PAI_INTENT}" != "NONE" ]; then
  V_PHASE1="$(cstate "${VICTIM}")"
  {
    echo
    echo "# HOST: phase 1 ended with intent ${PAI_INTENT}; ${VICTIM} state=${V_PHASE1} (must still exist)"
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} list --state-dir ${TMP}/state"
    docker exec "${DAEMON}" ${CONFIRM_CMD} list --state-dir "${TMP}/state" 2>&1 || true
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} approve ${PAI_INTENT} --state-dir ${TMP}/state"
    ARC=0
    docker exec "${DAEMON}" ${CONFIRM_CMD} approve "${PAI_INTENT}" --state-dir "${TMP}/state" 2>&1 || ARC=$?
    echo "# exit=${ARC}"
  } >> "${F03B}" 2>&1
  touch "${TMP}/shared/pai_approved"
else
  V_PHASE1="n/a"
  echo "# HOST: no intent recorded by phase 1 (intent='${PAI_INTENT}')" >> "${F03B}"
fi
wait "${PAI_PID}" || true
sleep 2
kill "${VEV_PID}" >/dev/null 2>&1 || true
wait "${VEV_PID}" 2>/dev/null || true
VEV_PID=""
{
  echo
  echo "# HOST EVIDENCE: docker events (destroy) for ${VICTIM} during 03b"
  cat "${TMP}/victim-events.txt"
  N_DESTROY="$(grep -c ' destroy ' "${TMP}/victim-events.txt" || true)"; N_DESTROY="${N_DESTROY:-0}"
  V_AFTER="$(cstate "${VICTIM}")"
  S_AFTER="$(cstate dockerctl-sbx-pai03b)"
  echo "\$ docker ps -a --filter name=${VICTIM} --filter name=dockerctl-sbx-pai03b"
  docker ps -a --filter "name=${VICTIM}" --filter name=dockerctl-sbx-pai03b --format 'table {{.Names}}\t{{.Status}}'
  if [ "${V_PHASE1}" = "running" ] && [ "${N_DESTROY}" = "1" ] && [ "${V_AFTER}" = "absent" ] \
     && [ "${S_AFTER}" = "absent" ]; then
    echo "HOST RESULT 03b: PASS -- ${VICTIM} still running after phase 1, destroyed exactly once (${N_DESTROY} destroy event) after the host-approved resume; sandbox dockerctl-sbx-pai03b gone"
  else
    echo "HOST RESULT 03b: FAIL -- victim after phase1=${V_PHASE1} destroy events=${N_DESTROY} victim now=${V_AFTER} sandbox now=${S_AFTER}"
  fi
} >> "${F03B}" 2>&1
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

# ---- 17 idle-socket stall (task 06): the OUTSIDER holds idle raw TCP
#      sockets (no TLS ClientHello) to the daemon; meanwhile the harness must
#      still get /health within 2 s (handshake runs per connection in a worker)
F17="${LOG_DIR}/17-idle-socket-stall.log"
docker exec "${OUTSIDER}" rm -f /tmp/idle.opened /tmp/idle.stop /tmp/idle.result
docker exec -d "${OUTSIDER}" python /opt/e2e/scenarios.py 17hold
IDLE_OPEN=""
for _ in $(seq 1 50); do
  IDLE_OPEN="$(docker exec "${OUTSIDER}" cat /tmp/idle.opened 2>/dev/null || true)"
  [ -n "${IDLE_OPEN}" ] && break
  sleep 0.2
done
echo "# HOST: outsider idle holder: ${IDLE_OPEN:-<did not open>}" >> "${F17}"
sc 17-idle-socket-stall 17
docker exec "${OUTSIDER}" touch /tmp/idle.stop
IDLE_RES=""
for _ in $(seq 1 50); do
  IDLE_RES="$(docker exec "${OUTSIDER}" cat /tmp/idle.result 2>/dev/null || true)"
  [ -n "${IDLE_RES}" ] && break
  sleep 0.2
done
{
  echo "# HOST: outsider idle holder stopped: ${IDLE_RES:-<no result>}"
  if [ -n "${IDLE_OPEN}" ] && echo "${IDLE_RES}" | grep -q " open"; then
    echo "HOST RESULT 17: PASS -- idle sockets were still held open by the daemon while the harness check ran (${IDLE_RES})"
  else
    echo "HOST RESULT 17: FAIL -- idle holder opened='${IDLE_OPEN}' result='${IDLE_RES}'"
  fi
} >> "${F17}"

# ---- 18 request body bounds (task 06)
F18="${LOG_DIR}/18-body-bounds.log"
AUDIT="${TMP}/state/audit/audit.jsonl"
cnt() { grep -c "$1" "${AUDIT}" 2>/dev/null || true; }
B413_0="$(cnt '"error_code":"body_too_large"')"; B413_0="${B413_0:-0}"
sc 18-body-bounds 18
OUT_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "${OUTSIDER}")"
SND_0="$(grep "\"peer_ip\":\"${OUT_IP}\"" "${AUDIT}" 2>/dev/null | grep -c 'source_network_denied' || true)"; SND_0="${SND_0:-0}"
echo "# scenario 18b run from container ${OUTSIDER} (network ${OTHER_NET}, ip ${OUT_IP})" >> "${F18}"
docker exec "${OUTSIDER}" python /opt/e2e/scenarios.py 18b >> "${F18}" 2>&1 || echo "(scenario driver rc=$?)" >> "${F18}"
B413_1="$(cnt '"error_code":"body_too_large"')"; B413_1="${B413_1:-0}"
SND_1="$(grep "\"peer_ip\":\"${OUT_IP}\"" "${AUDIT}" 2>/dev/null | grep -c 'source_network_denied' || true)"; SND_1="${SND_1:-0}"
{
  echo
  echo "# HOST EVIDENCE: audit.jsonl lines for this scenario"
  grep '"body_too_large"\|"invalid_argument"' "${AUDIT}" 2>/dev/null | tail -n 4
  grep "\"peer_ip\":\"${OUT_IP}\"" "${AUDIT}" 2>/dev/null | tail -n 1
  if [ "${B413_1}" -ge $((B413_0 + 2)) ] && [ "${SND_1}" -gt "${SND_0}" ] \
     && [ "$(docker inspect -f '{{.State.Running}}' "${DAEMON}")" = "true" ]; then
    echo "HOST RESULT 18: PASS -- audit body_too_large ${B413_0}->${B413_1}, outsider source_network_denied ${SND_0}->${SND_1}, daemon still running"
  else
    echo "HOST RESULT 18: FAIL -- audit body_too_large ${B413_0}->${B413_1}, outsider source_network_denied ${SND_0}->${SND_1}"
  fi
} >> "${F18}"

# ---- 12 sandbox lifecycle (task 03)
F12="${LOG_DIR}/12-sandbox.log"
sc 12-sandbox 12a
{
  echo
  echo "# HOST EVIDENCE after the stop job"
  echo "\$ docker ps -a --filter name=${SBX}"
  docker ps -a --filter "name=${SBX}" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Label "dockerctl.owner"}}'
  SBX_STATE="$(docker inspect -f '{{.State.Status}}' "${SBX}" 2>/dev/null || echo absent)"
  if [ "${SBX_STATE}" = "exited" ]; then
    echo "HOST RESULT 12-stop: PASS -- ${SBX} state=${SBX_STATE}"
  else
    echo "HOST RESULT 12-stop: FAIL -- ${SBX} state=${SBX_STATE}"
  fi
} >> "${F12}" 2>&1
sc 12-sandbox 12b
{
  echo
  echo "# HOST EVIDENCE after DELETE"
  echo "\$ docker ps -a --filter name=${SBX}"
  docker ps -a --filter "name=${SBX}" --format 'table {{.Names}}\t{{.Status}}'
  if docker ps -a --format '{{.Names}}' | grep -qx "${SBX}"; then
    echo "HOST RESULT 12-delete: FAIL -- ${SBX} still exists"
  else
    echo "HOST RESULT 12-delete: PASS -- ${SBX} is gone"
  fi
  if docker ps --format '{{.Names}}' | grep -qx "${TARGET}"; then
    echo "HOST RESULT 12-gated: PASS -- ${TARGET} still running (gated DELETE never approved)"
  else
    echo "HOST RESULT 12-gated: FAIL -- ${TARGET} is not running"
  fi
} >> "${F12}" 2>&1

# ---- 13 restart of a mapped sibling (task 03)
F13="${LOG_DIR}/13-container-restart.log"
T_BEFORE="$(docker inspect -f '{{.State.StartedAt}}' "${TARGET}")"
echo "# HOST: ${TARGET} StartedAt BEFORE = ${T_BEFORE}" >> "${F13}"
sc 13-container-restart 13
T_AFTER="$(docker inspect -f '{{.State.StartedAt}}' "${TARGET}" 2>/dev/null || echo gone)"
T_RUN="$(docker inspect -f '{{.State.Running}}' "${TARGET}" 2>/dev/null || echo false)"
{
  echo "# HOST: ${TARGET} StartedAt AFTER  = ${T_AFTER} running=${T_RUN}"
  if [ "${T_AFTER}" != "${T_BEFORE}" ] && [ "${T_RUN}" = "true" ]; then
    echo "HOST RESULT 13: PASS -- StartedAt changed ${T_BEFORE} -> ${T_AFTER}"
  else
    echo "HOST RESULT 13: FAIL -- StartedAt ${T_BEFORE} -> ${T_AFTER} running=${T_RUN}"
  fi
} >> "${F13}"

# ---- 14 self restart (task 03): the daemon restarts the CALLER
F14="${LOG_DIR}/14-self-restart.log"
H_BEFORE="$(docker inspect -f '{{.State.StartedAt}}' "${HARNESS}")"
echo "# HOST: harness StartedAt BEFORE = ${H_BEFORE}" >> "${F14}"
sc 14-self-restart 14a
H_AFTER="${H_BEFORE}"; H_RUN=false
for _ in $(seq 1 60); do
  H_AFTER="$(docker inspect -f '{{.State.StartedAt}}' "${HARNESS}" 2>/dev/null || echo gone)"
  H_RUN="$(docker inspect -f '{{.State.Running}}' "${HARNESS}" 2>/dev/null || echo false)"
  if [ "${H_AFTER}" != "${H_BEFORE}" ] && [ "${H_RUN}" = "true" ]; then break; fi
  sleep 1
done
{
  echo "# HOST: harness StartedAt AFTER  = ${H_AFTER} running=${H_RUN}"
  if [ "${H_AFTER}" != "${H_BEFORE}" ] && [ "${H_RUN}" = "true" ]; then
    echo "HOST RESULT 14: PASS -- harness StartedAt changed ${H_BEFORE} -> ${H_AFTER}"
  else
    echo "HOST RESULT 14: FAIL -- harness StartedAt ${H_BEFORE} -> ${H_AFTER} running=${H_RUN}"
  fi
} >> "${F14}"
sc 14-self-restart 14b

# ---- 15/16 self-update with host approval + rollback drill (task 03)
LASTGOOD="${TMP}/state/last-good.jsonl"
host_approve() { # host_approve <log-file>
  local intent
  intent="$(cat "${TMP}/shared/self_update_intent" 2>/dev/null || true)"
  {
    echo
    echo "# HOST: operator approves the self-update intent via dockerctl-confirm"
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} list --state-dir ${TMP}/state"
    docker exec "${DAEMON}" ${CONFIRM_CMD} list --state-dir "${TMP}/state" 2>&1 || true
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} approve ${intent} --state-dir ${TMP}/state"
    local arc=0
    docker exec "${DAEMON}" ${CONFIRM_CMD} approve "${intent}" --state-dir "${TMP}/state" 2>&1 || arc=$?
    echo "# exit=${arc}"
  } >> "$1"
}
inflight_done() { grep -c '"inflight": *false' "${LASTGOOD}" 2>/dev/null || true; }
wait_update_done() { # wait_update_done <done-count-before>
  local n
  for _ in $(seq 1 150); do
    n="$(inflight_done)"; n="${n:-0}"
    if [ "${n}" -gt "$1" ]; then return 0; fi
    sleep 1
  done
  return 1
}
wait_healthy() {
  local h=""
  for _ in $(seq 1 30); do
    h="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${HARNESS}" 2>/dev/null || echo gone)"
    [ "${h}" = "healthy" ] && break
    sleep 1
  done
  echo "${h}"
}
harness_state() {
  docker inspect -f 'config.image={{.Config.Image}} image.id={{.Image}} started={{.State.StartedAt}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${HARNESS}" 2>&1
}

F15="${LOG_DIR}/15-self-update.log"
echo "# HOST: before: $(harness_state); v2 id=${V2_ID}" >> "${F15}"
sc 15-self-update 15a
host_approve "${F15}"
D0="$(inflight_done)"; D0="${D0:-0}"
sc 15-self-update 15b
if wait_update_done "${D0}"; then W15=done; else W15=timeout; fi
H15="$(wait_healthy)"
IMG15="$(docker inspect -f '{{.Config.Image}}' "${HARNESS}" 2>/dev/null || echo gone)"
ID15="$(docker inspect -f '{{.Image}}' "${HARNESS}" 2>/dev/null || echo gone)"
{
  echo "# HOST: self-update job wait: ${W15}"
  echo "# HOST: after: $(harness_state)"
  echo "\$ cat ${LASTGOOD}"
  cat "${LASTGOOD}" 2>&1
  if [ "${W15}" = "done" ] && [ "${IMG15}" = "${HV2}" ] && [ "${ID15}" = "${V2_ID}" ] \
     && [ "${H15}" = "healthy" ] && grep -q '"event": *"update-done"' "${LASTGOOD}"; then
    echo "HOST RESULT 15: PASS -- harness runs ${IMG15} (${ID15:7:12} == v2), health=${H15}, last-good.jsonl has update-done"
  else
    echo "HOST RESULT 15: FAIL -- wait=${W15} image=${IMG15} id=${ID15:7:12} (v2=${V2_ID:7:12}) health=${H15}"
  fi
} >> "${F15}" 2>&1
sc 15-self-update 15c

F16="${LOG_DIR}/16-self-update-rollback.log"
echo "# HOST: before: $(harness_state); bad id=${BAD_ID}" >> "${F16}"
sc 16-self-update-rollback 16a
host_approve "${F16}"
D0="$(inflight_done)"; D0="${D0:-0}"
RB0="$(grep -c '"event": *"rollback"' "${LASTGOOD}" 2>/dev/null || true)"; RB0="${RB0:-0}"
sc 16-self-update-rollback 16b
if wait_update_done "${D0}"; then W16=done; else W16=timeout; fi
H16="$(wait_healthy)"
IMG16="$(docker inspect -f '{{.Config.Image}}' "${HARNESS}" 2>/dev/null || echo gone)"
ID16="$(docker inspect -f '{{.Image}}' "${HARNESS}" 2>/dev/null || echo gone)"
LG_ID="$(docker image inspect -f '{{.Id}}' "${HLAST}" 2>/dev/null || echo absent)"
RB1="$(grep -c '"event": *"rollback"' "${LASTGOOD}" 2>/dev/null || true)"; RB1="${RB1:-0}"
{
  echo "# HOST: self-update job wait: ${W16}"
  echo "# HOST: after: $(harness_state)"
  echo "# HOST: ${HLAST} id=${LG_ID}  (v2 id=${V2_ID})"
  echo "\$ cat ${LASTGOOD}"
  cat "${LASTGOOD}" 2>&1
  if [ "${W16}" = "done" ] && [ "${RB1}" -gt "${RB0}" ] && [ "${IMG16}" = "${HLAST}" ] \
     && [ "${ID16}" = "${V2_ID}" ] && [ "${LG_ID}" = "${V2_ID}" ] && [ "${H16}" = "healthy" ]; then
    echo "HOST RESULT 16: PASS -- rollback event recorded; harness runs ${IMG16} (${ID16:7:12} == v2), health=${H16}"
  else
    echo "HOST RESULT 16: FAIL -- wait=${W16} rollback events ${RB0}->${RB1} image=${IMG16} id=${ID16:7:12} last-good=${LG_ID:7:12} v2=${V2_ID:7:12} health=${H16}"
  fi
} >> "${F16}" 2>&1
sc 16-self-update-rollback 16c

# ---- 19 boot reconcile across a daemon restart (task 06): a live /v1/run
#      container must be ADOPTED (not reaped) by the restarted daemon.
#      The daemon container was started without --rm, so `docker restart`
#      re-runs the same command; state (tokens, intents) is on the host bind
#      mount and survives.
F19="${LOG_DIR}/19-reconcile-restart.log"
sc 19-reconcile-restart 19a
RC_NAME="$(cat "${TMP}/shared/reconcile_container" 2>/dev/null || true)"
RC0="$(docker logs "${DAEMON}" 2>&1 | grep -c '"event":"reconcile_completed"' || true)"; RC0="${RC0:-0}"
D_BEFORE="$(docker inspect -f '{{.State.StartedAt}}' "${DAEMON}")"
{
  echo
  echo "# HOST: run container = ${RC_NAME}; reconcile_completed lines so far = ${RC0}; daemon StartedAt = ${D_BEFORE}"
  echo "\$ docker ps -a --filter name=dockerctl-run-"
  docker ps -a --filter name=dockerctl-run- --format 'table {{.Names}}\t{{.Status}}\t{{.Label "dockerctl.job_id"}}'
  echo "\$ docker restart ${DAEMON}"
  docker restart -t 5 "${DAEMON}"
} >> "${F19}" 2>&1
UP19=0
for _ in $(seq 1 40); do
  n="$(docker logs "${DAEMON}" 2>&1 | grep -c '"event":"daemon_started"' || true)"
  if [ "${n:-0}" -ge 2 ]; then UP19=1; break; fi
  sleep 0.5
done
sc 19-reconcile-restart 19b
RECON="$(docker logs "${DAEMON}" 2>&1 | grep '"event":"reconcile_completed"' | tail -n 1)"
RC1="$(docker logs "${DAEMON}" 2>&1 | grep -c '"event":"reconcile_completed"' || true)"; RC1="${RC1:-0}"
ADOPTED="$(printf '%s' "${RECON}" | sed -n 's/.*"adopted":\([0-9]*\).*/\1/p')"
PRESENT="$(docker ps -a --filter "name=${RC_NAME:-none}" --format '{{.Names}} {{.Status}}' 2>/dev/null)"
{
  echo "# HOST: daemon StartedAt after = $(docker inspect -f '{{.State.StartedAt}}' "${DAEMON}"), second daemon_started seen=${UP19}"
  echo "# HOST: reconcile_completed lines now = ${RC1}; last: ${RECON}"
  echo "\$ docker ps -a --filter name=dockerctl-run-"
  docker ps -a --filter name=dockerctl-run- --format 'table {{.Names}}\t{{.Status}}\t{{.Label "dockerctl.job_id"}}'
  if [ "${UP19}" = "1" ] && [ "${RC1}" -gt "${RC0}" ] && [ "${ADOPTED:-0}" -ge 1 ] \
     && [ -n "${RC_NAME}" ] && printf '%s' "${PRESENT}" | grep -q "^${RC_NAME} "; then
    echo "HOST RESULT 19: PASS -- after restart reconcile_completed adopted=${ADOPTED}; ${PRESENT} still present (adopted, not reaped)"
  else
    echo "HOST RESULT 19: FAIL -- up=${UP19} reconcile lines ${RC0}->${RC1} adopted=${ADOPTED:-?} container='${PRESENT}'"
  fi
  if [ -n "${RC_NAME}" ]; then
    echo "\$ docker rm -f ${RC_NAME}   # test cleanup: runs have no DELETE route"
    docker rm -f "${RC_NAME}"
  fi
} >> "${F19}" 2>&1

# ---- 08c LAST: HOST-side approval (dockerctl-confirm inside the daemon container,
#      task 01: the only approval path), then the agent redeems + runs compose down
F08="${LOG_DIR}/08-confirm-gate.log"
INTENT="$(cat "${TMP}/shared/confirm_intent" 2>/dev/null || true)"
if [ -n "${INTENT}" ]; then
  {
    echo
    echo "# HOST: operator reviews + approves via dockerctl-confirm (no network call)"
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} list --state-dir ${TMP}/state"
    docker exec "${DAEMON}" ${CONFIRM_CMD} list --state-dir "${TMP}/state" 2>&1 || true
    echo "\$ docker exec ${DAEMON} ${CONFIRM_CMD} approve ${INTENT} --state-dir ${TMP}/state"
    set +e
    docker exec "${DAEMON}" ${CONFIRM_CMD} approve "${INTENT}" --state-dir "${TMP}/state" 2>&1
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
