"""RV-03: compose validation only checked network names.

Correct behaviour (task 07): every compose action validates the (resolved)
compose model BEFORE anything runs. Escalating keys are refused with 403
scope_denied naming the service + key; model changes need host approval
(digest gate); the validator is reusable.
"""

import json

import pytest

from _rv_helpers import call, ctx, err_code, make_api, make_cfg

HEAD = "services:\n  bob-the-agent:\n    image: bob-the-agent:1.0.3\n"
NETS = "networks:\n  testnet:\n    external: true\n"
ON_NET = "    networks: [testnet]\n"

# case -> (compose document, expected fields.key)
CASES = {
    "privileged": (HEAD + "    privileged: true\n" + ON_NET + NETS, "privileged"),
    "docker_sock_volume": (HEAD + "    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n" + ON_NET + NETS, "volumes"),
    "host_root_volume": (HEAD + "    volumes:\n      - /:/host\n" + ON_NET + NETS, "volumes"),
    "bind_outside_allowlist": (HEAD + "    volumes:\n      - /srv/data:/data\n" + ON_NET + NETS, "volumes"),
    "cap_add": (HEAD + "    cap_add: [SYS_ADMIN]\n" + ON_NET + NETS, "cap_add"),
    "devices": (HEAD + "    devices: ['/dev/sda:/dev/sda']\n" + ON_NET + NETS, "devices"),
    "ports": (HEAD + "    ports: ['8080:80']\n" + ON_NET + NETS, "ports"),
    "pid_host": (HEAD + "    pid: host\n" + ON_NET + NETS, "pid"),
    "ipc_host": (HEAD + "    ipc: host\n" + ON_NET + NETS, "ipc"),
    "security_opt": (HEAD + "    security_opt: ['seccomp=unconfined']\n" + ON_NET + NETS, "security_opt"),
    "volumes_from": (HEAD + "    volumes_from: [other]\n" + ON_NET + NETS, "volumes_from"),
    "network_mode_bridge": (HEAD + "    network_mode: bridge\n" + NETS, "network_mode"),
    "no_networks_default_net": (HEAD + NETS, "networks"),
    "non_external_network": (HEAD + ON_NET + "networks:\n  testnet: {}\n", "networks"),
    "foreign_external_network": (HEAD + "    networks: [other]\n" + "networks:\n  other:\n    external: true\n", "networks"),
    "include": ("include:\n  - other.yaml\n" + HEAD + ON_NET + NETS, "include"),
    "extends": (HEAD + "    extends:\n      file: base.yaml\n      service: base\n" + ON_NET + NETS, "extends"),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_compose_up_refuses_escalating_compose_file(tmp_path, case):
    doc, key = CASES[case]
    (tmp_path / "compose.yaml").write_text(doc)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "up"}))
    assert (status, err_code(body)) == (403, "scope_denied"), (case, status, body)
    assert body["error"]["fields"].get("key") == key, (case, body)
    assert api._rv_sup.calls == [], "compose job spawned for %s" % case
    # a refused model never creates an approval intent
    assert api._gate_store().list_intents() == []


def test_latest_service_image_refused(tmp_path):
    (tmp_path / "compose.yaml").write_text(
        HEAD.replace("1.0.3", "latest") + ON_NET + NETS)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert (status, err_code(body)) == (400, "image_not_allowed"), body
    assert body["error"]["fields"].get("service") == "bob-the-agent"


def _clean(tmp_path, extra=""):
    (tmp_path / "compose.yaml").write_text(HEAD + extra + ON_NET + NETS)


def test_clean_external_operable_model_passes(tmp_path):
    _clean(tmp_path)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert status == 202, body


