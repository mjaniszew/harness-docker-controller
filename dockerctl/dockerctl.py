"""dockerctl daemon: HTTPS listeners per gateway + middleware pipeline.

Stdlib only. Entry point: python -m dockerctl.dockerctl --config <ini>
"""

import argparse
import json
import logging
import os
import signal
import time
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import parse as urlparse

from . import __version__
from .api import Api
from .audit import AuditWriter, utc_ts
from .auth import CredentialError, CredentialStore
from .config import ArgvRules, ConfigError, load_config
from .executor import DockerExecutor, ScopeDenied, real_docker_runner
from .jobs import AdoptionSlots, JobRegistry, JobSupervisor, Reconciler
from .middleware import Middleware, RateLimiter, RequestContext, Response, _error
from .networkscope import NetworkInspectFailed, NetworkScope

# Task 08 (RV-20): production has NO contract/test mode. Test fakes live in
# tests/fakes.py and are injected through Daemon(...) parameters by the
# test-only launcher tests/contract/contract_daemon.py. A production boot with
# any variable under these prefixes set is refused (exit 2), so a stray test
# hook can never silently weaken a real daemon.
_REFUSED_ENV_PREFIXES = ("DOCKERCTL_FAKE_", "DOCKERCTL_COMPOSE_", "DOCKERCTL_CONTRACT_")


def refused_test_env(environ=None):
    environ = os.environ if environ is None else environ
    return sorted(k for k in environ if k.startswith(_REFUSED_ENV_PREFIXES))


def effective_peer(server, headers, peer):
    """The socket peer, unless the server was explicitly built with a
    peer-override header name (test launcher only; None in production)."""
    name = getattr(server, "peer_override_header", None)
    if name:
        return headers.get(str(name).lower()) or peer
    return peer


def _stderr_event(event, **fields):
    line = {
        "ts": utc_ts(),
        "level": "error",
        "event": event,
        "fields": fields,
    }
    sys.stderr.write(json.dumps(line, separators=(",", ":"), default=str) + "\n")
    sys.stderr.flush()


class _AuditLogHandler(logging.Handler):
    """Routes stdlib logging (config/auth warnings) into NDJSON stdout."""

    def __init__(self, audit):
        super().__init__()
        self._audit = audit

    def emit(self, record):
        try:
            self._audit.log(record.levelname.lower(), record.getMessage(), logger=record.name)
        except Exception:
            pass


