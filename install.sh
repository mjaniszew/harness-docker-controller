#!/usr/bin/env bash
# dockerctl host installer (task 05).
#
# Deploys the daemon code, renders the config, provisions an internal CA +
# a per-gateway IP-SAN server cert and an agent token, installs the systemd
# units, the watchdog, the dockerctl-confirm helper and logrotate, then
# enables the services.
#
#   sudo ./install.sh [--dry-run] [--force-config] [--no-enable]
#
# Guarantees: NEVER binds or cert-SANs 0.0.0.0; refuses to proceed when a
# gateway IP of any accept_from network cannot be resolved; idempotent (an
# existing CA, token and dockerctl.ini are kept - rotate them explicitly);
# --dry-run prints every step, masks secrets and writes NOTHING.
#
# Every path can be redirected for tests / packaging (fake root):
#   PREFIX=/tmp/root ./install.sh       -> /tmp/root/opt/dockerctl, ...
# Deployment knobs (environment):
#   DOCKERCTL_ACCEPT_FROM   space-separated accept_from networks
#   DOCKERCTL_OPERABLE      space-separated operable networks (default = accept_from)
#   DOCKERCTL_COMPOSE_DIR   pinned compose project dir
#   DOCKERCTL_AGENT_SERVICE compose service the agent runs as ([compose] agent_service)
#   DOCKERCTL_AGENT_NAME    agent container name (watchdog; default = the service)
#   DOCKERCTL_PROJECT_NAME  compose project name (watchdog; default = the service)
#
# The provisioning functions (resolve_gateways, provision_ca,
# issue_server_cert, provision_token, publish_ca) are reused by the
# containerized deployment (task 09): source this file with
# DOCKERCTL_INSTALL_LIB=1 to get the functions without running main.
set -euo pipefail

DRY_RUN=0
FORCE_CONFIG=0
ENABLE=1
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --force-config) FORCE_CONFIG=1 ;;
    --no-enable) ENABLE=0 ;;
    -h|--help)
      echo "usage: $0 [--dry-run] [--force-config] [--no-enable]"; exit 0 ;;
    *)
      echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

PREFIX="${PREFIX:-}"
SERVER_DIR="${PREFIX}/opt/dockerctl"
STATE_DIR="${PREFIX}/var/lib/dockerctl"
ETC_DIR="${PREFIX}/etc/dockerctl"
SYSTEMD_DIR="${PREFIX}/etc/systemd/system"
BIN_DIR="${PREFIX}/usr/local/bin"
LOGROTATE_DIR="${PREFIX}/etc/logrotate.d"
CONFIG_INI="${ETC_DIR}/dockerctl.ini"
SERVICE_USER="dockerctl"
CA_DIR="${STATE_DIR}/ca"
CERT_FILE="${STATE_DIR}/server.crt"
KEY_FILE="${STATE_DIR}/server.key"
TOKEN_FILE="${STATE_DIR}/tokens/token"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ACCEPT_FROM=("bob-the-agent-network")
if [[ -n "${DOCKERCTL_ACCEPT_FROM:-}" ]]; then
  read -r -a ACCEPT_FROM <<< "${DOCKERCTL_ACCEPT_FROM}"
fi
OPERABLE=("${ACCEPT_FROM[@]}")
if [[ -n "${DOCKERCTL_OPERABLE:-}" ]]; then
  read -r -a OPERABLE <<< "${DOCKERCTL_OPERABLE}"
fi
COMPOSE_DIR="${DOCKERCTL_COMPOSE_DIR:-/opt/data/projects/bob-the-agent}"
AGENT_SERVICE="${DOCKERCTL_AGENT_SERVICE:-bob-the-agent}"
AGENT_NAME="${DOCKERCTL_AGENT_NAME:-${AGENT_SERVICE}}"
PROJECT_NAME="${DOCKERCTL_PROJECT_NAME:-${AGENT_SERVICE}}"
GATEWAY_IPS=()

