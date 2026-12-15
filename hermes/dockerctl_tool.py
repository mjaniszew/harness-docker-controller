"""Thin Hermes tool wrapper for the dockerctl v1 API.

Purpose: a THIN mapping only. This module maps tool-call arguments straight
onto ``client.dockerctl_client.DockerCtlClient`` calls and returns the
client's ``ClientResult`` fields verbatim as a plain dict. It holds NO
policy of its own: no retry tuning, no extra error text, no secrets
handling, no logging.

Required deployment paths:

- Secrets are provided through a read-only mount of the directory
  ``/run/secrets/dockerctl`` -- a directory mount, never a file mount --
  holding the files ``token`` and ``ca.crt`` (and ``token.grace`` during
  rotation).
- The daemon base URL has the shape ``https://GATEWAY-HOST:8443``.

Functions (plain functions, no classes; the client is imported lazily
inside each function body): one per client method / daemon route
(dockerctl/routes.py), each taking the connection keywords
``base_url, secrets_dir, token, ca_file`` plus the method's own arguments,
and returning the ClientResult fields as a dict. ``health`` and ``jobs``
additionally accept ``timeout_s`` (per-request deadline).

No token values appear anywhere in this module or in returned dicts.
"""

from typing import Optional


def health(
    base_url: Optional[str] = None,
    secrets_dir: Optional[str] = None,
    token: Optional[str] = None,
    ca_file: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> dict:
    if base_url is None:
        raise ValueError('base_url is required')
    from client.dockerctl_client import DockerCtlClient

    client = DockerCtlClient(base_url, secrets_dir=secrets_dir, token=token,
                             ca_file=ca_file)
    if timeout_s is None:
        result = client.health()
    else:
        result = client.request('GET', '/health', timeout_s=timeout_s)
    return {'ok': result.ok, 'degraded': result.degraded,
            'status': result.status, 'body': result.body,
            'error': result.error, 'guidance': result.guidance,
            'attempts': result.attempts}


def jobs(
    base_url: Optional[str] = None,
    secrets_dir: Optional[str] = None,
    token: Optional[str] = None,
    ca_file: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> dict:
    if base_url is None:
        raise ValueError('base_url is required')
    from client.dockerctl_client import DockerCtlClient

    client = DockerCtlClient(base_url, secrets_dir=secrets_dir, token=token,
                             ca_file=ca_file)
    if timeout_s is None:
        result = client.jobs()
    else:
        result = client.request('GET', '/v1/jobs', timeout_s=timeout_s)
    return {'ok': result.ok, 'degraded': result.degraded,
            'status': result.status, 'body': result.body,
            'error': result.error, 'guidance': result.guidance,
            'attempts': result.attempts}


def _result_dict(result):
    return {'ok': result.ok, 'degraded': result.degraded,
            'status': result.status, 'body': result.body,
            'error': result.error, 'guidance': result.guidance,
            'attempts': result.attempts}


def _make_tool(method_name):
    def tool(base_url: Optional[str] = None, secrets_dir: Optional[str] = None,
             token: Optional[str] = None, ca_file: Optional[str] = None, **params) -> dict:
        if base_url is None:
            raise ValueError('base_url is required')
        from client.dockerctl_client import DockerCtlClient

        client = DockerCtlClient(base_url, secrets_dir=secrets_dir, token=token,
                                 ca_file=ca_file)
        return _result_dict(getattr(client, method_name)(**params))

    tool.__name__ = method_name
    tool.__doc__ = 'Thin mapping onto DockerCtlClient.%s (see its docstring).' % method_name
    return tool


# task 04: every daemon route (dockerctl/routes.py) as a thin function
_METHODS = (
    'version', 'exec', 'exec_status', 'exec_stream', 'exec_cancel', 'run', 'logs',
    'compose', 'confirm_redeem', 'containers', 'container', 'sandbox_create',
    'container_start', 'container_stop', 'container_restart', 'container_delete',
    'container_recreate', 'self_restart', 'self_update',
)
for _name in _METHODS:
    globals()[_name] = _make_tool(_name)
del _name
