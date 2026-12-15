# Code Review: dockerctl

Review date: 2026-12-15. Baseline: `main` @ 143d70a. Line numbers refer to that commit.
Each finding is checked against the code. RV-02 is also checked empirically: on Docker
Engine 29.4.3, `docker wait` on a created but never-started container returns `0` within
about 20 ms.

## Summary

| ID | Severity | Area | Title | RED-testable |
|---|---|---|---|---|
| RV-01 | Critical | confirm gate | Agent can self-approve confirm-gated operations | yes |
| RV-02 | Critical | /v1/run | Run container is created but never started; job reports exit 0 | yes |
| RV-03 | High | compose | Compose validation only checks network names; ungated `up`/`build` can escalate to host | yes |
| RV-04 | High | packaging | systemd unit forbids AF_UNIX, so the daemon cannot reach the Docker socket | yes |
| RV-05 | High | install.sh | Certificate provisioning is broken (SAN overwrite, corrupted ext file, encrypted key prompt) | yes |
| RV-06 | High | install.sh | Installer is incomplete (no code copy, no watchdog/helper, no `ca.crt` for agents) | yes |
| RV-07 | High | confirm helper | Host approve CLI cannot reach or authenticate to the daemon | yes |
| RV-08 | High | compose | `up` with an image references an override file that is never written | yes |
| RV-09 | High | API scope | No container lifecycle endpoints (restart self, stop, rm, recreate) | yes |
| RV-10 | High | client | Client, CLI, and Hermes cover only `/health` and `/v1/jobs`; `request()` cannot send a body | yes |
| RV-11 | High | watchdog | Watchdog is inoperative (read-only state dir, sticky in-flight flag) | yes |
| RV-12 | Medium | self-update | SelfUpdateDriver is unwired and tags the new image as last-good, with no health polling | yes |
| RV-13 | Medium | jobs | Reconciler cannot parse real `docker ps` output and omits `-a` | yes |
| RV-14 | Medium | /v1/logs | Follow mode stalls once the tail window is full; unthrottled polling; no rate limit | yes |
| RV-15 | Medium | HTTP/TLS | TLS handshake runs in the accept loop, so one idle TCP peer stalls a listener before auth | yes |
| RV-16 | Medium | HTTP | Request body is read without a size bound, before the network gate and auth | yes |
| RV-17 | Medium | confirm gate | Token issuance is repeatable, consume is non-atomic, monotonic expiry resets on reboot | yes |
| RV-18 | Medium | /v1/run | Run containers cannot be addressed or inspected; no output, limits, or network choice | yes |
| RV-19 | Medium | tests | 5 unit tests spawn a real `docker compose up -d` against the host daemon | yes |
| RV-20 | Low | config/security | Test hooks are live in production code (env-gated fakes, header override, hardcoded allow) | yes |
| RV-21 | Low | argv policy | Shell deny set is bypassable by path; the metachar ban blocks legitimate args | yes |
| RV-22 | Low | API | "Streams" are fully buffered; each follow or stream request holds a thread for up to 60 s | partial |
| RV-23 | Low | client | No idempotency keys; retry policy would re-send non-idempotent POSTs | yes |
| RV-24 | Low | auth model | Single privilege tier; tokens not bound to source container; rotation orphans jobs | yes |
| RV-25 | Info | code quality | Duplicate validation, reused config knob, compose bypasses executor seam, error-code drift | yes (subset) |
| RV-26 | Info | code quality | Dead or test-only code in production modules | no |
| RV-27 | Info | platform | macOS / Docker Desktop cannot run the host-daemon design | no |
| RV-28 | Info | ops/tests | Integration tests are skip skeletons; logrotate config missing; audit file unbounded | partial |

---

## Critical

### RV-01: Agent can self-approve confirm-gated operations
- **Severity:** Critical. **Area:** confirm gate.
- **File:** `dockerctl/api_compose_confirm.py:58-73`
- **Evidence:**
  ```python
  approve_id = body.get("approve")
  if approve_id is not None and intent_id is None:
      if not store.approve(str(approve_id), now=now):
  ```
  Only `_limit_control` and the middleware bearer check run first. There is no identity class,
  listener, or peer check, so any authenticated token (including the agent's
  `tokens/token`) can approve.
- **Impact:** The "host-side human approval" for `compose down` and image deploy is
  defeated. An agent can run `POST /v1/compose` (receives 403 `confirm_required` + intent_id),
  then `POST /v1/confirm {"approve": id}`, then `{"intent_id": id}` to get a token, then replay the compose call.
- **Recommendation:** Move approval off the agent API. Options: a separate admin listener
  on a unix socket or loopback, accepting only an admin key class (`[auth] admin_keys`). Or
  have `confirm_helper` write the approval directly into `IntentStore` on the host (it
  already shares `gate.try_lock`). Reject `approve` on gateway listeners.
