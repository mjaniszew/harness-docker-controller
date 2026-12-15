# P2 fix round WP1 RED tests (fix-spec item 8 + minors M2/M6): Api-direct
# unit surface for memory-bounded admission, terminal release, run-side slot
# accounting and the run-cancel rm-through-seam.
#
# Binding contracts pinned here (WP2 implements in dockerctl/api.py et al.):
#   - Api.__init__ reads total_buffered_bytes (default 33554432) and tracks a
#     lock-protected counter self._bytes_held holding the WORST-CASE buffered
#     byte estimate of LIVE jobs; only exec jobs allocate rings (2 x
#     ring_buffer_bytes per job) — run admission is unchanged.
#   - Admission (BEFORE _acquire_start_slots): if self._bytes_held + estimate
#     > self._total_bytes -> ApiError 503 daemon_busy ("memory bound
#     exceeded").
#   - The counter increments in _exec_start right after a successful start
#     and decrements exactly once per job when the record goes terminal
#     (_on_job_exit / cancel paths); the spawn-failure path never increments.
#   - Run rows record container_id (item M2) and DELETE /v1/exec/{id} for
#     kind=="run" jobs removes the container through the executor seam
#     (["rm", "-f", "<cid>"] recorded) before flipping the state.
#   - M6: run-kind starts count against the per-identity concurrency cap and
#     HOLD that slot while the run is still waiting (limiter cap pinned 4).
#   - Recording supervisor factory (binding decision A): records its inputs
#     and returns a REAL JobSupervisor built with the exact argv received.
#   - Runner stubs in NEW tests return 3-tuples (rc, stdout, stderr) per the
#     item 7.3 binding.
#
# Api-direct means HTTP-transport-free: built-in ctx stubs + Api.serve().
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import json
import threading
import time
from types import SimpleNamespace

import pytest

IDENT = "config:test-mem-ident"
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


def _recording_sup_factory(recorded):
    # Binding decision A: record inputs, return a REAL JobSupervisor.
    # Task 08 (intentional): the Api always hands over the real
    # `docker exec ...` argv now; the contract shim substitution moved into
    # tests.fakes.ShimSupervisorFactory (a real JobSupervisor running the
    # stdin-fed Python shim), so no docker is ever spawned here.
    from tests.fakes import ShimSupervisorFactory

    shim = ShimSupervisorFactory()

    def factory(argv, timeout_s, ring_out, ring_err, on_exit=None, job_id=None,
                stdin_payload=None):
        recorded.append({"argv": list(argv), "job_id": job_id})
        return shim(argv, timeout_s, ring_out, ring_err, on_exit=on_exit,
                    job_id=job_id, stdin_payload=stdin_payload)

    return factory


def _wait_until(predicate, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_daemon_busy_admission_and_release():
    # Item 8.4: 1st exec 202 (bytes_held == 2 x ring_buffer_bytes == 32);
    # 2nd exec -> 503 daemon_busy (memory bound exceeded); after job1 goes
    # terminal (real instant-exit wait) bytes_held is back to 0 and a retry
    # exec is 202 again.
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    recorded = []
    api = Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        supervisor_factory=_recording_sup_factory(recorded),
        limiter=None,
        executor=None,
        contract=True,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )
    body = {"container": "c", "argv": ["true"], "timeout_s": 5}

    resp1 = api.serve(_ctx("/v1/exec", body=body), {}, IDENT)
    assert resp1.status == 202, (resp1.status, resp1.json)
    job1 = resp1.json["job_id"]
    assert api._bytes_held == 2 * 16 == 32

    resp2 = api.serve(_ctx("/v1/exec", body=body), {}, IDENT)
    assert resp2.status == 503, (resp2.status, resp2.json)
    assert_error_shape(resp2.json)
    assert resp2.json["error"]["code"] == "daemon_busy"

    assert _wait_until(
        lambda: api._bytes_held == 0
        and (api.registry.get(job1) or {}).get("state") == "exited"
    ), (api._bytes_held, api.registry.get(job1))

    resp3 = api.serve(_ctx("/v1/exec", body=body), {}, IDENT)
    assert resp3.status == 202, (resp3.status, resp3.json)


