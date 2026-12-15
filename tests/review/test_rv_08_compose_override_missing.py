"""RV-08: ``compose up`` with an image references an override never written.

Correct behaviour: every ``-f`` file in the spawned compose argv exists at
spawn time; the override is written (0640, sanitized filename) and pins the
image on the ``[compose] agent_service`` service. Task 07 adaptation: the
token comes from the gated compose call itself (digest-bound intent).
"""

import os
import stat

import pytest

from _rv_helpers import CLEAN_COMPOSE, call, ctx, err_code, make_api


def _gated_up(api, body):
    status, resp, _ = call(api, ctx("/v1/compose", body=body))
    assert (status, err_code(resp)) == (403, "confirm_required"), resp
    intent_id = resp["error"]["fields"]["intent_id"]
    assert api._gate_store().approve(intent_id)
    status, resp, _ = call(api, ctx("/v1/confirm", body={"intent_id": intent_id}))
    assert status == 201, resp
    return call(api, ctx("/v1/compose", body=dict(body, confirmation_token=resp["confirmation_token"])))


@pytest.mark.parametrize("image", ["bob-the-agent:v2", "registry.local/bob-the-agent:v2"])
def test_override_file_exists_when_compose_spawns(tmp_path, image):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path, images_allow=("bob-the-agent", "registry.local/bob-the-agent"))
    status, resp, _ = _gated_up(api, {"action": "up", "image": image})
    assert status == 202, resp
    calls = api._rv_sup.calls
    assert len(calls) == 1, calls
    assert len(calls[0]["files"]) >= 2, "no override -f passed: %r" % calls[0]["argv"]
    assert calls[0]["missing_files"] == [], "compose -f files missing at spawn: %r" % calls[0]["missing_files"]
    override = calls[0]["files"][-1]
    assert "/" not in os.path.basename(override) and ":" not in os.path.basename(override)
    text = open(override).read()
    assert "bob-the-agent:" in text and ("image: %s" % image) in text, text
    assert stat.S_IMODE(os.stat(override).st_mode) == 0o640


def test_override_service_from_config(tmp_path):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE.replace("bob-the-agent:\n", "agent-x:\n", 1))
    api = make_api(tmp_path)
    api._cfg.compose.agent_service = "agent-x"
    status, resp, _ = _gated_up(api, {"action": "up", "image": "bob-the-agent:v3"})
    assert status == 202, resp
    text = open(api._rv_sup.calls[0]["files"][-1]).read()
    assert "agent-x:" in text and "image: bob-the-agent:v3" in text, text


def test_override_image_is_validated_by_the_model(tmp_path):
    """The override is part of the validated model: a body image whose repo
    is allowlisted passes the ref check, but the effective model is
    validated too (here the service set stays clean)."""
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path)
    status, resp, _ = call(api, ctx("/v1/compose", body={"action": "up", "image": "other-repo:v1"}))
    assert (status, err_code(resp)) == (400, "image_not_allowed"), resp
    assert api._rv_sup.calls == []
