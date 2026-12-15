"""RV-09: no container lifecycle endpoints.

Correct behaviour (REQUIREMENTS-GAP.md section 3): restart/stop/DELETE of an
operable container and POST /v1/self/restart are routed (202/200) and the
docker verb is recorded through the executor seam or a supervised job.
"""

import json

import pytest

from _rv_helpers import call, ctx, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-09: no container lifecycle endpoints -> docs/tasks/03-container-lifecycle-and-self-update.md",
)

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


@XF
@pytest.mark.parametrize("verb", ["restart", "stop"])
def test_container_verb_routed(tmp_path, verb):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/%s/%s" % (NAME, verb), body={}))
    assert status in (200, 202), (status, body)
    assert any(verb in argv and (NAME in argv or "cid-bob" in argv) for argv in _recorded(api, ex))


@XF
def test_container_delete_routed(tmp_path):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/containers/%s" % NAME, method="DELETE"))
    # a [containers] match is confirm-gated; anything but 404 proves the route
    assert status != 404, body


@XF
def test_self_restart_routed(tmp_path):
    api, ex = _api(tmp_path)
    status, body, _ = call(api, ctx("/v1/self/restart", body={}))
    assert status in (200, 202), (status, body)
