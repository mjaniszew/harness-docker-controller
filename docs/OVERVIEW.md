# harness-docker-controller

Host-side hardened control surface for a Docker agent harness. One daemon
runs on the host, either as the systemd unit `dockerctl` (Linux, RUNBOOK A) or
as the packaged container `dockerctl` (`network_mode: host`, Docker Desktop and
Linux, RUNBOOK R). Agent containers reach it only over HTTPS
`https://GATEWAY-HOST:8443` through per-gateway listeners.

## What the daemon does

- **Three-source auth union**: a request is authenticated if its bearer
  token matches ANY of `[auth] keys` (inline 64-hex keys), `keys_file`
  (one 64-hex key per line, 0600), or the directory-sourced
  `/var/lib/dockerctl/tokens/token` file. Union auth accepts all three.
  Boot is fail-closed on zero credentials; identity precedence favors
  config-sourced keys over directory-sourced tokens when namespacing.
- **Namespaced identity**: `[containers]` anchored regexes map logical
  names to containers; the operable set is the `[networks] operable`
  networks' members, never a wildcard.
- **Network gate**: one HTTPS listener bound per resolved `accept_from`
  gateway IP (never 0.0.0.0); non-member sources get a pre-auth
  `403 source_network_denied`.
- **Exec/logs/run/jobs surface**: bounded exec + log ring buffers, `/v1/run`
  ephemeral containers (create -> start -> wait -> output captured -> rm;
  optional operable `network`, `[run]` resource/security limits, owned
  `dockerctl-run-*` containers reachable by logs/exec while alive; RUNBOOK
  section N), TTL caps, in-flight job registry.
- **Agent-side surfaces** (task 04): stdlib client, CLI and Hermes cover
  every route (dockerctl/routes.py); CA fail-closed; Idempotency-Key replay
  on the daemon; optional pydantic-ai `DockerCtl` capability mapping the
  confirm gate onto deferred approvals (or `approval_mode="return"`);
  `skills/dockerctl/SKILL.md`; env-free config from the secrets dir
  (`base_url`, `token`, `ca.crt`). RUNBOOK section K; harness integration
  (bob-the-agent: executor, Hermes, opencode) in section S.
- **Workspace mounts** (task 09): sandboxes and runs can mount the agent's
  project (confined to `[sandbox] workspace_root`) at `/workspace` to test
  code in isolation. RUNBOOK section P.
- **Container lifecycle + self routes** (task 03): list/inspect, sandbox
  create (`dockerctl-sbx-*`), start/stop/restart, delete (confirm-gated for
  configured containers), compose-service recreate, `POST /v1/self/restart`
  and the confirm-gated `POST /v1/self/update` (health-polled, automatic
  rollback to `<repo>:last-good`). RUNBOOK sections D and P.
- **Compose scope**: every `/v1/compose` call validates the resolved compose
  model (`docker compose config`): no privileged/caps/devices/ports/host
  namespaces, only external operable networks, binds only under
  `[compose] bind_allow`; `up`/`build` need host approval whenever the model
  digest changes (RUNBOOK section I). Exec/run argv is default-deny with shell
  and wrapper bans by basename.
- **Confirm gate**: host-side intent store with one-time 10-min tokens
  bound to op+payload+owner (dockerctl/gate.py). Approval is host-only via
  `dockerctl-confirm` (confirm_helper.py), which writes the store directly;
  the API refuses approvals (`403 approval_not_allowed`). RUNBOOK section M.
- **Self-update + watchdog host tooling**: SelfUpdateDriver
  (dockerctl/selfupdate.py, record-last-good -> health-gated recreate with
  fail-closed rollback) plus the independent host watchdog
  (packaging/dockerctl-watchdog.sh, systemd timer, 30 s cadence).

## Repo layout

    dockerctl/    host-side daemon + host tooling (daemon, executor, gate,
                  selfupdate, error vocabulary errors.py; stdlib only; no
                  test hooks - test fakes are injected from tests/)
    client/       standalone agent-side client + CLI (stdlib-only,
                  self-contained; safe to copy into an agent image)
    hermes/       thin Hermes tool wrapper (one function per route, no policy)
    skills/       dockerctl/SKILL.md for pydantic-ai-harness Skills
    packaging/    systemd unit template + dockerctl-watchdog.sh;
                  container/ packaged image + compose + init/deploy (RUNBOOK R)
    config/       example configuration (dockerctl.example.ini)
    tests/        test tiers (all hermetic unless marked):
                  unit/      in-process, no network, no docker
                  contract/  real daemon over HTTPS via the test-only
                             launcher contract_daemon.py + tests/fakes.py
                  review/    RED tests per review finding (strict xfail
                             until the owning task fixes it)
                  e2e/       real Docker end-to-end (run_e2e.sh; not
                             collected by pytest)
                  integration/ real Docker vs the packaged image
                             (run_integration.sh; skipped unless
                             DOCKERCTL_INTEGRATION=1)
                  conftest.py fails any real docker spawn unless the test
                  is marked integration/e2e
    docs/         this documentation (RUNBOOK.md is the operator deliverable)
    examples/     safe CLI + python usage examples

## Quickstart

1. Install + verification steps (install.sh knobs, artifacts, verify commands):
   docs/RUNBOOK.md section A.
2. Token rotation mechanics and the directory-mount rule: RUNBOOK section B.
3. First request after a recreate returns one 403: RUNBOOK section C.
4. Self-update protocol and supervised drill: RUNBOOK section D.
5. Watchdog behavior and incident records: RUNBOOK section E.
6. Daemon unreachable from the agent: RUNBOOK section F.
7. Uninstall + artifact inventory: RUNBOOK section G.
8. Audit-log rotation: RUNBOOK section H.
9. Compose image allowlist rules: RUNBOOK section I.
10. Secrets hygiene: RUNBOOK section L.
11. Confirm gate approval (dockerctl-confirm): RUNBOOK section M.
12. `/v1/run` ephemeral containers (body, limits, errors): RUNBOOK section N.
13. Container lifecycle + self restart/update routes: RUNBOOK sections P and D.
14. Runtime limits, chunked streaming, restart recovery: RUNBOOK section Q.

## Pointers

Design detail and decision history: IMPLEMENTATION-PLAN.md and
DESIGN-PROPOSALS.md in the project results dir.

Log rotation: config/logrotate.dockerctl (installed by install.sh; RUNBOOK section H).

Review (2026-12-15): architecture/code review, requirements gap, test report and
e2e evidence live in `docs/review/`; follow-up tasks in `docs/tasks/README.md`.