# ---------------------------------------------------------------------------
# helpers: every mutation goes through run/write_file/put (dry-run aware);
# log output NEVER ends up inside a written file.
# ---------------------------------------------------------------------------
log() { echo "install.sh: $*"; }
run() {
  log "+ $*"
  if [[ "${DRY_RUN}" -eq 0 ]]; then "$@"; fi
}
mask() { printf '«masked»'; }
write_file() {  # write_file <path> <mode> <content> [secret]
  local path="$1" mode="$2" content="$3" secret="${4:-}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    if [[ -n "${secret}" ]]; then
      log "+ write ${path} (${mode}): $(mask)"
    else
      log "+ write ${path} (${mode}):"
      printf '%s\n' "${content}" | sed 's/^/install.sh:     | /'
    fi
    return 0
  fi
  mkdir -p "$(dirname "${path}")"
  (umask 077; printf '%s\n' "${content}" > "${path}")
  chmod "${mode}" "${path}"
}
put() {  # put <src> <dst> <mode>  (cp + chmod; works on fake roots)
  run mkdir -p "$(dirname "$2")"
  run cp "$1" "$2"
  run chmod "$3" "$2"
}
own() {  # own <owner:group> <path...> - skipped on fake roots without root
  if [[ -n "${PREFIX}" && "$(id -u)" -ne 0 ]]; then
    log "(fake root, non-root user: skipping chown $*)"
    return 0
  fi
  run chown "$@"
}

# ---------------------------------------------------------------------------
# provisioning functions (reused by task 09)
# ---------------------------------------------------------------------------
resolve_gateways() {
  # One IP SAN / one listener per accept_from gateway - fail-closed; never 0.0.0.0.
  GATEWAY_IPS=()
  local net ipam_json gateway
  for net in "${ACCEPT_FROM[@]}"; do
    ipam_json="$(docker network inspect -f '{{json .IPAM.Config}}' "${net}")" || {
      log "ERROR: docker network inspect failed for '${net}'; refusing to start"; exit 1; }
    gateway="$(printf '%s' "${ipam_json}" | python3 -c \
      'import json,sys; c=json.load(sys.stdin) or [{}]; print(c[0].get("Gateway",""))' || true)"
    if [[ -z "${gateway}" ]]; then
      log "ERROR: no resolvable gateway IP for accept_from network '${net}'; refusing to start"
      exit 1
    fi
    if [[ "${gateway}" == "0.0.0.0" || "${gateway}" == "::" ]]; then
      log "ERROR: refusing to use 0.0.0.0 gateway for '${net}'"
      exit 1
    fi
    log "resolved gateway for '${net}': ${gateway}"
    GATEWAY_IPS+=("${gateway}")
  done
}

_noenc_flag() {
  # OpenSSL 3: -noenc; older: -nodes
  if openssl req -help 2>&1 | grep -q -- '-noenc'; then echo "-noenc"; else echo "-nodes"; fi
}

provision_ca() {
  # Idempotent: an existing CA is NEVER rotated by a re-run.
  if [[ -s "${CA_DIR}/ca.key" && -s "${CA_DIR}/ca.crt" ]]; then
    log "CA present (${CA_DIR}); keeping it"
    return 0
  fi
  run mkdir -p "${CA_DIR}"
  run openssl req -x509 -newkey rsa:4096 "$(_noenc_flag)" -keyout "${CA_DIR}/ca.key" \
    -out "${CA_DIR}/ca.crt" -days 3650 \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" \
    -addext "authorityKeyIdentifier=keyid:always,issuer" \
    -subj "/CN=dockerctl-internal-ca"
  run chmod 0600 "${CA_DIR}/ca.key"
}

