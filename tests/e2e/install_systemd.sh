#!/usr/bin/env bash
# Real proof that install.sh works under systemd (task 05, DoD 8).
#
# A throwaway systemd-booted Debian container (--privileged, host network =
# the Docker Desktop VM namespace that holds the bridge gateway IPs, the
# engine socket mounted) plays the docker host. The repo is copied in and
# `install.sh` runs for real; the daemon is then reached from throwaway client
# containers on the accept_from network and on a different network.
#
# Everything is throwaway and removed by the EXIT trap: containers/networks
# named dctl-sysd-*, the committed image dctl-sysd-host:local, the temp dir,
# and any official image this run had to pull. Evidence goes to
# docs/review/e2e/20-install-systemd.log.
#
# Exit code: non-zero ONLY on harness errors; product failures are recorded
# as `RESULT ... FAIL` lines at the end of the log.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
LOG="${REPO}/docs/review/e2e/20-install-systemd.log"
NET="dctl-sysd-net"
OTHER_NET="dctl-sysd-other"
HOSTCT="dctl-sysd-host"        # systemd "host"
BUILDCT="dctl-sysd-build"      # image preparation container
CLI_SRC="dctl-sysd-cli-src"
CLIENT="dctl-sysd-client"
OUTSIDER="dctl-sysd-outsider"
HOST_IMG="dctl-sysd-host:local"
BASE_IMG="${SYSD_BASE_IMG:-debian:trixie}"
CLI_IMG="docker:cli"
PY_IMG="python:3.13-slim"
PORT=8443
# NEVER the user's real agent: the watchdog inspects this name.
AGENT="dctl-sysd-agent"
COMPOSE_DIR="/opt/data/projects/dctl-sysd-agent"
PULLED=""
CREATED_IMG=""
TMP=""
RESULTS=()

mkdir -p "$(dirname "${LOG}")"
: > "${LOG}"

say() { printf '%s\n' "$*" | tee -a "${LOG}"; }
hdr() {
  say ""
  say "========================================================================"
  say "== $*"
  say "== at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  say "========================================================================"
}
die() { say "HARNESS ERROR: $*"; exit 1; }
result() {  # result <check> <PASS|FAIL> <evidence>
  RESULTS+=("RESULT $1 $2 - $3")
  say "RESULT $1 $2 - $3"
}
redact() { sed -E 's/([0-9a-f]{6})[0-9a-f]{58}/\1...(redacted)/g'; }
# hx <cmd...>: run a shell command inside the systemd host, log "$ cmd" +
# output (secrets redacted); returns the command's rc.
hx() {
  local rc=0 out
  say "\$ $*"
  out="$(docker exec "${HOSTCT}" bash -c "$*" 2>&1)" || rc=$?
  printf '%s\n' "${out}" | redact | tee -a "${LOG}"
  [ "${rc}" -ne 0 ] && say "(rc=${rc})"
  return "${rc}"
}
hxr() {  # like hx, but no redaction (for sha256 sums, which are not secrets)
  local rc=0
  say "\$ $*"
  docker exec "${HOSTCT}" bash -c "$*" 2>&1 | tee -a "${LOG}" || rc=$?
  return "${rc}"
}
hq() { docker exec "${HOSTCT}" bash -c "$*"; }  # quiet, unlogged

