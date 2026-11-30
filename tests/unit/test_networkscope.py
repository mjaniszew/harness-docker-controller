import json
import subprocess
import time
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


NET0 = "zero-gw-v4"
NET6 = "zero-gw-v6"

ZERO_GW_V4_PAYLOAD = {
    "Name": NET0,
    "IPAM": {"Config": [{"Subnet": "10.77.0.0/16", "Gateway": "0.0.0.0"}]},
    "Containers": {},
}

ZERO_GW_V6_PAYLOAD = {
    "Name": NET6,
    "IPAM": {"Config": [{"Subnet": "fc00::/64", "Gateway": "::"}]},
    "Containers": {},
}


def test_derive_listeners_refuses_all_zero_gateways():
    # P1 review row 18 / plan row 18 `listener_binds_gateways_only`:
    # unresolvable (all-zero) gateways must make derive_listeners() refuse
    # (NetworkInspectFailed); boot refuses-to-start on it. Review blocker:
    # derive_listeners() has no all-zero-gateway refusal today, so a listener
    # would derive from "0.0.0.0"/"::". gateways() stays raw-returning on
    # purpose — derive_listeners() (and boot) is the refuse point.
    from dockerctl.networkscope import NetworkInspectFailed, NetworkScope

    scope = NetworkScope(
        make_networks_cfg(accept_from=(NET0, NET6), operable=(NET0, NET6)),
        runner=make_runner(
            {NET0: ZERO_GW_V4_PAYLOAD, NET6: ZERO_GW_V6_PAYLOAD}, {}
        ),
    )

    scope.refresh_accept()  # inspect succeeds; zero gateways are "resolved"

    # Raw exposure documented: gateways() returns the raw IPAM values.
    assert scope.gateways() == ["0.0.0.0", "::"]

    with pytest.raises(NetworkInspectFailed):
        scope.derive_listeners()


# P1 review blocking item 2: TimeoutExpired/OSError -> NetworkInspectFailed
# (fail-closed typed failure, not generic 500). _default_runner today lets
# both escape unmapped. Each part is RED at HEAD and must map to
# NetworkInspectFailed once the fix lands.


def test_default_runner_maps_subprocess_failures_to_networkinspectfailed(
    monkeypatch, tmp_path
):
    from dockerctl import networkscope
    from dockerctl.networkscope import NetworkInspectFailed, _default_runner

    # Part 1: docker CLI hangs -> subprocess.TimeoutExpired -> mapped.
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["docker", "version"], timeout=10)

    monkeypatch.setattr(networkscope.subprocess, "run", fake_run)
    with pytest.raises(NetworkInspectFailed):
        _default_runner(["version"])

    # PROVEN RED-test bug (P1-fix round): Part 1 patches subprocess.run on
    # the shared module object, and monkeypatch only undoes it at teardown —
    # so Parts 2/3 would run the FAKE, not the real seam (observed: this
    # test "passed" in 0.06 s although the real sleeping stub returns
    # rc=127, which raises NOTHING and must fail Part 3 with DID NOT RAISE;
    # real run needs ~10 s). Undo the Part-1 patch so Parts 2/3 exercise
    # the REAL subprocess.run (never weakens any assertion).
    monkeypatch.undo()

    # Part 2: docker binary missing from PATH -> FileNotFoundError/OSError
    # -> mapped.
    empty_dir = tmp_path / "emptybin"
    empty_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_dir))
    assert not (empty_dir / "docker").exists()
    with pytest.raises(NetworkInspectFailed):
        _default_runner(["version"])

    # Part 3: real-process proof that subprocess.run itself enforces the
    # 10 s timeout and the failure gets mapped: a stub `docker` that sleeps
    # well past the timeout must surface as NetworkInspectFailed within
    # budget (timeouts enforced in-process by _default_runner, no wrapper).
    stub_dir = tmp_path / "slowbin"
    stub_dir.mkdir()
    stub = stub_dir / "docker"
    # PROVEN RED-test bug (P1-fix round): with PATH set to ONLY the stub
    # dir, `sleep` is not resolvable by the stub shell (observed rc=127,
    # "sleep: not found", in ~0.1 s — the stub never slept, so Part 3 never
    # exercised the real 10 s TimeoutExpired path; a previous run failed
    # with DID NOT RAISE). Use an absolute sleep path; semantics unchanged
    # (30 s ≫ 10 s; assertion untouched).
    stub.write_text("#!/bin/sh\nexec /bin/sleep 30\n")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(stub_dir))
    start = time.monotonic()
    with pytest.raises(NetworkInspectFailed):
        _default_runner(["version"])
    elapsed = time.monotonic() - start
    assert elapsed < 15


# P1 review rows 11/15: two accept_from networks must BOTH contribute gateways
# (deduped, order preserved) and their members must resolve; a non-member of
# both is still None.


NET_A = "multi-net-a"
NET_B = "multi-net-b"

MULTI_A_PAYLOAD = {
    "Name": NET_A,
    "IPAM": {"Config": [{"Subnet": "172.18.0.0/16", "Gateway": "172.18.0.1"}]},
    "Containers": {
        "ctr-a": {"Name": "nameA", "IPv4Address": "172.18.0.5/16"}
    },
}

MULTI_B_PAYLOAD = {
    "Name": NET_B,
    "IPAM": {"Config": [{"Subnet": "10.99.0.0/16", "Gateway": "10.99.0.1"}]},
    "Containers": {
        "ctr-b": {"Name": "nameB", "IPv4Address": "10.99.0.7/16"}
    },
}


def test_multi_network_membership_edges():
    from dockerctl.networkscope import NetworkScope

    scope = NetworkScope(
        make_networks_cfg(accept_from=(NET_A, NET_B), operable=(NET_A, NET_B)),
        runner=make_runner({NET_A: MULTI_A_PAYLOAD, NET_B: MULTI_B_PAYLOAD}, {}),
    )

    scope.refresh_accept()

    # Order preserved: accept_from order, not dict/resolution order.
    assert scope.gateways() == ["172.18.0.1", "10.99.0.1"]
    # No dupes/stability: a second read returns the identical list.
    assert scope.gateways() == ["172.18.0.1", "10.99.0.1"]

    assert scope.resolve_peer("172.18.0.5") == (NET_A, "ctr-a", "nameA")
    assert scope.resolve_peer("10.99.0.7") == (NET_B, "ctr-b", "nameB")
    assert scope.resolve_peer("203.0.113.99") is None
