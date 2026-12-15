"""RV-08: ``compose up`` with an image references an override never written.

Correct behaviour: every ``-f`` file in the spawned compose argv exists at
spawn time (the override is written, with a sanitized filename).
"""

import pytest

from _rv_helpers import CLEAN_COMPOSE, approved_token, call, ctx, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-08: compose up+image override file never written -> docs/tasks/03-container-lifecycle-and-self-update.md",
)


@XF
@pytest.mark.parametrize("image,allow", [
    ("bob-the-agent:v2", "bob-the-agent"),
    ("registry.local/bob-the-agent:v2", "registry.local/bob-the-agent"),
])
def test_override_file_exists_when_compose_spawns(tmp_path, image, allow):
    (tmp_path / "compose.yaml").write_text(CLEAN_COMPOSE)
    api = make_api(tmp_path, images_allow=(allow,))
    body = {"action": "up", "image": image}
    body["confirmation_token"] = approved_token(api, "compose.up", {"action": "up", "image": image})
    status, resp, _ = call(api, ctx("/v1/compose", body=body))
    assert status == 202, resp
    calls = api._rv_sup.calls
    assert len(calls) == 1, calls
    assert len(calls[0]["files"]) >= 2, "no override -f passed: %r" % calls[0]["argv"]
    assert calls[0]["missing_files"] == [], "compose -f files missing at spawn: %r" % calls[0]["missing_files"]