issue_server_cert() {
  # Server cert with ONE IP SAN per resolved gateway (all of them).
  local san_list="" gw ext_file csr
  for gw in "${GATEWAY_IPS[@]}"; do
    san_list+="IP:${gw},"
  done
  san_list="${san_list%,}"
  local ext="subjectAltName=${san_list}
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log "+ server cert extensions:"
    printf '%s\n' "${ext}" | sed 's/^/install.sh:     | /'
    log "+ openssl req -newkey rsa:2048 $(_noenc_flag) -keyout ${KEY_FILE} -subj /CN=dockerctl -out <csr>"
    log "+ openssl x509 -req -CA ${CA_DIR}/ca.crt -CAkey ${CA_DIR}/ca.key -out ${CERT_FILE} -days 825 -extfile <ext>"
    return 0
  fi
  ext_file="$(mktemp)"
  csr="$(mktemp)"
  printf '%s\n' "${ext}" > "${ext_file}"
  run openssl req -newkey rsa:2048 "$(_noenc_flag)" -keyout "${KEY_FILE}" \
    -subj "/CN=dockerctl" -out "${csr}"
  run openssl x509 -req -in "${csr}" \
    -CA "${CA_DIR}/ca.crt" -CAkey "${CA_DIR}/ca.key" -CAcreateserial \
    -out "${CERT_FILE}" -days 825 -extfile "${ext_file}"
  rm -f "${ext_file}" "${csr}"
  log "strict-verify: ${CA_DIR}/ca.crt -> ${CERT_FILE}"
  if ! openssl verify -x509_strict -CAfile "${CA_DIR}/ca.crt" "${CERT_FILE}" >/dev/null; then
    log "ERROR: strict X.509 verification of the issued chain FAILED; refusing to install"
    exit 1
  fi
  run chmod 0640 "${KEY_FILE}"
  run chmod 0644 "${CERT_FILE}"
}

provision_token() {
  # Idempotent: an existing token is NEVER rotated by a re-run (RUNBOOK B).
  if [[ -s "${TOKEN_FILE}" ]]; then
    log "token present; keeping it (rotate with RUNBOOK section B)"
    return 0
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log "+ write ${TOKEN_FILE} (0640): $(mask)"
    return 0
  fi
  mkdir -p "$(dirname "${TOKEN_FILE}")"
  (umask 077; openssl rand -hex 32 > "${TOKEN_FILE}")
  chmod 0640 "${TOKEN_FILE}"
}

publish_ca() {
  # Agents verify the daemon with this CA (secrets dir mount, RUNBOOK B).
  put "${CA_DIR}/ca.crt" "${STATE_DIR}/tokens/ca.crt" 0644
}

# ---------------------------------------------------------------------------
# deployment steps
# ---------------------------------------------------------------------------
ensure_user() {
  log "+ getent group docker"
  getent group docker >/dev/null 2>&1 || {
    log "ERROR: host is not a docker host (no docker group)"; exit 1; }
  if [[ "${DRY_RUN}" -eq 0 ]] && id "${SERVICE_USER}" >/dev/null 2>&1; then
    log "user ${SERVICE_USER} exists; ensuring docker group membership"
  else
    run useradd --system --home "${STATE_DIR}" --shell /usr/sbin/nologin \
      -G docker "${SERVICE_USER}" || log "useradd failed or user exists; continuing"
  fi
  run usermod -aG docker "${SERVICE_USER}"
}

make_dirs() {
  run mkdir -p "${STATE_DIR}/tokens" "${STATE_DIR}/audit" "${STATE_DIR}/confirm" \
    "${STATE_DIR}/compose" "${STATE_DIR}/watchdog" "${CA_DIR}" "${SERVER_DIR}" "${ETC_DIR}"
  run chmod 0750 "${STATE_DIR}" "${STATE_DIR}/tokens"
  run chmod 0700 "${CA_DIR}"
  # the state root stays root:dockerctl 0750 (no systemd StateDirectory),
  # so pre-create what the daemon writes at the top level
  run mkdir -p "${STATE_DIR}/.docker"
  run chmod 0700 "${STATE_DIR}/.docker"
  if [[ ! -e "${STATE_DIR}/last-good.jsonl" ]]; then
    run touch "${STATE_DIR}/last-good.jsonl"
  fi
  run chmod 0640 "${STATE_DIR}/last-good.jsonl"
}

deploy_code() {
  local d
  for d in dockerctl packaging config; do
    run mkdir -p "${SERVER_DIR}/${d}"
    run cp -R "${SRC_DIR}/${d}/." "${SERVER_DIR}/${d}/"
  done
  put "${SRC_DIR}/confirm_helper.py" "${SERVER_DIR}/confirm_helper.py" 0644
  run find "${SERVER_DIR}" -name __pycache__ -prune -exec rm -rf {} +
}

_csv() { local IFS=,; echo "$*"; }

