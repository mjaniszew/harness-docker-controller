"""RV-10 (task 04): pydantic-ai adapter over the standalone client.

Runs only where pydantic-ai is installed (the throwaway test container).
The client is the REAL DockerCtlClient with request() routed in-process into
a real Api (FakeEngine from the RV-09 tests), so the daemon's confirm gate,
idempotency cache and lifecycle routes are exercised for real.
"""

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic_ai")

from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from _rv_helpers import IDENT  # noqa: E402
from test_rv_09_lifecycle_endpoints import _full  # noqa: E402


def _inproc_client(api):
    from client.dockerctl_client import ClientResult, DockerCtlClient

    class InProc(DockerCtlClient):
        def __init__(self):
            super().__init__("http://inproc", token="t" * 64)
            self.sent = []

        def request(self, method, path, json_body=None, headers=None, idempotency_key=None,
                    timeout_s=None):
            hdrs = {k.lower(): v for k, v in (headers or {}).items()}
            if idempotency_key:
                hdrs["idempotency-key"] = idempotency_key
            self.sent.append({"method": method, "path": path, "body": json_body, "headers": hdrs})
            base, _, qs = path.partition("?")
            query = dict(p.split("=", 1) for p in qs.split("&") if p)
            c = SimpleNamespace(path=base, method=method, headers=hdrs, peer_ip="172.18.0.5",
                                query=query, bearer="t" * 64,
                                body=json.dumps(json_body).encode() if json_body is not None else None)
            resp = api.serve(c, {}, IDENT)
            body = resp.json if resp.json is not None else resp.raw
            err = body.get("error") if isinstance(body, dict) else None
            return ClientResult(200 <= resp.status < 300, False, resp.status, body, err, "", 1)

    return InProc()


def _model_calling(tool, args):
    def fn(messages, info):
        returned = [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)]
        if returned:
            return ModelResponse(parts=[TextPart("done: %s" % returned[-1].content)])
        return ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id="call-42")])
    return FunctionModel(fn)


def test_gated_tool_defers_then_runs_once_after_host_approval(tmp_path):
    from client.pydantic_ai_dockerctl import DockerCtl

    api, ex, eng = _full(tmp_path)
    client = _inproc_client(api)
    agent = Agent(_model_calling("remove_container", {"name": "bob-the-agent"}),
                  output_type=[str, DeferredToolRequests], capabilities=[DockerCtl(client)])
    r1 = agent.run_sync("remove it")
    reqs = r1.output
    assert isinstance(reqs, DeferredToolRequests), reqs
    meta = reqs.metadata["call-42"]
    assert meta["intent_id"].startswith("int-") and "dockerctl-confirm approve" in meta["approve_command"]
    assert ["rm", "-f", "bob-the-agent"] not in eng.calls
    # the HOST approves (never the agent)
    assert api._gate_store().approve(meta["intent_id"])
    r2 = agent.run_sync(message_history=r1.all_messages(),
                        deferred_tool_results=DeferredToolResults(approvals={"call-42": True}))
    assert eng.calls.count(["rm", "-f", "bob-the-agent"]) == 1, eng.calls
    assert "removed" in str(r2.output), r2.output
    keys = [s["headers"].get("idempotency-key") for s in client.sent if s["method"] in ("POST", "DELETE")]
    assert keys and all(k and k.startswith("call-42") for k in keys), keys
    assert not any(s["path"] == "/v1/confirm" and "approve" in (s["body"] or {}) for s in client.sent)


def test_ungated_tool_runs_directly_with_tool_call_id_key(tmp_path):
    from client.pydantic_ai_dockerctl import DockerCtl

    api, ex, eng = _full(tmp_path)
    client = _inproc_client(api)
    agent = Agent(_model_calling("restart_container", {"name": "bob-the-agent"}),
                  output_type=[str, DeferredToolRequests], capabilities=[DockerCtl(client)])
    out = agent.run_sync("restart it").output
    assert isinstance(out, str) and "job_id" in out, out
    posts = [s for s in client.sent if s["method"] == "POST"]
    assert posts and posts[0]["headers"]["idempotency-key"] == "call-42"


def test_capability_exposes_all_tools_and_instructions(tmp_path):
    from client.pydantic_ai_dockerctl import DockerCtl, TOOL_NAMES

    api, ex, eng = _full(tmp_path)
    cap = DockerCtl(_inproc_client(api))
    assert "dockerctl-confirm approve" in cap.get_instructions()
    for name in ("docker_health", "list_containers", "exec_in_container", "run_ephemeral",
                 "create_sandbox", "remove_container", "restart_self", "update_self"):
        assert name in TOOL_NAMES
    assert cap.get_toolset() is not None


def test_core_client_never_imports_pydantic_ai():
    from _rv_helpers import REPO_ROOT

    for path in [REPO_ROOT / "client" / "dockerctl_client.py", *(REPO_ROOT / "dockerctl").glob("*.py")]:
        assert "pydantic_ai" not in path.read_text(), path


def test_approval_mode_return_does_not_defer(tmp_path):
    """For harnesses without deferred-approval support (bob's executor): a
    gated call returns the host-approval instructions instead of raising."""
    from client.pydantic_ai_dockerctl import DockerCtl

    api, ex, eng = _full(tmp_path)
    client = _inproc_client(api)
    agent = Agent(_model_calling("remove_container", {"name": "bob-the-agent"}),
                  capabilities=[DockerCtl(client, approval_mode="return")])
    out = agent.run_sync("remove it").output
    assert isinstance(out, str), out
    assert "needs_host_approval" in out and "dockerctl-confirm approve int-" in out, out
    assert ["rm", "-f", "bob-the-agent"] not in eng.calls
