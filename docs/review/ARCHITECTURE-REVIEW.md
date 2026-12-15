# Architecture Review: dockerctl (harness-docker-controller)

Review date: 2026-12-15. Scope: `dockerctl/`, `client/`, `hermes/`, `packaging/`,
`install.sh`, `confirm_helper.py`, `config/`, `examples/`, plus a skim of `tests/`.
Findings are referenced by ID (`RV-xx`, defined in `CODE-REVIEW.md`).

## 1. Purpose

`dockerctl` is a host daemon that uses only the Python stdlib. It gives agent-harness containers (for example
`bob-the-agent` on `bob-the-agent-network`) a narrow HTTPS + bearer API so they
can control sibling containers on the same Docker network: exec, logs,
ephemeral runs, and a pinned compose project. Agents therefore never mount
`/var/run/docker.sock`. The pydantic-ai harness's own `DockerContainer` guidance
also advises against mounting the socket, so this design is a good fit.

## 2. Component map

| Layer | File | Responsibility |
|---|---|---|
| Entry / HTTP | `dockerctl/dockerctl.py` | `Daemon` wiring, one `ThreadingHTTPServer` per gateway IP with a TLS-wrapped listening socket (:518), `_RequestHandler` builds `RequestContext` (:286-313), auth reload thread (:497-505), `FakeNetRunner` contract fixture (:124-218) |
| Gate + auth | `dockerctl/middleware.py` | `Middleware._pipeline`: source-network gate (:226-253), `/health` bypass (:258), bearer auth (:265), `/v1/version`, then dispatch to `Api`. `RateLimiter` (fixed windows and concurrency slots) |
| Credentials | `dockerctl/auth.py` | `CredentialStore`: union of `[auth] keys`, `keys_file`, and `<state_dir>/tokens/{token,token.grace}`. Identity is `<source>:<sha256>` |
| Network scope | `dockerctl/networkscope.py` | `docker network inspect` cache of gateway IPs and member IPs for `accept_from`. `check_target_operable` uses `docker inspect` |
| API | `dockerctl/api.py` | `/v1/exec` (+status/stream/cancel), `/v1/run`, `/v1/logs`, `/v1/jobs`, memory accounting, job pruning |
| API (P3 mixin) | `dockerctl/api_compose_confirm.py` | `/v1/compose` (pinned project, action enum, dangerous gate, network validation) and `/v1/confirm` (intent, approve, token) |
| Compose policy | `dockerctl/compose_scope.py` | project pin `bob-the-agent`, file allowlist, danger table, network checks, argv builder |
| Confirm store | `dockerctl/gate.py` | `IntentStore` (JSONL intents and tokens, hashed tokens), `try_lock` |
| Executor seam | `dockerctl/executor.py` | `DockerExecutor`: recorded docker argv, image allowlist, TTL, `create_ephemeral` / `finish_ephemeral`, exec precheck |
| Jobs | `dockerctl/jobs.py` | `RingBuffer`, `JobSupervisor` (Popen and pump threads), `JobRegistry` (in-memory), `Reconciler` (boot adopt/reap) and adoption watcher |
| Config | `dockerctl/config.py` | strict INI loader, `ArgvRules` / `validate_argv` |
| Audit | `dockerctl/audit.py` | fsync'd JSONL audit file and NDJSON stdout |
| Self-update | `dockerctl/selfupdate.py`, `dockerctl/statefile.py` | `SelfUpdateDriver` (**not wired**, RV-12), last-good JSONL, `_WatchdogLogic` (tests only) |
| Host tooling | `packaging/*`, `install.sh`, `confirm_helper.py` | systemd units, watchdog shell script plus timer, installer, host approve CLI |
| Agent side | `client/dockerctl_client.py`, `client/dockerctl`, `hermes/dockerctl_tool.py` | hardened client (retries, one absorbed 403), CLI, and Hermes wrapper. All three cover **health/jobs only** (RV-10) |
| Second client | `dockerctl/client.py` | fuller endpoint client used only by `tests/contract/test_client_lib.py` |

## 3. Request data flow

