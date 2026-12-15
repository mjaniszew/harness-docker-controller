"""dockerctl daemon: HTTPS listeners per gateway + middleware pipeline.

Stdlib only. Entry point: python -m dockerctl.dockerctl --config <ini>
"""

import argparse
import json
import logging
import os
import signal
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import parse as urlparse

from . import __version__
from .api import Api
from .audit import AuditWriter, utc_ts
from .auth import CredentialError, CredentialStore
from .config import ArgvRules, ConfigError, build_argv_rules, load_config
from .executor import DockerExecutor, ScopeDenied, real_docker_runner
from .jobs import AdoptionSlots, JobRegistry, JobSupervisor, Reconciler
from .middleware import Middleware, RateLimiter, RequestContext, Response
from .networkscope import NetworkInspectFailed, NetworkScope

_CONTRACT_ENV = "DOCKERCTL_FAKE_NET"
_CONTRACT_STATE_ENV = "DOCKERCTL_FAKE_NET_STATE"
_SUP_PROBE_ENV = "DOCKERCTL_CONTRACT_SUP_PROBE"

# Contract-mode create-argv probe surface (item 1): every create argv the
# FakeNetRunner serves is recorded process-locally AND persisted into the
# fake-net state file so a test process can read them; _fake_net_create_records()
# below is the read-only accessor. This is a fixture surface, NOT an audit
# record (no bearer/token values are ever recorded here).
_FAKE_NET_CREATE_RECORDS = []
_FAKE_NET_CREATE_LOCK = threading.Lock()


def _fake_net_create_records():
    """Read-only view of the recorded create argvs (entries = argv lists
    starting with 'create', carrying --network and its value)."""
    records = []
    seen = set()
    path = os.environ.get(_CONTRACT_STATE_ENV)
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                stored = json.load(fh).get("create_records") or []
        except (OSError, ValueError):
            stored = []
        for entry in stored:
            item = [str(tok) for tok in entry]
            key = item[0] + "\x00" + "\x00".join(item)
            if key not in seen:
                seen.add(key)
                records.append(item)
    with _FAKE_NET_CREATE_LOCK:
        for entry in _FAKE_NET_CREATE_RECORDS:
            item = [str(tok) for tok in entry]
            key = item[0] + "\x00" + "\x00".join(item)
            if key not in seen:
                seen.add(key)
                records.append(item)
    return records


