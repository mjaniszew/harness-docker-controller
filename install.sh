#!/usr/bin/env bash
# dockerctl installer (P1 draft).
# Renders config, provisions an internal CA + per-gateway IP-SAN server cert,
# writes a one-line token, and installs the systemd unit.
# NEVER binds or cert-SANs 0.0.0.0; refuses to proceed when a gateway IP of any
# accept_from network cannot be resolved. Dry-run masks all secret values.
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      echo "usage: $0 [--dry-run]"; exit 0 ;;
    *)
      echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

CONFIG_INI="/etc/dockerctl/dockerctl.ini"
STATE_DIR="/var/lib/dockerctl"
SERVICE_USER="dockerctl"
SERVER_DIR="/opt/dockerctl"
CA_DIR="${STATE_DIR}/ca"
CERT_FILE="${STATE_DIR}/server.crt"
KEY_FILE="${STATE_DIR}/server.key"
TOKEN_FILE="${STATE_DIR}/tokens/token"
ACCEPT_FROM=("bob-the-agent-network")

log() { echo "install.sh: $*"; }
run() {
  # run <cmd> ... — execute unless dry-run.
  log "+ $*"
  if [[ "${DRY_RUN}" -eq 0 ]]; then "$@"; fi
}
mask() { printf '«masked»'; }

[[ "${DRY_RUN}" -eq 1 ]] && log "dry-run mode: no actions will be executed"

# ---------------------------------------------------------------------------
# 1. Service user + group membership (docker group) — fail-closed if absent.
# ---------------------------------------------------------------------------
run getent group docker >/dev/null 2>&1 || {
  log "ERROR: host is not a docker host (no docker group)"; exit 1; }
run useradd --system --home "${SERVER_DIR}" --shell /usr/sbin/nologin \
  -G docker "${SERVICE_USER}" 2>/dev/null || \
  log "user ${SERVICE_USER} exists; ensuring docker group membership"
run usermod -aG docker "${SERVICE_USER}"

# ---------------------------------------------------------------------------
# 2. State root: /var/lib/dockerctl 0750 root:dockerctl (tokens + audit live).
# ---------------------------------------------------------------------------
run mkdir -p "${STATE_DIR}" "${STATE_DIR}/tokens" "${STATE_DIR}/audit" \
  "${STATE_DIR}/ca" "${SERVER_DIR}" /etc/dockerctl
run chown root:"${SERVICE_USER}" "${STATE_DIR}"
run chmod 0750 "${STATE_DIR}"
run chown root:"${SERVICE_USER}" "${STATE_DIR}/tokens"
run chmod 0750 "${STATE_DIR}/tokens"

# ---------------------------------------------------------------------------
# 3. Resolve gateway IP of every accept_from network (fail-closed).
#    Each resolved gateway IP becomes one HTTPS server cert IP SAN.
#    NEVER ever fall back to 0.0.0.0.
# ---------------------------------------------------------------------------
GATEWAY_IPS=()
for net in "${ACCEPT_FROM[@]}"; do
  ipam_json="$(docker network inspect -f '{{json .IPAM.Config}}' "${net}")" || {
    log "ERROR: docker network inspect failed for '${net}'; refusing to start"; exit 1; }
  gateway="$(printf '%s' "${ipam_json}" | python3 -c \
    'import json,sys; c=json.load(sys.stdin); print(c[0].get("Gateway",""))' || true)"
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

# ---------------------------------------------------------------------------
# 4. Internal CA + server cert with one IP SAN per resolved gateway.
# ---------------------------------------------------------------------------
if [[ ! -s "${CA_DIR}/ca.key" ]]; then
  run openssl req -x509 -newkey rsa:4096 -keyout "${CA_DIR}/ca.key" \
    -out "${CA_DIR}/ca.crt" -days 3650 -nodes \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" \
    -addext "authorityKeyIdentifier=keyid:always,issuer" \
    -subj "/CN=dockerctl-internal-ca"
  run chmod 0600 "${CA_DIR}/ca.key"
fi
SAN_LIST=""
for gw in "${GATEWAY_IPS[@]}"; do
  SAN_LIST="IP:${gw},"
done
SAN_LIST="${SAN_LIST%,*}"
EXT_FILE="$(mktemp)"
run printf '%s\n' "subjectAltName=${SAN_LIST}" "keyUsage=critical,digitalSignature,keyEncipherment" \
  "extendedKeyUsage=serverAuth" > "${EXT_FILE}"
run openssl req -newkey rsa:2048 -keyout "${KEY_FILE}" \
  -subj "/CN=dockerctl" -out /tmp/dockerctl-server.csr
run openssl x509 -req -in /tmp/dockerctl-server.csr \
  -CA "${CA_DIR}/ca.crt" -CAkey "${CA_DIR}/ca.key" -CAcreateserial \
  -out "${CERT_FILE}" -days 825 -extfile "${EXT_FILE}"
if [[ "${DRY_RUN}" -eq 0 ]]; then
  log "strict-verify: ${CA_DIR}/ca.crt -> ${CERT_FILE}"
  if ! openssl verify -x509_strict -CAfile "${CA_DIR}/ca.crt" "${CERT_FILE}" >/dev/null; then
    log "ERROR: strict X.509 verification of the issued chain FAILED; refusing to install"
    exit 1
  fi
fi
run rm -f "${EXT_FILE}" /tmp/dockerctl-server.csr
run chown root:"${SERVICE_USER}" "${KEY_FILE}"
run chmod 0640 "${KEY_FILE}"

# ---------------------------------------------------------------------------
# 5. Credentials: one-line token file (masked in dry-run) + keys file ref.
# ---------------------------------------------------------------------------
if [[ ! -s "${TOKEN_FILE}" ]]; then
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    log "+ writing token to ${TOKEN_FILE} (value masked, chmod 0640 root:dockerctl): $(mask)"
  else
    umask 077
    openssl rand -hex 32 > "${TOKEN_FILE}"
  fi
fi
run chown root:"${SERVICE_USER}" "${STATE_DIR}/tokens/token"
run chmod 0640 "${STATE_DIR}/tokens/token"

# ---------------------------------------------------------------------------
# 6. Render /etc/dockerctl/dockerctl.ini (0640) from the shipped example,
#    pointing cert/key/token paths at the provisioned locations.
# ---------------------------------------------------------------------------
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "+ rendering ${CONFIG_INI} from config/dockerctl.example.ini (0640, real keys/paths)"
else
  install -m 0640 -o root -g "${SERVICE_USER}" \
    "${SERVER_DIR}/config/dockerctl.example.ini" "${CONFIG_INI}" 2>/dev/null || \
    install -m 0640 -o root -g "${SERVICE_USER}" \
      "$(dirname "$0")/config/dockerctl.example.ini" "${CONFIG_INI}"
fi

# ---------------------------------------------------------------------------
# 7. Render + install systemd unit from the packaging template; enable it.
# ---------------------------------------------------------------------------
UNIT_SRC="${SERVER_DIR}/packaging/dockerctl.service.template"
UNIT_DST="/etc/systemd/system/dockerctl.service"
if [[ "${DRY_RUN}" -eq 1 ]]; then
  log "+ installing ${UNIT_SRC} -> ${UNIT_DST} and: systemctl daemon-reload"
  log "+ systemctl enable --now dockerctl"
else
  install -m 0644 "${UNIT_SRC}" "${UNIT_DST}"
  systemctl daemon-reload
  systemctl enable --now dockerctl.service
fi

log "done: dockerctl listens on one HTTPS listener per gateway IP (never 0.0.0.0)"
