# WP1 RED tests: plan row 36 final + thin client wrapper contract.
#
# Binding contract pinned here (WP2 delivers dockerctl/client.py):
#   from dockerctl.client import DockerCtlClient
#   DockerCtlClient(base, token, cafile)
#       A STD LIB thin HTTPS client: Bearer token auth, CA verification via
#       cafile, NO override headers and no payload massaging — it maps
#       one method per endpoint and returns (status, parsed_body) tuples:
#         exec(argv, container)                POST /v1/exec        -> (202, {"job_id":...})
#         stream(job_id, resume_from_stdout=None)
#                                              GET /v1/exec/{id}/stream -> iterator[str lines (JSONL)]
#         status(job_id)                       GET /v1/exec/{id}     -> (200, status shape)
#         cancel(job_id)                       DELETE /v1/exec/{id}  -> (200, {...})
#         run(image=..., argv=...)             POST /v1/run          -> (202, {"container_id","job_id"})
#         logs(container=...)                  GET /v1/logs          -> (200, {container, lines, truncated})
#         jobs()                               GET /v1/jobs          -> (200, non-empty list of job dicts)
#   Failure paths carry the structured error shape
#   {"error": {"code", "message": str, "fields": dict}}.
#
# Drives the REAL contract daemon over TLS (loopback allowed by the fixture
# ini); the stdlib client sends no X-Override-Source-IP seam header.

import json
import pathlib
import time

import pytest


def assert_error_shape(body):
    # Row 36 final: structured error shape on every failure path.
    assert isinstance(body, dict) and set(body) == {"error"}
    err = body["error"]
    assert isinstance(err, dict) and set(err) == {"code", "message", "fields"}
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str)
    assert isinstance(err["fields"], dict)


@pytest.fixture()
def client(fake_daemon, contract_env):
    # task 04 (intentional): dockerctl/client.py (second client) was deleted;
    # the contract rows run on the standalone agent-side client instead.
    fake_daemon.ensure_started()
    from client.dockerctl_client import DockerCtlClient

    cafile = str(pathlib.Path(contract_env.certs_dir) / "ca.crt")
    return DockerCtlClient(contract_env.base_url, token=contract_env.token, ca_file=cafile)


def test_client_exec_full_flow(client):
    res = client.exec(["true"], container="bob-the-agent")
    assert res.status == 202, res
    job_id = res.body["job_id"]
    events = client.exec_stream(job_id).body
    assert events, "stream yielded no events"
    terminal = events[-1]
    assert set(terminal) == {"exit_code", "duration_ms"} and terminal["exit_code"] == 0
    stat = client.exec_status(job_id)
    assert stat.status == 200 and stat.body["state"] == "exited" and stat.body["job_id"] == job_id


def test_client_run_flow_jobs_and_cancel(client):
    res = client.run("bob-the-agent:1.0.4", ["true"])
    assert res.status == 202, res
    assert set(res.body) == {"container_id", "job_id", "container", "network"}
    sleeper = client.exec(["sleep", "30"], container="bob-the-agent")
    assert sleeper.status == 202, sleeper
    jobs = client.jobs()
    assert jobs.status == 200 and isinstance(jobs.body["jobs"], list) and jobs.body["jobs"]
    cancelled = client.exec_cancel(sleeper.body["job_id"])
    assert cancelled.status == 200, cancelled
    assert client.exec_status(sleeper.body["job_id"]).body["state"] == "cancelled"
    time.sleep(0.3)


def test_client_error_paths_carry_shape(client):
    res = client.exec(["disallowed-arg"], container="bob-the-agent")
    assert res.status == 400 and res.error["code"] == "argv_not_allowed", res
    assert_error_shape(res.body)
    res = client.exec_cancel("no-such-job-000")
    assert 400 <= res.status < 500
    assert_error_shape(res.body)
