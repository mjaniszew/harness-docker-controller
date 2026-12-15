"""RV-18: /v1/run is not usable for isolated testing even after RV-02.

Correct behaviour: create failures are ``run_create_failed`` in real mode;
the create argv carries resource/security limits; ``network`` may pick any
operable network; dockerctl-owned run containers are addressable by
/v1/logs.
"""

import json

import pytest

from _rv_helpers import call, ctx, err_code, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-18: /v1/run unusable (errors, limits, network, logs) -> docs/tasks/02-run-ephemeral-fix.md",
)

IMG = "bob-the-agent:1.0.4"


def _executor(create_rc=0):
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        if argv[:1] in (["create"], ["run"]):
            return (create_rc, "" if create_rc else "cid-rv18\n", "boom" if create_rc else "")
        if argv[:1] == ["wait"]:
            return (0, "0\n", "")
        if argv[:1] == ["logs"]:
            return (0, "hello\n", "")
        if argv[:1] == ["inspect"]:
            return (0, json.dumps([{"Config": {"Labels": {"dockerctl.owner": "dockerctl"}},
                                    "NetworkSettings": {"Networks": {"testnet": {}}}}]), "")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def _creates(ex):
    return [c for c in ex.calls if c[:1] in (["create"], ["run"])]


@XF
def test_real_mode_create_failure_is_run_create_failed(tmp_path):
    api = make_api(tmp_path, executor=_executor(create_rc=1))
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"]}))
    assert (status, err_code(body)) == (503, "run_create_failed"), body


@XF
def test_create_argv_carries_limits(tmp_path):
    ex = _executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 5}))
    assert status == 202, body
    argv = _creates(ex)[0]
    for flag in ("--pids-limit", "--memory", "--cap-drop", "--security-opt"):
        assert flag in argv, (flag, argv)
    assert "no-new-privileges" in " ".join(argv)


@XF
def test_network_may_be_chosen_within_operable(tmp_path):
    ex = _executor()
    api = make_api(tmp_path, executor=ex, operable=("testnet", "labnet"))
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"],
                                                     "ttl_s": 5, "network": "labnet"}))
    assert status == 202, body
    argv = _creates(ex)[0]
    assert argv[argv.index("--network") + 1] == "labnet", argv


@XF
def test_logs_for_owned_run_container(tmp_path):
    api = make_api(tmp_path, executor=_executor())
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": "dockerctl-run-abcd1234"}))
    assert status == 200, body
