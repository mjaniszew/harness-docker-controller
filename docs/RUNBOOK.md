# harness-docker-controller Operations Runbook

Operator runbook for the dockerctl daemon. Paths: the daemon state root is
`/var/lib/dockerctl` (`[server] state_dir`); the agent-side secrets mount is
`/run/secrets/dockerctl` (read-only directory mount). All commands are quoted
exactly as they should be run; token material is never printed or logged.

### A. Install + verification (task 05)

Requirements on the Linux host: systemd, python3, openssl, the docker CLI and
a `docker` group (the daemon runs as user `dockerctl` in that group).

1. `sudo ./install.sh --dry-run` prints every step, masks secrets and **writes nothing**.
2. Choose the deployment knobs (environment):

   | Variable | Meaning | Default |
   |---|---|---|
   | `DOCKERCTL_ACCEPT_FROM` | networks whose members may call (space-separated) | `bob-the-agent-network` |
   | `DOCKERCTL_OPERABLE` | networks whose containers may be operated | = accept_from |
   | `DOCKERCTL_COMPOSE_DIR` | pinned compose project dir | `/opt/data/projects/bob-the-agent` |
   | `DOCKERCTL_AGENT_SERVICE` | compose service the agent runs as (`[compose] agent_service`) | `bob-the-agent` |
   | `DOCKERCTL_AGENT_NAME` / `DOCKERCTL_PROJECT_NAME` | watchdog container / compose project | = the service |
   | `PREFIX` | install under a fake root (packaging, tests) | empty |

3. `sudo DOCKERCTL_ACCEPT_FROM=... ./install.sh` does the following:
   - creates user `dockerctl` (docker group)
   - resolves every accept_from gateway (fail-closed; never 0.0.0.0)
   - copies `dockerctl/`, `packaging/`, `config/` and `confirm_helper.py` to `/opt/dockerctl`
   - creates the internal CA (kept on re-runs)
   - issues a server cert with **one IP SAN per gateway** (strict-verified, unencrypted key 0640)
   - creates the agent token `tokens/token` 0640 (kept on re-runs)
   - publishes `tokens/ca.crt` 0644
   - renders `/etc/dockerctl/dockerctl.ini` 0640 once (`--force-config` re-renders)
   - installs `dockerctl.service`, `dockerctl-watchdog.service`/`.timer`,
     `/usr/local/bin/dockerctl-watchdog`, `/usr/local/bin/dockerctl-confirm`,
     `/etc/dockerctl/watchdog.env` and `/etc/logrotate.d/dockerctl`
   - enables `dockerctl.service` and `dockerctl-watchdog.timer` (`--no-enable` skips this)

   Verify: `systemctl is-active dockerctl` → `active`.
4. Review `/etc/dockerctl/dockerctl.ini`: `[containers]`, `[images] allow`,
   `[argv_rules]` (default deny without rules), `[compose] bind_allow`, `[run]`.
   Then `sudo systemctl restart dockerctl`.
5. Network-gate check:
   - `ss -ltnp | grep 8443` shows one listener per accept_from gateway and none on 0.0.0.0.
   - From a member container, `/health` returns 200.
   - From a non-member, the response is 403 `source_network_denied`.
6. Agent mount: host `tokens/` → `/run/secrets/dockerctl:ro` (a directory mount;
   it holds only `token`, `ca.crt`, plus `token.grace` during rotation).
7. From the agent container, `dockerctl health` and
   `curl --cacert /run/secrets/dockerctl/ca.crt https://GATEWAY:8443/health` both return 200.
8. `sudo tail -n 1 /var/lib/dockerctl/audit/audit.jsonl` shows the request record.

Proof on a real systemd host (throwaway container): `tests/e2e/install_systemd.sh`
(transcript `docs/review/e2e/20-install-systemd.log`).

### B. Token rotation runbook (8.8 mechanics)

Note (binding scope): "this runbook applies to directory-sourced credentials
only; [auth] config keys/keys_file are static infrastructure credentials -
changed by config edit + daemon restart (union auth continues throughout;
identity precedence favors config)."

