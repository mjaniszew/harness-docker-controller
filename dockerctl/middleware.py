"""Request middleware: source-network gate -> auth -> limiter -> routing.

X-Forwarded-For / X-Real-IP are never read anywhere in this package.
Stdlib only.
"""

import datetime
import ipaddress
import math
import threading
import time

from . import API_VERSION
from . import __version__ as _pkg_version
from .auth import identity_source
from .networkscope import NetworkInspectFailed


class RateLimited(Exception):
    """Raised when a limit is exhausted; carries a positive retry hint."""

    def __init__(self, message="", retry_after_s=0):
        super().__init__(message)
        retry = retry_after_s if isinstance(retry_after_s, (int, float)) else 0
        self.retry_after_s = float(retry) if float(retry) > 0 else 60.0


class RateLimiter:
    """Fixed-window buckets (exec starts, control ops) + concurrency slots.

    Identity strings are used verbatim as bucket keys (no normalization).
    """

    WINDOW_S = 60.0

    def __init__(self, exec_start_per_min=30, concurrent_execs=4,
                 control_ops_per_min=60, compose_ops_per_min=2,
                 clock=time.monotonic):
        self._exec_per_min = int(exec_start_per_min)
        self._concurrent_execs = int(concurrent_execs)
        self._control_per_min = int(control_ops_per_min)
        self._compose_per_min = int(compose_ops_per_min)
        self._clock = clock if clock is not None else time.monotonic
        self._lock = threading.Lock()
        self._starts = {}      # identity -> [window_start, count]
        self._control = {}     # identity -> [window_start, count]
        self._compose = {}     # identity -> [window_start, count]
        self._concurrency = {} # identity -> held slot count

    def _hit_bucket(self, table, identity, cap):
        now = self._clock()
        with self._lock:
            entry = table.get(identity)
            if entry is None or now - entry[0] >= self.WINDOW_S:
                table[identity] = [now, 1]
                return
            elapsed = now - entry[0]
            if entry[1] >= cap:
                raise RateLimited("rate limit exceeded", self.WINDOW_S - elapsed)
            entry[1] += 1

    def acquire_start(self, identity):
        self._hit_bucket(self._starts, identity, self._exec_per_min)

    def acquire_control(self, identity):
        self._hit_bucket(self._control, identity, self._control_per_min)

    def acquire_compose(self, identity):
        self._hit_bucket(self._compose, identity, self._compose_per_min)

    def acquire_concurrency(self, identity):
        with self._lock:
            held = self._concurrency.get(identity, 0)
            if held >= self._concurrent_execs:
                raise RateLimited("concurrency limit exceeded", self.WINDOW_S)
            self._concurrency[identity] = held + 1

    def release_concurrency(self, identity):
        with self._lock:
            held = self._concurrency.get(identity, 0)
            if held > 1:
                self._concurrency[identity] = held - 1
            elif held == 1:
                self._concurrency.pop(identity, None)

    def held_concurrency(self, identity):
        with self._lock:
            return self._concurrency.get(identity, 0)


class RequestContext:
    __slots__ = ("method", "path", "headers", "peer_ip", "bearer", "query", "body")

    def __init__(self):
        self.method = None
        self.path = None
        self.headers = {}
        self.peer_ip = None
        self.bearer = None
        self.query = {}
        self.body = None


class Response:
    """json (object body) | raw (pre-serialized text) | stream (iterator of
    text chunks, task 06 / RV-22: written with chunked transfer encoding as
    produced). `raw` on a streaming response lazily drains the stream, so
    in-process callers (tests) can still read the whole body."""

    def __init__(self, status, json=None, headers=None, raw=None, stream=None):
        self.status = status
        self.json = json
        self.headers = headers or {}
        self._raw = raw
        self.stream = stream

    @property
    def raw(self):
        if self._raw is None and self.stream is not None:
            stream, self.stream = self.stream, None
            try:
                self._raw = "".join(str(chunk) for chunk in stream)
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
        return self._raw

    @raw.setter
    def raw(self, value):
        self._raw = value

    @property
    def emitted(self):
        return {
            "status": self.status,
            "code": (self.json or {}).get("error", {}).get("code") if isinstance(self.json, dict) else None,
        }


def _error(status, code, message, fields=None):
    return Response(
        status, {"error": {"code": code, "message": message, "fields": dict(fields or {})}}
    )


def rate_limited_response(rl):
    return _error(
        429,
        "rate_limited",
        "rate limit exceeded",
        fields={"retry_after_s": int(math.ceil(float(rl.retry_after_s)))},
    )


def _utc_ts():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _is_loopback(peer):
    if peer is None:
        return False
    if str(peer) == "localhost":
        return True
    try:
        return ipaddress.ip_address(str(peer)).is_loopback
    except ValueError:
        return False


