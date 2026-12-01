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
import pathlib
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


# ---- P2 fix round (fix-spec items 1 + 2, WP1 RED additions) ----
#
# Binding contracts pinned here (WP2 implements):
#   - Item 1 (row 41 pinning guard): the API layer pins network = operable[0]
#     and IGNORES a smuggled "network" body key; the audit run row carries
#     `networks` (the created container's attached networks, pinned §8.9) and
#     `target`; and dockerctl.dockerctl exposes the module-level accessor
#     _fake_net_create_records() (read-only copy; entries = create argv lists
#     starting with "create", carrying --network and its value).
#   - Item 2 (row 31): GET /v1/logs?...&follow=true streams JSONL: canned
#     lines first as {"event":"chunk","data":"<line>"} lines (keys exactly
#     {event, data}), then — at the fixture follow deadline (2 s) — the last
#     line is byte-exact {"event":"end","reason":"timeout"}. Without the
#     follow param the response is UNCHANGED (row 30 keeps byte-for-byte
#     shape).
#
# The `test_row41_*` INVERSION lives here (contract side): the daemon-side
# create NEVER carries host/bridge/default.


def post_run_smuggled_network(fake_daemon, contract_env, image, argv, network):
    # POST /v1/run with a SMUGGLED "network" body key: the API must ignore
    # it (pinning lives at the API layer, operable[0]).
    body = {"image": image, "argv": argv, "network": network}
    return fake_daemon.client.request(
        "POST",
        "/v1/run",
        token=contract_env.token,
        override_ip=MEMBER_IP,
        body=json.dumps(body),
    )


def test_row41_run_network_pinned_from_operable(fake_daemon, contract_env):
    # Row 41 (BLOCKER): smuggled "network" body keys (host AND bridge) must
    # be ignored; the create pinning is operable[0] == "testnet" (the fixture
    # operable list is exactly ["testnet"]). Asserted on the daemon-side
    # audit record + the FakeNetRunner create-argv surface.
    fake_daemon.ensure_started()
    from dockerctl import dockerctl as dctl_mod

    audit_path = pathlib.Path(contract_env.state_dir) / "audit" / "audit.jsonl"
    try:
        prev_records = list(dctl_mod._fake_net_create_records())
    except AttributeError:
        prev_records = []  # RED state: the WP2 accessor does not exist yet

    st, body = post_run_smuggled_network(fake_daemon, contract_env, IMG, ["true"], "host")
    assert st == 202, (st, body)
    assert set(body) == {"container_id", "job_id"}, body
    st, body2 = post_run_smuggled_network(fake_daemon, contract_env, IMG, ["true"], "bridge")
    assert st == 202, (st, body2)
    assert set(body2) == {"container_id", "job_id"}, body2

    # Daemon-side audit 'request' rows (outcome ok) run rows carry
    # networks (pinned §8.9) + target; the smuggled key must not leak.
    rows = [
        json.loads(ln)
        for ln in audit_path.read_text().splitlines()
        if ln.strip()
    ]
    run_rows = [
        r
        for r in rows
        if r.get("endpoint") == "/v1/run"
        and r.get("method") == "POST"
        and r.get("outcome") == "ok"
        and r.get("target") == IMG
    ]
    assert len(run_rows) >= 2, run_rows[-2:]
    latest = run_rows[-1]
    assert latest["networks"] == ["testnet"], latest
    assert latest["target"] == IMG, latest

    # FakeNetRunner create-argv surface (module-level read-only accessor):
    new_records = [r for r in dctl_mod._fake_net_create_records() if r not in prev_records]
    assert len(new_records) >= 2, new_records
    for argv in new_records:
        assert argv[:1] == ["create"], argv
        assert "--network" in argv, argv
        value = argv[argv.index("--network") + 1]
        assert value == "testnet", argv
        assert value not in {"host", "bridge", "default"}, argv


def test_row31_logs_follow_bounded_deadline(fake_daemon, contract_env):
    # Row 31 (BLOCKER): follow mode streams JSONL with a bounded deadline:
    # the 3 canned log lines as chunk lines first, then the pinned terminal
    # marker byte-exact as the LAST line when the deadline (fixture 2 s)
    # expires.
    fake_daemon.ensure_started()
    st, body = fake_daemon.client.request(
        "GET",
        "/v1/logs?container=bob-the-agent&follow=true",
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200, (st, body)
    assert isinstance(body, str), "follow body must be JSONL text: %r" % (type(body),)
    lines = [ln for ln in body.splitlines() if ln.strip()]
    assert lines, "empty follow body"
    assert lines[-1] == '{"event":"end","reason":"timeout"}', lines[-1]

    chunk_lines = [ln for ln in lines if ln != lines[-1]]
    parsed = [json.loads(ln) for ln in chunk_lines]
    assert parsed, "expected chunk lines"
    chunk_events = [e for e in parsed]
    for e in chunk_events:
        assert set(e) == {"event", "data"}, e
        assert e["event"] == "chunk"
        assert isinstance(e["data"], str)
    # The chunk sequence carries the canned lines in order (>= 1 chunk).
    datas = [e["data"] for e in chunk_events if e.get("event") == "chunk"]
    canned = ["log-line-1", "log-line-2", "log-line-3"]
    assert len(datas) == len(canned), datas
    idx = 0
    for item in canned:
        assert datas[idx] == item, datas
        idx += 1