cleanup() {
  local rc=$?
  set +e
  if [ -n "${HOSTCT}" ] && docker ps -a --format '{{.Names}}' | grep -qx "${HOSTCT}"; then
    {
      echo
      echo "== journal of the systemd host before teardown (dockerctl units, last 60 lines)"
      docker exec "${HOSTCT}" journalctl -u dockerctl -u dockerctl-watchdog --no-pager -n 60 2>&1 | redact
    } >> "${LOG}"
  fi
  docker rm -f "${HOSTCT}" "${BUILDCT}" "${CLI_SRC}" "${CLIENT}" "${OUTSIDER}" >/dev/null 2>&1
  docker network rm "${NET}" "${OTHER_NET}" >/dev/null 2>&1
  for i in ${CREATED_IMG}; do docker rmi -f "${i}" >/dev/null 2>&1; done
  for i in ${PULLED}; do docker rmi "${i}" >/dev/null 2>&1; done
  [ -n "${TMP}" ] && rm -rf "${TMP}"
  {
    echo
    echo "========================================================================"
    echo "== cleanup verification at $(date -u +%Y-%m-%dT%H:%M:%SZ) (script rc=${rc})"
    echo "========================================================================"
    echo "# images created by this run (removed): ${CREATED_IMG:-<none>}"
    echo "# images pulled by this run (removed): ${PULLED:-<none>}"
    echo "\$ docker ps -a --filter name=dctl-sysd"
    docker ps -a --filter name=dctl-sysd 2>&1
    echo "\$ docker network ls --filter name=dctl-sysd"
    docker network ls --filter name=dctl-sysd 2>&1
    echo "\$ docker images --filter reference='dctl-sysd*' --filter reference='${BASE_IMG}' --filter reference='${CLI_IMG}'"
    docker images --filter "reference=dctl-sysd*" --filter "reference=${BASE_IMG}" \
      --filter "reference=${CLI_IMG}" 2>&1
    echo "\$ test -e <tmpdir>"
    if [ -n "${TMP}" ] && [ -e "${TMP}" ]; then echo "temp dir STILL PRESENT"; else echo "temp dir removed"; fi
  } | tee -a "${LOG}"
  exit "${rc}"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

ensure_image() {
  if ! docker image inspect "$1" >/dev/null 2>&1; then
    say "pulling $1 (not present before this run; removed at exit)"
    docker pull -q "$1" >/dev/null || die "docker pull $1 failed"
    PULLED="${PULLED} $1"
  else
    say "image $1 already present (kept)"
  fi
}

# ---------------------------------------------------------------------------
hdr "00 preflight"
say "repo: ${REPO}"
say "engine: $(docker version --format '{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}')"
for n in "${HOSTCT}" "${BUILDCT}" "${CLI_SRC}" "${CLIENT}" "${OUTSIDER}"; do
  docker ps -a --format '{{.Names}}' | grep -qx "${n}" && die "container ${n} already exists"
done
for n in "${NET}" "${OTHER_NET}"; do
  docker network inspect "${n}" >/dev/null 2>&1 && die "network ${n} already exists"
done
docker image inspect "${HOST_IMG}" >/dev/null 2>&1 && die "image ${HOST_IMG} already exists"
say "pre-existing images of interest:"
docker images --format '{{.Repository}}:{{.Tag}}' | grep -E "^(${BASE_IMG}|${CLI_IMG}|${PY_IMG})$" \
  | sed 's/^/  /' | tee -a "${LOG}" || say "  <none>"
ensure_image "${BASE_IMG}"
ensure_image "${CLI_IMG}"
ensure_image "${PY_IMG}"
TMP="$(mktemp -d /tmp/dctl-sysd.XXXXXX)"

# ---------------------------------------------------------------------------
hdr "01 networks"
docker network create "${NET}" >/dev/null || die "network create ${NET}"
docker network create "${OTHER_NET}" >/dev/null || die "network create ${OTHER_NET}"
GW="$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${NET}")"
OTHER_GW="$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${OTHER_NET}")"
say "${NET} gateway=${GW}   ${OTHER_NET} gateway=${OTHER_GW}"
[ -n "${GW}" ] || die "no gateway for ${NET}"
# The client containers exist BEFORE the daemon starts, like an agent that is
# already running: the daemon's on-miss membership refresh is rate-limited to
# [networks] cache_refresh_s (15 s), so a container that joins within 15 s of
# the last refresh is denied until the next refresh window (by design).
for ct in "${CLIENT}:${NET}" "${OUTSIDER}:${OTHER_NET}"; do
  docker run -d --name "${ct%%:*}" --network "${ct##*:}" "${PY_IMG}" sleep infinity >/dev/null \
    || die "start ${ct%%:*}"
done
say "started ${CLIENT} on ${NET} and ${OUTSIDER} on ${OTHER_NET} (before install)"

# ---------------------------------------------------------------------------
hdr "02 prepare the systemd host image (docker run + apt-get + docker commit; no build)"
docker run -d --name "${BUILDCT}" "${BASE_IMG}" sleep infinity >/dev/null || die "start build container"
docker exec "${BUILDCT}" bash -c 'export DEBIAN_FRONTEND=noninteractive;
  apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    systemd systemd-sysv python3 openssl ca-certificates logrotate procps iproute2 >/dev/null' \
  || die "apt-get install in build container failed"
