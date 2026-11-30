import hashlib
import types

import pytest


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def make_cfg():
    return types.SimpleNamespace(
        server=types.SimpleNamespace(
            listen_port=8443,
            allow_loopback=False,
            state_dir="/var/lib/dockerctl",
            cert_file="/var/lib/dockerctl/server.crt",
            key_file="/var/lib/dockerctl/server.key",
        ),
        networks=types.SimpleNamespace(
            accept_from=["testnet"],
            operable=["testnet"],
            cache_refresh_s=15,
            refresh_on_miss=True,
        ),
        auth=types.SimpleNamespace(
            keys=["present-key"],
            keys_file=None,
            boot_fail_closed=True,
            token_dir="/var/lib/dockerctl/tokens",
        ),
        limits=types.SimpleNamespace(
            exec_start_per_min=30,
            concurrent_execs=4,
            compose_ops_per_min=2,
            control_ops_per_min=60,
            ring_buffer_bytes=5242880,
            total_buffered_bytes=33554432,
            logs_tail_default=200,
            logs_tail_max=1000,
            follow_timeout_s=60,
        ),
        containers={},
    )


class FakeScope:
    def __init__(self, members=None):
        self.members = dict(members or {})
        self.refresh_calls = 0
        self.resolve_calls = 0

    def resolve_peer(self, ip):
        self.resolve_calls += 1
        if ip in self.members:
            return self.members[ip]
        if self.refresh_calls == 0:
            self.refresh_accept()
        return self.members.get(ip)

    def refresh_accept(self):
        self.refresh_calls += 1

    def gateways(self):
        return ["172.18.0.1"]

    def derive_listeners(self):
        return ["172.18.0.1"]

    def resolve_target_networks(self, container_name):
        return {"testnet"}

    def is_operable(self, networks):
        return "testnet" in set(networks)


class AuthFake:
    def __init__(self, identities=None):
        self.identities = dict(identities or {})
        self.calls = []

    def authenticate(self, bearer):
        self.calls.append(bearer)
        return self.identities.get(bearer)


class RecordingAudit:
    def __init__(self):
        self.records = []
        self.logs = []

    def request(self, record):
        self.records.append(dict(record))

    def log(self, level, event, **fields):
        self.logs.append((level, event, fields))


def make_ctx(peer_ip, path="/v1/version", bearer=None, headers=None):
    from dockerctl.middleware import RequestContext

    ctx = RequestContext()
    ctx.method = "GET"
    ctx.path = path
    ctx.headers = dict(headers or {})
    ctx.peer_ip = peer_ip
    ctx.bearer = bearer
    ctx.query = {}
    ctx.body = None
    return ctx


REQUIRED_AUDIT_FIELDS = {
    "ts",
    "peer_ip",
    "source_network",
    "identity_source",
    "identity",
    "endpoint",
    "method",
    "outcome",
    "error_code",
}


def test_source_network_gate_rejects_unknown_ip():
    from dockerctl.middleware import Middleware

    audit = RecordingAudit()
    auth = AuthFake({})
    scope = FakeScope(members={})
    mw = Middleware(make_cfg(), scope, auth, audit, version="0.1.0")

    resp = mw.serve(make_ctx("10.9.9.9"))

    assert resp.status == 403
    assert set(resp.json) == {"error"}
    assert set(resp.json["error"]) == {"code", "message", "fields"}
    assert resp.json["error"]["code"] == "source_network_denied"
    assert len(audit.records) == 1
    rec = audit.records[0]
    assert rec["outcome"] == "source_network_violation"
    assert rec["peer_ip"] == "10.9.9.9"
    assert auth.calls == []
    assert scope.refresh_calls == 1
    assert scope.resolve_calls == 2


