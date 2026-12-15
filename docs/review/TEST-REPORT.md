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
