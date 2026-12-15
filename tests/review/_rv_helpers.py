"""Shared builders for tests/review (patterns copied from tests/unit)."""

import json
import os
import pathlib
import stat
from types import SimpleNamespace

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
IDENT = "config:" + "a" * 64
CLEAN_COMPOSE = (
    "services:\n"
    "  bob-the-agent:\n"
    "    image: bob-the-agent:1.0.3\n"
    "    networks: [testnet]\n"
    # task 07: compose networks must be declared external (operable)
    "networks:\n"
    "  testnet:\n"
    "    external: true\n"
)
# task 07: argv policy is default-deny; review tests use an explicit set
TEST_ARGV_PREFIX = ["true", "echo", "cat", "ls", "sleep", "uname", "grep"]


def limits(**over):
    base = dict(
        ring_buffer_bytes=16, total_buffered_bytes=1 << 20, follow_timeout_s=30,
        logs_tail_default=200, logs_tail_max=1000, exec_start_per_min=30,
        concurrent_execs=4, control_ops_per_min=60,
        run_default_ttl_s=600, run_ttl_cap_s=3600,
        compose_ops_per_min=1000000,
    )
    base.update(over)
    return SimpleNamespace(**base)


def make_cfg(tmp, containers=None, operable=("testnet",), images_allow=("bob-the-agent",),
             **limit_over):
    return SimpleNamespace(
        server=SimpleNamespace(state_dir=str(tmp)),
        networks=SimpleNamespace(operable=tuple(operable)),
        limits=limits(**limit_over),
        containers=dict(containers if containers is not None else {"agent": "^bob-the-agent$"}),
        compose=SimpleNamespace(pinned_project_dir=str(tmp), compose_files=["compose.yaml"],
                                bind_allow=[]),
        images=SimpleNamespace(allow=list(images_allow)),
    )


class ScopeStub:
    def __init__(self, member=True, networks=("testnet",)):
        self.member = member
        self.networks = set(networks)

    def check_target_operable(self, name):
        return (self.member, set(self.networks))

    def resolve_peer(self, ip):
        return ("testnet", ip)


class NoopAudit:
    def log(self, *a, **k):
        pass

    def request(self, *a, **k):
        pass


class RecordingSupFactory:
    """Supervisor factory that NEVER spawns: records argv, and at start()
    records which ``-f`` compose files exist on disk."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout_s, ring_out, ring_err, on_exit=None,
                 job_id=None, stdin_payload=None):
        entry = {"argv": list(argv), "job_id": job_id, "missing_files": None}
        self.calls.append(entry)
        factory = self

        class _Sup:
            def start(self_inner):
                files = [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == "-f"]
                entry["files"] = files
                entry["missing_files"] = [f for f in files if not os.path.exists(f)]
                return SimpleNamespace(exit_code=None, duration_ms=None, bytes_out=0,
                                       bytes_err=0, buffers_lost=False,
                                       wait_terminal=lambda t=None: None)

            def cancel(self_inner):
                pass

        del factory
        return _Sup()


def make_api(tmp, executor=None, contract=False, sup=None, limiter=None, cfg=None,
             scope=None, **cfg_kw):
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    sup = sup if sup is not None else RecordingSupFactory()
    api = Api(
        cfg if cfg is not None else make_cfg(tmp, **cfg_kw),
        scope if scope is not None else ScopeStub(),
        NoopAudit(),
        JobRegistry(),
        supervisor_factory=sup,
        limiter=limiter,
        executor=executor,
        contract=contract,
        argv_rules=ArgvRules(prefix=list(TEST_ARGV_PREFIX)),
    )
    api._rv_sup = sup
    return api


def ctx(path, method="POST", body=None, query=None, headers=None, peer_ip="172.18.0.5"):
    return SimpleNamespace(
        path=path, method=method, headers=dict(headers or {}), peer_ip=peer_ip,
        query=dict(query or {}),
        body=(json.dumps(body).encode("utf-8") if body is not None else None),
        bearer="a" * 64,
    )


def call(api, c, identity=IDENT):
    record = {}
    resp = api.serve(c, record, identity)
    return resp.status, resp.json, resp


def err_code(body):
    try:
        return body["error"]["code"]
    except (TypeError, KeyError):
        return None


def approved_token(api, op, payload):
    """Host-side approval written straight into the IntentStore (the path
    the fixed design keeps), then a token issued for it."""
    store = api._gate_store()
    intent = store.create_intent(op, payload)
    assert store.approve(intent["intent_id"])
    tok = store.issue_token(intent["intent_id"])
    assert tok is not None
    return tok["confirmation_token"]


def write_exe(path, text):
    path = pathlib.Path(path)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path
