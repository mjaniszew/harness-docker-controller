"""RV-23: no idempotency keys; POST retries would double-execute.

Correct behaviour: the client never retries a POST without an
Idempotency-Key, sends the key when given (and may then retry), and the
daemon answers a repeated key with the first job instead of spawning again.
"""

import json
import urllib.error

import pytest

from _rv_helpers import call, ctx, make_api



def _http_503(req):
    import io
    return urllib.error.HTTPError(req.full_url, 503, "busy", {},
                                  io.BytesIO(b'{"error":{"code":"daemon_busy","message":"x","fields":{}}}'))


@pytest.fixture
def client_mod(monkeypatch):
    import client.dockerctl_client as mod

    seen = []

    def fake_urlopen(req, timeout=None, context=None):
        seen.append({"method": req.get_method(), "headers": {k.lower(): v for k, v in req.header_items()}})
        raise _http_503(req)

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod.DockerCtlClient, "_sleep", staticmethod(lambda s: None))
    # task 04: https without a CA fails closed now -> give the tests a CA
    monkeypatch.setattr(mod.ssl, "create_default_context", lambda *a, **k: object())
    return mod, seen


def test_post_without_key_is_not_retried(client_mod):
    mod, seen = client_mod
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64, max_retries=2, ca_file="/x/ca.crt")
    c.request("POST", "/v1/exec")
    assert len(seen) == 1, "POST without Idempotency-Key sent %d times" % len(seen)


def test_post_with_key_sends_header(client_mod):
    mod, seen = client_mod
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64, max_retries=2, ca_file="/x/ca.crt")
    c.request("POST", "/v1/exec", idempotency_key="call-1")
    assert seen and all(s["headers"].get("idempotency-key") == "call-1" for s in seen), seen


def test_daemon_replays_same_key(tmp_path):
    api = make_api(tmp_path)
    body = {"container": "bob-the-agent", "argv": ["true"]}
    hdr = {"idempotency-key": "call-1"}
    s1, b1, _ = call(api, ctx("/v1/exec", body=body, headers=hdr))
    s2, b2, _ = call(api, ctx("/v1/exec", body=body, headers=hdr))
    assert s1 == 202, b1
    assert (s2, b2.get("job_id")) == (202, b1["job_id"]), (b1, b2)
    assert len(api._rv_sup.calls) == 1, "exec spawned %d times" % len(api._rv_sup.calls)


def test_post_with_key_is_retried_and_helpers_send_a_key(client_mod):
    mod, seen = client_mod
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64, max_retries=2, ca_file="/x/ca.crt")
    c.request("POST", "/v1/exec", idempotency_key="k1")
    assert len(seen) == 3, "a keyed POST is safe to retry"
    seen.clear()
    c.exec(["true"], container="bob-the-agent")
    keys = {s["headers"].get("idempotency-key") for s in seen}
    assert len(seen) == 3 and len(keys) == 1 and None not in keys, seen


def test_daemon_same_key_different_body_is_409(tmp_path):
    from _rv_helpers import err_code

    api = make_api(tmp_path)
    hdr = {"idempotency-key": "call-2"}
    s1, b1, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["true"]}, headers=hdr))
    s2, b2, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["ls"]}, headers=hdr))
    assert s1 == 202 and (s2, err_code(b2)) == (409, "idempotency_conflict"), (b1, b2)
    assert len(api._rv_sup.calls) == 1


def test_daemon_does_not_cache_4xx_and_keys_are_per_identity(tmp_path):
    from _rv_helpers import err_code

    api = make_api(tmp_path)
    hdr = {"idempotency-key": "call-3"}
    s1, b1, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["sh"]}, headers=hdr))
    assert s1 == 400, b1
    s2, b2, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["true"]}, headers=hdr))
    assert s2 == 202, b2
    other = "config:" + "b" * 64
    s3, b3, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["true"]}, headers=hdr),
                     identity=other)
    assert s3 == 202 and b3["job_id"] != b2["job_id"], (b2, b3)
    s4, b4, _ = call(api, ctx("/v1/exec", body={"container": "bob-the-agent", "argv": ["true"]},
                              headers={"idempotency-key": "bad key!"}))
    assert (s4, err_code(b4)) == (400, "invalid_argument"), b4
