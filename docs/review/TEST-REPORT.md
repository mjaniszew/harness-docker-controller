# Test report: review-test task

Date: 2026-12-15. Host: macOS (Darwin 27), Docker Engine 29.4.3 (Docker Desktop).
Nothing was installed on the host. Every run used a throwaway `python:3.13-slim`
container (`--rm`) with the repo mounted read-only and copied to `/work`.

## 1. Baseline: existing suite, unmodified

Command:

    docker run --rm -v "$PWD":/src:ro -e PYTHONDONTWRITEBYTECODE=1 python:3.13-slim bash -c \
      'apt-get install -y openssl; pip install pytest; cp -r /src /work && cd /work && pytest -q -p no:cacheprovider -rfEs'

Toolchain: Python 3.13.18, pytest 9.2.0, OpenSSL 3.5.10.

Result: **219 passed, 5 failed, 3 skipped** (46.75 s).

| Failed test | Error |
|---|---|
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_api_clean_file_still_202 | 500 internal_error "job spawn failed" |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_api_absent_file_still_202 | same |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_miniparser_parity_api_controls_202[clean] | same |
| tests/unit/test_p3fix_M8_yaml_failclosed.py::test_M8_miniparser_parity_api_controls_202[absent] | same |
| tests/unit/test_p3fix_blocker1_argv.py::test_blocker1_real_mode_recorded_argv_full_shape | same |

Skipped: 3 × tests/integration/test_p3_user_run_scaffold.py ("T3 user-run-on-host; never faked in CI").

### Root cause of the 5 failures (verified)

These tests run the API with `contract=False`, so they take the real job-spawn path
and `Popen` a real `docker compose ... up -d` (dockerctl/api_compose_confirm.py:371/387).
The test container has no `docker` binary, so the spawn fails.
Rerunning with a stub `docker` (`#!/bin/sh exit 0`) on PATH: **31 passed** for both files.

The impact goes beyond a flaky dependency. On a developer machine that does have
Docker (like this one), these "unit" tests send real `docker compose up -d` commands
to the developer's real Docker daemon. They are recorded as a finding in CODE-REVIEW.md (test hygiene).

## 2. RED tests (tests/review)

There is one file per finding, `tests/review/test_rv_<NN>_<slug>.py`. Each test asserts the
fixed behaviour and is marked `xfail(strict=True, reason="RV-NN: ... -> docs/tasks/<file>")`.
The convention is in `tests/review/README.md`. The tests are hermetic: an autouse guard blocks
any in-process `docker` spawn, runners and supervisors are recording fakes, and the shell
scripts run with `PATH` shims in `tmp_path`. No real Docker daemon is touched.
Toolchain: Python 3.13.18, pytest 9.2.0, OpenSSL 3.5.10.

Commands (all run inside `python:3.13-slim`, with the repo mounted read-only and copied to `/work`):

    docker run --rm -v "$PWD":/src:ro -e PYTHONDONTWRITEBYTECODE=1 python:3.13-slim bash -c \
      'apt-get update -qq >/dev/null; apt-get install -y -qq openssl >/dev/null 2>&1; pip install -q pytest; \
       cp -r /src /work && cd /work && <pytest command>'

    # (1) proof that each test fails for the defect: xfail disabled
    pytest -q -p no:cacheprovider --runxfail tests/review -rf --tb=short
    # (2) normal run
    pytest -q -p no:cacheprovider -rxXfE tests/review
    # (3) full suite, without and then with a stub docker on PATH
    pytest -q -p no:cacheprovider tests
    printf '#!/bin/sh\nexit 0\n' > /usr/local/bin/docker; chmod +x /usr/local/bin/docker
    pytest -q -p no:cacheprovider tests

### Failure reasons with xfail disabled (`--runxfail`)

Every failure is the defect itself. None is an import, fixture, or typo error.