The mechanics (design 8.8): the token DIRECTORY is bind-mounted read-only
into the container - never the file itself. A single-file bind mount pins
the inode: a host-side atomic rename replaces the path with a new inode that
the container's mount never follows, so rotation without container action is
impossible with a file mount. Instead, the host writes the new token file
into that directory and atomically swaps names inside it (e.g.
token.old <-> token); the daemon re-reads the directory on its short timer;
both tokens authenticate during a bounded dual-token grace window
(token.grace marker; retire the old token after the grace window).

- CA cert lives in the same read-only directory and follows the same swap
  pattern if ever rotated.
- Identity is stable across rotation (task 01, RV-24): every key found in
  the token directory (`token`, `token.grace`) authenticates as the single
  identity `dir:tokens`. Jobs and confirm intents created with the old token
  stay visible to the new one. Config and keys_file keys keep per-key
  identities (`config:<sha256>`, `file:<sha256>`).
- The client side needs no restart: per-attempt token re-resolution means
  each request picks up the swapped file content automatically
  (client/dockerctl_client.py re-reads the token file on EVERY attempt;
  never cached at init).

### C. One-403-after-recreate note

"after a self-update/watchdog recreate the agent container's IP may change;
the bounded on-miss refresh covers it, but the first request after a
health-checked recreate may see one 403 source_network_denied while the
cache refreshes - do not misread as an outage; client backoff absorbs it."

The hardened client absorbs this single 403 automatically (exactly one extra
attempt); a persistent source_network_denied stays surfaced with structured
guidance.

### D. Self-update runbook (task 03; fail-closed health gate)

**Trigger:** the agent calls `POST /v1/self/update {"image": "<repo>:<tag>"}`.
- **Who may call it:** only a caller whose container is the `[compose] agent_service`
  service of the pinned project. The caller is resolved from its peer IP.
- **What is checked:** the image passes `[images] allow` (explicit tag, no
  `latest`). The compose model *with* the deploy override is validated
  (section I).
- **Approval:** always needs host approval. The response is `403 confirm_required`,
  then the operator runs `dockerctl-confirm approve <id>`, then the agent
  redeems the token. The `self-update` job then runs inside the daemon and
  survives the caller being recreated.

Protocol (`dockerctl/selfupdate.py`, every docker call recorded):

1. Read the **running** image of the agent container
   (`inspect -f {{.Config.Image}}`), then `docker tag <running> <repo>:last-good`.
2. Append to `<state_dir>/last-good.jsonl`: `{"inflight": true}`, then
   `{"tag": <running>, "digest": <image id>, "ts", "event": "update-started"}`.
3. If the new image isn't present locally, `docker pull <image>`.
4. Write `<state_dir>/compose/override-<sanitized image>.yaml` (0640) pinning
   the agent service to the new image. Then
   `docker compose … -f <override> up -d --no-deps --force-recreate <service>`.
5. Poll the health with
   `inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'`
   every 2 s, up to `[compose] health_timeout_s` (default 180):
   - `starting` keeps polling.
   - `healthy` means done (`event: update-done`; job exit 0).
   - `unhealthy`, `none` (no healthcheck) or a deadline means a **fail-closed
     rollback**: an override pinning `<repo>:last-good`, then `up`, then poll
     again (`event: rollback`; job exit 1). A failed rollback `up`, or an
     unhealthy rollback, makes the job exit 2 and leaves the watchdog as the
     backstop.
6. `{"inflight": false}` is always appended at the end.

The agent service **must define a compose healthcheck**. Without one, every
update rolls back (`none` = unverifiable). Progress lines (`health: starting`,
`update-done`, `rollback`) appear in `GET /v1/exec/{job_id}/stream`.

`last-good.jsonl` is a stable, append-only format that the watchdog (task 05)
consumes. The last record with a `tag` is the current last-good image. The
last `inflight` record says whether an update is running.

Supervised drill: deploy an image whose healthcheck fails. The driver
rolls back to `<repo>:last-good` automatically, and the stack survives. The
e2e harness runs this drill on every run (`tests/e2e`, scenario 16).

### E. Watchdog incident runbook (task 05)