# docker CLI: static binary straight out of docker:cli (tar stream, no host file)
docker create --name "${CLI_SRC}" "${CLI_IMG}" >/dev/null || die "create cli-src"
docker cp "${CLI_SRC}:/usr/local/bin/docker" - | docker cp - "${BUILDCT}:/usr/local/bin/" \
  || die "copy docker CLI"
# Mask units that would act on the Docker Desktop VM (privileged + host netns):
# sysctl/binfmt/modules are kernel-global, udev would manage the VM's devices.
docker exec "${BUILDCT}" bash -c 'systemctl mask \
    systemd-sysctl.service systemd-binfmt.service proc-sys-fs-binfmt_misc.automount \
    proc-sys-fs-binfmt_misc.mount systemd-modules-load.service kmod-static-nodes.service \
    systemd-udevd.service systemd-udevd-control.socket systemd-udevd-kernel.socket \
    systemd-udev-trigger.service systemd-udev-settle.service systemd-hwdb-update.service \
    systemd-networkd.service systemd-networkd.socket systemd-resolved.service \
    systemd-timesyncd.service getty.target console-getty.service systemd-firstboot.service \
    sys-kernel-debug.mount sys-kernel-tracing.mount sys-kernel-config.mount \
    dev-hugepages.mount dev-mqueue.mount sys-fs-fuse-connections.mount \
    systemd-remount-fs.service systemd-pcrphase.service systemd-pcrphase-sysinit.service \
    >/dev/null 2>&1; docker --version' 2>&1 | tee -a "${LOG}" || die "mask units"
docker commit --change 'CMD ["/sbin/init"]' --change 'STOPSIGNAL SIGRTMIN+3' \
  "${BUILDCT}" "${HOST_IMG}" >/dev/null || die "docker commit"
CREATED_IMG="${HOST_IMG}"
docker rm -f "${BUILDCT}" "${CLI_SRC}" >/dev/null
say "committed ${HOST_IMG} from ${BASE_IMG} (systemd, python3, openssl, logrotate, docker CLI)"

# ---------------------------------------------------------------------------
hdr "03 boot the systemd host"
docker run -d --name "${HOSTCT}" --hostname dctl-sysd-host \
  --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
  --network host -v /var/run/docker.sock:/var/run/docker.sock \
  "${HOST_IMG}" >/dev/null || die "docker run systemd host"
state=""
for _ in $(seq 1 60); do
  state="$(docker exec "${HOSTCT}" systemctl is-system-running 2>/dev/null || true)"
  case "${state}" in running|degraded) break ;; esac
  sleep 1
done
say "systemctl is-system-running: ${state:-<none>}"
case "${state}" in running|degraded) ;; *)
  docker logs "${HOSTCT}" 2>&1 | tail -40 | tee -a "${LOG}"
  die "systemd did not reach running/degraded" ;;
esac
hx 'ps -p 1 -o pid,comm; systemctl --version | head -1; systemctl --failed --no-pager --no-legend || true'
# Simulate the docker host: a `docker` group whose GID owns the socket.
SOCK_GID="$(hq 'stat -c %g /var/run/docker.sock')"
say "engine socket inside the host: $(hq 'stat -c "%A %U:%G (gid %g)" /var/run/docker.sock')"
hx "getent group docker >/dev/null || groupadd -o -g ${SOCK_GID} docker; getent group docker" \
  || die "docker group setup"
hx 'docker version --format "client {{.Client.Version}} -> server {{.Server.Version}}"' \
  || die "docker CLI cannot reach the engine from the systemd host"

# ---------------------------------------------------------------------------
hdr "04 copy the repo into the host (/root/src)"
COPYFILE_DISABLE=1 tar -C "${REPO}" --exclude='__pycache__' --exclude='._*' -cf - \
  install.sh dockerctl packaging config confirm_helper.py \
  | docker exec -i "${HOSTCT}" bash -c 'mkdir -p /root/src && tar -C /root/src -xf -' \
  || die "copy repo"
hx 'ls -la /root/src'

