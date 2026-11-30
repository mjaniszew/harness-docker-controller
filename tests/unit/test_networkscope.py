import json
import types

import pytest

ACCEPT_NET = "bob-the-agent-network"

NET_PAYLOAD = {
    "Name": ACCEPT_NET,
    "IPAM": {"Config": [{"Subnet": "172.18.0.0/16", "Gateway": "172.18.0.1"}]},
    "Containers": {
        "ctr-agent-1": {"Name": "bob-the-agent", "IPv4Address": "172.18.0.5/16"}
    },
}

TARGET_PAYLOADS = {
    "bob-the-agent": {
        "NetworkSettings": {
            "Networks": {ACCEPT_NET: {"IPAddress": "172.18.0.5"}, "other-bridge": {}}
        }
    },
    "searxng": {"NetworkSettings": {"Networks": {"wide-bridge": {}}}},
}


def make_networks_cfg(accept_from=(ACCEPT_NET,), operable=(ACCEPT_NET,)):
    return types.SimpleNamespace(
        accept_from=list(accept_from),
        operable=list(operable),
        cache_refresh_s=1,
        refresh_on_miss=True,
    )


def make_runner(nets, targets, fail=False):
    def runner(argv):
        if fail:
            return (1, "Error response from daemon")
        if argv[0:2] == ["network", "inspect"]:
            name = argv[-1]
            if name not in nets:
                return (1, "no such network: " + name)
            return (0, json.dumps([nets[name]]))
        if argv[0] == "inspect":
            target = argv[-1]
            if target not in targets:
                return (1, "no such object: " + target)
            return (0, json.dumps([targets[target]]))
        return (1, "unsupported argv: " + repr(argv))

    return runner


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
            accept_from=[ACCEPT_NET],
            operable=[ACCEPT_NET],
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


class StubAuth:
    def __init__(self):
        self.calls = []

    def authenticate(self, bearer):
        self.calls.append(bearer)
        return None


class RecordingAudit:
    def __init__(self):
        self.records = []
        self.logs = []

    def request(self, record):
        self.records.append(dict(record))

    def log(self, level, event, **fields):
        self.logs.append((level, event, fields))


class RaisingScope:
    def refresh_accept(self):
        raise _build_failed()

    def resolve_peer(self, ip):
        raise _build_failed()

    def gateways(self):
        return []

    def derive_listeners(self):
        raise _build_failed()

    def resolve_target_networks(self, container_name):
        raise _build_failed()

    def is_operable(self, networks):
        return False


def _build_failed():
    from dockerctl.networkscope import NetworkInspectFailed

    return NetworkInspectFailed("docker network inspect failed")


def make_ctx(peer_ip="10.77.0.9"):
    from dockerctl.middleware import RequestContext

    ctx = RequestContext()
    ctx.method = "GET"
    ctx.path = "/v1/version"
    ctx.headers = {}
    ctx.peer_ip = peer_ip
    ctx.bearer = None
    ctx.query = {}
    ctx.body = None
    return ctx


def test_per_op_scope_check_allows_operable():
    from dockerctl.networkscope import NetworkScope

    scope = NetworkScope(
        make_networks_cfg(), runner=make_runner({ACCEPT_NET: NET_PAYLOAD}, TARGET_PAYLOADS)
    )
    networks = scope.resolve_target_networks("bob-the-agent")
    assert networks == {ACCEPT_NET, "other-bridge"}
    assert scope.is_operable(networks) is True

    scope.refresh_accept()
    assert scope.gateways() == ["172.18.0.1"]
    assert scope.derive_listeners() == ["172.18.0.1"]
    assert scope.resolve_peer("172.18.0.5") == (ACCEPT_NET, "ctr-agent-1", "bob-the-agent")


def test_per_op_scope_check_rejects_outside_operable():
    from dockerctl.networkscope import NetworkScope

    scope = NetworkScope(
        make_networks_cfg(), runner=make_runner({ACCEPT_NET: NET_PAYLOAD}, TARGET_PAYLOADS)
    )
    networks = scope.resolve_target_networks("searxng")
    assert networks == {"wide-bridge"}
    assert scope.is_operable(networks) is False


def test_inspect_failure_fails_closed():
    from dockerctl.middleware import Middleware
    from dockerctl.networkscope import NetworkInspectFailed, NetworkScope

    scope = NetworkScope(make_networks_cfg(), runner=make_runner({}, {}, fail=True))
    with pytest.raises(NetworkInspectFailed):
        scope.resolve_target_networks("bob-the-agent")
    with pytest.raises(NetworkInspectFailed):
        scope.refresh_accept()

    audit = RecordingAudit()
    auth = StubAuth()
    mw = Middleware(make_cfg(), RaisingScope(), auth, audit)
    resp = mw.serve(make_ctx(peer_ip="10.77.0.9"))

    assert resp.status == 503
    assert set(resp.json) == {"error"}
    assert set(resp.json["error"]) == {"code", "message", "fields"}
    assert resp.json["error"]["code"] == "network_inspect_failed"
    assert len(audit.records) == 1
    rec = audit.records[0]
    assert rec["outcome"] == "network_inspect_failed"
    assert rec["peer_ip"] == "10.77.0.9"
    assert auth.calls == []