```
 agent container (bob-the-agent, 172.x.y.z on bob-the-agent-network)
   |  HTTPS  Authorization: Bearer <tokens/token>  (RO dir mount /run/secrets/dockerctl)
   v
 +--------------------------- host: dockerctl (systemd, user dockerctl, group docker) ----+
 | listener per accept_from gateway IP :8443 (never 0.0.0.0)                              |
 |   TLS handshake inside accept() loop  ............................ RV-15             |
 |   _RequestHandler._build_ctx: reads Content-Length body (unbounded) RV-16             |
 |        |                                                                              |
 |  Middleware._pipeline                                                                 |
 |   1. source-network gate: peer IP in member cache of accept_from? else 403            |
 |      (cache refresh on miss, bounded by cache_refresh_s; inspect fail -> 503)         |
 |   2. GET /health -> 200 (no auth)                                                     |
 |   3. bearer -> CredentialStore union -> identity "<src>:<sha256>"; else 401           |
 |   4. Api._dispatch                                                                    |
 |        exec : [containers] regex -> docker inspect membership in operable ->          |
 |               argv rules -> TOCTOU recheck -> rate/concurrency/memory admission ->    |
 |               JobSupervisor(Popen "docker exec") -> RingBuffers -> JobRegistry        |
 |        logs : regex + membership -> "docker logs --tail N" (follow = poll loop)       |
 |        run  : image allowlist + TTL -> docker create --network operable[0]            |
 |               -> (no start, RV-02) -> docker wait -> rm -f   [epilogue thread]        |
 |        compose: action enum, project pin, file allowlist, dangerous gate              |
 |               (confirm token) -> network check -> Popen "docker compose ..."          |
 |        confirm: create intent | approve (any token, RV-01) | issue token             |
 |   5. audit row (fsync, fail-closed 500 on write error) + NDJSON stdout                |
 +----------------------------------------|-----------------------------------------------+
                                          v
                         docker CLI subprocess -> /var/run/docker.sock
                         (blocked by RestrictAddressFamilies, RV-04)
                                          v
                         Docker engine: containers on operable network(s)

 host-only side channels:
   dockerctl-watchdog.timer (30 s) -> dockerctl-watchdog.sh -> docker inspect / compose up
   confirm_helper.py approve <id>  -> https://127.0.0.1:8443 (no listener there, RV-07)
```

Job state lives in memory: `JobRegistry` holds the records, `Api._handles` / `_sups` hold the live handles, and
`RingBuffer` holds output (5 MiB per stream, global byte ceiling). Terminal rows are pruned after
300 s. On boot, `Reconciler` tries to adopt or reap labelled `dockerctl-run-*` /
`dockerctl-job-*` containers. With real docker output this never works (RV-13).

## 4. Trust boundaries and threat model

| Boundary | Control | Assessment |
|---|---|---|
| Other host networks / LAN to the daemon | bind only on gateway IPs, plus a pre-auth peer-IP membership gate | Good. The gate runs only after the TLS handshake and the full body read, so an unauthenticated peer can stall the accept loop (RV-15) or force large allocations (RV-16) |
| Member container to the daemon | bearer token (a 64-hex key, compared by its hash) | Every token has the **same privilege**. Tokens are not bound to a source container (RV-24) |
| Agent to the host-approval gate | `/v1/confirm` approve | **Broken**: the agent's own token can approve its own intent (RV-01). The legitimate host helper cannot reach the daemon (RV-07) |
| Agent to other containers | `[containers]` anchored regexes plus a live `operable` membership check (TOCTOU recheck on exec) | Sound for exec and logs. No lifecycle verbs exist (RV-09) |
| Agent to the host via compose | pinned dir, file allowlist, network names only | **Weak**: `up`/`build` without an image are ungated, and `privileged`, `volumes`, `cap_add`, `pid`, `include`/`extends`, `network_mode: bridge`, and the implicit `<project>_default` network are not checked. If the agent can write the pinned project dir, this is a host-root path (RV-03) |
| Agent to the daemon process | argv lists only, no shell, metachar ban, shell deny set | Good injection posture. The deny set is bypassable by path (`/bin/sh`), but exec runs inside the target container anyway (RV-21) |
| Daemon to the host | systemd hardening, `docker` group membership | `docker` group membership makes the daemon effectively root. The hardening (`RestrictAddressFamilies` without `AF_UNIX`) currently also blocks the docker socket (RV-04) |
| Test fixtures in production | env `DOCKERCTL_FAKE_NET`, `DOCKERCTL_COMPOSE_STATE`, `DOCKERCTL_COMPOSE_CALLS` | They need control of the service environment, but they live in production code (RV-20) |

Primary adversary: a prompt-injected or buggy agent that holds a valid token.
Under that model, RV-01 and RV-03 are the boundary failures. Secondary adversary: any
container on any bridge network of the host. It cannot authenticate, but it can
reach the gateway listeners (RV-15, RV-16).

## 5. State and persistence