AUDIT_FIELDS = (
    "ts",
    "peer_ip",
    "source_network",
    "identity_source",
    "identity",
    "endpoint",
    "method",
    "outcome",
    "error_code",
)


class Middleware:
    def __init__(self, cfg, scope, auth, audit, version=None, limiter=None,
                 api=None):
        self._cfg = cfg
        self._scope = scope
        self._auth = auth
        self._audit = audit
        self._limiter = limiter
        self._api = api
        self._version = version if version is not None else _pkg_version
        self._allow_loopback = bool(getattr(cfg.server, "allow_loopback", False))

    def serve(self, ctx):
        record = {
            "ts": _utc_ts(),
            "peer_ip": getattr(ctx, "peer_ip", None),
            "source_network": None,
            "identity_source": None,
            "identity": None,
            "endpoint": getattr(ctx, "path", None),
            "method": getattr(ctx, "method", None),
            "outcome": None,
            "error_code": None,
        }
        try:
            resp = self._pipeline(ctx, record)
        except Exception as exc:  # unexpected failure -> shaped 500, still audited
            try:
                self._audit.log("error", "internal_error", error=repr(exc))
            except Exception:
                pass
            record["outcome"] = "internal_error"
            record["error_code"] = "internal_error"
            resp = _error(500, "internal_error", "internal server error")
        try:
            self._audit.request(record)
        except Exception as exc:
            try:
                self._audit.log("error", "audit_write_failed", error=repr(exc))
            except Exception:
                pass
            record["outcome"] = "internal_error"
            record["error_code"] = "internal_error"
            resp = _error(500, "internal_error", "audit write failed")
        self._log_line(record, resp)
        return resp

    def _log_line(self, record, resp):
        try:
            self._audit.log(
                "info" if resp.status < 400 else "warning",
                "request",
                status=resp.status,
                method=record["method"],
                endpoint=record["endpoint"],
                peer_ip=record["peer_ip"],
                source_network=record["source_network"],
                outcome=record["outcome"],
                error_code=record["error_code"],
            )
        except Exception:
            pass

    def source_allowed(self, ctx):
        """Task 06 (RV-16): the pre-body source check - True when the peer is
        loopback-allowed or a member of an accept_from network. A False (or
        an inspect failure) makes the handler call serve() WITHOUT reading
        the body, which produces the normal audited 403/503."""
        peer = getattr(ctx, "peer_ip", None)
        if self._allow_loopback and _is_loopback(peer):
            return True
        try:
            return self._scope.resolve_peer(peer) is not None or \
                self._scope.resolve_peer(peer) is not None
        except NetworkInspectFailed:
            return False

    def _pipeline(self, ctx, record):
        # 1. SOURCE-NETWORK GATE (before any token processing)
        peer = getattr(ctx, "peer_ip", None)
        if self._allow_loopback and _is_loopback(peer):
            record["source_network"] = "loopback"
        else:
            info = None
            try:
                info = self._scope.resolve_peer(peer)
                if info is None:
                    # second chance: the first call may have refreshed the cache
                    info = self._scope.resolve_peer(peer)
            except NetworkInspectFailed:
                record["outcome"] = "network_inspect_failed"
                record["error_code"] = "network_inspect_failed"
                return _error(
                    503,
                    "network_inspect_failed",
                    "source network membership could not be verified",
                )
            if info is None:
                record["outcome"] = "source_network_violation"
                record["error_code"] = "source_network_denied"
                return _error(
                    403,
                    "source_network_denied",
                    "request source is not inside an accepted network",
                )
            record["source_network"] = info[0]

        # 2. AUTH (skipped only for GET /health) & 3. ROUTE
        method = getattr(ctx, "method", None)
        path = getattr(ctx, "path", None)
        if method == "GET" and path == "/health":
            record["outcome"] = "ok"
            return Response(200, {"status": "ok"})
        if not str(path or "").startswith("/v1/"):
            record["outcome"] = "not_found"
            record["error_code"] = "not_found"
            return _error(404, "not_found", "no such resource")
        identity = self._auth.authenticate(getattr(ctx, "bearer", None))
        if identity is None:
            record["outcome"] = "unauthorized"
            record["error_code"] = "unauthorized"
            return _error(401, "unauthorized", "missing or invalid bearer credential")
        record["identity"] = identity
        record["identity_source"] = identity_source(identity)
        if path == "/v1/version" and method == "GET":
            if self._limiter is not None:
                try:
                    self._limiter.acquire_control(identity)
                except RateLimited as rl:
                    record["outcome"] = "rate_limited"
                    record["error_code"] = "rate_limited"
                    return rate_limited_response(rl)
            record["outcome"] = "ok"
            return Response(200, {"version": self._version, "api": API_VERSION})
        if self._api is not None:
            return self._api.serve(ctx, record, identity)
        record["outcome"] = "not_found"
        record["error_code"] = "not_found"
        return _error(404, "not_found", "no such endpoint")
