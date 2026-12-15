# Changes made by the review-test task (2026-12-15)

Scope agreed with the user: review, RED tests and real e2e only. **No production code was changed**
(dockerctl/, client/, hermes/, packaging/, install.sh, confirm_helper.py and config/ are untouched).
Existing tests and conftest files are also untouched.

## Added

| Path | What |
|---|---|
| docs/review/ARCHITECTURE-REVIEW.md | Components, data flow, trust boundaries, deployment model (incl. macOS/Docker Desktop) |
| docs/review/CODE-REVIEW.md | Findings RV-01..RV-28 with severity, evidence, recommendation, testability |
| docs/review/REQUIREMENTS-GAP.md | Requirements R1-R4 vs implementation; target API; pydantic-ai harness integration sketch |
| docs/review/TEST-REPORT.md | Baseline run, RED tests, real e2e results, final verification |
| docs/review/e2e/*.log | Logged API requests/responses from the real Docker e2e run (force-added: `*.log` is git-ignored) |
| tests/e2e/ | `run_e2e.sh` + `scenarios.py` + README: real Docker e2e harness with full cleanup |
| tests/review/ | 65 strict-xfail RED tests (one file per RV), docker-spawn guard conftest, helpers, README |
| docs/tasks/01..09-*.md, docs/tasks/README.md | Follow-up tasks in the review-test.md structure, with index + execution order |
| docs/OVERVIEW.md | One pointer line to docs/review/ |

## Deviations / notes

- **docs/tasks/ is not committed.** Your uncommitted `.gitignore` change ignores `docs/tasks`, and that was
  respected. The task files exist on disk only.
- **Tests ran in throwaway `python:3.13-slim` containers**, because pytest is not installed on the host and the
  task forbids installs. Openssl and pytest were installed inside the containers and discarded with them.
- **The e2e daemon runs as a host-networked container, not the systemd unit.** The systemd unit can't run on
  macOS (RV-27), and as written it couldn't reach the docker socket anyway (RV-04).
- **RV-22 (fully buffered streams) has no RED test.** The fix design is open (see task 06).
- **Some RED tests encode the proposed API** (RV-09/10/18/23 route and method names from REQUIREMENTS-GAP.md).
  Adjust them if the implementation chooses different names.
- **No UI exists**, so the proof of work is the API response logs, not screenshots.

## How to re-run

    # unit + contract + RED (throwaway container)
    docker run --rm -v "$PWD":/src:ro python:3.13-slim bash -c \
      'apt-get update -qq; apt-get install -y -qq openssl; pip install -q pytest; cp -r /src /work; cd /work; pytest -q tests'
    # show the defects
    ... pytest -q --runxfail tests/review
    # real e2e against Docker (cleans up after itself)
    tests/e2e/run_e2e.sh

## Task 01: confirm gate hardening (RV-01, RV-07, RV-17, RV-24), 2026-12-15

Production code changed:
- `dockerctl/api_compose_confirm.py`
  - `POST /v1/confirm {"approve"}` now returns 403 `approval_not_allowed`, and the intent is left untouched.
  - Intents, tokens and consume are bound to the calling identity.
  - The store keeps its own wall clock.
- `dockerctl/gate.py` (`IntentStore`)
  - RLock plus `fcntl.flock(<dir>/.store.lock)` across read-check-append, so the daemon and the helper are safe as separate processes.
  - Wall-clock times; legacy monotonic rows count as expired.
  - One token per approval; atomic consume.
  - New `reject()` and `list_intents()`.
  - Intents store `owner` and `payload` (for operator review).
- `dockerctl/auth.py`: every token-dir key (`token`, `token.grace`) authenticates as `dir:tokens`, so identity survives rotation.
- `confirm_helper.py`: rewritten.
  - Direct IntentStore write with no network code.
  - `list` / `approve` / `reject`, plus `--state-dir`.
  - Exit codes 0/2/3; the helper lock moved to `<state>/confirm/.helper.lock`.

Tests:
- RV-01/07/17/24 xfail markers removed, plus 14 new DoD tests.
- Intentionally changed:
  - `tests/unit/test_auth.py`: `dir:tokens` identity.
  - `tests/contract/test_p3fix_blocker2_approve.py`: inverted to assert HTTP approval is refused.
  - `tests/contract/contract_helpers.py`: store clock.
  - `tests/review/test_rv_07` fixture: no longer patches the removed `urllib`.

E2E: scenarios 08/08b flipped, and 08c added (host-side approval via `docker exec`).

Docs: RUNBOOK section B (identity note), new RUNBOOK section M (approval flow + error vocabulary), OVERVIEW confirm bullet.

Deferred, by decision:
- `[auth] admin_keys` tier: there is no admin API surface to protect.
- Per-key source-container binding: moves to task 09.

## Task 02: `/v1/run` ephemeral container fix (RV-02, RV-18), 2026-12-15

Production code changed:
- `dockerctl/executor.py`
  - New reusable seam methods: `create_container` (hardened argv), `start_container` (`RunStartFailed` + rm on failure), `capture_logs`, `inspect_labels`, `run_container_name`.
  - `run_ephemeral` = create → start [→ finish].
  - `finish_ephemeral` adds the `State.StartedAt` check and calls `on_output` before every `rm -f`.
  - `real_docker_runner` decodes with `errors="replace"`.
- `dockerctl/api.py`
  - `_RunHandle`: run output goes into the job ring buffers.
  - `/v1/run` accepts `network` (must be operable), `env` and `workdir`.
  - Response `{job_id, container_id, container, network}`.
  - Error codes `run_create_failed`, `run_start_failed` (job `failed`), `run_unavailable`, and job `error_code` `run_failed`.
  - Memory admission for run buffers.
  - Cancel captures logs before `rm`.
  - Owned `dockerctl-run-<8hex>` containers (owner label + operable membership) can be addressed by logs and exec.
- `dockerctl/jobs.py`: new terminal state `failed`.
- `dockerctl/config.py`: optional `[run]` section (`memory`, `cpus`, `pids_limit`, `read_only`). Every run also gets `--cap-drop ALL` and `--security-opt no-new-privileges`.
- `dockerctl/dockerctl.py`: the contract fake runner answers `start` and the StartedAt probe.
- `config/dockerctl.example.ini`: `[run]` example.

Tests:
- RV-02/18 xfail markers removed, plus 19 new DoD tests and 4 config-loader tests.
- Intentionally changed:
  - contract row 41: a smuggled network is now rejected with 403, not ignored.
  - the `/v1/run` 202 key set (`test_run_logs_jobs`, `test_client_lib`).
  - `test_epi_overwrite`: a wait failure after start is `run_failed`.

E2E: 06b becomes a real verdict; new 06c (exit 3 + stderr) and 06d (live logs/exec, cancel, removal). The extra image tags are made with `docker commit` (no build cache).

Docs: RUNBOOK section N, OVERVIEW run bullet.

Decisions:
- `create` + `start` rather than `run -d`, so task 03 can reuse it.
- Output is captured after exit (live streaming is task 06).
- The label stays `dockerctl.job_id`, because the reconciler keys on it.
- No `[run] max_ttl_s`: `[limits] run_ttl_cap_s` already is the cap.

## Task 08: test hygiene and production-code cleanup (RV-19, RV-20, RV-25, RV-26), 2026-12-15

Tests:
- `tests/conftest.py`: autouse guard. Any real `docker` spawn fails unless the test is marked `integration`/`e2e`; the markers are registered.
- `tests/fakes.py`: `RecordingSupervisorFactory`; `FakeNetRunner` + the create-record probe (moved); `ShimSupervisorFactory` (records the real exec/compose argv, runs the Python shim).
- `tests/contract/contract_daemon.py`: the test-only launcher that injects the fakes into `Daemon(...)`.
- Contract fixtures use the launcher and an explicit state-path setter (no parent `os.environ` mutation).
- The M8, blocker1, M7 and M10 unit tests inject the recording supervisor (RV-19).

Production code changed:
- `dockerctl/dockerctl.py`
  - `FakeNetRunner`, the sup probe and the contract cfg tweaks are removed.
  - `Daemon(cfg, *, runner, supervisor_factory, listen_hosts, peer_override_header, sync_run_epilogue)`: test seams that default to production behaviour.
  - `main()` refuses to boot (exit 2) when `DOCKERCTL_FAKE_*`/`COMPOSE_*`/`CONTRACT_*` env vars are set.
  - The peer override is honoured only through an injected header name.
  - Auth reload uses `[auth] reload_s`.
- `dockerctl/api.py`
  - The exec contract shim branch is removed.
  - The target is validated once.
  - Logs without an executor return `executor_unavailable`.
- `dockerctl/api_compose_confirm.py`
  - No `DOCKERCTL_COMPOSE_STATE`/`CALLS` and no hardcoded `bob-the-agent` allow.
  - Compose is recorded via `executor.record_job`, with memory admission.
- `dockerctl/executor.py`: `record_job`; removed `add_allow`, `exec_argv`, `ps_by_label`, `inspect` and the `contract` param/property.
- `dockerctl/config.py`
  - `[auth] reload_s`; `[limits] docker_runner_slice_s` and `watch_interval_s`.
  - operable ⊄ accept_from is now a `ConfigError`.
- `dockerctl/errors.py`: new `ERROR_CODES` (single vocabulary; RUNBOOK section O checked by a test).
- Removed `dockerctl/helper.py` and the `selfupdate` `WATCHDOG` model.

Intentionally changed tests:
- `test_config_loader` (operable error)
- `test_gate_store` (import)
- `test_selfupdate_driver` / contract `test_watchdog` (model tests removed)
- `test_api_memory_bounds` (shim through `tests.fakes`)
- `test_epi_overwrite` (executor kwarg)
- M7/M10 (image allow from cfg)
- blocker1 (recorded supervisor argv instead of the env probe)
- `test_rv_15` harness attributes

Docs: RUNBOOK section O (error vocabulary, new keys, boot guard), OVERVIEW repo layout and test tiers, example ini keys.

Decision: instead of the task's `--contract` flag plus loopback, production has **no** contract mode at all. Contract mode exists only in the test launcher.

## Task 07: compose model validation and argv policy (RV-03, RV-21), 2026-12-15

Production code changed:
- `dockerctl/executor.py`: `compose_config()` runs `compose … config --format json` through the recorded seam (30 s). Errors never carry stderr.
- `dockerctl/miniyaml.py` (new): a stdlib YAML-subset parser that fails closed, used for the local/test model path and the contract fake.
- `dockerctl/compose_scope.py`
  - `ComposeScopeError(fields)`.
  - `normalize_local_model`, `validate_compose_model` (reusable for task 03), `model_digest`, `model_summary`, `path_is_forbidden`.
  - The classifier gains `digest_approved`.
- `dockerctl/api_compose_confirm.py`
  - Pipeline: input checks → image ref → resolved-model validation → gate → execute.
  - Refused models create no intent.
  - `up`/`build` are gated by the digest stored in `<state_dir>/compose/approved.json` (written after a successful gated up/build).
  - The payload carries `model_digest` and a service/image summary.
  - The local reader uses `miniyaml` and keeps the full document.
- `dockerctl/config.py`
  - argv policy: basename + wrapper deny, default deny, metachar ban on argv[0] only.
  - `[compose] bind_allow`, with forbidden-path rejection.

Tests:
- RV-03 rewritten: 17 escalation cases with `fields.key`, plus pass cases, the digest gate, token↔digest binding, the resolved path, the stderr withhold, and miniyaml.
- RV-21 extended: wrappers, default deny, argv[0]-only metachars, `bind_allow`.
- Intentionally changed:
  - `test_argv_rules` row 4
  - explicit argv rules in unit tests (default deny)
  - M8 controls use `restart` with a compliant fixture
  - blocker1 pre-approves the digest
  - M7/M10 and the contract confirm tests take the intent from the gated compose call
  - the contract build test approves first
  - the RV-25 executor serves `compose config`
  - `tests/fakes.FakeNetRunner` emulates `compose config`

E2E: `bind_allow = <TMP>` and `[images] allow += python` in the e2e config; scenario 09 extended; new 11a/11b.

Docs: RUNBOOK §I rewritten (rules table, `bind_allow`, the digest gate, the argv policy), OVERVIEW compose bullet, example ini (`bind_allow`, argv notes).

Operator-facing changes:
- argv is default-deny, so `[argv_rules]` is required.
- The first `up` after install needs one host approval.
- Compose networks must be declared `external`.
- Binds must be in `bind_allow`.

## Task 03: container lifecycle and self-update (RV-08, RV-09, RV-12), 2026-12-15

Production code changed:
- `dockerctl/api_containers.py` (new mixin): `GET`/`POST /v1/containers`, `GET`/`DELETE /v1/containers/{name}`, `POST …/start|stop|restart|recreate`, `POST /v1/self/restart`, `POST /v1/self/update` (RUNBOOK section P).
- `dockerctl/api_compose_confirm.py`: `_compose_flow` is reusable (used by recreate); new `service` field; the deploy override (RV-08) is written 0640 with a sanitized name before validation and is part of the validated model; `expect_project` check.
- `dockerctl/selfupdate.py`: driver rewritten (RV-12).
  - The running image becomes `<repo>:last-good`.
  - Pull happens only when the image is missing.
  - `--no-deps --force-recreate <agent_service>` through an override.
  - Health is polled, with fail-closed rollback.
  - The in-flight marker is set and cleared; events go to `last-good.jsonl`.
  - Argv has no `docker` prefix.
  - New `write_override`/`sanitize_image_filename`.
- `dockerctl/executor.py`: `inspect_json`, `ps_on_network`, `recheck_target`.
- `dockerctl/compose_scope.py`: `compose_cli_argv(service=)`.
- `dockerctl/config.py`: `[compose] agent_service`, `health_timeout_s`.
- `dockerctl/errors.py`: `self_target_required`, `not_compose_service`, `container_op_failed`.
- `dockerctl/statefile.py`: an optional `event` on records.
- `dockerctl/api.py`: wiring; the owned pattern now includes `dockerctl-sbx-*`; `_RunHandle.append`.

Tests:
- RV-08/09/12 markers removed, plus DoD tests.
- Intentionally changed:
  - `test_selfupdate_driver`, M5 and M6 rewritten for the fixed protocol (same intents)
  - M7/M10 and the contract compose fixture now have a real `bob-the-agent` service (the deploy override pins it)

E2E: the harness runs local tags `dctl-e2e-harness:v1|v2|bad` (made with `docker commit`) with a compose healthcheck; new scenarios 12–16.

Docs: RUNBOOK §D rewritten, §J resolved, new §P, §O codes; OVERVIEW; example ini.

Decisions:
- Sandbox `ttl_s`/auto-remove are deferred (the agent owns the lifetime).
- Self-update is always confirm-gated.
- The agent service must define a healthcheck (`none` → rollback).

Housekeeping: the `docker:cli` image I pulled for the task-07 compose-shape probe was removed.

## Task 06: runtime robustness (RV-13, RV-14, RV-15, RV-16, RV-22), 2026-12-15

Production code changed:
- `dockerctl/jobs.py`: reconcile uses `ps -a --no-trunc` with NDJSON parsing; sandboxes are skipped.
- `dockerctl/api.py`
  - `/v1/logs` is metered; new `since`.
  - Follow polls ≤ every 0.5 s with `--timestamps` and sliding-window de-duplication.
  - Exec stream and logs follow are generators behind `[limits] max_streams` (`_GuardedStream` releases the slot on exhaustion, close or GC).
- `dockerctl/middleware.py`: `Response.stream`, with a lazy `raw`; `Middleware.source_allowed()`.
- `dockerctl/dockerctl.py`
  - Pre-body checks: `Content-Length` 400/413 and the source gate before any read.
  - Chunked writer.
  - `_Server`: TLS handshake in the worker thread with `handshake_timeout_s`, a bounded `max_connections` semaphore, and **lingering close**.
- `dockerctl/config.py`: `[server] handshake_timeout_s`, `max_body_bytes`, `max_connections`; `[limits] max_streams`.
- `dockerctl/errors.py`: `body_too_large` (413), `too_many_streams` (429).

Tests:
- RV-13..16 markers removed.
- New `tests/review/test_rv_22_streaming.py`, plus the lingering-close test.
- Intentionally changed:
  - the reconcile/adoption/jobs fixtures and `tests/fakes` emit real NDJSON
  - the RV-14 follow window is 1.6 s
  - the contract ini `max_body_bytes` is 16 MiB (deliberately oversized argv rows)

E2E: 05 strengthened; new 17 (idle-socket stall), 18/18b (body bounds), 19 (reconcile across a daemon restart).

Docs: RUNBOOK §Q, §O codes, example ini, OVERVIEW pointer.

Known limitation (documented in §Q): an adopted `/v1/run` container loses its capture/TTL epilogue after a daemon restart; it stays until removed on the host.

## Task 05: packaging, installer, watchdog, log rotation (RV-04, RV-05, RV-06, RV-11, RV-28), 2026-12-15

Changed:
- `packaging/dockerctl.service.template`: `AF_UNIX`, `HOME`/`DOCKER_CONFIG` under the state dir, **no `StateDirectory`** (it re-owned the CA key).
- `install.sh` rewritten:
  - Bash strict, idempotent, and dry-run writes nothing.
  - `PREFIX` fake root and `DOCKERCTL_*` deployment knobs; `--force-config`, `--no-enable`.
  - Every gateway SAN; `-noenc` (falling back to `-nodes`); SKI/AKI for strict verify.
  - Reusable functions for task 09 (`DOCKERCTL_INSTALL_LIB=1`).
  - Deploys the code, units, watchdog, confirm wrapper, `watchdog.env`, logrotate and `tokens/ca.crt`; renders the ini once.
  - Root-only CA, plus pre-created daemon-writable paths.
- `packaging/dockerctl-watchdog.sh`:
  - Only the last in-flight record counts.
  - Configurable service and container; recreates with `--no-deps --force-recreate <service>`.
  - No `:latest` fallback (incident instead).
  - Portable time parsing.
- `packaging/dockerctl-watchdog.service.template`: `ReadWritePaths` + `EnvironmentFile`.
- `config/logrotate.dockerctl` (new).

Tests:
- RV-04/05/06/11/28 markers removed.
- New `tests/review/test_rv_06_install_fakeroot.py`, watchdog recreate/no-image tests, ownership tests.

E2E: new `tests/e2e/install_systemd.sh` (real systemd proof, 15 checks).

Docs: RUNBOOK §A (install), §E (watchdog), §G (uninstall inventory), §H (rotation); the OVERVIEW logrotate gap is removed.

## Task 04: client, CLI, Hermes, pydantic-ai (RV-10, RV-23), 2026-12-15

Changed:
- `client/dockerctl_client.py`
  - `request(json_body, headers, idempotency_key)`; 21 route helpers.
  - CA fail-closed default chain.
  - Mutating requests are retried only with a key.
- `client/dockerctl`: a spec-driven subcommand per route.
- `hermes/dockerctl_tool.py`: a function per route.
- New `dockerctl/routes.py` (route table).
- `dockerctl/api.py`: `Idempotency-Key` replay cache (2xx only; 409 `idempotency_conflict`).
- `dockerctl/client.py` deleted (second client).
- New `client/pydantic_ai_dockerctl.py`: a `DockerCtl` capability with 15 tools; the confirm gate maps to `ApprovalRequired`; `tool_call_id` is the idempotency key.
- New `skills/dockerctl/SKILL.md`.

Tests:
- RV-10/23 markers removed, plus route coverage, CA, helper and daemon idempotency tests.
- New `tests/review/test_rv_10_pydantic_adapter.py`.
- Intentionally changed:
  - `test_client_lib` moved to the standalone client
  - `test_gate_store` reads at a fixed time (it depended on host uptime)

E2E:
- 03 covers every client/CLI method plus idempotency.
- New 03b runs a pydantic-ai agent with host approval, using a new `dctl-e2e-victim` container.
- `run_e2e.sh` no longer deletes the systemd proof log.

Docs: RUNBOOK §K, OVERVIEW, `examples/client_examples.sh`, new `examples/pydantic_ai_agent.py`.

## Task 09: container deployment, integration tests, harness integration (RV-27, RV-28), 2026-12-15

- **Boot:**
  - an `OSError` binding a gateway listener → `boot_bind_failed` on stderr and **exit 6** (`dockerctl/dockerctl.py`)
- **Workspace mounts:**
  - `[sandbox] workspace_root`/`workspace_container_root` (`config.py`)
  - `POST /v1/containers` and `/v1/run` accept `workspace` and `workspace_readonly`
  - the path is realpath-confined to the root and checked against forbidden paths
  - mounted at `/workspace`, which is also the default workdir (`api.py`, `api_containers.py`, `executor.py` `--mount`)
- **Client:**
  - `base_url` is optional: falls back to `<secrets_dir>/base_url` or `/run/secrets/dockerctl/base_url` (env-free)
  - `run`/`sandbox_create` accept `workspace`
- **CLI:**
  - argv is `nargs="*"`, so options before `--` parse
  - global options are accepted after the subcommand (default `SUPPRESS`; a subcommand's own flag wins)
  - `--base-url` is optional
- **Adapter:**
  - `DockerCtl(approval_mode="return")`: gated tools return `needs_host_approval` plus `approve_command`
  - redeem/replay via `intent_id`
  - workspace params added
- **Packaging** (`packaging/container/`):
  - `Dockerfile` (digest-pinned `python:3.13-slim` + `docker:cli`, `dockerctl-confirm`, HEALTHCHECK)
  - `compose.yaml` (host network, docker.sock, state/etc mounts)
  - `init.sh` (reuses the `install.sh` functions; renders the ini; publishes token/ca.crt/base_url)
  - `deploy.sh` (init/up/down/status/logs/approve/reject/list)
  - `healthcheck.py`
- **E2E:** `E2E_DAEMON=image` runs the whole suite against the packaged image.
- **Integration:**
  - `tests/integration/` is a real suite (11 tests, 8 modules, `itlib.py`), skipped unless `DOCKERCTL_INTEGRATION=1`
  - `run_integration.sh` uses a throwaway runner and writes transcripts plus a cleanup proof
  - placeholders removed
- **Skill:** `skills/dockerctl/SKILL.md` rewritten for harness agents (env-free CLI, isolated-test recipe, rules, approvals, self-restart).
- **bob-the-agent** (separate repo, branch `custom-harness-poc`, local commits only):
  - compose mounts for secrets/client/skill (Hermes, bob-harness, opencode)
  - the `harness.dockerctl` executor capability (off by default, enabled in compose, fail-soft)
  - contract test updated to 11 `BOB_HARNESS_` keys
- **Docs:**
  - RUNBOOK §K (base_url, CLI options, return mode), §O (exit codes), §P (workspace mounts)
  - new §R (container deployment) and §S (harness integration)
  - OVERVIEW
  - TEST-REPORT §13