| RV | Test file | Tests | Failure reason (from `--runxfail`) |
|---|---|---|---|
| RV-01 | test_rv_01_agent_self_approve.py | 2 | `agent self-approval accepted: 200 {... 'status': 'approved'}`; `token issued after agent self-approval: 201` |
| RV-02 | test_rv_02_run_never_started.py | 2 | `no start/run -d before wait: [['create', ...], ['wait', 'cid-rv02'], ['rm', '-f', 'cid-rv02']]` |
| RV-03 | test_rv_03_compose_model_validation.py | 8 | `('privileged', 202, {'job_id': ...}) assert (202, None) == (403, 'scope_denied')` (same for docker.sock, `/` volume, cap_add, pid host, bridge, no networks, include) |
| RV-04 | test_rv_04_systemd_unit.py | 2 | `assert 'AF_UNIX' in ['AF_INET', 'AF_INET6']`; `neither HOME nor DOCKER_CONFIG is set in the unit` |
| RV-05 | test_rv_05_install_cert.py | 3 | ext file = `install.sh: + printf %s\n subjectAltName=IP:172.31.0.1 ...` (log line captured, first gateway lost, written in dry-run); `openssl req -newkey rsa:2048 -keyout .../server.key ...` has no `-noenc`/`-nodes` |
| RV-06 | test_rv_06_install_incomplete.py | 4 | `no step copies the code into /opt/dockerctl`; `'/usr/local/bin/dockerctl-watchdog'`, `'dockerctl-confirm'`, `'tokens/ca.crt'` not in dry-run log |
| RV-07 | test_rv_07_confirm_helper.py | 3 | `approve()` -> `no host-side [auth] key configured` (store not approved); `reject` -> argparse exit 2; stderr `'...configured\\n'` (literal backslash-n) |
| RV-08 | test_rv_08_compose_override_missing.py | 2 | `compose -f files missing at spawn: ['.../override-bob-the-agent:v2.yaml']` (and `.../override-registry.local/bob-the-agent:v2.yaml`) |
| RV-09 | test_rv_09_lifecycle_endpoints.py | 4 | `(404, {'error': {'code': 'not_found', 'message': 'no such endpoint'}})` for restart, stop, DELETE, and self/restart |
| RV-10 | test_rv_10_client_coverage.py | 3 | `request() got an unexpected keyword argument 'json_body'`; `'DockerCtlClient' object has no attribute 'exec'`; `<secrets_dir>/ca.crt in []` (no CA context built) |
| RV-11 | test_rv_11_watchdog.py | 2 | `'/var/lib/dockerctl' in []` (ReadWritePaths); `"event":"skip_inflight"` with the last record `inflight:false` |
| RV-12 | test_rv_12_selfupdate_driver.py | 3 | first call `['tag', 'bob-the-agent:v2', 'bob-the-agent:last-good']` (new, not running v1); `starting` gives `rolled_back: True`; compose argv starts with `docker` |
| RV-13 | test_rv_13_reconciler_ndjson.py | 2 | `(0, 0, 0) == (1, 1, 0)` on NDJSON; `ps` argv lacks `-a` |
| RV-14 | test_rv_14_logs_follow.py | 2 | follow output stops at `line-2` (no `line-3`); `GET /v1/logs consumed no rate-limit bucket` |
| RV-15 | test_rv_15_tls_accept_loop.py | 1 | `listener stalled by idle TCP peer: TimeoutError('The handshake operation timed out')` |
| RV-16 | test_rv_16_body_bound.py | 1 | `no 413 (got [202])` (1 GiB Content-Length read and passed to the middleware) |
| RV-17 | test_rv_17_token_store.py | 3 | `second token issued for one approval`; concurrent consume `assert 2 == 1`; `stale intent honoured after reboot` |
| RV-18 | test_rv_18_run_usability.py | 4 | `network_inspect_failed` instead of `run_create_failed`; `'--pids-limit'` not in create argv; `'testnet' == 'labnet'`; logs on `dockerctl-run-abcd1234` -> 403 `scope_denied` |
| RV-19 | test_rv_19_unit_tests_spawn_docker.py | 1 | `unit tests spawned docker 5 times, e.g. ['docker compose --project-directory ... up -d']` (recording shim) |
| RV-20 | test_rv_20_test_hooks_in_prod.py | 2 | empty allowlist deploy -> `(202, None) == (400, 'image_not_allowed')`; `--project-directory .../attacker` from `DOCKERCTL_COMPOSE_STATE` |
| RV-21 | test_rv_21_argv_policy.py | 5 | `DID NOT RAISE ArgvRuleError` for `/bin/sh`, `/usr/bin/bash`, `env sh`, `busybox sh`, `nice bash` |
| RV-23 | test_rv_23_idempotency.py | 3 | `POST without Idempotency-Key sent 3 times`; `request()` has no `idempotency_key`; same key gives two different `job_id`s and two spawns |
| RV-24 | test_rv_24_identity_rotation.py | 1 | `dir:token:ffe0...` != `dir:token:a0fa...` after rotation |
| RV-25 | test_rv_25_reload_knob.py | 1 | `ConfigError: [auth] unknown key: reload_s` |
| RV-28 | test_rv_28_logrotate.py | 1 | `config/logrotate.dockerctl missing` |

