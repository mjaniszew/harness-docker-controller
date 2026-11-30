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
