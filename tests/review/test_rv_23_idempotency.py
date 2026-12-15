"""RV-23: no idempotency keys; POST retries would double-execute.

Correct behaviour: the client never retries a POST without an
Idempotency-Key, sends the key when given (and may then retry), and the
daemon answers a repeated key with the first job instead of spawning again.
"""

import json
import urllib.error

import pytest

from _rv_helpers import call, ctx, make_api

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-23: no idempotency keys / unsafe POST retries -> docs/tasks/04-client-and-harness-integration.md",
)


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
    return mod, seen


@XF
def test_post_without_key_is_not_retried(client_mod):
    mod, seen = client_mod
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64, max_retries=2)
    c.request("POST", "/v1/exec")
    assert len(seen) == 1, "POST without Idempotency-Key sent %d times" % len(seen)


@XF
def test_post_with_key_sends_header(client_mod):
    mod, seen = client_mod
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64, max_retries=2)
    c.request("POST", "/v1/exec", idempotency_key="call-1")
    assert seen and all(s["headers"].get("idempotency-key") == "call-1" for s in seen), seen


@XF
def test_daemon_replays_same_key(tmp_path):
    api = make_api(tmp_path)
    body = {"container": "bob-the-agent", "argv": ["true"]}
    hdr = {"idempotency-key": "call-1"}
    s1, b1, _ = call(api, ctx("/v1/exec", body=body, headers=hdr))
    s2, b2, _ = call(api, ctx("/v1/exec", body=body, headers=hdr))
    assert s1 == 202, b1
    assert (s2, b2.get("job_id")) == (202, b1["job_id"]), (b1, b2)
    assert len(api._rv_sup.calls) == 1, "exec spawned %d times" % len(api._rv_sup.calls)
