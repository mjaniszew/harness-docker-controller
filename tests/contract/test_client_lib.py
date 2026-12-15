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
    fake_daemon.ensure_started()
    from dockerctl.client import DockerCtlClient

    cafile = str(pathlib.Path(contract_env.certs_dir) / "ca.crt")
    return DockerCtlClient(contract_env.base_url, contract_env.token, cafile)


def test_client_exec_full_flow(client):
    # One full exec flow through the client lib: start -> stream -> terminal
    # exit 0 -> status exited.
    status, body = client.exec(["true"], "bob-the-agent")
    assert status == 202, (status, body)
    job_id = body["job_id"]

    lines = list(client.stream(job_id))
    assert lines, "stream yielded no lines"
    parsed = [json.loads(ln) for ln in lines]
    terminal = parsed[-1]
    assert set(terminal) == {"exit_code", "duration_ms"}
    assert terminal["exit_code"] == 0

    status, stat = client.status(job_id)
    assert status == 200
    assert stat["state"] == "exited"
    assert stat["exit_code"] == 0
    assert stat["job_id"] == job_id


def test_client_run_flow_jobs_and_cancel(client):
    # One full run flow through the client lib plus the jobs() list shape
    # and cancel/status round trip.
    status, body = client.run(image="bob-the-agent:1.0.4", argv=["true"])
    assert status == 202, (status, body)
    assert set(body) == {"container_id", "job_id", "container", "network"}

    # A live sleep job so jobs() has a guaranteed-active member.
    status, exec_body = client.exec(["sleep", "30"], "bob-the-agent")
    assert status == 202, exec_body
    sleep_job = exec_body["job_id"]

    status, jobs = client.jobs()
    assert status == 200, jobs
    assert isinstance(jobs, list) and len(jobs) >= 1
    assert all(isinstance(job, dict) and "job_id" in job for job in jobs)

    status, cancelled = client.cancel(sleep_job)
    assert status == 200, cancelled
    status, stat = client.status(sleep_job)
    assert status == 200
    assert stat["state"] == "cancelled"

    time.sleep(0.3)  # settled before any later cap-sensitive work


def test_client_error_paths_carry_shape(client):
    # Failure paths via the thin client still return structured errors:
    # argv rejection and cancelling an unknown job.
    status, body = client.exec(["disallowed-arg"], "bob-the-agent")
    assert status == 400, (status, body)
    assert body["error"]["code"] == "argv_not_allowed"
    assert_error_shape(body)

    status, body = client.cancel("no-such-job-000")
    assert status >= 400 and status < 500, (status, body)
    assert_error_shape(body)