- **How it runs:** `dockerctl-watchdog.timer` (30 s) runs `/usr/local/bin/dockerctl-watchdog`
  (`packaging/dockerctl-watchdog.sh`) as root in group docker.
  - Configured by `/etc/dockerctl/watchdog.env`, written by the installer:
    `DOCKERCTL_COMPOSE_DIR`, `DOCKERCTL_AGENT_SERVICE` (= `[compose] agent_service`),
    `DOCKERCTL_AGENT_NAME`, `DOCKERCTL_PROJECT_NAME`.
  - Its unit has `ReadWritePaths=/var/lib/dockerctl`.
- **Skip rule:** while the **last** `inflight` record in `last-good.jsonl` is `true`,
  it skips (`skip_inflight`). A completed self-update appends `{"inflight": false}`,
  which re-arms the watchdog.
- **Guards:**
  - a non-blocking flock (single writer)
  - no action while health is `healthy`/`starting`/`none`
  - failures count only when uptime exceeds the start period (120 s)
  - recreate only after `DOCKERCTL_FAIL_THRESHOLD` (4 × 30 s ≈ 2 min) sustained failures
- **Action:** an override pinning `<agent_service>` to the last `tag` record (or its
  digest when the tag is gone), then
  `docker compose … up -d --no-deps --force-recreate <agent_service>`.
  **No `:latest` fallback:** when neither the tag nor the digest exists, it records
  `no_last_good_image` and takes no action.
- **Incidents:** written as JSONL to `/var/lib/dockerctl/watchdog/incidents.jsonl`.
  The watchdog never touches the docker daemon itself.

### F. Unreachable-daemon diagnosis ("when the API is unreachable")

The hardened client returns a degraded ClientResult (never raises): error
code unreachable, degraded True, guidance text. The client's guidance,
verbatim:

"Unreachable daemon. A 403 source_network_denied right after a recreate is
the cache refresh, not an outage - the client absorbs the first one and
retries. This degraded report keeps the daemon retry-safe: re-run the call
after verifying the daemon host and port."

Operator checklist:

1. daemon active? `systemctl is-active dockerctl`
2. correct base URL `https://GATEWAY-HOST:8443`
3. source network of the agent still inside accept_from
4. re-run the call. A standing 403 source_network_denied is policy (not an
   outage): check secrets material and accept_from.

### G. Uninstall and cleanup

The installer has no uninstall flag. Remove manually:

    sudo systemctl disable --now dockerctl.service dockerctl-watchdog.timer
    sudo rm -f /etc/systemd/system/dockerctl.service \
               /etc/systemd/system/dockerctl-watchdog.service \
               /etc/systemd/system/dockerctl-watchdog.timer \
               /usr/local/bin/dockerctl-watchdog /usr/local/bin/dockerctl-confirm \
               /etc/logrotate.d/dockerctl
    sudo systemctl daemon-reload
    sudo rm -rf /opt/dockerctl /etc/dockerctl       # config incl. watchdog.env
    # archive or remove the state (audit trail, CA, token, confirm store):
    sudo rm -rf /var/lib/dockerctl
    sudo userdel dockerctl

Artifact inventory:
- user `dockerctl`
- `/opt/dockerctl` (code)
- `/etc/dockerctl/{dockerctl.ini,watchdog.env}`
- the three units
- the two `/usr/local/bin` wrappers
- `/etc/logrotate.d/dockerctl`
- `/var/lib/dockerctl`:
  - `ca/`, `server.crt`, `server.key`
  - `tokens/{token,ca.crt}`
  - `audit/`, `confirm/`, `compose/`, `watchdog/`
  - `last-good.jsonl`, `watchdog-override.yaml`

Also remove the agent's `/run/secrets/dockerctl` mount.

### H. Audit volume and log rotation (task 05)

`/etc/logrotate.d/dockerctl` (from `config/logrotate.dockerctl`) rotates:
- `audit/*.jsonl`
- `confirm/*.jsonl`
- `watchdog/incidents.jsonl`

It runs daily or at 50 MiB, keeps 14 rotations compressed, and uses `create 0640 root dockerctl`.
Rename-and-create is safe because the daemon opens these files per write.
Rotating `confirm/*.jsonl` drops old intents and tokens, which fails closed: they
are refused as `confirm_expired`.

Off-network denial attempts are pre-auth and not rate-limited, so scanner noise
lands in the audit log. Rotation bounds it.

