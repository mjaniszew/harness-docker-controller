"""v1 API handlers: exec/run/logs/jobs + streams (stdlib only)."""

import datetime
import hashlib
import json
import os
import math
import re
import threading
import time
import uuid

from .audit import utc_ts
from .config import ArgvRuleError, ArgvRules, validate_argv
from .executor import (
    ExecutorError,
    ImageNotAllowed,
    RunStartFailed,
    ScopeDenied,
    TtlExceeded,
)
from .jobs import (
    CANCELLED,
    EXITED,
    FAILED,
    JobSupervisor,
    RingBuffer,
    RUNNING,
    TERMINAL_STATES,
)
from .middleware import RateLimited, Response
from .networkscope import NetworkInspectFailed

_CONTAINER_NAME_RE = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_MAX_EXEC_TIMEOUT_S = 3600.0
_TERMINAL_RETENTION_S = 300.0
_STREAM_TIMEOUT_MARKER = json.dumps(
    {"event": "end", "reason": "timeout"}, separators=(",", ":")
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


# Task 02 (RV-18): dockerctl-owned run containers + /v1/run input bounds.
_OWNED_RUN_RE = r"dockerctl-(?:run-[0-9a-f]{8}|sbx-[a-z0-9][a-z0-9-]{0,23})"
_OWNER_LABEL = "dockerctl.owner"
_OWNER_VALUE = "dockerctl"
_ENV_KEY_RE = r"[A-Za-z_][A-Za-z0-9_]{0,63}"
_ENV_MAX_KEYS = 32
_ENV_MAX_BYTES = 8192
_WORKDIR_MAX = 256


class _RunHandle:
    """Job handle for /v1/run: the container's captured stdout/stderr land in
    the same RingBuffers exec uses, so GET /v1/exec/{id}/stream and
    status work unchanged. Output is fed once the container exits (or on
    TTL expiry / cancel) - captured via docker logs before rm -f."""

    def __init__(self, cap_bytes):
        self.ring_out = RingBuffer(cap_bytes)
        self.ring_err = RingBuffer(cap_bytes)
        self.exit_code = None
        self.duration_ms = None
        self.bytes_out = 0
        self.bytes_err = 0
        self._t0 = time.monotonic()
        self._done = threading.Event()
        self._fed = False
        self._lock = threading.Lock()

    @property
    def buffers_lost(self):
        return bool(self.ring_out.lost or self.ring_err.lost)

    def feed(self, stdout, stderr):
        """Write captured output once (later duplicate captures are ignored)."""
        with self._lock:
            if self._fed:
                return
            self._fed = True
            out = str(stdout or "").encode("utf-8", "replace")
            err = str(stderr or "").encode("utf-8", "replace")
            if out:
                self.ring_out.write(out)
                self.bytes_out += len(out)
            if err:
                self.ring_err.write(err)
                self.bytes_err += len(err)

    def append(self, text, stream="stdout"):
        """Incremental progress output (self-update job log lines)."""
        data = str(text).encode("utf-8", "replace")
        if not data:
            return
        with self._lock:
            if stream == "stderr":
                self.ring_err.write(data)
                self.bytes_err += len(data)
            else:
                self.ring_out.write(data)
                self.bytes_out += len(data)

    def finish(self, exit_code=None):
        self.duration_ms = int((time.monotonic() - self._t0) * 1000)
        if exit_code is not None:
            self.exit_code = int(exit_code)
        self._done.set()

    def wait_terminal(self, timeout=None):
        return self._done.wait(timeout)


class _GuardedStream:
    """Iterator wrapper that ALWAYS runs `release` exactly once - when the
    stream is exhausted, closed, or garbage-collected unstarted (task 06:
    max_streams slots can never leak)."""

    def __init__(self, gen, release):
        self._gen = gen
        self._release = release
        self._done = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._gen)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._done:
            return
        self._done = True
        try:
            self._gen.close()
        finally:
            self._release()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _parse_run_env(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "invalid_argument", "env must be an object of string values")
    if len(raw) > _ENV_MAX_KEYS:
        raise ApiError(400, "invalid_argument", "env has more than %d keys" % _ENV_MAX_KEYS)
    total = 0
    for key, value in raw.items():
        if not isinstance(key, str) or not re.fullmatch(_ENV_KEY_RE, key):
            raise ApiError(400, "invalid_argument", "env key %r is not a valid name" % (key,))
        if not isinstance(value, str) or "\x00" in value:
            raise ApiError(400, "invalid_argument", "env value for %s must be a string" % key)
        total += len(key) + len(value.encode("utf-8")) + 1
    if total > _ENV_MAX_BYTES:
        raise ApiError(400, "invalid_argument", "env exceeds %d bytes" % _ENV_MAX_BYTES)
    return dict(raw)


