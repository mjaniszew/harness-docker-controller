# P2R2 WP1 RED-first test (review M4 PARTIAL remainder, API-level mapping
# the review explicitly found untested): the SYNCHRONOUS /v1/run branch
# (contract=True -> run_ephemeral(wait_for_exit=True), api.py:811-857) must
# map a post-create TTL expiry to 503 with error.code == "run_ttl_expired",
# the row state "lost" and error_code "run_ttl_expired" (NEVER exit 0,
# NEVER an internal 500). The wait here fails by RAISING a runner exception
# (the seam contract: a raising runner (TimeoutExpired/OSError) behaves
# like a sliced wait — bounded retry until the deadline), while a fake
# clock jumps past the ttl mid-flight. On unmodified code the exception
# escapes _run_start -> 500 internal_error with the row left "running" —
# RED until WP2 wires the slice loop + exception handling.
#
# Api-direct (HTTP-transport-free): _cfg/_ScopeStub/_NoopAudit style copied
# from tests/unit/test_api_memory_bounds.py (NOT imported). Runner stubs
# return 3-tuples (rc, stdout, stderr) per the binding. Repo convention:
# dockerctl imports INSIDE test functions (RED-first).

import json
import subprocess
import threading
import time
from types import SimpleNamespace

IDENT = "config:test-ttlmap-ident"
IMG = "bob-the-agent:1.0.4"


def assert_error_shape(body):
    # Same pinned error-body shape as the contract files (row 36).
    assert isinstance(body, dict) and set(body) == {"error"}
    err = body["error"]
    assert isinstance(err, dict) and set(err) == {"code", "message", "fields"}
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str)
    assert isinstance(err["fields"], dict)


def _limits(**over):
    base = dict(
        ring_buffer_bytes=16,
        total_buffered_bytes=32,
        follow_timeout_s=30,
        logs_tail_default=200,
        logs_tail_max=1000,
        exec_start_per_min=30,
        concurrent_execs=4,
        control_ops_per_min=60,
        run_default_ttl_s=600,
        run_ttl_cap_s=3600,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _cfg(limits):
    return SimpleNamespace(
        containers={"c": "^c$"},
        networks=SimpleNamespace(operable=("n",)),
        limits=limits,
    )


class _ScopeStub:
    def check_target_operable(self, container_name):
        return (True, {"n"})


class _NoopAudit:
    def log(self, *args, **kwargs):
        pass


def _ctx(path, method="POST", body=None):
    return SimpleNamespace(
        path=path,
        method=method,
        headers={},
        peer_ip="172.18.0.5",
        query={},
        body=(json.dumps(body).encode("utf-8") if body is not None else None),
    )


def test_post_create_ttl_maps_503_run_ttl_expired():
    # M4 remainder (API-level): contract=True POST /v1/run with a post-create
    # wait that fails by RAISING (runner exception = sliced wait, retried in
    # a bounded way until the deadline) and a fake clock tripping the ttl
    # -> 503 run_ttl_expired; row state lost, error_code run_ttl_expired,
    # exit_code None.
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.executor import DockerExecutor
    from dockerctl.jobs import JobRegistry

    jumped = threading.Event()

    def fake_clock():
        return time.monotonic() + (1000.0 if jumped.is_set() else 0.0)

    def runner(argv, timeout_s=None):
        if argv[:1] == ["create"]:
            return (0, "cid-api-ttl\n", "")
        if argv[:1] == ["wait"]:
            time.sleep(0.05)
            raise subprocess.TimeoutExpired(cmd="docker wait", timeout=30)
        return (0, "", "")

    executor = DockerExecutor(
        runner=runner, argv_allowlist=["bob-the-agent"], clock=fake_clock
    )
    api = Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        limiter=None,
        executor=executor,
        contract=True,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat", "x"])  # task 07: default-deny,
    )
    threading.Timer(0.5, jumped.set).start()

    body = {"image": IMG, "argv": ["x"], "ttl_s": 1}
    resp = api.serve(_ctx("/v1/run", body=body), {}, IDENT)

    assert resp.status == 503, (resp.status, resp.json)
    assert_error_shape(resp.json)
    assert resp.json["error"]["code"] == "run_ttl_expired", resp.json
    rows = api.registry.all_records()
    assert len(rows) == 1, rows
    assert rows[0]["state"] == "lost", rows
    assert rows[0]["error_code"] == "run_ttl_expired", rows
    assert rows[0]["exit_code"] is None, rows
