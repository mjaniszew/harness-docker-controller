"""P3-fix RED-FIRST tests for MAJOR 8: the compose-file parse surface is
FAIL-OPEN on HEAD -- a PRESENT-but-unreadable compose file yields an empty
or partial doc whose parsed network surface is the empty set, and the
request is then ACCEPTED (202). Verified empirically by the P3 reviewer:

  - PyYAML present (test venv; ABSENT in prod): safe_load raising ANY
    Exception -> `return doc` (empty doc) -> ACCEPTED; a non-dict load
    (None for empty content) falls through to the mini-parser -> ACCEPTED;
  - mini-parser path (prod): garbage and anchor-merge files
    (`&defaults ... <<: *defaults`) produce empty/partial docs -> ACCEPTED.

Binding fix: a PRESENT-but-unparseable compose file FAILS CLOSED with
ComposeScopeError('compose_file_unreadable') at the direct level and maps
to 400 'compose_file_unreadable' on POST /v1/compose (no image: not
gated). The ABSENT-file path (OSError -> empty doc) and CLEAN files are
UNCHANGED (controls).

Fail-closed cases (each written as compose.yaml into the pinned tmp dir):
  a. garbage non-YAML text   -> fail closed (PyYAML ScannerError)
  b. anchor-merge file       -> fail closed (the prod mini-parser cannot
                                resolve the merge; parity guard runs on
                                raw regardless of which path parsed here)
  c. present but EMPTY       -> fail closed
  d. no 'services:' section  -> fail closed
  e. 'services:' with zero service entries -> fail closed
  f. CONTROL clean file (services.agent networks [testnet]) -> parses,
     no raise; API -> 202
  g. CONTROL ABSENT file     -> empty-doc path preserved; API -> 202

Mini-parser parity: monkeypatch.setitem(sys.modules, 'yaml', None)
forces ImportError in _read_compose_doc; the detection then comes from
the mini-parser + readability guard. Cases a-e fail closed; f/g pass.
"""

import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

from tests.fakes import RecordingSupervisorFactory

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


CLEAN_COMPOSE = (
    "services:\n"
    "  agent:\n"
    "    image: bob-the-agent:1.0.3\n"
    "    networks: [testnet]\n"
    # task 07: networks must be declared external + operable
    "networks:\n"
    "  testnet:\n"
    "    external: true\n"
)
ANCHOR_MERGE = (
    "x-defaults: &defaults\n"
    "  restart: always\n"
    "services:\n"
    "  agent:\n"
    "    image: bob-the-agent:1.0.3\n"
    "    <<: *defaults\n"
)

FAIL_CLOSED_FILES = {
    "garbage_yaml": "@@@@ ::|||",
    "anchor_merge": ANCHOR_MERGE,
    "empty_content": "",
    "no_services_section": "networks: {}\n",
    "services_no_entries": "services:\n",
}
FAIL_CASES = tuple(FAIL_CLOSED_FILES)
UNREADABLE = "compose_file_unreadable"


def _make_api(tmp):
    """Api executor-None harness (M7 pattern, limiter=None; the compose
    POST {action: up} surface is NOT confirm-gated)."""
    from dockerctl.api import Api
    from dockerctl.config import ArgvRules
    from dockerctl.jobs import JobRegistry

    cfg = SimpleNamespace(
        server=SimpleNamespace(state_dir=str(tmp)),
        networks=SimpleNamespace(operable=("testnet",)),
        limits=SimpleNamespace(
            ring_buffer_bytes=16, total_buffered_bytes=32, follow_timeout_s=30,
            logs_tail_default=200, logs_tail_max=1000, exec_start_per_min=30,
            concurrent_execs=4, control_ops_per_min=60,
            run_default_ttl_s=600, run_ttl_cap_s=3600,
            compose_ops_per_min=1000000,
        ),
        containers={},
        compose=SimpleNamespace(
            pinned_project_dir=str(tmp), compose_files=["compose.yaml"],
        ),
        images=SimpleNamespace(allow=["bob-the-agent"]),  # task 07: service images checked
    )
    return Api(
        cfg,
        SimpleNamespace(check_target_operable=lambda n: (True, {"testnet"})),
        SimpleNamespace(log=lambda *a, **k: None),
        JobRegistry(),
        supervisor_factory=RecordingSupervisorFactory(),  # task 08: never spawn docker
        limiter=None,
        executor=None,
        contract=False,
        argv_rules=ArgvRules(prefix=["true", "echo", "sleep", "ls", "cat"])  # task 07: default-deny,
    )


def _ctx(body, path="/v1/compose"):
    return SimpleNamespace(
        path=path, method="POST", headers={}, peer_ip="172.18.0.5",
        query={}, body=json.dumps(body).encode("utf-8"),
    )


def _cfile(tmp, content, name="compose.yaml"):
    path = pathlib.Path(tmp) / name
    path.write_text(content)
    return path


# ---- (1) direct level: _read_compose_doc raises ComposeScopeError ----

@pytest.mark.parametrize("case", FAIL_CASES)
def test_M8_direct_unreadable_compose_raises(tmp_path, case):
    """RED: a PRESENT-but-unreadable compose file refuses with
    ComposeScopeError('compose_file_unreadable'); on HEAD it returns an
    accepted empty/partial doc (fail-open)."""
    _cfile(tmp_path, FAIL_CLOSED_FILES[case])
    api = _make_api(tmp_path)
    from dockerctl.compose_scope import ComposeScopeError

    with pytest.raises(ComposeScopeError) as ei:
        api._read_compose_doc(str(tmp_path), "compose.yaml")
    assert ei.value.code == UNREADABLE, (case, str(ei.value))