def test_source_network_gate_rejects_outside_accept_from():
    from dockerctl.middleware import Middleware

    audit = RecordingAudit()
    auth = AuthFake({})
    scope = FakeScope(members={})
    mw = Middleware(make_cfg(), scope, auth, audit, version="0.1.0")

    resp = mw.serve(make_ctx("172.30.0.7"))

    assert resp.status == 403
    assert resp.json["error"]["code"] == "source_network_denied"
    assert len(audit.records) == 1
    rec = audit.records[0]
    assert rec["outcome"] == "source_network_violation"
    assert rec["peer_ip"] == "172.30.0.7"
    assert auth.calls == []


def test_source_network_gate_passes_member():
    from dockerctl.middleware import Middleware

    identity = "config:" + sha("s3cr3t")
    scope = FakeScope(members={"172.18.0.5": ("testnet", "abc123", "bob-the-agent")})

    audit_missing = RecordingAudit()
    auth_missing = AuthFake({"s3cr3t": identity})
    mw_missing = Middleware(make_cfg(), scope, auth_missing, audit_missing, version="0.1.0")
    resp_missing = mw_missing.serve(make_ctx("172.18.0.5", bearer=None))

    assert resp_missing.status == 401
    assert set(resp_missing.json) == {"error"}
    assert resp_missing.json["error"]["code"] == "unauthorized"
    assert auth_missing.calls == [None]
    assert len(audit_missing.records) == 1
    rec_missing = audit_missing.records[0]
    assert rec_missing["outcome"] == "unauthorized"
    assert rec_missing["identity"] is None
    assert rec_missing["identity_source"] is None

    audit = RecordingAudit()
    auth = AuthFake({"s3cr3t": identity})
    mw = Middleware(make_cfg(), scope, auth, audit, version="0.1.0")
    resp = mw.serve(make_ctx("172.18.0.5", bearer="s3cr3t"))

    assert resp.status == 200
    assert resp.json == {"version": "0.1.0", "api": "1"}
    assert len(audit.records) == 1
    rec = audit.records[0]
    assert rec["identity"] == identity
    assert rec["identity_source"] == "config"
    assert rec["outcome"] == "ok"
    assert rec["peer_ip"] == "172.18.0.5"
    assert rec["source_network"] == "testnet"
    assert rec["endpoint"] == "/v1/version"
    assert rec["method"] == "GET"
    assert REQUIRED_AUDIT_FIELDS <= set(rec)


def test_xff_headers_ignored_both_directions():
    # P1 review row 17 / plan row 17 `xff_headers_ignored`: spoofed
    # X-Forwarded-For / X-Real-IP must have no effect on any gate outcome.
    # Gate identity comes from the socket seam (ctx.peer_ip), never headers.
    from dockerctl.middleware import Middleware

    identity = "config:" + sha("s3cr3t")
    scope = FakeScope(members={"172.18.0.5": ("testnet", "abc123", "bob-the-agent")})
    audit = RecordingAudit()
    auth = AuthFake({"s3cr3t": identity})
    mw = Middleware(make_cfg(), scope, auth, audit, version="0.1.0")

    # Direction A: off-network peer spoofs member headers to gain access
    # (default allow_loopback=False).
    spoofed_in = {
        "X-Forwarded-For": "172.18.0.5",
        "X-Real-IP": "172.18.0.5",
    }
    resp = mw.serve(make_ctx("10.77.0.9", bearer=None, headers=spoofed_in))

    assert resp.status == 403
    assert resp.json["error"]["code"] == "source_network_denied"
    assert len(audit.records) == 1
    assert audit.records[0]["outcome"] == "source_network_violation"
    assert audit.records[0]["peer_ip"] == "10.77.0.9"  # socket seam, not the header
    assert auth.calls == []  # gate precedes auth; XFF never reached auth

    # Control request WITHOUT the spoof headers: identical outcome -> the
    # header provably had no effect.
    resp_ok = mw.serve(make_ctx("10.77.0.9", bearer=None))

    assert resp_ok.status == resp.status
    assert resp_ok.json["error"]["code"] == resp.json["error"]["code"]
    assert len(audit.records) == 2
    assert audit.records[1]["outcome"] == audit.records[0]["outcome"]
    assert audit.records[1]["peer_ip"] == "10.77.0.9"

    # Direction B: member peer spoofs off-network headers to escape the gate.
    spoofed_out = {
        "X-Forwarded-For": "10.77.0.9",
        "X-Real-IP": "10.77.0.9",
    }
    resp_b = mw.serve(make_ctx("172.18.0.5", bearer="s3cr3t", headers=spoofed_out))

    assert resp_b.status == 200
    assert resp_b.json == {"version": "0.1.0", "api": "1"}
    assert len(audit.records) == 3
    assert audit.records[2]["peer_ip"] == "172.18.0.5"
    assert audit.records[2]["identity_source"] == "config"

    # Member peer, no bearer, spoofed off-network headers: still 401 (not
    # 403) -> the XFF header did NOT push the real member IP out of the gate.
    resp_b2 = mw.serve(make_ctx("172.18.0.5", bearer=None, headers=spoofed_out))

    assert resp_b2.status == 401
    assert resp_b2.json["error"]["code"] == "unauthorized"
    assert len(audit.records) == 4
    assert audit.records[3]["outcome"] == "unauthorized"
    assert audit.records[3]["peer_ip"] == "172.18.0.5"