def _parse_bearer(raw):
    if not raw:
        return None
    parts = str(raw).split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "dockerctl"
    sys_version = ""
    timeout = 30

    def log_message(self, fmt, *args):  # stdout NDJSON logs come from middleware/audit
        return

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def _pre_body(self, ctx):
        """Task 06 (RV-16): Content-Length shape + size bound + the source
        gate all run BEFORE a single body byte is read. Returns an early
        Response (connection closed afterwards) or None."""
        raw = (ctx.headers or {}).get("content-length")
        length = 0
        if raw not in (None, ""):
            try:
                length = int(str(raw).strip())
                if length < 0:
                    raise ValueError(raw)
            except ValueError:
                self.close_connection = True
                self._audit_early(ctx, "invalid_argument")
                return _error(400, "invalid_argument", "malformed Content-Length header")
        limit = int(getattr(self.server, "max_body_bytes", 1 << 20) or (1 << 20))
        if length > limit:
            self.close_connection = True
            self._audit_early(ctx, "body_too_large")
            return _error(413, "body_too_large",
                          "request body of %d bytes exceeds the %d byte limit" % (length, limit))
        allowed = getattr(self.server.middleware, "source_allowed", None)
        if length > 0 and allowed is not None and not allowed(ctx):
            # non-member (or unverifiable) peer: the normal audited 403/503
            # from the pipeline, without ever reading its body
            self.close_connection = True
            return self.server.middleware.serve(ctx)
        self._pending_body = length
        return None

    def _audit_early(self, ctx, code):
        try:
            self.server.audit.request({
                "ts": utc_ts(), "peer_ip": getattr(ctx, "peer_ip", None),
                "source_network": None, "identity_source": None, "identity": None,
                "endpoint": getattr(ctx, "path", None), "method": getattr(ctx, "method", None),
                "outcome": code, "error_code": code,
            })
        except Exception:
            pass

    def _dispatch(self):
        try:
            self._pending_body = 0
            ctx = self._build_ctx()
            resp = self._pre_body(ctx)
            if resp is None:
                if self._pending_body > 0:
                    ctx.body = self.rfile.read(self._pending_body)
                resp = self.server.middleware.serve(ctx)
        except Exception as exc:
            resp = Response(
                500,
                {"error": {"code": "internal_error", "message": "internal server error", "fields": {}}},
            )
            try:
                self.server.audit.log("error", "handler_internal_error", error=repr(exc))
            except Exception:
                pass
            # Pre-middleware failures never reach Middleware.serve()'s audit
            # row; write one here with the same record shape for the audit
            # trail (outcome=internal_error, handler_internal_error).
            try:
                self.server.audit.request(
                    {
                        "ts": utc_ts(),
                        "peer_ip": self.client_address[0],
                        "source_network": None,
                        "identity_source": None,
                        "identity": None,
                        "endpoint": getattr(self, "path", None),
                        "method": getattr(self, "command", None),
                        "outcome": "internal_error",
                        "error_code": "handler_internal_error",
                    }
                )
            except Exception:
                pass
        try:
            self._write(resp)
        except OSError:
            pass

    def _build_ctx(self):
        ctx = RequestContext()
        headers = {}
        for key, value in self.headers.items():
            headers[key.lower()] = value
        split = urlparse.urlsplit(self.path)
        ctx.method = self.command
        ctx.path = split.path or "/"
        ctx.headers = headers
        ctx.query = {
            k: v[0]
            for k, v in urlparse.parse_qs(split.query, keep_blank_values=True).items()
        }
        ctx.peer_ip = effective_peer(self.server, headers, self.client_address[0])
        ctx.bearer = _parse_bearer(headers.get("authorization"))
        ctx.body = None  # task 06: read later, after the pre-body checks
        return ctx

    def _write(self, resp):
        stream = getattr(resp, "stream", None)
        if stream is not None and resp.json is None:
            # task 06 (RV-22): chunked transfer encoding, one flush per event
            self.send_response(resp.status)
            for key, value in (resp.headers or {}).items():
                self.send_header(key, value)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for chunk in stream:
                    data = str(chunk).encode("utf-8")
                    if not data:
                        continue
                    self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
            return
        raw = getattr(resp, "raw", None)
        if raw is not None and resp.json is None:
            payload = str(raw).encode("utf-8")
            self.send_response(resp.status)
            for key, value in (resp.headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD" and payload:
                self.wfile.write(payload)
            return
        payload = b""
        if resp.json is not None:
            payload = json.dumps(resp.json).encode("utf-8")
        self.send_response(resp.status)
        for key, value in (resp.headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD" and payload:
            self.wfile.write(payload)


class _Server(ThreadingHTTPServer):
    """Task 06 (RV-15): the listening socket stays plain TCP; each accepted
    connection gets its TLS handshake INSIDE its own worker thread with a
    timeout, so an idle or slow peer can never stall the accept loop.
    Worker threads are bounded by a semaphore ([server] max_connections);
    when saturated a new connection is closed immediately."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    ssl_context = None
    handshake_timeout_s = 10.0
    max_body_bytes = 1 << 20
    _slots = None

    def process_request(self, request, client_address):
        if self._slots is not None and not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            if self._slots is not None:
                self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            if self._slots is not None:
                self._slots.release()

    def finish_request(self, request, client_address):
        if self.ssl_context is None:
            return super().finish_request(request, client_address)
        request.settimeout(float(self.handshake_timeout_s))
        tls_sock = self.ssl_context.wrap_socket(
            request, server_side=True, do_handshake_on_connect=False)
        try:
            try:
                tls_sock.do_handshake()
            except (OSError, ssl.SSLError):
                return  # idle/slow/garbage peer: dropped, only this worker spent
            tls_sock.settimeout(None)
            self.RequestHandlerClass(tls_sock, client_address, self)
        finally:
            self._lingering_close(tls_sock)

    LINGER_S = 1.0
    LINGER_MAX_BYTES = 8 << 20

    def _lingering_close(self, sock):
        """Task 06 e2e finding: an early 403/413 leaves the unread request
        body in the kernel buffer; closing then makes the kernel send a TCP
        RST and the client loses the response. Half-close our side, then
        drain/discard (bounded in time and bytes) before closing."""
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            sock.settimeout(0.2)
            deadline = time.monotonic() + self.LINGER_S
            drained = 0
            while time.monotonic() < deadline and drained < self.LINGER_MAX_BYTES:
                try:
                    data = sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    continue
                except (OSError, ssl.SSLError):
                    break
                if not data:
                    break
                drained += len(data)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


class Daemon:
    """The daemon. Every keyword argument is a TEST SEAM and defaults to real
    production behaviour (real docker CLI, real JobSupervisor, listeners on the
    resolved gateway IPs, socket peer IPs, async /v1/run epilogues)."""

    def __init__(self, cfg, *, runner=None, supervisor_factory=None,
                 listen_hosts=None, peer_override_header=None,
                 sync_run_epilogue=False):
        self._cfg = cfg
        self._test_seams = bool(runner is not None or supervisor_factory is not None
                                or listen_hosts or peer_override_header
                                or sync_run_epilogue)
        self._peer_override_header = peer_override_header
        self._stop_event = threading.Event()
        self._servers = []
        self._audit = AuditWriter(
            os.path.join(cfg.server.state_dir, "audit", "audit.jsonl")
        )
        root_logger = logging.getLogger("dockerctl")
        root_logger.addHandler(_AuditLogHandler(self._audit))
        root_logger.setLevel(logging.DEBUG)
        if self._test_seams:
            self._audit.log("info", "test_seams_injected")
        try:
            self._store = CredentialStore(
                cfg.auth.keys,
                cfg.auth.keys_file,
                cfg.auth.token_dir,
                cfg.auth.boot_fail_closed,
            )
        except CredentialError:
            self._audit.log("error", "boot_fail_closed_zero_credentials")
            raise
        self._audit.log("info", "credentials_loaded", count=self._store.count())
        self._scope = NetworkScope(cfg.networks, runner=runner)

        # item 6 binding wiring: the TOCTOU membership re-check lives inside
        # the single Executor seam — defined after _scope, before the
        # executor; a failed underlying inspect stays NetworkInspectFailed
        # (mapped by the API gate), a non-membership deny raises ScopeDenied.
        def _recheck(cname):
            member, _nets = self._scope.check_target_operable(cname)
            if not member:
                raise ScopeDenied(
                    "container %r left the operable networks" % cname
                )
        if listen_hosts:
            self._listeners = [str(h) for h in listen_hosts]
        else:
            try:
                self._scope.refresh_accept()
                self._listeners = self._scope.derive_listeners()
            except NetworkInspectFailed as exc:
                self._audit.log(
                    "error",
                    "boot_gateway_unresolved",
                    error=str(exc),
                    note="refusing to start; no 0.0.0.0 fallback",
                )
                raise
        self._limiter = RateLimiter(
            exec_start_per_min=int(getattr(cfg.limits, "exec_start_per_min", 30)),
            concurrent_execs=int(getattr(cfg.limits, "concurrent_execs", 4)),
            control_ops_per_min=int(getattr(cfg.limits, "control_ops_per_min", 60)),
            compose_ops_per_min=int(getattr(cfg.limits, "compose_ops_per_min", 2)),
        )
        self._registry = JobRegistry()
        argv_rules = getattr(cfg, "argv_rules", None)
        if argv_rules is None:
            argv_rules = ArgvRules()
        image_allow = list(getattr(getattr(cfg, "images", None), "allow", []) or [])
        self._executor = DockerExecutor(
            runner=runner,
            argv_allowlist=image_allow,
            ttl_cap_s=int(getattr(cfg.limits, "run_ttl_cap_s", 3600)),
            membership_recheck=_recheck,
            # P2R2 FIX 3: per-iteration bounded-poll slice for finish_ephemeral
            # ([limits] docker_runner_slice_s, declared since task 08)
            runner_max_slice_s=float(
                getattr(cfg.limits, "docker_runner_slice_s", 5.0) or 5.0
            ),
        )
        self._adoption_slots = AdoptionSlots()
        self._reconciler = Reconciler(
            runner if runner is not None else real_docker_runner,
            self._registry,
            adoption_slots=self._adoption_slots,
        )
        sup_factory = supervisor_factory if supervisor_factory is not None else JobSupervisor
        self._api = Api(
            cfg,
            self._scope,
            self._audit,
            self._registry,
            supervisor_factory=sup_factory,
            limiter=self._limiter,
            executor=self._executor,
            reconciler=self._reconciler,
            contract=bool(sync_run_epilogue),
            argv_rules=argv_rules,
            adoption_slots=self._adoption_slots,
        )
        self._middleware = Middleware(
            cfg,
            self._scope,
            self._store,
            self._audit,
            limiter=self._limiter,
            api=self._api,
        )
        try:
            adopted, reaped, skipped = self._reconciler.reconcile()
            self._audit.log(
                "info",
                "reconcile_completed",
                adopted=adopted,
                reaped=reaped,
                skipped=skipped,
            )
        except Exception as exc:
            self._audit.log("warning", "reconcile_failed", error=repr(exc))
        # P2R2 FIX 1 wiring (AFTER the boot reconcile): the reconciler's
        # adoption-slot watcher is the production observability loop — it
        # releases adoption slots and flips registry rows when boot-adopted
        # RUNNING containers go terminal (before this, release() had no
        # production call site and N live adoptees permanently shrank the
        # effective concurrency cap). Interval from [limits] watch_interval_s
        # (declared since task 08); the watcher shares
        # the daemon stop event so shutdown ends its loop.
        try:
            self._reconciler.start_watcher(
                float(getattr(cfg.limits, "watch_interval_s", 5.0) or 5.0),
                stop_event=self._stop_event,
            )
        except Exception as exc:
            self._audit.log("warning", "watcher_start_failed", error=repr(exc))

    def _on_signal(self, signum, frame):
        self.stop()

    def _auth_reload_loop(self):
        """Re-read credentials periodically so rotation/revocation is honored
        without a restart (review row: reload() only ever ran at boot)."""
        # task 08 (RV-25): its own knob, [auth] reload_s (no longer reusing
        # networks.cache_refresh_s)
        interval = max(int(getattr(self._cfg.auth, "reload_s", 15) or 15), 5)
        while not self._stop_event.wait(interval):
            try:
                self._store.reload()
            except Exception as exc:
                self._audit.log("error", "auth_reload_failed", error=repr(exc))

    def start(self):
        port = int(self._cfg.server.listen_port)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self._cfg.server.cert_file, self._cfg.server.key_file)
        threads = []
        for ip in self._listeners:
            httpd = _Server((ip, port), _RequestHandler)
            httpd.daemon_threads = True
            httpd.middleware = self._middleware
            httpd.audit = self._audit
            httpd.peer_override_header = self._peer_override_header
            # task 06 (RV-15): per-connection TLS in the worker thread
            httpd.ssl_context = tls
            httpd.handshake_timeout_s = float(getattr(self._cfg.server, "handshake_timeout_s", 10) or 10)
            httpd.max_body_bytes = int(getattr(self._cfg.server, "max_body_bytes", 1 << 20) or (1 << 20))
            httpd._slots = threading.BoundedSemaphore(
                int(getattr(self._cfg.server, "max_connections", 64) or 64))
            self._servers.append(httpd)
            thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
            )
            thread.start()
            threads.append(thread)
        reload_thread = threading.Thread(target=self._auth_reload_loop, daemon=True)
        reload_thread.start()
        threads.append(reload_thread)
        self._audit.log(
            "info",
            "daemon_started",
            listeners=self._listeners,
            port=port,
            test_seams=self._test_seams,
            version=__version__,
        )
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, self._on_signal)
            except ValueError:
                pass
        self._stop_event.wait()
        self._audit.log("info", "daemon_stopping")
        for httpd in self._servers:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        if self._api is not None:
            # bounded drain: cancel live jobs, wait briefly for terminal state
            try:
                self._api.cancel_live_jobs()
                self._api.wait_jobs_terminal(2.0)
            except Exception as exc:
                self._audit.log("warning", "drain_failed", error=repr(exc))
        if self._reconciler is not None:
            # P2R2 FIX 1: end the adoption-slot watcher loop with the daemon
            try:
                self._reconciler.stop_watcher()
            except Exception:
                pass
        for thread in threads:
            thread.join(timeout=2.0)
        self._audit.log("info", "daemon_stopped")
        return 0

    def stop(self):
        self._stop_event.set()


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    parser = argparse.ArgumentParser(prog="dockerctl")
    parser.add_argument("--config", required=True, help="path to dockerctl INI")
    args = parser.parse_args(argv)
    refused = refused_test_env()
    if refused:
        _stderr_event(
            "boot_refused_test_env",
            error="test-only environment variables are set: %s; unset them "
                  "(contract mode exists only in tests/contract/contract_daemon.py)"
                  % ", ".join(refused),
        )
        return 2
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        _stderr_event("config_error", error=str(exc))
        return 2
    try:
        daemon = Daemon(cfg)
    except CredentialError as exc:
        _stderr_event("boot_fail_closed_zero_credentials", error=str(exc))
        return 3
    except NetworkInspectFailed as exc:
        _stderr_event("boot_gateway_unresolved", error=str(exc))
        return 4
    except Exception as exc:
        _stderr_event("boot_failed", error=repr(exc))
        return 5
    try:
        return daemon.start()
    except OSError as exc:
        # task 09 (RV-27): e.g. EADDRNOTAVAIL when a gateway IP is not
        # present in this network namespace (Docker Desktop host process,
        # container without network_mode: host)
        _stderr_event("boot_bind_failed", error=str(exc), errno=getattr(exc, "errno", None),
                      hint="run on the host network namespace that owns the accept_from "
                           "gateway IPs (container: network_mode: host)")
        return 6


if __name__ == "__main__":
    sys.exit(main())
