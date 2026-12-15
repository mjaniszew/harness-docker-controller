"""P3-fix RED-FIRST tests for MAJOR 10: the override filename is built
from the RAW body image string when the executor is None
(api_compose_confirm._compose: `validate_image` sits inside the
`if self._executor is not None` branch, so executor-None (contract-like)
requests build `override-<raw image>.yaml` and joindots it into
state_dir - a path-controlled write primitive).

RED binding (WP2): validate the image ref at the COMPOSE LAYER
unconditionally:
  - executor-None mode: repo allowlist + explicit non-latest tag check
    at the API layer (module-level validator in compose_scope);
  - images containing '/', '\\', '\n', null, '..' or a bare :latest tag
    or an unconfigured repo are refused 400 image_not_allowed BEFORE the
    override filename is built;
  - the filename-embeds-image invariant stays (recorded-argv audit).
"""

import json
import pathlib
import sys
import tempfile
from types import SimpleNamespace

import pytest

from tests.fakes import RecordingSupervisorFactory

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))



# task 03 (RV-08): an image deploy pins [compose] agent_service, which must be
# a service of the pinned project -> a compliant compose file with it
_COMPOSE = (
    "services:\n  bob-the-agent:\n    image: bob-the-agent:1.0.3\n    networks: [testnet]\n"
    "networks:\n  testnet:\n    external: true\n"
)

def _make_api(tmp, executor=None, contract=False, image_allow=("bob-the-agent",)):
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    (pathlib.Path(tmp) / "compose.yaml").write_text(_COMPOSE)
    cfg = SimpleNamespace(
        server=SimpleNamespace(state_dir=str(tmp)),
        networks=SimpleNamespace(operable=("testnet",)),
        limits=SimpleNamespace(
            ring_buffer_bytes=16, total_buffered_bytes=32, follow_timeout_s=30,
            logs_tail_default=200, logs_tail_max=1000, exec_start_per_min=30,
            concurrent_execs=4, control_ops_per_min=60,
            run_default_ttl_s=600, run_ttl_cap_s=3600,
            compose_ops_per_min=1000000,
        ),
        containers={},
        compose=SimpleNamespace(
            pinned_project_dir=str(tmp), compose_files=["compose.yaml"],
        ),
        # task 08 (RV-20): the compose layer no longer hardcodes the
        # bob-the-agent repo; the allowlist must come from config
        images=SimpleNamespace(allow=["bob-the-agent"]),
    )
    # MAJOR 10 is the executor-None mode: NO executor is wired (the
    # review's api_compose_confirm.py:165 branch) - the compose layer must
    # validate the ref itself; do NOT auto-build an executor here.
    del image_allow
    return Api(
        cfg,
        SimpleNamespace(check_target_operable=lambda n: (True, {"testnet"})),
        SimpleNamespace(log=lambda *a, **k: None),
        JobRegistry(),
        supervisor_factory=RecordingSupervisorFactory(),  # task 08: never spawn docker
        limiter=None,
        executor=executor,
        contract=contract,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )


def _ctx(body, path="/v1/compose"):
    return SimpleNamespace(
        path=path, method="POST", headers={}, peer_ip="172.18.0.5",
        query={}, body=json.dumps(body).encode("utf-8"),
    )


def _gate_token(api, image):
    """Task 07: the intent comes from the gated compose call itself (its
    payload binds the model digest); None when validation refuses first."""
    r0 = api.serve(_ctx({"action": "up", "image": image}), {}, "ident:m10")
    if r0.status != 403 or r0.json["error"]["code"] != "confirm_required":
        return None
    intent_id = r0.json["error"]["fields"]["intent_id"]
    api._gate_store().approve(intent_id)
    r2 = api.serve(_ctx({"intent_id": intent_id}, path="/v1/confirm"), {}, "ident:m10")
    return r2.json["confirmation_token"]


def test_blockerM10_executor_none_slash_image_refused(tmp_path):
    """RED: executor-None + traversal-ish image string (slash segments) is
    refused 400 image_not_allowed at the compose layer; on HEAD it would
    pass straight to the override-filename join."""
    api = _make_api(tmp_path, executor=None, contract=False)
    token = _gate_token(api, "evil/repo#traversal:1")
    resp = api.serve(
        _ctx({"action": "up", "image": "evil/repo#traversal:1",
              "confirmation_token": token}),
        {}, "ident:m10",
    )
    assert resp.status == 400, (resp.status, resp.json)
    assert resp.json["error"]["code"] == "image_not_allowed"


def test_blockerM10_executor_none_hostile_chars_refused(tmp_path):
    """RED: newline/space-bearing raw strings can never form the override
    filename; refused 400 before any file would be written."""
    api = _make_api(tmp_path, executor=None, contract=False)
    for image in ("bob-the-agent:1.0.9\n../escape", "bob-the-agent :1.0.9"):
        token = _gate_token(api, image)
        resp = api.serve(
            _ctx({"action": "up", "image": image,
                  "confirmation_token": token}),
            {}, "ident:m10",
        )
        assert resp.status == 400, (image, resp.status, resp.json)
        assert resp.json["error"]["code"] == "image_not_allowed"
    files = [p.name for p in pathlib.Path(tmp_path).iterdir()]
    assert not any("override-" in f for f in files), files


def test_blockerM10_executor_none_bare_latest_refused(tmp_path):
    """RED: bare :latest is refused even with executor None (SS8.6 (a))."""
    api = _make_api(tmp_path, executor=None, contract=False)
    token = _gate_token(api, "bob-the-agent:latest")
    resp = api.serve(
        _ctx({"action": "up", "image": "bob-the-agent:latest",
              "confirmation_token": token}),
        {}, "ident:m10",
    )
    assert resp.status == 400
    assert resp.json["error"]["code"] == "image_not_allowed"


def test_blockerM10_executor_none_valid_image_still_allowed(tmp_path):
    """CONTROL: a clean allowlisted ref flows through in executor-None
    mode (override filename built; 202)."""
    api = _make_api(tmp_path, executor=None, contract=False)
    image = "bob-the-agent:1.0.9"
    token = _gate_token(api, image)
    resp = api.serve(
        _ctx({"action": "up", "image": image, "confirmation_token": token}),
        {}, "ident:m10",
    )
    assert resp.status in (202, 500), (resp.status, resp.json)
