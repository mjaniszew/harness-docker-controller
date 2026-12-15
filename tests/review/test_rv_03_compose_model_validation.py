"""RV-03: compose validation only checks network names.

Correct behaviour: an ungated ``compose up`` over a compose file that
escalates to the host (privileged, docker.sock, cap_add, bridge, default
network, include) is refused with 403 scope_denied before anything runs.
"""

import pytest

from _rv_helpers import call, ctx, err_code, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-03: compose file not validated beyond network names -> docs/tasks/07-compose-and-argv-policy-hardening.md",
)

SVC = "services:\n  bob-the-agent:\n    image: bob-the-agent:1.0.3\n"
CASES = {
    "privileged": SVC + "    privileged: true\n    networks: [testnet]\n",
    "docker_sock_volume": SVC + "    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n    networks: [testnet]\n",
    "host_root_volume": SVC + "    volumes:\n      - /:/host\n    networks: [testnet]\n",
    "cap_add": SVC + "    cap_add: [SYS_ADMIN]\n    networks: [testnet]\n",
    "pid_host": SVC + "    pid: host\n    networks: [testnet]\n",
    "network_mode_bridge": SVC + "    network_mode: bridge\n",
    "no_networks_default_net": SVC,
    "include": "include:\n  - other.yaml\n" + SVC + "    networks: [testnet]\n",
}


@XF
@pytest.mark.parametrize("case", sorted(CASES))
def test_compose_up_refuses_escalating_compose_file(tmp_path, case):
    (tmp_path / "compose.yaml").write_text(CASES[case])
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "up"}))
    assert (status, err_code(body)) == (403, "scope_denied"), (case, status, body)
    assert api._rv_sup.calls == [], "compose job spawned for %s" % case