def test_host_loopback_denied_by_default_and_flips_with_explicit_allow():
    # P1 review row 19 / plan row 19 `host_loopback_denied_by_default`:
    # loopback peers are denied by default; explicit allow_loopback=true
    # flips them through the source-network gate (401/200, not 403).
    from dockerctl.middleware import Middleware

    audit = RecordingAudit()
    auth = AuthFake({})
    scope = FakeScope(members={})
    mw = Middleware(make_cfg(), scope, auth, audit, version="0.1.0")

    resp4 = mw.serve(make_ctx("127.0.0.1"))
    assert resp4.status == 403
    assert resp4.json["error"]["code"] == "source_network_denied"
    assert len(audit.records) == 1
    assert audit.records[0]["outcome"] == "source_network_violation"
    assert auth.calls == []

    resp6 = mw.serve(make_ctx("::1"))
    assert resp6.status == 403
    assert resp6.json["error"]["code"] == "source_network_denied"
    assert len(audit.records) == 2
    assert audit.records[1]["outcome"] == "source_network_violation"

    # Flipped cfg: explicit allow_loopback=true.
    cfg2 = make_cfg()
    cfg2.server.allow_loopback = True
    identity = "config:" + sha("s3crefl")
    audit2 = RecordingAudit()
    auth2 = AuthFake({"s3crefl": identity})
    mw2 = Middleware(cfg2, FakeScope(members={}), auth2, audit2, version="0.1.0")

    resp_flipped = mw2.serve(make_ctx("127.0.0.1", bearer=None))
    assert resp_flipped.status == 401  # not 403: gate let the loopback peer to auth
    assert resp_flipped.json["error"]["code"] == "unauthorized"
    assert len(audit2.records) == 1
    assert audit2.records[0]["source_network"] == "loopback"
    assert audit2.records[0]["outcome"] == "unauthorized"
    assert audit2.records[0]["identity_source"] is None

    resp_auth = mw2.serve(make_ctx("127.0.0.1", bearer="s3crefl"))
    assert resp_auth.status == 200
    assert resp_auth.json == {"version": "0.1.0", "api": "1"}
    assert len(audit2.records) == 2
    assert audit2.records[1]["source_network"] == "loopback"
    assert audit2.records[1]["identity_source"] == "config"
    assert audit2.records[1]["identity"] == identity

    # The knob does not open the gate to everyone: non-loopback stays gated.
    resp_other = mw2.serve(make_ctx("10.77.0.9", bearer=None))
    assert resp_other.status == 403
    assert resp_other.json["error"]["code"] == "source_network_denied"
    assert len(audit2.records) == 3
    assert audit2.records[2]["outcome"] == "source_network_violation"
