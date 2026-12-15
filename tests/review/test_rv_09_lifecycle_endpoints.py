"""RV-09: no container lifecycle endpoints.

Correct behaviour (REQUIREMENTS-GAP.md section 3): restart/stop/DELETE of an
operable container and POST /v1/self/restart are routed (202/200) and the
docker verb is recorded through the executor seam or a supervised job.
"""

import json

import pytest

from _rv_helpers import call, ctx, make_api


NAME = "bob-the-agent"


def _api(tmp_path):
    from dockerctl.executor import DockerExecutor

    inspect = [{"Id": "cid-bob", "Name": "/" + NAME,
                "Config": {"Labels": {}, "Image": "bob-the-agent:v1"},
                "State": {"Status": "running"},
                "NetworkSettings": {"Networks": {"testnet": {"IPAddress": "172.18.0.5"}}}}]

    def runner(argv, timeout_s=None):
        if argv[:1] == ["inspect"]:
            return (0, json.dumps(inspect), "")
        if argv[:1] == ["ps"]:
            return (0, json.dumps({"ID": "cid-bob", "Names": NAME}) + "\n", "")
        return (0, "", "")

    ex = DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])
    return make_api(tmp_path, executor=ex), ex


def _recorded(api, ex):
    return [list(c) for c in ex.calls] + [c["argv"] for c in api._rv_sup.calls]


@pytest.mark.parametrize("verb", ["restart", "stop"])
def test_container_verb_routed(tmp_path, verb):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/%s/%s" % (NAME, verb), body={}))
    assert status in (200, 202), (status, body)
    assert any(verb in argv and (NAME in argv or "cid-bob" in argv) for argv in _recorded(api, ex))


def test_container_delete_routed(tmp_path):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/%s" % NAME, method="DELETE"))
    # a [containers] match is confirm-gated; anything but 404 proves the route
    assert status != 404, body


def test_self_restart_routed(tmp_path):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/self/restart", body={}))
    assert status in (200, 202), (status, body)


# ---- task 03 DoD: full lifecycle surface against a fake engine ----

import time

from _rv_helpers import CLEAN_COMPOSE, ScopeStub, err_code

PROJECT = "bob"


class FakeEngine:
    """Answers the docker argv the lifecycle routes + self-update driver use."""

    def __init__(self, health=("healthy",)):
        self.calls = []
        self.health = list(health)
        self.c = {
            "bob-the-agent": {"id": "cid-bob", "ip": "172.18.0.5", "image": "bob-the-agent:v1",
                              "labels": {"com.docker.compose.project": PROJECT,
                                         "com.docker.compose.service": "bob-the-agent"}},
            "dockerctl-sbx-abc": {"id": "cid-sbx", "ip": "172.18.0.9", "image": "bob-the-agent:v1",
                                  "labels": {"dockerctl.owner": "dockerctl", "dockerctl.kind": "sandbox"}},
            "stranger": {"id": "cid-str", "ip": "172.18.0.11", "image": "x:1", "labels": {}},
        }

    def _inspect(self, name):
        c = self.c.get(name)
        if c is None:
            return (1, "", "Error: No such object: %s" % name)
        return (0, json.dumps([{"Id": c["id"], "Name": "/" + name,
                                "Config": {"Image": c["image"], "Labels": c["labels"]},
                                "State": {"Status": "running", "Health": {"Status": "healthy"}},
                                "NetworkSettings": {"Networks": {"testnet": {"IPAddress": c["ip"]}}}}]), "")

    def __call__(self, argv, timeout_s=None):
        argv = [str(t) for t in argv]
        self.calls.append(argv)
        verb = argv[0]
        if verb == "ps":
            rows = [json.dumps({"ID": c["id"], "Names": n, "Image": c["image"], "State": "running",
                                "Labels": ",".join("%s=%s" % kv for kv in c["labels"].items())})
                    for n, c in self.c.items()]
            return (0, "\n".join(rows) + "\n", "")
        if verb == "inspect" and "-f" in argv:
            fmt = argv[argv.index("-f") + 1]
            if "Config.Image" in fmt:
                return (0, self.c["bob-the-agent"]["image"] + "\n", "")
            if "Health" in fmt:
                status = self.health.pop(0) if len(self.health) > 1 else self.health[0]
                return (0, status + "\n", "")
            return (0, "2026-12-15T10:00:00Z\n", "")
        if verb == "inspect":
            return self._inspect(argv[-1])
        if verb == "image":
            return (0, "sha256:abc\n", "")
        if verb == "create":
            return (0, "cid-new\n", "")
        if verb == "compose" and "config" in argv:
            image = "bob-the-agent:v1"
            files = [argv[i + 1] for i, t in enumerate(argv[:-1]) if t == "-f"]
            if len(files) > 1:
                for line in open(files[-1]).read().splitlines():
                    if line.strip().startswith("image:"):
                        image = line.split("image:", 1)[1].strip()
            return (0, json.dumps({"name": PROJECT, "services": {"bob-the-agent": {
                "image": image, "networks": {"testnet": None}}},
                "networks": {"testnet": {"name": "testnet", "external": True}}}), "")
        return (0, "", "")


