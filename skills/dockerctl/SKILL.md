---
name: dockerctl
description: Control Docker containers on your own network through the host's dockerctl daemon - run commands in containers, start throwaway or sandbox containers to test programs in isolation, read logs, restart or update yourself.
when_to_use: When you need to test a program in an isolated container, inspect or restart a sibling container, read container logs, or restart/update your own container after changing yourself.
---

# dockerctl

The host runs `dockerctl`, which lets this container operate containers on the
same Docker network(s). Use the `dockerctl` CLI (`client/dockerctl`, copied
into the image) or, in a pydantic-ai agent, the `DockerCtl` capability
(`client/pydantic_ai_dockerctl.py`). Both talk to `https://GATEWAY:8443`, with
the token and CA read from `/run/secrets/dockerctl/{token,ca.crt}`.

## What to use when

| Goal | CLI | pydantic-ai tool |
|---|---|---|
| daemon reachable? | `dockerctl health` | `docker_health` |
| what can I touch? | `dockerctl containers` | `list_containers` |
| run a command in a container (no shell) | `dockerctl exec <container> -- argv...` then `dockerctl exec-stream <job>` | `exec_in_container` |
| test a program in a throwaway container | `dockerctl run <image> -- argv...` | `run_ephemeral` |
| long-lived isolated sandbox | `dockerctl sandbox-create <image> --name-suffix x` (remove it later with `container-delete`) | `create_sandbox` / `remove_container` |
| logs | `dockerctl logs <container> --tail 200` | `container_logs` |
| restart / stop / start a sibling | `dockerctl container-restart <name>` | `restart_container` |
| restart myself after changing myself | `dockerctl self-restart` | `restart_self` |
| deploy a new image of myself | `dockerctl self-update <image>` (approval) | `update_self` |

## Host approval (you cannot approve)

Removing a configured container, `compose down`/deploys, `up`/`build` of a changed
compose model, and `self-update` need a human on the host. The daemon answers
`403 confirm_required` with an `intent_id`.
1. Stop and ask the user to run on the host: `dockerctl-confirm approve <intent_id>`.
2. Once it's approved, redeem the intent and repeat the call with the token:
   `dockerctl confirm-redeem <intent_id>`, then the same command with
   `--confirmation-token <token>`.

The pydantic-ai capability does this for you. The run ends with `DeferredToolRequests`;
after approval, resume with
`DeferredToolResults(approvals={id: True}, metadata=requests.metadata)`.

## Restarting yourself

`self-restart` answers first, then the daemon restarts this container about 1 s later.
Save your state before calling it. Afterwards, poll `dockerctl health` until it
returns ok; the first call may absorb one 403.

## Safety

- Commands run without a shell, and shells/wrappers (`sh`, `/bin/sh`, `env`, `busybox`...) are refused.
- Mutating calls carry an `Idempotency-Key` (the CLI generates one; pass `--idempotency-key` to
  make a retry replay-safe), so a repeated call is replayed by the daemon instead of
  executed twice.
- Never print or log the token.