### I. Compose model rules and approval (task 07; P3 minor 1)

Every `/v1/compose` action validates the **whole compose model** before any
approval intent is created and before anything runs. In production the model
is the one `docker compose --project-directory <pinned> -f <file> config
--format json` resolves, so include, extends, `${VAR}` interpolation and
anchors are all applied. If resolving fails, the call returns
`400 compose_file_unreadable`. The compose stderr is **withheld**, because it
can quote host file content. Check the file on the host with the same command.

Refused with `403 scope_denied` (`fields.service` and `fields.key` name the
culprit):

| Key | Rule |
|---|---|
| `privileged`, `cap_add`, `devices`, `device_cgroup_rules`, `volumes_from`, `ports` | must be absent/empty |
| `pid`, `uts`, `cgroup`, `cgroup_parent`, `userns_mode`, `network_mode` | must be unset |
| `ipc` | unset, `private` or `shareable` |
| `security_opt` | only `no-new-privileges[:true]` |
| `build` | no `privileged`, `network`, `entitlements`/`allow` |
| `networks` | every service joins at least one network, and each must be declared `external: true` with an effective name in `[networks] operable`. The implicit `<project>_default` network is therefore refused |
| `volumes` (bind) | the source (symlinks resolved) must lie under a `[compose] bind_allow` entry. Entries are relative to the pinned dir (`./data`) or absolute. `docker.sock`, `/`, `/etc`, `/proc`, `/sys`, `/dev`, `/boot`, `/root`, `/run`, `/var/run` and `/var/lib/docker` are never allowed, and the config loader rejects such `bind_allow` entries. Named volumes and tmpfs are fine |
| top-level `volumes` | no `driver_opts`/non-local driver (host bind via volume options) |
| top-level `secrets`/`configs` | `file:` must lie under `bind_allow` |
| `include`, `extends` | refused only when validated locally (no executor); resolved away in production |

Service images must pass the image allowlist (`[images] allow` + explicit,
non-`latest` tag), or the call fails with `400 image_not_allowed`. Operators
must allowlist the FULL repo-with-registry string, for example
`registry.local/bob-the-agent`. An entry `bob-the-agent` does NOT authorize
`registry.local/bob-the-agent:v1`. Build-only services (no `image`) are
allowed.

Approval (digest gate):
- `down`, and `up` with a body `image` (deploy), always need host approval.
- `up` and `build` need host approval **whenever the resolved model's
  sha256 digest differs from the last approved one**
  (`<state_dir>/compose/approved.json`). The first `up` after install
  therefore needs one approval. An unchanged model afterwards does not, and
  any edit to the compose file needs approval again.
- `restart` and `logs` never need approval, but the model must still validate.
- The intent payload shows the `model_digest` and a service → image summary
  (`dockerctl-confirm list`). The token is bound to that digest, so if the
  file changes between approval and use, the token is refused
  (`confirm_expired`).

### Argv policy for `/v1/exec` and `/v1/run` (task 07)

- **Default deny:** without `[argv_rules]` every command is refused
  (`400 argv_not_allowed`). This is an operator-facing change, so ship an
  explicit rule set (see the example ini).
- **Always denied, by basename** (`/bin/sh` == `sh`), whatever the rules say:
  - shells and `su`/`sudo`/`doas`
  - the wrappers `env`, `busybox`, `nice`, `nohup`, `timeout`, `xargs`, `stdbuf`,
    `setsid`, `chroot`, `unshare`, `nsenter`, `ionice`, `taskset`, `script`, `watch`
- **Metacharacters** `; & | \` $ ( ) < >` and newline are refused in argv[0] only.
  `docker exec` never invokes a shell, so later arguments are inert data:
  `grep 'a|b' file` and `python -c 'print(1); print(2)'` are fine.

### J. SelfUpdateDriver wiring (resolved in task 03)

The former M4 deviation (driver unwired) is resolved: `POST /v1/self/update`
runs the fixed driver as a daemon job (section D).

### K. Agent-side client, CLI, Hermes and pydantic-ai (task 04)

All four surfaces cover **every** daemon route. `dockerctl/routes.py` is the
route table, and a test fails if any surface misses a route.

