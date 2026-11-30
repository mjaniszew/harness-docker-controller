# WP1 RED tests: plan §6 P2 matrix rows 15-23 + row 36 (exec flow over the
# HTTPS contract daemon; HTTP API surface only — NO implementation internals).
#
# Status codes and payload shapes pinned here (WP2 implements):
#   POST /v1/exec      {"container": str, "argv": [str], "timeout_s": int?}
#       -> 202 {"job_id": ...}   (never blocks until exit)
#   GET /v1/exec/{job_id}  -> 200 status shape (BINDING):
#       {job_id, kind, state, exit_code, created_at, duration_ms, bytes_out,
#        bytes_err, buffers_lost}
#   GET /v1/exec/{job_id}/stream(?resume_from_stdout=N) -> 200 JSONL, each
#       line a dict; chunk events {seq:int, byte_offset:int, stream:str,
#       data:str} (stream in {stdout, stderr}, seq ascending; an event may
#       carry the extra key stream_lost:true); terminal line keys exactly
#       {exit_code:int, duration_ms:int}.
#   DELETE /v1/exec/{job_id} -> 200 {"job_id": ..., "state": "cancelled"}.
#   Error bodies: {"error": {"code": str, "message": str, "fields": dict}}
#   (row 36; helper assert_error_shape used by every negative test).
#
# Contract-mode fake-exec argv semantics used (binding for the runner seam):
#   ["true"]        -> exits 0, no output
#   ["echo", "..."] -> emits its argument (plus newline) on stdout, exits 0
#   ["sleep", "N"]  -> stays running N seconds (cancellable)

import json

import pytest

MEMBER_IP = "172.18.0.5"  # bob-the-agent on testnet (accept_from/operable)


def assert_error_shape(body):
    # Row 36: every error response body matches
    # {"error": {"code": ..., "message": str, "fields": dict}}.
    assert isinstance(body, dict) and set(body) == {"error"}
    err = body["error"]
    assert isinstance(err, dict) and set(err) == {"code", "message", "fields"}
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str)
    assert isinstance(err["fields"], dict)


def post_exec(fake_daemon, contract_env, container, argv, timeout_s=None):
    body = {"container": container, "argv": argv}
    if timeout_s is not None:
        body["timeout_s"] = timeout_s
    return fake_daemon.client.request(
        "POST",
        "/v1/exec",
        token=contract_env.token,
        override_ip=MEMBER_IP,
        body=json.dumps(body),
    )


def stream_events(body):
    # The stream endpoint answers JSONL; DaemonClient json-parses single-line
    # bodies transparently, so accept either shape.
    if isinstance(body, dict):
        return [body]
    assert isinstance(body, str), "stream body must be JSONL text: %r" % (type(body),)
    lines = [ln for ln in body.splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


def get_stream(fake_daemon, contract_env, job_id, query=""):
    return fake_daemon.client.request(
        "GET",
        "/v1/exec/%s/stream%s" % (job_id, query),
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )


def test_row15_exec_target_validation(fake_daemon, contract_env):
    # Row 15: target gating order pinned.
    #   illegal name shape      -> 400 invalid_container
    #   legal name not in the containers map -> 403 scope_denied
    #   legal name in the map but NOT on an operable network -> 403
    #       scope_denied (onlynet-b lives on othernet; othernet is not
    #       operable per the fixture ini)
    #   legal name in the map but absent from the engine -> 404
    #       container_not_found (ghost-svc)
    fake_daemon.ensure_started()

    st, body = post_exec(fake_daemon, contract_env, "bad name!", ["ls"])
    assert st == 400 and body["error"]["code"] == "invalid_container", body
    assert_error_shape(body)

    st, body = post_exec(fake_daemon, contract_env, "unknown-svc", ["ls"])
    assert st == 403 and body["error"]["code"] == "scope_denied", body
    assert_error_shape(body)

    st, body = post_exec(fake_daemon, contract_env, "onlynet-b", ["ls"])
    assert st == 403 and body["error"]["code"] == "scope_denied", body
    assert_error_shape(body)

    st, body = post_exec(fake_daemon, contract_env, "ghost-svc", ["ls"])
    assert st == 404 and body["error"]["code"] == "container_not_found", body
    assert_error_shape(body)


def test_row16_exec_argv_rejected(fake_daemon, contract_env):
    # Row 16: ["disallowed-arg", "x"] against bob-the-agent is rejected by
    # the argv rules -> 400 argv_not_allowed. The zero-spawn invariant is
    # asserted unit-side (row 24); here only the ERROR.
    fake_daemon.ensure_started()
    st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["disallowed-arg", "x"])
    assert st == 400 and body["error"]["code"] == "argv_not_allowed", body
    assert_error_shape(body)


