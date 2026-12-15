"""RV-20: test hooks are live in production code.

Correct behaviour: the hardcoded ``bob-the-agent`` repo allow is gone (an
empty ``[images] allow`` refuses every deploy), and ``DOCKERCTL_COMPOSE_STATE``
cannot swap the pinned project dir outside contract mode.
"""

import pytest

from _rv_helpers import CLEAN_COMPOSE, approved_token, call, ctx, err_code, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-20: test hooks live in production code -> docs/tasks/08-test-hygiene-and-cleanup.md",
)


@XF
def test_empty_image_allowlist_refuses_deploy(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path, images_allow=())
    image = "bob-the-agent:v1"
    body = {"action": "up", "image": image,
            "confirmation_token": approved_token(api, "compose.up", {"action": "up", "image": image})}
    status, resp, _ = call(api, ctx("/v1/compose", body=body))
    assert (status, err_code(resp)) == (400, "image_not_allowed"), (status, resp)
    assert api._rv_sup.calls == []


@XF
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