def _full(tmp_path, scope=None, health=("healthy",)):
    from dockerctl.executor import DockerExecutor

    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    eng = FakeEngine(health=health)
    ex = DockerExecutor(runner=eng, argv_allowlist=["bob-the-agent"])
    api = make_api(tmp_path, executor=ex, scope=scope,
                   ring_buffer_bytes=65536, total_buffered_bytes=1 << 22)
    api.self_restart_delay_s = 0.0
    return api, ex, eng


def test_list_containers_filters_by_scope(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers", method="GET"))
    assert status == 200, body
    names = {c["name"]: c for c in body["containers"]}
    assert set(names) == {"bob-the-agent", "dockerctl-sbx-abc"}, names
    assert names["dockerctl-sbx-abc"]["owned"] is True and names["bob-the-agent"]["owned"] is False


def test_inspect_container_subset(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent", method="GET"))
    assert status == 200, body
    assert body["image"] == "bob-the-agent:v1" and body["compose_service"] == "bob-the-agent"
    assert body["networks"] == ["testnet"] and body["health"] == "healthy"


def test_unlisted_or_offnetwork_targets_denied(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/stranger/restart", body={}))
    assert (status, err_code(body)) == (403, "scope_denied"), body
    api2, ex2, eng2 = _full(tmp_path, scope=ScopeStub(member=False))
    status, body, _ = call(api2, ctx("/v1/containers/bob-the-agent/restart", body={}))
    assert (status, err_code(body)) == (403, "scope_denied"), body


@pytest.mark.parametrize("verb", ["start", "stop", "restart"])
def test_lifecycle_verbs_are_jobs(tmp_path, verb):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent/%s" % verb, body={}))
    assert status == 202 and body["action"] == verb and body["job_id"], body
    assert api._rv_sup.calls[-1]["argv"][:2] == ["docker", verb]
    assert api._rv_sup.calls[-1]["argv"][-1] == "bob-the-agent"


def test_sandbox_create_hardened_and_started(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers", body={
        "image": "bob-the-agent:v1", "argv": ["sleep", "600"], "name_suffix": "t1", "env": {"A": "1"}}))
    assert status == 201, body
    assert body["container"] == "dockerctl-sbx-t1" and body["network"] == "testnet"
    create = [c for c in eng.calls if c[0] == "create"][0]
    joined = " ".join(create)
    for frag in ("--name dockerctl-sbx-t1", "--label dockerctl.owner=dockerctl",
                 "--label dockerctl.kind=sandbox", "--cap-drop ALL", "--pids-limit",
                 "--network-alias dockerctl-sbx-t1", "--env A=1"):
        assert frag in joined, (frag, create)
    assert ["start", "cid-new"] in eng.calls


@pytest.mark.parametrize("bad", [{"image": "other:1"}, {"image": "bob-the-agent:latest"},
                                 {"image": "bob-the-agent:v1", "name_suffix": "Bad_Name"},
                                 {"image": "bob-the-agent:v1", "network": "host"},
                                 {"image": "bob-the-agent:v1", "argv": ["sh", "-c", "id"]}])
def test_sandbox_create_rejects_bad_input(tmp_path, bad):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers", body=bad))
    assert status in (400, 403), (bad, body)
    assert not [c for c in eng.calls if c[0] == "create"]


def test_delete_owned_direct_and_match_gated(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/dockerctl-sbx-abc", method="DELETE"))
    assert status == 200 and body["removed"] is True, body
    assert ["rm", "-f", "dockerctl-sbx-abc"] in eng.calls
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent", method="DELETE"))
    assert (status, err_code(body)) == (403, "confirm_required"), body
    assert ["rm", "-f", "bob-the-agent"] not in eng.calls
    intent_id = body["error"]["fields"]["intent_id"]
    assert api._gate_store().approve(intent_id)
    status, tok, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}))
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent", method="DELETE",
                                    body={"confirmation_token": tok["confirmation_token"]}))
    assert status == 200 and body["removed"] is True, body
    assert ["rm", "-f", "bob-the-agent"] in eng.calls