| Surface | Where | Notes |
|---|---|---|
| Python client | `client/dockerctl_client.py` | stdlib only and copyable into an image; one method per route (`exec`, `exec_stream`, `run`, `logs`, `compose`, `confirm_redeem`, `containers`, `sandbox_create`, `container_*`, `self_restart`, `self_update`, ...) |
| CLI | `client/dockerctl` | one subcommand per method (`exec-status`, `sandbox-create`, `container-delete`, ...); argv after `--`; JSON output, rc 0/1/2 |
| Hermes | `hermes/dockerctl_tool.py` | one thin function per method, returning the `ClientResult` fields as a dict |
| pydantic-ai | `client/pydantic_ai_dockerctl.py` | optional (`pip install pydantic-ai-slim`, verified with 2.81.0): `DockerCtl` capability with 15 tools |
| Skill | `skills/dockerctl/SKILL.md` | for the `Skills` capability of `pydantic-ai-harness[skills]`: `Skills('<dir containing dockerctl/>')` |

Connection and trust:
- Base URL `https://GATEWAY:8443`.
- Token: re-read per attempt from `token`, `<secrets_dir>/token`, or
  `/run/secrets/dockerctl/token`.
- **CA**: `ca_file`, else `<secrets_dir>/ca.crt`, else `/run/secrets/dockerctl/ca.crt`.
  An `https` URL with no CA **fails closed** (`no_ca`) and never uses system trust.

Retries and idempotency:
- GETs are retried with backoff. **POST/DELETE are retried only with an
  `Idempotency-Key`**; every helper and CLI subcommand sends one (`--idempotency-key`
  to pin it).
- The daemon caches the first **2xx** response per (identity, key) for 600 s:
  - the same request replays it (`Idempotent-Replay: true`) without executing again
  - a different request with the same key, or one while the first is in flight,
    gets `409 idempotency_conflict`
  - 4xx/5xx responses are not cached

pydantic-ai approval flow:
1. A gated call (`remove_container` of a configured container, `compose`
   down/deploy/changed model, `recreate_container` with an image, `update_self`)
   ends the run with `DeferredToolRequests`. Its metadata holds `intent_id` and
   `approve_command`.
2. A human runs that command on the host: `dockerctl-confirm approve <id>`.
3. Resume with `DeferredToolResults(approvals={tool_call_id: True},
   metadata=requests.metadata)`. The tool redeems the intent and replays the
   call exactly once, with `Idempotency-Key = tool_call_id`.

The agent can never approve.

### L. Secrets hygiene

Token material lives only under the read-only secrets mount; never logged,
never echoed (client omission rule: no Authorization header when no token
resolves; structured guidance carries no token material); audit records
contain no tokens (P1 invariant).

### M. Confirm gate approval (task 01)

Dangerous operations (`compose down`, and `compose up` with an `image`) are
gated by a host-side human approval. **Approval is possible only on the host.**
No request arriving on a gateway listener can approve anything: the daemon
answers `POST /v1/confirm {"approve": ...}` with `403 approval_not_allowed`
for every caller, including valid agent tokens.

Flow:
1. The agent calls the dangerous op and gets `403 confirm_required` with
   `error.fields.intent_id`. The intent is pending, bound to the op + payload
   and to the calling identity, and expires after 10 min (wall clock).
2. The operator reviews it and decides on the host:

       dockerctl-confirm list [--all]            # pending intents, with op + payload
       dockerctl-confirm approve <intent_id>
       dockerctl-confirm reject  <intent_id>

   The helper writes directly into `<state_dir>/confirm` (the IntentStore)
   under the store's cross-process flock, and makes no network call. The state
   dir comes from `--state-dir`, else `[server] state_dir` in `--config`
   (default `/etc/dockerctl/dockerctl.ini`), else `/var/lib/dockerctl`.
   With a containerized daemon:
   `docker exec <daemon> dockerctl-confirm approve <id> --state-dir <state>`.
   Exit codes: `0` ok, `2` refused (unknown, expired, rejected, already
   decided), `3` skipped (another helper holds `<state>/confirm/.helper.lock`).
