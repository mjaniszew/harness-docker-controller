"""RV-25 (subset): the auth reload interval reuses networks.cache_refresh_s.

Correct behaviour: ``[auth] reload_s`` is a declared, loadable knob.
"""

import pytest


INI = (
    "[server]\nlisten_port = 8443\n\n"
    "[networks]\naccept_from = testnet\noperable = testnet\n\n"
    "[auth]\nboot_fail_closed = true\nreload_s = 7\n\n"
    "[limits]\n"
)


def test_auth_reload_s_is_a_config_key(tmp_path):
    from dockerctl.config import load_config

    p = tmp_path / "d.ini"
    p.write_text(INI)
    cfg = load_config(str(p))
    assert getattr(cfg.auth, "reload_s", None) == 7


# ---- task 08 DoD: config knobs, single validation, executor seam, error vocabulary ----

import json
import pathlib
import re

from _rv_helpers import CLEAN_COMPOSE, REPO_ROOT, call, ctx, err_code, make_api


def _load(tmp_path, text):
    from dockerctl.config import load_config

    p = tmp_path / "x.ini"
    p.write_text(text)
    return load_config(str(p))


def test_reload_s_default_and_minimum(tmp_path):
    from dockerctl.config import ConfigError

    cfg = _load(tmp_path, INI.replace("reload_s = 7\n", ""))
    assert cfg.auth.reload_s == 15
    with pytest.raises(ConfigError):
        _load(tmp_path, INI.replace("reload_s = 7", "reload_s = 2"))


def test_operable_outside_accept_from_is_a_boot_error(tmp_path):
    from dockerctl.config import ConfigError

    with pytest.raises(ConfigError):
        _load(tmp_path, INI.replace("reload_s = 7\n", "").replace("operable = testnet", "operable = othernet"))


def test_runner_slice_and_watch_interval_are_declared(tmp_path):
    cfg = _load(tmp_path, INI + "docker_runner_slice_s = 2.5\nwatch_interval_s = 7\n")
    assert cfg.limits.docker_runner_slice_s == 2.5 and cfg.limits.watch_interval_s == 7
    cfg = _load(tmp_path, INI)
    assert cfg.limits.docker_runner_slice_s == 5.0 and cfg.limits.watch_interval_s == 5


def _labelled_executor():
    from dockerctl.executor import DockerExecutor

    def runner(argv, timeout_s=None):
        if argv[0] == "inspect":
            return (0, json.dumps([{"Config": {"Labels": {"dockerctl.owner": "dockerctl"}}}]), "")
        if argv[0] == "logs":
            return (0, "l1\n", "")
        if argv[0] == "compose" and "config" in argv:  # task 07: resolved model
            return (0, json.dumps({"services": {"bob-the-agent": {
                "image": "bob-the-agent:1.0.3", "networks": {"testnet": None}}},
                "networks": {"testnet": {"name": "testnet", "external": True}}}), "")
        return (0, "", "")

    return DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])


def test_target_validated_once_per_request(tmp_path):
    ex = _labelled_executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/logs", method="GET", query={"container": "dockerctl-run-abcd1234"}))
    assert status == 200, body
    inspects = [c for c in ex.calls if c[0] == "inspect"]
    assert len(inspects) == 1, ex.calls


def test_logs_without_executor_is_executor_unavailable(tmp_path):
    api = make_api(tmp_path, executor=None)
    status, body, _ = call(api, ctx("/v1/logs", method="GET", query={"container": "bob-the-agent"}))
    assert (status, err_code(body)) == (503, "executor_unavailable"), body


def test_compose_argv_recorded_through_executor_seam(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    ex = _labelled_executor()
    api = make_api(tmp_path, executor=ex)
    status, body, _ = call(api, ctx("/v1/compose", body={"action": "restart"}))
    assert status == 202, body
    compose = [c for c in ex.calls if c[:1] == ["compose"] and "config" not in c]
    assert compose and compose[0][-1] == "restart", ex.calls
    assert api._rv_sup.calls[0]["argv"] == ["docker"] + compose[0]


_CODE_RES = (
    re.compile(r'(?:ApiError|_error)\(\s*\d+\s*,\s*"([a-z_]+)"'),   # API + middleware
    re.compile(r'ComposeScopeError\(\s*"([a-z_]+)"'),                 # mapped 1:1 to API codes
)


def test_error_code_vocabulary_is_single_sourced():
    from dockerctl.errors import ERROR_CODES

    used = set()
    for path in (REPO_ROOT / "dockerctl").glob("*.py"):
        text = path.read_text()
        for rx in _CODE_RES:
            used |= set(rx.findall(text))
    assert used, "no ApiError codes found"
    assert used <= set(ERROR_CODES), sorted(used - set(ERROR_CODES))
    runbook = (REPO_ROOT / "docs" / "RUNBOOK.md").read_text()
    section = runbook[runbook.index("### O. "):]
    missing = [code for code in ERROR_CODES if "`%s`" % code not in section]
    assert missing == [], missing