def _make_sup_probe_factory(state_dir):
    """Contract-mode supervisor-factory wrapper (item 3, env
    DOCKERCTL_CONTRACT_SUP_PROBE=1): every invocation appends ONE probe row
    {"ts","argv","job_id"} to <state_dir>/sup_probe.jsonl BEFORE constructing
    the real JobSupervisor with the exact argv it received
    (record-even-if-construction-fails; construction errors propagate)."""
    probe_path = os.path.join(state_dir, "sup_probe.jsonl")
    probe_lock = threading.Lock()

    def factory(argv, timeout_s, ring_out, ring_err, on_exit=None, job_id=None,
                stdin_payload=None):
        row = {"ts": utc_ts(), "argv": list(argv), "job_id": job_id}
        with probe_lock:
            try:
                with open(probe_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
            except Exception:
                pass
        return JobSupervisor(
            argv,
            timeout_s,
            ring_out,
            ring_err,
            on_exit=on_exit,
            job_id=job_id,
            stdin_payload=stdin_payload,
        )

    return factory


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


class FakeNetRunner:
    """Contract-mode runner: serves docker-like inspect payloads from a state file.

    Returns 3-tuples (rc, stdout, stderr); every served `create` argv is
    recorded into the module-level probe surface (see _fake_net_create_records).
    """

    def __init__(self, state_path):
        self._state_path = state_path

    def _record_create(self, argv):
        with _FAKE_NET_CREATE_LOCK:
            _FAKE_NET_CREATE_RECORDS.append([str(tok) for tok in argv])
            if not self._state_path:
                return
            try:
                with open(self._state_path, "r", encoding="utf-8") as fh:
                    state = json.load(fh)
            except (OSError, ValueError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            records = [list(r) for r in (state.get("create_records") or [])]
            rec = [str(tok) for tok in argv]
            if rec not in records:
                records.append(rec)
            state["create_records"] = records
            try:
                with open(self._state_path, "w", encoding="utf-8") as fh:
                    json.dump(state, fh)
            except (OSError, ValueError):
                pass

    def __call__(self, argv):
        state = {}
        if self._state_path:
            try:
                with open(self._state_path, "r", encoding="utf-8") as fh:
                    state = json.load(fh)
            except (OSError, ValueError) as exc:
                return (1, "fake: cannot load state: %s" % exc, "")
        networks = state.get("networks") or {}
        if argv[:2] == ["network", "inspect"]:
            name = argv[-1]
            net = networks.get(name)
            if not isinstance(net, dict):
                return (1, "fake: no such network: %s" % name, "")
            containers = {}
            for ip, entry in (net.get("containers") or {}).items():
                cid = (entry or {}).get("id") or ip
                containers[cid] = {
                    "Name": (entry or {}).get("name"),
                    "IPv4Address": ip + "/16",
                }
            payload = {
                "Name": name,
                "IPAM": {"Config": [{"Gateway": net.get("gateway")}]},
                "Containers": containers,
            }
            return (0, json.dumps([payload]), "")
        if argv[:1] == ["inspect"] and "-f" in argv:
            # task 02: State.StartedAt probe after wait (contract: started)
            return (0, "2026-01-01T00:00:00Z\n", "")
        if argv[:1] == ["start"]:
            # task 02: create -> start; contract containers always start
            return (0, "", "")
        if argv[:1] == ["inspect"]:
            target = argv[-1]
            nets = {}
            for name, net in networks.items():
                for entry in (net.get("containers") or {}).values():
                    if (entry or {}).get("name") == target:
                        nets[name] = {}
            if not nets:
                return (1, "fake: no such object: %s" % target, "")
            return (0, json.dumps([{"NetworkSettings": {"Networks": nets}}]), "")
        if argv[:1] == ["create"]:
            # create --network N --label ... --name NAME <image> *argv
            self._record_create(argv)
            try:
                idx = argv.index("--name")
                name = argv[idx + 1]
            except (ValueError, IndexError):
                name = "dockerctl-run-unknown"
            return (0, "ctr-%s\n" % name, "")
        if argv[:1] == ["wait"]:
            return (0, "0\n", "")
        if argv[:1] == ["rm"]:
            return (0, "", "")
        if argv[:1] == ["kill"]:
            # M2 run-cancel companion branch: kill is a no-op success here
            return (0, "", "")
        if argv[:1] == ["logs"]:
            # logs --tail N <container>; canned lines from the state 'logs' key
            name = argv[-1]
            lines = state.get("logs", {}).get(name) or []
            return (0, "\n".join(str(ln) for ln in lines), "")
        if argv[:1] == ["ps"]:
            # docker ps --format {{json .}} rows come from the 'ps' state key
            return (0, json.dumps(state.get("ps", [])), "")
        return (1, "fake: unsupported argv: %r" % (argv,), "")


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

    def _dispatch(self):
        try:
            ctx = self._build_ctx()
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
        peer = self.client_address[0]
        if self.server.contract_mode:
            # contract mode only: allow deterministic peer simulation
            peer = headers.get("x-override-source-ip") or peer
        ctx.peer_ip = peer
        ctx.bearer = _parse_bearer(headers.get("authorization"))
        body = None
        try:
            length = int(headers.get("content-length", "0") or 0)
        except ValueError:
            length = 0
        if length > 0:
            body = self.rfile.read(length)
        ctx.body = body
        return ctx

    def _write(self, resp):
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
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class Daemon:
    def __init__(self, cfg):
        self._cfg = cfg
        self._contract = os.environ.get(_CONTRACT_ENV) == "1"
        self._stop_event = threading.Event()
        self._servers = []
        self._audit = AuditWriter(
            os.path.join(cfg.server.state_dir, "audit", "audit.jsonl")
        )
        root_logger = logging.getLogger("dockerctl")
        root_logger.addHandler(_AuditLogHandler(self._audit))
        root_logger.setLevel(logging.DEBUG)
        if self._contract:
            self._audit.log(
                "info",
                "contract_mode",
                fake_net_state=os.environ.get(_CONTRACT_STATE_ENV),
            )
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
        runner = FakeNetRunner(os.environ.get(_CONTRACT_STATE_ENV)) if self._contract else None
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
        if self._contract:
            self._listeners = ["127.0.0.1"]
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
        if self._contract:
            # contract fixtures ship no [argv_rules]/[images] sections but the
            # pinned contract daemon behavior requires a minimal local allow
            # set (exec: true/echo/sleep; run: the bob-the-agent image repo)
            contract_rules = build_argv_rules(
                {"exact": "true", "prefix": "echo\nsleep"}
            )
            argv_rules = ArgvRules(
                list(argv_rules.exact) + list(contract_rules.exact),
                list(argv_rules.prefix) + list(contract_rules.prefix),
            )
            image_allow = sorted(set(image_allow) | {"bob-the-agent"})
        self._executor = DockerExecutor(
            runner=runner,
            argv_allowlist=image_allow,
            contract=self._contract,
            ttl_cap_s=int(getattr(cfg.limits, "run_ttl_cap_s", 3600)),
            membership_recheck=_recheck,
            # P2R2 FIX 3: per-iteration bounded-poll slice for finish_ephemeral
            # (getattr-only: NOT a strict-loader ini key)
            runner_max_slice_s=float(
                getattr(cfg.limits, "docker_runner_slice_s", 5.0) or 5.0
            ),
        )
        self._adoption_slots = AdoptionSlots()
        self._reconciler = Reconciler(
            runner if self._contract else real_docker_runner,
            self._registry,
            adoption_slots=self._adoption_slots,
        )
        sup_factory = JobSupervisor
        if self._contract and os.environ.get(_SUP_PROBE_ENV) == "1":
            sup_factory = _make_sup_probe_factory(cfg.server.state_dir)
        self._api = Api(
            cfg,
            self._scope,
            self._audit,
            self._registry,
            supervisor_factory=sup_factory,
            limiter=self._limiter,
            executor=self._executor,
            reconciler=self._reconciler,
            contract=self._contract,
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
        # effective concurrency cap). Interval from config with a default
        # (getattr-only: NOT a strict-loader ini key); the watcher shares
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
        interval = max(int(getattr(self._cfg.networks, "cache_refresh_s", 15) or 5), 5)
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
            httpd.contract_mode = self._contract
            httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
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
            contract_mode=self._contract,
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
    return daemon.start()


if __name__ == "__main__":
    sys.exit(main())