- **Testable as RED unit test:** yes. Build `Api` with tmp `state_dir`, call `_compose`
  with `{"action":"down"}` and capture the intent_id, then call `_confirm` with `{"approve": id}` using the
  same identity. Expect 403 (currently 200 `approved`).

### RV-02: /v1/run creates the container but never starts it, then reports exit 0
- **Severity:** Critical. **Area:** /v1/run, executor.
- **File:** `dockerctl/executor.py:207-229` (create), `:265-286` (wait loop), `dockerctl/api.py:868-944`
- **Evidence:**
  ```python
  create_argv = ["create", "--network", str(network), ... str(image), *argv]
  ...
  rc, stdout, stderr = self._run(["wait", cid], timeout_s=budget)
  if rc == 0: ... code = int(...) ; self.remove(cid); return code
  ```
  `start` appears nowhere in the package. The daemon's default `wait` condition is `not-running`,
  which a `created` container already satisfies. Measured on Docker 29.4.3: `docker wait` on a
  never-started container returned `rc 0 out 0` in 0.02 s. (The lead "wait blocks until TTL" is
  wrong. The actual behaviour is a silent false success.)
- **Impact:** R2 "create new containers to test programs in isolation" does not work. The
  workload never runs, the container is removed immediately, and the job is `exited` with
  `exit_code 0`. The agent receives a false green result.
- **Recommendation:** Use `docker run -d` (or `create` followed by `start`) and check the start rc. Capture
  `docker logs` into the job's ring buffers before `rm`. Treat a `wait` on a container that never ran
  as an error.
- **Testable as RED unit test:** yes. Give `DockerExecutor` a recording fake runner and call
  `run_ephemeral(wait_for_exit=True)`. Assert that a `start` argv (or `run -d`) is recorded
  between `create` and `wait`.

## High

### RV-03: Compose validation checks only network names; ungated `up`/`build` can escalate to host
- **Severity:** High (Critical if the agent can write the pinned project dir). **Area:** compose.
- **File:** `dockerctl/compose_scope.py:97-105, 169-211`; `dockerctl/api_compose_confirm.py:176-180`
- **Evidence:**
  ```python
  if action == "down": return "dangerous"
  if action == "up" and has_image: return "dangerous"
  return "safe"
  ...
  if lowered in ("host", "none") or lowered.startswith("container:"):
  ```
- **Impact:**
  - `up` and `build` without an image are ungated. They apply whatever the compose file says.
  - The compose file is not checked for `privileged`, `volumes` (for example `/var/run/docker.sock` or `/`),
    `cap_add`, `pid`/`ipc: host`, `devices`, `ports`, `security_opt`, or `userns_mode`.
  - `include:` and `extends:` load files that are never validated.
  - `network_mode: bridge` and `service:` are accepted.
  - Services without `networks:` join the implicit `bob-the-agent_default`, which is outside `operable`.
  - Top-level network keys are compared by key, not by effective name (non-`external` networks
    get the project prefix).

  If the agent can edit the project dir (likely for "change itself"), it can gain root on the host.
- **Recommendation:**
  - Load with PyYAML when available, or use `docker compose config --format json` (run via the executor seam) to
    get the fully resolved model including include, extends, and interpolation.
  - Validate each service against a deny or allow schema.
  - Require every service to attach only to `external: true` networks listed in `operable`.
  - Classify `build` and `up` as dangerous whenever the resolved config differs from the last approved digest.
- **Testable as RED unit test:** yes. Write a compose doc with `privileged: true`, a sock volume,
  `network_mode: bridge`, no-networks, or `include:`. Assert that `networks_within_operable` (or a new
  `validate_compose_model`) raises `scope_denied`.

### RV-04: systemd unit forbids AF_UNIX, so the daemon cannot reach Docker
- **Severity:** High (deployment-blocking). **Area:** packaging.
- **File:** `packaging/dockerctl.service.template:26`
- **Evidence:** `RestrictAddressFamilies=AF_INET AF_INET6`
- **Impact:** Every `docker` CLI call fails on `socket(AF_UNIX)`. Boot dies at
  `refresh_accept()` with exit 4 (`boot_gateway_unresolved`), and `Restart=always` loops.
  `HOME=/opt/dockerctl` is read-only under `ProtectSystem=strict`, which also affects compose/buildx.
- **Recommendation:** Add `AF_UNIX`. Set `Environment=HOME=/var/lib/dockerctl` (or a
  `DOCKER_CONFIG` under the state dir).
- **Testable as RED unit test:** yes. Parse the template and assert `AF_UNIX` is in
  `RestrictAddressFamilies` and that `HOME`/`DOCKER_CONFIG` points at a writable path.

