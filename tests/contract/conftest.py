import json
import os
import pathlib
import secrets
import subprocess
import sys
import tempfile
import types

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import fake_daemon as fake_daemon_mod

BASE_URL = "https://127.0.0.1:8444"


@pytest.fixture(scope="session")
def contract_certs():
    d = pathlib.Path(tempfile.mkdtemp(prefix="dctl-contract-certs-"))

    def sh(*args):
        return subprocess.run(
            list(args), cwd=str(d), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode

    rcs = [
        sh(
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", "ca.key", "-out", "ca.crt", "-days", "2", "-nodes",
            "-subj", "/CN=dockerctl-test-ca",
            # OpenSSL 3.5 strict X.509 verification (enabled by default in
            # Python 3.13 ssl.create_default_context) rejects CAs without a
            # keyUsage extension; Debian's v3_ca profile omits it.
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ),
        sh(
            "openssl", "req", "-newkey", "rsa:2048",
            "-keyout", "server.key", "-out", "server.csr", "-nodes",
            "-subj", "/CN=127.0.0.1",
        ),
    ]
    (d / "san.cnf").write_text("subjectAltName=IP:127.0.0.1\n")
    rcs.append(
        sh(
            "openssl", "x509", "-req", "-in", "server.csr",
            "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "server.crt", "-days", "2", "-extfile", "san.cnf",
        )
    )
    if any(rc != 0 for rc in rcs):
        pytest.skip("openssl unavailable")
    return d


@pytest.fixture(scope="session")
def contract_env(contract_certs):
    certs_dir = contract_certs
    state_dir = pathlib.Path(tempfile.mkdtemp(prefix="dctl-contract-state-"))
    token = secrets.token_hex(32)
    # WP1 (additive): a second auth key -> a distinct limiter identity for
    # the exec-start burst test (rows 10/11), so it never poisons the
    # primary identity's bucket.
    token2 = secrets.token_hex(32)
    (state_dir / "tokens").mkdir()
    (state_dir / "tokens" / "token").write_text(token + "\n")
    ini_path = state_dir / "dockerctl-contract.ini"
    ini_path.write_text(
        "[server]\n"
        # task 06 (RV-16): the overflow rows POST a ~6 MiB exec argv on purpose
        "max_body_bytes = 16777216\n"
        "listen_port = 8444\n"
        "allow_loopback = true\n"
        f"state_dir = {state_dir}\n"
        f"cert_file = {certs_dir / 'server.crt'}\n"
        f"key_file = {certs_dir / 'server.key'}\n"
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
        f"       {token2}\n"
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
        # Item 2a (binding): 60 -> 2. The stream/logs terminal paths are
        # deadline-independent; 2 s only shortens the worst-case wait for
        # still-running jobs (rows 18-21/row 31 follow test stay green,
        # faster).
        "follow_timeout_s = 2\n"
        "\n"
        "[containers]\n"
        "bob-the-agent = ^bob-the-agent$\n"
        "onlynet-b = ^onlynet-b$\n"
        "ghost-svc = ^ghost-svc$\n"
    )
    net_state = state_dir / "fake-net-state.json"
    net_state.write_text(
        json.dumps(
            {
                "networks": {
                    "testnet": {
                        "gateway": "172.18.0.1",
                        "containers": {
                            "172.18.0.5": {"id": "ctr-agent", "name": "bob-the-agent"}
                        },
                    },
                    # WP1 (additive): a second network NOT under operable,
                    # with onlynet-b on it — drives the 403 scope_denied
                    # engine-side membership case of row 15.
                    "othernet": {
                        "gateway": "172.18.0.9",
                        "containers": {
                            "172.18.0.7": {"id": "ctr-only-b", "name": "onlynet-b"}
                        },
                    },
                },
                # Item 2b (binding): canned logs consumed by FakeNetRunner's
                # `logs` branch — row 30 shape tests and the row-31 follow
                # test pin this exact content.
                "logs": {
                    "bob-the-agent": ["log-line-1", "log-line-2", "log-line-3"]
                },
            }
        )
    )
    return types.SimpleNamespace(
        state_dir=str(state_dir),
        certs_dir=str(certs_dir),
        token=token,
        token2=token2,
        ini=str(ini_path),
        net_state=str(net_state),
        base_url=BASE_URL,
    )


@pytest.fixture(scope="module")
def fake_daemon(contract_env):
    runner = fake_daemon_mod.DaemonRunner(contract_env)
    try:
        yield runner
    finally:
        runner.stop()