INSTALL_ENV="DOCKERCTL_ACCEPT_FROM=${NET} DOCKERCTL_AGENT_SERVICE=${AGENT} DOCKERCTL_COMPOSE_DIR=${COMPOSE_DIR}"
say "installer env: ${INSTALL_ENV}  (agent service deliberately NOT bob-the-agent)"

# ---------------------------------------------------------------------------
hdr "05 install.sh --dry-run (must write nothing)"
hq 'touch /root/.dry-run-marker; sleep 1'
dry_rc=0
hx "cd /root/src && ${INSTALL_ENV} ./install.sh --dry-run" || dry_rc=$?
say ""
say "-- what changed on disk during the dry-run (find -newer marker, excluding /proc /sys /dev /run /tmp /var/log /root):"
changed="$(hq 'find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp -o -path /var/log -o -path /root \) -prune -o -newer /root/.dry-run-marker -print' 2>&1 || true)"
say "${changed:-<nothing>}"
absent="$(hq 'for p in /opt/dockerctl /etc/dockerctl /var/lib/dockerctl /etc/systemd/system/dockerctl.service /usr/local/bin/dockerctl-confirm /usr/local/bin/dockerctl-watchdog /etc/logrotate.d/dockerctl; do [ -e "$p" ] && echo "PRESENT $p"; done; id dockerctl >/dev/null 2>&1 && echo "PRESENT user dockerctl"; true')"
say "-- deployed artifacts after dry-run: ${absent:-none present}"
if [ "${dry_rc}" -eq 0 ] && [ -z "${changed}" ] && [ -z "${absent}" ]; then
  result dry_run PASS "rc=0, nothing newer than the marker, no artifact/user created"
else
  result dry_run FAIL "rc=${dry_rc}, changed=[$(echo ${changed})], present=[$(echo ${absent})]"
fi

# ---------------------------------------------------------------------------
hdr "06 install.sh (real)"
inst_rc=0
hx "cd /root/src && ${INSTALL_ENV} ./install.sh" || inst_rc=$?
if [ "${inst_rc}" -eq 0 ]; then
  result install PASS "install.sh rc=0"
else
  result install FAIL "install.sh rc=${inst_rc}"
fi

# ---------------------------------------------------------------------------
hdr "07 dockerctl.service state"
active=""
for _ in $(seq 1 30); do
  active="$(hq 'systemctl is-active dockerctl' 2>/dev/null || true)"
  started="$(hq 'journalctl -u dockerctl --no-pager -o cat | grep -c daemon_started' 2>/dev/null || true)"
  [ "${active}" = "active" ] && [ "${started:-0}" -ge 1 ] && break
  sleep 1
done
sleep 3   # give a crash-looping unit the chance to show itself
hx 'systemctl status dockerctl --no-pager -l' || true
hx 'systemctl is-active dockerctl' || true
active="$(hq 'systemctl is-active dockerctl' 2>/dev/null || true)"
restarts="$(hq 'systemctl show dockerctl -p NRestarts --value' 2>/dev/null || true)"
hx 'systemctl show dockerctl -p User -p Group -p MainPID -p NRestarts -p RestrictAddressFamilies -p Environment' || true
hx 'pid=$(systemctl show dockerctl -p MainPID --value); ps -o pid,user,group,supgrp,args -p "$pid"' || true
if [ "${active}" = "active" ] && [ "${restarts:-1}" = "0" ]; then
  result service_active PASS "systemctl is-active dockerctl = active, NRestarts=0"
else
  result service_active FAIL "is-active=${active:-?} NRestarts=${restarts:-?}"
fi

say ""
say "-- journalctl -u dockerctl (daemon_started line)"
hx 'journalctl -u dockerctl --no-pager -o cat | grep daemon_started' || true
ds="$(hq 'journalctl -u dockerctl --no-pager -o cat | grep daemon_started | tail -1' 2>/dev/null || true)"
if printf '%s' "${ds}" | grep -q "\"${GW}\"" && printf '%s' "${ds}" | grep -q "${PORT}"; then
  result daemon_started PASS "journal daemon_started listeners include ${GW} port ${PORT}"
else
  result daemon_started FAIL "no daemon_started with ${GW}:${PORT} in journal (got: ${ds:-<none>})"
fi
hx "ss -ltnp | grep ':${PORT}' || true" || true

