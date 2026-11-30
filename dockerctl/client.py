"""Thin stdlib HTTPS client for the dockerctl v1 API (no extra headers)."""

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request


class DockerCtlClient:
    """One method per endpoint; returns (status, parsed_body) tuples.

    Bearer token auth; CA verification from cafile; never sends override
    headers of any kind.
    """

    def __init__(self, base_url, token=None, cafile=None, timeout=10):
        self._base = str(base_url).rstrip("/")
        self._token = token
        self._timeout = timeout
        if cafile:
            self._ctx = ssl.create_default_context(cafile=str(cafile))
        else:
            self._ctx = ssl.create_default_context()

    def _request(self, method, path, body=None, timeout=None):
        req = urllib.request.Request(self._base + path, method=method)
        if self._token:
            req.add_header("Authorization", "Bearer " + str(self._token))
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(
                req, data=data, timeout=timeout if timeout is not None else self._timeout,
                context=self._ctx,
            ) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", "replace")
        try:
            return status, json.loads(raw)
        except (ValueError, TypeError):
            return status, raw

    def exec(self, argv, container, timeout_s=None):
        body = {"argv": list(argv), "container": container}
        if timeout_s is not None:
            body["timeout_s"] = timeout_s
        return self._request("POST", "/v1/exec", body)

    def run(self, image, argv, ttl_s=None):
        body = {"image": image, "argv": list(argv)}
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        return self._request("POST", "/v1/run", body)

    def status(self, job_id):
        return self._request("GET", "/v1/exec/%s" % job_id)

    def cancel(self, job_id):
        return self._request("DELETE", "/v1/exec/%s" % job_id)

    def logs(self, container, tail=None):
        query = "?container=%s" % urllib.parse.quote(str(container), safe="")
        if tail is not None:
            query += "&tail=%s" % int(tail)
        return self._request("GET", "/v1/logs" + query)

    def jobs(self):
        status, body = self._request("GET", "/v1/jobs")
        if isinstance(body, dict) and "jobs" in body:
            return status, body["jobs"]
        return status, body

    def stream(self, job_id, resume_from_stdout=None):
        query = ""
        if resume_from_stdout is not None:
            query = "?resume_from_stdout=%s" % int(resume_from_stdout)
        return self._stream_lines(
            "GET", "/v1/exec/%s/stream%s" % (str(job_id), query)
        )

    def _stream_lines(self, method, path, timeout=None):
        """Iterates JSONL lines (str); yields at least the terminal event."""
        req = urllib.request.Request(self._base + path, method=method)
        if self._token:
            req.add_header("Authorization", "Bearer " + str(self._token))

        def _gen(resp):
            try:
                with resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", "replace").strip()
                        if line:
                            yield line
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        try:
            resp = urllib.request.urlopen(
                req,
                timeout=timeout if timeout is not None else 60.0,
                context=self._ctx,
            )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")

            def _error_gen():
                for line in body.splitlines():
                    if line.strip():
                        yield line.strip()

            return _error_gen()
        return _gen(resp)
