# dockerctl real end-to-end test

`run_e2e.sh` runs the real `dockerctl` daemon against the local Docker engine
and drives it from inside a sibling "harness" container, just as an agent
container would. Nothing is mocked: the daemon runs with no `DOCKERCTL_FAKE_NET*`
hooks and shells out to the real `docker` CLI over the mounted engine socket.

## Run

    bash tests/e2e/run_e2e.sh          # ~150 s; optional: E2E_PORT=18443

Results go to `docs/review/e2e/`. The script clears that directory's `*.log`
files at the start of each run.

| file | content |
|---|---|
| `00-setup.log`, `00-config.ini.log`, `00-compose.yaml.log` | environment, gateway IPs, container IPs, the rendered ini (token redacted), the harness compose file |
| `01..19-*.log` | one log per scenario: every request (method, URL, redacted auth header, body), status, response body, `RESULT` line, plus host-side evidence where relevant |
| `90-summary.log` | all `RESULT` / `HOST RESULT` / `OBSERVATION` lines |
| `98-daemon-stdout.log`, `98-daemon-audit.jsonl.log` | daemon NDJSON stdout and audit trail (identities are sha256 digests) |
| `99-cleanup.log` | `docker ps -a` / `network ls` / `images` / `volume ls` filtered for e2e names after cleanup, plus a check that the temp dir is gone |

Tokens are redacted to their first 6 characters: the bearer token, and the
confirmation token, which is a one-time token.

## Prerequisites

- Docker Desktop or a Linux Docker Engine with `docker compose` v2 on the host.
  Tested on Docker Desktop for macOS with Engine 29.4.3.
- `openssl` on the host. It needs `-addext` support, which OpenSSL 3.x has.
- Network access to pull official images the host does not already have:
  `python:3.13-slim`, `docker:cli`, `alpine:latest`. Any image that this run
  pulls is removed again at exit. Scenario 03b also needs PyPI access from
  inside the harness container to install `pydantic-ai-slim==2.81.0`.
- These names must not already exist on the host: containers `dctl-e2e-*`
  (including `dctl-e2e-victim`) and `dockerctl-sbx-{e2e,py03,cli03,pai03b}`, networks `bob-harness-network` and
  `dctl-e2e-other`, and image tags `dctl-e2e-alpine:1` and
  `dctl-e2e-harness:{v1,v2,bad,last-good}`. The script refuses to start if any
  of them exist, and it never touches other containers.

## Topology

- **Daemon** `dctl-e2e-daemon`: a stock `python:3.13-slim` container with
  `--network host`. On Docker Desktop, that is the Linux VM's namespace, which
  holds the bridge gateway IPs. It mounts `/var/run/docker.sock` and the repo
  (read-only), and mounts the temp dir at the same absolute path. The `docker`
  CLI and the compose plugin are static binaries. They are copied out of the
  official `docker:cli` image with `docker cp` and bind-mounted. No image is
  built, so no build cache is left behind.
- **`bob-harness-network`**: a user-defined bridge that serves as both
  `accept_from` and `operable`. The daemon binds only `<gateway>:18443`. The
  server certificate carries an IP SAN for that gateway and is signed by a
  throwaway CA that has `keyUsage`, so verification passes on Python
  3.13/OpenSSL 3.5.
- **Harness** `dctl-e2e-harness`: started from the compose project
  `<tmp>/dctl-e2e-harness/compose.yaml` (`name: dctl-e2e-harness`, service key
  `harness`). That path is `[compose] pinned_project_dir`, so `/v1/compose`
  acts on the harness's own project, and `[compose] agent_service = harness`
  makes it the `/v1/self/update` target. Its image is `dctl-e2e-harness:v1`,
  and it has a healthcheck that fails when the file `/BAD` exists.
- **Harness images** (task 03): made with `docker commit` and no build, so no
  build cache is left. `v1` and `v2` are both committed from a never-started
  `python:3.13-slim` container and differ only by a `LABEL`, so they have
  distinct image ids. `bad` is committed from a container that ran
  `touch /BAD`, so it is always unhealthy. The daemon itself creates
  `dctl-e2e-harness:last-good` during scenarios 15 and 16. The harness has the `client/` files, the token and `ca.crt` under
  `/run/secrets/dockerctl`, and `scenarios.py`.
