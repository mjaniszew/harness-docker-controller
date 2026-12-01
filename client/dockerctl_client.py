"""Standalone hardened client for the dockerctl v1 API.

Stdlib-only and self-contained: safe to copy into an agent image on its own.
It MUST NOT import the host-side ``dockerctl`` package or any sibling module.

Pinned behaviors (plan §6 P4 rows 1-4):

- Bearer token is re-resolved per attempt (explicit constructor token, then
  ``<secrets_dir>/token``, then ``/run/secrets/dockerctl/token``), never
  cached at init, never logged, and the request simply omits the
  Authorization header when no candidate resolves.
- Bounded retries with exponential backoff for transient failures (any 5xx,
  429, or a non-timeout network-level error).
- The single 403 source_network_denied that follows a recreate is absorbed
  exactly once per request, separately from the retry budget; a persistent
  denial stays surfaced.
- Hard per-attempt deadlines; exhausting the budget while timing out raises
  a structured ClientTimeoutError (code "timeout").
- Unreachable daemons yield a degraded ClientResult with actionable
  guidance, never a raw exception.
"""

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request

DEFAULT_SECRETS_TOKEN_PATH = "/run/secrets/dockerctl/token"

_TIMEOUT_EXCEPTIONS = (socket.timeout, TimeoutError)

_UNREACHABLE_GUIDANCE = (
    "Unreachable daemon. A 403 source_network_denied right after a recreate "
    "is the cache refresh, not an outage - the client absorbs the first one "
    "and retries. This degraded report keeps the daemon retry-safe: re-run "
    "the call after verifying the daemon host and port."
)


class DockerCtlClientError(Exception):
    """Structured client error base; carries .code (str) and .message (str)."""

    def __init__(self, message, code="client_error"):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


class ClientTimeoutError(DockerCtlClientError):
    """Hard deadline exceeded (.code == "timeout"); also carries .attempts."""

    def __init__(self, message, code="timeout", attempts=0):
        super().__init__(message, code=code)
        self.attempts = int(attempts)


class ClientResult:
    """Plain result object with attributes exactly:
    ok, degraded, status, body, error, guidance, attempts."""

    __slots__ = ("ok", "degraded", "status", "body", "error", "guidance",
                 "attempts")

    def __init__(self, ok, degraded, status, body, error, guidance, attempts):
        self.ok = bool(ok)
        self.degraded = bool(degraded)
        self.status = status
        self.body = body
        self.error = error
        self.guidance = guidance
        self.attempts = int(attempts)

    def __repr__(self):
        return ("ClientResult(ok=%r, degraded=%r, status=%r, error=%r, "
                "attempts=%d)"
                % (self.ok, self.degraded, self.status, self.error,
                   self.attempts))


def _parse_body(raw):
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        return raw
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _body_error_dict(body):
    if isinstance(body, dict):
        error_field = body.get("error")
        if (isinstance(error_field, dict)
                and isinstance(error_field.get("code"), str)):
            return error_field
    return None


def _is_timeout_exc(exc):
    if isinstance(exc, _TIMEOUT_EXCEPTIONS):
        return True
    return isinstance(getattr(exc, "reason", None), _TIMEOUT_EXCEPTIONS)


def _read_error_body(exc):
    try:
        return exc.read()
    except Exception:
        return b""


def _read_stripped_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeError):
        return ""


def _status_failure_guidance(status, error_code):
    if status == 403 and error_code == "source_network_denied":
        return (
            "A 403 source_network_denied that persists past the one absorbed "
            "attempt is a standing denial, not the recreate cache refresh "
            "('not an outage') that is absorbed once: check the agent source "
            "network and secrets material before retrying."
        )
    if status == 403:
        return (
            "HTTP 403 surfaced immediately (only a source_network_denied "
            "cache refresh after a recreate is absorbed once): inspect the "
            "error body code and fix authorization or network policy before "
            "retrying."
        )
    if status >= 500 or status == 429:
        return (
            "HTTP %d after the bounded retry budget (exponential backoff "
            "exhausted): transient 5xx/429 responses were retried; inspect "
            "the error body and re-run `dockerctl health` before retrying."
            % status
        )
    return (
        "The daemon answered HTTP %d; this status class is not retried by "
        "the client. Inspect the error body for the failure code and the "
        "structured guidance before retrying." % status
    )


