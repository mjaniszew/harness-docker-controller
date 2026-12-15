"""pydantic-ai adapter for the dockerctl client (task 04, requirement R4).

OPTIONAL: needs ``pip install pydantic-ai-slim`` (verified against 2.81.0).
The core client (dockerctl_client.py) never imports pydantic-ai.

    from client.dockerctl_client import DockerCtlClient
    from client.pydantic_ai_dockerctl import DockerCtl
    agent = Agent(model, output_type=[str, DeferredToolRequests],
                  capabilities=[DockerCtl(DockerCtlClient(base_url, secrets_dir=...))])

Approval (the confirm gate, RUNBOOK section M): a gated daemon call answers
``403 confirm_required``; the tool raises ``ApprovalRequired`` with metadata
``{intent_id, op, approve_command}`` and the run ends with
``DeferredToolRequests``. A HUMAN ON THE HOST runs
``dockerctl-confirm approve <intent_id>``; the agent never approves. Resume
with ``DeferredToolResults(approvals={tool_call_id: True},
metadata=requests.metadata)``: the tool redeems the approved intent for a
one-time token and replays the call with it, exactly once.

Every mutating tool sends ``Idempotency-Key = ctx.tool_call_id`` (suffixed
on the approved replay), so a re-executed tool call is replayed by the
daemon instead of running twice.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

try:
    from pydantic_ai import ApprovalRequired, FunctionToolset, RunContext
    from pydantic_ai.capabilities import AbstractCapability
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        "client.pydantic_ai_dockerctl needs pydantic-ai: pip install pydantic-ai-slim") from exc

INSTRUCTIONS = """You can control Docker containers on your own network through the dockerctl tools.
- Prefer sandboxes (create_sandbox) or run_ephemeral to test programs in isolation; remove sandboxes you created.
- exec_in_container runs an argv (no shell) in a running container and returns its output and exit code.
- Some operations need HOST approval (removing configured containers, compose down/deploys, changed compose
  models, update_self). When a tool needs approval, stop and tell the user the intent id and that a host
  operator must run: dockerctl-confirm approve <intent_id>. You cannot approve it yourself.
- restart_self restarts YOUR OWN container about 1 s after it answers: save your state first; afterwards
  call docker_health until it returns ok.