def test_recreate_goes_through_compose_validation(tmp_path):
    api, ex, eng = _full(tmp_path)
    # the model digest is not approved yet -> gated like any up
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent/recreate", body={}))
    assert (status, err_code(body)) == (403, "confirm_required"), body
    from dockerctl.compose_scope import model_digest
    api._store_approved_digest(model_digest(api._executor.compose_config(str(tmp_path), ["compose.yaml"])))
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent/recreate", body={}))
    assert status == 202, body
    argv = api._rv_sup.calls[-1]["argv"]
    assert argv[:2] == ["docker", "compose"] and argv[-4:] == ["-d", "--no-deps", "--force-recreate", "bob-the-agent"], argv
    # an image change is always gated
    status, body, _ = call(api, ctx("/v1/containers/bob-the-agent/recreate", body={"image": "bob-the-agent:v2"}))
    assert (status, err_code(body)) == (403, "confirm_required"), body


def test_recreate_refuses_non_compose_container(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/dockerctl-sbx-abc/recreate", body={}))
    assert (status, err_code(body)) == (403, "not_compose_service"), body


def test_self_restart_targets_peer_container_only(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/self/restart", body={}, peer_ip="172.18.0.5"))
    assert status == 202 and body["container"] == "bob-the-agent" and body["restarting"] is True, body
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not api._rv_sup.calls:
        time.sleep(0.01)
    assert api._rv_sup.calls[-1]["argv"] == ["docker", "restart", "-t", "10", "cid-bob"], api._rv_sup.calls


def test_self_restart_unresolvable_peer(tmp_path):
    api, ex, eng = _full(tmp_path)
    status, body, _ = call(api, ctx("/v1/self/restart", body={}, peer_ip="172.18.0.77"))
    assert (status, err_code(body)) == (403, "self_target_required"), body


def _wait_job(api, job_id, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        status, body, _ = call(api, ctx("/v1/exec/%s" % job_id, method="GET"))
        if body.get("state") != "running":
            return body
        time.sleep(0.02)
    raise AssertionError("job never terminal")


def test_self_update_gated_then_runs_driver(tmp_path):
    api, ex, eng = _full(tmp_path, health=("starting", "healthy"))
    status, body, _ = call(api, ctx("/v1/self/update", body={"image": "bob-the-agent:v2"}))
    assert (status, err_code(body)) == (403, "confirm_required"), body
    intent_id = body["error"]["fields"]["intent_id"]
    intent = api._gate_store().get_intent(intent_id)
    assert intent["payload"]["image"] == "bob-the-agent:v2" and intent["payload"]["container"] == "bob-the-agent"
    assert api._gate_store().approve(intent_id)
    status, tok, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}))
    status, body, _ = call(api, ctx("/v1/self/update", body={
        "image": "bob-the-agent:v2", "confirmation_token": tok["confirmation_token"]}))
    assert status == 202 and body["job_id"], body
    st = _wait_job(api, body["job_id"])
    assert (st["state"], st["exit_code"]) == ("exited", 0), st
    assert ["tag", "bob-the-agent:v1", "bob-the-agent:last-good"] in eng.calls
    status, _b, resp = call(api, ctx("/v1/exec/%s/stream" % body["job_id"], method="GET"))
    assert "update-done" in resp.raw, resp.raw
