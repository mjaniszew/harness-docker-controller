"""Test-only fakes (task 08, RV-19/RV-20).

Nothing in here may be imported by production code under dockerctl/.
"""

import json
import os
import sys
import threading
from types import SimpleNamespace

from dockerctl.audit import utc_ts
from dockerctl.jobs import JobSupervisor

# ---- contract-mode fake docker engine (moved out of dockerctl/dockerctl.py) ----

FAKE_NET_STATE_ENV = "DOCKERCTL_FAKE_NET_STATE"   # test-side only (parent + launcher)

# Every create argv the FakeNetRunner serves is recorded process-locally AND
# persisted into the fake-net state file, so a test process can read them
# through _fake_net_create_records().
_FAKE_NET_CREATE_RECORDS = []
_FAKE_NET_CREATE_LOCK = threading.Lock()
_STATE_PATH = [None]



def _ndjson(rows):
    """Task 06 (RV-13): real `docker ps --format {{json .}}` is NDJSON (one
    object per line), never one JSON list - the old fixture masked the bug."""
    if isinstance(rows, list):
        return "".join(json.dumps(r) + "\n" for r in rows)
    return json.dumps(rows)

def set_fake_net_state_path(path):
    """Parent test process: point _fake_net_create_records() at the state
    file a launched contract daemon persists into (never via os.environ, so
    the production boot refusal is not tripped for later tests)."""
    _STATE_PATH[0] = str(path) if path else None


def _fake_net_create_records():
    """Read-only view of the recorded create argvs (entries = argv lists
    starting with 'create', carrying --network and its value)."""
    records = []
    seen = set()
    path = _STATE_PATH[0] or os.environ.get(FAKE_NET_STATE_ENV)
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                stored = json.load(fh).get("create_records") or []
        except (OSError, ValueError):
            stored = []
        for entry in stored:
            item = [str(tok) for tok in entry]
            key = "\x00".join(item)
            if key not in seen:
                seen.add(key)
                records.append(item)
    with _FAKE_NET_CREATE_LOCK:
        for entry in _FAKE_NET_CREATE_RECORDS:
            item = [str(tok) for tok in entry]
            key = "\x00".join(item)
            if key not in seen:
                seen.add(key)
                records.append(item)
    return records




class RecordingSupervisorFactory:
    """supervisor_factory stand-in that NEVER spawns: it records the argv a
    real job would run, and the job stays 'running' (no exit callback)."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout_s, ring_out, ring_err, on_exit=None,
                 job_id=None, stdin_payload=None):
        self.calls.append(list(argv))
        sup = SimpleNamespace(cancel=lambda: None)
        sup.start = lambda: SimpleNamespace(
            exit_code=None, duration_ms=None, bytes_out=0, bytes_err=0,
            buffers_lost=False, wait_terminal=lambda t=None: None)
        return sup


def _fake_compose_config(argv):
    from dockerctl import miniyaml
    from dockerctl.compose_scope import normalize_local_model

    pinned = argv[argv.index("--project-directory") + 1]
    files = [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == "-f"]
    try:
        with open(files[0], "r", encoding="utf-8") as fh:
            doc = miniyaml.parse(fh.read())
    except (OSError, IndexError, miniyaml.MiniYamlError) as exc:
        return (1, "", "fake compose config: %s" % exc)
    if not isinstance(doc, dict):
        return (1, "", "fake compose config: not a mapping")
    return (0, json.dumps(normalize_local_model(doc, pinned)), "")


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
        if argv[:1] == ["compose"] and "config" in argv:
            # task 07: emulate `docker compose config --format json` with the
            # local parser normalized to the resolved-model shape
            return _fake_compose_config(argv)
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
            return (0, _ndjson(state.get("ps", [])), "")
        return (1, "fake: unsupported argv: %r" % (argv,), "")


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


def _compose_action(argv):
    """The compose verb of a ['docker','compose',...,'-f',F,<verb>,...] argv."""
    rest = list(argv[2:])
    i = 0
    while i < len(rest):
        if rest[i] in ("--project-directory", "-f", "-p", "--project-name"):
            i += 2
            continue
        return rest[i]
    return "unknown"


class ShimSupervisorFactory:
    """Contract-mode supervisor factory (replaces the production contract
    branches). The Api always hands over the REAL docker argv; this factory:
      - optionally records {"ts","argv","job_id"} to sup_probe_path (the
        zero-spawn-on-deny probe) BEFORE constructing anything,
      - records `docker compose ...` argvs to compose_calls_path (JSONL),
      - runs the stdin-fed Python shim instead of docker:
          docker exec <c> ARGV...   -> shim(ARGV)
          docker compose ... <verb> -> shim(["echo", "compose-<verb>-ok"])
    """

    def __init__(self, sup_probe_path=None, compose_calls_path=None):
        self._probe = sup_probe_path
        self._calls = compose_calls_path
        self._lock = threading.Lock()

    def _append(self, path, obj):
        with self._lock:
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(obj, separators=(",", ":"), default=str) + "\n")
            except OSError:
                pass

    def __call__(self, argv, timeout_s, ring_out, ring_err, on_exit=None,
                 job_id=None, stdin_payload=None):
        argv = list(argv)
        if self._probe:
            self._append(self._probe, {"ts": utc_ts(), "argv": argv, "job_id": job_id})
        if argv[:2] == ["docker", "exec"]:
            shim_argv = argv[3:]
        elif argv[:2] == ["docker", "compose"]:
            if self._calls:
                self._append(self._calls, argv)
            shim_argv = ["echo", "compose-%s-ok" % _compose_action(argv)]
        else:
            shim_argv = None
        if shim_argv is not None:
            argv = [sys.executable, "-c", _CONTRACT_SHIM]
            stdin_payload = json.dumps({"argv": [str(t) for t in shim_argv]}).encode("utf-8")
        return JobSupervisor(argv, timeout_s, ring_out, ring_err, on_exit=on_exit,
                             job_id=job_id, stdin_payload=stdin_payload)