### RV-05: install.sh certificate provisioning is broken
- **Severity:** High. **Area:** install.sh.
- **File:** `install.sh:96-108`
- **Evidence:**
  ```bash
  SAN_LIST="IP:${gw},"                       # overwrites; only last gateway survives
  run printf '%s\n' "subjectAltName=..." ... > "${EXT_FILE}"   # also redirects run's log line
  run openssl req -newkey rsa:2048 -keyout "${KEY_FILE}" ...   # no -nodes/-noenc
  ```
- **Impact:**
  - With more than one gateway, only the last gateway gets a SAN.
  - The ext file starts with `install.sh: + printf ...`, so `openssl x509 -extfile` misparses or fails.
  - `openssl req` prompts for a PEM passphrase, so the install is interactive and produces an encrypted key
    that `load_cert_chain` cannot load unattended.
  - Dry-run still writes `EXT_FILE`.
- **Recommendation:** Use `SAN_LIST+="IP:${gw},"`. Move the redirection inside a function such as
  `write_file()` that respects dry-run. Add `-noenc` (OpenSSL 3) or `-nodes`.
- **Testable as RED unit test:** yes. Run `install.sh` from a temp dir with shims on `PATH` (fake
  `docker` returning two IPAM configs, a recording `openssl`, `getent`/`useradd`/`systemctl`/`install`/`chown`
  stubs, and `STATE_DIR` overridable). Assert the ext file has exactly the `subjectAltName=IP:a,IP:b` line and
  that `openssl req` argv contains `-noenc` or `-nodes`. A lighter static alternative: grep assertions on the script.

### RV-06: install.sh does not deploy what the unit and runbook expect
- **Severity:** High. **Area:** install.sh, deployment.
- **File:** `install.sh:23, 141-158`
- **Evidence:** `SERVER_DIR="/opt/dockerctl"` is only `mkdir`'d. `UNIT_SRC="${SERVER_DIR}/packaging/..."`
  is read from a directory that nothing populates. There are no steps for `dockerctl-watchdog{.sh,.service,.timer}`,
  `confirm_helper.py`, or copying `ca/ca.crt` into `tokens/` (RUNBOOK A6 says the mount holds `token` and `ca.crt`).
- **Impact:**
  - On a fresh host the unit install fails, or `ExecStart` cannot import `dockerctl`.
  - The watchdog and the approve CLI are never installed.
  - Agents get no CA file, so TLS verification fails.
- **Recommendation:** Copy `dockerctl/`, `packaging/`, `config/`, and `confirm_helper.py` to `/opt/dockerctl`.
  Install the watchdog script and units, and the helper as `/usr/local/bin/dockerctl-confirm`. Copy `ca.crt`
  (0644) into `tokens/`.
- **Testable as RED unit test:** yes. Use the same `PATH`-shim harness as RV-05 with a fake root prefix. Assert that
  the copy and install steps are recorded and that `tokens/ca.crt` exists.

### RV-07: Host approve CLI cannot reach or authenticate to the daemon
- **Severity:** High. **Area:** confirm helper.
- **File:** `confirm_helper.py:39-57, 60-63, 73, 121, 125`
- **Evidence:**
  ```python
  return ("https://127.0.0.1:%d/v1/confirm" % port, intent_id)
  ctx = ssl.create_default_context()  # system trust; host CA usually local
  ```
- **Impact:**
  - The daemon binds only gateway IPs (`dockerctl.py:393`), so nothing listens on 127.0.0.1.
    `allow_loopback` is never used in real mode.
  - Even if the helper used the gateway IP, the host's source IP is not a network member, so it gets 403.
  - System trust does not include the internal CA.
  - `_first_key` reads only `keys`/`keys_file`, but `install.sh` provisions only `tokens/token`.
  - `"\\n"` prints a literal backslash-n.
  - `reject`/`list` are advertised but rejected.

  Together, the legitimate approval path never works.
- **Recommendation:** Implement with RV-01: write the approval straight into `IntentStore`
  under `try_lock` (no HTTP), or use a unix-socket admin endpoint. Implement `list`/`reject`.
- **Testable as RED unit test:** yes. Monkeypatch `urllib.request.urlopen` to capture the URL and context. Assert the
  URL is not loopback, or (preferred target) that `approve()` marks the intent approved in an `IntentStore`
  rooted at a tmp `state_dir` without any network call.

### RV-08: `compose up` with an image references an override file that is never written
- **Severity:** High. **Area:** compose deploy.
- **File:** `dockerctl/api_compose_confirm.py:333-345`
- **Evidence:**
  ```python
  override = os.path.join(state_dir, "override-%s.yaml" % body.get("image"))
  argv = compose_cli_argv(..., extra_files=([override] if override else ()), ...)
  ```
