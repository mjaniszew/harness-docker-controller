# dockerctl real-Docker integration suite (task 09)

pytest tests that drive the **packaged daemon image**
(`packaging/container/Dockerfile`) against the real Docker engine. They are
opt-in: every test is marked `integration` and its module skips unless
`DOCKERCTL_INTEGRATION=1`. A plain `pytest -q` therefore skips all of them.

## Run

    bash tests/integration/run_integration.sh     # ~3-5 min, mostly the image build

The script runs

    DOCKERCTL_INTEGRATION=1 python3 -m pytest -m integration tests/integration -v

inside a throwaway `python:3.13-slim` runner container. pytest is installed
only inside that container, never on the host. The runner has the `docker`
CLI and plugins (compose, buildx) copied out of `docker:cli`, the engine socket,
the repo (read-only) and a temp dir, both mounted at the same absolute paths
as on the host, so bind paths line up. Output:

| file | content |
|---|---|
| `docs/review/integration/10-integration-run.log` | full pytest transcript, with one `[it ...]` evidence line per check |
| `docs/review/integration/98-*.log` | daemon stdout, audit trail, `last-good.jsonl`, rendered ini (tokens redacted) |
| `docs/review/integration/99-cleanup.log` | filtered `docker ps -a` / `network ls` / `images` / `volume ls`, and the temp dir check |

Tokens are redacted: the bearer tokens show only their first 6 characters,
and confirmation tokens are never printed.

## Topology (`itlib.py`, session fixture `it_env`)

- The `dctl-it-dockerctl:it` image is built from the Dockerfile. `dctl-it-alpine:1`
  is tagged from `alpine:latest`. `dctl-it-agent:{v1,bad}` are made with
  `docker commit` from `python:3.13-slim`; `bad` contains `/BAD`, which makes
  its healthcheck fail.
- `dctl-it-net` is a user-defined bridge that is both `accept_from` and
  `operable`.
- `dctl-it-daemon` runs the packaged image with `--network host` and binds
  `<dctl-it-net gateway>:19443`. It mounts docker.sock, the state dir at
  `/var/lib/dockerctl`, the ini/cert/key at `/etc/dockerctl` (read-only) and
  the temp dir at the same path (read-only). The certs are made with `openssl`
  inside the image: the CA has `keyUsage`, and the server cert has an IP SAN.
  There are two inline keys: A for every test, and B for the load test. Rate
  buckets are per identity.
- `dctl-it-client` is `python:3.13-slim` on `dctl-it-net`, with `client/` and
  the agent secrets (`token`, `ca.crt`, `base_url`) mounted. API calls run
  inside it via `docker exec -i ... python3 -`, so they come from a member IP.
  `dctl-it-target` is an alpine container that prints `tick N` every second.
- The pinned compose project `dctl-it-proj` (in the temp dir) has the
  services `agent` (= `agent_service`, with a healthcheck) and `web`.
  `[sandbox] workspace_root` is `<tmp>/ws`, which the agent sees as
  `/work-view`.
- Small limits: `concurrent_execs = 2`, `exec_start_per_min = 6`,
  `max_streams = 2`, `follow_timeout_s = 6`.

## Tests

| file | what |
|---|---|
| `test_01_compose_up_down.py` | `up web`: 403 `confirm_required`, then host `dockerctl-confirm approve`, then redeem, then 202. The host sees `dctl-it-web`. `down` goes through the same approval path, and the host sees it gone |
| `test_02_selfupdate_rollback.py` | calls from inside the `agent` service container: self-update to `:bad`, host approval, rollback to `dctl-it-agent:last-good` (image id == v1), healthy. `last-good.jsonl` has `rollback`; the job exits 1 with `rollback` in its stream |
| `test_03_watchdog.py` | `packaging/dockerctl-watchdog.sh` runs in a throwaway container from the packaged image against a stub service with a failing healthcheck (`FAIL_THRESHOLD=1`, `START_PERIOD_S=0`). Case 1: `recreate` to the last-good image. Case 2: `no_last_good_image`, with no action taken |
| `test_04_run_autoremove.py` | `/v1/run` echo: exits 0, the output is in the stream, and the container is gone |
| `test_05_logs_tail.py` | `/v1/logs tail=3` of the ticking container advances |
| `test_06_parallel_load.py` | 10 concurrent exec starts give 2 or fewer accepted and the rest `429 rate_limited`. 4 concurrent follows give 2 or fewer served and the rest `429 too_many_streams` |
| `test_07_reconcile_restart.py` | a live `/v1/run` sleeper plus a host-made orphan `dockerctl-run-deadbeef` (owner label, no job id), then `docker restart` of the daemon. Result: `reconcile_completed` adopted >= 1 and reaped >= 1, and the orphan is gone |
| `test_08_workspace_sandbox.py` | a sandbox with `workspace=/work-view/proj` runs `python3 -m unittest` against the project (exit 0, `Ran 2 tests ... OK`) and is then deleted. Workspace escapes (`..`, `/etc`, a symlink out of the root) get 403 `scope_denied` |

## Safety

- Every name is prefixed `dctl-it-`, apart from the daemon-owned
  `dockerctl-run-*`/`dockerctl-sbx-it08*` containers the tests create.
- The listen port is 19443.
- The fixture refuses to start if any `dctl-it-*` container, network or image
  already exists.
- It also refuses if any foreign `dockerctl.owner=dockerctl` container exists,
  because the test daemon's boot reconcile would see it.
- It never touches other containers or networks.
- Teardown removes every container, network and tag it created, plus any image
  it pulled (including Dockerfile base images the build had to pull). It also
  deletes the temp dir contents. The script's EXIT trap removes the runner,
  the temp dir and images the script pulled.
- BuildKit's build cache for the image build is not pruned, because pruning
  would also hit the user's cache.