def test_row17_exec_start_returns_202_job_id(fake_daemon, contract_env):
    # Row 17: a valid exec answers 202 with a parseable job_id; it must not
    # block until exit (the 5 s client timeout bounds it).
    fake_daemon.ensure_started()
    st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["true"], timeout_s=30)
    assert st == 202, (st, body)
    assert isinstance(body, dict)
    assert isinstance(body.get("job_id"), str) and body["job_id"]


def test_row18_exec_stream_jsonl_shape(fake_daemon, contract_env):
    # Row 18: the stream endpoint is JSONL; chunk events carry the four
    # fields with an allowed stream and ascending seq; the terminal event
    # carries exit_code/duration_ms.
    fake_daemon.ensure_started()

    # (a) zero-output job: only the terminal event is expected.
    _st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["true"], timeout_s=30)
    assert _st == 202
    st, sbody = get_stream(fake_daemon, contract_env, body["job_id"])
    assert st == 200
    events = stream_events(sbody)
    assert events, "empty stream body"
    terminal = events[-1]
    assert set(terminal) == {"exit_code", "duration_ms"}
    assert isinstance(terminal["exit_code"], int)
    assert isinstance(terminal["duration_ms"], int)

    # (b) output job: chunk events exist and are well-formed.
    _st, body2 = post_exec(
        fake_daemon, contract_env, "bob-the-agent", ["echo", "row18-payload"], timeout_s=30
    )
    assert _st == 202
    st, sbody2 = get_stream(fake_daemon, contract_env, body2["job_id"])
    assert st == 200
    events = stream_events(sbody2)
    chunks = [e for e in events if "seq" in e]
    terminal = events[-1]
    assert set(terminal) == {"exit_code", "duration_ms"}
    assert chunks, "expected chunk events for an emitting job: %r" % (events,)
    seqs = []
    for chunk in chunks:
        for key in ("seq", "byte_offset", "stream", "data"):
            assert key in chunk, chunk
        assert chunk["stream"] in {"stdout", "stderr"}
        assert isinstance(chunk["data"], str)
        assert isinstance(chunk["seq"], int)
        assert isinstance(chunk["byte_offset"], int)
        seqs.append(chunk["seq"])
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    # Terminal is the LAST event (after every chunk).
    assert "seq" not in terminal


def test_row19_exec_true_exit_zero(fake_daemon, contract_env):
    # Row 19: for argv ["true"] the terminal exit_code is 0.
    fake_daemon.ensure_started()
    _st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["true"], timeout_s=30)
    assert _st == 202
    st, sbody = get_stream(fake_daemon, contract_env, body["job_id"])
    assert st == 200
    terminal = stream_events(sbody)[-1]
    assert terminal["exit_code"] == 0


def test_row20_exec_stream_replay_from_offset_zero(fake_daemon, contract_env):
    # Row 20: reconnect with ?resume_from_stdout=0 replays at least the
    # previously seen chunk content, then the terminal event.
    fake_daemon.ensure_started()
    _st, body = post_exec(
        fake_daemon, contract_env, "bob-the-agent", ["echo", "resume-payload-mark"], timeout_s=30
    )
    assert _st == 202, body
    job_id = body["job_id"]

    st, sbody = get_stream(fake_daemon, contract_env, job_id)
    assert st == 200
    first = stream_events(sbody)
    assert any("seq" in e for e in first)

    # Reconnect with the pinned offset-param name: resume_from_stdout.
    st, rbody = get_stream(fake_daemon, contract_env, job_id, query="?resume_from_stdout=0")
    assert st == 200
    replay = stream_events(rbody)
    stdout_text = "".join(
        e["data"] for e in replay if e.get("stream") == "stdout"
    )
    assert "resume-payload-mark" in stdout_text, replay
    terminal = replay[-1]
    assert set(terminal) == {"exit_code", "duration_ms"}
    # The terminal is the last event (no chunk event after it).
    assert "seq" not in terminal