3. The agent redeems the approved intent: `POST /v1/confirm {"intent_id"}`
   returns `201 {confirmation_token, expires_in_s}`. One approval yields exactly
   **one** token. Only the identity that created the intent can redeem it.
4. The agent retries the op with `confirmation_token`. The token is single-use
   (atomic consume), expires after 10 min, and is bound to op + payload + owner.

Error-code vocabulary:

| Code | Status | Meaning |
|---|---|---|
| `confirm_required` | 403 | Dangerous op without a token. `fields.intent_id` names the new pending intent |
| `confirm_expired` | 403 | Unknown/unapproved/expired/already-issued intent, or an expired/used/mismatched token, or another identity's intent (deliberately one code: no oracle) |
| `approval_not_allowed` | 403 | Approval attempted over the API. Use `dockerctl-confirm` on the host |

Upgrade note: the store now records wall-clock times. Rows written by older
versions (monotonic clock) are treated as expired, so re-request any intent
that was pending during the upgrade.

Deferred (task 01 decisions): there is no `[auth] admin_keys` tier, because
no API route accepts admin actions (approval has no network surface). Per-key
binding of a token to a source container is also deferred to the
containerized deployment task (09), since container IPs change on every recreate.

### N. `/v1/run` ephemeral containers (task 02)

`POST /v1/run` starts a throwaway container in an operable network, for
example to test a program in isolation. It is removed once it exits.

Request body:

| Field | Required | Rules |
|---|---|---|
| `image` | yes | `[images] allow` repo with an explicit tag (bare `:latest` rejected) |
| `argv` | yes | non-empty string array; `[argv_rules]` + shell/metacharacter bans apply |
| `ttl_s` | no | 1..`[limits] run_ttl_cap_s` (default `run_default_ttl_s`) |
| `network` | no | must be one of `[networks] operable` (default: the first). Anything else, including `host` or `bridge`, gets `403 scope_denied` |
| `env` | no | object: at most 32 keys matching `^[A-Za-z_][A-Za-z0-9_]{0,63}$`, string values, at most 8 KiB total |
| `workdir` | no | absolute path, at most 256 chars |

Response: `202 {job_id, container_id, container, network}`. `container` is
`dockerctl-run-<first 8 hex of job_id>`, which is also a network alias, so
siblings on that network can reach it by name.

Lifecycle: `docker create` (hardened) → `docker start` → `docker wait`
(TTL-bounded) → `State.StartedAt` check → `docker logs` (stdout/stderr kept
apart, `--tail [limits] logs_tail_max`) → `docker rm -f`. The captured
output and the real exit code (including non-zero) appear in
`GET /v1/exec/{job_id}` and `GET /v1/exec/{job_id}/stream`. Output is also
captured before removal on TTL expiry and on `DELETE /v1/exec/{job_id}`.

Hardening on every run container:
- `[run]` limits: `memory` (512m), `cpus` (1.0), `pids_limit` (256),
  `read_only` (false).
- Always `--cap-drop ALL --security-opt no-new-privileges`.
- Labels `dockerctl.owner=dockerctl` and `dockerctl.job_id=<job_id>`.

While alive, a run container is reachable by `GET /v1/logs` and
`POST /v1/exec`, even without a `[containers]` pattern. That needs both the
`dockerctl.owner=dockerctl` label and membership of an operable network,
re-checked on every exec.

Error codes:

| Code | Status | Meaning |
|---|---|---|
| `scope_denied` | 403 | `network` is not operable |
| `image_not_allowed` | 400 | the image is not allowlisted, or has no explicit tag |
| `argv_not_allowed` | 400 | argv rejected by `[argv_rules]` |
| `invalid_argument` | 400 | bad `ttl_s`, `env`, `workdir` or body shape |
| `run_create_failed` | 503 | `docker create` failed |
| `run_start_failed` | 503 | `docker start` failed; the container was removed and the job is `failed` |
| `run_unavailable` | 503 | the daemon has no executor |
| `daemon_busy` | 503 | the memory bound for job buffers is exhausted |

Job-level `error_code` values: `run_ttl_expired` (state `lost`) and
`run_failed` (`docker wait` failed or the container never started; state
`lost`).

### O. Error-code vocabulary and boot guards (task 08)

