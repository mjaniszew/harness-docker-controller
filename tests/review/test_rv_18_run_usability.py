"""RV-18: /v1/run is not usable for isolated testing even after RV-02.

Correct behaviour: create failures are ``run_create_failed`` in real mode;
the create argv carries resource/security limits; ``network`` may pick any
operable network; dockerctl-owned run containers are addressable by
/v1/logs.
"""

import json

import pytest

from _rv_helpers import call, ctx, err_code, make_api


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


def test_real_mode_create_failure_is_run_create_failed(tmp_path):
    api = make_api(tmp_path, executor=_executor(create_rc=1))
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"]}))
    assert (status, err_code(body)) == (503, "run_create_failed"), body


def test_create_argv_carries_limits(tmp_path):
    ex = _executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 5}))
    assert status == 202, body
    argv = _creates(ex)[0]
    for flag in ("--pids-limit", "--memory", "--cap-drop", "--security-opt"):
        assert flag in argv, (flag, argv)
    assert "no-new-privileges" in " ".join(argv)


def test_network_may_be_chosen_within_operable(tmp_path):
    ex = _executor()
    api = make_api(tmp_path, executor=ex, operable=("testnet", "labnet"))
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"],
                                                     "ttl_s": 5, "network": "labnet"}))
    assert status == 202, body
    argv = _creates(ex)[0]
    assert argv[argv.index("--network") + 1] == "labnet", argv


def test_logs_for_owned_run_container(tmp_path):
    api = make_api(tmp_path, executor=_executor())
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": "dockerctl-run-abcd1234"}))
    assert status == 200, body


# ---- task 02 DoD: output, network scope, hardening, addressing ----

import time


def _full_executor(exit_code=0, labels=None, calls_hook=None):
    from dockerctl.executor import DockerExecutor

    labels = {"dockerctl.owner": "dockerctl"} if labels is None else labels

    def runner(argv, timeout_s=None):
        verb = argv[0]
        if verb == "create":
            return (0, "cid-rv18\n", "")
        if verb == "wait":
            return (0, "%d\n" % exit_code, "")
        if verb == "inspect" and "-f" in argv:
            return (0, "2026-12-15T10:00:00Z\n", "")
        if verb == "inspect":
            return (0, json.dumps([{"Config": {"Labels": labels},
                                    "NetworkSettings": {"Networks": {"testnet": {}}}}]), "")
        if verb == "logs":
            return (0, "run-out\n", "run-err\n")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def _wait_terminal(api, job_id, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        status, body, _ = call(api, ctx("/v1/exec/%s" % job_id, method="GET"))
        if body.get("state") != "running":
            return body
        time.sleep(0.05)
    raise AssertionError("job never terminal")


def test_run_output_and_exit_code_in_stream(tmp_path):
    api = make_api(tmp_path, executor=_full_executor(exit_code=3), follow_timeout_s=2)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 5}))
    assert status == 202, body
    for key in ("job_id", "container_id", "container", "network"):
        assert key in body, body
    assert body["container"].startswith("dockerctl-run-") and body["network"] == "testnet"
    st = _wait_terminal(api, body["job_id"])
    assert st["state"] == "exited" and st["exit_code"] == 3, st
    status, _b, resp = call(api, ctx("/v1/exec/%s/stream" % body["job_id"], method="GET"))
    events = [json.loads(l) for l in resp.raw.strip().splitlines()]
    data = {e.get("stream"): e.get("data") for e in events if "stream" in e}
    assert "run-out" in data.get("stdout", "") and "run-err" in data.get("stderr", ""), events
    assert events[-1].get("exit_code") == 3, events


def test_network_outside_operable_denied(tmp_path):
    ex = _full_executor()
    api = make_api(tmp_path, executor=ex)
    for net in ("host", "bridge", "labnet"):
        status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "network": net}))
        assert (status, err_code(body)) == (403, "scope_denied"), (net, body)
    assert _creates(ex) == []


