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

Task 04 (RV-10/RV-23):
- One method per daemon route (dockerctl/routes.py is the route table; the
  CLI subcommands and Hermes functions mirror these names).
- TLS trust: explicit ``ca_file``, else ``<secrets_dir>/ca.crt``, else
  ``/run/secrets/dockerctl/ca.crt``. An ``https`` base URL with no CA FAILS
  CLOSED (ClientResult error ``no_ca``) - never a silent system-trust fallback.
- Mutating requests (POST/DELETE) are retried ONLY when they carry an
  ``Idempotency-Key``; route helpers send a fresh key by default (pass
  ``idempotency_key=`` to control it). The daemon replays a repeated key
  instead of executing twice.
"""

import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_SECRETS_TOKEN_PATH = "/run/secrets/dockerctl/token"
DEFAULT_SECRETS_CA_PATH = "/run/secrets/dockerctl/ca.crt"
DEFAULT_SECRETS_BASE_URL_PATH = "/run/secrets/dockerctl/base_url"
_MUTATING = ("POST", "DELETE", "PUT", "PATCH")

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
        if not base_url:
            # task 09: env-free config for agents whose child processes get a
            # filtered environment - the deployment publishes base_url next to
            # the token and CA in the read-only secrets dir
            candidates = []
            if secrets_dir:
                candidates.append(os.path.join(str(secrets_dir), "base_url"))
            candidates.append(DEFAULT_SECRETS_BASE_URL_PATH)
            for path in candidates:
                base_url = _read_stripped_file(path)
                if base_url:
                    break
        if not base_url:
            raise DockerCtlClientError(
                "no daemon base URL: pass base_url, set DOCKERCTL_BASE_URL, or provide "
                "<secrets_dir>/base_url (%s)" % DEFAULT_SECRETS_BASE_URL_PATH,
                code="no_base_url")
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
        self._ca_context_file = None

    def request(self, method, path, timeout_s=None, json_body=None,
                headers=None, idempotency_key=None):
        """One bounded-retry round trip; returns ClientResult or raises
        ClientTimeoutError only when the hard deadline budget is exhausted.
        Unreachable daemons never raise (degraded ClientResult instead).
        POST/DELETE are retried only with an idempotency_key (RV-23)."""
        method = str(method).upper()
        per_attempt_timeout = (self.timeout_s if timeout_s is None
                               else float(timeout_s))
        retryable = method not in _MUTATING or bool(idempotency_key)
        max_attempts = (self.max_retries + 1) if retryable else 1
        absorb_403_used = False
        retry_index = 0
        attempts = 0
        context = None
        if self.base_url.lower().startswith("https://"):
            context = self._ssl_context()
            if context is None:
                return ClientResult(
                    False, False, None, None,
                    {"code": "no_ca",
                     "message": "no CA bundle: pass ca_file, or provide "
                                "<secrets_dir>/ca.crt or %s" % DEFAULT_SECRETS_CA_PATH},
                    "TLS trust is never taken from the system store; mount "
                    "the dockerctl secrets directory (token + ca.crt).", 0)
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")

        while True:
            req = urllib.request.Request(
                self.base_url + path, data=data, method=method)
            token = self._resolve_token()
            if token:
                req.add_header("Authorization", "Bearer " + token)
            if data is not None:
                req.add_header("Content-Type", "application/json")
            if idempotency_key:
                req.add_header("Idempotency-Key", str(idempotency_key))
            for hkey, hval in (headers or {}).items():
                req.add_header(str(hkey), str(hval))
            attempts += 1
            try:
                with urllib.request.urlopen(
                        req, timeout=per_attempt_timeout,
                        context=context) as resp:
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

    # ---- route helpers (one per daemon route; see dockerctl/routes.py) ----

    @staticmethod
    def _key(idempotency_key):
        return idempotency_key or uuid.uuid4().hex

    @staticmethod
    def _q(value):
        return urllib.parse.quote(str(value), safe="")

    def _mutate(self, method, path, body, idempotency_key=None):
        return self.request(method, path, json_body=body,
                            idempotency_key=self._key(idempotency_key))

    @staticmethod
    def _drop_none(body):
        return {k: v for k, v in body.items() if v is not None}

    def health(self):
        return self.request("GET", "/health")

    def version(self):
        return self.request("GET", "/v1/version")

    def jobs(self):
        return self.request("GET", "/v1/jobs")

    def exec(self, argv, container, timeout_s=None, idempotency_key=None):
        return self._mutate("POST", "/v1/exec", self._drop_none(
            {"container": container, "argv": list(argv), "timeout_s": timeout_s}),
            idempotency_key)

    def exec_status(self, job_id):
        return self.request("GET", "/v1/exec/%s" % self._q(job_id))

    def exec_stream(self, job_id, resume_from_stdout=None, resume_from_stderr=None,
                    timeout_s=None):
        """NDJSON events -> ClientResult.body as a list of dicts."""
        query = self._drop_none({"resume_from_stdout": resume_from_stdout,
                                 "resume_from_stderr": resume_from_stderr})
        path = "/v1/exec/%s/stream" % self._q(job_id)
        if query:
            path += "?" + urllib.parse.urlencode(query)
        res = self.request("GET", path, timeout_s=timeout_s)
        if res.ok and isinstance(res.body, str):
            events = []
            for line in res.body.splitlines():
                line = line.strip()
                if line:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        events.append({"raw": line})
            res.body = events
        elif res.ok and isinstance(res.body, dict):
            res.body = [res.body]
        return res

    def exec_cancel(self, job_id, idempotency_key=None):
        return self.request("DELETE", "/v1/exec/%s" % self._q(job_id),
                            idempotency_key=self._key(idempotency_key))

    def run(self, image, argv, ttl_s=None, network=None, env=None, workdir=None,
            workspace=None, workspace_readonly=None, idempotency_key=None):
        """workspace: a project path as THIS container sees it (e.g.
        /app/projects/foo), bind-mounted at /workspace in the run container."""
        return self._mutate("POST", "/v1/run", self._drop_none(
            {"image": image, "argv": list(argv), "ttl_s": ttl_s, "network": network,
             "env": env, "workdir": workdir, "workspace": workspace,
             "workspace_readonly": workspace_readonly}), idempotency_key)

    def logs(self, container, tail=None, since=None, follow=False, timeout_s=None):
        query = self._drop_none({"container": container, "tail": tail, "since": since,
                                 "follow": "1" if follow else None})
        res = self.request("GET", "/v1/logs?" + urllib.parse.urlencode(query),
                           timeout_s=timeout_s)
        if follow and res.ok and isinstance(res.body, str):
            res.body = [json.loads(l) for l in res.body.splitlines() if l.strip()]
        return res

    def compose(self, action, service=None, image=None, pull=None, compose_file=None,
                confirmation_token=None, idempotency_key=None):
        return self._mutate("POST", "/v1/compose", self._drop_none(
            {"action": action, "service": service, "image": image, "pull": pull,
             "compose_file": compose_file, "confirmation_token": confirmation_token}),
            idempotency_key)

    def confirm_redeem(self, intent_id, idempotency_key=None):
        """Redeem a HOST-approved intent for a one-time confirmation token
        (the agent can never approve; see RUNBOOK section M)."""
        return self._mutate("POST", "/v1/confirm", {"intent_id": intent_id}, idempotency_key)

    def containers(self):
        return self.request("GET", "/v1/containers")

    def container(self, name):
        return self.request("GET", "/v1/containers/%s" % self._q(name))

    def sandbox_create(self, image, argv=None, env=None, workdir=None, network=None,
                       name_suffix=None, workspace=None, workspace_readonly=None,
                       idempotency_key=None):
        return self._mutate("POST", "/v1/containers", self._drop_none(
            {"image": image, "argv": list(argv) if argv is not None else None, "env": env,
             "workdir": workdir, "network": network, "name_suffix": name_suffix,
             "workspace": workspace, "workspace_readonly": workspace_readonly}),
            idempotency_key)

    def container_start(self, name, idempotency_key=None):
        return self._mutate("POST", "/v1/containers/%s/start" % self._q(name), {},
                            idempotency_key)

    def container_stop(self, name, idempotency_key=None):
        return self._mutate("POST", "/v1/containers/%s/stop" % self._q(name), {},
                            idempotency_key)

    def container_restart(self, name, idempotency_key=None):
        return self._mutate("POST", "/v1/containers/%s/restart" % self._q(name), {},
                            idempotency_key)

    def container_delete(self, name, confirmation_token=None, idempotency_key=None):
        body = self._drop_none({"confirmation_token": confirmation_token})
        return self.request("DELETE", "/v1/containers/%s" % self._q(name),
                            json_body=body or None,
                            idempotency_key=self._key(idempotency_key))

    def container_recreate(self, name, image=None, confirmation_token=None,
                           idempotency_key=None):
        return self._mutate("POST", "/v1/containers/%s/recreate" % self._q(name),
                            self._drop_none({"image": image,
                                             "confirmation_token": confirmation_token}),
                            idempotency_key)

    def self_restart(self, idempotency_key=None):
        """The daemon restarts THIS container ~1 s after answering; poll
        health() afterwards (the first call may absorb one 403)."""
        return self._mutate("POST", "/v1/self/restart", {}, idempotency_key)

    def self_update(self, image, confirmation_token=None, idempotency_key=None):
        return self._mutate("POST", "/v1/self/update", self._drop_none(
            {"image": image, "confirmation_token": confirmation_token}), idempotency_key)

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

    def _resolve_ca(self):
        if self.ca_file:
            return str(self.ca_file)
        candidates = []
        if self.secrets_dir:
            candidates.append(os.path.join(str(self.secrets_dir), "ca.crt"))
        candidates.append(DEFAULT_SECRETS_CA_PATH)
        for path in candidates:
            if os.path.isfile(path):
                return path
        return None

    def _ssl_context(self):
        cafile = self._resolve_ca()
        if cafile is None:
            return None
        if self._ca_context is None or self._ca_context_file != cafile:
            self._ca_context = ssl.create_default_context(cafile=cafile)
            self._ca_context_file = cafile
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