- **Target** `dctl-e2e-target`: an alpine container on `bob-harness-network`
  that prints `tick N` every second.
- **Victim** `dctl-e2e-victim` (task 04): an alpine `sleep` container on
  `bob-harness-network`. The e2e ini extends the `[containers]` regex to
  `^dctl-e2e-(target|outsider|victim)$`, so removing it is confirm-gated.
  Scenario 03b removes it through the pydantic-ai adapter after host approval;
  nothing else uses it.
- **Outsider** `dctl-e2e-outsider`: a container on `dctl-e2e-other`. It matches
  the `[containers]` regex but is not on an operable network. Scenarios 10, 17
  (idle holder) and 18b run from it.

## Scenarios

| # | what | expected |
|---|---|---|
| 01 | `GET /health` with no token, `GET /v1/version` | 200, 200 |
| 02 | a bad 64-hex token, no token, and a malformed token | 401 `unauthorized` |
| 03 | task 04: EVERY `DockerCtlClient` method and EVERY `client/dockerctl` subcommand (CLI via `DOCKERCTL_SECRETS_DIR`, so the CA comes from `<secrets_dir>/ca.crt`): `health`, `version`, `jobs`; `exec` (echo in the target) -> `exec-status` -> `exec-stream` -> `exec-cancel` (finished job); `run` `dctl-e2e-alpine:1`; `logs`; `compose logs`; `confirm-redeem` of an unknown intent; `containers`, `container`; `sandbox-create` (`dctl-e2e-alpine:sleeper`, suffix `py03` / `cli03`) -> `container-stop` -> `container-start` -> `container-restart` -> `container-delete`; `container-recreate` of the target; `self-update` with a non-allowlisted image; `self-restart` is NOT called (14 covers it): Python checks the method exists, CLI checks `self-restart --help`. Then: (a) two identical `POST /v1/exec` with one `Idempotency-Key`, and two identical `POST /v1/run` of the sleeper with one key; (b) the same key with a different argv; (c) `DockerCtlClient` with an `https` URL, an empty `secrets_dir`, no `ca_file` and `DEFAULT_SECRETS_CA_PATH` patched to a missing path (the real `/run/secrets/dockerctl/ca.crt` is mounted), with `urlopen` counted | every call 2xx (jobs exit 0, output present), except the expected 403 `confirm_expired` / 403 `not_compose_service` / 400 `image_not_allowed` (CLI rc 1). (a) same `job_id`, only the second response has `Idempotent-Replay: true`, `/v1/jobs` lists exactly one live run job for the replayed run (which is then cancelled); (b) 409 `idempotency_conflict`; (c) `no_ca`, 0 attempts, 0 `urlopen` calls. Host: the `py03`/`cli03` sandboxes and the replayed run container are gone. One `RESULT` line per check (`03`, `03-idem-*`) plus a per-method table in the log |
| 03b | task 04: pydantic-ai adapter. The host runs `pip install pydantic-ai-slim==2.81.0` inside the throwaway harness container (never on the host). The harness runs `Agent(FunctionModel(...), output_type=[str, DeferredToolRequests], capabilities=[DockerCtl(DockerCtlClient(E2E_BASE_URL, secrets_dir=/run/secrets/dockerctl))])`: (i) `docker_health` + `list_containers`; (ii) phase 1: `create_sandbox` (suffix `pai03b`), then `remove_container(dctl-e2e-victim)`. The run ends with `DeferredToolRequests`, the intent id goes to the shared dir, the host approves it with `confirm_helper.py approve`, and then writes `<shared>/pai_approved`. Phase 2 resumes in the same process with `DeferredToolResults(approvals={id: True}, metadata=requests.metadata)`, and the model then calls `remove_container` on its own sandbox. Every tool call and return is logged, with tokens redacted | (i) both `ok`, victim listed; phase 1: approval request for the victim call with `{intent_id, op=containers.delete, approve_command}`, sandbox created, victim still running on the host; phase 2: victim `removed:true`, sandbox `removed:true` (owned, no approval). Host: `docker events` records exactly one `destroy` of the victim, and neither container is left |
| 04 | exec `uname -a` and `echo hi` in the target, then poll status and read the stream | `exited`, exit 0, output present |
| 05 | `/v1/logs` with `tail=5`; `since=3` (non-follow); then a streamed follow with `tail=2` (`follow_timeout_s=6`) that is read line by line with arrival times | 200 with tick lines; `since=3` returns 1-4 lines; the follow is `Transfer-Encoding: chunked`, delivers more than 2 distinct, ordered tick lines with no duplicates (lines keep coming after the 2-line window is full, spread over at least 2 s), and ends with `{"event":"end","reason":"timeout"}` (task 06) |
| 06 | `/v1/run` of `dctl-e2e-alpine:1 echo run-marker-e2e`, `ttl_s=12`. `docker events` on the host records the container lifecycle | the container is started and its output is captured |
| 07 | `/v1/compose restart`, which restarts the harness itself; the host compares `StartedAt` before and after | `StartedAt` changes and the job exits 0 |
| 08 | `/v1/compose down` returns 403 `confirm_required`. With the **agent** token: `{intent_id}` before approval, then `{approve}`, then `{intent_id}` again | 403, 403 `approval_not_allowed`, 403 (no self-approval; task 01) |
| 08b | `/v1/compose down` again, still without host approval | 403 `confirm_required` |
| 08c | last step: the host runs `docker exec dctl-e2e-daemon python3 /repo/confirm_helper.py list` / `approve <id> --state-dir <state>`. Then the agent redeems the token, asks for a second token, and runs compose down with the first | 201, 403 (one token per approval), 202, and the harness project is removed |
| 09 | exec on an unlisted name, exec and logs on the off-network outsider, and an `sh -c` argv | 403 `scope_denied` (allowlist / membership), 400 `argv_not_allowed` |
| 11a | the host adds `privileged: true` to the pinned compose file; the harness calls `/v1/compose up` | 403 `scope_denied`, `fields.key=privileged` (task 07) |
| 11b | file restored; `/v1/compose up` of a model whose digest was never approved | 403 `confirm_required` (task 07 digest gate) |
| 10 | requests from the outsider, which is on another bridge | 403 `source_network_denied`, before auth |
| 12 | `POST /v1/containers` with `dctl-e2e-alpine:sleeper`, `name_suffix=e2e`; `GET /v1/containers`; `POST .../stop`; `DELETE` of the sandbox; `GET` and `DELETE` of `dctl-e2e-target` | 201 `dockerctl-sbx-e2e`, listed `owned:true`, stop job exits 0 (the host sees `exited`), 200 `removed` (the host sees it gone), 200, 403 `confirm_required` (never approved, so the target keeps running) |
| 13 | `POST /v1/containers/dctl-e2e-target/restart` | 202, the job exits 0, and the host sees the target's `StartedAt` change |
| 14 | `POST /v1/self/restart` from the harness. The host waits for the harness to come back, then the driver runs again inside it and polls `/health` and the job | 202 `restarting:true`, harness `StartedAt` changes, 200, job exits 0 |
| 15 | `POST /v1/self/update {image: dctl-e2e-harness:v2}`, then host approval with `confirm_helper.py approve`, then the token, then the update. The host waits for the `inflight:false` line in `last-good.jsonl` | 403 `confirm_required`, 201, 202. The harness runs `:v2` (same image id) and is healthy, `last-good.jsonl` has `update-done`, and the job exits 0 with `update-done` in its stream |
| 16 | rollback drill: the same flow with `dctl-e2e-harness:bad` | the new container goes unhealthy, then rollback. `last-good.jsonl` gets a `rollback` event, the harness runs `:last-good` (image id == `:v2`) and is healthy, and the job exits 1 with `rollback` in its stream |
| 17 | idle-socket stall: the outsider opens 4 raw TCP sockets to the daemon and never sends a TLS ClientHello (`docker exec -d ... scenarios.py 17hold`). While they are open, the harness calls `GET /health` and `GET /v1/version` with a 2 s timeout. Then the host stops the holder | 200 within 2 s; the holder reports the sockets were still open when stopped, so the check really ran during the stall (task 06: per-connection handshake in a worker) |
| 18 | body bounds. From the harness, raw HTTP over TLS: `POST /v1/exec` with `Content-Length: 2097152` and only the headers sent; `Content-Length: abc`; a 1 MiB + 1 byte body that is actually sent. Then `/health`. From the outsider (18b): `POST /v1/exec` with a 100 KiB body. The host counts `body_too_large` and the outsider's `source_network_denied` lines in `audit.jsonl` | 413 `body_too_large`; 400 `invalid_argument`; 413, or a reset while the body is being sent (counted in the audit); 200. 18b: 403 `source_network_denied` (task 06) |
| 19 | boot reconcile across a daemon restart: the harness `POST /v1/run`s `dctl-e2e-alpine:sleeper` (`ttl_s=60`), the host runs `docker restart dctl-e2e-daemon`, and the harness polls `/health` again. The host reads the last `reconcile_completed` stdout event and `docker ps -a --filter name=dockerctl-run-`, then removes the run container with `docker rm -f` (runs have no DELETE route) | a second `daemon_started`; 200; `reconcile_completed` with `adopted>=1`; the run container still exists, so it was adopted rather than reaped (task 06) |

