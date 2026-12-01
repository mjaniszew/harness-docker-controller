# P4 RED tests: plan §6 P4 matrix rows 1-4 (IMPLEMENTATION-PLAN.md FINAL-v3).
#
# Target module (WP4 delivers client/dockerctl_client.py — a STANDALONE
# stdlib-only hardened client, copyable into the agent image on its own;
# it must NOT import the host-side dockerctl package):
#
#   from client.dockerctl_client import (
#       DockerCtlClient,
#       DockerCtlClientError,
#       ClientTimeoutError,
#       ClientResult,
#   )
#
# Seam/stub daemons only (plain stdlib http.server stubs on ephemeral
# 127.0.0.1 ports — NO real daemon); TLS/auth behavior of the daemon side is
# covered by the contract battery (tests/contract/test_client_lib.py); these
# unit rows pin the client-side resilience behaviors over plain http://
# base URLs (tests-only transport; deployment transport is https + ca.crt).
#
# Rows pinned here (plan table, §6 P4):
#   1 client_retries_transient_backoff — client fails on first 503;
#         GREEN = bounded retries with backoff, succeeds when the stub
#         daemon recovers; bounded means surface the error when retries
#         are exhausted (never unbounded); the one-403-after-recreate
#         denial from the plan §8 runbook line is absorbed by ONE bounded
#         retry ("client backoff absorbs it") while a persistent denial
#         stays surfaced.
#   2 client_timeout_deadline — per-request hard timeouts, never hangs;
#         GREEN = structured client error on deadline
#         (ClientTimeoutError, code "timeout"), including a per-request
#         override that narrows the constructor deadline.
#   3 client_degraded_mode_report — unreachable daemon yields a degraded
#         result object + actionable guidance text, never a raw exception.
#   4 client_token_swap_read — token content re-read each run after a
#         swap (plan §8.8): the content of the active `token` file is used
#         after the host-side atomic name/inode swap, without a client
#         restart and without caching the credential at init.

import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

MEMBER_TOKEN_A = "a" * 64
MEMBER_TOKEN_B = "b" * 64

DAEMON_BUSY_503 = {
    "error": {
        "code": "daemon_busy",
        "message": "total in-flight buffered bytes exhausted",
        "fields": {"retry_after_s": 1},
    }
}
SOURCE_NETWORK_DENIED_403 = {
    "error": {
        "code": "source_network_denied",
        "message": "request source is not inside an accepted network",
        "fields": {},
    }
}


# ---------------------------------------------------------------------------
# stdlib stub daemons (seam only: ephemeral port, plain HTTP, no real engine)
# ---------------------------------------------------------------------------