def test_M8_direct_clean_file_still_parses(tmp_path):
    """CONTROL (f): the clean file parses to the full network surface with
    no raise (both today and after the fix)."""
    _cfile(tmp_path, CLEAN_COMPOSE)
    api = _make_api(tmp_path)
    doc = api._read_compose_doc(str(tmp_path), "compose.yaml")
    from dockerctl.compose_scope import parse_compose_networks

    parsed = parse_compose_networks(doc)
    assert parsed["networks"] == {"testnet"}, parsed


def test_M8_direct_absent_file_empty_doc_preserved(tmp_path):
    """CONTROL (g): the ABSENT-file path still returns the empty doc with
    no raise (fail-open-by-design for a missing file is preserved)."""
    api = _make_api(tmp_path)
    doc = api._read_compose_doc(str(tmp_path), "compose.yaml")
    assert doc.get("services") == {}
    assert doc.get("networks") == {}


# ---- (2) API level: POST /v1/compose {action: up} maps the refusal ----

@pytest.mark.parametrize("case", FAIL_CASES)
def test_M8_api_unreadable_compose_is_400(tmp_path, case):
    """RED: POST /v1/compose {action: up} (no image: not gated) with a
    present-but-unreadable file -> 400 error code compose_file_unreadable;
    on HEAD the same POST is ACCEPTED 202 (fail-open)."""
    _cfile(tmp_path, FAIL_CLOSED_FILES[case])
    api = _make_api(tmp_path)
    resp = api.serve(_ctx({"action": "up"}), {}, "ident:m8")
    assert resp.status == 400, (case, resp.status, getattr(resp, "json", None))
    assert resp.json["error"]["code"] == UNREADABLE, resp.json


def test_M8_api_clean_file_still_202(tmp_path):
    """CONTROL (f): the clean file flows through to the job pipeline (202)."""
    _cfile(tmp_path, CLEAN_COMPOSE)
    api = _make_api(tmp_path)
    resp = api.serve(_ctx({"action": "restart"}), {}, "ident:m8")  # task 07: up is digest-gated
    assert resp.status == 202, (resp.status, getattr(resp, "json", None))


def test_M8_api_absent_file_still_202(tmp_path):
    """CONTROL (g): NO compose.yaml on disk keeps the absent-file behavior
    (empty doc -> accepted 202)."""
    api = _make_api(tmp_path)
    resp = api.serve(_ctx({"action": "restart"}), {}, "ident:m8")  # task 07: up is digest-gated
    assert resp.status == 202, (resp.status, getattr(resp, "json", None))


# ---- (h) mini-parser parity: PyYAML forced absent ----

def _force_miniparser(monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)


@pytest.mark.parametrize("case", FAIL_CASES)
def test_M8_miniparser_parity_unreadable_raises(tmp_path, monkeypatch, case):
    """RED: with PyYAML forced absent (the prod shape) the mini-parser +
    readability guard fail closed on a-e too."""
    _force_miniparser(monkeypatch)
    _cfile(tmp_path, FAIL_CLOSED_FILES[case])
    api = _make_api(tmp_path)
    from dockerctl.compose_scope import ComposeScopeError

    with pytest.raises(ComposeScopeError) as ei:
        api._read_compose_doc(str(tmp_path), "compose.yaml")
    assert ei.value.code == UNREADABLE, (case, str(ei.value))


@pytest.mark.parametrize("case", FAIL_CASES)
def test_M8_miniparser_parity_api_400(tmp_path, monkeypatch, case):
    """RED: the forced-absent mini-parser branch maps the refusal to
    400 compose_file_unreadable on the API surface as well."""
    _force_miniparser(monkeypatch)
    _cfile(tmp_path, FAIL_CLOSED_FILES[case])
    api = _make_api(tmp_path)
    resp = api.serve(_ctx({"action": "up"}), {}, "ident:m8")
    assert resp.status == 400, (case, resp.status, getattr(resp, "json", None))
    assert resp.json["error"]["code"] == UNREADABLE, resp.json


def test_M8_miniparser_parity_clean_file_parses(tmp_path, monkeypatch):
    """CONTROL (f, mini-parser branch): the clean file parses to the full
    network surface with no raise."""
    _force_miniparser(monkeypatch)
    _cfile(tmp_path, CLEAN_COMPOSE)
    api = _make_api(tmp_path)
    doc = api._read_compose_doc(str(tmp_path), "compose.yaml")
    from dockerctl.compose_scope import parse_compose_networks

    parsed = parse_compose_networks(doc)
    assert parsed["networks"] == {"testnet"}, parsed


def test_M8_miniparser_parity_absent_file_empty_doc(tmp_path, monkeypatch):
    """CONTROL (g, mini-parser branch): the absent-file empty-doc path is
    preserved identically."""
    _force_miniparser(monkeypatch)
    api = _make_api(tmp_path)
    doc = api._read_compose_doc(str(tmp_path), "compose.yaml")
    assert doc.get("services") == {}
    assert doc.get("networks") == {}


@pytest.mark.parametrize("target", ("clean", "absent"))
def test_M8_miniparser_parity_api_controls_202(tmp_path, monkeypatch, target):
    """CONTROLS (f/g, mini-parser branch) on the API surface: 202."""
    _force_miniparser(monkeypatch)
    if target == "clean":
        _cfile(tmp_path, CLEAN_COMPOSE)
    api = _make_api(tmp_path)
    resp = api.serve(_ctx({"action": "restart"}), {}, "ident:m8")  # task 07: up is digest-gated
    assert resp.status == 202, (target, resp.status, getattr(resp, "json", None))
