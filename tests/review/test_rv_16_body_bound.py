"""RV-16: the request body is read without a size bound, before the network
gate and auth.

Correct behaviour: a huge Content-Length is answered with 413 and less than
1 MiB is read from the socket.
"""

import http.client
import io
from types import SimpleNamespace

import pytest



class CountingReader:
    def __init__(self):
        self.requested = 0

    def read(self, n=-1):
        self.requested += (n if n and n > 0 else 1 << 30)
        return b"{}"[: max(0, min(n, 2))] if n and n > 0 else b""

    def readline(self, *a):
        return b""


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


def _handler(content_length, peer="172.18.0.5", allowed=True):
    from dockerctl.dockerctl import _RequestHandler
    from dockerctl.middleware import Response

    h = _RequestHandler.__new__(_RequestHandler)
    msg = http.client.HTTPMessage()
    msg["Content-Length"] = str(content_length)
    h.headers = msg
    h.command = "POST"
    h.path = "/v1/exec"
    h.request_version = "HTTP/1.1"
    h.requestline = "POST /v1/exec HTTP/1.1"
    h.client_address = (peer, 40000)
    h.rfile = CountingReader()
    h.wfile = io.BytesIO()
    h.close_connection = False
    served = []

    def serve(ctx):
        served.append(ctx.body)
        if not allowed:
            return Response(403, {"error": {"code": "source_network_denied", "message": "x", "fields": {}}})
        return Response(202, {"job_id": "x"})

    h.server = SimpleNamespace(
        middleware=SimpleNamespace(serve=serve, source_allowed=lambda ctx: allowed),
        audit=SimpleNamespace(log=lambda *a, **k: None, request=lambda *a, **k: None),
        max_body_bytes=1 << 20,
    )
    written = []
    h._write = lambda resp: written.append((resp.status, (resp.json or {})))
    return h, written, served


def test_malformed_content_length_is_400():
    h, written, served = _handler("12abc")
    h._dispatch()
    assert written and written[0][0] == 400, written
    assert h.rfile.requested == 0 and served == []


def test_non_member_peer_gets_403_before_any_body_read():
    h, written, served = _handler(500, allowed=False)
    h._dispatch()
    assert written and written[0][0] == 403, written
    assert h.rfile.requested == 0, "body read before the source gate"
    assert served == [None]


def test_body_too_large_code_and_connection_closed():
    h, written, served = _handler((1 << 20) + 1)
    h._dispatch()
    assert written[0][0] == 413 and written[0][1]["error"]["code"] == "body_too_large", written
    assert h.close_connection is True and served == []


def test_server_limits_are_config_keys(tmp_path):
    from dockerctl.config import load_config

    ini = tmp_path / "d.ini"
    ini.write_text("[server]\nlisten_port = 8443\nhandshake_timeout_s = 7\nmax_body_bytes = 2048\n"
                   "max_connections = 9\n\n[networks]\naccept_from = t\noperable = t\n\n[auth]\n\n"
                   "[limits]\nmax_streams = 3\n")
    cfg = load_config(str(ini))
    assert (cfg.server.handshake_timeout_s, cfg.server.max_body_bytes, cfg.server.max_connections,
            cfg.limits.max_streams) == (7, 2048, 9, 3)
    defaults = tmp_path / "e.ini"
    defaults.write_text("[server]\nlisten_port = 8443\n\n[networks]\naccept_from = t\noperable = t\n\n"
                        "[auth]\n\n[limits]\n")
    cfg = load_config(str(defaults))
    assert (cfg.server.handshake_timeout_s, cfg.server.max_body_bytes, cfg.server.max_connections,
            cfg.limits.max_streams) == (10, 1 << 20, 64, 16)
