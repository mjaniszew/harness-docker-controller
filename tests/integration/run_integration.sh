#!/usr/bin/env bash
# Real-Docker integration suite (task 09): runs
#   DOCKERCTL_INTEGRATION=1 python3 -m pytest -m integration tests/integration -v
# inside a THROWAWAY python:3.13-slim runner container (pytest is installed
# there, never on the host) that has the docker CLI + plugins copied out of
# the official docker:cli image, the engine socket, the repo (read-only) and a
# temp dir mounted at the SAME absolute paths as on the host, so every bind
# path the tests hand to the engine lines up.
#
# Evidence: docs/review/integration/10-integration-run.log (transcript),
#           docs/review/integration/98-*.log (daemon stdout/audit, ini - redacted),
#           docs/review/integration/99-cleanup.log (cleanup proof).
# Every resource is named dctl-it-*; the pytest session fixture removes what it
# created, this script's EXIT trap removes the runner, the temp dir and any
# image this script pulled.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd -P)"
LOG_DIR="${REPO}/docs/review/integration"
RUNNER="dctl-it-runner"
CLI_SRC="dctl-it-cli-src"
PY_IMG="python:3.13-slim"
CLI_IMG="docker:cli"
PULLED=""
TMP=""
RC=0

mkdir -p "${LOG_DIR}"
find "${LOG_DIR}" -maxdepth 1 -name '*.log' -delete

cleanup() {
  local rc=$?
  set +e
  docker rm -f "${RUNNER}" "${CLI_SRC}" >/dev/null 2>&1
  if [ -n "${TMP}" ] && [ -d "${TMP}/run/artifacts" ]; then
    for f in daemon-stdout.log daemon-audit.jsonl dockerctl.ini.log last-good.jsonl; do
      [ -f "${TMP}/run/artifacts/${f}" ] && cp "${TMP}/run/artifacts/${f}" "${LOG_DIR}/98-${f%.log}.log"
    done
  fi
  # safety net: anything dctl-it-* the fixture could not remove
  ids="$(docker ps -aq --filter name=dctl-it- 2>/dev/null)"
  [ -n "${ids}" ] && docker rm -f ${ids} >/dev/null 2>&1
  for n in $(docker network ls -q --filter name=dctl-it- 2>/dev/null); do docker network rm "${n}" >/dev/null 2>&1; done
  for i in ${PULLED}; do docker rmi "${i}" >/dev/null 2>&1; done
  [ -n "${TMP}" ] && rm -rf "${TMP}"
  {
    echo "# cleanup verification at $(date -u +%Y-%m-%dT%H:%M:%SZ) (pytest rc=${RC}, script rc=${rc})"
    echo "# images pulled by this script (removed): ${PULLED:-<none>}"
    echo
    echo "\$ docker ps -a --filter name=dctl-it- --filter name=dockerctl-run- --filter name=dockerctl-sbx-"
    docker ps -a --filter name=dctl-it- --filter name=dockerctl-run- --filter name=dockerctl-sbx- 2>&1
    echo
    echo "\$ docker network ls --filter name=dctl-it-"
    docker network ls --filter name=dctl-it- 2>&1
    echo
    echo "\$ docker images --filter reference='dctl-it-*' --filter reference='docker:cli'"
    docker images --filter "reference=dctl-it-*" --filter "reference=docker:cli" 2>&1
    echo
    echo "\$ docker volume ls --filter name=dctl-it-"
    docker volume ls --filter name=dctl-it- 2>&1
    echo
    echo "\$ ls -d ${TMP:-<no tmp>}"
    ls -d "${TMP}" 2>&1
  } > "${LOG_DIR}/99-cleanup.log"
  cat "${LOG_DIR}/99-cleanup.log" >&2
  if [ "${rc}" -eq 0 ]; then exit "${RC}"; fi
  exit "${rc}"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# refuse to start if anything dctl-it-* exists (the EXIT trap's safety net
# removes dctl-it-* names, so they must all be ours)
if [ -n "$(docker ps -aq --filter name=dctl-it-)" ] || [ -n "$(docker network ls -q --filter name=dctl-it-)" ]; then
  echo "FATAL: dctl-it-* containers/networks already exist; refusing to touch them" >&2
  docker ps -a --filter name=dctl-it- >&2; docker network ls --filter name=dctl-it- >&2
  trap - EXIT; exit 1
fi
for img in "${PY_IMG}" "${CLI_IMG}"; do
  if ! docker image inspect "${img}" >/dev/null 2>&1; then
    docker pull -q "${img}" >/dev/null
    PULLED="${PULLED} ${img}"
  fi
done

TMP="$(mktemp -d /tmp/dctl-it.XXXXXX)"
TMP="$(cd "${TMP}" && pwd -P)"     # /private/tmp/... on macOS: what the engine sees
mkdir -p "${TMP}/bin/cli-plugins" "${TMP}/run"
docker create --name "${CLI_SRC}" "${CLI_IMG}" >/dev/null
docker cp "${CLI_SRC}:/usr/local/bin/docker" "${TMP}/bin/docker" >/dev/null
docker cp "${CLI_SRC}:/usr/local/libexec/docker/cli-plugins/." "${TMP}/bin/cli-plugins/" >/dev/null
docker rm -f "${CLI_SRC}" >/dev/null

{
  echo "# dockerctl real-Docker integration run at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "# engine: $(docker version --format '{{.Server.Version}}') / $(docker info --format '{{.OperatingSystem}}')"
  echo "# repo: ${REPO} (mounted read-only at the same path); tmp: ${TMP}/run"
  echo "# runner: ${PY_IMG} + docker CLI/plugins from ${CLI_IMG}; pytest installed inside the runner only"
  echo
} | tee "${LOG_DIR}/10-integration-run.log"

set +e
docker run --name "${RUNNER}" --rm \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "${REPO}:${REPO}:ro" \
  -v "${TMP}/run:${TMP}/run" \
  -v "${TMP}/bin/docker:/usr/local/bin/docker:ro" \
  -v "${TMP}/bin/cli-plugins:/usr/local/libexec/docker/cli-plugins:ro" \
  -e DCTL_IT_TMP="${TMP}/run" \
  -e DOCKERCTL_INTEGRATION=1 \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -e PYTHONUNBUFFERED=1 \
  -w "${REPO}" \
  "${PY_IMG}" bash -c '
    pip install -q --no-cache-dir --disable-pip-version-check --root-user-action=ignore pytest >/dev/null 2>&1 \
      || { echo "pip install pytest failed"; exit 3; }
    echo "# $(python3 --version), pytest $(python3 -m pytest --version 2>&1 | tail -n1), $(docker --version)"
    exec python3 -m pytest -p no:cacheprovider -m integration tests/integration -v -s -rA
  ' 2>&1 | tee -a "${LOG_DIR}/10-integration-run.log"
RC=${PIPESTATUS[0]}
set -e
echo "# pytest exit code: ${RC}" | tee -a "${LOG_DIR}/10-integration-run.log"
