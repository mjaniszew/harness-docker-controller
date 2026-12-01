"""P3 contract-tier helpers: compose-mode daemon wrapper.

Launches a SECOND real contract-mode daemon instance (same fake-net seam,
separate state dir + port) with compose fixtures (compose.yaml + a
hostile-net compose file inside the pinned project dir). Exposes the
client, the executor-call probe, and the host-side approve channel.
"""

import base64
import contextlib
import json
import os
import pathlib
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
import types

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

COMPOSE_ENV = "DOCKERCTL_COMPOSE_STATE"      # daemon-side pinned project dir
CALLS_ENV = "DOCKERCTL_COMPOSE_CALLS"        # executor-call probe file
FAKE_NET = "DOCKERCTL_FAKE_NET"
FAKE_NET_STATE = "DOCKERCTL_FAKE_NET_STATE"

_BASE_URL = "https://127.0.0.1:8445"  # second daemon: distinct port


def _spawn_contract_daemon(repo_root, ini_path, env):
    from tests.contract.fake_daemon import spawn_daemon, wait_ready, terminate

    log = pathlib.Path(ini_path).parent / "compose-daemon.out"
    proc, outf = spawn_daemon(repo_root, ini_path, env, log)
    client = wait_ready(
        _BASE_URL, str(pathlib.Path(ini_path).parent / "ca" / "ca.crt"),
        proc, outf, log,
    )
    return proc, outf, client


