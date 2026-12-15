"""RV-15: the TLS handshake runs in the accept loop, so one idle TCP peer
stalls a listener before auth.

Correct behaviour: with an idle raw TCP connection open, a second TLS client
still gets ``GET /health`` answered within 2 s. Runs ``Daemon.start`` on
127.0.0.1 with a throwaway cert (skipped when ``openssl`` is missing); no
Docker involved.
"""

import http.client
import shutil
import socket
import ssl
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-15: TLS handshake in accept loop stalls listener -> docs/tasks/06-runtime-robustness.md",
)


@pytest.fixture
def cert(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not available")
    crt, key = tmp_path / "s.crt", tmp_path / "s.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(crt), "-days", "1",
                    "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)
    return str(crt), str(key)


@pytest.fixture
def daemon(cert):
    from dockerctl.dockerctl import Daemon
    from dockerctl.middleware import Response

    d = Daemon.__new__(Daemon)
    d._cfg = SimpleNamespace(
        server=SimpleNamespace(listen_port=0, cert_file=cert[0], key_file=cert[1]),
        networks=SimpleNamespace(cache_refresh_s=3600),
        auth=SimpleNamespace(reload_s=3600),  # task 08: [auth] reload_s
    )
    d._peer_override_header = None  # task 08: replaces the removed _contract flag
    d._test_seams = False
    d._stop_event = threading.Event()
    d._servers = []
    d._listeners = ["127.0.0.1"]
    d._audit = SimpleNamespace(log=lambda *a, **k: None, request=lambda *a, **k: None)
    d._middleware = SimpleNamespace(serve=lambda ctx: Response(200, {"status": "ok"}))
    d._store = SimpleNamespace(reload=lambda: None)
    d._api = None
    d._reconciler = None
    t = threading.Thread(target=d.start, daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while not d._servers and time.monotonic() < deadline:
        time.sleep(0.02)
    assert d._servers, "daemon did not bind"
    time.sleep(0.1)
    yield d, d._servers[0].server_address[1]
    d.stop()


@XF
def test_idle_peer_does_not_block_other_clients(daemon):
    _d, port = daemon
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        time.sleep(0.2)
        tls = ssl.create_default_context()
        tls.check_hostname = False
        tls.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=tls, timeout=2)
        try:
            conn.request("GET", "/health")
            status = conn.getresponse().status
        except (socket.timeout, TimeoutError, OSError) as exc:
            pytest.fail("listener stalled by idle TCP peer: %r" % (exc,))
        finally:
            conn.close()
        assert status == 200
    finally:
        idle.close()
