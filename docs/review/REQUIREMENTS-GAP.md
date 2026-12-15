# Requirements Gap Analysis

Requirements are taken from `docs/tasks/review-test.md`. Status values:
**Met**, **Partial**, **Missing**, **Broken** (code exists but does not work). RV IDs refer to `CODE-REVIEW.md`.

## 1. Gap table

| Req | Sub-capability | Status | Evidence | RV |
|---|---|---|---|---|
| R1 | Daemon runs on the host, listening per configured network gateway | Broken (deploy) | The design is sound (`networkscope.derive_listeners`, `dockerctl.py:390-401`), but the unit blocks AF_UNIX, the installer breaks the cert, and code is never copied to /opt | RV-04, RV-05, RV-06 |
| R1 | Scope limited to configured networks | Met (exec/logs) / Partial (compose) | `Api._gate_target` plus the TOCTOU recheck. Compose can leave scope (default network, `bridge`, include, privileged) | RV-03 |
| R1 | Only containers in the network can call | Met (with DoS caveats) | Pre-auth peer-IP gate (`middleware.py:226-253`). Handshake and body are read before the gate | RV-15, RV-16 |
| R1 | Runs on the current dev host (macOS Docker Desktop) | Partial | The host-process/systemd design can't run here; the containerized daemon (network_mode host + docker.sock) works, as verified by tests/e2e | RV-27 |
| R2 | Restart itself after changing itself | Partial / Broken | Only `POST /v1/compose {"action":"restart"}` (whole project, ungated). "Change then restart": `up` with an image never works (override missing), and `up` without an image works but is an ungated escape path. The self-update driver is unwired and wrong. The watchdog backstop is inoperative | RV-08, RV-09, RV-11, RV-12, RV-03 |
| R2 | Create new containers in the same network to test programs | Broken | `/v1/run` never starts the container and reports exit 0. Fixed `operable[0]`, no output, no limits | RV-02, RV-18 |
| R2 | Remove containers in the same network | Missing | Only implicit `rm -f` of the job's own run container (on cancel or after the epilogue). No `DELETE` for named containers | RV-09 |
| R2 | Change or recreate containers in the same network | Missing / Broken | No per-container recreate. Compose `up`+image is broken. `down` is gated, but the gate can be self-approved | RV-08, RV-09, RV-01 |
| R2 | Stop/start containers in the same network | Missing | No route | RV-09 |
| R2 | Exec in containers in the same network | Met | `POST /v1/exec`, status, stream, cancel. Argv policy is weak but works | RV-21, RV-22 |
| R2 | Logs of containers in the same network | Partial | Snapshot works for `[containers]` matches. Follow stalls. Run containers cannot be addressed | RV-14, RV-18 |
| R2 | Human approval for destructive operations | Broken | Agent can self-approve. The host helper cannot connect | RV-01, RV-07, RV-17 |
| R3 | Client: `/health` | Met | `DockerCtlClient.health()`, CLI `health`, Hermes `health()` | — |
| R3 | Client: `/v1/jobs` | Met | `jobs()` in all three | — |
| R3 | Client: `/v1/exec` (+status, stream, cancel) | Missing | `request()` cannot send a body. Only the test-only `dockerctl/client.py` has these | RV-10 |
| R3 | Client: `/v1/run` | Missing | same | RV-10 |
| R3 | Client: `/v1/logs` | Missing | same | RV-10 |
| R3 | Client: `/v1/compose`, `/v1/confirm` | Missing | not in any client | RV-10 |
| R3 | Client: `/v1/version` | Missing | not exposed | RV-10 |
| R3 | Client: TLS trust from the secrets dir | Partial | `ca_file` must be passed explicitly. `<secrets_dir>/ca.crt` is not used by default, and the installer never puts it there | RV-10, RV-06 |
| R3 | Safe retries for mutating calls | Missing | No idempotency keys | RV-23 |
| R4 | Tool surface for pydantic-ai (`FunctionToolset` / capability) | Missing | Only the Hermes wrapper, with health/jobs | RV-10 |
| R4 | SKILL.md for the `Skills` capability | Missing | No skill dir | — |
| R4 | Approval mapped to `requires_approval` / `ApprovalRequired` | Missing (blocked) | The confirm gate exists, but approval is not host-only | RV-01, RV-07 |
| R4 | Idempotent re-execution on deferred resume | Missing | No `Idempotency-Key` | RV-23 |
| R4 | No docker.sock in the agent (harness `DockerContainer` guidance) | Met | The whole design | — |

## 2. Summary

Exec and snapshot logs work, as does the network gate design. The three verbs that make up R2
(create, remove/change, self-restart) are missing or broken. The client covers 2 of 11 routes. The
host deployment path (unit, installer, watchdog, approve helper) has never worked end to end.
Priority order for the next phase: RV-02, RV-01/07, RV-09, RV-10, RV-04/05/06, then RV-03, RV-08, RV-11, and RV-12.

## 3. Proposed target API

All routes go through the existing gate, auth, and audit. Every mutating POST and DELETE accepts an `Idempotency-Key`
header. Targets must be on an `operable` network **and** match `[containers]` or carry the
`dockerctl.owner=dockerctl` label (created by dockerctl).