- **Impact:**
  - Every approved deploy fails (`-f` points at a missing file), so the only wired "change itself"
    path is dead.
  - Images containing `/` produce a path into a non-existent subdirectory.
  - The override service name used elsewhere is `agent` (`selfupdate.py:189`, watchdog), while the pinned
    service and container are `bob-the-agent`.
- **Recommendation:** Write a 0640 override with a sanitized filename. Make the service name a config key
  (`[compose] agent_service`). Delete the override after the job ends, or keep it as the last-good pin.
- **Testable as RED unit test:** yes. Use `Api` with `contract=False` and a stub `supervisor_factory` that records
  argv and checks `os.path.exists` of each `-f` path at spawn time.

### RV-09: No container lifecycle endpoints
- **Severity:** High (requirement R2). **Area:** API scope.
- **File:** `dockerctl/api.py:160-189` (complete route table)
- **Evidence:** The routes are exec, exec/{id}, exec/{id}/stream, run, logs, jobs, compose, and confirm. There is no
  start, stop, restart, rm, recreate, or inspect/list for a named container.
- **Impact:**
  - The agent cannot restart itself except by `compose restart` of the whole pinned project.
  - It cannot stop or remove a test container it created, or any other in-network container.
  - It cannot recreate a single service with a changed image without the broken RV-08 path.
- **Recommendation:** See `REQUIREMENTS-GAP.md` §3 (target API). Scope each verb to `operable` membership plus
  (`[containers]` match or the `dockerctl.owner` label). Add `POST /v1/self/restart`, which resolves the caller from its
  peer IP via `NetworkScope.resolve_peer` and restarts it from a detached host job.
- **Testable as RED unit test:** yes. Contract or unit tests for `POST /v1/containers/{name}/restart`,
  `/stop`, `DELETE /v1/containers/{name}`, and `POST /v1/self/restart` expect 202 with the recorded docker argv
  (currently 404).

### RV-10: Agent-side client covers 2 of 11 routes; `request()` cannot send a body
- **Severity:** High (requirement R3). **Area:** client, CLI, hermes.
- **File:** `client/dockerctl_client.py:180, 274-278, 292-296`; `client/dockerctl:64-66`; `hermes/dockerctl_tool.py:31-74`
- **Evidence:** `def request(self, method, path, timeout_s=None):`. The only helpers are `health()` and `jobs()`.
  `_ssl_context()` returns `None` when `ca_file` is unset, even though `<secrets_dir>/ca.crt` is the documented location.
- **Impact:**
  - A harness skill cannot exec, run, read logs, stream, cancel, compose, or confirm.
  - Without an explicit `--ca-file`, TLS falls back to system trust and fails against the internal CA.
  - The fuller `dockerctl/client.py` lives in the host package, has no retries, and is test-only.
- **Recommendation:** Add `json_body` to `request()`. Add one method per route (exec, status, stream, cancel, run, logs,
  jobs, compose, confirm, plus the RV-09 lifecycle verbs) and matching CLI subcommands and Hermes functions. Default
  `ca_file` to `<secrets_dir>/ca.crt`, then `/run/secrets/dockerctl/ca.crt`. Delete `dockerctl/client.py` or
  make it re-export the standalone client.
- **Testable as RED unit test:** yes. Against the contract fake daemon or a stub `urlopen`: `client.exec([...], container=...)`
  sends a JSON body, and `DockerCtlClient(secrets_dir=d)` uses `d/ca.crt`.

### RV-11: Watchdog is inoperative
- **Severity:** High (it is the self-update safety net). **Area:** watchdog.
- **File:** `packaging/dockerctl-watchdog.service.template:18-21`; `packaging/dockerctl-watchdog.sh:59-75, 146, 154`
- **Evidence:**
  ```ini
  ProtectSystem=strict
  ReadOnlyPaths=/var/lib/dockerctl
  ```
  ```sh
  inflight=$(grep -o '"inflight": *true' "$STATE_FILE" 2>/dev/null | tail -n 1)
  ```
- **Impact:**
  - `exec 9>"$STATE_DIR/watchdog.lock"` fails, so the script logs `lock_unavailable` and exits 0 on every tick.
    Fail-count, override, and incidents are also unwritable.
  - The in-flight test matches any historical `true` line (`clear_inflight` appends `false`). After the first update
    the watchdog would skip forever.
  - It recreates service `agent` (see RV-08).
  - The fallback re-pins `:latest`, which contradicts the `:latest` ban.
- **Recommendation:** Use `ReadWritePaths=/var/lib/dockerctl`. Evaluate only the last `inflight` record (for example
  `grep -o '"inflight": *\(true\|false\)' | tail -n1`). Make the service name configurable.