dockerctl behaviour that departs from the expected result is recorded as a
`BUG-CONFIRMED` result. The test does not "fix" it. The run order is 01, 02, 03, 03b, 04-10,
11a/11b, 17, 18, 12-16, 19, then 08c. Scenario 19 restarts the daemon after
the harness-recreating scenarios 14-16. Tokens, intents and the audit log
live on the host bind mount, so they survive the restart. Scenario 08c runs last
because it really does take down the harness's compose project. That project
is only the e2e harness: its project name is `dctl-e2e-harness`, not
`bob-the-agent`.

## Cleanup guarantee

An `EXIT` trap runs on success, on failure, and on Ctrl-C. It:

- stops the background `docker events`
- runs `compose down` for the e2e project
- stops the background `docker events` watcher of scenario 03b
- removes the daemon, harness, target, victim and outsider containers, the
  `dockerctl-sbx-{e2e,py03,cli03,pai03b}` sandboxes and the `dctl-e2e-badsrc` helper, plus any
  container still attached to the two test networks (`/v1/run` leftovers)
- removes both networks
- removes the scenario-19 run container and the scenario-03 replayed run
  container (by their recorded names), in case the run stopped before they
  were removed
- removes the `dctl-e2e-alpine:{1,exit3,sleeper}` tags, the
  `dctl-e2e-harness:{v1,v2,bad,last-good}` tags, and any image this run pulled
