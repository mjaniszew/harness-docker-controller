"""Real-Docker integration helpers + the session fixture (task 09).

Everything here talks to the REAL docker engine through the ``docker`` CLI,
so it is opt-in twice: every test module is marked ``integration`` (the
task-08 spawn guard in tests/conftest.py only lets marked tests reach docker)
and skips unless ``DOCKERCTL_INTEGRATION=1``. The session fixture ``it_env``
is only requested by those marked tests, so an unmarked/default run never
instantiates it.

Topology (same as tests/e2e/run_e2e.sh, but with the PACKAGED image):

- ``dctl-it-dockerctl:it`` built from packaging/container/Dockerfile.
- ``dctl-it-net``: user-defined bridge = accept_from + operable.
- ``dctl-it-daemon``: the packaged image, ``--network host`` (binds only the
  dctl-it-net gateway IP, port 19443), docker.sock, the state dir at
  /var/lib/dockerctl, the ini/cert/key at /etc/dockerctl (ro) and the whole
  temp dir at the SAME path read-only (realpath checks, compose binds).
- ``dctl-it-client``: python:3.13-slim on dctl-it-net with client/ and the
  agent secrets (token, ca.crt, base_url) mounted; every API call runs inside
  it (``docker exec -i ... python3 -``) so it originates from a member IP.
- ``dctl-it-target``: alpine printing ``tick N`` every second.

Paths: the temp dir must be visible to the docker engine at the same path
(Docker Desktop shares /tmp -> /private/tmp). run_integration.sh creates it
on the host and passes it as DCTL_IT_TMP; when pytest runs directly on a
Linux docker host a fresh /tmp dir is used.

Cleanup: one finalizer removes every container/network/image/tag created by
the session (only names starting with dctl-it-, the owned run/sandbox
containers this session created, and images this session pulled), then the
temp dir contents.
"""

import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import time

import pytest

ENABLED = os.environ.get("DOCKERCTL_INTEGRATION") == "1"
SKIP_REASON = "real-docker integration tests: set DOCKERCTL_INTEGRATION=1 (see tests/integration/README.md)"

REPO = pathlib.Path(__file__).resolve().parents[2]
PORT = 19443
NET = "dctl-it-net"
IMAGE = "dctl-it-dockerctl:it"
DAEMON = "dctl-it-daemon"
CLIENT = "dctl-it-client"
TARGET = "dctl-it-target"
PY_IMG = "python:3.13-slim"
ALPINE_IMG = "alpine:latest"
RUN_TAG = "dctl-it-alpine:1"
AGENT_V1 = "dctl-it-agent:v1"
AGENT_BAD = "dctl-it-agent:bad"
AGENT_LAST = "dctl-it-agent:last-good"
PROJECT = "dctl-it-proj"
AGENT = "dctl-it-agent"
WEB = "dctl-it-web"
OWNED_PREFIXES = ("dockerctl-run-", "dockerctl-sbx-", "dockerctl-job-")

_HEX64 = re.compile(r"\b([0-9a-f]{6})[0-9a-f]{58}\b")


def redact(text):
    """Bearer tokens (64 hex) -> first 6 chars; confirmation tokens -> redacted."""
    text = _HEX64.sub(r"\1...(redacted)", str(text))
    return re.sub(r'("confirmation_token"\s*:\s*")[^"]+(")', r"\1(redacted)\2", text)


def log(msg):
    print("[it %s] %s" % (time.strftime("%H:%M:%S"), redact(msg)), flush=True)


def docker(*args, check=True, input=None, timeout=600, quiet=False):
    """Run the real docker CLI; returns CompletedProcess (text)."""
    argv = ["docker"] + [str(a) for a in args]
    proc = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError("%s -> rc=%s\nstdout=%s\nstderr=%s" % (
            " ".join(argv[:6]), proc.returncode, redact(proc.stdout[-2000:]), redact(proc.stderr[-2000:])))
    if not quiet and proc.returncode != 0:
        log("docker %s -> rc=%s %s" % (" ".join(map(str, args[:4])), proc.returncode,
                                       proc.stderr.strip()[-300:]))
    return proc


def exists(kind, name):
    if kind == "container":
        return docker("container", "inspect", name, check=False, quiet=True).returncode == 0
    if kind == "network":
        return docker("network", "inspect", name, check=False, quiet=True).returncode == 0
    return docker("image", "inspect", name, check=False, quiet=True).returncode == 0