- **Testable as RED unit test:** yes. Run the script with `sh` and `PATH` shims (`docker` returning `unhealthy` and an old
  `StartedAt`, plus a `flock` shim on macOS) against a state file of `inflight:true` then `inflight:false`. Expect no
  `skip_inflight`. A static test on the unit template covers `ReadWritePaths`.

## Medium

### RV-12: SelfUpdateDriver is unwired and tags the wrong last-good image
- **Severity:** Medium (unwired today, but it is the documented self-update design). **Area:** self-update.
- **File:** `dockerctl/selfupdate.py:211-214, 140, 243, 263`
- **Evidence:**
  ```python
  current = image if tag == "last-good" else "%s:%s" % (repo, tag)
  rc, _out, _err = self._run(["tag", current, LAST_GOOD_TAG], timeout_s)
  ```
- **Impact:**
  - "Current" is the requested new image, not the running one, so a rollback re-deploys the new image. The tag
    also fails when the new image has not been pulled yet.
  - Health is inspected once, immediately after `up -d`. During `start_period` the status is `starting`, which maps
    to `None` and triggers a rollback, so the update always rolls back.
  - `_compose` prepends `"docker"` while the other calls do not. With `real_docker_runner` this yields
    `docker docker compose`.
  - Nothing in the daemon calls it.
- **Recommendation:** Resolve the running image via `docker inspect -f {{.Config.Image}}` / `{{.Image}}` of the agent
  container. Poll health until `healthy`, `unhealthy`, or a deadline (start_period plus margin). Normalise argv to the
  runner contract. Wire it behind `/v1/self/update` (confirm-gated) as a detached host job.
- **Testable as RED unit test:** yes. Use a fake runner where `inspect bob-the-agent` returns `Config.Image=bob-the-agent:v1`.
  Call `self_update("bob-the-agent:v2")` and assert the first call is `tag bob-the-agent:v1 bob-the-agent:last-good`.
  A second case: inspect returns `starting` twice, then `healthy`, and expects `rolled_back False`.

### RV-13: Reconciler cannot parse real `docker ps` output and misses non-running containers
- **Severity:** Medium. **Area:** jobs.
- **File:** `dockerctl/jobs.py:417-423, 531-536`
- **Evidence:** `PS_ARGV = ["ps", "--filter", ..., "--format", "{{json .}}"]` and `rows = json.loads(stdout)`, followed by
  `if not isinstance(rows, list): return`.
- **Impact:** `--format '{{json .}}'` emits NDJSON (one object per line). Two or more rows raise
  `ValueError` and one row parses to a dict. Either way, reconcile is a no-op in production. Without `-a`, exited or
  created orphans are never reaped. The test fixtures return a JSON list, which hides the bug
  (`tests/unit/test_reconcile_p2fix.py:42-43`, `dockerctl.py:215-217`).
- **Recommendation:** Use `ps -a --no-trunc` and parse line by line with `json.loads`. Fix the fixtures to emit NDJSON.
- **Testable as RED unit test:** yes. Give `Reconciler` a runner that returns two NDJSON lines (one owned orphan, one
  adoptable). Expect `(1, 1, 0)` (currently `(0, 0, 0)`), and assert `-a` is in the argv.

### RV-14: `/v1/logs?follow=1` stalls once the tail window is full; unthrottled polling
- **Severity:** Medium. **Area:** /v1/logs.
- **File:** `dockerctl/api.py:1000-1019`
- **Evidence:**
  ```python
  rc, stdout, stderr = self._executor.run(self._executor.logs_argv(container, tail))
  fetched = [...]
  if len(fetched) > emitted:
  ```
- **Impact:**
  - `docker logs --tail N` always returns at most N lines. Once the container has logged N lines, `len(fetched) == emitted`
    forever and no new lines are emitted.
  - Each follow request spawns `docker logs` every 50 ms for `follow_timeout_s` (about 1200 processes per minute per request).
  - `/v1/logs` takes no rate-limit bucket.
- **Recommendation:** Use `docker logs --since <ts> --timestamps` cursors, or a single `docker logs -f` child
  supervised like exec (ring buffer, deadline). Charge `acquire_control`.
- **Testable as RED unit test:** yes. Use a fake executor whose `run` returns a sliding window of `tail` lines (window
  shifts each call) and `follow_s` of about 0.3 s. Assert that new lines appear. A second test: logs calls consume the control bucket.

### RV-15: TLS handshake runs inside the accept loop (pre-auth listener stall)
- **Severity:** Medium. **Area:** HTTP/TLS.
- **File:** `dockerctl/dockerctl.py:518`
- **Evidence:** `httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)`. `SSLSocket.accept()` handshakes
  (`do_handshake_on_connect=True`) in the `serve_forever` thread, with no timeout on the accepted socket.