Not covered:
- RV-22: partial. It needs a live chunked stream, and the fix shape is undecided.
- RV-26 and RV-27: skipped as instructed. RV-26 is removal-only and RV-27 is environmental.

### Results

| Run | Result |
|---|---|
| `--runxfail tests/review` | 65 failed (all for the defect reason above) |
| normal `tests/review` | **65 xfailed**, 0 xpassed, 0 errors (4.3 s) |
| full suite `tests`, no docker stub | 219 passed, 5 failed, 3 skipped, 65 xfailed. The 5 failures are the baseline RV-19 tests (no `docker` binary), unchanged from section 1 |
| full suite `tests`, stub docker on PATH | **224 passed, 3 skipped, 65 xfailed** (51.3 s) |

## 3. Real end-to-end test on Docker (tests/e2e)

Command: `tests/e2e/run_e2e.sh` (ran twice on 2026-12-15 with identical results). Per-scenario
request/response logs are in `docs/review/e2e/` (bearer token redacted to a 6-char prefix; the
audit log's `identity` is a sha256 of the key, not the key).

Topology:
- The daemon runs from this repo (read-only) in a throwaway `python:3.13-slim` container with
  `--network host` (the Docker Desktop VM namespace), `/var/run/docker.sock`, and docker CLI/compose
  binaries copied out of `docker:cli`.
- It bound only the bridge gateway of `bob-harness-network`: `listeners: ["172.21.0.1"]`.
- A harness container on that network runs the real `client/` CLI and Python client against a
  sibling target container.
- An outsider container sits on a different bridge.
- No `DOCKERCTL_FAKE_NET` hooks were used, and `allow_loopback=false`.

| # | Scenario | Result | Evidence |
|---|---|---|---|
| 01 | health + version | PASS | `health=200 {'status':'ok'}; version=200 {'version':'0.1.0','api':'1'}` |
| 02 | bad / missing / malformed token | PASS | `[401, 401, 401] unauthorized` |
| 03 | real client CLI + Python client (health, jobs) | PASS | `cli rc=[0,0]; lib health.ok=True jobs.ok=True` |
| 04 | exec into a sibling + status + stream | PASS | `uname -a` / `echo hi`: `exited exit=0`, output streamed |
| 05 | logs tail + follow | PASS | `tick 0..3`; follow gave 2 chunks in 3.1 s |
| 06 | `/v1/run` ephemeral container | **BUG CONFIRMED (RV-02)** | host `docker events`: `create`, `destroy`, never `start`; API reported `exited exit_code=0`, no output |
| 07 | compose restart of the harness's own project (self-restart) | PASS | `StartedAt 10:48:06Z -> 10:48:31Z`, same container id |
| 08 | confirm gate: the agent approves its own intent | **BUG CONFIRMED (RV-01)** | `down=403 confirm_required; approve(agent token)=200; token=201` |
| 08b | the self-approved token is consumed | **BUG CONFIRMED (RV-01)** | `compose down -> 202`; the harness container was removed with no host approval |
| 09 | out-of-scope / off-network targets, shell argv | PASS | `scope_denied` (allowlist, membership), `argv_not_allowed` |
| 10 | request from a non-member network | PASS | `403 source_network_denied` before auth, recorded in the audit log |

Cleanup (`docs/review/e2e/99-cleanup.log`) leaves no e2e containers, networks, images, volumes or temp dir.
The user's pre-existing containers and networks were not touched.

## 4. Verification summary (2026-12-15, by the coordinator, throwaway container)

| Run | Result |
|---|---|
| `pytest tests/review` | 65 xfailed |
| `pytest --runxfail tests/review` | 65 failed (each for its defect) |
| `pytest tests` (no docker binary) | 219 passed, 5 failed (RV-19 tests, same as baseline), 3 skipped, 65 xfailed |
| `pytest tests` (stub docker on PATH) | 224 passed, 3 skipped, 65 xfailed |

## 5. Task 01: confirm gate hardening (2026-12-15)

RED (`--runxfail`, before implementing): 9 failed. The xfail markers were then removed and DoD tests added, giving 22 failing tests in the RED commit.
GREEN (throwaway container):

| Run | Result |
|---|---|
| task-01 targeted tests (RV-01/07/17/24 + test_auth, test_gate_store, test_confirm_helper, contract blocker2 + compose_confirm) | 43 passed |
| `pytest tests` (stub docker) | 244 passed, 3 skipped, 56 xfailed |
| `pytest tests` (no docker binary) | 239 passed, 5 failed (RV-19, unchanged), 3 skipped, 56 xfailed |

Real Docker e2e (`tests/e2e/run_e2e.sh`, logs in `docs/review/e2e/`):

| # | Before | After task 01 |
|---|---|---|
| 08 | BUG: the agent self-approved (200) and got a token (201) | PASS: `approve(agent token)=403 approval_not_allowed`; token after the attempt=403 |
| 08b | BUG: compose down with the self-issued token ran (202) | PASS: compose down without host approval gives 403 `confirm_required` |
| 08c | n/a | PASS: `docker exec dctl-e2e-daemon python3 /repo/confirm_helper.py approve <id>`, then token 201, a second token 403, and compose down 202 (harness removed) |

Every other scenario is unchanged (06 is still BUG-CONFIRMED and is task 02's job). Cleanup leaves nothing behind.

## 6. Task 02: `/v1/run` ephemeral container fix (2026-12-15)

RED (`--runxfail`, before implementing): 6 failed. The markers were removed and DoD tests added, giving 25 failing tests in the RED commit.
GREEN (throwaway container):

| Run | Result |
|---|---|
| task-02 targeted tests (RV-02/18, config loader, contract run/client/exec flow) | 58 passed |
| `pytest tests` (stub docker) | 272 passed, 3 skipped, 50 xfailed |
| `pytest tests` (no docker binary) | 267 passed, 5 failed (RV-19, unchanged), 3 skipped, 50 xfailed |

Real Docker e2e (`tests/e2e/run_e2e.sh`):

| # | Before | After task 02 |
|---|---|---|
| 06 (host) | BUG: events `create destroy`, never started | PASS: events `create start die destroy` |
| 06a | 202 `{container_id, job_id}` | PASS: 202 `{job_id, container_id, container: dockerctl-run-94562a84, network: bob-harness-network}` |
| 06b | `exited 0`, no output (fake success) | PASS: `exited`, exit 0, stdout `run-marker-e2e` in the stream |
| 06c | n/a | PASS: an entrypoint that writes stderr and exits 3 gives exit_code 3, with `err-marker` on the stderr stream |
| 06d | n/a | PASS: a live run container gives `/v1/logs` 200 ("alive") and `/v1/exec cat /etc/hostname` exit 0; cancel gives `cancelled`, the output is captured, and the host confirms the container was removed |

Scenarios 01–05 and 07–10 are unchanged and all pass. Cleanup removed every container, network, temp dir and image tag (`dctl-e2e-alpine:1`, `:exit3`, `:sleeper`).

## 7. Task 08: test hygiene and production cleanup (2026-12-15)

RED (`--runxfail`, before implementing): 4 failed.
- RV-19: the shim logged 5 real `docker compose ... up -d` spawns.
- RV-20 ×2: a deploy with an empty allowlist was accepted (202); `DOCKERCTL_COMPOSE_STATE` swapped the project dir.
- RV-25: `[auth] unknown key: reload_s`.

The xfail markers were then removed and DoD tests added, giving 17 failing tests in the RED commit.

GREEN (throwaway container):

| Run | Result |
|---|---|
| `pytest tests`, **no docker binary** | **284 passed, 0 failed**, 3 skipped, 46 xfailed. The baseline had 5 failed (RV-19 fixed) |
| `pytest tests` with a call-logging `docker` shim on PATH | 284 passed; shim log: **0 docker calls** |
| `pytest tests -W error::PytestUnhandledThreadExceptionWarning` | 284 passed (no stray thread crashes) |

Real Docker e2e: all 19 results PASS (01–10, 06a–d, HOST 06/06d/07, 08/08b/08c). The production daemon logs
`test_seams: false`. Cleanup is clean.

## 8. Task 07: compose model validation and argv policy (2026-12-15)

RED (`--runxfail`, before implementing): 13 failed.
- RV-03 ×8: every escalating compose file was accepted (202).
- RV-21 ×5: `/bin/sh`, `/usr/bin/bash`, `env sh`, `busybox sh` and `nice bash` all passed.

The markers were then removed and DoD tests added, giving 43 failing tests in the RED commit.

GREEN (throwaway container):

| Run | Result |
|---|---|
| `pytest tests`, no docker binary | 343 passed, 0 failed, 3 skipped, 33 xfailed |
| same with a call-logging `docker` shim | 343 passed; **0 docker calls** |

Real Docker e2e: all 21 results PASS.

| # | Result |
|---|---|
| 07 | PASS. Self-restart with `docker compose config` validation in the loop; harness binds allowed via `[compose] bind_allow` |
| 09 | PASS. Adds `/bin/sh -c id` and `env sh -c id`, both 400 `argv_not_allowed` |
| 11a (new) | PASS. The host adds `privileged: true` to the pinned compose file; `up` gets 403 `scope_denied` `{service: harness, key: privileged}` |
| 11b (new) | PASS. `up` of a never-approved model digest gets 403 `confirm_required` |
| 08c | PASS. The host-approved `down` still executes, because the token is bound to the unchanged model digest |

## 9. Task 03: container lifecycle and self-update (2026-12-15)

RED (`--runxfail`, before implementing): 9 failed.
- RV-08 ×2: task-07 artefacts in the old test (token without digest, registry repo not allowlisted).
- RV-09 ×4: 404 `not_found`.
- RV-12 ×3: the new image tagged as last-good; `starting` → rollback; `docker` argv prefix.

RV-08 was adapted to the gated flow and DoD tests were added, giving 32 failing tests in the RED commit.

GREEN (throwaway container):

| Run | Result |
|---|---|
| `pytest tests`, no docker binary | 376 passed, 0 failed, 3 skipped, 24 xfailed |
| same with a call-logging `docker` shim | 376 passed; **0 docker calls** |

Real Docker e2e: 39/39 results PASS (scenarios 12–16 are new).

| # | Evidence |
|---|---|
| 12a | sandbox `dockerctl-sbx-e2e` created (201), listed `owned: true`, stop job `exited 0`; the host sees it stopped |
| 12b | DELETE of the sandbox → 200 removed (gone on the host); DELETE of `dctl-e2e-target` → 403 `confirm_required` (still running) |
| 13 | target restart job `exited 0`; the host sees `StartedAt` change |
| 14 | `POST /v1/self/restart` → 202 `{container: dctl-e2e-harness, restarting: true}`; the host sees the harness `StartedAt` change; `/health` 200 from the restarted harness |
| 15 | self-update to `dctl-e2e-harness:v2` with host approval: job `exited 0`, the stream has `update-done`; the harness runs the v2 image id and is healthy |
| 16 | rollback drill with `:bad` (failing healthcheck): job `exited 1`, the stream shows `starting → unhealthy → rollback → healthy`; the harness runs `dctl-e2e-harness:last-good` (= the v2 id); `last-good.jsonl` has the `rollback` event |

`last-good.jsonl` after the run: inflight → update-started(v1) → update-done → inflight false → inflight → update-started(v2) → rollback(last-good) → inflight false.

Cleanup is clean: all 7 created tags are removed and no sandboxes are left.

## 10. Task 06: runtime robustness (2026-12-15)

RED (`--runxfail`, before implementing): 6 failed.
- RV-13 ×2: `(0,0,0)`; no `-a`.
- RV-14 ×2: follow stalled at `line-2`; no rate charge.
- RV-15 ×1: handshake stall.
- RV-16 ×1: no 413; the 1 GiB body was read.

The markers were then removed and DoD tests added (including the new RV-22 file). Switching the `ps` fixtures to real NDJSON exposed the masked reconcile tests. RED commit: 24 failing.

GREEN (throwaway container): 391 passed, then **394 passed** after the e2e-found fix. 0 docker calls under the logging shim; no unhandled thread exceptions.

**Bug found by the real Docker e2e (and fixed with TDD):** early rejects (a non-member's 403, a 413) were answered without reading the body. Closing the socket with unread bytes made the kernel send a TCP RST, so the client lost the response (scenarios 10 and 18b regressed).
- RED test: a live TLS server; 60 B, 100 KiB and 1 MiB+1 bodies → `ConnectionResetError`.
- Fix: lingering close. Half-close, then drain ≤1 s / ≤8 MiB before `close()`.

Real Docker e2e: **47/47 PASS**.

| # | Evidence |
|---|---|
| 05 | `tail=2` follow over the 1 s ticker: `TE=chunked`, 8 distinct ticks `[2..9]`, dups=0, first chunk at +0.1 s, timeout marker at ~6 s; `since=3` → 3 lines |
| 10 | outsider health/version/exec → 403 `source_network_denied` (exec POST with a body now delivered, not reset) |
| 17 | with 4 idle raw TCP sockets from the outsider held open, harness `/health` 200 in 0.010 s |
| 18 | `Content-Length` 2 MiB → 413 `body_too_large`; `abc` → 400; a 1 MiB+1 body actually sent → 413 delivered; daemon healthy |
| 18b | outsider 100 KiB POST → 403 `source_network_denied` (delivered) |
| 19 | `/v1/run` sleeper, then `docker restart dctl-e2e-daemon` → `reconcile_completed {adopted: 1, reaped: 0, skipped: 0}`; the run container is still present (adopted), then removed by the host |

## 11. Task 05: packaging, installer, watchdog, log rotation (2026-12-15)

RED (`--runxfail`, before implementing): 12 failed.
- RV-04 ×2: no `AF_UNIX`, no writable HOME.
- RV-05 ×3: SAN lost a gateway, polluted ext file, encrypted key.
- RV-06 ×4: code, watchdog, helper and `ca.crt` not deployed.
- RV-11 ×2: read-only state dir; sticky in-flight flag.
- RV-28 ×1: no logrotate.

Adding the fake-root install, idempotency, dry-run and watchdog tests gave 17 failing tests in the RED commit.

GREEN (throwaway container): **414 passed, 0 failed**, 3 skipped, 6 xfailed (tasks 04/09 only); 0 docker calls under the logging shim.

**Real proof on systemd** (`tests/e2e/install_systemd.sh`, transcript `docs/review/e2e/20-install-systemd.log`):
- **Topology:** a throwaway privileged `debian:trixie` container booting systemd 257 with `--network host` and the engine socket mounted. Kernel- and VM-wide units are masked. Nothing is installed on the Mac.
- **Result:** 15/15 PASS.
  - dry-run writes nothing
  - install rc 0
  - `dockerctl` active (NRestarts 0)
  - `daemon_started` listener on the gateway `172.21.0.1:8443` only
  - ini has no secrets
  - member `/health` 200 with CA-verified TLS
  - `/v1/version` 200 with the installed token
  - outsider 403 `source_network_denied`
  - watchdog tick writes its state; timer active
  - `dockerctl-confirm list` exits 0
  - `logrotate -d` clean
  - re-run idempotent (CA, key, token and ini checksums unchanged)
  - `/health` 200 after the re-run
  - **state ownership after a restart matches the installer**: `ca/` `root:root 0700`, `ca.key` `root:root 0600`, state root and `tokens/` `root:dockerctl 0750`

**Bug found by this proof (fixed with TDD):** `StateDirectory=dockerctl` in the unit made systemd chown `/var/lib/dockerctl`, including `ca/ca.key`, to the daemon user and set it to 0755 on every start. The network-facing daemon could then read the CA key and mint trusted certs.
- RED: two static and fake-root tests.
- Fix: no `StateDirectory`. The installer re-asserts the layout, and the daemon user owns only `audit/`, `confirm/`, `compose/`, `.docker/` and a pre-created `last-good.jsonl`.

Observation (documented, unchanged): a container that joins an accept_from network can be denied for up to `cache_refresh_s` (15 s), because the on-miss membership refresh is rate-limited. This is the existing RUNBOOK §C behaviour.

## 12. Task 04: client, CLI, Hermes and pydantic-ai integration (2026-12-15)

RED (`--runxfail`, before implementing): 6 failed.
- RV-10 ×3: no `json_body`; no `exec`; no default `ca.crt`.
- RV-23 ×3: an unkeyed POST was sent 3×; no `idempotency_key`; two job_ids for one key.

With the route-coverage, CA, idempotency and pydantic-ai adapter tests added, the RED commit had 36 failing.

**pydantic-ai verified, not assumed** (throwaway container, `pydantic-ai-slim` 2.81.0; `pydantic-ai-harness` 0.81.0 on PyPI):
- `ApprovalRequired(metadata)` → `DeferredToolRequests` with `metadata[tool_call_id]`.
- Resume with `DeferredToolResults(approvals, metadata)` → the tool runs once with `tool_call_approved=True` and `tool_call_metadata` set.
- `AbstractCapability` has `get_toolset`/`get_instructions`.

GREEN (throwaway container):

| Run | Result |
|---|---|
| `pytest tests` with pydantic-ai installed in the container | 488 passed, 0 failed, 3 skipped, **0 xfailed** (every review finding through task 04 is closed) |
| `pytest tests` without pydantic-ai | 484 passed (adapter module skipped) |
| logging `docker` shim | 0 docker calls |

Real Docker e2e: **56/56 PASS**.

| # | Evidence |
|---|---|
| 03 | 21 Python client methods + 21 CLI subcommands exercised from the harness (expected refusals included) |
| 03 idempotency | same key → same `job_id`, `Idempotent-Replay: true`, one job; different argv → 409 `idempotency_conflict`; no CA → `no_ca` with 0 requests |
| 03b | pydantic-ai inside the harness: `remove_container(dctl-e2e-victim)` → `DeferredToolRequests` (intent + approve command); host `dockerctl-confirm approve`; resume → victim destroyed **exactly once**; the agent removed its own sandbox without approval |

## 13. Task 09: container deployment, real integration tests, bob-the-agent integration (2026-12-15)

**RED:**
- `E2E_DAEMON=image bash tests/e2e/run_e2e.sh` failed before the image and Dockerfile existed.
- Unit RED commit `de58cc1`:
  - bind failure exits with a traceback instead of code 6
  - no `[sandbox]` / workspace mounts
  - the client requires `base_url`
  - no `approval_mode="return"`
- The CLI REMAINDER bug (options before `--` were swallowed) was found while validating the skill recipe.
- RED commit `896cde4`: global options after the subcommand were rejected. Found in the live bob run.

**GREEN** (throwaway `python:3.13-slim`):

| Run | Result |
|---|---|
| `pytest tests` | 504 passed, 12 skipped (11 integration tests skipped by default) |
| `pytest tests` with `pydantic-ai-slim==2.81.0` | 509 passed, 11 skipped |
| adapter on bob's pin | pydantic-ai 2.73.0 verified |
| `docker` calls in the default suite | 0 |

**Packaged image e2e** (`E2E_DAEMON=image`): **56/56 PASS**. Listener `["172.21.0.1"]`, `test_seams false`.

**Integration suite** (`tests/integration/run_integration.sh`; real Docker against the packaged image; daemon bound only to the `dctl-it-net` gateway): **11/11 PASS**. Evidence in `docs/review/integration/10-integration-run.log`.

| Test | Evidence |
|---|---|
| 01 compose up/down | 403 `confirm_required` → host approve → redeem 201 → 202, job exit 0; service running; down removes it |
| 02 self-update rollback | `:bad` → `update-started` then `rollback`; the container runs `:last-good` (same image id as v1), healthy; the job exits 1 |
| 03 watchdog ×2 | recreate to the last-good tag; missing image → `no_last_good_image`, container untouched, incident `action:"none"` |
| 04 `/v1/run` | marker in stdout, exit 0, container gone afterwards |
| 05 logs tail | `tail=3` returns the latest 3 lines, which move forward over time |
| 06 load ×2 | 10 concurrent exec starts → `[202, 202, 429×8]` (`rate_limited`); streams above `max_streams=2` → 429 `too_many_streams` |
| 07 reconcile | after `docker restart`: `reconcile_completed {"adopted": 1, "reaped": 1}`; run kept, orphan reaped |
| 08 workspace ×2 | sandbox mounted at `/workspace` runs the project tests (exit 0); 4 escape forms → 403 `scope_denied` |

- Cleanup proof (`99-cleanup.log`): no `dctl-it-*`/`dockerctl-run-*`/`dockerctl-sbx-*` containers, networks, images or volumes left.
- Default-skip proof (`20-default-skip-proof.log`): `11 skipped`.

**Persistent bob-the-agent integration:**
- The daemon runs as the packaged container `dockerctl` (host network) on `172.20.0.1:8443` (the `bob-the-agent-network` gateway).
- The bob repo has local commits on `custom-harness-poc` (not pushed): `9afc273` RED, `d031a4b` GREEN.
- Bob test results:

  | Suite | Result |
  |---|---|
  | bob-harness pytest | 1236 passed; 3 failures that are pre-existing and identical on the baseline (stale doc anchors, a timing test) |
  | jest | 219 passed |

| Proof | Result |
|---|---|
| 30-bob-live.log (inside bob as `hermes`, empty env) | `health` 200; `containers`; `sandbox-create --workspace` 201; `pip install` exit 0; **pytest `3 passed`**; logs; `sh` refused (`argv_not_allowed`); `container-delete` 200; `run --workspace` → `add 42`, exit 0, auto-removed; `..` escape → 403 `scope_denied`; executor `DockerCtl` (approval_mode `return`) health 200 |
| self-restart | `StartedAt` 21:44:17 → 21:58:10, healthy, client works again |
| skill fan-out | `/app/skills`, both Hermes profiles, bob-harness skills, opencode (`opencode debug skill` lists `dockerctl`) |
| 31-opencode-scenario.log | **the target scenario**: `opencode run` inside bob implements `slugify`, then uses the dockerctl skill to create a `python:3.13-slim` sandbox with the project mounted, installs pytest, runs **`3 passed`**, and deletes the sandbox; the host audit records each call from `172.20.0.5` |