| State | Location | Notes |
|---|---|---|
| Jobs, ring buffers, rate-limit buckets | memory | lost on restart. Reconcile is meant to recover run containers but cannot parse `docker ps` output (RV-13) |
| Audit | `<state_dir>/audit/audit.jsonl` | fsync per request, no rotation delivered (RV-28) |
| Confirm intents and tokens | `<state_dir>/confirm/{intents,tokens}.jsonl` | append-only, unbounded. Expiry uses `time.monotonic()` values persisted to disk, which reset on reboot (RV-17) |
| Credentials | `[auth] keys`, `keys_file`, `<state_dir>/tokens/` | reloaded every `networks.cache_refresh_s` (RV-25) |
| Last-good / in-flight | `<state_dir>/last-good.jsonl` | written only by the unwired driver. The watchdog greps it (RV-11) |
| Watchdog | `<state_dir>/watchdog/{fail-count,incidents.jsonl}`, `watchdog.lock`, `watchdog-override.yaml` | not writable under its own unit (RV-11) |

## 6. Deployment model

- **systemd** (`packaging/dockerctl.service.template`): runs `python3 -m dockerctl.dockerctl`
  from `/opt/dockerctl` as user `dockerctl` (in the docker group) with strict
  hardening. `RestrictAddressFamilies=AF_INET AF_INET6` blocks the docker unix
  socket, so boot fails at the first `docker network inspect` with exit 4 (RV-04).
- **install.sh**: creates the user, CA, and server cert with per-gateway IP SANs, the token,
  the ini, and the unit. The cert step is defective (SAN overwrite, corrupted ext file,
  no `-nodes`) (RV-05). It never copies code to `/opt/dockerctl` and never installs the
  watchdog, the confirm helper, or `ca.crt` into the agent secrets dir (RV-06).
- **Watchdog** (`dockerctl-watchdog.sh` with a timer): a host-side backstop that recreates
  the agent from last-good after about 2 minutes of unhealthy state. It is inoperative
  because its unit makes the state dir read-only, and because the in-flight flag is sticky (RV-11).
- **Self-update**: `SelfUpdateDriver` is a library only and is not wired. Deploy goes through
  `/v1/compose up` with an image, which is confirm-gated, but the override file it references
  is never written (RV-08). The driver itself picks the wrong last-good image (RV-12).
- **macOS / Docker Desktop** (the current dev host): bridge gateway IPs exist only
  inside the Linux VM. A host process cannot bind them, and container to host traffic
  is NATed, so peer-IP gating cannot work. There is no systemd. Feasible
  alternative: run the daemon itself as a container with `network_mode: host`
  (Docker Desktop host networking puts it in the VM namespace where the gateways
  exist), a docker CLI, and a `docker.sock` mount. That container is root-equivalent
  and must not be on an agent network (RV-27). **Verified on this host by the e2e run** (tests/e2e/,
  docs/review/e2e/): the gateway bind and the peer-IP gate both work with real Docker.

## 7. Strengths

- Clear single choke points: `Middleware._pipeline` for the gate and auth, `Api._gate_target` for
  target scope, and argv lists only, never a shell.
- Fail-closed defaults: boot refuses on zero credentials, unresolved gateways, or a
  `0.0.0.0` gateway. An audit write failure returns 500. An unreadable compose file returns 400.
- Bounded resources for exec: ring buffers, a global byte ceiling, concurrency slots,
  rate windows, and timeouts with process-group kill.
- Constant-time hashed credential comparison. Tokens are never logged. Confirm tokens are stored
  hashed and bound to op plus a payload hash.
- The token-directory mount design supports rotation without restarting the agent.
- The client is hardened (per-attempt token re-read, bounded backoff, degraded results).

## 8. Architectural weaknesses

1. **No host-only approval channel.** Agent and admin share one credential
   class and one listener, so the confirm gate cannot be enforced (RV-01, RV-07).
2. **Policy surface is narrower than the requirement.** There are no per-container lifecycle verbs. "Create
   in network" is the broken `/v1/run`. Self-restart is only possible as a
   whole-project `compose restart` (RV-02, RV-09, RV-18).
3. **Compose is a privileged backdoor.** The compose file is trusted wholesale apart from
   network names (RV-03).
4. **Synchronous request model.** Streams and follow are buffered for up to 60 s per
   thread, the TLS handshake runs in the accept loop, and body size is unbounded (RV-15, RV-16, RV-22).
5. **Test scaffolding entangled with production.** Env-gated fakes, contract
   branches inside handlers, and fixtures that mask real-docker formats (the reconcile
   fixture returns a JSON list) (RV-13, RV-20).
6. **Deployment artefacts were never exercised end to end.** The unit, installer, and watchdog
   are each individually broken, and the integration tests are `pytest.skip` skeletons (RV-04, RV-05, RV-06, RV-11, RV-28).
7. **Agent-side coverage gap.** The client, CLI, and Hermes wrapper expose 2 of 11 routes, so
   there is no usable skill surface for a harness (RV-10).
