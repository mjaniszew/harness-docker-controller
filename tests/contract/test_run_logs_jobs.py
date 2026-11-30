# WP1 RED tests: plan §6 P2 matrix rows 24-32 + 41 + rows 10/11 API surface
# + row 36 (run / logs / jobs + rate limiting over the HTTPS contract daemon;
# HTTP API only).
#
# Status codes and payload shapes pinned here (WP2 implements):
#   POST /v1/run {"image","argv","ttl_s"?}
#       -> 202 {"container_id": ..., "job_id": ...}   (exact key set)
#       image not allowlisted / bare :latest -> 400 image_not_allowed
#       ttl_s above the 3600 cap -> 400 invalid_argument
#   GET /v1/logs?container=<name>[&tail=N]
#       -> 200 {"container": ..., "lines": [...], "truncated": bool}
#       non-operable target -> 403 scope_denied; engine-absent -> 404
#       container_not_found
#   Rate limiting (rows 10/11): 30 POST /v1/exec within the window fill the
#       exec-start bucket of the CALLER's identity; the 31st -> 429
#       rate_limited with fields.retry_after_s. 4 concurrent execs fill
#       concurrent_execs=4; the 5th -> 429 (row 29).
#   Error bodies: {"error": {"code": str, "message": str, "fields": dict}}
#   (row 36; helper assert_error_shape, duplicated per file per convention).
#
# Contract-mode fake-exec argv semantics used:
#   ["true"] -> immediate 0 exit; ["sleep","N"] -> stays running (cancellable).
#
# Ordering: the concurrency-cap test (test_zz_concurrency_cap_shared_run_exec)
# and the exec-start burst test (test_zzz_exec_start_bucket) run LAST — zzz
# uses a DEDICATED SECOND AUTH KEY (contract_env.token2, added additively to
# the fixture ini) so the burst never poisons the primary identity's bucket.

import json
import threading
import time

import pytest

MEMBER_IP = "172.18.0.5"
IMG = "bob-the-agent:1.0.4"


def assert_error_shape(body):
    # Row 36: every error response body matches
    # {"error": {"code": ..., "message": str, "fields": dict}}.
    assert isinstance(body, dict) and set(body) == {"error"}
    err = body["error"]
    assert isinstance(err, dict) and set(err) == {"code", "message", "fields"}
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str)
    assert isinstance(err["fields"], dict)


def post_run(fake_daemon, contract_env, image, argv, ttl_s=None):
    body = {"image": image, "argv": argv}
    if ttl_s is not None:
        body["ttl_s"] = ttl_s
    return fake_daemon.client.request(
        "POST",
        "/v1/run",
        token=contract_env.token,
        override_ip=MEMBER_IP,
        body=json.dumps(body),
    )


def post_exec(fake_daemon, token, container, argv, timeout_s=None):
    body = {"container": container, "argv": argv}
    if timeout_s is not None:
        body["timeout_s"] = timeout_s
    return fake_daemon.client.request(
        "POST",
        "/v1/exec",
        token=token,
        override_ip=MEMBER_IP,
        body=json.dumps(body),
    )


def test_row24_run_image_not_allowed(fake_daemon, contract_env):
    fake_daemon.ensure_started()
    st, body = post_run(fake_daemon, contract_env, "evil/img", ["true"])
    assert st == 400 and body["error"]["code"] == "image_not_allowed", body
    assert_error_shape(body)


def test_row25_run_bare_latest_rejected(fake_daemon, contract_env):
    fake_daemon.ensure_started()
    st, body = post_run(fake_daemon, contract_env, "bob-the-agent:latest", ["true"])
    assert st == 400 and body["error"]["code"] == "image_not_allowed", body
    assert_error_shape(body)


def test_row26_run_returns_container_and_job(fake_daemon, contract_env):
    fake_daemon.ensure_started()
    st, body = post_run(fake_daemon, contract_env, IMG, ["true"])
    assert st == 202, (st, body)
    assert set(body) == {"container_id", "job_id"}, body
    assert isinstance(body["container_id"], str) and body["container_id"]
    assert isinstance(body["job_id"], str) and body["job_id"]
    time.sleep(0.5)  # let the fake run finish before later tests use the caps


