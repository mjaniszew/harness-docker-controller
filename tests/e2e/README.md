# dockerctl real end-to-end test

`run_e2e.sh` runs the real `dockerctl` daemon against the local Docker engine
and drives it from inside a sibling "harness" container, just as an agent
container would. Nothing is mocked: the daemon runs with no `DOCKERCTL_FAKE_NET*`
hooks and shells out to the real `docker` CLI over the mounted engine socket.

## Run

    bash tests/e2e/run_e2e.sh          # ~40 s; optional: E2E_PORT=18443

Results go to `docs/review/e2e/`. The script clears that directory's `*.log`
files at the start of each run.

| file | content |
|---|---|
| `00-setup.log`, `00-config.ini.log`, `00-compose.yaml.log` | environment, gateway IPs, container IPs, the rendered ini (token redacted), the harness compose file |
| `01..10-*.log` | one log per scenario: every request (method, URL, redacted auth header, body), status, response body, `RESULT` line, plus host-side evidence where relevant |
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
  pulls is removed again at exit.
- These names must not already exist on the host: containers `dctl-e2e-*`,
  networks `bob-harness-network` and `dctl-e2e-other`, and image tag
  `dctl-e2e-alpine:1`. The script refuses to start if any of them exist, and it
  never touches other containers.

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
  `<tmp>/dctl-e2e-harness/compose.yaml` (`name: dctl-e2e-harness`). That path
  is `[compose] pinned_project_dir`, so `/v1/compose` acts on the harness's own
  project. The harness has the `client/` files, the token and `ca.crt` under
  `/run/secrets/dockerctl`, and `scenarios.py`.
- **Target** `dctl-e2e-target`: an alpine container on `bob-harness-network`
  that prints `tick N` every second.
- **Outsider** `dctl-e2e-outsider`: a container on `dctl-e2e-other`. It matches
  the `[containers]` regex but is not on an operable network. Scenario 10 runs
  from it.

## Scenarios

| # | what | expected |
|---|---|---|
| 01 | `GET /health` with no token, `GET /v1/version` | 200, 200 |
| 02 | a bad 64-hex token, no token, and a malformed token | 401 `unauthorized` |
| 03 | the real `client/dockerctl` CLI (`health`, `jobs`) and `DockerCtlClient` | rc 0 / `ok=True` |
| 04 | exec `uname -a` and `echo hi` in the target, then poll status and read the stream | `exited`, exit 0, output present |
| 05 | `/v1/logs` with tail, then follow (`follow_timeout_s=3`) | 200, tick lines |
| 06 | `/v1/run` of `dctl-e2e-alpine:1 echo run-marker-e2e`, `ttl_s=12`. `docker events` on the host records the container lifecycle | the container is started and its output is captured |
| 07 | `/v1/compose restart`, which restarts the harness itself; the host compares `StartedAt` before and after | `StartedAt` changes and the job exits 0 |
| 08 | `/v1/compose down` returns 403 `confirm_required`. With the **agent** token: `{intent_id}` before approval, then `{approve}`, then `{intent_id}` again | 403, 403 `approval_not_allowed`, 403 (no self-approval; task 01) |
| 08b | `/v1/compose down` again, still without host approval | 403 `confirm_required` |
| 08c | last step: the host runs `docker exec dctl-e2e-daemon python3 /repo/confirm_helper.py list` / `approve <id> --state-dir <state>`. Then the agent redeems the token, asks for a second token, and runs compose down with the first | 201, 403 (one token per approval), 202, and the harness project is removed |
| 09 | exec on an unlisted name, exec and logs on the off-network outsider, and an `sh -c` argv | 403 `scope_denied` (allowlist / membership), 400 `argv_not_allowed` |
| 11a | the host adds `privileged: true` to the pinned compose file; the harness calls `/v1/compose up` | 403 `scope_denied`, `fields.key=privileged` (task 07) |
| 11b | file restored; `/v1/compose up` of a model whose digest was never approved | 403 `confirm_required` (task 07 digest gate) |
| 10 | requests from the outsider, which is on another bridge | 403 `source_network_denied`, before auth |

dockerctl behaviour that departs from the expected result is recorded as a
`BUG-CONFIRMED` result. The test does not "fix" it. Scenario 08c runs last
because it really does take down the harness's compose project. That project
is only the e2e harness: its project name is `dctl-e2e-harness`, not
`bob-the-agent`.

## Cleanup guarantee

An `EXIT` trap runs on success, on failure, and on Ctrl-C. It:

- stops the background `docker events`
- runs `compose down` for the e2e project
- removes the daemon, harness, target and outsider containers, plus any
  container still attached to the two test networks (`/v1/run` leftovers)
- removes both networks
- removes the `dctl-e2e-alpine:1` tag and any image this run pulled
- deletes the temp dir

It then writes `99-cleanup.log` as proof.

## Deviations from production

- The daemon runs in a host-networked container instead of the systemd unit
  that `install.sh` sets up. Its config, certs, state and token live in a temp
  dir instead of `/etc/dockerctl` and `/var/lib/dockerctl`.
- The test sets an explicit `[argv_rules]` (`uname`, `echo`, `cat`, `ls`
  prefixes) and `[images] allow = dctl-e2e-alpine`. Its limits are lower than
  production (`follow_timeout_s=3`, `compose_ops_per_min=10`).
- No `allow_loopback` fallback was needed. The host-networked daemon bound the
  bridge gateway IP on Docker Desktop.