def _parse_run_workdir(raw):
    if raw is None:
        return None
    if (not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw
            or len(raw) > _WORKDIR_MAX):
        raise ApiError(400, "invalid_argument",
                       "workdir must be an absolute path (<= %d chars)" % _WORKDIR_MAX)
    return raw


def _name_ok(container):
    if not isinstance(container, str) or not container:
        return False
    return re.fullmatch(_CONTAINER_NAME_RE, container) is not None


from .api_compose_confirm import ApiComposeConfirm  # noqa: E402  (P3 mixin)
from .api_containers import ApiContainers  # noqa: E402  (task 03 mixin)

class Api(ApiContainers, ApiComposeConfirm):
    """Dispatches /v1/* after the middleware gate/auth; all errors shaped."""

    _ring_cls = RingBuffer      # mixin access


    def __init__(self, cfg, scope, audit, registry, supervisor_factory=None,
                 limiter=None, executor=None, reconciler=None, contract=False,
                 argv_rules=None, adoption_slots=None):
        self._cfg = cfg
        self._scope = scope
        self._audit = audit
        self._registry = registry
        self._supervisor_factory = supervisor_factory or JobSupervisor
        self._limiter = limiter
        self._executor = executor
        self._reconciler = reconciler
        # `contract` (historical name) now ONLY means: run /v1/run epilogues
        # synchronously, for deterministic tests. It changes no argv and
        # enables no fake (task 08, RV-20).
        self._contract = bool(contract)
        self._idem = {}
        self._idem_lock = threading.Lock()
        self._adoption_slots = adoption_slots
        self._argv_rules = argv_rules if argv_rules is not None else getattr(
            cfg, "argv_rules", None
        )
        if self._argv_rules is None:
            self._argv_rules = ArgvRules()
        self._ring_bytes = int(getattr(cfg.limits, "ring_buffer_bytes", 5242880))
        self._follow_s = float(getattr(cfg.limits, "follow_timeout_s", 60))
        self._tail_default = int(getattr(cfg.limits, "logs_tail_default", 200))
        self._tail_max = int(getattr(cfg.limits, "logs_tail_max", 1000))
        self._total_bytes = int(
            getattr(cfg.limits, "total_buffered_bytes", 33554432)
        )
        self._handles = {}     # job_id -> JobHandle
        self._sups = {}        # job_id -> JobSupervisor
        self._gate = None      # P3: IntentStore (lazy per state_dir)
        self._slot_lock = threading.Lock()
        self._slot_held = set()
        self._slot_owners = {}
        self._mem_lock = threading.Lock()
        self._bytes_held = 0   # worst-case buffered-byte estimate of live jobs
        self._mem_live = {}    # job_id -> held estimate (exactly-once release)

    # ---- plumbing ----

    @property
    def registry(self):
        return self._registry

    # ---- task 04 (RV-23): Idempotency-Key replay for mutating requests ----
    _IDEM_TTL_S = 600.0
    _IDEM_MAX = 4096
    _IDEM_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")

    def serve(self, ctx, record, identity):
        method = str(getattr(ctx, "method", "") or "").upper()
        key = (getattr(ctx, "headers", None) or {}).get("idempotency-key")
        if key is None or method not in ("POST", "DELETE"):
            return self._serve_once(ctx, record, identity)
        if not self._IDEM_KEY_RE.fullmatch(str(key)):
            record["outcome"] = record["error_code"] = "invalid_argument"
            return Response(400, {"error": {"code": "invalid_argument",
                                            "message": "Idempotency-Key must match [A-Za-z0-9._:-]{1,128}",
                                            "fields": {}}})
        fingerprint = hashlib.sha256(
            ("%s %s\n" % (method, getattr(ctx, "path", ""))).encode("utf-8")
            + (getattr(ctx, "body", None) or b"")).hexdigest()
        slot = (identity, str(key))
        with self._idem_lock:
            now = time.monotonic()
            for k in [k for k, v in self._idem.items() if v["expires"] <= now]:
                del self._idem[k]
            entry = self._idem.get(slot)
            if entry is not None:
                if entry["fingerprint"] != fingerprint:
                    reason = "different_request"
                elif entry["state"] == "pending":
                    reason = "in_flight"
                else:
                    record["outcome"] = "ok"
                    record["idempotent_replay"] = True
                    return Response(entry["status"], json.loads(entry["json"]),
                                    headers=dict(entry["headers"], **{"Idempotent-Replay": "true"}))
                record["outcome"] = record["error_code"] = "idempotency_conflict"
                return Response(409, {"error": {
                    "code": "idempotency_conflict",
                    "message": "Idempotency-Key already used for a different or in-flight request",
                    "fields": {"reason": reason}}})
            if len(self._idem) >= self._IDEM_MAX:
                oldest = min(self._idem, key=lambda k: self._idem[k]["expires"])
                del self._idem[oldest]
            self._idem[slot] = {"state": "pending", "fingerprint": fingerprint,
                                "expires": now + self._IDEM_TTL_S}
        resp = None
        try:
            resp = self._serve_once(ctx, record, identity)
            return resp
        finally:
            with self._idem_lock:
                if resp is not None and 200 <= resp.status < 300 and resp.json is not None:
                    # only side-effecting (2xx) responses are replayed
                    self._idem[slot] = {"state": "done", "fingerprint": fingerprint,
                                        "status": resp.status, "json": json.dumps(resp.json),
                                        "headers": dict(resp.headers or {}),
                                        "expires": time.monotonic() + self._IDEM_TTL_S}
                else:
                    self._idem.pop(slot, None)

    def _serve_once(self, ctx, record, identity):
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
        if len(parts) == 2 and parts == ["v1", "compose"] and method == "POST":
            return self._compose(ctx, record, identity)
        if len(parts) == 2 and parts == ["v1", "confirm"] and method == "POST":
            return self._confirm(ctx, record, identity)
        if parts[:2] in (["v1", "containers"], ["v1", "self"]):
            resp = self._containers_dispatch(ctx, record, identity, parts, method)
            if resp is not None:
                return resp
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
                fields={"retry_after_s": int(math.ceil(float(rl.retry_after_s)))},
                audit={"outcome": "rate_limited"},
            )

    def _acquire_start_slots(self, job_id, identity):
        """exec-start burst bucket + one concurrency slot (raise-fast 429s).

        Adopted RUNNING containers occupy anonymous slots in the shared
        AdoptionSlots counter — they shrink the GLOBAL budget before the
        per-identity concurrency acquire (the limiter's per-identity
        counters stay untouched).
        """
        if self._limiter is None:
            return
        try:
            self._limiter.acquire_start(identity)
        except RateLimited as rl:
            raise ApiError(
                429,
                "rate_limited",
                "exec start rate limit exceeded",
                fields={"retry_after_s": int(math.ceil(float(rl.retry_after_s)))},
            )
        held = self._limiter.held_concurrency(identity)
        adopted = self._adoption_slots.count if self._adoption_slots else 0
        cap = int(getattr(self._cfg.limits, "concurrent_execs", 4))
        if cap and held + adopted >= cap:
            raise ApiError(
                429,
                "rate_limited",
                "concurrency limit exceeded",
                fields={"retry_after_s": int(math.ceil(self._limiter.WINDOW_S))},
            )
        try:
            self._limiter.acquire_concurrency(identity)
        except RateLimited as rl:
            raise ApiError(
                429,
                "rate_limited",
                "concurrency limit exceeded",
                fields={"retry_after_s": int(math.ceil(float(rl.retry_after_s)))},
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

    # ---- memory-bounds accounting (item 8) ----

    def _memory_bound(self):
        """Effective byte-ceil for admission.

        Normally total_buffered_bytes. When a limiter is wired, the bound is
        relaxed to max(total, concurrent_execs x (2 x ring_buffer_bytes)):
        the per-job estimate is the ring PAIR's worst case, and the config's
        own concurrency cap already bounds how many of those can be live —
        the limiter stays the binding constraint (a 5 MiB ring fixture with
        a 32 MiB total would otherwise 503 row-29's 4th concurrent exec
        before the pinned 429 surface).
        """
        if self._limiter is not None:
            cap = int(getattr(self._cfg.limits, "concurrent_execs", 4))
            if cap:
                return max(self._total_bytes, cap * 2 * self._ring_bytes)
        return self._total_bytes

    def _memory_admission(self, estimate):
        """503 daemon_busy when the live worst-case buffered-byte estimate
        exceeds the bound (only exec jobs allocate rings)."""
        bound = self._memory_bound()
        with self._mem_lock:
            if self._bytes_held + estimate > bound:
                return False
        return True

    def _acquire_stream_slot(self):
        """[limits] max_streams concurrent streams (task 06, RV-22)."""
        if getattr(self, "_stream_slots", None) is None:
            cap = int(getattr(self._cfg.limits, "max_streams", 16) or 16)
            self._stream_slots = threading.BoundedSemaphore(cap)
        if not self._stream_slots.acquire(blocking=False):
            raise ApiError(429, "too_many_streams",
                           "too many concurrent streams; retry when one finishes")
        released = [False]
        slots = self._stream_slots

        def release():
            if not released[0]:
                released[0] = True
                slots.release()

        return release

    def _hold_bytes(self, job_id, estimate):
        with self._mem_lock:
            self._mem_live[job_id] = int(estimate)
            self._bytes_held += int(estimate)

    def _release_bytes(self, job_id):
        """Exactly-once decrement when a job goes terminal (its exit path)."""
        with self._mem_lock:
            estimate = self._mem_live.pop(job_id, None)
            if estimate is not None:
                self._bytes_held -= int(estimate)

    # ---- terminal-job pruning (item 8.2) ----

    def _prune_terminal_jobs(self):
        """Drop handles/sups whose jobs have been terminal beyond retention
        and prune the registry's terminal rows; runs on /v1/jobs + exec-start
        (a cheap bounded walk; no thread)."""
        for job_id in list(self._handles):
            rec = self._registry.get(job_id)
            if rec is None or rec.get("state") not in TERMINAL_STATES:
                continue
            raw = rec.get("terminal_at")
            if not raw:
                continue  # conservative: foreign rows with no stamp stay
            try:
                flipped = datetime.datetime.fromisoformat(str(raw))
            except ValueError:
                continue
            if flipped.tzinfo is None:
                flipped = flipped.replace(tzinfo=datetime.timezone.utc)
            cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                seconds=_TERMINAL_RETENTION_S
            )
            if flipped < cutoff:
                self._handles.pop(job_id, None)
                self._sups.pop(job_id, None)
        try:
            self._registry.prune_terminal(_TERMINAL_RETENTION_S)
        except Exception:
            pass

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
            "container_id": None,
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
            self._release_bytes(job_id)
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
        if not any(
            re.fullmatch(pattern, container) for pattern in patterns.values()
        ):
            if self._owned_run_container(container):
                record["owned"] = True
                return
            raise ApiError(
                403,
                "scope_denied",
                "container is not in the approved containers map",
                fields={"cause": "allowlist"},
            )

    def _owned_run_container(self, container):
        """Task 02: a dockerctl-run-<8hex> container carrying the dockerctl
        owner label is addressable even without a [containers] pattern.
        Network membership is still enforced by _gate_target / the
        executor TOCTOU recheck."""
        if self._executor is None or not re.fullmatch(_OWNED_RUN_RE, container):
            return False
        try:
            labels = self._executor.inspect_labels(container)
        except Exception:
            return False
        return labels.get(_OWNER_LABEL) == _OWNER_VALUE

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
                403,
                "scope_denied",
                "container is not on an operable network",
                fields={"cause": "membership"},
            )
        return networks

    # ---- POST /v1/exec ----

    def _exec_start(self, ctx, record, identity):
        self._prune_terminal_jobs()
        body = self._body(ctx)
        container = body.get("container")
        argv = body.get("argv")
        timeout_raw = body.get("timeout_s")

        networks = self._gate_target(record, container)  # validates once (RV-25)

        if not isinstance(argv, list) or not argv:
            raise ApiError(400, "invalid_argument", "argv must be a non-empty JSON array")
        if not all(isinstance(tok, str) for tok in argv):
            raise ApiError(400, "invalid_argument", "argv must be an array of strings")
        record["argv"] = list(argv)
        try:
            validate_argv(argv, self._argv_rules)
        except ArgvRuleError as exc:
            raise ApiError(400, "argv_not_allowed", str(exc))

        if isinstance(timeout_raw, bool):
            # row-41 nit: bools are not integers here (int(True) would
            # otherwise masquerade as timeout_s=1)
            raise ApiError(400, "invalid_argument", "timeout_s must be an integer")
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

        # TOCTOU re-check inside the single Executor seam (item 6): deny
        # happens BEFORE the exec argv is recorded into executor.calls and
        # BEFORE any slot acquisition (a denial can never leak a slot). The
        # precheck maps exactly like _gate_target.
        if self._executor is not None:
            try:
                self._executor.precheck_exec(container, argv)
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
            except ScopeDenied:
                raise ApiError(
                    403,
                    "scope_denied",
                    "container is not on an operable network",
                    fields={"cause": "membership"},
                )

        # memory-bounded admission (item 8): only exec jobs allocate the
        # two rings; the estimate is their WORST-CASE live bound. Checked
        # after the start-slot acquire so the limiter's pinned 429 stays
        # the binding rejection on a saturated daemon; on failure the
        # freshly acquired slot is released again.
        estimate = 2 * self._ring_bytes
        job_id = uuid.uuid4().hex
        self._acquire_start_slots(job_id, identity)
        if not self._memory_admission(estimate):
            self._release_slot(job_id, identity)
            raise ApiError(
                503,
                "daemon_busy",
                "memory bound exceeded",
            )

        ring_out = RingBuffer(self._ring_bytes)
        ring_err = RingBuffer(self._ring_bytes)
        self._register_job(job_id, "exec", RUNNING, container, identity)

        # always the real argv; tests substitute behaviour through an
        # injected supervisor_factory (task 08: no contract branch here)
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
        self._hold_bytes(job_id, estimate)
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
            # item 7.1 precedence fix: with handle None the rings lookup
            # degrades to None for BOTH names (never dereferences None)
            ring = (handle.ring_out if name == "stdout" else handle.ring_err) if handle else None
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

        # task 06 (RV-22): an incremental generator, written chunked by the
        # handler; event shapes unchanged. Bounded by [limits] max_streams.
        slot_release = self._acquire_stream_slot()

        def _events(rec):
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
                while lines:
                    yield lines.pop(0) + "\n"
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

            # Fabricated-terminal fix (item 7.2): the last line is the pinned
            # deadline marker when the loop ended without a real exit code to
            # report; a real terminal event is emitted ONLY for a terminal job
            # whose registry exit_code is an int (sync_from_handle). Never a
            # fabricated exit_code -1.
            rec = self._registry.get(job_id) or rec
            real_terminal = bool(
                rec.get("state") in TERMINAL_STATES
                or (handle is not None and handle.exit_code is not None)
            )
            if real_terminal:
                rec = self._sync_from_handle(job_id, rec)
                code = rec.get("exit_code")
            else:
                code = None
            if real_terminal and isinstance(code, int):
                duration = rec.get("duration_ms")
                terminal_event = {
                    "exit_code": int(code),
                    "duration_ms": int(duration) if isinstance(duration, int) else 0,
                }
                lines.append(json.dumps(terminal_event, separators=(",", ":")))
            else:
                lines.append(_STREAM_TIMEOUT_MARKER)
            while lines:
                yield lines.pop(0) + "\n"

        return Response(
            200,
            stream=_GuardedStream(_events(rec), slot_release),
            headers={"Content-Type": "application/x-ndjson"},
        )

    # ---- DELETE /v1/exec/{id} ----

    def _cancel(self, ctx, record, identity, job_id):
        self._limit_control(record, identity)
        rec = self._owned_job(identity, job_id)
        if rec.get("state") not in TERMINAL_STATES:
            # run-kind jobs own an engine container: remove it through the
            # executor seam (recorded rm -f) before flipping the state
            # (M2); a removal failure must never fail the cancel itself.
            if rec.get("kind") == "run" and rec.get("container_id"):
                if self._executor is not None:
                    handle = self._handles.get(job_id)
                    if isinstance(handle, _RunHandle):
                        out, err = self._executor.capture_logs(
                            rec.get("container_id"), tail=self._run_logs_tail())
                        handle.feed(out, err)
                        handle.finish(None)
                    try:
                        self._executor.remove(rec.get("container_id"))
                    except Exception:
                        pass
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

    # ---- task 09: validated workspace bind for runs/sandboxes ----

    WORKSPACE_TARGET = "/workspace"

    def _resolve_workspace(self, body):
        """body {workspace, workspace_readonly} -> [(host_path, '/workspace', ro)]
        or None. The agent names a path as IT sees it (under
        [sandbox] workspace_container_root, or relative to it); the daemon
        maps it to [sandbox] workspace_root on the host and refuses escapes,
        symlinks out of the root and forbidden paths."""
        from .compose_scope import path_is_forbidden

        ws = body.get("workspace")
        readonly = body.get("workspace_readonly", False)
        if ws is None:
            return None
        if (not isinstance(ws, str) or not ws.strip() or any(c in ws for c in ",\n\x00")):
            raise ApiError(400, "invalid_argument",
                           "workspace must be a path without ',', newlines or NUL")
        if not isinstance(readonly, bool):
            raise ApiError(400, "invalid_argument", "workspace_readonly must be a boolean")
        sandbox = getattr(self._cfg, "sandbox", None)
        root = str(getattr(sandbox, "workspace_root", "") or "")
        view = str(getattr(sandbox, "workspace_container_root", "") or "")

        def deny(msg):
            raise ApiError(403, "scope_denied", msg, fields={"key": "workspace"})

        if not root:
            deny("no [sandbox] workspace_root is configured on the daemon")
        if os.path.isabs(ws):
            if not view:
                deny("absolute workspace paths need [sandbox] workspace_container_root")
            rel = os.path.relpath(os.path.normpath(ws), view)
        else:
            rel = os.path.normpath(ws)
        if rel == ".." or rel.startswith("../") or os.path.isabs(rel):
            deny("workspace %r is outside the shared workspace root" % ws)
        real = os.path.realpath(os.path.join(root, rel))
        real_root = os.path.realpath(root)
        if not (real == real_root or real.startswith(real_root.rstrip("/") + "/")) \
                or path_is_forbidden(real):
            deny("workspace %r resolves outside the shared workspace root" % ws)
        if not os.path.isdir(real):
            raise ApiError(400, "invalid_argument",
                           "workspace %r does not exist (as seen by the daemon)" % ws)
        return [(real, self.WORKSPACE_TARGET, readonly)]

    def _run_logs_tail(self):
        return int(getattr(self._cfg.limits, "logs_tail_max", 1000) or 1000)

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
            ttl_s = int(getattr(self._cfg.limits, "run_default_ttl_s", 600))
        elif isinstance(ttl_raw, bool) or not isinstance(ttl_raw, int):
            raise ApiError(400, "invalid_argument", "ttl_s must be an integer")
        else:
            ttl_s = ttl_raw
        env = _parse_run_env(body.get("env"))
        workdir = _parse_run_workdir(body.get("workdir"))
        mounts = self._resolve_workspace(body)
        if mounts and not workdir:
            workdir = self.WORKSPACE_TARGET

        # Network (task 02, RV-18): optional body field, must be one of the
        # [networks] operable networks; default operable[0]. Anything else
        # (host, bridge, default, a foreign network) is REJECTED.
        operable = [str(n) for n in (self._cfg.networks.operable or [])]
        requested = body.get("network")
        if requested is None:
            network = operable[0] if operable else ""
        elif isinstance(requested, str):
            network = requested
        else:
            raise ApiError(400, "invalid_argument", "network must be a string")
        if network not in operable:
            raise ApiError(403, "scope_denied", "network is not an operable network",
                           fields={"cause": "network"})
        record["networks"] = [network]

        if self._executor is None:
            raise ApiError(503, "run_unavailable", "executor unavailable")
        try:
            self._executor.validate_image(image)
        except ImageNotAllowed as exc:
            raise ApiError(400, "image_not_allowed", str(exc))
        try:
            self._executor.validate_ttl(ttl_s)
        except TtlExceeded as exc:
            raise ApiError(400, "invalid_argument", str(exc))
        try:
            validate_argv(argv, self._argv_rules)
        except ArgvRuleError as exc:
            raise ApiError(400, "argv_not_allowed", str(exc))

        estimate = 2 * self._ring_bytes
        job_id = uuid.uuid4().hex
        self._acquire_start_slots(job_id, identity)
        if not self._memory_admission(estimate):
            self._release_slot(job_id, identity)
            raise ApiError(503, "daemon_busy", "memory bound exceeded")
        self._register_job(job_id, "run", RUNNING, image.strip(), identity)
        handle = _RunHandle(self._ring_bytes)
        self._handles[job_id] = handle
        self._hold_bytes(job_id, estimate)
        container = self._executor.run_container_name(job_id)
        logs_tail = self._run_logs_tail()

        def _fail(state, code, exc):
            handle.finish(None)
            self._release_bytes(job_id)
            self._release_slot(job_id)
            self._registry.update(job_id, state=state, error=str(exc), error_code=code)

        try:
            cid, _ = self._executor.run_ephemeral(
                image=image,
                argv=[str(tok) for tok in argv],
                network=network,
                ttl_s=ttl_s,
                owner=_OWNER_VALUE,
                job_id=job_id,
                wait_for_exit=False,
                limits=getattr(self._cfg, "run", None),
                env=env,
                workdir=workdir,
                mounts=mounts,
            )
        except ImageNotAllowed as exc:
            _fail("lost", "image_not_allowed", exc)
            raise ApiError(400, "image_not_allowed", str(exc))
        except TtlExceeded as exc:
            _fail("lost", "invalid_argument", exc)
            raise ApiError(400, "invalid_argument", str(exc))
        except RunStartFailed as exc:
            _fail(FAILED, "run_start_failed", exc)
            raise ApiError(503, "run_start_failed", str(exc))
        except ExecutorError as exc:
            _fail("lost", "run_create_failed", exc)
            raise ApiError(503, "run_create_failed", str(exc))
        self._registry.update(job_id, container_id=cid)
        accepted = Response(202, {
            "job_id": job_id, "container_id": cid, "container": container, "network": network,
        })

        def _epilogue():
            # INVARIANT (P2R2): the epilogue must NEVER overwrite a terminal
            # row (cancelled/exited/lost/reaped) - only a live RUNNING row
            # is updated; captured output is always fed (cancel feeds first).
            try:
                code = self._executor.wait_and_remove(
                    cid, ttl_s=ttl_s, on_output=handle.feed, logs_tail=logs_tail)
                handle.finish(code)
                cur = self._registry.get(job_id)
                if cur is not None and cur.get("state") == RUNNING:
                    self._registry.update(
                        job_id, state=EXITED, exit_code=int(code), container_id=cid,
                        duration_ms=int(handle.duration_ms or 0),
                        bytes_out=handle.bytes_out, bytes_err=handle.bytes_err,
                        buffers_lost=handle.buffers_lost,
                    )
                return None
            except TtlExceeded as exc:
                handle.finish(None)
                failure = ("lost", "run_ttl_expired", exc)
            except ExecutorError as exc:
                handle.finish(None)
                failure = ("lost", "run_failed", exc)
            except Exception as exc:  # pragma: no cover - defensive
                handle.finish(None)
                failure = ("lost", "run_failed", exc)
            finally:
                self._release_bytes(job_id)
                self._release_slot(job_id)
            try:
                cur = self._registry.get(job_id)
                if cur is not None and cur.get("state") == RUNNING:
                    self._registry.update(job_id, state=failure[0], error=str(failure[2]),
                                          error_code=failure[1])
            except Exception:
                pass
            return failure

        if self._contract:
            failure = _epilogue()
            if failure is not None and failure[1] == "run_ttl_expired":
                raise ApiError(503, "run_ttl_expired", str(failure[2]))
            return accepted
        threading.Thread(target=_epilogue, daemon=True).start()
        return accepted

    # ---- GET /v1/logs ----

    # task 06 (RV-14): follow polls at most every 0.5 s -> at most one
    # `docker logs` spawn per interval per follow request
    _LOGS_POLL_INTERVAL_S = 0.5
    _SINCE_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})$")
    _TS_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2}T\S+) (.*)$")

    @staticmethod
    def _new_lines(prev, cur):
        """Lines of `cur` not already emitted: drop the longest prefix of
        `cur` equal to a suffix of `prev` (sliding tail window)."""
        for k in range(min(len(prev), len(cur)), 0, -1):
            if prev[-k:] == cur[:k]:
                return cur[k:]
        return cur

    def _logs_argv(self, container, tail, since=None, timestamps=False):
        argv = list(self._executor.logs_argv(container, tail))
        extra = []
        if since:
            extra += ["--since", since]
        if timestamps:
            extra.append("--timestamps")
        return argv[:-1] + extra + argv[-1:] if extra else argv

    def _logs(self, ctx, record, identity):
        self._limit_control(record, identity)  # task 06 (RV-14): metered
        query = dict(getattr(ctx, "query", {}) or {})
        container = query.get("container")
        self._gate_target(record, container)  # validates once (RV-25)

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
        since = None
        raw_since = query.get("since")
        if raw_since not in (None, ""):
            raw_since = str(raw_since).strip()
            if raw_since.isdigit():
                since = "%ss" % int(raw_since)
            elif self._SINCE_RFC3339.match(raw_since):
                since = raw_since
            else:
                raise ApiError(400, "invalid_argument",
                               "since must be seconds (int) or an RFC3339 timestamp")
        follow = query.get("follow") in ("", "1", "true", "yes", "on")

        if self._executor is None:
            raise ApiError(503, "executor_unavailable", "executor unavailable")
        rc, stdout, stderr = self._executor.run(
            self._logs_argv(container, tail, since=since, timestamps=follow))
        if rc != 0:
            # typed-error matching over BOTH streams (item 7.3): a
            # "no such object" occurrence maps to the 404; any other failure
            # keeps the pinned 503 network_inspect_failed vocab for logs.
            blob = (str(stdout) + str(stderr)).lower()
            if "no such object" in blob:
                raise ApiError(404, "container_not_found", "container absent from the engine")
            raise ApiError(503, "network_inspect_failed", "docker logs failed")
        lines = [ln for ln in str(stdout).splitlines()]
        if len(lines) > tail:
            lines = lines[-tail:]
            truncated = True
        if not follow:
            return Response(
                200,
                {"container": container, "lines": lines, "truncated": bool(truncated)},
            )

        # follow mode (row 31 shape kept): {"event":"chunk","data":...} per
        # NEW line, then the byte-exact deadline marker. Task 06: streamed
        # (chunked) as lines arrive, sliding-window de-duplication, bounded
        # polling, max_streams slot.
        slot_release = self._acquire_stream_slot()
        deadline = time.monotonic() + self._follow_s

        def _chunk(raw_line):
            m = self._TS_PREFIX.match(raw_line)
            data = m.group(2) if m else raw_line
            return json.dumps({"event": "chunk", "data": data}, separators=(",", ":")) + "\n"

        def _events(prev):
            for ln in prev:
                yield _chunk(ln)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self._LOGS_POLL_INTERVAL_S, remaining))
                if time.monotonic() > deadline:
                    break
                rc2, out2, _err2 = self._executor.run(
                    self._logs_argv(container, tail, since=since, timestamps=True))
                if rc2 != 0:
                    continue  # fail-soft: keep polling until the deadline
                fetched = [ln for ln in str(out2).splitlines()]
                for ln in self._new_lines(prev, fetched):
                    yield _chunk(ln)
                prev = fetched
            yield _STREAM_TIMEOUT_MARKER + "\n"

        return Response(
            200,
            stream=_GuardedStream(_events(lines), slot_release),
            headers={"Content-Type": "application/x-ndjson"},
        )

    # ---- GET /v1/jobs ----

    def _jobs_list(self, ctx, record, identity):
        self._limit_control(record, identity)
        self._prune_terminal_jobs()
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
