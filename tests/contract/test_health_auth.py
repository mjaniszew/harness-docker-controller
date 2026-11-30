import datetime
import json
import pathlib
import time

MEMBER_IP = "172.18.0.5"


def test_health_unauthenticated_ok(fake_daemon, contract_env):
    from dockerctl import __version__ as package_version

    fake_daemon.ensure_started()
    status, body = fake_daemon.client.request("GET", "/health", override_ip=MEMBER_IP)
    assert status == 200
    assert body == {"status": "ok"}
    assert "version" not in body
    assert "token" not in body
    assert package_version == "0.1.0"


def test_version_banner_on_v1_version(fake_daemon, contract_env):
    from dockerctl import API_VERSION, __version__

    fake_daemon.ensure_started()
    status, body = fake_daemon.client.request(
        "GET", "/v1/version", token=contract_env.token, override_ip=MEMBER_IP
    )
    assert status == 200
    assert body == {"version": __version__, "api": API_VERSION}
    assert body == {"version": "0.1.0", "api": "1"}

    status2, body2 = fake_daemon.client.request(
        "GET", "/health", token=contract_env.token, override_ip=MEMBER_IP
    )
    assert status2 == 200
    assert body2 == {"status": "ok"}


def test_auth_missing_token_401(fake_daemon, contract_env):
    import dockerctl

    fake_daemon.ensure_started()
    status, body = fake_daemon.client.request("GET", "/v1/version", override_ip=MEMBER_IP)
    assert status == 401
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "fields"}
    assert body["error"]["code"] == "unauthorized"


def test_auth_invalid_token_401(fake_daemon, contract_env):
    import dockerctl

    fake_daemon.ensure_started()
    garbage = "de" * 32
    status, body = fake_daemon.client.request(
        "GET", "/v1/version", token=garbage, override_ip=MEMBER_IP
    )
    assert status == 401
    assert body["error"]["code"] == "unauthorized"

    audit_path = pathlib.Path(contract_env.state_dir) / "audit" / "audit.jsonl"
    raw = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if audit_path.exists():
            lines = [ln for ln in audit_path.read_text().splitlines() if ln.strip()]
            if lines:
                raw = lines[-1]
                break
        time.sleep(0.1)
    assert raw is not None, "audit.jsonl was not written"
    rec = json.loads(raw)
    assert rec["peer_ip"] == MEMBER_IP
    assert rec["outcome"] == "unauthorized"
    assert garbage not in raw


def test_ndjson_log_shape_parse(fake_daemon, contract_env):
    # P1 review row 11: the daemon's stdout/stderr must be clean NDJSON and
    # every request row must carry a parseable ISO ts, a known level, the
    # event name and a fields object.
    fake_daemon.ensure_started()
    # One authed + one unauthed request so both request rows are on disk.
    fake_daemon.client.request(
        "GET", "/v1/version", token=contract_env.token, override_ip=MEMBER_IP
    )
    fake_daemon.client.request("GET", "/v1/version", override_ip=MEMBER_IP)

    log_path = pathlib.Path(contract_env.state_dir) / "daemon.out"
    raw_lines = log_path.read_text(errors="replace").splitlines()
    nonempty = [ln for ln in raw_lines if ln.strip()]
    assert nonempty, "daemon.out is empty"
    # The WHOLE file must parse: no line may fail (empty final line allowed).
    parsed = [json.loads(ln) for ln in nonempty]

    request_rows = [obj for obj in parsed if obj.get("event") == "request"]
    assert len(request_rows) >= 2
    for obj in request_rows:
        assert isinstance(obj.get("ts"), str) and obj["ts"].strip()
        datetime.datetime.fromisoformat(obj["ts"])
        assert obj.get("level") in {"info", "warning", "error", "debug"}
        assert isinstance(obj.get("event"), str) and obj["event"] == "request"
        assert isinstance(obj.get("fields"), dict)
    assert any(obj["level"] == "info" for obj in request_rows)