def test_row41_run_network_pinned_202_shape(fake_daemon, contract_env):
    # Row 41 (API part): the operable-network pinning itself is asserted
    # unit/executor-side; at API level the run happens and answers the exact
    # 202 shape {"container_id", "job_id"}.
    fake_daemon.ensure_started()
    st, body = post_run(fake_daemon, contract_env, IMG, ["true"])
    assert st == 202, (st, body)
    assert set(body) == {"container_id", "job_id"}, body
    time.sleep(0.5)


def test_row27_run_ttl_cap(fake_daemon, contract_env):
    fake_daemon.ensure_started()
    st, body = post_run(fake_daemon, contract_env, IMG, ["true"], ttl_s=9999)
    assert st == 400 and body["error"]["code"] == "invalid_argument", body
    assert_error_shape(body)


def test_row30_run_logs_shape(fake_daemon, contract_env):
    # Row 30: /v1/logs default tail and an oversized tail both answer 200
    # with {container, lines, truncated} (server clips to its cap silently).
    fake_daemon.ensure_started()
    for query in ("?container=bob-the-agent", "?container=bob-the-agent&tail=5000"):
        st, body = fake_daemon.client.request(
            "GET",
            "/v1/logs" + query,
            token=contract_env.token,
            override_ip=MEMBER_IP,
        )
        assert st == 200, (query, body)
        assert set(body) == {"container", "lines", "truncated"}, body
        assert body["container"] == "bob-the-agent"
        assert isinstance(body["lines"], list)
        assert isinstance(body["truncated"], bool)
        assert all(isinstance(ln, str) for ln in body["lines"])


def test_row32_run_logs_scope_and_missing(fake_daemon, contract_env):
    # Row 32: logs for a non-operable target -> 403 scope_denied; for a
    # legal, containers-map-listed but engine-absent name -> 404
    # container_not_found.
    fake_daemon.ensure_started()
    st, body = fake_daemon.client.request(
        "GET",
        "/v1/logs?container=onlynet-b",
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 403 and body["error"]["code"] == "scope_denied", body
    assert_error_shape(body)

    st, body = fake_daemon.client.request(
        "GET",
        "/v1/logs?container=ghost-svc",
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 404 and body["error"]["code"] == "container_not_found", body
    assert_error_shape(body)


def test_zz_concurrency_cap_shared_run_exec(fake_daemon, contract_env):
    # Row 29 (API surface): 4 concurrent execs fill the shared cap; the 5th
    # -> 429 rate_limited. All four live jobs are DELETEd on the way out so
    # the slots are free for the rest of the module.
    fake_daemon.ensure_started()
    token = contract_env.token
    results = [None] * 5
    barrier = threading.Barrier(5)

    def worker(i):
        try:
            barrier.wait(timeout=10)
            results[i] = post_exec(fake_daemon, token, "bob-the-agent", ["sleep", "30"], timeout_s=60)
        except Exception as exc:  # keep the join bounded
            results[i] = (0, {"exception": repr(exc)})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    ok = [r for r in results if r and r[0] == 202]
    throttled = [r for r in results if r and r[0] == 429]
    assert len(ok) == 4, results
    assert len(throttled) == 1, results
    assert_error_shape(throttled[0][1])
    assert throttled[0][1]["error"]["code"] == "rate_limited"

    for status, body in ok:
        st, del_body = fake_daemon.client.request(
            "DELETE",
            "/v1/exec/%s" % body["job_id"],
            token=token,
            override_ip=MEMBER_IP,
        )
        assert st == 200, del_body


def test_zzz_exec_start_bucket(fake_daemon, contract_env):
    # Rows 10/11 (API surface): exactly 30 exec starts are accepted for a
    # FRESH identity (Bearer contract_env.token2, additively wired in the
    # fixture ini); the 31st within the 60 s window is throttled with a
    # retry_after_s hint. Runs LAST in this file by design.
    fake_daemon.ensure_started()
    token2 = contract_env.token2

    accepted = 0
    for _ in range(30):
        st, body = post_exec(fake_daemon, token2, "bob-the-agent", ["true"], timeout_s=30)
        assert st == 202, (accepted, st, body)
        accepted += 1
        time.sleep(0.1)  # let each instant-exit job release its slot
    assert accepted == 30

    st, body = post_exec(fake_daemon, token2, "bob-the-agent", ["true"], timeout_s=30)
    assert st == 429, body
    assert_error_shape(body)
    assert body["error"]["code"] == "rate_limited"
    retry = body["error"]["fields"].get("retry_after_s")
    assert isinstance(retry, (int, float)) and retry > 0