class _StubServer:
    """ThreadingHTTPServer wrapper recording per-request Authorization
    headers so rows 1 and 4 can assert what the daemon actually saw."""

    def __init__(self, handler_cls):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever)
        self.thread.daemon = True

    def start(self):
        self.thread.start()
        return self

    @property
    def base_url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _AuthRecordingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence per-request stderr noise
        pass

    def _auth_seen(self, server):
        auth = self.headers.get("Authorization", "")
        server.auth_seen.append(auth.split(" ", 1)[-1] if auth else None)

    def _send_json(self, status, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _FlakyHandler(_AuthRecordingHandler):
    """Row 1 stub: the first `failures` GETs to any /v1/* path answer 503
    daemon_busy, then the stub 'recovers' with 200 (jobs list)."""

    def do_GET(self):
        server = self.server  # _StubServer attrs live on the httpd object
        self._auth_seen(server)
        if server.failures > 0:
            server.failures -= 1
            server.served_503 += 1
            self._send_json(503, DAEMON_BUSY_503)
            return
        self._send_json(200, {"jobs": [{"job_id": "job-ok", "kind": "exec",
                                        "state": "running"}]})


class _DenyOnceHandler(_AuthRecordingHandler):
    """Row 1 (403-absorb branch): one 403 source_network_denied, then 200 —
    the recreate-cache-refresh shape from the plan §8 runbook line."""

    def do_GET(self):
        server = self.server
        self._auth_seen(server)
        if server.denied > 0:
            server.denied -= 1
            self._send_json(403, SOURCE_NETWORK_DENIED_403)
            return
        self._send_json(200, {"status": "ok"})


class _SlowHandler(_AuthRecordingHandler):
    """Row 2 stub: /slow blocks far beyond any test deadline; /fast blocks
    0.5 s (inside the constructor deadline but requires the per-request
    override to be distinct from it)."""

    def do_GET(self):
        server = self.server
        self._auth_seen(server)
        if self.path.startswith("/slow"):
            server.hang_event.wait(10.0)
            self._send_json(200, {"status": "ok"})
            return
        if self.path.startswith("/fast"):
            time.sleep(0.5)
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(200, {"status": "ok"})


def _make_client(server, **kwargs):
    from client.dockerctl_client import DockerCtlClient

    defaults = {
        "secrets_dir": None,
        "token": "token-" + ("x" * 60),
        "ca_file": None,
    }
    defaults.update(kwargs)
    return DockerCtlClient(server.base_url, **defaults)


@pytest.fixture()
def flaky_stub():
    server = _StubServer(_FlakyHandler).start()
    server.failures = 2
    server.served_503 = 0
    server.auth_seen = []
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def deny_once_stub():
    server = _StubServer(_DenyOnceHandler).start()
    server.denied = 1
    server.auth_seen = []
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture()
def slow_stub():
    server = _StubServer(_SlowHandler).start()
    server.hang_event = threading.Event()
    server.auth_seen = []
    try:
        yield server
    finally:
        server.hang_event.set()  # release any hung handler thread
        server.stop()


# ---------------------------------------------------------------------------
# Row 1 — client_retries_transient_backoff
# ---------------------------------------------------------------------------


def test_row1_client_retries_transient_backoff(flaky_stub):
    # Bounded retries with backoff: the client fails on the first 503 only
    # while retries remain available; when the stub daemon recovers the
    # same call succeeds (GREEN criterion).
    sleeps = []
    client = _make_client(
        flaky_stub, max_retries=3, backoff_s=0.01, backoff_max_s=0.05
    )
    client._sleep = sleeps.append  # record backoff sleeps instead of real time

    result = client.jobs()

    assert result.ok is True
    assert result.degraded is False
    assert result.status == 200
    assert result.body == {"jobs": [{"job_id": "job-ok", "kind": "exec",
                                     "state": "running"}]}
    # Bounded: 2 stubbed 503s consumed 2 retries; attempt 3 succeeded.
    assert result.attempts == 3
    assert flaky_stub.served_503 == 2
    # Backoff happened between attempts, exponential and bounded by
    # backoff_max_s (plan proof: "retries N times w/ backoff").
    assert len(sleeps) == 2
    assert sleeps[0] == pytest.approx(0.01)
    assert sleeps[1] == pytest.approx(0.02)
    assert max(sleeps) <= 0.05


def test_row1_client_retries_bounded_surface(flaky_stub):
    # Bounded means bounded: with retries disabled the first 503 is
    # surfaced immediately — structured error body, ok False, and a
    # non-degraded result (the daemon IS reachable and answered).
    client = _make_client(flaky_stub, max_retries=0)

    result = client.jobs()

    assert result.ok is False
    assert result.degraded is False
    assert result.status == 503
    assert result.error["code"] == "daemon_busy"
    assert result.body["error"]["code"] == "daemon_busy"
    assert isinstance(result.guidance, str)


def test_row1_client_absorbs_one_403_after_recreate(deny_once_stub):
    # Plan §8 runbook line: "the first request after a health-checked
    # recreate may see one 403 source_network_denied while the cache
    # refreshes — do not misread as an outage; client backoff absorbs it."
    sleeps = []
    client = _make_client(
        deny_once_stub, max_retries=0, backoff_s=0.01, backoff_max_s=0.05
    )
    client._sleep = sleeps.append

    result = client.health()

    assert result.ok is True
    assert result.status == 200
    assert result.attempts == 2  # the 403 absorbed by exactly ONE retry
    assert len(sleeps) == 1


def test_row1_client_surfaces_persistent_403(deny_once_stub):
    # A persistent denial is never masked by the absorb behavior.
    deny_once_stub.denied = 5  # every attempt denied
    client = _make_client(
        deny_once_stub, max_retries=3, backoff_s=0.01, backoff_max_s=0.05
    )
    client._sleep = lambda _s: None

    result = client.health()

    assert result.ok is False
    assert result.degraded is False
    assert result.status == 403
    assert result.error["code"] == "source_network_denied"


# ---------------------------------------------------------------------------
# Row 2 — client_timeout_deadline
# ---------------------------------------------------------------------------


def test_row2_client_timeout_deadline(slow_stub):
    # Per-request hard timeout: a wedged endpoint can never hang the
    # caller; the deadline raises a STRUCTURED client error (code
    # "timeout"), not a raw socket exception.
    from client.dockerctl_client import ClientTimeoutError

    client = _make_client(
        slow_stub, timeout_s=1.0, max_retries=1, backoff_s=0.01
    )

    start = time.monotonic()
    with pytest.raises(ClientTimeoutError) as excinfo:
        client.request("GET", "/slow")
    elapsed = time.monotonic() - start

    # Structured shape (not a bare OSError), and the constructor deadline
    # was honored (10 s would have waited for the 10 s hang; 1 retry +
    # short per-attempt deadline finishes far below it).
    assert excinfo.value.code == "timeout"
    assert isinstance(excinfo.value.message, str) and excinfo.value.message
    assert elapsed < 5.0  # hard-bound proof: no hang

    # Per-request override narrows the deadline without touching the
    # constructor value.
    start = time.monotonic()
    with pytest.raises(ClientTimeoutError):
        client.request("GET", "/slow", timeout_s=0.2)
    short = time.monotonic() - start
    assert short < 2.0

    # A call INSIDE the deadline still succeeds.
    ok = client.request("GET", "/fast")
    assert ok.ok is True
    assert ok.status == 200


# ---------------------------------------------------------------------------
# Row 3 — client_degraded_mode_report
# ---------------------------------------------------------------------------


def _free_unbound_port():
    # Reserve a port, release it, and never listen on it: connection-refused
    # territory (unreachable-daemon shape for row 3).
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return port


def test_row3_client_degraded_mode_report():
    port = _free_unbound_port()
    base = "http://127.0.0.1:%d" % port
    from client.dockerctl_client import DockerCtlClient

    # Construct on an explicit base URL without needing a stub server
    # (RED-side mechanical fix: the helper evaluated `server.base_url`
    # on server=None before kwargs could supply the override).
    client = DockerCtlClient(
        base, secrets_dir=None, token="token-" + "x" * 60, ca_file=None,
        max_retries=2, backoff_s=0.01, backoff_max_s=0.02
    )

    # Never raises: unreachable daemon -> degraded result object.
    result = client.health()

    assert result.ok is False
    assert result.degraded is True
    assert result.status is None
    assert isinstance(result.error, dict) and result.error["code"]
    assert isinstance(result.attempts, int) and result.attempts >= 1

    # Actionable guidance text, including the one-403-after-recreate note
    # from the plan §8 runbook line (required by the P4 files list).
    guidance = result.guidance
    assert isinstance(guidance, str) and len(guidance) > 40
    lowered = guidance.lower()
    assert "403" in lowered and "source_network_denied" in lowered
    assert "recreate" in lowered
    assert "not an outage" in lowered or "no outage" in lowered

    # Same degrade path on an operation endpoint.
    result2 = client.jobs()
    assert result2.degraded is True
    assert result2.ok is False


# ---------------------------------------------------------------------------
# Row 4 — client_token_swap_read (plan §8.8)
# ---------------------------------------------------------------------------


@pytest.fixture()
def auth_stub():
    server = _StubServer(_AuthRecordingHandler).start()
    server.auth_seen = []

    def do_GET(handler_self):
        handler_self._auth_seen(server)
        handler_self._send_json(200, {"status": "ok"})

    server.handler_ok = do_GET
    _AuthRecordingHandler.do_GET = do_GET
    try:
        yield server
    finally:
        del _AuthRecordingHandler.do_GET
        server.stop()


def test_row4_client_token_swap_read(tmp_path, auth_stub):
    # Rotation mechanics (plan §8.8): the host swaps the content of the
    # active `token` file atomically (new inode, same name) inside the
    # read-only secrets dir; the client must use the CONTENT of the active
    # `token` file on every run (no credential pinning at init).
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    token_path = secrets_dir / "token"
    token_path.write_text(MEMBER_TOKEN_A + "\n", encoding="utf-8")
    (secrets_dir / "ca.crt").write_text("ca-placeholder\n", encoding="utf-8")

    from client.dockerctl_client import DockerCtlClient

    client = DockerCtlClient(auth_stub.base_url, secrets_dir=str(secrets_dir))

    result_a = client.health()
    assert result_a.ok is True
    assert auth_stub.auth_seen[-1] == MEMBER_TOKEN_A

    # Host-side rotation: atomic replace with brand-new inode + content.
    old_inode = os.stat(str(token_path)).st_ino
    new_path = secrets_dir / "token.rotating"
    new_path.write_text(MEMBER_TOKEN_B + "\n", encoding="utf-8")
    os.replace(str(new_path), str(token_path))
    assert os.stat(str(token_path)).st_ino != old_inode

    result_b = client.health()
    assert result_b.ok is True
    assert auth_stub.auth_seen[-1] == MEMBER_TOKEN_B
    assert auth_stub.auth_seen[-1] != MEMBER_TOKEN_A
