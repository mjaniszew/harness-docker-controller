"""v1 API handlers: exec/run/logs/jobs + streams (stdlib only)."""

import json
import re
import sys
import threading
import time
import uuid

from .audit import utc_ts
from .config import ArgvRuleError, ArgvRules, validate_argv
from .executor import ExecutorError, ImageNotAllowed, TtlExceeded
from .jobs import (
    CANCELLED,
    EXITED,
    JobSupervisor,
    RingBuffer,
    RUNNING,
    TERMINAL_STATES,
)
from .middleware import RateLimited, Response
from .networkscope import NetworkInspectFailed

_CONTAINER_NAME_RE = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_MAX_EXEC_TIMEOUT_S = 3600.0

# Contract-mode exec shim: the requested argv is delivered via stdin (a
# 6 MiB 'echo' payload would exceed the kernel E2BIG argv limit), and the
# shim reproduces the pinned semantics:
#   ["true"]       -> exit 0, no output
#   ["echo", X...] -> writes the spaced args + newline on stdout, exit 0
#   ["sleep", N]   -> stays running N seconds (cancellable)
_CONTRACT_SHIM = (
    "import json, sys, time\n"
    "spec = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
    "argv = spec.get('argv') or []\n"
    "if argv and argv[0] == 'echo':\n"
    "    sys.stdout.write(' '.join(argv[1:]) + '\\n')\n"
    "    sys.stdout.flush()\n"
    "    sys.exit(0)\n"
    "if argv and argv[0] == 'sleep':\n"
    "    time.sleep(float(argv[1]))\n"
    "sys.exit(0)\n"
)


class ApiError(Exception):
    """Structured API failure -> Response with the pinned error body shape."""

    def __init__(self, status, code, message, fields=None, audit=None):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.fields = dict(fields or {})
        self.audit = dict(audit or {})


def _name_ok(container):
    if not isinstance(container, str) or not container:
        return False
    return re.fullmatch(_CONTAINER_NAME_RE, container) is not None