- deletes the temp dir. The pydantic-ai packages that 03b installs live only
  inside the harness container, so they go when the container goes.

It then writes `99-cleanup.log` as proof.

## Deviations from production

- The daemon runs in a host-networked container instead of the systemd unit
  that `install.sh` sets up. Its config, certs, state and token live in a temp
  dir instead of `/etc/dockerctl` and `/var/lib/dockerctl`.
- The test sets an explicit `[argv_rules]` (`uname`, `echo`, `cat`, `ls`
  prefixes) and `[images] allow = dctl-e2e-alpine, dctl-e2e-harness, python`.
  `[containers]` also maps `harness = ^dctl-e2e-harness$`, and `[compose]`
  sets `agent_service = harness` and `health_timeout_s = 60`. Its limits are lower than
  production (`follow_timeout_s=6`, `compose_ops_per_min=10`). The
  daemon container is started without `--rm`, so `docker restart` in
  scenario 19 re-runs the same command.
- No `allow_loopback` fallback was needed. The host-networked daemon bound the
  bridge gateway IP on Docker Desktop.

## Installer under systemd (`install_systemd.sh`, task 05 DoD 8)

    bash tests/e2e/install_systemd.sh   # ~70 s; evidence: docs/review/e2e/20-install-systemd.log

This test runs the real `install.sh` on a systemd host and checks the units it
installs. `run_e2e.sh` deletes every `*.log` in `docs/review/e2e/`, including
`20-install-systemd.log`, so run this test after `run_e2e.sh`.