def test_row21_exec_buffer_lost_on_overflow(fake_daemon, contract_env):
    # Row 21: an emitting job whose output exceeds the per-stream ring cap
    # (5 MiB per the fixture limits) gets a stream_lost:true event BEFORE the
    # terminal; the status then shows buffers_lost: true.
    fake_daemon.ensure_started()
    big = "X" * (6 * 1024 * 1024)
    _st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["echo", big], timeout_s=30)
    assert _st == 202, body
    job_id = body["job_id"]

    st, sbody = get_stream(fake_daemon, contract_env, job_id)
    assert st == 200
    events = stream_events(sbody)
    lost_idx = [i for i, e in enumerate(events) if e.get("stream_lost") is True]
    assert lost_idx, "no stream_lost event on overflow: %r" % (events[-1:],)
    terminal_idx = len(events) - 1
    assert set(events[terminal_idx]) == {"exit_code", "duration_ms"}
    assert all(i < terminal_idx for i in lost_idx)

    st, stat = fake_daemon.client.request(
        "GET",
        "/v1/exec/%s" % job_id,
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200, stat
    assert stat["buffers_lost"] is True
    assert stat["job_id"] == job_id


def test_row22_exec_cancel(fake_daemon, contract_env):
    # Row 22: a running sleep job DELETEs to 200 {"job_id":..., "state":
    # "cancelled"}; a status fetch afterwards shows cancelled.
    fake_daemon.ensure_started()
    _st, body = post_exec(
        fake_daemon, contract_env, "bob-the-agent", ["sleep", "30"], timeout_s=60
    )
    assert _st == 202, body
    job_id = body["job_id"]

    st, del_body = fake_daemon.client.request(
        "DELETE",
        "/v1/exec/%s" % job_id,
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200, del_body
    assert del_body["job_id"] == job_id
    assert del_body["state"] == "cancelled"

    st, stat = fake_daemon.client.request(
        "GET",
        "/v1/exec/%s" % job_id,
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200
    assert stat["state"] == "cancelled"


def test_row23_exec_status_enum_and_shape(fake_daemon, contract_env):
    # Row 23: status state enum ("cancelled" after cancel, "exited" after a
    # normal run) plus the BINDING status response shape (exact key set):
    # {job_id, kind, state, exit_code, created_at, duration_ms, bytes_out,
    #  bytes_err, buffers_lost}.
    fake_daemon.ensure_started()
    expected_keys = {
        "job_id",
        "kind",
        "state",
        "exit_code",
        "created_at",
        "duration_ms",
        "bytes_out",
        "bytes_err",
        "buffers_lost",
    }

    # Normal completion -> "exited".
    _st, body = post_exec(fake_daemon, contract_env, "bob-the-agent", ["true"], timeout_s=30)
    assert _st == 202
    st, exited = fake_daemon.client.request(
        "GET",
        "/v1/exec/%s" % body["job_id"],
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200
    assert set(exited) == expected_keys, exited
    assert exited["job_id"] == body["job_id"]
    assert exited["state"] == "exited"

    # Cancelled -> "cancelled".
    _st, body2 = post_exec(
        fake_daemon, contract_env, "bob-the-agent", ["sleep", "30"], timeout_s=60
    )
    assert _st == 202, body2
    st, _del = fake_daemon.client.request(
        "DELETE",
        "/v1/exec/%s" % body2["job_id"],
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200
    st, cancelled = fake_daemon.client.request(
        "GET",
        "/v1/exec/%s" % body2["job_id"],
        token=contract_env.token,
        override_ip=MEMBER_IP,
    )
    assert st == 200
    assert set(cancelled) == expected_keys
    assert cancelled["state"] == "cancelled"
