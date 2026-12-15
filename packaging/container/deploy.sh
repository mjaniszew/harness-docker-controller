#!/usr/bin/env bash
# dockerctl container deployment helper (task 09) - runs on the HOST (also
# macOS bash 3.2). Everything else happens inside the dockerctl image.
#
#   DOCKERCTL_HOME=~/.dockerctl DOCKERCTL_ACCEPT_FROM=my-agent-net \
#     packaging/container/deploy.sh init     # build image, CA/cert/token/ini, agent secrets
#   packaging/container/deploy.sh up         # start/upgrade the daemon (compose)
#   packaging/container/deploy.sh status|logs|down
#   packaging/container/deploy.sh approve <intent_id> | reject <id> | list
#
# DOCKERCTL_HOME must be OUTSIDE anything an agent can mount (it holds the CA
# key). Agent secrets go to ${DOCKERCTL_AGENT_SECRETS:-$DOCKERCTL_HOME/agents/default}.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "${HERE}/../.." && pwd)"
: "${DOCKERCTL_HOME:?set DOCKERCTL_HOME (outside any agent-visible path)}"
: "${DOCKERCTL_VERSION:=0.1.0}"
export DOCKERCTL_HOME DOCKERCTL_VERSION
IMAGE="dockerctl:${DOCKERCTL_VERSION}"
SECRETS="${DOCKERCTL_AGENT_SECRETS:-${DOCKERCTL_HOME}/agents/default}"
COMPOSE=(docker compose -f "${HERE}/compose.yaml")

cmd="${1:-}"; shift || true
case "${cmd}" in
  init)
    mkdir -p "${DOCKERCTL_HOME}/state" "${DOCKERCTL_HOME}/etc" "${SECRETS}"
    chmod 0700 "${DOCKERCTL_HOME}"
    docker build -q -f "${HERE}/Dockerfile" -t "${IMAGE}" "${REPO}" >/dev/null
    envs=()
    for v in $(env | sed -n 's/^\(DOCKERCTL_[A-Z_]*\)=.*/\1/p'); do
      case "${v}" in DOCKERCTL_HOME|DOCKERCTL_VERSION|DOCKERCTL_AGENT_SECRETS) ;; *) envs+=(-e "${v}");; esac
    done
    docker run --rm --network host --entrypoint /opt/dockerctl/init.sh \
      -v /var/run/docker.sock:/var/run/docker.sock \
      -v "${DOCKERCTL_HOME}/state:/var/lib/dockerctl" \
      -v "${DOCKERCTL_HOME}/etc:/etc/dockerctl" \
      -v "${SECRETS}:/agent-secrets" \
      ${envs[@]+"${envs[@]}"} "${IMAGE}"
    ;;
  up) "${COMPOSE[@]}" up -d --build ;;
  down) "${COMPOSE[@]}" down ;;
  status) "${COMPOSE[@]}" ps; docker inspect -f 'health={{.State.Health.Status}}' dockerctl ;;
  logs) "${COMPOSE[@]}" logs --tail "${1:-50}" ;;
  approve|reject|list) docker exec dockerctl dockerctl-confirm "${cmd}" "$@" ;;
  *) echo "usage: $0 init|up|down|status|logs|approve <id>|reject <id>|list" >&2; exit 2 ;;
esac