@contextlib.contextmanager
def compose_daemon():
    """A dedicated contract-mode daemon with compose fixtures bound.

    Yields a ComposeHandle: .client (DaemonClient), .env (token etc.),
    .executor_calls() and .approve_intent(id) (the host-side helper
    channel wired through the daemon's gate store).
    """
    try:
        from dockerctl.gate import IntentStore
    except ImportError:
        raise

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="dctl-compose-daemon-"))
    import subprocess as sp

    # certs (session CA shape reused: openssl like conftest)
    ca = tmp / "ca"
    ca.mkdir()
    sh = lambda *a: sp.run(list(a), cwd=str(ca), stdout=sp.DEVNULL,
                           stderr=sp.DEVNULL).returncode
    rcs = [
        sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout",
           "ca.key", "-out", "ca.crt", "-days", "2", "-nodes",
           "-subj", "/CN=dockerctl-compose-test-ca",
           "-addext", "keyUsage=critical,keyCertSign,cRLSign"),
        sh("openssl", "req", "-newkey", "rsa:2048", "-keyout", "server.key",
           "-out", "server.csr", "-nodes", "-subj", "/CN=127.0.0.1"),
    ]
    (ca / "san.cnf").write_text("subjectAltName=IP:127.0.0.1\n")
    rcs.append(sh("openssl", "x509", "-req", "-in", "server.csr", "-CA",
                  "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out",
                  "server.crt", "-days", "2", "-extfile", "san.cnf"))
    if any(rc != 0 for rc in rcs):
        raise RuntimeError("openssl unavailable for compose contract daemon")

    token = secrets.token_hex(32)
    state_dir = tmp / "state"
    (state_dir / "tokens").mkdir(parents=True)
    (state_dir / "tokens" / "token").write_text(token + "\n")

    pinned = tmp / "bob-the-agent"
    pinned.mkdir()
    (pinned / "compose.yaml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: bob-the-agent:1.0.3\n"
        "    networks: [testnet]\n"
        "networks:\n"
        "  testnet: {external: true}\n"
    )
    (pinned / "override.yaml").write_text("services: {}\n")
    (pinned / "evil-net.yaml").write_text(
        "services:\n"
        "  agent:\n"
        "    image: bob-the-agent:1.0.3\n"
        "    networks: [hostile-net]\n"
        "networks:\n"
        "  hostile-net: {external: true}\n"
    )
    probe = state_dir / "compose-exec-calls.jsonl"
    probe.write_text("")
    ini = state_dir / "dockerctl-compose.ini"
    ini.write_text(
        "[server]\n"
        "listen_port = 8445\n"
        "allow_loopback = true\n"
        f"state_dir = {state_dir}\n"
        f"cert_file = {ca / 'server.crt'}\n"
        f"key_file = {ca / 'server.key'}\n"
        "\n"
        "[networks]\n"
        "accept_from = testnet\n"
        "operable = testnet\n"
        "cache_refresh_s = 1\n"
        "refresh_on_miss = true\n"
        "\n"
        "[auth]\n"
        "boot_fail_closed = true\n"
        f"keys = {token}\n"
        "\n"
        "[limits]\n"
        "exec_start_per_min = 30\n"
        "concurrent_execs = 4\n"
        "compose_ops_per_min = 2\n"
        "control_ops_per_min = 60\n"
        "ring_buffer_bytes = 5242880\n"
        "total_buffered_bytes = 33554432\n"
        "logs_tail_default = 200\n"
        "logs_tail_max = 1000\n"
        "follow_timeout_s = 2\n"
        "\n"
        "[containers]\n"
        "bob-the-agent = ^bob-the-agent$\n"
        "\n"
        "[compose]\n"
        f"pinned_project_dir = {pinned}\n"
        "compose_files = compose.yaml\n"
        "                override.yaml\n"
    )
    net_state = state_dir / "fake-net-state.json"
    net_state.write_text(json.dumps({
        "networks": {
            "testnet": {
                "gateway": "172.18.0.1",
                "containers": {
                    "172.18.0.5": {"id": "ctr-agent", "name": "bob-the-agent"}
                },
            },
            "othernet": {
                "gateway": "172.18.0.9",
                "containers": {
                    "172.18.0.7": {"id": "ctr-only-b", "name": "onlynet-b"}
                },
            },
        },
        "logs": {"bob-the-agent": ["log-line-1", "log-line-2", "log-line-3"]},
    }))

    env = dict(os.environ)
    env[FAKE_NET] = "1"
    env[FAKE_NET_STATE] = str(net_state)
    env[COMPOSE_ENV] = str(pinned)
    env[CALLS_ENV] = str(probe)

    from tests.contract.fake_daemon import spawn_daemon, wait_ready, terminate
    log = state_dir / "compose-daemon.out"
    proc, outf = spawn_daemon(REPO_ROOT, str(ini), env, log)
    try:
        client = wait_ready(
            _BASE_URL, str(ca / "ca.crt"), proc, outf, log
        )
    except BaseException:
        terminate(proc)
        if not outf.closed:
            outf.close()
        raise
    gate = IntentStore(str(state_dir / "confirm"))
    handle = ComposeHandle(
        client=client, token=token, gate=gate, probe=probe, log=log,
        proc=proc, outf=outf, terminate=terminate,
    )
    try:
        yield handle
    finally:
        terminate(proc)
        if not outf.closed:
            outf.close()


class ComposeHandle:
    """Test handle for the compose-mode contract daemon."""

    def __init__(self, client, token, gate, probe, log, proc, outf, terminate):
        self.client = client
        self.token = token
        self._gate = gate
        self._probe = pathlib.Path(probe)
        self.log = pathlib.Path(log)
        self._proc = proc
        self._outf = outf
        self._terminate = terminate

    # -- executor-call probe (zero-spawn-on-deny checks) --

    def executor_calls(self):
        try:
            return [
                json.loads(line)
                for line in self._probe.read_text().splitlines()
                if line.strip()
            ]
        except OSError:
            return []

    # -- host-side approve channel (mirrors confirm_helper.approve) --

    def approve_intent(self, intent_id):
        """The dockerctl-confirm approve path: writes the approval into the
        daemon-side gate store through the helper's daemon channel."""
        self._gate.approve(intent_id, now=time.monotonic())
        return 200
