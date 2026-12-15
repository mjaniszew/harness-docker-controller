---
name: dockerctl
description: Manage Docker containers on your own network through the host's dockerctl controller - test code in isolated sandbox or throwaway containers (your project mounted at /workspace), run commands in containers, read logs, restart siblings, and restart or update yourself.
when_to_use: When you must build or test code in an isolated container, run a command in a sibling container, read container logs, restart a container, or restart/update your own container after changing yourself.
---

# dockerctl: container control from inside an agent container

The host runs the **dockerctl** controller. From this container you can operate
containers on your own Docker network, and **only** those: sandboxes and runs you
create, plus the configured sibling containers. You talk to it with the CLI:

    DCTL=/opt/dockerctl/client/dockerctl        # (python3; no install needed)
    $DCTL health                                # -> {"status": 200, "body": {"status": "ok"}}

No environment variables are needed. The URL, token and CA come from
`/run/secrets/dockerctl/{base_url,token,ca.crt}`. Output is JSON on stdout
(rc 0); errors go to stderr as JSON (rc 1), with `error.code` and `guidance`.
Never print the token.

## Test your code in an isolated container (the usual recipe)

Your project path as **you** see it (for example `/app/projects/my-app`) can be
mounted into the container at `/workspace`, which is also its working directory.

    # 1. one-shot: run the tests and get output + exit code (container auto-removed)
    $DCTL run python:3.13-slim --workspace /app/projects/my-app --ttl-s 600 -- python3 -m pytest -q
    #    -> {"body": {"job_id": "...", "container": "dockerctl-run-..."}}
    $DCTL exec-stream <job_id>           # stdout/stderr events + {"exit_code": N}

    # 2. or a sandbox you keep for several steps
    $DCTL sandbox-create python:3.13-slim --name-suffix myapp \
          --workspace /app/projects/my-app --argv '["sleep","3600"]'
    $DCTL exec dockerctl-sbx-myapp -- pip install -r requirements.txt
    $DCTL exec-stream <job_id>
    $DCTL exec dockerctl-sbx-myapp -- python3 -m pytest -q
    $DCTL exec-stream <job_id>
    $DCTL container-delete dockerctl-sbx-myapp      # always clean up your sandboxes

Rules the controller enforces. Adapt rather than fight them:
- **Images** must be allowlisted and carry an explicit tag (`python:3.13-slim`,
  `node:24-slim`, ...; never `:latest`). If you get `image_not_allowed`, pick another
  allowlisted image.
- **Commands are argv without a shell.** `sh`, `bash`, `/bin/sh`, `env`, `busybox`
  and wrappers are refused, and only configured programs are allowed
  (`argv_not_allowed`). Run tools directly: `python3 -m pytest`, `npm test`,
  `make test`. Put multi-step logic in a script inside the workspace and run it
  with `python3 script.py`.
- `--workspace` must lie under the shared projects root. Escapes get `scope_denied`.
- Sandboxes and runs are confined: no privileges, no capabilities, limited CPU,
  memory and pids, attached to your network only.

## Other operations

| Goal | Command |
|---|---|
| what can I touch? | `$DCTL containers`, `$DCTL container <name>` |
| run a command in a sibling container | `$DCTL exec <name> -- argv...` then `$DCTL exec-stream <job_id>` |
| logs | `$DCTL logs <name> --tail 200` (`--since 60`, `--follow`) |
| restart / stop / start a sibling | `$DCTL container-restart <name>` (also `-stop`, `-start`) |
| **restart yourself** (after changing yourself) | `$DCTL self-restart` |
| deploy a new image of yourself | `$DCTL self-update <image:tag>` (host approval) |
| list your running jobs | `$DCTL jobs` |

## Restarting yourself

`self-restart` answers first, then the controller restarts **this** container about
1 s later. Save your state and finish your reply before calling it. Afterwards,
poll `$DCTL health` until it returns ok; the first call may absorb one 403.

## Host approval (you can never approve)

Removing a configured container, compose changes and deploys, and `self-update`
need a human on the host. The answer is `403 confirm_required` with
`error.fields.intent_id`.
1. Stop and tell the user: a host operator must run `dockerctl-confirm approve <intent_id>`.
2. After approval: `$DCTL confirm-redeem <intent_id>` returns `confirmation_token`.
   Repeat the same command with `--confirmation-token <token>`.

pydantic-ai agents can use the `DockerCtl` capability
(`/opt/dockerctl/client/pydantic_ai_dockerctl.py`) instead of the CLI. It has the
same operations as tools. With `approval_mode="defer"` it raises `ApprovalRequired`;
with `"return"` it returns the approve command for you to relay.

## Safety notes

- Every mutating call carries an `Idempotency-Key`. Pass `--idempotency-key <k>`
  (anywhere before `--`) to make a retry safe: the controller replays instead of
  running twice.
- The `exec` and `run` responses carry `body.job_id`. Read the result with
  `$DCTL exec-stream <job_id>`: stdout/stderr events, then `{"exit_code": N}`.
  It waits until the command finishes.
- Containers you create are labelled as yours. Remove them when you're done.
