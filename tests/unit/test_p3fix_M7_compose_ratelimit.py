"""P3-fix RED-FIRST tests for MAJOR 7: compose_ops_per_min is parsed by
config (default 2) but never enforced -- the RateLimiter only carries
start/control/concurrency buckets and dockerctl.py wires only three knobs.

RED binding:
  - middleware: RateLimiter gains compose_ops_per_min (constructor default
    2) exposed as acquire_compose(identity) -- a fixed-window bucket like
    the others; a 3rd acquire inside the 60s window raises RateLimited
    with a positive numeric retry_after_s; after a >=60s clock advance
    another acquire succeeds;
  - api: acquire_compose must fire at the top of _compose_execute -- AFTER
    the single-use token consumption (so the confirm-gate invariant "2
    compose POSTs per token flow, the 2nd -> confirm_expired" survives);
    executor=None, contract=False, real RateLimiter injected;
  - api: the 3rd rapid gated compose POST in one window -> 429 with body
    error code 'rate_limited'.
"""

import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

from tests.fakes import RecordingSupervisorFactory

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


def _clock_state(start=0.0):
    return {"now": float(start)}


def _limiter(clock_state=None, **kw):
    from dockerctl.middleware import RateLimiter
    kwargs = dict(
        exec_start_per_min=30, concurrent_execs=4, control_ops_per_min=60,
    )
    kwargs.update(kw)
    if clock_state is None:
        return RateLimiter(**kwargs)
    return RateLimiter(clock=lambda: clock_state["now"], **kwargs)


# ---- (a) limiter level, injected clock ----

def test_limiter_compose_bucket_explicit_cap_of_two():
    cs = _clock_state()
    rl = _limiter(cs, compose_ops_per_min=2)
    rl.acquire_compose("ident:m7")
    rl.acquire_compose("ident:m7")
    with pytest.raises(Exception) as ei:
        rl.acquire_compose("ident:m7")
    from dockerctl.middleware import RateLimited
    assert isinstance(ei.value, RateLimited)
    assert isinstance(float(ei.value.retry_after_s), float)
    assert float(ei.value.retry_after_s) > 0
    cs["now"] += 60.0
    rl.acquire_compose("ident:m7")  # window reset re-opens the bucket


def test_limiter_compose_bucket_constructor_default_is_two():
    cs = _clock_state()
    rl = _limiter(cs)  # NO compose_ops_per_min kwarg: default must be 2
    rl.acquire_compose("ident:m7")
    rl.acquire_compose("ident:m7")
    from dockerctl.middleware import RateLimited
    with pytest.raises(RateLimited):
        rl.acquire_compose("ident:m7")


# ---- (b)/(c) api level: real limiter, gate flow x3 ----


# task 03 (RV-08): an image deploy pins [compose] agent_service, which must be
# a service of the pinned project -> a compliant compose file with it
_COMPOSE = (
    "services:\n  bob-the-agent:\n    image: bob-the-agent:1.0.3\n    networks: [testnet]\n"
    "networks:\n  testnet:\n    external: true\n"
)

def _make_api(tmp, limiter):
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
    return Api(
        cfg,
        SimpleNamespace(check_target_operable=lambda n: (True, {"testnet"})),
        SimpleNamespace(log=lambda *a, **k: None),
        JobRegistry(),
        supervisor_factory=RecordingSupervisorFactory(),  # task 08: never spawn docker
        limiter=limiter,
        executor=None,
        contract=False,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )


def _ctx(body, path="/v1/compose"):
    return SimpleNamespace(
        path=path, method="POST", headers={}, peer_ip="172.18.0.5",
        query={}, body=json.dumps(body).encode("utf-8"),
    )


def _gate_token(api, image, ident):
    """Task 07: the intent comes from the gated compose call itself (its
    payload binds the model digest); None when validation refuses first."""
    r0 = api.serve(_ctx({"action": "up", "image": image}), {}, ident)
    if r0.status != 403 or r0.json["error"]["code"] != "confirm_required":
        return None
    intent_id = r0.json["error"]["fields"]["intent_id"]
    api._gate_store().approve(intent_id)
    r2 = api.serve(_ctx({"intent_id": intent_id}, path="/v1/confirm"), {}, ident)
    return r2.json["confirmation_token"]


def test_api_third_rapid_gated_compose_is_429_rate_limited(tmp_path):
    """(c) RED: three rapid token-gated compose POSTs; the first two flow
    through (202, or 202/500 contract-mode outcome), the 3rd is 429
    rate_limited -- enforcement lives in _compose_execute (AFTER the
    single-use token consumption), not before the gate."""
    from dockerctl.middleware import RateLimiter
    rl = RateLimiter(
        compose_ops_per_min=2, exec_start_per_min=30, concurrent_execs=4,
        control_ops_per_min=60,
    )
    api = _make_api(tmp_path, rl)
    ident = "ident:m7"
    image = "bob-the-agent:1.0.9"
    responses = []
    for _ in range(3):
        token = _gate_token(api, image, ident)
        responses.append(api.serve(
            _ctx({"action": "up", "image": image,
                  "confirmation_token": token}),
            {}, ident,
        ))
    assert responses[0].status in (202, 500), (responses[0].status, responses[0].json)
    assert responses[1].status in (202, 500), (responses[1].status, responses[1].json)
    assert responses[2].status == 429, (responses[2].status, responses[2].json)
    assert responses[2].json["error"]["code"] == "rate_limited", responses[2].json
    assert responses[2].json["error"]["fields"]["retry_after_s"] > 0, (
        responses[2].json,
    )
