"""Request middleware: source-network gate -> auth -> routing (stdlib only).

X-Forwarded-For / X-Real-IP are never read anywhere in this package.
"""

import datetime
import ipaddress

from . import API_VERSION
from . import __version__ as _pkg_version
from .auth import identity_source
from .networkscope import NetworkInspectFailed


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
    def __init__(self, status, json=None, headers=None):
        self.status = status
        self.json = json
        self.headers = headers or {}


def _error(status, code, message):
    return Response(status, {"error": {"code": code, "message": message, "fields": {}}})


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
    def __init__(self, cfg, scope, auth, audit, version=None):
        self._cfg = cfg
        self._scope = scope
        self._auth = auth
        self._audit = audit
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
            record["outcome"] = "ok"
            return Response(200, {"version": self._version, "api": API_VERSION})
        record["outcome"] = "not_found"
        record["error_code"] = "not_found"
        return _error(404, "not_found", "no such endpoint")
