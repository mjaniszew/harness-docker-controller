"""RV-10: the agent-side client covers 2 of 11 routes; request() has no body.

Correct behaviour: ``request()`` sends a JSON body, there is one helper per
route (``exec`` shown here), and ``<secrets_dir>/ca.crt`` is the default
trust anchor.
"""

import json

import pytest

XF = pytest.mark.xfail(
    strict=True,
    reason="RV-10: client lacks route helpers / JSON body / default CA -> docs/tasks/04-client-and-harness-integration.md",
)


class _Resp:
    status = 202

    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def capture(monkeypatch):
    import client.dockerctl_client as mod

    seen = []

    def fake_urlopen(req, timeout=None, context=None):
        seen.append({"url": req.full_url, "method": req.get_method(), "data": req.data,
                     "headers": dict(req.header_items()), "context": context})
        return _Resp({"job_id": "j1"})

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    return mod, seen


@XF
def test_request_sends_json_body(capture):
    mod, seen = capture
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64)
    res = c.request("POST", "/v1/exec", json_body={"container": "bob-the-agent", "argv": ["true"]})
    assert res.ok
    assert json.loads(seen[0]["data"]) == {"container": "bob-the-agent", "argv": ["true"]}


@XF
def test_exec_helper_posts_v1_exec(capture):
    mod, seen = capture
    c = mod.DockerCtlClient("https://gw:8443", token="t" * 64)
    res = c.exec(["echo", "hi"], container="bob-the-agent")
    assert res.ok
    assert seen[0]["method"] == "POST" and seen[0]["url"].endswith("/v1/exec")
    sent = json.loads(seen[0]["data"])
    assert sent["argv"] == ["echo", "hi"] and sent["container"] == "bob-the-agent"


@XF
def test_secrets_dir_ca_crt_is_default_trust(capture, tmp_path, monkeypatch):
    mod, seen = capture
    (tmp_path / "token").write_text("t" * 64)
    (tmp_path / "ca.crt").write_text("dummy")
    cafiles = []

    def fake_ctx(*a, **k):
        cafiles.append(k.get("cafile"))
        return object()

    monkeypatch.setattr(mod.ssl, "create_default_context", fake_ctx)
    c = mod.DockerCtlClient("https://gw:8443", secrets_dir=str(tmp_path))
    c.health()
    assert str(tmp_path / "ca.crt") in [str(x) for x in cafiles], cafiles
