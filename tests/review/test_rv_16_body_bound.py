"""RV-16: the request body is read without a size bound, before the network
gate and auth.

Correct behaviour: a huge Content-Length is answered with 413 and less than
1 MiB is read from the socket.
"""

import http.client
import io
from types import SimpleNamespace

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-16: unbounded request body read pre-auth -> docs/tasks/06-runtime-robustness.md",
)


class CountingReader:
    def __init__(self):
        self.requested = 0

    def read(self, n=-1):
        self.requested += (n if n and n > 0 else 1 << 30)
        return b"{}"[: max(0, min(n, 2))] if n and n > 0 else b""

    def readline(self, *a):
        return b""


@XF
def test_huge_content_length_rejected_413_without_reading(monkeypatch):
    from dockerctl.dockerctl import _RequestHandler
    from dockerctl.middleware import Response

    h = _RequestHandler.__new__(_RequestHandler)
    msg = http.client.HTTPMessage()
    msg["Content-Length"] = str(1 << 30)
    msg["Content-Type"] = "application/json"
    h.headers = msg
    h.command = "POST"
    h.path = "/v1/exec"
    h.request_version = "HTTP/1.1"
    h.requestline = "POST /v1/exec HTTP/1.1"
    h.client_address = ("172.18.0.5", 40000)
    h.rfile = CountingReader()
    h.wfile = io.BytesIO()
    h.close_connection = True
    h.server = SimpleNamespace(
        contract_mode=False,
        middleware=SimpleNamespace(serve=lambda ctx: Response(202, {"job_id": "x"})),
        audit=SimpleNamespace(log=lambda *a, **k: None, request=lambda *a, **k: None),
    )
    written = []
    h._write = lambda resp: written.append(resp.status)
    h._dispatch()
    statuses = written + ([413] if b" 413 " in h.wfile.getvalue() else [])
    assert 413 in statuses, "no 413 (got %r)" % (statuses,)
    assert h.rfile.requested < (1 << 20), "read %d bytes of body" % h.rfile.requested
