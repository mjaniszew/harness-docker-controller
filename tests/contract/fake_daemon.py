import json
import os
import pathlib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


class DaemonClient:
    def __init__(self, base_url, ca_path):
        self.base_url = base_url.rstrip("/")
        self.ctx = ssl.create_default_context(cafile=str(ca_path))

    def request(self, method, path, token=None, override_ip=None, body=None) -> tuple:
        req = urllib.request.Request(self.base_url + path, method=method)
        if token is not None:
            req.add_header("Authorization", "Bearer " + token)
        if override_ip is not None:
            req.add_header("X-Override-Source-IP", override_ip)
        data = body
        if isinstance(body, str):
            data = body.encode()
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data=data, timeout=5, context=self.ctx) as resp:
                raw = resp.read().decode()
                status = resp.status
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            status = e.code
            ctype = "application/json"
        # JSON endpoints parse transparently; NDJSON endpoints (exec/exec
        # stream, logs follow) are JSONL TEXT by pinned contract and stay
        # raw so byte-exact line assertions are possible (a single-line
        # JSONL body must never be collapsed to a dict).
        if ctype == "application/json":
            try:
                return status, json.loads(raw)
            except (ValueError, TypeError):
                return status, raw
        return status, raw


def spawn_daemon(repo_root, config_path, env, log_path):
    outf = open(log_path, "wb")
    proc = subprocess.Popen(
        # task 08: the test-only launcher injects the fakes (production
        # `python -m dockerctl.dockerctl` has no contract mode)
        [sys.executable, "-m", "tests.contract.contract_daemon", "--config", str(config_path)],
        cwd=str(repo_root),
        stdout=outf,
        stderr=subprocess.STDOUT,
        env=env,
    )
    return proc, outf


def terminate(proc, grace_s=3.0):
    if proc is None:
        return None
    if proc.poll() is not None:
        return proc.returncode
    proc.terminate()
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)
    return proc.returncode


def wait_ready(base_url, ca_path, proc, outf, log_path, deadline_s=20.0, step_s=0.1):
    deadline = time.monotonic() + deadline_s
    client = DaemonClient(base_url, ca_path)
    last_err = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            outf.close()
            tail = pathlib.Path(log_path).read_text(errors="replace")[-4000:]
            raise ModuleNotFoundError(
                "dockerctl daemon exited rc=%s before readiness; output:\n%s"
                % (proc.returncode, tail)
            )
        try:
            status, _body = client.request("GET", "/health", override_ip="172.18.0.5")
            if status == 200:
                return client
        except OSError as exc:
            last_err = exc
        time.sleep(step_s)
    tail = pathlib.Path(log_path).read_text(errors="replace")[-4000:]
    raise TimeoutError(
        "daemon not ready within %ss (last connect error: %r); output:\n%s"
        % (deadline_s, last_err, tail)
    )


class DaemonRunner:
    def __init__(self, contract_env):
        self.spec = contract_env
        self.proc = None
        self.outf = None
        self.log_path = None
        self.client = None

    def ensure_started(self):
        if self.proc is not None:
            return self.client
        env = dict(os.environ)
        env["DOCKERCTL_FAKE_NET_STATE"] = self.spec.net_state
        # row-41 seam: let tests.fakes._fake_net_create_records() in the
        # PARENT process read the create argvs the daemon persists (task 08:
        # an explicit setter, not os.environ)
        from tests.fakes import set_fake_net_state_path
        set_fake_net_state_path(self.spec.net_state)
        # Item 3 (contract-mode seam): the daemon wraps its supervisor
        # factory so every invocation appends one probe row to
        # <state_dir>/sup_probe.jsonl; the zero-spawn-on-deny test counts
        # those rows. No-op until WP2 wires the wrapper in Daemon.__init__.
        env["DOCKERCTL_CONTRACT_SUP_PROBE"] = "1"
        log_path = pathlib.Path(self.spec.state_dir) / "daemon.out"
        proc, outf = spawn_daemon(REPO_ROOT, self.spec.ini, env, log_path)
        try:
            client = wait_ready(
                self.spec.base_url,
                str(pathlib.Path(self.spec.certs_dir) / "ca.crt"),
                proc,
                outf,
                log_path,
            )
        except BaseException:
            terminate(proc)
            if not outf.closed:
                outf.close()
            raise
        self.proc = proc
        self.outf = outf
        self.log_path = log_path
        self.client = client
        return self.client

    def stop(self):
        if self.proc is not None:
            terminate(self.proc)
            if self.outf is not None and not self.outf.closed:
                self.outf.close()
            self.proc = None
            self.outf = None