Every error body is `{"error": {"code", "message", "fields"}}`. The
vocabulary is single-sourced in `dockerctl/errors.py` (`ERROR_CODES`).
A test fails if the code raises anything not listed there, or if this table
misses a code.

| Code | Status | Meaning |
|---|---|---|
| `argv_not_allowed` | 400 | argv rejected by [argv_rules] / shell + metacharacter bans |
| `compose_file_unreadable` | 400 | pinned compose file present but unparseable (fail-closed) |
| `image_not_allowed` | 400 | image repo not in [images] allow, or no explicit tag |
| `invalid_argument` | 400 | malformed body/query field (type, range, shape) |
| `invalid_container` | 400 | container name has an illegal shape |
| `unauthorized` | 401 | missing, malformed or unknown bearer token |
| `approval_not_allowed` | 403 | approval attempted over the API; use dockerctl-confirm on the host |
| `confirm_expired` | 403 | intent/token unknown, unapproved, used, expired or another identity's |
| `confirm_required` | 403 | dangerous op needs host approval; fields.intent_id names the intent |
| `scope_denied` | 403 | target/network/compose file outside the configured scope |
| `source_network_denied` | 403 | peer is not a member of an accept_from network (pre-auth) |
| `container_not_found` | 404 | target container absent from the engine |
| `self_target_required` | 403 | the caller's container could not be resolved from its peer IP |
| `not_compose_service` | 403 | container/service is not part of the pinned compose project |
| `not_found` | 404 | unknown route or job (or another identity's job) |
| `idempotency_conflict` | 409 | Idempotency-Key reused for a different (or in-flight) request |
| `buffer_lost` | 410 | requested stream offset already evicted; fields.frontier |
| `body_too_large` | 413 | request body exceeds [server] max_body_bytes (nothing was read) |
| `too_many_streams` | 429 | [limits] max_streams concurrent streams already open |
| `rate_limited` | 429 | rate limit exceeded; fields.retry_after_s |
| `internal_error` | 500 | unexpected daemon failure (also job spawn failure) |
| `container_op_failed` | 503 | a docker lifecycle operation (rm) failed |
| `daemon_busy` | 503 | job buffer memory bound exhausted |
| `executor_unavailable` | 503 | daemon has no docker executor for this operation |
| `network_inspect_failed` | 503 | network membership could not be verified (fail-closed) |
| `run_create_failed` | 503 | /v1/run: docker create failed |
| `run_start_failed` | 503 | /v1/run: docker start failed (container removed, job failed) |
| `run_ttl_expired` | 503 | /v1/run: TTL expired (synchronous epilogue only) |
| `run_unavailable` | 503 | /v1/run: daemon has no executor |

Job-level `error_code` values (in `GET /v1/exec/{id}`, not HTTP errors):
`run_ttl_expired`, `run_failed`, `run_start_failed`, `run_create_failed`.

Configuration keys added in task 08:
- `[auth] reload_s` (default 15, minimum 5): how often credentials are
  re-read for rotation/revocation. Previously this reused
  `[networks] cache_refresh_s`.
- `[limits] docker_runner_slice_s` (default 5.0): per-iteration `docker wait`
  slice for run containers.
- `[limits] watch_interval_s` (default 5): cadence of the adoption-slot
  watcher.
- `[networks] operable` must be a subset of `accept_from`. Anything else is
  now a boot error (exit 2), not a warning.

Boot guard against test hooks: `python -m dockerctl.dockerctl` refuses to start
(exit 2, `boot_refused_test_env` on stderr) when any environment variable
starting with `DOCKERCTL_FAKE_`, `DOCKERCTL_COMPOSE_` or `DOCKERCTL_CONTRACT_`
is set. The production daemon has no contract or test mode. Contract tests run
the same `Daemon` through `tests/contract/contract_daemon.py`, which injects
the fakes from `tests/fakes.py` explicitly. There is no peer-override header,
no compose-directory override, and no hardcoded image allow in production.

### P. Container lifecycle routes (task 03)

**Target rule** for every named route: the container is on a `[networks]
operable` network **and** either matches a `[containers]` pattern or carries
`dockerctl.owner=dockerctl` (an owned `dockerctl-run-*`/`dockerctl-sbx-*`).
Membership is re-checked inside the executor seam right before acting.

| Route | Behaviour |
|---|---|
| `GET /v1/containers` | `{containers: [{name, id, image, state, owned, network}]}`, in-scope only |
| `GET /v1/containers/{name}` | `{name, id, image, state, health, networks, owned, compose_project, compose_service}` |
| `POST /v1/containers` | sandbox: `{image, argv?, env?, workdir?, network?, name_suffix?}` → `201 {container: dockerctl-sbx-<suffix>, container_id, network}`. Created **and started** with the `[run]` limits, `--cap-drop ALL`, `no-new-privileges`, owner + `dockerctl.kind=sandbox` labels, and a network alias. There is no TTL; the agent removes it |
| `POST /v1/containers/{name}/start` \| `stop` \| `restart` | supervised job → `202 {job_id, container, action}`. Non-owned targets are charged to the control rate bucket |
| `DELETE /v1/containers/{name}` | owned → `200 {removed: true}`. A `[containers]` match → `403 confirm_required` (op `containers.delete`), then retry with `confirmation_token` |
| `POST /v1/containers/{name}/recreate {image?}` | only for services of the pinned compose project; otherwise `403 not_compose_service`. Runs the compose pipeline (`up -d --no-deps --force-recreate <service>`) with the same model validation and digest/image gate as section I |
| `POST /v1/self/restart` | restarts the **caller**, resolved from its peer IP (`403 self_target_required` otherwise). Returns `202 {job_id, container, restarting: true}`. `docker restart -t 10` runs about 1 s later, so the response is delivered first. The client then polls `/health`, absorbing the one 403 after recreate (section C) |
| `POST /v1/self/update {image}` | section D |

### Q. Runtime limits, streaming and restart recovery (task 06)

Connection and request bounds (`[server]`):

| Key | Default | Effect |
|---|---|---|
| `handshake_timeout_s` | 10 | TLS handshake deadline. The handshake runs in the connection's own worker thread (the listening socket is plain TCP), so an idle or slow peer only occupies one worker until this timeout and never stalls the listener |
| `max_connections` | 64 | concurrent connection workers; when saturated, new connections are closed immediately |
| `max_body_bytes` | 1048576 | larger `Content-Length` → `413 body_too_large`, answered **without reading** the body and with the connection closed. A malformed `Content-Length` → `400 invalid_argument` |

The source-network gate runs **before** any body byte is read, so a
non-member peer gets the audited `403 source_network_denied` and its body is
never consumed. The gate still runs after the TLS handshake, so non-members
receive a structured 403 rather than a TCP reset.

Streaming (`[limits] max_streams`, default 16):
- `GET /v1/exec/{id}/stream` and `GET /v1/logs?follow=1` are written with
  chunked transfer encoding as events arrive (NDJSON lines, shapes unchanged).
- More than `max_streams` concurrent streams → `429 too_many_streams`.
- Every stream ends by `[limits] follow_timeout_s` at the latest.

`GET /v1/logs`:
- Charged to the control rate bucket.
- New `since` query parameter (seconds, or an RFC3339 timestamp).
- `follow` polls `docker logs --timestamps` at most every 0.5 s and emits only
  lines it hasn't sent yet. The sliding tail window no longer stalls the
  follow. Timestamps are stripped from `data`.

Restart recovery (boot reconcile):
- The daemon lists `docker ps -a --no-trunc --filter
  label=dockerctl.owner=dockerctl` (NDJSON).
- **Adopted:** `dockerctl-run-*`/`dockerctl-job-*` with a `dockerctl.job_id`
  label. They're registered as reconciled jobs, and running ones hold an
  adoption slot until they finish.
- **Reaped** (`rm -f`): owned-prefix containers without a job id.
- **Skipped:** everything else, including the agent's `dockerctl-sbx-*`
  sandboxes, which survive daemon restarts untouched.
- The result is logged as `reconcile_completed {adopted, reaped, skipped}`.

Known limitation: an adopted `/v1/run` container loses its output-capture and
TTL epilogue, because that belonged to the previous daemon process. The
container keeps running until it exits on its own and is then left in place
(visible in `docker ps -a`); remove it on the host with `docker rm`.