- **Impact:** Any host that can reach a gateway IP (any container on any bridge network) can open a TCP connection and
  send nothing. That listener then accepts no one else until the peer disconnects. This happens before the network gate.
- **Recommendation:** Keep the listening socket plain. Wrap per connection in `get_request()` / `finish_request()`
  inside the worker thread, with `settimeout()` (for example 10 s) before the handshake.
- **Testable as RED unit test:** yes. Generate a throwaway cert with the `openssl` CLI (skip if missing) and start `_Server`
  on 127.0.0.1 with the same wrapping. Open an idle raw TCP socket, then assert that a second TLS client completes
  `GET /health` within 2 s.

### RV-16: Unbounded request body read before the network gate and auth
- **Severity:** Medium. **Area:** HTTP.
- **File:** `dockerctl/dockerctl.py:305-312`
- **Evidence:** `length = int(headers.get("content-length", "0") or 0)`, then `body = self.rfile.read(length)` inside
  `_build_ctx`, which runs before `Middleware.serve`.
- **Impact:** An unauthenticated peer can make the daemon allocate and read arbitrarily large bodies.
- **Recommendation:** Cap at for example 1 MiB (`[server] max_body_bytes`) and return 413 before reading. Better, run the source-network
  gate before reading the body.
- **Testable as RED unit test:** yes. Instantiate `_RequestHandler` via `__new__` with fake `headers`
  (`Content-Length: 1073741824`) and an `rfile` that counts reads. Expect a 413 and fewer than 1 MiB read.

### RV-17: Confirm token store is not one-time and not reboot-safe
- **Severity:** Medium. **Area:** confirm gate.
- **File:** `dockerctl/gate.py:44, 154-177, 179-199`
- **Evidence:** `issue_token` checks only that the intent is `approved` and unexpired, with no "already issued" record
  (the API message at `api_compose_confirm.py:97` claims one). `consume` reads, checks, and appends without holding
  `self._lock` across the sequence. Expiry uses `time.monotonic()` values persisted to JSONL.
- **Impact:**
  - One approval yields unlimited tokens until the intent expires.
  - Two concurrent compose calls can both consume one token.
  - After a host reboot the monotonic clock restarts near 0, so every stored intent and token becomes unexpired for a
    long time.
- **Recommendation:** Record `issued` per intent and refuse reissue. Hold the lock, or an `fcntl` lock on the file, across
  read-check-append. Use wall-clock `time.time()` for persisted expiry.
- **Testable as RED unit test:** yes. (a) Approve, then call `issue_token` twice and expect the second to be `None`. (b) Use a store
  with `clock=lambda: 1e6` to create and approve, then a new store with `clock=lambda: 5.0`, and expect `issue_token` to be `None`.
  (c) Two threads with a `threading.Barrier` in a patched `_read_all` call `consume`, and exactly one should succeed.

### RV-18: /v1/run is not usable for isolated testing even after RV-02
- **Severity:** Medium. **Area:** /v1/run.
- **File:** `dockerctl/api.py:803-810, 887-890`; `dockerctl/executor.py:217`
- **Evidence:**
  - `network = operable[0] if operable else ""`
  - `"--name", "dockerctl-run-%s" % str(job_id)[:8]`
  - `raise ApiError(503, "network_inspect_failed", str(exc))` for a real-mode `ExecutorError`
- **Impact:**
  - Run containers never match `[containers]`, so `/v1/logs` and `/v1/exec` return 403 for them.
  - No stdout or stderr is captured.
  - The network cannot be chosen.
  - No `--memory`, `--pids-limit`, `--cpus`, `--cap-drop ALL`, `--security-opt no-new-privileges`, or `--read-only`.
  - No env or workdir.
  - A create failure is reported as `network_inspect_failed` in real mode but `run_create_failed` in contract mode.
- **Recommendation:**
  - Allow targets carrying the `dockerctl.owner=dockerctl` label (or a `[containers]` pattern for `^dockerctl-run-[0-9a-f]{8}$`).
  - Pipe logs into the job ring buffer.
  - Accept `network` ∈ operable.
  - Add `[run]` defaults for limits.
  - Unify the error code as `run_create_failed`.
- **Testable as RED unit test:** yes. Real-mode `Api` with a fake executor that raises `ExecutorError` expects `run_create_failed`.
  `/v1/logs?container=dockerctl-run-abcd1234` on a labelled member expects 200. The create argv includes `--pids-limit`.

### RV-19: 5 unit tests spawn a real `docker compose up -d`
- **Severity:** Medium (test hygiene; side effects on dev hosts). **Area:** tests.
- **File:** `tests/unit/test_p3fix_M8_yaml_failclosed.py` (4 tests), `tests/unit/test_p3fix_blocker1_argv.py` (1 test);
  production branch `dockerctl/api_compose_confirm.py:375-390`
