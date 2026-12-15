"""Authoritative v1 route table (task 04).

Every route the daemon dispatches is listed here with the name of the
agent-side client method (client/dockerctl_client.py), which is also the CLI
subcommand (underscores -> dashes) and the Hermes function. A test fails when
a route is missing from any of the three surfaces or is not dispatched.
"""

ROUTES = [
    {"verb": "GET", "path": "/health", "client": "health"},
    {"verb": "GET", "path": "/v1/version", "client": "version"},
    {"verb": "GET", "path": "/v1/jobs", "client": "jobs"},
    {"verb": "POST", "path": "/v1/exec", "client": "exec"},
    {"verb": "GET", "path": "/v1/exec/{job_id}", "client": "exec_status"},
    {"verb": "GET", "path": "/v1/exec/{job_id}/stream", "client": "exec_stream"},
    {"verb": "DELETE", "path": "/v1/exec/{job_id}", "client": "exec_cancel"},
    {"verb": "POST", "path": "/v1/run", "client": "run"},
    {"verb": "GET", "path": "/v1/logs", "client": "logs"},
    {"verb": "POST", "path": "/v1/compose", "client": "compose"},
    {"verb": "POST", "path": "/v1/confirm", "client": "confirm_redeem"},
    {"verb": "GET", "path": "/v1/containers", "client": "containers"},
    {"verb": "POST", "path": "/v1/containers", "client": "sandbox_create"},
    {"verb": "GET", "path": "/v1/containers/{name}", "client": "container"},
    {"verb": "DELETE", "path": "/v1/containers/{name}", "client": "container_delete"},
    {"verb": "POST", "path": "/v1/containers/{name}/start", "client": "container_start"},
    {"verb": "POST", "path": "/v1/containers/{name}/stop", "client": "container_stop"},
    {"verb": "POST", "path": "/v1/containers/{name}/restart", "client": "container_restart"},
    {"verb": "POST", "path": "/v1/containers/{name}/recreate", "client": "container_recreate"},
    {"verb": "POST", "path": "/v1/self/restart", "client": "self_restart"},
    {"verb": "POST", "path": "/v1/self/update", "client": "self_update"},
]