def test_create_argv_full_hardening(tmp_path):
    ex = _full_executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 5}))
    assert status == 202, body
    argv = _creates(ex)[0]
    joined = " ".join(argv)
    for frag in ("--network testnet", "--label dockerctl.owner=dockerctl",
                 "--label dockerctl.job_id=%s" % body["job_id"],
                 "--network-alias %s" % body["container"], "--name %s" % body["container"],
                 "--memory 512m", "--cpus 1.0", "--pids-limit 256", "--cap-drop ALL",
                 "--security-opt no-new-privileges"):
        assert frag in joined, (frag, argv)
    assert argv.index(IMG) > argv.index("--security-opt"), "flags must precede the image"


def test_run_limits_from_config(tmp_path):
    from types import SimpleNamespace
    from _rv_helpers import make_cfg

    cfg = make_cfg(tmp_path)
    cfg.run = SimpleNamespace(memory="64m", cpus="0.5", pids_limit=32, read_only=True)
    ex = _full_executor()
    api = make_api(tmp_path, executor=ex, cfg=cfg)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 5}))
    assert status == 202, body
    joined = " ".join(_creates(ex)[0])
    for frag in ("--memory 64m", "--cpus 0.5", "--pids-limit 32", "--read-only"):
        assert frag in joined, (frag, joined)


def test_env_and_workdir_pass_through_and_validation(tmp_path):
    ex = _full_executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/run", body={
        "image": IMG, "argv": ["true"], "ttl_s": 5,
        "env": {"FOO": "bar baz", "N_1": "x"}, "workdir": "/work"}))
    assert status == 202, body
    argv = _creates(ex)[0]
    assert "FOO=bar baz" in argv and "N_1=x" in argv and "/work" in argv, argv
    for bad in ({"env": {"1BAD": "x"}}, {"env": {"A": 1}}, {"env": ["A=1"]},
                {"env": {"K%d" % i: "v" for i in range(33)}}, {"env": {"A": "x" * 9000}},
                {"workdir": "rel/path"}, {"workdir": "/a\x00b"}, {"workdir": 5}):
        body_ = {"image": IMG, "argv": ["true"]}
        body_.update(bad)
        status, b, _ = call(api, ctx("/v1/run", body=body_))
        assert (status, err_code(b)) == (400, "invalid_argument"), (bad, b)


def test_executor_unavailable_code(tmp_path):
    api = make_api(tmp_path, executor=None)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"]}))
    assert (status, err_code(body)) == (503, "run_unavailable"), body


def test_unlabelled_run_named_container_denied(tmp_path):
    api = make_api(tmp_path, executor=_full_executor(labels={}))
    status, body, _ = call(api, ctx("/v1/logs", method="GET",
                                    query={"container": "dockerctl-run-abcd1234"}))
    assert (status, err_code(body)) == (403, "scope_denied"), body


def test_start_failure_maps_to_run_start_failed(tmp_path):
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        if argv[0] == "create":
            return (0, "cid-x\n", "")
        if argv[0] == "start":
            return (1, "", "OCI runtime error")
        return (0, "", "")

    api = make_api(tmp_path, executor=DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"]))
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"]}))
    assert (status, err_code(body)) == (503, "run_start_failed"), body
    jobs = list(api._registry.all_records())
    assert any(j.get("state") == "failed" and j.get("error_code") == "run_start_failed"
               for j in jobs), jobs


def test_cancel_captures_logs_before_rm(tmp_path):
    from dockerctl.executor import DockerExecutor

    calls = []

    def runner(argv, timeout_s=None):
        calls.append(list(argv))
        if argv[0] == "create":
            return (0, "cid-c\n", "")
        if argv[0] == "wait":
            time.sleep(0.2)
            return (125, "", "runner exception: slice")
        if argv[0] == "logs":
            return (0, "before-cancel\n", "")
        return (0, "", "")

    api = make_api(tmp_path, executor=DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"]),
                   follow_timeout_s=1)
    status, body, _ = call(api, ctx("/v1/run", body={"image": IMG, "argv": ["true"], "ttl_s": 60}))
    assert status == 202, body
    status, b, _ = call(api, ctx("/v1/exec/%s" % body["job_id"], method="DELETE"))
    assert status == 200 and b["state"] == "cancelled", b
    verbs = [c[0] for c in calls]
    assert "logs" in verbs and verbs.index("logs") < verbs.index("rm"), calls
    status, _b, resp = call(api, ctx("/v1/exec/%s/stream" % body["job_id"], method="GET"))
    assert "before-cancel" in resp.raw, resp.raw