- **Evidence:** `_make_api(tmp, executor=None, contract=False)` with the default `supervisor_factory=JobSupervisor`, so
  `subprocess.Popen(["docker","compose",...,"up","-d"])` really runs. On the baseline run these 5 fail. On a host with the
  pinned project they would touch the real daemon.
- **Impact:** The suite is non-hermetic and environment-dependent. It could mutate a real compose project.
- **Recommendation:** Inject a recording `supervisor_factory` in those helpers. Add an autouse guard in
  `tests/unit/conftest.py` that fails any `subprocess.Popen`/`run` whose argv[0] is `docker` unless the test is marked `integration`.
- **Testable as RED unit test:** yes. The autouse guard itself makes the 5 tests fail deterministically with
  "real docker spawn in unit test". The fix then injects a stub factory.

## Low

### RV-20: Test hooks are live in production code
- **Severity:** Low. **Area:** config/security.
- **File:** `dockerctl/dockerctl.py:300-302, 349, 388-389, 413-424`; `dockerctl/api_compose_confirm.py:132-136, 194, 395-403`
- **Evidence:**
  - `peer = headers.get("x-override-source-ip") or peer` when `DOCKERCTL_FAKE_NET=1`
  - `if os.environ.get(_COMPOSE_ENV): pinned_dir = os.environ[_COMPOSE_ENV]`, which is not gated on contract mode
  - `allowed_repos.add("bob-the-agent")` always
- **Impact:** An environment variable on the unit can disable the network gate, swap the pinned project dir,
  or append to an arbitrary file. The hardcoded repo allow is neutralised in real mode only because
  `executor.validate_image` re-checks it.
- **Recommendation:** Move fakes to `tests/` and inject them via constructor parameters. Refuse to start with contract env
  vars unless a `--contract` CLI flag is also set and listeners are loopback. Drop the hardcoded allow.
- **Testable as RED unit test:** yes. With `cfg.images.allow=[]` and `executor=None`, compose `up` with
  `image=bob-the-agent:v1` (and a token) should return 400 `image_not_allowed`. With `DOCKERCTL_COMPOSE_STATE` set and
  `contract=False`, the recorded argv still uses `cfg.compose.pinned_project_dir`.

### RV-21: Argv policy weaknesses
- **Severity:** Low (exec runs inside the target container). **Area:** argv policy.
- **File:** `dockerctl/config.py:73-77, 133-139`
- **Evidence:** `if argv[0] in ARGV_DENY_BINARIES:` (exact token). With no rules configured, everything else passes.
- **Impact:**
  - `/bin/sh -c id`, `env sh`, and `busybox sh` bypass the deny set.
  - The metachar ban rejects legitimate args (`grep 'a|b'`, `python -c 'print(1)'`, `$HOME` literals) even though no shell
    is involved.
- **Recommendation:** Compare `os.path.basename(argv[0])` and deny the `env`/`busybox`/`nice` wrappers. Default to deny when
  `[argv_rules]` is absent. Drop the metachar ban for argv tokens after argv[0], or make it configurable.
- **Testable as RED unit test:** yes. `validate_argv(["/bin/sh","-c","id"], ArgvRules())` should raise.

### RV-22: Streams and follow are fully buffered; threads are held
- **Severity:** Low. **Area:** API.
- **File:** `dockerctl/api.py:645-715, 996-1025`
- **Evidence:** Lines are accumulated in a list and returned as one `Response(raw=...)` after the job ends or `follow_s` elapses.
- **Impact:** No incremental output. Each request pins a thread for up to 60 s, and the thread count is unbounded
  (`ThreadingHTTPServer`). The client's 60 s stream timeout races the server deadline.
- **Recommendation:** Use chunked transfer encoding that writes events as they arrive, cap concurrent streams, and align timeouts.
- **Testable as RED unit test:** partial. With a live server and a slow job, assert the first chunk arrives before job exit.

### RV-23: No idempotency keys; POST retries would double-execute
- **Severity:** Low today, Medium once RV-10 lands. **Area:** client and API.
- **File:** `client/dockerctl_client.py:228-265`
- **Evidence:** 5xx, 429, and network errors are retried for any method.
- **Impact:** A retried `POST /v1/exec|run|compose` after a lost response runs twice. pydantic-ai warns that approved
  deferred tool calls may re-execute on resume.
- **Recommendation:** The client sends `Idempotency-Key` (from `ctx.tool_call_id`) on every POST and retries POST only when a key
  is present. The server caches key, identity, and response for about 10 minutes.