# ---------------------------------------------------------------------------
hdr "08 rendered config + deployed artifacts"
hx 'cat /etc/dockerctl/dockerctl.ini' || true
if hq 'grep -Eq "[0-9a-f]{64}" /etc/dockerctl/dockerctl.ini'; then
  say "NOTE: a 64-hex value is present in the ini (redacted above)"
  result ini_no_token FAIL "64-hex secret found in /etc/dockerctl/dockerctl.ini"
else
  result ini_no_token PASS "no 64-hex secret in the rendered ini; accept_from=$(hq 'sed -n "s/^accept_from *= *//p" /etc/dockerctl/dockerctl.ini')"
fi
hx 'cat /etc/dockerctl/watchdog.env; echo; cat /usr/local/bin/dockerctl-confirm' || true
hx 'ls -ld /opt/dockerctl /opt/dockerctl/* /etc/dockerctl /etc/dockerctl/* /var/lib/dockerctl /var/lib/dockerctl/* /var/lib/dockerctl/tokens/* /var/lib/dockerctl/ca /var/lib/dockerctl/ca/* /etc/systemd/system/dockerctl* /usr/local/bin/dockerctl-* /etc/logrotate.d/dockerctl' || true
hx 'id dockerctl; getent group docker dockerctl' || true
hx 'openssl x509 -in /var/lib/dockerctl/server.crt -noout -subject -issuer -ext subjectAltName' || true
hx 'systemctl is-enabled dockerctl.service dockerctl-watchdog.timer' || true

# ---------------------------------------------------------------------------
hdr "09 API from client containers"
hq 'cat /var/lib/dockerctl/tokens/ca.crt' > "${TMP}/ca.crt" || die "read published ca.crt"
hq 'cat /var/lib/dockerctl/tokens/token' > "${TMP}/token" || die "read token"
cat > "${TMP}/probe.py" <<'PY'
import http.client, json, ssl, sys
host, port, path, use_token = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"
ctx = ssl.create_default_context(cafile="/probe/ca.crt")   # verifies chain + IP SAN
headers = {}
shown = "<none>"
if use_token:
    tok = open("/probe/token").read().strip()
    headers["Authorization"] = "Bearer " + tok
    shown = "%s...(redacted, len=%d)" % (tok[:6], len(tok))
print("> GET https://%s:%d%s" % (host, port, path))
print(">   Authorization: Bearer %s" % shown)
try:
    conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=10)
    conn.request("GET", path, headers=headers)
    r = conn.getresponse()
    body = r.read().decode("utf-8", "replace")
    print("< %d" % r.status)
    try:
        print("< " + json.dumps(json.loads(body), sort_keys=True))
    except ValueError:
        print("< " + body[:500])
except Exception as exc:  # report, never crash the harness
    print("< ERROR %r" % (exc,))
PY
for name in "${CLIENT}" "${OUTSIDER}"; do
  docker exec "${name}" mkdir -p /probe
  for f in ca.crt token probe.py; do docker cp "${TMP}/${f}" "${name}:/probe/${f}" >/dev/null; done