| Method & path | Purpose | Notes |
|---|---|---|
| `GET /v1/containers` | list operable containers (name, id, image, state, health, networks, owned) | read-only. Rate bucket: control |
| `GET /v1/containers/{name}` | inspect subset | |
| `POST /v1/containers` | create **and start** a sandbox container | body: `image` (allowlisted, non-latest), `argv`, `env`, `workdir`, `network` ∈ operable (default operable[0]), `name_suffix`, `ttl_s`, `auto_remove`. Name `dockerctl-sbx-<suffix>`. Forced labels, `--pids-limit`/`--memory`/`--cpus` from `[run]`, `--cap-drop ALL`, `--security-opt no-new-privileges`. Returns `{container, job_id}` |
| `POST /v1/containers/{name}/start` \| `/stop` \| `/restart` | lifecycle | `stop`/`restart` on a `[containers]` match other than self: control bucket. Owned sandboxes: free |
| `DELETE /v1/containers/{name}` | remove | owned sandboxes: direct. `[containers]` matches: confirm-gated |
| `POST /v1/containers/{name}/recreate` | recreate one compose service with an optional image | confirm-gated when the image changes. Writes the override (fixes RV-08) |
| `POST /v1/self/restart` | restart the caller | caller resolved from peer IP (`NetworkScope.resolve_peer`). Runs as a detached host job after the response is flushed (`sleep 1; docker restart <cid>`). Client then polls `/health` with the existing one-403 absorb |
| `POST /v1/self/update` | wired `SelfUpdateDriver` (fixed per RV-12) | confirm-gated. Detached job. Watchdog backstop |
| `POST /v1/run` | keep as sugar: `POST /v1/containers` + wait + log capture + remove | fixes RV-02/RV-18. Output lands in the job ring buffers, so `/v1/exec/{id}/stream` works for runs |
| `POST /v1/confirm` | agent side: create intent and redeem token only | `approve` removed from the agent listener. Approval goes through `dockerctl-confirm approve` writing to `IntentStore` (or a unix-socket admin endpoint) |
| `GET /v1/logs` | add `since` cursor; follow via supervised `docker logs -f` | fixes RV-14 |

Errors keep the `{"error":{"code","message","fields"}}` shape. New codes: `not_owned`,
`self_target_required`, `run_create_failed` (unified).

## 4. pydantic-ai harness integration shape

The shape follows the research summary: tools via `FunctionToolset`, a custom
`AbstractCapability` with `get_toolset()` / `get_instructions()`, approval via
`requires_approval=True` / `ApprovalRequired` with `DeferredToolRequests` and `DeferredToolResults`,
idempotency from `ctx.tool_call_id`, and a `SKILL.md` that the `Skills` capability loads (Skills never runs scripts).

Mapping:

| Harness concept | dockerctl |
|---|---|
| Plain tools | `list_containers`, `inspect`, `logs`, `exec`, `job_status`, `run_sandbox`, `stop`, `restart_sandbox` |
| `requires_approval` / `ApprovalRequired` | any call answered with `403 confirm_required`. The tool raises `ApprovalRequired` and carries `intent_id` in metadata |
| Human approves the `DeferredToolRequests` | the operator runs `dockerctl-confirm approve <intent_id>` on the host (the harness UI shows the command). The agent never approves |
| `DeferredToolResults` resume | the tool redeems `POST /v1/confirm {"intent_id"}` for a token and replays the call with `confirmation_token` |
| Re-execution on resume | `Idempotency-Key: <ctx.tool_call_id>` on every POST, so a replay returns the first response |
| Self-restart | `self_restart` tool returns `{"restarting": true}`. Durable execution or `continue_run` resumes after the container comes back |
| Skill | `skills/dockerctl/SKILL.md` (frontmatter `name: dockerctl`, `description: ...`) documents when to use each tool and the approval flow. Scripts are the CLI from `client/` |

Sketch (illustrative; verify exact signatures against current pydantic-ai docs before implementing):

```python
from pydantic_ai import RunContext, FunctionToolset
from pydantic_ai.exceptions import ApprovalRequired
from dockerctl_client import DockerCtlClient  # standalone client, extended per RV-10

client = DockerCtlClient("https://GATEWAY-HOST:8443", secrets_dir="/run/secrets/dockerctl")
tools = FunctionToolset()

@tools.tool
def run_sandbox(ctx: RunContext, image: str, argv: list[str], ttl_s: int = 600) -> dict:
    """Start an isolated container on the agent network and return its job id."""
    r = client.containers_create(image=image, argv=argv, ttl_s=ttl_s,
                                 idempotency_key=ctx.tool_call_id)
    return {"ok": r.ok, "body": r.body, "error": r.error}

@tools.tool
def recreate_self(ctx: RunContext, image: str) -> dict:
    """Deploy a new image for this agent (requires host approval)."""
    token = (ctx.tool_call_metadata or {}).get("confirmation_token")  # set on resume
    r = client.self_update(image=image, confirmation_token=token,
                           idempotency_key=ctx.tool_call_id)
    if r.status == 403 and (r.error or {}).get("code") == "confirm_required":
        raise ApprovalRequired(metadata={"intent_id": r.error["fields"]["intent_id"],
                                         "approve_cmd": "dockerctl-confirm approve "
                                         + r.error["fields"]["intent_id"]})
    return {"ok": r.ok, "body": r.body, "error": r.error}

class DockerCtlCapability:  # subclass AbstractCapability in the real code
    def get_toolset(self):
        return tools
    def get_instructions(self):
        return ("Use dockerctl tools to manage containers on your network. "
                "Destructive actions pause for host approval; never retry them manually.")
```

Delivery: `client/dockerctl_client.py` (extended, still stdlib-only),
`client/pydantic_ai_dockerctl.py` (optional pydantic-ai adapter, imported only when available),
and `skills/dockerctl/SKILL.md`. The Hermes wrapper becomes a thin mapping over the same client methods.
