"""RV-22: stream and follow responses were fully buffered and unbounded.

Correct behaviour (task 06): /v1/exec/{id}/stream and logs follow are
written with chunked transfer encoding as events arrive (first chunk before
the job exits), and concurrent streams are capped by [limits] max_streams
(429 too_many_streams beyond it).
"""

import http.client
import json
import shutil
import ssl
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from _rv_helpers import call, ctx, err_code, make_api


@pytest.fixture
def cert(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not available")
    crt, key = tmp_path / "s.crt", tmp_path / "s.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(key), "-out", str(crt), "-days", "1",
                    "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)
    return str(crt), str(key)


def _live(cert, serve):
    from dockerctl.dockerctl import Daemon

    d = Daemon.__new__(Daemon)
    d._cfg = SimpleNamespace(
        server=SimpleNamespace(listen_port=0, cert_file=cert[0], key_file=cert[1]),
        networks=SimpleNamespace(cache_refresh_s=3600), auth=SimpleNamespace(reload_s=3600))
    d._peer_override_header = None
    d._test_seams = False
    d._stop_event = threading.Event()
    d._servers = []
    d._listeners = ["127.0.0.1"]
    d._audit = SimpleNamespace(log=lambda *a, **k: None, request=lambda *a, **k: None)
    d._middleware = SimpleNamespace(serve=serve, source_allowed=lambda ctx: True)
    d._store = SimpleNamespace(reload=lambda: None)
    d._api = None
    d._reconciler = None
    threading.Thread(target=d.start, daemon=True).start()
    end = time.monotonic() + 5
    while not d._servers and time.monotonic() < end:
        time.sleep(0.02)
    assert d._servers
    return d, d._servers[0].server_address[1]


def test_stream_chunks_arrive_before_the_job_ends(cert):
    from dockerctl.middleware import Response

    def slow():
        yield json.dumps({"seq": 1, "stream": "stdout", "data": "first"}) + "\n"
        time.sleep(1.5)
        yield json.dumps({"exit_code": 0, "duration_ms": 1500}) + "\n"

    d, port = _live(cert, lambda ctx: Response(200, stream=slow(),
                                               headers={"Content-Type": "application/x-ndjson"}))
    try:
        tls = ssl.create_default_context()
        tls.check_hostname = False
        tls.verify_mode = ssl.CERT_NONE
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=tls, timeout=5)
        t0 = time.monotonic()
        conn.request("GET", "/v1/exec/x/stream")
        resp = conn.getresponse()
        assert resp.getheader("Transfer-Encoding") == "chunked"
        first = resp.readline()
        first_at = time.monotonic() - t0
        rest = resp.read()
        assert b"first" in first and first_at < 1.0, (first, first_at)
        assert b"exit_code" in rest
    finally:
        d.stop()


def _handle_with_late_output():
    from dockerctl.api import _RunHandle

    handle = _RunHandle(4096)

    def later():
        time.sleep(0.6)
        handle.append("late-line\n")
        handle.finish(0)

    threading.Thread(target=later, daemon=True).start()
    return handle


def test_api_stream_is_incremental_generator(tmp_path):
    api = make_api(tmp_path, follow_timeout_s=3, ring_buffer_bytes=4096,
                   total_buffered_bytes=1 << 20)
    api._register_job("j1", "run", "running", "x", "config:" + "a" * 64)
    api._handles["j1"] = _handle_with_late_output()
    status, _b, resp = call(api, ctx("/v1/exec/j1/stream", method="GET"))
    assert status == 200 and getattr(resp, "stream", None) is not None
    t0 = time.monotonic()
    chunks = []
    for chunk in resp.stream:
        chunks.append((round(time.monotonic() - t0, 2), chunk))
    text = "".join(c for _t, c in chunks)
    assert "late-line" in text and '"exit_code": 0' in text.replace('":0', '": 0'), text


def test_max_streams_cap_is_429(tmp_path):
    api = make_api(tmp_path, follow_timeout_s=3, max_streams=1, ring_buffer_bytes=4096,
                   total_buffered_bytes=1 << 20)
    for jid in ("j1", "j2"):
        api._register_job(jid, "run", "running", "x", "config:" + "a" * 64)
        api._handles[jid] = _handle_with_late_output()
    status, _b, first = call(api, ctx("/v1/exec/j1/stream", method="GET"))
    assert status == 200
    status, body, _ = call(api, ctx("/v1/exec/j2/stream", method="GET"))
    assert (status, err_code(body)) == (429, "too_many_streams"), body
    "".join(first.stream)  # drain -> slot released
    status, _b, again = call(api, ctx("/v1/exec/j2/stream", method="GET"))
    assert status == 200
    "".join(again.stream)