done
probe() {  # probe <container> <path> <use_token> -> logs + echoes output
  local out
  out="$(docker exec "${1}" python3 /probe/probe.py "${GW}" "${PORT}" "$2" "$3" 2>&1 || true)"
  printf '%s\n' "${out}" | redact >> "${LOG}"
  printf '%s\n' "${out}" | redact
}
say "client ${CLIENT} on ${NET}: ip $(docker inspect -f "{{(index .NetworkSettings.Networks \"${NET}\").IPAddress}}" "${CLIENT}")"
out="$(probe "${CLIENT}" /health 0)"; printf '%s\n' "${out}"
if printf '%s' "${out}" | grep -q '^< 200'; then
  result health_member PASS "GET /health from ${NET} member, CA-verified TLS -> $(printf '%s' "${out}" | grep '^< ' | head -1)"
else
  result health_member FAIL "GET /health from ${NET} member -> $(printf '%s' "${out}" | grep '^< ' | head -2 | tr '\n' ' ')"
fi
out="$(probe "${CLIENT}" /v1/version 1)"; printf '%s\n' "${out}"
if printf '%s' "${out}" | grep -q '^< 200'; then
  result version_token PASS "GET /v1/version with installed token -> $(printf '%s' "${out}" | grep '^< ' | tr '\n' ' ')"
else
  result version_token FAIL "GET /v1/version -> $(printf '%s' "${out}" | grep '^< ' | head -2 | tr '\n' ' ')"
fi
say ""
say "outsider ${OUTSIDER} on ${OTHER_NET}: ip $(docker inspect -f "{{(index .NetworkSettings.Networks \"${OTHER_NET}\").IPAddress}}" "${OUTSIDER}")"
out1="$(probe "${OUTSIDER}" /health 0)"; printf '%s\n' "${out1}"
out2="$(probe "${OUTSIDER}" /v1/version 1)"; printf '%s\n' "${out2}"
if printf '%s' "${out1}" | grep -q '^< 403' && printf '%s' "${out1}" | grep -q source_network_denied \
   && printf '%s' "${out2}" | grep -q '^< 403' && printf '%s' "${out2}" | grep -q source_network_denied; then
  result outsider_denied PASS "/health and /v1/version from ${OTHER_NET} -> 403 source_network_denied"
else
  result outsider_denied FAIL "outsider got: $(printf '%s\n%s' "${out1}" "${out2}" | grep '^< ' | tr '\n' ' ')"
fi
hx 'tail -n 6 /var/lib/dockerctl/audit/*.jsonl 2>/dev/null || journalctl -u dockerctl --no-pager -o cat -n 6' || true

# ---------------------------------------------------------------------------
hdr "10 watchdog tick"
hx 'systemctl list-timers dockerctl-watchdog.timer --all --no-pager' || true
timer_on="$(hq 'systemctl is-active dockerctl-watchdog.timer' 2>/dev/null || true)"
wd_rc=0
hx 'systemctl start dockerctl-watchdog.service' || wd_rc=$?
hx 'systemctl status dockerctl-watchdog.service --no-pager -l | head -12' || true
hx 'journalctl -u dockerctl-watchdog --no-pager -o short-iso' || true
hx 'ls -la /var/lib/dockerctl/watchdog /var/lib/dockerctl/watchdog.lock' || true
ev="$(hq 'journalctl -u dockerctl-watchdog --no-pager -o cat | grep "\"event\":" | tail -1' 2>/dev/null || true)"
wd_state="$(hq 'test -d /var/lib/dockerctl/watchdog && test -e /var/lib/dockerctl/watchdog.lock && echo ok' 2>/dev/null || true)"
if [ "${wd_rc}" -eq 0 ] && [ -n "${ev}" ] && [ "${wd_state}" = "ok" ]; then
  result watchdog_tick PASS "start rc=0; event ${ev}; watchdog/ + watchdog.lock exist"
else
  result watchdog_tick FAIL "start rc=${wd_rc}; event=[${ev}]; state=[${wd_state}]"
fi
if [ "${timer_on}" = "active" ]; then
  result watchdog_timer PASS "dockerctl-watchdog.timer is-active=active"
else
  result watchdog_timer FAIL "dockerctl-watchdog.timer is-active=${timer_on:-?}"
fi

# ---------------------------------------------------------------------------
hdr "11 dockerctl-confirm list"
cf_rc=0
hx 'dockerctl-confirm list; echo "exit=$?"' || cf_rc=$?
cf_rc2="$(hq 'dockerctl-confirm list >/dev/null 2>&1; echo $?' || true)"
if [ "${cf_rc2}" = "0" ]; then
  result confirm_list PASS "dockerctl-confirm list exit 0"
else
  result confirm_list FAIL "dockerctl-confirm list exit ${cf_rc2}"
fi

hdr "11b logrotate config (debug parse, no rotation performed)"
lr_rc=0
hx 'logrotate -d /etc/logrotate.d/dockerctl 2>&1 | head -25' || lr_rc=$?
lr_err="$(hq 'logrotate -d /etc/logrotate.d/dockerctl 2>&1 | grep -iE "^error" || true')"
if [ -z "${lr_err}" ]; then
  result logrotate_parse PASS "logrotate -d /etc/logrotate.d/dockerctl reports no errors"
else
  result logrotate_parse FAIL "${lr_err}"
fi

# ---------------------------------------------------------------------------
hdr "12 idempotent re-run of install.sh"
SUMS='sha256sum /var/lib/dockerctl/ca/ca.crt /var/lib/dockerctl/ca/ca.key /var/lib/dockerctl/tokens/token /var/lib/dockerctl/tokens/ca.crt /etc/dockerctl/dockerctl.ini'
hxr "${SUMS}" || true
before="$(hq "${SUMS}" 2>&1 || true)"
pid_before="$(hq 'systemctl show dockerctl -p MainPID --value' || true)"
re_rc=0
hx "cd /root/src && ${INSTALL_ENV} ./install.sh" || re_rc=$?
hxr "${SUMS}" || true
after="$(hq "${SUMS}" 2>&1 || true)"
sleep 2
active2="$(hq 'systemctl is-active dockerctl' 2>/dev/null || true)"
pid_after="$(hq 'systemctl show dockerctl -p MainPID --value' || true)"
say "dockerctl MainPID before=${pid_before} after=${pid_after}; is-active after re-run=${active2}"
out="$(probe "${CLIENT}" /health 0)"; printf '%s\n' "${out}"
if [ "${re_rc}" -eq 0 ] && [ "${before}" = "${after}" ] && [ "${active2}" = "active" ]; then
  result idempotent PASS "re-run rc=0; CA/key/token/ini sha256 unchanged; service still active"
else
  result idempotent FAIL "re-run rc=${re_rc}; sums_equal=$([ "${before}" = "${after}" ] && echo yes || echo no); active=${active2}"
fi
if printf '%s' "${out}" | grep -q '^< 200'; then
  result health_after_rerun PASS "/health after re-run -> 200"
else
  result health_after_rerun FAIL "/health after re-run -> $(printf '%s' "${out}" | grep '^< ' | head -2 | tr '\n' ' ')"
fi

# ---------------------------------------------------------------------------
hdr "13 state-dir ownership vs the installer's intent (re-run, then service restart)"
# install.sh set_ownership/make_dirs intend: /var/lib/dockerctl root:dockerctl
# 0750, tokens/ root:dockerctl 0750, ca/ root 0700 (ca.key root 0600),
# server.key + tokens/token root:dockerctl 0640. The unit declares
# StateDirectory=dockerctl, which systemd applies at every service start.
OWN='stat -c "%U:%G %a %n" /var/lib/dockerctl /var/lib/dockerctl/tokens /var/lib/dockerctl/ca /var/lib/dockerctl/ca/ca.key /var/lib/dockerctl/server.key /var/lib/dockerctl/tokens/token'
EXPECTED_OWN="root:dockerctl 750 /var/lib/dockerctl
root:dockerctl 750 /var/lib/dockerctl/tokens
root:root 700 /var/lib/dockerctl/ca
root:root 600 /var/lib/dockerctl/ca/ca.key
root:dockerctl 640 /var/lib/dockerctl/server.key
root:dockerctl 640 /var/lib/dockerctl/tokens/token"
say "-- installer intent:"
say "${EXPECTED_OWN}"
say "-- right after the re-run (set_ownership ran; enable --now did not restart the running unit):"
hxr "${OWN}" || true
own_rerun="$(hq "${OWN}" 2>&1 || true)"
hx 'systemctl restart dockerctl; sleep 2; systemctl is-active dockerctl' || true
say "-- after systemctl restart dockerctl:"
hxr "${OWN}" || true
own_restart="$(hq "${OWN}" 2>&1 || true)"
hx 'systemctl show dockerctl -p StateDirectory -p StateDirectoryMode' || true
if [ "${own_restart}" = "${EXPECTED_OWN}" ]; then
  result state_ownership PASS "ownership/modes after a service (re)start match install.sh intent"
else
  result state_ownership FAIL "after service restart: $(printf '%s' "${own_restart}" | tr '\n' ';') (after re-run, before restart: $(printf '%s' "${own_rerun}" | tr '\n' ';'))"
fi
out="$(probe "${CLIENT}" /health 0)"; printf '%s\n' "${out}"

# ---------------------------------------------------------------------------
hdr "90 summary"
for r in "${RESULTS[@]}"; do say "${r}"; done
fails="$(printf '%s\n' "${RESULTS[@]}" | grep -c ' FAIL ' || true)"
say "TOTAL ${#RESULTS[@]} checks, ${fails} FAIL"
exit 0
