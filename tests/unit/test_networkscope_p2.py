# WP1 RED tests: plan §6 P2 matrix rows 40 + 42 (target-membership verdict,
# added in a NEW file because tests/unit/test_networkscope.py must not be
# touched per WP1 rule 3).
#
# Binding contract pinned here (WP2 implements on NetworkScope):
#   - NetworkScope.check_target_operable(container_name) -> (member, networks)
#       member: bool — True iff the target's networks intersect `operable`
#       networks: set of the target's resolved network names
#       raises NetworkInspectFailed when docker inspect fails (fail-closed;
#       the 503 network_inspect_failed mapping is the API layer).
#
# Uses the same fake-runner convention as tests/unit/test_networkscope.py
# (helper copied here — sibling test modules are NOT imported).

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


def make_scope(targets=None, fail=False):
    from dockerctl.networkscope import NetworkScope

    targets = TARGET_PAYLOADS if targets is None else targets
    return NetworkScope(
        make_networks_cfg(),
        runner=make_runner({ACCEPT_NET: NET_PAYLOAD}, targets, fail=fail),
    )


def test_row42_check_target_operable_member_true():
    # Row 42 (member branch): a target whose networks intersect `operable`
    # yields (True, {resolved networks}).
    scope = make_scope()
    member, networks = scope.check_target_operable("bob-the-agent")
    assert member is True
    assert networks == {ACCEPT_NET, "other-bridge"}


def test_row40_check_target_operable_nonmember_false():
    # Row 40 (unit proves the membership verdict only — the 403 mapping and
    # the zero-spawn invariant live in WP2's API layer): a target whose
    # networks exclude `operable` yields (False, {resolved networks}).
    # Same fake-runner convention as tests/unit/test_networkscope.py.
    scope = make_scope()
    member, networks = scope.check_target_operable("searxng")
    assert member is False
    assert networks == {"wide-bridge"}


def test_row42_check_target_operable_inspect_failure_fails_closed():
    # Row 42 (fail-closed branch): docker inspect failure (nonzero runner)
    # raises NetworkInspectFailed — never a silent allow.
    from dockerctl.networkscope import NetworkInspectFailed

    scope = make_scope(fail=True)
    with pytest.raises(NetworkInspectFailed):
        scope.check_target_operable("bob-the-agent")


# ---- P2 fix round (fix-spec item 7.4, WP1 RED additions) ----
#
# Binding contracts pinned here (WP2 implements):
#   - networkscope._default_runner returns a 3-tuple (rc, stdout, stderr);
#     the _run-family normalizes 2- or 3-tuple runner results (item 7.3).
#   - Typed-error matching: a "no such object" occurrence in stdout OR
#     stderr raises NetworkInspectFailed whose message carries it (the api
#     gate maps that to 404 container_not_found); any other failure text
#     (e.g. daemon-down on stderr) stays in the message WITHOUT "no such
#     object" (the api gate maps those to 503 network_inspect_failed).
#   - Runner stubs in NEW tests return 3-tuples.

import pytest


def _make_runner_3tuple(inspect_result):
    # Local 3-tuple stub (sibling helpers return 2-tuples and are untouched).
    def runner(argv):
        if argv[:1] == ["inspect"]:
            return inspect_result
        return (1, "", "unsupported argv: %r" % (argv,))

    return runner


def test_inspect_no_such_object_on_stderr_typed_error():
    # Item 7.4: a runner failure whose STDERR carries "No such object" must
    # surface as NetworkInspectFailed with that marker in the message (the
    # api gate's 404 container_not_found mapping keys on it).
    from dockerctl.networkscope import NetworkInspectFailed, NetworkScope

    scope = NetworkScope(
        make_networks_cfg(),
        runner=_make_runner_3tuple(
            (1, "[]", "Error: No such object: xyz")
        ),
    )
    with pytest.raises(NetworkInspectFailed) as ei:
        scope.check_target_operable("bob-the-agent")
    assert "no such object" in str(ei.value).lower(), str(ei.value)


def test_inspect_daemon_down_on_stderr_not_no_such_object():
    # Item 7.4: a daemon-down runner failure ("Cannot connect to the Docker
    # daemon" on stderr) raises NetworkInspectFailed WITHOUT a "no such
    # object" marker — the api gate must keep mapping it 503 (never 404).
    from dockerctl.networkscope import NetworkInspectFailed, NetworkScope

    scope = NetworkScope(
        make_networks_cfg(),
        runner=_make_runner_3tuple(
            (1, "", "Cannot connect to the Docker daemon")
        ),
    )
    with pytest.raises(NetworkInspectFailed) as ei:
        scope.check_target_operable("bob-the-agent")
    assert "no such object" not in str(ei.value).lower(), str(ei.value)
