#!/usr/bin/env bash
# dockerctl container bootstrap (task 09) - runs INSIDE the dockerctl image
# (deploy.sh init). Reuses the install.sh provisioning functions (task 05).
#
# Mounts:  /var/lib/dockerctl (state, rw)  /etc/dockerctl (config, rw)
#          /agent-secrets (agent secrets dir, rw)  /var/run/docker.sock
# Knobs (env):
#   DOCKERCTL_ACCEPT_FROM / DOCKERCTL_OPERABLE   networks (space-separated)
#   DOCKERCTL_CONTAINERS        [containers] regex for the agent's containers
#   DOCKERCTL_IMAGES            [images] allow (space-separated repos)
#   DOCKERCTL_ARGV_PREFIXES     [argv_rules] prefix list (space-separated)
#   DOCKERCTL_WORKSPACE_ROOT / DOCKERCTL_WORKSPACE_VIEW   [sandbox] mapping
#   DOCKERCTL_COMPOSE_DIR / DOCKERCTL_AGENT_SERVICE / DOCKERCTL_BIND_ALLOW  [compose]
#   DOCKERCTL_RUN_MEMORY / DOCKERCTL_RUN_CPUS    [run] limits
#   DOCKERCTL_LISTEN_PORT (8443)  DOCKERCTL_FORCE_CONFIG=1 re-renders the ini
# Idempotent: the CA and the token are kept; the server cert is re-issued on
# every run so a changed gateway IP set is always covered.
set -euo pipefail
DOCKERCTL_INSTALL_LIB=1
# shellcheck source=/dev/null
source /opt/dockerctl/install.sh
SECRETS_OUT="${DOCKERCTL_AGENT_SECRETS:-/agent-secrets}"
PORT="${DOCKERCTL_LISTEN_PORT:-8443}"

mkdir -p "${STATE_DIR}/tokens" "${STATE_DIR}/audit" "${STATE_DIR}/confirm" "${STATE_DIR}/compose" \
  "${CA_DIR}" "${ETC_DIR}" "${SECRETS_OUT}"
chmod 0700 "${CA_DIR}"
resolve_gateways
provision_ca
issue_server_cert
provision_token
cp "${CA_DIR}/ca.crt" "${STATE_DIR}/tokens/ca.crt"
printf '%s\n' "${GATEWAY_IPS[@]}" > "${STATE_DIR}/gateways"

INI="${ETC_DIR}/dockerctl.ini"
if [[ ! -s "${INI}" || "${DOCKERCTL_FORCE_CONFIG:-0}" == "1" ]]; then
  python3 - "${INI}" <<PY
import sys
def lines(name, default=""):
    import os
    raw = os.environ.get(name, default)
    return "\n        ".join(raw.split())
accept = " ".join("${ACCEPT_FROM[*]}".split())
operable = " ".join("${OPERABLE[*]}".split())
ws_root = "${DOCKERCTL_WORKSPACE_ROOT:-}"
ws_view = "${DOCKERCTL_WORKSPACE_VIEW:-}"
compose_dir = "${DOCKERCTL_COMPOSE_DIR:-}"
import os
containers = os.environ.get("DOCKERCTL_CONTAINERS") or "^bob-the-agent$"
text = f"""; rendered by packaging/container/init.sh - edit and restart the container
[server]
listen_port = ${PORT}
state_dir = ${STATE_DIR}
cert_file = ${CERT_FILE}
key_file = ${KEY_FILE}

[networks]
accept_from = {accept.replace(' ', ',')}
operable = {operable.replace(' ', ',')}

[auth]
boot_fail_closed = true

[limits]

[containers]
agent = {containers}

[images]
allow = {lines('DOCKERCTL_IMAGES', 'bob-the-agent')}

[argv_rules]
prefix = {lines('DOCKERCTL_ARGV_PREFIXES', 'python3 pytest ls cat echo')}

[run]
memory = ${DOCKERCTL_RUN_MEMORY:-1g}
cpus = ${DOCKERCTL_RUN_CPUS:-1.0}
"""
if ws_root:
    text += f"\n[sandbox]\nworkspace_root = {ws_root}\n"
    if ws_view:
        text += f"workspace_container_root = {ws_view}\n"
if compose_dir:
    text += (f"\n[compose]\npinned_project_dir = {compose_dir}\ncompose_files = compose.yaml\n"
             f"agent_service = ${DOCKERCTL_AGENT_SERVICE:-bob-the-agent}\n")
    bind_allow = lines("DOCKERCTL_BIND_ALLOW")
    if bind_allow:
        text += f"bind_allow = {bind_allow}\n"
open(sys.argv[1], "w").write(text)
PY
  chmod 0640 "${INI}"
  log "rendered ${INI}"
else
  log "${INI} present; keeping it (DOCKERCTL_FORCE_CONFIG=1 to re-render)"
fi

# agent secrets dir (mount it read-only at /run/secrets/dockerctl in the agent)
cp "${TOKEN_FILE}" "${SECRETS_OUT}/token"
cp "${CA_DIR}/ca.crt" "${SECRETS_OUT}/ca.crt"
printf 'https://%s:%s\n' "${GATEWAY_IPS[0]}" "${PORT}" > "${SECRETS_OUT}/base_url"
chmod 0644 "${SECRETS_OUT}/token" "${SECRETS_OUT}/ca.crt" "${SECRETS_OUT}/base_url"
log "agent secrets: token, ca.crt, base_url (https://${GATEWAY_IPS[0]}:${PORT}) -> ${SECRETS_OUT}"