- **Host**: `dctl-sysd-host` is a throwaway container booted with
  `/sbin/init`. It runs with `--privileged --cgroupns=host`, mounts
  `/sys/fs/cgroup` read-write, uses tmpfs for `/run` and `/run/lock`, runs with
  `--network host` (the Docker Desktop VM namespace, which holds the bridge
  gateway IPs), and mounts the engine socket. Its image `dctl-sysd-host:local`
  is made with `docker run` + `apt-get` + `docker commit`, so nothing is built.
  It contains Debian trixie with systemd, python3, openssl, logrotate and the
  static `docker` CLI from `docker:cli`.
- **Masked units**: units that act on kernel-global or VM-global state are
  masked in that image, because the container is privileged and uses the host
  network namespace. These are sysctl, binfmt, modules-load, udev, networkd,
  resolved, timesyncd, getty and the kernel pseudo-fs mounts.
- **`docker` group**: the harness creates a `docker` group with the socket's
  GID before it installs, just as a docker host would have one. On Docker
  Desktop the socket is `root:root 0660`, so that GID is 0. This only happens
  in the harness. On a Linux host, `docker` is a dedicated group.
- **Install**: the repo files (`install.sh`, `dockerctl/`, `packaging/`,
  `config/`, `confirm_helper.py`) are copied to `/root/src`. The installer runs
  with `DOCKERCTL_ACCEPT_FROM=dctl-sysd-net`,
  `DOCKERCTL_AGENT_SERVICE=dctl-sysd-agent` and
  `DOCKERCTL_COMPOSE_DIR=/opt/data/projects/dctl-sysd-agent`. The agent is
  never `bob-the-agent`: the watchdog inspects this name, and the real
  container must not be touched.
- **Clients**: `dctl-sysd-client` runs on `dctl-sysd-net` and
  `dctl-sysd-outsider` runs on `dctl-sysd-other`. Both use `python:3.13-slim`
  and are started before the install, like an agent that is already running.
  The daemon refreshes membership after a cache miss at most once every
  `cache_refresh_s` (15 s). A container that joins within 15 s of the last
  refresh therefore gets `403 source_network_denied` until the next refresh.

| check | expected |
|---|---|
| `dry_run` | `install.sh --dry-run` exits 0. `find -newer` shows no file changed, and no artifact or `dockerctl` user exists |
| `install` | `install.sh` exits 0, including `systemctl enable --now` |
| `service_active` / `daemon_started` | `systemctl is-active dockerctl` is `active` with `NRestarts=0`. The journal has `daemon_started` with the gateway IP and port 8443 |
| `ini_no_token` | the rendered `/etc/dockerctl/dockerctl.ini` has no 64-hex secret |
| `health_member` / `version_token` | from the member, with the published `tokens/ca.crt` and IP-SAN verification: `GET /health` returns 200, and `GET /v1/version` with the installed token returns 200 |
| `outsider_denied` | from the other network, both routes return 403 `source_network_denied` |
| `watchdog_tick` / `watchdog_timer` | `systemctl start dockerctl-watchdog.service` exits 0 and logs an NDJSON event (`inspect_failed`: there is no agent container). `watchdog/` and `watchdog.lock` exist, and the timer is active |
| `confirm_list` | `dockerctl-confirm list` exits 0 |
| `logrotate_parse` | `logrotate -d /etc/logrotate.d/dockerctl` reports no errors |
| `idempotent` / `health_after_rerun` | a second `install.sh` exits 0. The sha256 of the CA cert, CA key, token, published CA and ini are unchanged, and `/health` still returns 200 |
| `state_ownership` | after `systemctl restart dockerctl`, ownership and modes still match what `install.sh` intends (`/var/lib/dockerctl` is `root:dockerctl 0750`, `ca/` and `ca.key` belong to root, and `server.key` and `token` are `root:dockerctl 0640`) |

Product failures are recorded as `RESULT <check> FAIL` lines; the script exits
non-zero only on harness errors. The EXIT trap removes the `dctl-sysd-*`
containers and networks, the `dctl-sysd-host:local` image, the temp dir, and
any image the run pulled (`debian:trixie` and `docker:cli` unless they were
already there). It then appends the filtered `docker ps -a`, `network ls` and
`images` output to the log as proof.