def inspect(name, fmt):
    proc = docker("inspect", "-f", fmt, name, check=False, quiet=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def wait_for(pred, timeout, interval=0.5, what="condition"):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = pred()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError("timed out after %ss waiting for %s (last=%r)" % (timeout, what, last))


def _base_images():
    """FROM images the Dockerfile pins by digest (pulled by the build)."""
    text = (REPO / "packaging/container/Dockerfile").read_text()
    return re.findall(r"^ARG \w+_IMAGE=(\S+)$", text, flags=re.M)


AGENT_PRELUDE = r'''
import json, sys, time
sys.path.insert(0, "/opt/client")
from dockerctl_client import DockerCtlClient
def client(secrets="/run/secrets/dockerctl", **kw):
    return DockerCtlClient(None, secrets_dir=secrets, **kw)
c = client()
def res(r):
    return {"ok": r.ok, "status": r.status, "body": r.body,
            "code": (r.error or {}).get("code") if isinstance(r.error, dict) else None,
            "fields": (r.error or {}).get("fields") if isinstance(r.error, dict) else None}
def poll(job_id, deadline=120, cl=None):
    cl = cl or c
    end = time.monotonic() + deadline
    r = None
    while time.monotonic() < end:
        r = cl.exec_status(job_id)
        if r.ok and isinstance(r.body, dict) and r.body.get("state") != "running":
            break
        time.sleep(0.5)
    return r.body if r is not None else None
def stream_text(job_id, cl=None):
    r = (cl or c).exec_stream(job_id, timeout_s=30)
    data = {"stdout": "", "stderr": ""}
    for ev in (r.body or []) if isinstance(r.body, list) else []:
        if ev.get("stream") in data:
            data[ev["stream"]] += ev.get("data", "")
    return data
def emit(obj):
    print("@@RESULT@@" + json.dumps(obj, default=str), flush=True)
'''


class ItEnv:
    """Session state + helpers shared by the integration tests."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.state = os.path.join(tmp, "state")
        self.etc = os.path.join(tmp, "etc")
        self.proj = os.path.join(tmp, "proj")
        self.ws = os.path.join(tmp, "ws")
        self.artifacts = os.path.join(tmp, "artifacts")
        self.containers = []      # names to rm -f at teardown
        self.networks = []
        self.tags = []            # tags/images created by this session
        self.pulled = []          # images pulled by this session
        self.compose_projects = []  # (project dir, file)
        self.gateway = None
        self.base_url = None
        self.ids = {}

    # ---- resource bookkeeping ----
    def track_container(self, name):
        if name not in self.containers:
            self.containers.append(name)
        return name

    def pull_if_missing(self, image):
        if not exists("image", image):
            log("pulling %s (removed at teardown)" % image)
            docker("pull", "-q", image, timeout=900)
            self.pulled.append(image)

    # ---- agent-side calls (from a member container) ----
    def agent(self, code, container=CLIENT, timeout=300):
        """Run python ``code`` (after AGENT_PRELUDE) inside ``container``; return
        the object passed to emit()."""
        proc = docker("exec", "-i", container, "python3", "-", input=AGENT_PRELUDE + "\n" + code,
                      check=False, timeout=timeout)
        out = proc.stdout
        for line in reversed(out.splitlines()):
            if line.startswith("@@RESULT@@"):
                return json.loads(line[len("@@RESULT@@"):])
        raise AssertionError("agent script in %s produced no result (rc=%s)\nstdout=%s\nstderr=%s" % (
            container, proc.returncode, redact(out[-3000:]), redact(proc.stderr[-3000:])))

    def approve(self, intent_id):
        """HOST-side approval (the only approval path): dockerctl-confirm in the daemon."""
        proc = docker("exec", DAEMON, "dockerctl-confirm", "approve", intent_id, check=False)
        log("host: docker exec %s dockerctl-confirm approve %s -> rc=%s %s" % (
            DAEMON, intent_id, proc.returncode, proc.stdout.strip()[-200:]))
        assert proc.returncode == 0, redact(proc.stdout + proc.stderr)

    # ---- daemon ----
    def daemon_logs(self):
        return docker("logs", DAEMON, check=False, quiet=True).stdout

    def daemon_events(self, event):
        evs = []
        for line in self.daemon_logs().splitlines():
            if '"%s"' % event in line:
                try:
                    evs.append(json.loads(line))
                except ValueError:
                    pass
        return evs

    def wait_daemon_started(self, count=1, timeout=60):
        def started():
            if inspect(DAEMON, "{{.State.Running}}") != "true":
                raise AssertionError("daemon exited:\n" + redact(self.daemon_logs()[-3000:]))
            return len(self.daemon_events("daemon_started")) >= count
        wait_for(started, timeout, what="daemon_started #%d" % count)

    def compose(self, project_dir, *args, check=True, timeout=300):
        return docker("compose", "--project-directory", project_dir,
                      "-f", os.path.join(project_dir, "compose.yaml"), *args,
                      check=check, timeout=timeout)


def _mk_tmp():
    given = os.environ.get("DCTL_IT_TMP")
    if given:
        tmp = os.path.realpath(given)
        os.makedirs(tmp, exist_ok=True)
        return tmp, False
    return os.path.realpath(tempfile.mkdtemp(prefix="dctl-it.", dir="/tmp")), True


def _preflight():
    if docker("version", check=False, quiet=True).returncode != 0:
        pytest.fail("docker engine not reachable")
    names = docker("ps", "-a", "--format", "{{.Names}}").stdout.split()
    # dctl-it-runner = the run_integration.sh container running this pytest
    clash = [n for n in names if n.startswith("dctl-it-") and n != "dctl-it-runner"]
    if clash:
        pytest.fail("refusing to run: dctl-it-* containers already exist: %s" % clash)
    if exists("network", NET):
        pytest.fail("refusing to run: network %s already exists" % NET)
    for tag in (IMAGE, RUN_TAG, AGENT_V1, AGENT_BAD, AGENT_LAST):
        if exists("image", tag):
            pytest.fail("refusing to run: image %s already exists" % tag)
    # the integration daemon reconciles every dockerctl.owner=dockerctl
    # container on boot (and may reap owned-prefix ones): never let it see
    # containers that belong to another dockerctl deployment
    owned = docker("ps", "-a", "--filter", "label=dockerctl.owner=dockerctl",
                   "--format", "{{.Names}}").stdout.split()
    if owned:
        pytest.fail("refusing to run: foreign dockerctl-owned containers exist %s "
                    "(the test daemon's boot reconcile would see them)" % owned)


def _teardown(env, own_tmp):
    log("teardown: removing everything this session created")
    try:
        os.makedirs(env.artifacts, exist_ok=True)
        if exists("container", DAEMON):
            with open(os.path.join(env.artifacts, "daemon-stdout.log"), "w") as fh:
                fh.write(redact(env.daemon_logs()))
        audit = os.path.join(env.state, "audit", "audit.jsonl")
        if os.path.exists(audit):
            shutil.copy(audit, os.path.join(env.artifacts, "daemon-audit.jsonl"))
        lg = os.path.join(env.state, "last-good.jsonl")
        if os.path.exists(lg):
            shutil.copy(lg, os.path.join(env.artifacts, "last-good.jsonl"))
    except Exception as exc:  # artifacts are best-effort
        log("artifact copy failed: %r" % exc)
    for pdir in env.compose_projects:
        if os.path.exists(os.path.join(pdir, "compose.yaml")):
            env.compose(pdir, "down", "--timeout", "1", check=False)
    for name in reversed(env.containers):
        docker("rm", "-f", name, check=False, quiet=True)
    # owned run/sandbox containers left on our network
    for n in env.networks:
        ids = docker("ps", "-aq", "--filter", "network=%s" % n, check=False, quiet=True).stdout.split()
        if ids:
            docker("rm", "-f", *ids, check=False, quiet=True)
    for n in env.networks:
        docker("network", "rm", n, check=False, quiet=True)
    for t in reversed(env.tags):
        docker("rmi", t, check=False, quiet=True)
    for i in env.pulled:
        docker("rmi", i, check=False, quiet=True)
    for sub in os.listdir(env.tmp):
        if sub == "artifacts":
            continue
        p = os.path.join(env.tmp, sub)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                os.unlink(p)
            except OSError:
                pass
    if own_tmp:
        shutil.rmtree(env.tmp, ignore_errors=True)
    log("teardown complete")


def _write(path, text, mode=0o644):
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, mode)


@pytest.fixture(scope="session")
def it_env():
    if not ENABLED:
        pytest.skip(SKIP_REASON)
    _preflight()
    tmp, own_tmp = _mk_tmp()
    env = ItEnv(tmp)
    log("tmp=%s repo=%s" % (tmp, REPO))
    try:
        _setup(env)
        yield env
    finally:
        _teardown(env, own_tmp)


def _setup(env):
    tmp = env.tmp
    for d in ("state", "etc", "secrets", "secrets-b", "client", "proj", "ws", "artifacts", "wd"):
        os.makedirs(os.path.join(tmp, d), exist_ok=True)
    os.chmod(os.path.join(tmp, "ws"), 0o777)

    # ---- images ----
    for img in (PY_IMG, ALPINE_IMG):
        env.pull_if_missing(img)
    bases_missing = [b for b in _base_images() if not exists("image", b)]
    log("building %s from packaging/container/Dockerfile (base images to pull: %s)" % (
        IMAGE, bases_missing or "none"))
    env.tags.append(IMAGE)
    t0 = time.monotonic()
    docker("build", "-q", "-f", str(REPO / "packaging/container/Dockerfile"), "-t", IMAGE, str(REPO),
           timeout=1800)
    log("built %s in %.0fs (id %s)" % (IMAGE, time.monotonic() - t0,
                                       inspect(IMAGE, "{{.Id}}")[7:19]))
    # FROM images the build pulled (by digest) are ours to remove
    env.pulled.extend(b for b in bases_missing if exists("image", b))

    env.tags.append(RUN_TAG)
    docker("tag", ALPINE_IMG, RUN_TAG)
    # agent images via docker commit (no build cache): v1 healthy, bad has /BAD
    env.tags.extend([AGENT_V1, AGENT_BAD, AGENT_LAST])
    tmpc = docker("create", PY_IMG, "true").stdout.strip()
    docker("commit", "--change", "LABEL dctl.it.variant=v1", tmpc, AGENT_V1)
    docker("rm", "-f", tmpc)
    env.track_container("dctl-it-badsrc")
    docker("run", "--name", "dctl-it-badsrc", PY_IMG, "touch", "/BAD")
    docker("commit", "--change", "LABEL dctl.it.variant=bad", "dctl-it-badsrc", AGENT_BAD)
    docker("rm", "-f", "dctl-it-badsrc")
    env.ids["v1"] = inspect(AGENT_V1, "{{.Id}}")
    env.ids["bad"] = inspect(AGENT_BAD, "{{.Id}}")

    # ---- network ----
    env.networks.append(NET)
    docker("network", "create", "--label", "dctl-it=1", NET)
    env.gateway = docker("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}}{{end}}",
                         NET).stdout.strip()
    env.base_url = "https://%s:%d" % (env.gateway, PORT)
    log("%s gateway=%s base_url=%s" % (NET, env.gateway, env.base_url))

    # ---- certs (openssl inside the packaged image; nothing on the host) ----
    script = (
        'set -e; cd /w; '
        'openssl req -x509 -newkey rsa:2048 -keyout ca.key -out ca.crt -days 1 -nodes '
        '-subj "/CN=dctl-it-ca" -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null; '
        'openssl req -newkey rsa:2048 -keyout server.key -out server.csr -nodes -subj "/CN=$GW" 2>/dev/null; '
        'printf "%s\\n" "subjectAltName=IP:$GW" "keyUsage=critical,digitalSignature,keyEncipherment" '
        '"extendedKeyUsage=serverAuth" > ext.cnf; '
        'openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt '
        '-days 1 -extfile ext.cnf 2>/dev/null; '
        'openssl verify -x509_strict -CAfile ca.crt server.crt; '
        'rm -f server.csr ext.cnf ca.srl; chmod 0644 server.crt ca.crt server.key'
    )
    out = docker("run", "--rm", "--name", "dctl-it-certgen", "--entrypoint", "sh", "-e", "GW=" + env.gateway,
                 "-v", "%s:/w" % env.etc, IMAGE, "-c", script).stdout.strip()
    log("certs: %s" % out)

    tok_a = secrets.token_hex(32)
    tok_b = secrets.token_hex(32)
    for sub, tok in (("secrets", tok_a), ("secrets-b", tok_b)):
        d = os.path.join(tmp, sub)
        _write(os.path.join(d, "token"), tok + "\n")
        shutil.copy(os.path.join(env.etc, "ca.crt"), os.path.join(d, "ca.crt"))
        _write(os.path.join(d, "base_url"), env.base_url + "\n")
    log("agent tokens: A=%s... B=%s... (redacted)" % (tok_a[:6], tok_b[:6]))

    for f in ("dockerctl_client.py", "dockerctl"):
        shutil.copy(str(REPO / "client" / f), os.path.join(tmp, "client", f))

    # ---- ini ----
    ini = """[server]
listen_port = {port}
allow_loopback = false
state_dir = /var/lib/dockerctl
cert_file = /etc/dockerctl/server.crt
key_file = /etc/dockerctl/server.key

[networks]
accept_from = {net}
operable = {net}
cache_refresh_s = 2
refresh_on_miss = true

[auth]
keys = {tok_a}
       {tok_b}
boot_fail_closed = true

[limits]
; small on purpose: test_06 drives them over the edge (with token B)
exec_start_per_min = 6
concurrent_execs = 2
max_streams = 2
compose_ops_per_min = 20
control_ops_per_min = 240
follow_timeout_s = 6
run_default_ttl_s = 60
run_ttl_cap_s = 120

[containers]
it = ^dctl-it-(target|web|agent)$

[compose]
pinned_project_dir = {proj}
compose_files = compose.yaml
bind_allow = {tmp}
agent_service = agent
health_timeout_s = 60

[images]
allow = dctl-it-alpine
        dctl-it-agent
        python

[argv_rules]
prefix = echo
        sleep
        python3
        cat
        ls

[sandbox]
workspace_root = {ws}
workspace_container_root = /work-view
""".format(port=PORT, net=NET, tok_a=tok_a, tok_b=tok_b, proj=env.proj, tmp=tmp, ws=env.ws)
    _write(os.path.join(env.etc, "dockerctl.ini"), ini, 0o640)
    _write(os.path.join(env.artifacts, "dockerctl.ini.log"), redact(ini))

    # ---- pinned compose project: agent (self-update target) + web ----
    compose = """name: {project}
services:
  agent:
    image: {v1}
    container_name: {agent}
    init: true
    command: ["python", "-c", "import time; time.sleep(10**9)"]
    environment:
      PYTHONDONTWRITEBYTECODE: "1"
    volumes:
      - {tmp}/client:/opt/client:ro
      - {tmp}/secrets:/run/secrets/dockerctl:ro
    healthcheck:
      test: ["CMD", "python", "-c", "import os,sys; sys.exit(1 if os.path.exists('/BAD') else 0)"]
      interval: 2s
      timeout: 2s
      retries: 1
      start_period: 2s
    networks:
      - {net}
  web:
    image: {run_tag}
    container_name: {web}
    init: true
    command: ["sleep", "100000"]
    networks:
      - {net}
networks:
  {net}:
    external: true
""".format(project=PROJECT, v1=AGENT_V1, agent=AGENT, tmp=tmp, net=NET, run_tag=RUN_TAG, web=WEB)
    _write(os.path.join(env.proj, "compose.yaml"), compose)
    env.compose_projects.append(env.proj)
    env.track_container(AGENT)
    env.track_container(WEB)

    # ---- member containers (before the daemon, so they are members at boot) ----
    env.track_container(TARGET)
    docker("run", "-d", "--name", TARGET, "--network", NET, "--init", ALPINE_IMG,
           "sh", "-c", 'i=0; while :; do echo "tick $i"; i=$((i+1)); sleep 1; done')
    env.track_container(CLIENT)
    docker("run", "-d", "--name", CLIENT, "--network", NET, "--init",
           "-e", "PYTHONDONTWRITEBYTECODE=1",
           "-v", "%s/client:/opt/client:ro" % tmp,
           "-v", "%s/secrets:/run/secrets/dockerctl:ro" % tmp,
           "-v", "%s/secrets-b:/run/secrets/dockerctl-b:ro" % tmp,
           "-v", "%s:/work-view" % env.ws,
           PY_IMG, "sleep", "infinity")

    # ---- daemon (packaged image, host network namespace) ----
    env.track_container(DAEMON)
    docker("run", "-d", "--name", DAEMON, "--network", "host",
           "-v", "/var/run/docker.sock:/var/run/docker.sock",
           "-v", "%s:/var/lib/dockerctl" % env.state,
           "-v", "%s:/etc/dockerctl:ro" % env.etc,
           "-v", "%s:%s:ro" % (tmp, tmp),
           IMAGE)
    env.wait_daemon_started()
    started = env.daemon_events("daemon_started")[-1]
    log("daemon_started: %s" % json.dumps(started))
    health = env.agent("emit(res(c.health()))")
    log("client -> GET /health: %s %s" % (health["status"], health["body"]))
    assert health["status"] == 200, health