render_config() {
  if [[ -s "${CONFIG_INI}" && "${FORCE_CONFIG}" -eq 0 ]]; then
    log "${CONFIG_INI} present; keeping it (--force-config to re-render)"
    return 0
  fi
  local rendered
  rendered="$(python3 - "${SRC_DIR}/config/dockerctl.example.ini" <<PY
import re, sys
text = open(sys.argv[1]).read()
values = {
    "accept_from": "$(_csv "${ACCEPT_FROM[@]}")",
    "operable": "$(_csv "${OPERABLE[@]}")",
    "state_dir": "${STATE_DIR}",
    "cert_file": "${CERT_FILE}",
    "key_file": "${KEY_FILE}",
    "pinned_project_dir": "${COMPOSE_DIR}",
    "agent_service": "${AGENT_SERVICE}",
}
for key, value in values.items():
    pattern = re.compile(r"^[;#]?\s*%s\s*=.*$" % re.escape(key), re.M)
    if pattern.search(text):
        text = pattern.sub("%s = %s" % (key, value), text, count=1)
    elif key in ("state_dir", "cert_file", "key_file"):
        text = text.replace("[server]\n", "[server]\n%s = %s\n" % (key, value), 1)
sys.stdout.write(text)
PY
)"
  write_file "${CONFIG_INI}" 0640 "${rendered}"
}

install_units() {
  put "${SRC_DIR}/packaging/dockerctl.service.template" "${SYSTEMD_DIR}/dockerctl.service" 0644
  put "${SRC_DIR}/packaging/dockerctl-watchdog.service.template" \
    "${SYSTEMD_DIR}/dockerctl-watchdog.service" 0644
  put "${SRC_DIR}/packaging/dockerctl-watchdog.timer.template" \
    "${SYSTEMD_DIR}/dockerctl-watchdog.timer" 0644
  put "${SRC_DIR}/packaging/dockerctl-watchdog.sh" "${BIN_DIR}/dockerctl-watchdog" 0755
  write_file "${ETC_DIR}/watchdog.env" 0644 "DOCKERCTL_STATE_DIR=${STATE_DIR}
DOCKERCTL_COMPOSE_DIR=${COMPOSE_DIR}
DOCKERCTL_AGENT_SERVICE=${AGENT_SERVICE}
DOCKERCTL_AGENT_NAME=${AGENT_NAME}
DOCKERCTL_PROJECT_NAME=${PROJECT_NAME}"
  write_file "${BIN_DIR}/dockerctl-confirm" 0755 "#!/bin/sh
# dockerctl-confirm: host-side approval CLI (RUNBOOK section M)
exec python3 /opt/dockerctl/confirm_helper.py \"\$@\""
  put "${SRC_DIR}/config/logrotate.dockerctl" "${LOGROTATE_DIR}/dockerctl" 0644
}

set_ownership() {
  # Every run re-asserts the layout (task 05 systemd finding): the CA is
  # root-only; the daemon user owns only what it writes.
  own "root:${SERVICE_USER}" "${STATE_DIR}" "${STATE_DIR}/tokens" "${KEY_FILE}" "${TOKEN_FILE}" \
    "${STATE_DIR}/tokens/ca.crt" "${CONFIG_INI}"
  own -R root:root "${CA_DIR}"
  own root:root "${CA_DIR}/ca.key"
  own -R "${SERVICE_USER}:${SERVICE_USER}" "${STATE_DIR}/audit" "${STATE_DIR}/confirm" \
    "${STATE_DIR}/compose" "${STATE_DIR}/.docker"
  own "${SERVICE_USER}:${SERVICE_USER}" "${STATE_DIR}/last-good.jsonl"
}

enable_services() {
  if [[ "${ENABLE}" -eq 0 ]]; then
    log "--no-enable: units installed but not enabled"
    return 0
  fi
  run systemctl daemon-reload
  run systemctl enable --now dockerctl.service
  run systemctl enable --now dockerctl-watchdog.timer
}

main() {
  [[ "${DRY_RUN}" -eq 1 ]] && log "dry-run mode: no actions will be executed"
  ensure_user
  resolve_gateways
  make_dirs
  deploy_code
  provision_ca
  issue_server_cert
  provision_token
  publish_ca
  render_config
  install_units
  set_ownership
  enable_services
  log "done: dockerctl listens on one HTTPS listener per gateway IP (never 0.0.0.0)"
}

if [[ "${DOCKERCTL_INSTALL_LIB:-0}" != "1" ]]; then
  main
fi
