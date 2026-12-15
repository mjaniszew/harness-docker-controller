# P2R2 WP1 RED-first tests (review NEW-ISSUE #1 from Run A, MAJOR):
# epilogue terminal-overwrite regression.
#
# Defect pinned RED: dockerctl/api.py _epilogue exception handlers call
# registry.update(state=lost, ...) UNCONDITIONALLY — a run job cancelled
# (DELETE) while the epilogue docker-wait is in flight flips
# cancelled->lost deterministically (reproduced live on HEAD by the
# reviewer's probe N2: runner whose wait sleeps 0.4 s then returns rc=125;
# start /v1/run contract=False real-async path, DELETE at +0.05 s, sleep
# 0.8 s -> final state lost/run_create_failed. WRONG: must stay cancelled).
#
# Binding for WP2: implement the current-state check in _epilogue (update
# only from a non-terminal current state, e.g. only call registry.update
# when rec.state == RUNNING, or add a compare-and-set under the registry
# lock in JobRegistry.update) — the docstring/comment must note the
# invariant: NEVER overwrite a terminal row from the epilogue.
#
# test_non_terminal_state_allows_epilogue_update is the CONTROL: with NO
# cancel, wait rc=125 must still drive the row to lost/run_create_failed —
# intentionally already green on unmodified code (the guard must not break
# the normal failure path).
#
# Shapes mirror probe N2 and the _cfg/_ScopeStub/_NoopAudit style of
# tests/unit/test_api_memory_bounds.py (small helpers copied, NOT imported).
# Runner stubs return 3-tuples (rc, stdout, stderr) per the binding.
# Repo convention: dockerctl imports INSIDE test functions (RED-first).

import json
import threading
import time
from types import SimpleNamespace

IDENT = "config:test-epi-ident"
IMG = "img:1"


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


def _epi_runner():
    # 3-tuple stub (probe N2 shape): create succeeds; every wait call
    # sleeps 0.4 s then returns rc=125 (the runner-level failure of a
    # docker-wait killed mid-flight).
    def runner(argv):
        if argv[:1] == ["create"]:
            return (0, "cid-epi-1\n", "")
        if argv[:1] == ["wait"]:
            time.sleep(0.4)
            return (125, "", "docker CLI failed")
        return (0, "", "")

    return runner


def _make_api(executor):
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    return Api(
        _cfg(_limits()),
        _ScopeStub(),
        _NoopAudit(),
        JobRegistry(),
        limiter=None,
        executor=executor,
        contract=False,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat", "x"])  # task 07: default-deny,
    )


def _start_run(api):
    resp = api.serve(_ctx("/v1/run", body={"image": IMG, "argv": ["x"]}), {}, IDENT)
    assert resp.status == 202, (resp.status, resp.json)
    return resp.json["job_id"]


def _cancel(api, job_id):
    resp = api.serve(_ctx("/v1/exec/%s" % job_id, method="DELETE"), {}, IDENT)
    assert resp.status == 200 and resp.json["state"] == "cancelled", (
        resp.status,
        resp.json,
    )


def test_cancelled_row_survives_epilogue_executor_error():
    # Probe N2 mirrored exactly: DELETE at +0.05 s while the epilogue's
    # failing docker-wait (rc=125 after 0.4 s) is in flight; the final
    # registry row MUST still be "cancelled" (not lost) and error_code must
    # NOT be run_create_failed. Unmodified code overwrites the cancelled
    # row from the _epilogue ExecutorError handler — RED until the
    # current-state check lands in _epilogue.
    from dockerctl.executor import DockerExecutor

    executor = DockerExecutor(runner=_epi_runner(), argv_allowlist=["img"])
    api = _make_api(executor)
    job_id = _start_run(api)

    time.sleep(0.05)
    _cancel(api, job_id)
    time.sleep(0.8)  # let the epilogue's failing wait land

    final = api.registry.get(job_id)
    assert final is not None
    # Invariant under test: never overwrite a terminal row from the epilogue.
    assert final["state"] == "cancelled", final
    assert final.get("error_code") not in ("run_create_failed", "run_failed"), final


def test_cancelled_row_survives_epilogue_ttl_expiry():
    # Same shape but the epilogue's wait hits a TTL deadline: a fake clock
    # jumps past the deadline mid-flight (TtlExceeded path). The final row
    # state stays "cancelled", error_code must NOT be run_ttl_expired, and
    # exit_code stays whatever the cancel left (None). Unmodified code
    # overwrites the cancelled row from the _epilogue TtlExceeded handler
    # — RED until the current-state check lands in _epilogue.
    from dockerctl.executor import DockerExecutor

    jumped = threading.Event()

    def fake_clock():
        return time.monotonic() + (1000000.0 if jumped.is_set() else 0.0)

    executor = DockerExecutor(
        runner=_epi_runner(), argv_allowlist=["img"], clock=fake_clock
    )
    api = _make_api(executor)
    job_id = _start_run(api)

    time.sleep(0.05)
    _cancel(api, job_id)
    time.sleep(0.1)  # the epilogue's deadline is computed pre-jump; jump now
    jumped.set()
    time.sleep(0.8)

    final = api.registry.get(job_id)
    assert final is not None
    # Invariant under test: never overwrite a terminal row from the epilogue.
    assert final["state"] == "cancelled", final
    assert final.get("error_code") != "run_ttl_expired", final
    assert final.get("exit_code") is None, final


def test_non_terminal_state_allows_epilogue_update():
    # CONTROL (intentionally already green on unmodified code — reported as
    # such): with NO cancel, the epilogue wait failing rc=125 while the
    # deadline is far away must still drive the row to
    # lost/run_create_failed; WP2's current-state guard must not break the
    # normal failure path.
    from dockerctl.executor import DockerExecutor

    executor = DockerExecutor(runner=_epi_runner(), argv_allowlist=["img"])
    api = _make_api(executor)
    job_id = _start_run(api)

    time.sleep(0.8)  # no cancel: the failing wait lands on a RUNNING row

    final = api.registry.get(job_id)
    assert final["state"] == "lost", final
    # task 02: a docker wait failure AFTER a successful create+start is
    # 'run_failed' (run_create_failed is reserved for create itself)
    assert final.get("error_code") == "run_failed", final