- update_self deploys a new image of yourself with automatic rollback if the new image is unhealthy."""

TOOL_NAMES = (
    "docker_health", "list_containers", "inspect_container", "exec_in_container",
    "run_ephemeral", "container_logs", "create_sandbox", "start_container", "stop_container",
    "restart_container", "remove_container", "recreate_container", "compose", "restart_self",
    "update_self",
)


def _out(res):
    return {"ok": res.ok, "status": res.status, "body": res.body, "error": res.error}


class _Gate:
    """Maps the daemon confirm gate onto pydantic-ai deferred approvals.

    approval_mode="defer" (default): raise ApprovalRequired (the run ends with
    DeferredToolRequests). approval_mode="return": for harnesses that cannot
    resume deferred approvals, return {needs_host_approval, intent_id,
    approve_command} as the tool result; once the host has approved, calling
    the same tool again with that intent_id redeems it and executes."""

    def __init__(self, client, approval_mode="defer"):
        if approval_mode not in ("defer", "return"):
            raise ValueError("approval_mode must be 'defer' or 'return'")
        self.client = client
        self.approval_mode = approval_mode
        self.pending = {}  # tool_call_id -> intent_id (in-process resume fallback)

    def call(self, ctx, op, fn, intent_id=None, **kwargs):
        key = ctx.tool_call_id or None
        if ctx.tool_call_approved or intent_id:
            meta = getattr(ctx, "tool_call_metadata", None) or {}
            intent_id = intent_id or meta.get("intent_id") or self.pending.get(key)
            if not intent_id:
                return {"ok": False, "error": {"code": "no_intent",
                                               "message": "approved call has no intent id"}}
            redeemed = self.client.confirm_redeem(
                intent_id, idempotency_key=("%s:redeem" % key) if key else None)
            if not redeemed.ok:
                return {"ok": False, "status": redeemed.status, "error": redeemed.error,
                        "hint": "the host has not approved %s yet: "
                                "dockerctl-confirm approve %s" % (intent_id, intent_id)}
            self.pending.pop(key, None)
            return _out(fn(confirmation_token=redeemed.body["confirmation_token"],
                           idempotency_key=("%s:approved" % key) if key else None, **kwargs))
        res = fn(idempotency_key=key, **kwargs)
        if res.status == 403 and (res.error or {}).get("code") == "confirm_required":
            intent_id = ((res.error or {}).get("fields") or {}).get("intent_id")
            self.pending[key] = intent_id
            if self.approval_mode == "return":
                return {"ok": False, "needs_host_approval": True, "intent_id": intent_id,
                        "op": op,
                        "approve_command": "dockerctl-confirm approve %s" % intent_id,
                        "next": "ask the user to have a host operator run approve_command, "
                                "then call this tool again with intent_id=%s" % intent_id}
            raise ApprovalRequired(metadata={
                "intent_id": intent_id,
                "op": op,
                "approve_command": "dockerctl-confirm approve %s" % intent_id,
            })
        return _out(res)


def dockerctl_toolset(client, approval_mode="defer") -> FunctionToolset:
    """FunctionToolset exposing every dockerctl capability as a tool."""
    ts = FunctionToolset()
    gate = _Gate(client, approval_mode=approval_mode)

    @ts.tool
    def docker_health(ctx: RunContext[Any]) -> dict:
        """Check that the dockerctl daemon is reachable."""
        return _out(client.health())

    @ts.tool
    def list_containers(ctx: RunContext[Any]) -> dict:
        """List the containers you may operate (your networks only)."""
        return _out(client.containers())

    @ts.tool
    def inspect_container(ctx: RunContext[Any], name: str) -> dict:
        """Image, state, health and networks of one container."""
        return _out(client.container(name))

    @ts.tool
    def exec_in_container(ctx: RunContext[Any], container: str, argv: list[str],
                          timeout_s: int = 60) -> dict:
        """Run argv (no shell) inside a running container; returns output + exit code."""
        started = client.exec(argv, container=container, timeout_s=timeout_s,
                              idempotency_key=ctx.tool_call_id or None)
        if not started.ok:
            return _out(started)
        job_id = started.body["job_id"]
        events = client.exec_stream(job_id, timeout_s=float(timeout_s) + 15).body or []
        stdout = "".join(e.get("data", "") for e in events if e.get("stream") == "stdout")
        stderr = "".join(e.get("data", "") for e in events if e.get("stream") == "stderr")
        exit_code = next((e["exit_code"] for e in reversed(events) if "exit_code" in e), None)
        return {"ok": True, "job_id": job_id, "exit_code": exit_code,
                "stdout": stdout[-8000:], "stderr": stderr[-8000:]}

    @ts.tool
    def run_ephemeral(ctx: RunContext[Any], image: str, argv: list[str], ttl_s: int = 300,
                      network: Optional[str] = None, workspace: Optional[str] = None) -> dict:
        """Start a throwaway container (removed when it exits); output via the job stream.
        workspace: a project path as you see it (e.g. /app/projects/x), mounted at /workspace."""
        return _out(client.run(image, argv, ttl_s=ttl_s, network=network, workspace=workspace,
                               idempotency_key=ctx.tool_call_id or None))

    @ts.tool
    def container_logs(ctx: RunContext[Any], container: str, tail: int = 200) -> dict:
        """Recent log lines of a container."""
        return _out(client.logs(container, tail=tail))

    @ts.tool
    def create_sandbox(ctx: RunContext[Any], image: str, argv: Optional[list[str]] = None,
                       name_suffix: Optional[str] = None, workspace: Optional[str] = None,
                       workspace_readonly: bool = False) -> dict:
        """Create and start a sandbox container on your network. workspace: a project path
        as you see it (e.g. /app/projects/x), mounted at /workspace (its working dir)."""
        return _out(client.sandbox_create(image, argv=argv, name_suffix=name_suffix,
                                          workspace=workspace,
                                          workspace_readonly=workspace_readonly or None,
                                          idempotency_key=ctx.tool_call_id or None))

    @ts.tool
    def start_container(ctx: RunContext[Any], name: str) -> dict:
        """Start a stopped container (job)."""
        return _out(client.container_start(name, idempotency_key=ctx.tool_call_id or None))

    @ts.tool
    def stop_container(ctx: RunContext[Any], name: str) -> dict:
        """Stop a container (job)."""
        return _out(client.container_stop(name, idempotency_key=ctx.tool_call_id or None))

    @ts.tool
    def restart_container(ctx: RunContext[Any], name: str) -> dict:
        """Restart a container (job)."""
        return _out(client.container_restart(name, idempotency_key=ctx.tool_call_id or None))

    @ts.tool
    def remove_container(ctx: RunContext[Any], name: str, intent_id: Optional[str] = None) -> dict:
        """Remove a container. Sandboxes are removed directly; configured containers need host approval."""
        return gate.call(ctx, "containers.delete", client.container_delete, intent_id=intent_id,
                         name=name)

    @ts.tool
    def recreate_container(ctx: RunContext[Any], name: str, image: Optional[str] = None, intent_id: Optional[str] = None) -> dict:
        """Recreate a compose service (optionally with a new image; may need host approval)."""
        return gate.call(ctx, "compose.up", client.container_recreate, intent_id=intent_id,
                         name=name, image=image)

    @ts.tool
    def compose(ctx: RunContext[Any], action: str, service: Optional[str] = None, intent_id: Optional[str] = None) -> dict:
        """Run a compose action on the pinned project (up/build/restart/logs/down; some need approval)."""
        return gate.call(ctx, "compose.%s" % action, client.compose, intent_id=intent_id,
                         action=action, service=service)

    @ts.tool
    def restart_self(ctx: RunContext[Any]) -> dict:
        """Restart YOUR OWN container (~1 s after this returns). Save state first."""
        res = client.self_restart(idempotency_key=ctx.tool_call_id or None)
        out = _out(res)
        if res.ok:
            out["restarting"] = True
            out["next"] = "poll docker_health until ok"
        return out

    @ts.tool
    def update_self(ctx: RunContext[Any], image: str, intent_id: Optional[str] = None) -> dict:
        """Deploy a new image of yourself (host approval; automatic rollback if unhealthy)."""
        return gate.call(ctx, "self.update", client.self_update, intent_id=intent_id, image=image)

    return ts


@dataclass
class DockerCtl(AbstractCapability[Any]):
    """Capability bundling the dockerctl toolset + usage instructions."""

    client: Any = None
    approval_mode: str = "defer"
    _toolset: Any = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self._toolset = dockerctl_toolset(self.client, approval_mode=self.approval_mode)

    def get_toolset(self):
        return self._toolset

    def get_instructions(self):
        return INSTRUCTIONS