def test_spawn_failure_never_increments_bytes_held():
    # Item 8.4: a supervisor factory raising OSError -> the registry row goes
    # lost and bytes_held is unchanged (the increment happens only after a
    # successful start).
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    def raising_factory(*args, **kwargs):
        raise OSError("spawn boom")

    api = Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        supervisor_factory=raising_factory,
        limiter=None,
        executor=None,
        contract=True,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )
    body = {"container": "c", "argv": ["true"], "timeout_s": 5}
    resp = api.serve(_ctx("/v1/exec", body=body), {}, IDENT)
    assert resp.status == 500, (resp.status, resp.json)
    rows = api.registry.all_records()
    assert len(rows) == 1 and rows[0]["state"] == "lost", rows
    assert api._bytes_held == 0


def test_run_cancel_removes_container():
    # Minor M2: _cancel for kind=="run" jobs with a run-recorded container_id
    # calls the executor seam (rm -f recorded) before flipping state; the rm
    # failure must never bubble (200 + cancelled, no 500).
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.executor import DockerExecutor
    from dockerctl.jobs import JobRegistry

    def runner(argv):  # 3-tuple stub (binding for NEW tests)
        return (0, "", "")

    executor = DockerExecutor(runner=runner, argv_allowlist=["img"])
    api = Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        limiter=None,
        executor=executor,
        contract=False,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )
    # Model the WP2-registered run row: kind run + run-recorded container_id.
    api.registry.register(
        {
            "job_id": "r-m2",
            "kind": "run",
            "state": "running",
            "target": IMG,
            "created_at": "2026-01-01T00:00:00Z",
            "identity": IDENT,
            "container_id": "cid-m2",
        }
    )
    resp = api.serve(_ctx("/v1/exec/r-m2", method="DELETE"), {}, IDENT)
    assert resp.status == 200, (resp.status, resp.json)
    assert resp.json["state"] == "cancelled", resp.json
    assert ["rm", "-f", "cid-m2"] in executor.calls, executor.calls


def test_run_slot_counts_against_cap():
    # Minor M6 (row 29 run-side criterion, pinned Api-direct): a run whose
    # wait is BLOCKED (stub runner blocked on an event) HOLDS its concurrency
    # slot while waiting; fill to the limiter cap (4) -> the 5th start (exec
    # or run) -> 429 rate_limited; after release -> the 5th start is OK.
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.executor import DockerExecutor
    from dockerctl.jobs import JobRegistry
    from dockerctl.middleware import RateLimiter

    release_wait = threading.Event()

    def runner(argv):  # 3-tuple stub; the wait blocks on the event
        if argv[:1] == ["wait"]:
            release_wait.wait(5.0)
            return (0, "0\n", "")
        if argv[:1] == ["create"]:
            return (0, "cid-m6\n", "")
        return (0, "", "")

    executor = DockerExecutor(runner=runner, argv_allowlist=["bob-the-agent"])
    limiter = RateLimiter(
        exec_start_per_min=30, concurrent_execs=4, control_ops_per_min=60
    )
    api = Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        limiter=limiter,
        executor=executor,
        contract=False,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )
    body = {"image": IMG, "argv": ["true"]}

    accepted = []
    for _ in range(4):
        resp = api.serve(_ctx("/v1/run", body=body), {}, IDENT)
        assert resp.status == 202, (resp.status, resp.json)
        accepted.append(resp.json["job_id"])

    resp5 = api.serve(_ctx("/v1/run", body=body), {}, IDENT)
    assert resp5.status == 429, (resp5.status, resp5.json)
    assert_error_shape(resp5.json)
    assert resp5.json["error"]["code"] == "rate_limited"

    release_wait.set()
    assert _wait_until(lambda: limiter.held_concurrency(IDENT) == 0), (
        limiter.held_concurrency(IDENT)
    )
    resp6 = api.serve(_ctx("/v1/run", body=body), {}, IDENT)
    assert resp6.status == 202, (resp6.status, resp6.json)