class DockerCtlClient:
    """Standalone hardened client; one retry policy, two endpoint helpers.

    All backoff waits go through the ``_sleep`` hook so tests can stub them;
    ``time.sleep`` is only ever called inside ``_sleep``.
    """

    def __init__(self, base_url, secrets_dir=None, token=None, ca_file=None,
                 timeout_s=10.0, max_retries=2, backoff_s=0.5,
                 backoff_max_s=8.0):
        base = str(base_url)
        if base.endswith("/"):
            base = base[:-1]
        self.base_url = base
        self.secrets_dir = secrets_dir
        self.token = token
        self.ca_file = ca_file
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.backoff_s = float(backoff_s)
        self.backoff_max_s = float(backoff_max_s)
        self._ca_context = None

    def request(self, method, path, timeout_s=None):
        """One bounded-retry round trip; returns ClientResult or raises
        ClientTimeoutError only when the hard deadline budget is exhausted.
        Unreachable daemons never raise (degraded ClientResult instead)."""
        per_attempt_timeout = (self.timeout_s if timeout_s is None
                               else float(timeout_s))
        max_attempts = self.max_retries + 1
        absorb_403_used = False
        retry_index = 0
        attempts = 0

        while True:
            req = urllib.request.Request(
                self.base_url + path, method=str(method).upper())
            token = self._resolve_token()
            if token:
                req.add_header("Authorization", "Bearer " + token)
            attempts += 1
            try:
                with urllib.request.urlopen(
                        req, timeout=per_attempt_timeout,
                        context=self._ssl_context()) as resp:
                    status = int(resp.status)
                    body = _parse_body(resp.read())
                body_error = _body_error_dict(body)
                if 200 <= status < 300:
                    return ClientResult(True, False, status, body,
                                        body_error, "", attempts)
                return ClientResult(
                    False, False, status, body, body_error,
                    _status_failure_guidance(
                        status,
                        body_error["code"] if body_error else None),
                    attempts)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                body = _parse_body(_read_error_body(exc))
                body_error = _body_error_dict(body)
                error_code = body_error["code"] if body_error else None
                if status == 403 and error_code == "source_network_denied":
                    if not absorb_403_used:
                        absorb_403_used = True
                        self._sleep(min(self.backoff_s, self.backoff_max_s))
                        continue
                    return ClientResult(
                        False, False, status, body, body_error,
                        _status_failure_guidance(status, error_code),
                        attempts)
                if status >= 500 or status == 429:
                    if attempts < max_attempts:
                        self._sleep(self._backoff(retry_index))
                        retry_index += 1
                        continue
                    error = body_error if body_error is not None else {
                        "code": "http_error",
                        "message": ("HTTP %d without a parseable error body"
                                    % status),
                    }
                    return ClientResult(
                        False, False, status, body, error,
                        _status_failure_guidance(status, error_code),
                        attempts)
                return ClientResult(
                    False, False, status, body, body_error,
                    _status_failure_guidance(status, error_code), attempts)
            except (socket.timeout, TimeoutError) as exc:
                if attempts < max_attempts:
                    self._sleep(self._backoff(retry_index))
                    retry_index += 1
                    continue
                raise self._timeout_error(method, path,
                                          per_attempt_timeout, attempts) \
                    from exc
            except (urllib.error.URLError, OSError) as exc:
                if _is_timeout_exc(exc):
                    if attempts < max_attempts:
                        self._sleep(self._backoff(retry_index))
                        retry_index += 1
                        continue
                    raise self._timeout_error(method, path,
                                              per_attempt_timeout, attempts) \
                        from exc
                if attempts < max_attempts:
                    self._sleep(self._backoff(retry_index))
                    retry_index += 1
                    continue
                detail = getattr(exc, "reason", None) or exc
                return ClientResult(
                    False, True, None, None,
                    {"code": "unreachable",
                     "message": ("the daemon could not be reached: %s"
                                 % (detail,))},
                    _UNREACHABLE_GUIDANCE, attempts)

    def health(self):
        return self.request("GET", "/health")

    def jobs(self):
        return self.request("GET", "/v1/jobs")

    def _resolve_token(self):
        if self.token is not None:
            token = str(self.token).strip()
            if token:
                return token
        if self.secrets_dir:
            token = _read_stripped_file(
                os.path.join(str(self.secrets_dir), "token"))
            if token:
                return token
        return _read_stripped_file(DEFAULT_SECRETS_TOKEN_PATH)

    def _ssl_context(self):
        if self.ca_file and self._ca_context is None:
            self._ca_context = ssl.create_default_context(
                cafile=str(self.ca_file))
        return self._ca_context

    def _backoff(self, retry_index):
        return min(self.backoff_s * (2 ** retry_index), self.backoff_max_s)

    @staticmethod
    def _sleep(seconds):
        time.sleep(seconds)

    @staticmethod
    def _timeout_error(method, path, deadline_s, attempts):
        return ClientTimeoutError(
            "%s %s exceeded the hard deadline of %.3fs per attempt after "
            "%d attempt(s)"
            % (str(method).upper(), path, deadline_s, attempts),
            code="timeout", attempts=attempts)