- **Testable as RED unit test:** yes. Daemon side: two identical `POST /v1/exec` with the same `Idempotency-Key` return
  the same `job_id` and spawn once. Client side: POST without a key is not retried on 503.

### RV-24: Single privilege tier; credentials not bound to source; rotation orphans jobs
- **Severity:** Low (design). **Area:** auth model.
- **File:** `dockerctl/auth.py:59-66`; `dockerctl/api.py:362-366`
- **Evidence:** identity = `source + ":" + sha256(key)`. Jobs are owned by identity. There are no scopes.
- **Impact:**
  - Any token holder on any accept_from member can do everything (including RV-01).
  - After token rotation the agent gets 404 on its own running jobs.
  - Intents are not bound to the identity that created them.
- **Recommendation:** Add key classes (agent and admin) and optional per-key bindings (allowed source container, allowed verbs).
  Use a stable identity label per key instead of the hash.
- **Testable as RED unit test:** yes. Rotate `tokens/token` to `token.grace` plus a new token, then `GET /v1/exec/{id}` with the
  new token returns 200 for a job created with the old one.

## Info

### RV-25: Code-quality items
- `_validate_container` runs twice on exec and logs (`api.py:473-474`, `953-954`; `_gate_target` already calls it).
- The auth reload interval reuses `networks.cache_refresh_s` (`dockerctl.py:500`).
- Compose jobs bypass the executor seam and memory accounting (`api_compose_confirm.py:376-390`), despite the docstring.
- `executor is None` maps to 503 `network_inspect_failed` (`api.py:793, 969`).
- `config.py:245-249` only warns when `operable` is not a subset of `accept_from`.
- `getattr(cfg.limits, "docker_runner_slice_s"/"watch_interval_s")` are undeclared knobs.
- **Testable:** yes for the reload knob (`[auth] reload_s`) and the error vocabulary. The others are refactors.

### RV-26: Dead or test-only code in production modules
- `dockerctl/helper.py` (only imported by a test).
- `DockerExecutor.exec_argv`, `ps_by_label`, `inspect`, `add_allow` (`executor.py:108-191`).
- `_WatchdogLogic` / `WATCHDOG` (`selfupdate.py:289-314`), which duplicates the shell script.
- `watchdog_recreate_argv`.
- `FakeNetRunner` and the contract shim inside production modules.
- `dockerctl/client.py` (a second client).
- **Testable:** no (removal or refactor).

### RV-27: macOS / Docker Desktop cannot run the host-daemon design
- Bridge gateway IPs live in the Desktop VM, so `bind` in `Daemon.start()` raises an uncaught `OSError`
  (EADDRNOTAVAIL), which `main()` does not map to a structured exit code.
- Container-to-host traffic is NATed, so peer-IP gating is meaningless.
- There is no systemd.
- Option: package the daemon as a container (`network_mode: host`, docker CLI, `/var/run/docker.sock` mount, state volume),
  outside every agent network. **Verified 2026-12-15 by `tests/e2e/run_e2e.sh`.** The host-networked daemon
  container bound the bridge gateway (`listeners: ["172.21.0.1"]`), and the real peer-IP gate worked
  (a peer on another bridge got `403 source_network_denied`). See docs/review/e2e/ and TEST-REPORT.md section 3.
- **Testable:** no (environmental). Cover it with an e2e scenario instead.

### RV-28: Ops and test gaps
- `tests/integration/test_p3_user_run_scaffold.py` is `pytest.skip`/`pytest.fail` placeholders.
- `config/logrotate.dockerctl` was never delivered, while the audit file is fsync'd per request and grows unbounded.
- `confirm/*.jsonl` grows unbounded.
- **Testable:** partial. Assert the logrotate file exists and references the audit path.

---

## Positive observations

- No shell anywhere: every docker call is an argv list, and container names are shape-checked (`api.py:26, 65-68`).
- Fail-closed boot and gate semantics: zero credentials, unresolved gateway, `0.0.0.0` refusal, inspect failure gives 503,
  audit write failure gives 500 (`middleware.py:196-205`).
- Pre-auth source-network gate, and never `X-Forwarded-For` (outside the RV-20 contract hook).
- Credentials compared by SHA-256 with `hmac.compare_digest`. Confirm tokens are stored hashed and bound to op plus a payload hash.
- Exec resource bounds are well thought out: ring buffers with eviction frontier and `410 buffer_lost`, a global byte ceiling,
  per-identity concurrency, and process-group kill on timeout.
- The TOCTOU membership recheck is placed in the executor seam before any slot acquisition.
- The epilogue never overwrites a terminal job row (cancel stays cancelled).
- The strict INI loader rejects unknown keys and requires anchored container regexes.
- The client token is re-read per attempt and never logged. The recreate 403 is absorbed exactly once.
