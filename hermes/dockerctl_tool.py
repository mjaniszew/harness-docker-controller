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
inside each function body):

- health(base_url=None, secrets_dir=None, token=None, ca_file=None,
  timeout_s=None) -> dict
- jobs(base_url=None, secrets_dir=None, token=None, ca_file=None,
  timeout_s=None) -> dict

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