def test_allowlisted_bind_and_named_volume_pass(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.compose.bind_allow = ["./data"]
    (tmp_path / "data").mkdir()
    _clean(tmp_path, "    volumes:\n      - ./data:/data\n      - cache:/cache\n")
    api = make_api(tmp_path, cfg=cfg)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert status == 202, body


def test_docker_sock_denied_even_if_parent_allowlisted(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.compose.bind_allow = [str(tmp_path)]
    (tmp_path / "docker.sock").write_text("")
    _clean(tmp_path, "    volumes:\n      - ./docker.sock:/var/run/docker.sock\n")
    api = make_api(tmp_path, cfg=cfg)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert (status, err_code(body)) == (403, "scope_denied"), body


# ---- digest gate: up/build need host approval whenever the model changes ----

def _host_approve_and_token(api, identity_intent):
    store = api._gate_store()
    assert store.approve(identity_intent)
    status, body, _ = call(api, ctx("/v1/confirm", body={"intent_id": identity_intent}))
    assert status == 201, body
    return body["confirmation_token"]


@pytest.mark.parametrize("action", ["up", "build"])
def test_model_change_requires_approval_then_unchanged_is_safe(tmp_path, action):
    _clean(tmp_path)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": action}))
    assert (status, err_code(body)) == (403, "confirm_required"), body
    intent_id = body["error"]["fields"]["intent_id"]
    intent = api._gate_store().get_intent(intent_id)
    assert intent["payload"].get("model_digest"), intent
    assert intent["payload"].get("services") == {"bob-the-agent": "bob-the-agent:1.0.3"}, intent
    token = _host_approve_and_token(api, intent_id)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": action, "confirmation_token": token}))
    assert status == 202, body
    stored = json.loads((tmp_path / "compose" / "approved.json").read_text())
    assert stored["digest"] == intent["payload"]["model_digest"]
    # unchanged model: no approval needed any more
    status, body, _ = call(api, ctx("/v1/compose", body={"action": action}))
    assert status == 202, body
    # changed model: gated again
    _clean(tmp_path, "    environment:\n      X: changed\n")
    status, body, _ = call(api, ctx("/v1/compose", body={"action": action}))
    assert (status, err_code(body)) == (403, "confirm_required"), body


def test_token_bound_to_model_digest(tmp_path):
    _clean(tmp_path)
    api = make_api(tmp_path)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "up"}))
    token = _host_approve_and_token(api, body["error"]["fields"]["intent_id"])
    _clean(tmp_path, "    environment:\n      X: swapped-after-approval\n")
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "up", "confirmation_token": token}))
    assert (status, err_code(body)) == (403, "confirm_expired"), body
    assert api._rv_sup.calls == []


def test_restart_and_logs_stay_safe(tmp_path):
    _clean(tmp_path)
    api = make_api(tmp_path)
    for action in ("restart", "logs"):
        status, body, _ = call(api, ctx("/v1/compose", body={"action": action}))
        assert status == 202, (action, body)


# ---- production path: resolved model from `docker compose config` via the executor seam ----

RESOLVED = {
    "name": "bob",
    "services": {"bob-the-agent": {"image": "bob-the-agent:1.0.3", "networks": {"testnet": None},
                                   "privileged": True}},
    "networks": {"testnet": {"name": "testnet", "external": True}},
}


def _config_executor(rc=0, model=None):
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        if argv[:1] == ["compose"] and "config" in argv:
            if rc:
                return (rc, "", "secret-host-file-content: line 1")
            return (0, json.dumps(model if model is not None else RESOLVED), "")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def test_resolved_model_used_and_recorded(tmp_path):
    _clean(tmp_path)  # the file on disk is clean; the RESOLVED model is not
    ex = _config_executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert (status, err_code(body)) == (403, "scope_denied"), body
    assert body["error"]["fields"]["key"] == "privileged"
    cfg_calls = [c for c in ex.calls if c[:1] == ["compose"] and "config" in c]
    assert cfg_calls and cfg_calls[0][-2:] == ["--format", "json"], ex.calls


def test_compose_config_failure_is_unreadable_without_leaking_stderr(tmp_path):
    _clean(tmp_path)
    api = make_api(tmp_path, executor=_config_executor(rc=1))
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert (status, err_code(body)) == (400, "compose_file_unreadable"), body
    assert "secret-host-file-content" not in json.dumps(body)


# ---- stdlib YAML subset parser (local/test model path) ----

def test_miniyaml_parses_compose_subset():
    from dockerctl.miniyaml import parse

    doc = parse(
        "# comment\nname: x\nservices:\n  a:\n    image: 'img:1'\n    command: [\"python\", \"-c\", \"x\"]\n"
        "    environment:\n      K: \"v: 1\"\n      N: 3\n    volumes:\n      - ./d:/d:ro\n"
        "    networks: [n1, n2]\n    privileged: true\n    labels: {a: b, c: d}\n"
        "networks:\n  n1:\n    external: true\n  n2: {}\n"
    )
    svc = doc["services"]["a"]
    assert svc["image"] == "img:1" and svc["command"] == ["python", "-c", "x"]
    assert svc["environment"] == {"K": "v: 1", "N": 3} and svc["privileged"] is True
    assert svc["volumes"] == ["./d:/d:ro"] and svc["networks"] == ["n1", "n2"]
    assert svc["labels"] == {"a": "b", "c": "d"}
    assert doc["networks"] == {"n1": {"external": True}, "n2": {}}


@pytest.mark.parametrize("text", ["a: &x 1\nb: *x\n", "a: |\n  x\n", "a: !!str x\n", "a: 1\n---\nb: 2\n"])
def test_miniyaml_fails_closed_on_unsupported(text):
    from dockerctl.miniyaml import MiniYamlError, parse

    with pytest.raises(MiniYamlError):
        parse(text)
