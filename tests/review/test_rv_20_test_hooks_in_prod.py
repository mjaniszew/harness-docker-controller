"""RV-20: test hooks are live in production code.

Correct behaviour: the hardcoded ``bob-the-agent`` repo allow is gone (an
empty ``[images] allow`` refuses every deploy), and ``DOCKERCTL_COMPOSE_STATE``
cannot swap the pinned project dir outside contract mode.
"""

import pytest

from _rv_helpers import CLEAN_COMPOSE, approved_token, call, ctx, err_code, make_api



def test_empty_image_allowlist_refuses_deploy(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path, images_allow=())
    image = "bob-the-agent:v1"
    body = {"action": "up", "image": image,
            "confirmation_token": approved_token(api, "compose.up", {"action": "up", "image": image})}
    status, resp, _ = call(api, ctx("/v1/compose", body=body))
    assert (status, err_code(resp)) == (400, "image_not_allowed"), (status, resp)
    assert api._rv_sup.calls == []


def test_compose_state_env_ignored_outside_contract(tmp_path, monkeypatch):
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    (pinned / "compose.yaml").write_text(CLEAN_COMPOSE)
    other = tmp_path / "attacker"
    other.mkdir()
    monkeypatch.setenv("DOCKERCTL_COMPOSE_STATE", str(other))
    monkeypatch.delenv("DOCKERCTL_COMPOSE_CALLS", raising=False)
    api = make_api(tmp_path)
    api._cfg.compose.pinned_project_dir = str(pinned)
    status, resp, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert status == 202, resp
    argv = api._rv_sup.calls[0]["argv"]
    assert argv[argv.index("--project-directory") + 1] == str(pinned), argv


# ---- task 08 DoD: no test hooks reachable in production ----

import pathlib as _pl

_PROD = _pl.Path(__file__).resolve().parents[2] / "dockerctl"


@pytest.mark.parametrize("var", ["DOCKERCTL_FAKE_NET", "DOCKERCTL_FAKE_NET_STATE",
                                 "DOCKERCTL_COMPOSE_STATE", "DOCKERCTL_COMPOSE_CALLS",
                                 "DOCKERCTL_CONTRACT_SUP_PROBE"])
def test_daemon_refuses_boot_with_test_env(tmp_path, monkeypatch, capsys, var):
    from dockerctl import dockerctl as d

    monkeypatch.setenv(var, "1")
    rc = d.main(["--config", str(tmp_path / "missing.ini")])
    assert rc == 2
    assert var in capsys.readouterr().err


def test_peer_override_header_ignored_by_default():
    from types import SimpleNamespace
    from dockerctl import dockerctl as d

    # production servers carry no override header name -> the real peer
    # always wins; only a test launcher injects a header name to trust
    headers = {"x-override-source-ip": "172.18.0.5"}
    prod = SimpleNamespace(peer_override_header=None)
    assert d.effective_peer(prod, headers, "10.9.9.9") == "10.9.9.9"
    assert d.effective_peer(SimpleNamespace(), headers, "10.9.9.9") == "10.9.9.9"
    trusted = SimpleNamespace(peer_override_header="x-override-source-ip")
    assert d.effective_peer(trusted, headers, "10.9.9.9") == "172.18.0.5"


def test_no_test_scaffolding_in_production_sources():
    """The boot refusal matches env PREFIXES, so no full test-hook variable
    name, fake runner, shim or hardcoded test image may remain in dockerctl/."""
    banned = ("FakeNetRunner", "_CONTRACT_SHIM", "DOCKERCTL_FAKE_NET_STATE",
              "DOCKERCTL_COMPOSE_STATE", "DOCKERCTL_COMPOSE_CALLS",
              "DOCKERCTL_CONTRACT_SUP_PROBE", 'add("bob-the-agent")', '{"bob-the-agent"}',
              "x-override-source-ip")
    hits = [(path.name, token) for path in sorted(_PROD.glob("*.py"))
            for token in banned if token in path.read_text()]
    assert hits == [], hits