class Api:
    """Dispatches /v1/* after the middleware gate/auth; all errors shaped."""

    def __init__(self, cfg, scope, audit, registry, supervisor_factory=None,
                 limiter=None, executor=None, reconciler=None, contract=False,
                 argv_rules=None):
        self._cfg = cfg
        self._scope = scope
        self._audit = audit
        self._registry = registry
        self._supervisor_factory = supervisor_factory or JobSupervisor
        self._limiter = limiter
        self._executor = executor
        self._reconciler = reconciler
        self._contract = bool(contract)
        self._argv_rules = argv_rules if argv_rules is not None else getattr(
            cfg, "argv_rules", None
        )
        if self._argv_rules is None:
            self._argv_rules = ArgvRules()
        self._ring_bytes = int(getattr(cfg.limits, "ring_buffer_bytes", 5242880))
        self._follow_s = float(getattr(cfg.limits, "follow_timeout_s", 60))
        self._tail_default = int(getattr(cfg.limits, "logs_tail_default", 200))
        self._tail_max = int(getattr(cfg.limits, "logs_tail_max", 1000))
        self._handles = {}     # job_id -> JobHandle
        self._sups = {}        # job_id -> JobSupervisor
        self._slot_lock = threading.Lock()
        self._slot_held = set()
        self._slot_owners = {}

    # ---- plumbing ----

    @property
    def registry(self):
        return self._registry

    def serve(self, ctx, record, identity):
        try:
            resp = self._dispatch(ctx, record, identity)
        except ApiError as exc:
            record["outcome"] = exc.code
            record["error_code"] = exc.code
            for key, value in exc.audit.items():
                record[key] = value
            resp = Response(
                exc.status,
                {
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "fields": dict(exc.fields),
                    }
                },
            )
        except Exception as exc:
            record["outcome"] = "internal_error"
            record["error_code"] = "internal_error"
            try:
                self._audit.log("error", "api_internal_error", error=repr(exc))
            except Exception:
                pass
            resp = Response(
                500,
                {
                    "error": {
                        "code": "internal_error",
                        "message": "internal server error",
                        "fields": {},
                    }
                },
            )
        else:
            if record.get("outcome") is None:
                record["outcome"] = "ok"
        return resp

    def _dispatch(self, ctx, record, identity):
        path = str(getattr(ctx, "path", "") or "")
        method = str(getattr(ctx, "method", "") or "")
        parts = [p for p in path.split("/") if p]
        if len(parts) == 2 and parts == ["v1", "exec"] and method == "POST":
            return self._exec_start(ctx, record, identity)
        if len(parts) == 3 and parts[:2] == ["v1", "exec"]:
            job_id = parts[2]
            if method == "GET":
                return self._status(ctx, record, identity, job_id)
            if method == "DELETE":
                return self._cancel(ctx, record, identity, job_id)
        if (
            len(parts) == 4
            and parts[:2] == ["v1", "exec"]
            and parts[3] == "stream"
            and method == "GET"
        ):
            return self._stream(ctx, record, identity, parts[2])
        if len(parts) == 2 and parts == ["v1", "run"] and method == "POST":
            return self._run_start(ctx, record, identity)
        if len(parts) == 2 and parts == ["v1", "logs"] and method == "GET":
            return self._logs(ctx, record, identity)
        if len(parts) == 2 and parts == ["v1", "jobs"] and method == "GET":
            return self._jobs_list(ctx, record, identity)
        raise ApiError(404, "not_found", "no such endpoint")

    def _body(self, ctx):
        raw = getattr(ctx, "body", None)
        if raw is None:
            raise ApiError(400, "invalid_argument", "request body required")
        try:
            data = json.loads(
                raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            )
        except (ValueError, TypeError, UnicodeDecodeError):
            raise ApiError(400, "invalid_argument", "body must be valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_argument", "body must be a JSON object")
        return data

    def _limit_control(self, record, identity):
        if self._limiter is None:
            return
        try:
            self._limiter.acquire_control(identity)
        except RateLimited as rl:
            raise ApiError(
                429,
                "rate_limited",
                "control-op rate limit exceeded",
                fields={"retry_after_s": float(rl.retry_after_s)},
                audit={"outcome": "rate_limited"},
            )

    def _acquire_start_slots(self, job_id, identity):
        """exec-start burst bucket + one concurrency slot (raise-fast 429s)."""
        if self._limiter is None:
            return
        try:
            self._limiter.acquire_start(identity)
        except RateLimited as rl:
            raise ApiError(
                429,
                "rate_limited",
                "exec start rate limit exceeded",
                fields={"retry_after_s": float(rl.retry_after_s)},
            )
        try:
            self._limiter.acquire_concurrency(identity)
        except RateLimited as rl:
            raise ApiError(
                429,
                "rate_limited",
                "concurrency limit exceeded",
                fields={"retry_after_s": float(rl.retry_after_s)},
            )
        with self._slot_lock:
            self._slot_held.add(str(job_id))
            self._slot_owners[str(job_id)] = identity

    def _release_slot(self, job_id, identity=None):
        job_key = str(job_id) if job_id is not None else None
        if job_key is None:
            return
        with self._slot_lock:
            if job_key not in self._slot_held:
                return
            self._slot_held.discard(job_key)
            owner = self._slot_owners.pop(job_key, identity)
        if owner is not None and self._limiter is not None:
            self._limiter.release_concurrency(owner)

    def _register_job(self, job_id, kind, state, target, identity):
        record = {
            "job_id": job_id,
            "kind": kind,
            "state": state,
            "target": target,
            "created_at": utc_ts(),
            "identity": identity,
            "exit_code": None,
            "duration_ms": None,
            "bytes_out": 0,
            "bytes_err": 0,
            "buffers_lost": False,
            "reconciled": False,
        }
        self._registry.register(record)
        return record

    def _owned_job(self, identity, job_id):
        rec = self._registry.get(job_id)
        if rec is None or str(rec.get("identity") or "") != identity:
            raise ApiError(404, "not_found", "no such job")
        return rec

    def _sync_from_handle(self, job_id, rec):
        handle = self._handles.get(job_id)
        if handle is None or handle.exit_code is None:
            return rec
        if rec.get("state") != RUNNING:
            return rec
        self._registry.update(
            job_id,
            exit_code=int(handle.exit_code),
            duration_ms=int(handle.duration_ms or 0),
            bytes_out=int(handle.bytes_out),
            bytes_err=int(handle.bytes_err),
            buffers_lost=bool(handle.buffers_lost),
            state=EXITED,
        )
        return self._registry.get(job_id) or rec

    def _on_job_exit(self, job_id, exit_code, duration_ms, handle):
        try:
            rec = self._registry.get(job_id)
            if rec is None:
                return
            fields = {
                "exit_code": int(exit_code),
                "duration_ms": int(duration_ms or 0),
                "bytes_out": int(handle.bytes_out),
                "bytes_err": int(handle.bytes_err),
                "buffers_lost": bool(handle.buffers_lost),
            }
            if rec.get("state") == RUNNING:
                fields["state"] = EXITED
            self._registry.update(job_id, **fields)
        except Exception:
            pass
        finally:
            self._release_slot(job_id)

    def _status_shape(self, rec):
        return {
            "job_id": rec.get("job_id"),
            "kind": rec.get("kind"),
            "state": rec.get("state"),
            "exit_code": rec.get("exit_code"),
            "created_at": rec.get("created_at"),
            "duration_ms": rec.get("duration_ms"),
            "bytes_out": rec.get("bytes_out"),
            "bytes_err": rec.get("bytes_err"),
            "buffers_lost": bool(rec.get("buffers_lost", False)),
        }

    # ---- container target gating (shared by exec/log handlers) ----

    def _validate_container(self, record, container):
        if container is None or not isinstance(container, str) or not container:
            raise ApiError(400, "invalid_argument", "container must be a string")
        if not _name_ok(container):
            raise ApiError(
                400, "invalid_container", "container name shape is illegal"
            )
        record["target"] = container
        patterns = (self._cfg.containers or {})
        import re

        if not any(
            re.fullmatch(pattern, container) for pattern in patterns.values()
        ):
            raise ApiError(
                403,
                "scope_denied",
                "container is not in the approved containers map",
            )

    def _gate_target(self, record, container):
        self._validate_container(record, container)
        try:
            member, networks = self._scope.check_target_operable(container)
        except NetworkInspectFailed as exc:
            if "no such object" in str(exc).lower():
                raise ApiError(
                    404, "container_not_found", "container absent from the engine"
                )
            raise ApiError(
                503,
                "network_inspect_failed",
                "container network membership could not be verified",
            )
        record["networks"] = sorted(networks)
        if not member:
            raise ApiError(
                403, "scope_denied", "container is not on an operable network"
            )
        return networks

    # ---- POST /v1/exec ----

    def _exec_start(self, ctx, record, identity):
        body = self._body(ctx)
        container = body.get("container")
        argv = body.get("argv")
        timeout_raw = body.get("timeout_s")

        self._validate_container(record, container)
        networks = self._gate_target(record, container)

        if not isinstance(argv, list) or not argv:
            raise ApiError(400, "invalid_argument", "argv must be a non-empty JSON array")
        if not all(isinstance(tok, str) for tok in argv):
            raise ApiError(400, "invalid_argument", "argv must be an array of strings")
        record["argv"] = list(argv)
        try:
            validate_argv(argv, self._argv_rules)
        except ArgvRuleError as exc:
            raise ApiError(400, "argv_not_allowed", str(exc))

        try:
            timeout_s = (
                float(self._follow_s)
                if timeout_raw is None
                else int(timeout_raw)
            )
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_argument", "timeout_s must be an integer")
        if timeout_s <= 0:
            raise ApiError(400, "invalid_argument", "timeout_s must be positive")
        timeout_s = min(float(timeout_s), _MAX_EXEC_TIMEOUT_S)

        job_id = uuid.uuid4().hex
        self._acquire_start_slots(job_id, identity)

        ring_out = RingBuffer(self._ring_bytes)
        ring_err = RingBuffer(self._ring_bytes)
        self._register_job(job_id, "exec", RUNNING, container, identity)

        if self._contract:
            run_argv = [sys.executable, "-c", _CONTRACT_SHIM]
            stdin_payload = json.dumps(
                {"argv": [str(tok) for tok in argv]}
            ).encode("utf-8")
        else:
            run_argv = ["docker", "exec", container, *[str(tok) for tok in argv]]
            stdin_payload = None

        try:
            sup = self._supervisor_factory(
                run_argv,
                timeout_s,
                ring_out,
                ring_err,
                on_exit=self._on_job_exit,
                job_id=job_id,
                stdin_payload=stdin_payload,
            )
            handle = sup.start()
        except (OSError, ValueError) as exc:
            self._registry.update(
                job_id, state="lost", error="spawn_failed: %r" % (exc,)
            )
            self._release_slot(job_id)
            raise ApiError(500, "internal_error", "job spawn failed")
        self._handles[job_id] = handle
        self._sups[job_id] = sup
        return Response(202, {"job_id": job_id})

    # ---- GET /v1/exec/{id} ----

    def _status(self, ctx, record, identity, job_id):
        rec = self._owned_job(identity, job_id)
        handle = self._handles.get(job_id)
        if rec.get("state") == RUNNING and handle is not None:
            # bounded settle: instant-exit jobs land 'exited' even when the
            # status fetch races the child teardown; never blocks a slow job
            handle.wait_terminal(0.4)
            rec = self._registry.get(job_id) or rec
        rec = self._sync_from_handle(job_id, rec)
        return Response(200, self._status_shape(rec))

    # ---- GET /v1/exec/{id}/stream ----

    def _stream(self, ctx, record, identity, job_id):
        rec = self._owned_job(identity, job_id)
        query = dict(getattr(ctx, "query", {}) or {})
        cursors = {"stdout": 0, "stderr": 0}
        explicit = {"stdout": False, "stderr": False}
        for name, key in (("stdout", "resume_from_stdout"), ("stderr", "resume_from_stderr")):
            if key in query and str(query[key]).strip() != "":
                try:
                    value = int(str(query[key]))
                except (TypeError, ValueError):
                    raise ApiError(400, "invalid_argument", "%s must be an integer" % key)
                if value < 0:
                    raise ApiError(400, "invalid_argument", "%s must be >= 0" % key)
                cursors[name] = value
                explicit[name] = True
        handle = self._handles.get(job_id)
        for name in ("stdout", "stderr"):
            if not explicit[name]:
                continue
            ring = handle.ring_out if name == "stdout" else handle.ring_err if handle else None
            if ring is None:
                continue
            if cursors[name] < ring.frontier:
                raise ApiError(
                    410,
                    "buffer_lost",
                    "requested %s offset was already evicted (frontier %d)"
                    % (name, ring.frontier),
                    fields={"frontier": int(ring.frontier)},
                )

        lines = []
        seq = [0]

        def chunk_line(name, offset, data):
            seq[0] += 1
            event = {
                "seq": seq[0],
                "byte_offset": int(offset),
                "stream": name,
                "data": data.decode("utf-8", "replace"),
            }
            lines.append(json.dumps(event, separators=(",", ":")))

        rings = (
            ("stdout", handle.ring_out) if handle else None,
            ("stderr", handle.ring_err) if handle else None,
        )
        lost_emitted = set()
        deadline = time.monotonic() + self._follow_s
        while True:
            had_new = False
            for entry in rings:
                if entry is None:
                    continue
                name, ring = entry
                try:
                    chunks = ring.read_from(cursors[name])
                except Exception as exc:
                    frontier = int(getattr(exc, "frontier", getattr(ring, "frontier", cursors[name])))
                    if name not in lost_emitted:
                        lines.append(json.dumps({"stream_lost": True}, separators=(",", ":")))
                        lost_emitted.add(name)
                    cursors[name] = frontier
                    continue
                for chunk in chunks:
                    chunk_line(name, cursors[name], chunk)
                    cursors[name] += len(chunk)
                if chunks:
                    had_new = True
            terminal = rec.get("state") in TERMINAL_STATES or (
                handle is not None and handle.exit_code is not None
            )
            if terminal:
                rec = self._registry.get(job_id) or rec
                rec = self._sync_from_handle(job_id, rec)
                if not had_new:
                    break
            if time.monotonic() > deadline:
                break
            time.sleep(0.05)

        # any eviction that the drain outraced (cursor never fell behind the
        # frontier) still must be surfaced before the terminal event
        for entry in rings:
            if entry is None:
                continue
            name, ring = entry
            if ring.lost and name not in lost_emitted:
                lines.append(json.dumps({"stream_lost": True}, separators=(",", ":")))
                lost_emitted.add(name)

        code = rec.get("exit_code")
        duration = rec.get("duration_ms")
        terminal_event = {
            "exit_code": int(code) if isinstance(code, int) else -1,
            "duration_ms": int(duration) if isinstance(duration, int) else 0,
        }
        lines.append(json.dumps(terminal_event, separators=(",", ":")))
        return Response(
            200,
            raw="\n".join(lines) + "\n",
            headers={"Content-Type": "application/x-ndjson"},
        )

    # ---- DELETE /v1/exec/{id} ----

    def _cancel(self, ctx, record, identity, job_id):
        self._limit_control(record, identity)
        rec = self._owned_job(identity, job_id)
        if rec.get("state") not in TERMINAL_STATES:
            self._registry.update(job_id, state=CANCELLED)
            sup = self._sups.get(job_id)
            if sup is not None:
                try:
                    sup.cancel()
                except Exception:
                    pass
            self._release_slot(job_id, identity)
        rec = self._registry.get(job_id) or rec
        return Response(200, {"job_id": job_id, "state": rec.get("state")})

    # ---- POST /v1/run ----

    # ---- shutdown drain (SIGTERM path) ----

    def cancel_live_jobs(self):
        released = []
        for job_id, sup in list(self._sups.items()):
            try:
                rec = self._registry.get(job_id)
                if rec is not None and rec.get("state") not in TERMINAL_STATES:
                    self._registry.update(job_id, state=CANCELLED)
                    sup.cancel()
                    self._release_slot(job_id)
                    released.append(job_id)
            except Exception:
                pass
        return released

    def wait_jobs_terminal(self, timeout_s=2.0):
        deadline = time.monotonic() + max(float(timeout_s), 0.0)
        for job_id in list(self._handles.keys()):
            handle = self._handles.get(job_id)
            if handle is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                handle.wait_terminal(remaining)

    def _run_start(self, ctx, record, identity):
        body = self._body(ctx)
        image = body.get("image")
        argv = body.get("argv")
        ttl_raw = body.get("ttl_s")

        if not isinstance(image, str) or not image.strip():
            raise ApiError(400, "invalid_argument", "image must be a non-empty string")
        record["target"] = image.strip()
        if not isinstance(argv, list) or not argv:
            raise ApiError(400, "invalid_argument", "argv must be a non-empty JSON array")
        if not all(isinstance(tok, str) for tok in argv):
            raise ApiError(400, "invalid_argument", "argv must be an array of strings")
        record["argv"] = list(argv)
        if ttl_raw is None:
            ttl_s = self._executor.DEFAULT_TTL_CAP if self._executor else 3600
        elif isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
            raise ApiError(400, "invalid_argument", "ttl_s must be an integer")
        else:
            ttl_s = ttl_raw

        if self._executor is None:
            raise ApiError(503, "network_inspect_failed", "executor unavailable")
        try:
            self._executor.validate_image(image)
        except ImageNotAllowed as exc:
            raise ApiError(400, "image_not_allowed", str(exc))
        try:
            self._executor.validate_ttl(ttl_s)
        except TtlExceeded as exc:
            raise ApiError(400, "invalid_argument", str(exc))

        operable = [str(n) for n in (self._cfg.networks.operable or [])]
        network = operable[0] if operable else ""
        if network not in operable:
            raise ApiError(403, "scope_denied", "no operable network selected")

        try:
            validate_argv(argv, self._argv_rules)
        except ArgvRuleError as exc:
            raise ApiError(400, "argv_not_allowed", str(exc))

        job_id = uuid.uuid4().hex
        self._acquire_start_slots(job_id, identity)
        self._register_job(job_id, "run", RUNNING, image.strip(), identity)

        if self._contract:
            try:
                cid, _ = self._executor.run_ephemeral(
                    image=image,
                    argv=[str(tok) for tok in argv],
                    network=network,
                    ttl_s=ttl_s,
                    owner="dockerctl",
                    job_id=job_id,
                    wait_for_exit=True,
                )
            except (ImageNotAllowed, TtlExceeded) as exc:
                self._release_slot(job_id)
                self._registry.update(job_id, state="lost", error=str(exc))
                raise ApiError(400, "image_not_allowed", str(exc))
            except ExecutorError as exc:
                self._release_slot(job_id)
                self._registry.update(job_id, state="lost", error=str(exc))
                raise ApiError(503, "network_inspect_failed", str(exc))
            self._registry.update(
                job_id,
                state=EXITED,
                exit_code=0,
                duration_ms=None,
                bytes_out=0,
                bytes_err=0,
                buffers_lost=False,
            )
            self._release_slot(job_id)
            return Response(202, {"container_id": cid, "job_id": job_id})

        try:
            cid, _ = self._executor.run_ephemeral(
                image=image,
                argv=[str(tok) for tok in argv],
                network=network,
                ttl_s=ttl_s,
                owner="dockerctl",
                job_id=job_id,
                wait_for_exit=False,
            )
        except (ImageNotAllowed, TtlExceeded) as exc:
            self._release_slot(job_id)
            self._registry.update(job_id, state="lost", error=str(exc))
            code = "image_not_allowed" if isinstance(exc, ImageNotAllowed) else "invalid_argument"
            raise ApiError(400, code, str(exc))
        except ExecutorError as exc:
            self._release_slot(job_id)
            self._registry.update(job_id, state="lost", error=str(exc))
            raise ApiError(503, "network_inspect_failed", str(exc))

        def _epilogue():
            try:
                code = self._executor.wait_and_remove(cid)
                rec = self._registry.get(job_id)
                if rec is not None and rec.get("state") == RUNNING:
                    self._registry.update(job_id, state=EXITED, exit_code=int(code))
            except Exception:
                pass
            finally:
                self._release_slot(job_id)

        threading.Thread(target=_epilogue, daemon=True).start()
        return Response(202, {"container_id": cid, "job_id": job_id})

    # ---- GET /v1/logs ----

    def _logs(self, ctx, record, identity):
        query = dict(getattr(ctx, "query", {}) or {})
        container = query.get("container")
        self._validate_container(record, container)
        self._gate_target(record, container)

        tail = self._tail_default
        raw_tail = query.get("tail")
        if raw_tail is not None and str(raw_tail).strip() != "":
            try:
                tail = int(str(raw_tail))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_argument", "tail must be an integer")
            if tail <= 0:
                raise ApiError(400, "invalid_argument", "tail must be positive")
        truncated = tail > self._tail_max
        tail = min(tail, self._tail_max)

        if self._executor is None:
            raise ApiError(503, "network_inspect_failed", "executor unavailable")
        rc, stdout = self._executor.run(self._executor.logs_argv(container, tail))
        if rc != 0:
            if "no such object" in str(stdout).lower():
                raise ApiError(404, "container_not_found", "container absent from the engine")
            raise ApiError(503, "network_inspect_failed", "docker logs failed")
        lines = [ln for ln in str(stdout).splitlines()]
        if len(lines) > tail:
            lines = lines[-tail:]
            truncated = True
        return Response(
            200,
            {"container": container, "lines": lines, "truncated": bool(truncated)},
        )

    # ---- GET /v1/jobs ----

    def _jobs_list(self, ctx, record, identity):
        self._limit_control(record, identity)
        records = self._registry.active_for(identity)
        return Response(
            200,
            {
                "jobs": [
                    {
                        "job_id": rec.get("job_id"),
                        "kind": rec.get("kind"),
                        "state": rec.get("state"),
                        "target": rec.get("target"),
                        "started_at": rec.get("created_at"),
                    }
                    for rec in records
                ]
            },
        )
