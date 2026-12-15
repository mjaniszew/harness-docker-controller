#!/usr/bin/env python3
"""E2E scenario driver for dockerctl. Runs INSIDE the harness container
(or the out-of-network container for scenario 10). Stdlib only.

Usage: python scenarios.py <scenario-name>

Environment:
  E2E_BASE_URL   https://<gateway-ip>:<port>
  E2E_CA         CA bundle path      (default /run/secrets/dockerctl/ca.crt)
  E2E_TOKEN_FILE bearer token path   (default /run/secrets/dockerctl/token)
  E2E_SHARED     writable dir shared with the host orchestrator (job ids etc.)
  E2E_TARGET     sibling target container name
  E2E_OUTSIDER   out-of-network container name (matches [containers] regex)

Every request is printed as: request line, redacted auth header, body,
response status and response body. The token is redacted to 6 chars.
"""

import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("E2E_BASE_URL", "").rstrip("/")
CA = os.environ.get("E2E_CA", "/run/secrets/dockerctl/ca.crt")
TOKEN_FILE = os.environ.get("E2E_TOKEN_FILE", "/run/secrets/dockerctl/token")
SHARED = os.environ.get("E2E_SHARED", "/e2e-shared")
TARGET = os.environ.get("E2E_TARGET", "dctl-e2e-target")
OUTSIDER = os.environ.get("E2E_OUTSIDER", "dctl-e2e-outsider")
RUN_IMAGE = os.environ.get("E2E_RUN_IMAGE", "dctl-e2e-alpine:1")
EXIT3_IMAGE = os.environ.get("E2E_EXIT3_IMAGE", "dctl-e2e-alpine:exit3")
SLEEPER_IMAGE = os.environ.get("E2E_SLEEPER_IMAGE", "dctl-e2e-alpine:sleeper")


def token():
    with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def redact(tok):
    if tok is None:
        return "<none>"
    return tok[:6] + "...(redacted, len=%d)" % len(tok)


def out(line=""):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def header(title):
    out("")
    out("=" * 72)
    out("== " + title)
    out("== at " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    out("=" * 72)


def _ctx():
    return ssl.create_default_context(cafile=CA)


LAST_HEADERS = {}  # response headers of the most recent req() (task 04: Idempotent-Replay)


def req(method, path, body=None, tok="DEFAULT", timeout=30, quiet=False, headers=None):
    """One raw request; returns (status, parsed_body_or_text). Never retries.
    The response headers are left in LAST_HEADERS."""
    if tok == "DEFAULT":
        tok = token()
    url = BASE + path
    r = urllib.request.Request(url, method=method)
    if tok is not None:
        r.add_header("Authorization", "Bearer " + tok)
    for hk, hv in (headers or {}).items():
        r.add_header(hk, hv)
    LAST_HEADERS.clear()
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        r.add_header("Content-Type", "application/json")
    if not quiet:
        out("> %s %s" % (method, url))
        out(">   Authorization: Bearer %s" % redact(tok))
        for hk, hv in (headers or {}).items():
            out(">   %s: %s" % (hk, hv))
        if body is not None:
            out(">   body: %s" % json.dumps(body))
    status = None
    text = ""
    ctype = ""
    try:
        with urllib.request.urlopen(r, data=data, timeout=timeout, context=_ctx()) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", "replace")
            ctype = resp.headers.get("Content-Type", "")
            LAST_HEADERS.update({k.lower(): v for k, v in resp.headers.items()})
    except urllib.error.HTTPError as exc:
        status = exc.code
        text = exc.read().decode("utf-8", "replace")
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        if exc.headers:
            LAST_HEADERS.update({k.lower(): v for k, v in exc.headers.items()})
    except Exception as exc:  # connection-level failure: record it
        if not quiet:
            out("< CONNECTION ERROR: %r" % (exc,))
        return None, repr(exc)
    parsed = text
    if "json" in ctype and "ndjson" not in ctype:
        try:
            parsed = json.loads(text)
        except ValueError:
            pass
    if not quiet:
        out("< %s  (Content-Type: %s)" % (status, ctype))
        if isinstance(parsed, (dict, list)):
            shown = parsed
            if isinstance(parsed, dict) and parsed.get("confirmation_token"):
                shown = dict(parsed)
                shown["confirmation_token"] = redact(parsed["confirmation_token"])
            out("< " + json.dumps(shown, indent=2).replace("\n", "\n< "))
        else:
            out("< " + str(parsed).rstrip("\n").replace("\n", "\n< "))
    return status, parsed


def verdict(name, ok, evidence):
    out("")
    out("RESULT %s: %s -- %s" % (name, "PASS" if ok else "FAIL", evidence))


def save(name, value):
    with open(os.path.join(SHARED, name), "w", encoding="utf-8") as fh:
        fh.write(str(value))


def load(name):
    with open(os.path.join(SHARED, name), "r", encoding="utf-8") as fh:
        return fh.read().strip()


def poll_job(job_id, deadline_s=30):
    end = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < end:
        status, body = req("GET", "/v1/exec/%s" % job_id, quiet=True)
        last = (status, body)
        if status == 200 and isinstance(body, dict) and body.get("state") != "running":
            break
        time.sleep(0.5)
    out("-- final poll of job %s:" % job_id)
    return req("GET", "/v1/exec/%s" % job_id)


# ---------------------------------------------------------------- scenarios

def s01_health_version():
    header("01 GET /health (no token) + GET /v1/version")
    s1, b1 = req("GET", "/health", tok=None)
    s2, b2 = req("GET", "/v1/version")
    ok = s1 == 200 and s2 == 200 and isinstance(b2, dict) and "version" in b2
    verdict("01", ok, "health=%s %s; version=%s %s" % (s1, b1, s2, b2))


def s02_bad_token():
    header("02 bad token / missing token -> 401")
    bad = secrets.token_hex(32)
    s1, b1 = req("GET", "/v1/version", tok=bad)
    s2, b2 = req("GET", "/v1/jobs", tok=None)
    s3, b3 = req("GET", "/v1/jobs", tok="not-hex")
    codes = [s1, s2, s3]
    ok = codes == [401, 401, 401]
    verdict("02", ok, "statuses=%s code=%s" % (codes, (b1 or {}).get("error", {}).get("code")
                                                 if isinstance(b1, dict) else b1))


_CT_RE = re.compile(r'("confirmation_token"\s*:\s*")([^"]{6})[^"]*(")')


def scrub(text):
    """Redact the bearer token and any confirmation token in free text."""
    text = str(text)
    try:
        tok = token()
    except OSError:
        tok = ""
    if tok:
        text = text.replace(tok, redact(tok))
    return _CT_RE.sub(lambda m: m.group(1) + m.group(2) + '...(redacted)' + m.group(3), text)


def _client_mod():
    if "/opt/client" not in sys.path:
        sys.path.insert(0, "/opt/client")
    import dockerctl_client  # noqa: E402
    return dockerctl_client


def _ecode(res_or_err):
    err = res_or_err.error if hasattr(res_or_err, "error") else res_or_err
    return (err or {}).get("code") if isinstance(err, dict) else None


class _Tally:
    """Per-method status table for scenario 03."""

    def __init__(self):
        self.rows = []

    def add(self, surface, method, ok, detail):
        self.rows.append((surface, method, bool(ok), detail))
        out("   [%s] %-18s %s  %s" % (surface, method, "ok " if ok else "BAD", scrub(detail)))

    def failed(self):
        return [(s, m) for s, m, ok, _ in self.rows if not ok]


def _py_poll(c, job_id, deadline_s=60):
    end = time.monotonic() + deadline_s
    res = None
    while time.monotonic() < end:
        res = c.exec_status(job_id)
        if res.ok and isinstance(res.body, dict) and res.body.get("state") != "running":
            break
        time.sleep(0.5)
    return res


def _job_done(res, want_exit=0):
    b = res.body if res is not None and isinstance(res.body, dict) else {}
    return b.get("state") == "exited" and b.get("exit_code") == want_exit, \
        "state=%s exit=%s" % (b.get("state"), b.get("exit_code"))


def _s03_python(t):
    """Every DockerCtlClient route method (self_restart: existence only)."""
    m = _client_mod()
    c = m.DockerCtlClient(BASE, secrets_dir="/run/secrets/dockerctl")
    out("-- python: DockerCtlClient(%s, secrets_dir=/run/secrets/dockerctl) (CA from <secrets_dir>/ca.crt)" % BASE)
    r = c.health(); t.add("py", "health", r.ok and r.status == 200, "%s %s" % (r.status, r.body))
    r = c.version(); t.add("py", "version", r.ok and "version" in (r.body or {}), "%s %s" % (r.status, r.body))
    r = c.jobs(); t.add("py", "jobs", r.ok and "jobs" in (r.body or {}), "%s jobs=%d" % (
        r.status, len((r.body or {}).get("jobs") or [])))
    r = c.exec(["echo", "py03-exec"], container=TARGET, timeout_s=20)
    t.add("py", "exec", r.status == 202 and bool((r.body or {}).get("job_id")), "%s %s" % (r.status, r.body))
    jid = (r.body or {}).get("job_id") if isinstance(r.body, dict) else None
    if jid:
        st = _py_poll(c, jid)
        ok, d = _job_done(st)
        t.add("py", "exec_status", st.ok and ok, "%s %s" % (st.status, d))
        ev = c.exec_stream(jid)
        txt = "".join(e.get("data", "") for e in (ev.body or []) if isinstance(e, dict))
        t.add("py", "exec_stream", ev.ok and isinstance(ev.body, list) and "py03-exec" in txt,
              "%s %d events stdout=%r" % (ev.status, len(ev.body or []), txt.strip()))
        cn = c.exec_cancel(jid)
        t.add("py", "exec_cancel", cn.status == 200 and (cn.body or {}).get("job_id") == jid,
              "%s %s (job already finished: state is kept)" % (cn.status, cn.body))
    r = c.run(RUN_IMAGE, ["echo", "py03-run"], ttl_s=20)
    ok = r.status == 202 and isinstance(r.body, dict)
    if ok:
        st = _py_poll(c, r.body["job_id"])
        ok, d = _job_done(st)
        ev = c.exec_stream(r.body["job_id"])
        txt = "".join(e.get("data", "") for e in (ev.body or []) if isinstance(e, dict))
        ok = ok and "py03-run" in txt
        d = "202 %s %s stdout=%r" % (r.body.get("container"), d, txt.strip())
    else:
        d = "%s %s" % (r.status, r.body)
    t.add("py", "run", ok, d)
    r = c.logs(TARGET, tail=3)
    t.add("py", "logs", r.ok and bool((r.body or {}).get("lines")), "%s lines=%s" % (
        r.status, (r.body or {}).get("lines") if isinstance(r.body, dict) else r.body))
    r = c.compose("logs")
    ok = r.status == 202 and isinstance(r.body, dict) and bool(r.body.get("job_id"))
    d = "%s %s" % (r.status, r.body)
    if ok:
        st = _py_poll(c, r.body["job_id"], deadline_s=60)
        ok, d2 = _job_done(st)
        d += " job " + d2
    t.add("py", "compose(logs)", ok, d)
    r = c.confirm_redeem("int-e2e03-unknown")
    t.add("py", "confirm_redeem", r.status == 403 and _ecode(r) == "confirm_expired",
          "%s %s (unknown intent)" % (r.status, _ecode(r)))
    r = c.containers()
    names = [x.get("name") for x in ((r.body or {}).get("containers") or [])] if isinstance(r.body, dict) else []
    t.add("py", "containers", r.ok and TARGET in names, "%s names=%s" % (r.status, names))
    r = c.container(TARGET)
    t.add("py", "container", r.ok and (r.body or {}).get("name") == TARGET, "%s name=%s state=%s owned=%s" % (
        r.status, (r.body or {}).get("name"), (r.body or {}).get("state"), (r.body or {}).get("owned")))
    _lifecycle_py(t, c, "py03")
    r = c.container_recreate(TARGET)
    t.add("py", "container_recreate", r.status == 403 and _ecode(r) == "not_compose_service",
          "%s %s (target is not a compose service)" % (r.status, _ecode(r)))
    r = c.self_update("evil.example/not-allowed:1")
    t.add("py", "self_update", r.status == 400 and _ecode(r) == "image_not_allowed",
          "%s %s (non-allowlisted image; real updates are 15/16)" % (r.status, _ecode(r)))
    t.add("py", "self_restart", callable(getattr(c, "self_restart", None)),
          "method present, NOT called (scenario 14 restarts the harness)")
    return c, m


def _lifecycle_py(t, c, suffix):
    name = "dockerctl-sbx-" + suffix
    r = c.sandbox_create(SLEEPER_IMAGE, argv=["echo", "x"], name_suffix=suffix)
    t.add("py", "sandbox_create", r.status == 201 and (r.body or {}).get("container") == name,
          "%s %s" % (r.status, r.body))
    for verb in ("stop", "start", "restart"):
        r = getattr(c, "container_" + verb)(name)
        ok = r.status == 202 and isinstance(r.body, dict) and r.body.get("action") == verb
        d = "%s %s" % (r.status, r.body)
        if ok:
            st = _py_poll(c, r.body["job_id"])
            ok, d2 = _job_done(st)
            d = "202 job %s" % d2
        t.add("py", "container_" + verb, ok, d)
    r = c.container_delete(name)
    t.add("py", "container_delete", r.status == 200 and (r.body or {}).get("removed") is True,
          "%s %s (owned sandbox: no approval)" % (r.status, r.body))


def _cli(args, idem=None):
    """Run client/dockerctl; returns (rc, parsed JSON from stdout or stderr)."""
    env = dict(os.environ)
    env["DOCKERCTL_BASE_URL"] = BASE
    env["DOCKERCTL_SECRETS_DIR"] = "/run/secrets/dockerctl"
    for k in ("DOCKERCTL_TOKEN", "DOCKERCTL_CA_FILE"):
        env.pop(k, None)
    cmd = [sys.executable, "/opt/client/dockerctl"]
    if idem:
        cmd += ["--idempotency-key", idem]
    cmd += list(args)
    out("$ dockerctl %s" % " ".join(cmd[2:]))
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    raw = p.stdout.strip() or p.stderr.strip()
    out("  rc=%s %s" % (p.returncode, scrub(raw)[:600]))
    try:
        parsed = json.loads(raw.splitlines()[-1]) if raw else None
    except ValueError:
        parsed = raw
    return p.returncode, parsed


def _cli_poll(job_id, deadline_s=60):
    end = time.monotonic() + deadline_s
    rc, j = None, None
    while time.monotonic() < end:
        rc, j = _cli(["exec-status", job_id])
        b = (j or {}).get("body") if isinstance(j, dict) else None
        if rc == 0 and isinstance(b, dict) and b.get("state") != "running":
            return rc, b
        time.sleep(0.5)
    return rc, (j or {}).get("body") if isinstance(j, dict) else j


def _cli_err(j):
    return ((j or {}).get("error") or {}).get("code") if isinstance(j, dict) else None


def _cli_body(j):
    return (j or {}).get("body") if isinstance(j, dict) else None


def _s03_cli(t):
    """Every CLI subcommand (self-restart: --help only)."""
    for sub in ("health", "version", "jobs"):
        rc, j = _cli([sub])
        t.add("cli", sub, rc == 0 and (j or {}).get("status") == 200, "rc=%s status=%s" % (rc, (j or {}).get("status")))
    rc, j = _cli(["exec", "--timeout-s", "20", TARGET, "--", "echo", "cli03-exec"])
    jid = (_cli_body(j) or {}).get("job_id")
    t.add("cli", "exec", rc == 0 and bool(jid), "rc=%s job=%s" % (rc, jid))
    if jid:
        rc, b = _cli_poll(jid)
        t.add("cli", "exec-status", rc == 0 and (b or {}).get("state") == "exited" and (b or {}).get("exit_code") == 0,
              "rc=%s state=%s exit=%s" % (rc, (b or {}).get("state"), (b or {}).get("exit_code")))
        rc, j = _cli(["exec-stream", jid])
        evs = _cli_body(j) or []
        txt = "".join(e.get("data", "") for e in evs if isinstance(e, dict))
        t.add("cli", "exec-stream", rc == 0 and "cli03-exec" in txt, "rc=%s stdout=%r" % (rc, txt.strip()))
        rc, j = _cli(["exec-cancel", jid])
        t.add("cli", "exec-cancel", rc == 0 and (_cli_body(j) or {}).get("job_id") == jid,
              "rc=%s %s" % (rc, _cli_body(j)))
    rc, j = _cli(["run", "--ttl-s", "20", RUN_IMAGE, "--", "echo", "cli03-run"])
    rb = _cli_body(j) or {}
    ok = rc == 0 and bool(rb.get("job_id"))
    d = "rc=%s %s" % (rc, rb)
    if ok:
        prc, pb = _cli_poll(rb["job_id"])
        src, sj = _cli(["exec-stream", rb["job_id"]])
        txt = "".join(e.get("data", "") for e in (_cli_body(sj) or []) if isinstance(e, dict))
        ok = (pb or {}).get("state") == "exited" and (pb or {}).get("exit_code") == 0 and "cli03-run" in txt
        d = "rc=0 %s state=%s exit=%s stdout=%r" % (rb.get("container"), (pb or {}).get("state"),
                                                    (pb or {}).get("exit_code"), txt.strip())
    t.add("cli", "run", ok, d)
    rc, j = _cli(["logs", "--tail", "3", TARGET])
    t.add("cli", "logs", rc == 0 and bool((_cli_body(j) or {}).get("lines")), "rc=%s lines=%s" % (
        rc, (_cli_body(j) or {}).get("lines")))
    rc, j = _cli(["compose", "logs"])
    cb = _cli_body(j) or {}
    ok = rc == 0 and bool(cb.get("job_id"))
    d = "rc=%s %s" % (rc, cb)
    if ok:
        prc, pb = _cli_poll(cb["job_id"])
        ok = (pb or {}).get("state") == "exited" and (pb or {}).get("exit_code") == 0
        d += " job state=%s exit=%s" % ((pb or {}).get("state"), (pb or {}).get("exit_code"))
    t.add("cli", "compose logs", ok, d)
    rc, j = _cli(["confirm-redeem", "int-e2e03-cli-unknown"])
    t.add("cli", "confirm-redeem", rc == 1 and (j or {}).get("status") == 403 and _cli_err(j) == "confirm_expired",
          "rc=%s %s %s" % (rc, (j or {}).get("status"), _cli_err(j)))
    rc, j = _cli(["containers"])
    names = [x.get("name") for x in ((_cli_body(j) or {}).get("containers") or [])]
    t.add("cli", "containers", rc == 0 and TARGET in names, "rc=%s names=%s" % (rc, names))
    rc, j = _cli(["container", TARGET])
    t.add("cli", "container", rc == 0 and (_cli_body(j) or {}).get("name") == TARGET, "rc=%s state=%s" % (
        rc, (_cli_body(j) or {}).get("state")))
    name = "dockerctl-sbx-cli03"
    rc, j = _cli(["sandbox-create", "--argv", '["echo","x"]', "--name-suffix", "cli03", SLEEPER_IMAGE])
    t.add("cli", "sandbox-create", rc == 0 and (j or {}).get("status") == 201
          and (_cli_body(j) or {}).get("container") == name, "rc=%s %s" % (rc, _cli_body(j)))
    for verb in ("stop", "start", "restart"):
        rc, j = _cli(["container-" + verb, name])
        b = _cli_body(j) or {}
        ok = rc == 0 and b.get("action") == verb
        d = "rc=%s %s" % (rc, b)
        if ok:
            prc, pb = _cli_poll(b["job_id"])
            ok = (pb or {}).get("state") == "exited" and (pb or {}).get("exit_code") == 0
            d = "rc=0 job state=%s exit=%s" % ((pb or {}).get("state"), (pb or {}).get("exit_code"))
        t.add("cli", "container-" + verb, ok, d)
    rc, j = _cli(["container-delete", name])
    t.add("cli", "container-delete", rc == 0 and (_cli_body(j) or {}).get("removed") is True,
          "rc=%s %s" % (rc, _cli_body(j)))
    rc, j = _cli(["container-recreate", TARGET])
    t.add("cli", "container-recreate", rc == 1 and (j or {}).get("status") == 403
          and _cli_err(j) == "not_compose_service", "rc=%s %s %s" % (rc, (j or {}).get("status"), _cli_err(j)))
    rc, j = _cli(["self-update", "evil.example/not-allowed:1"])
    t.add("cli", "self-update", rc == 1 and (j or {}).get("status") == 400 and _cli_err(j) == "image_not_allowed",
          "rc=%s %s %s" % (rc, (j or {}).get("status"), _cli_err(j)))
    p = subprocess.run([sys.executable, "/opt/client/dockerctl", "self-restart", "--help"],
                       capture_output=True, text=True, timeout=30)
    out("$ dockerctl self-restart --help\n  rc=%s %s" % (p.returncode, p.stdout.strip().replace("\n", " | ")))
    t.add("cli", "self-restart", p.returncode == 0 and "self-restart" in p.stdout,
          "--help rc=%s (NOT called; scenario 14 covers it)" % p.returncode)


def _s03_idempotency(m):
    """(a) replay, (b) conflict, (c) https without a CA -> no_ca, zero requests."""
    res = {}
    key = "e2e03-idem-" + secrets.token_hex(6)
    body = {"container": TARGET, "argv": ["echo", "idem03"], "timeout_s": 20}
    out("-- (a) two identical POST /v1/exec with Idempotency-Key %s" % key)
    s1, b1 = req("POST", "/v1/exec", body, headers={"Idempotency-Key": key})
    h1 = LAST_HEADERS.get("idempotent-replay")
    s2, b2 = req("POST", "/v1/exec", body, headers={"Idempotency-Key": key})
    h2 = LAST_HEADERS.get("idempotent-replay")
    js, jb = req("GET", "/v1/jobs")
    j1 = (b1 or {}).get("job_id") if isinstance(b1, dict) else None
    j2 = (b2 or {}).get("job_id") if isinstance(b2, dict) else None
    rows = [x for x in ((jb or {}).get("jobs") or []) if x.get("job_id") == j1] if isinstance(jb, dict) else []
    ok_a = s1 == 202 and s2 == 202 and j1 and j1 == j2 and h1 is None and h2 == "true" and len(rows) <= 1
    res["a_exec"] = (ok_a, "exec x2 -> %s/%s job_id %s==%s replay-header first=%s second=%s; /v1/jobs rows for it=%d" % (
        s1, s2, j1, j2, h1, h2, len(rows)))
    if j1:
        poll_job(j1)
    out("-- (a') two identical POST /v1/run (sleeper, alive ~30 s) with one key: /v1/jobs must list ONE run job")
    rkey = "e2e03-idem-run-" + secrets.token_hex(6)
    rbody = {"image": SLEEPER_IMAGE, "argv": ["echo", "x"], "ttl_s": 40}
    r1, rb1 = req("POST", "/v1/run", rbody, headers={"Idempotency-Key": rkey})
    rh1 = LAST_HEADERS.get("idempotent-replay")
    r2, rb2 = req("POST", "/v1/run", rbody, headers={"Idempotency-Key": rkey})
    rh2 = LAST_HEADERS.get("idempotent-replay")
    js, jb = req("GET", "/v1/jobs")
    rj1 = (rb1 or {}).get("job_id") if isinstance(rb1, dict) else None
    rj2 = (rb2 or {}).get("job_id") if isinstance(rb2, dict) else None
    runs = [x for x in ((jb or {}).get("jobs") or []) if x.get("kind") == "run"] if isinstance(jb, dict) else []
    mine = [x for x in runs if x.get("job_id") == rj1]
    ok_a2 = r1 == 202 and r2 == 202 and rj1 and rj1 == rj2 and rh1 is None and rh2 == "true" \
        and len(mine) == 1 and len(runs) == 1 and (rb1 or {}).get("container") == (rb2 or {}).get("container")
    res["a_run"] = (ok_a2, "run x2 -> %s/%s job_id %s==%s container=%s replay-header=%s/%s; live run jobs=%d (this one=%d)" % (
        r1, r2, rj1, rj2, (rb1 or {}).get("container") if isinstance(rb1, dict) else None, rh1, rh2,
        len(runs), len(mine)))
    if rj1:
        save("idem_run_job", rj1)
        save("idem_run_container", (rb1 or {}).get("container"))
        out("-- cancel the replayed run job (removes its container):")
        req("DELETE", "/v1/exec/%s" % rj1)
    out("-- (b) same key %s, different argv -> 409 idempotency_conflict" % key)
    s3, b3 = req("POST", "/v1/exec", {"container": TARGET, "argv": ["echo", "idem03-other"], "timeout_s": 20},
                 headers={"Idempotency-Key": key})
    res["b_conflict"] = (s3 == 409 and _code(b3) == "idempotency_conflict",
                         "same key, other argv -> %s %s reason=%s" % (
                             s3, _code(b3), ((b3 or {}).get("error") or {}).get("fields") if isinstance(b3, dict) else b3))
    out("-- (c) https base URL, no CA anywhere (empty secrets_dir, ca_file unset, DEFAULT_SECRETS_CA_PATH patched missing)")
    import tempfile
    calls = []
    real_urlopen = m.urllib.request.urlopen
    saved_default = m.DEFAULT_SECRETS_CA_PATH

    def counting(*a, **kw):
        calls.append(a[0] if a else None)
        return real_urlopen(*a, **kw)

    with tempfile.TemporaryDirectory() as empty:
        m.DEFAULT_SECRETS_CA_PATH = os.path.join(empty, "missing-ca.crt")
        m.urllib.request.urlopen = counting
        try:
            nc = m.DockerCtlClient(BASE, secrets_dir=empty, token="0" * 64)
            r_h = nc.health()
            r_x = nc.exec(["echo", "x"], container=TARGET)
        finally:
            m.urllib.request.urlopen = real_urlopen
            m.DEFAULT_SECRETS_CA_PATH = saved_default
    out("   health -> %r error=%s" % (r_h, r_h.error))
    out("   exec   -> %r error=%s" % (r_x, r_x.error))
    res["c_no_ca"] = (_ecode(r_h) == "no_ca" and _ecode(r_x) == "no_ca" and r_h.attempts == 0
                      and r_x.attempts == 0 and r_h.status is None and len(calls) == 0,
                      "health/exec -> %s/%s attempts=%d/%d urlopen calls=%d" % (
                          _ecode(r_h), _ecode(r_x), r_h.attempts, r_x.attempts, len(calls)))
    return res


def s03_client():
    header("03 EVERY client method (python DockerCtlClient) + EVERY CLI subcommand + idempotency + CA fail-closed")
    t = _Tally()
    out("-- PYTHON CLIENT")
    _c, m = _s03_python(t)
    out("")
    out("-- CLI (client/dockerctl, DOCKERCTL_SECRETS_DIR=/run/secrets/dockerctl)")
    _s03_cli(t)
    out("")
    idem = _s03_idempotency(m)
    out("")
    out("-- per-method status (%d calls):" % len(t.rows))
    for surface, meth, ok, detail in t.rows:
        out("   %-4s %-20s %s" % (surface, meth, "PASS" if ok else "FAIL"))
    for k, (ok, ev) in sorted(idem.items()):
        out("   idem %-20s %s  %s" % (k, "PASS" if ok else "FAIL", ev))
        verdict("03-idem-%s" % k, ok, ev)
    py = sorted({mm for s_, mm, _, _ in t.rows if s_ == "py"})
    cli = sorted({mm for s_, mm, _, _ in t.rows if s_ == "cli"})
    bad = t.failed()
    verdict("03", not bad, "%d python methods + %d CLI subcommands exercised, failures=%s" % (
        len(py), len(cli), bad or "none"))


def s03b_pydantic_ai():
    """pydantic-ai adapter against the REAL daemon. Phase 1 ends with
    DeferredToolRequests (remove_container on the victim is confirm-gated);
    the HOST approves (run_e2e.sh), signalled via <shared>/pai_approved;
    phase 2 resumes in this same process."""
    header("03b pydantic-ai DockerCtl capability (FunctionModel) against the real daemon")
    from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults
    import pydantic_ai
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel
    m = _client_mod()
    from pydantic_ai_dockerctl import DockerCtl
    out("pydantic_ai %s" % getattr(pydantic_ai, "__version__", "?"))
    victim = os.environ.get("E2E_VICTIM", "dctl-e2e-victim")
    sbx = "dockerctl-sbx-pai03b"
    client = m.DockerCtlClient(BASE, secrets_dir="/run/secrets/dockerctl")

    def dump(messages, start=0):
        for msg in messages[start:]:
            for p in getattr(msg, "parts", []):
                if isinstance(p, ToolCallPart):
                    out("   tool-call   %s id=%s args=%s" % (p.tool_name, p.tool_call_id, scrub(p.args)))
                elif isinstance(p, ToolReturnPart):
                    out("   tool-return %s id=%s -> %s" % (p.tool_name, p.tool_call_id, scrub(p.content)[:700]))
                elif isinstance(p, TextPart):
                    out("   text        %s" % scrub(p.content)[:300])

    def returns(messages):
        return {p.tool_call_id: p.content for msg in messages for p in getattr(msg, "parts", [])
                if isinstance(p, ToolReturnPart)}

    # (i) read-only tools
    def model_i(messages, info):
        if not returns(messages):
            return ModelResponse(parts=[ToolCallPart("docker_health", {}, tool_call_id="e2e03b-health"),
                                        ToolCallPart("list_containers", {}, tool_call_id="e2e03b-list")])
        return ModelResponse(parts=[TextPart("read-only checks done")])

    agent_i = Agent(FunctionModel(model_i), output_type=[str, DeferredToolRequests],
                    capabilities=[DockerCtl(client)])
    out("-- (i) docker_health + list_containers")
    r_i = agent_i.run_sync("check the daemon")
    dump(r_i.all_messages())
    ret = returns(r_i.all_messages())
    h, lst = ret.get("e2e03b-health") or {}, ret.get("e2e03b-list") or {}
    names = [x.get("name") for x in ((lst.get("body") or {}).get("containers") or [])] if isinstance(lst, dict) else []
    ok_i = isinstance(h, dict) and h.get("ok") is True and isinstance(lst, dict) and lst.get("ok") is True \
        and victim in names
    verdict("03b-i", ok_i, "docker_health ok=%s; list_containers ok=%s (%d containers, victim listed=%s); output=%r" % (
        (h or {}).get("ok"), (lst or {}).get("ok"), len(names), victim in names, r_i.output))

    # (ii) sandbox + gated removal of the victim + sandbox cleanup
    def model_ii(messages, info):
        rr = returns(messages)
        if "e2e03b-sbx" not in rr:
            return ModelResponse(parts=[ToolCallPart(
                "create_sandbox", {"image": SLEEPER_IMAGE, "argv": ["echo", "x"], "name_suffix": "pai03b"},
                tool_call_id="e2e03b-sbx")])
        if "e2e03b-victim" not in rr:
            return ModelResponse(parts=[ToolCallPart("remove_container", {"name": victim},
                                                     tool_call_id="e2e03b-victim")])
        if "e2e03b-sbxrm" not in rr:
            return ModelResponse(parts=[ToolCallPart("remove_container", {"name": sbx},
                                                     tool_call_id="e2e03b-sbxrm")])
        return ModelResponse(parts=[TextPart("victim removed after host approval; sandbox cleaned up")])

    agent_ii = Agent(FunctionModel(model_ii), output_type=[str, DeferredToolRequests],
                     capabilities=[DockerCtl(client)])
    out("-- (ii) phase 1: create_sandbox, then remove_container(%s) (confirm-gated)" % victim)
    r1 = agent_ii.run_sync("make a sandbox, then remove %s" % victim)
    msgs1 = r1.all_messages()
    dump(msgs1)
    reqs = r1.output
    sbx_ret = returns(msgs1).get("e2e03b-sbx") or {}
    meta = (getattr(reqs, "metadata", None) or {}).get("e2e03b-victim") or {}
    intent = meta.get("intent_id")
    approvals = [c.tool_call_id for c in (getattr(reqs, "approvals", None) or [])]
    out("   output type=%s approvals=%s metadata=%s" % (type(reqs).__name__, approvals, meta))
    ok_p1 = isinstance(reqs, DeferredToolRequests) and approvals == ["e2e03b-victim"] and bool(intent) \
        and meta.get("op") == "containers.delete" and "dockerctl-confirm approve %s" % intent == meta.get("approve_command") \
        and isinstance(sbx_ret, dict) and (sbx_ret.get("body") or {}).get("container") == sbx
    verdict("03b-phase1", ok_p1, "sandbox=%s; run ended with %s approvals=%s intent=%s op=%s" % (
        (sbx_ret.get("body") or {}).get("container") if isinstance(sbx_ret, dict) else sbx_ret,
        type(reqs).__name__, approvals, intent, meta.get("op")))
    if not intent:
        save("pai_intent", "NONE")
        return
    save("pai_intent", intent)
    out("-- waiting for the HOST to approve %s (signal file %s/pai_approved)" % (intent, SHARED))
    flag = os.path.join(SHARED, "pai_approved")
    end = time.monotonic() + 180
    while time.monotonic() < end and not os.path.exists(flag):
        time.sleep(0.5)
    if not os.path.exists(flag):
        verdict("03b", False, "host never signalled approval")
        return
    out("-- (ii) phase 2: resume with DeferredToolResults(approvals={e2e03b-victim: True}, metadata=requests.metadata)")
    r2 = agent_ii.run_sync(message_history=msgs1, deferred_tool_results=DeferredToolResults(
        approvals={"e2e03b-victim": True}, metadata=reqs.metadata))
    msgs2 = r2.all_messages()
    dump(msgs2, start=len(msgs1))
    rr = returns(msgs2)
    vr, sr = rr.get("e2e03b-victim") or {}, rr.get("e2e03b-sbxrm") or {}
    ok_v = isinstance(vr, dict) and vr.get("ok") is True and (vr.get("body") or {}).get("removed") is True
    ok_s = isinstance(sr, dict) and sr.get("ok") is True and (sr.get("body") or {}).get("removed") is True
    calls = [p.tool_name for msg in msgs2 for p in getattr(msg, "parts", []) if isinstance(p, ToolCallPart)]
    verdict("03b", ok_v and ok_s and isinstance(r2.output, str) and calls.count("remove_container") == 2,
            "resumed: remove_container(%s) -> ok=%s body=%s; remove_container(%s) (owned) -> ok=%s body=%s; "
            "tool calls=%s; output=%r" % (victim, vr.get("ok") if isinstance(vr, dict) else vr,
                                          vr.get("body") if isinstance(vr, dict) else None, sbx,
                                          sr.get("ok") if isinstance(sr, dict) else sr,
                                          sr.get("body") if isinstance(sr, dict) else None, calls, r2.output))


def s04_exec():
    header("04 exec into sibling %s: uname -a, echo hi (+ poll + stream)" % TARGET)
    ok = True
    evidence = []
    for argv in (["uname", "-a"], ["echo", "hi"]):
        s, b = req("POST", "/v1/exec", {"container": TARGET, "argv": argv, "timeout_s": 20})
        if s != 202:
            ok = False
            evidence.append("%s -> %s" % (argv, s))
            continue
        jid = b["job_id"]
        ps, pb = poll_job(jid)
        ss, sb = req("GET", "/v1/exec/%s/stream" % jid)
        state = pb.get("state") if isinstance(pb, dict) else None
        exit_code = pb.get("exit_code") if isinstance(pb, dict) else None
        good = ps == 200 and state == "exited" and exit_code == 0 and ss == 200
        if argv[0] == "echo":
            good = good and "hi" in str(sb)
        else:
            good = good and "Linux" in str(sb)
        ok = ok and good
        evidence.append("%s state=%s exit=%s stream_has_output=%s" % (
            " ".join(argv), state, exit_code, ("hi" in str(sb)) if argv[0] == "echo" else ("Linux" in str(sb))))
    # DELETE on a finished job (cancel surface), informational only
    verdict("04", ok, "; ".join(evidence))


def _follow_lines(path, timeout=40):
    """Stream an NDJSON follow response line by line, recording the arrival
    time of each line. Returns (status, transfer-encoding, [(t, line)])."""
    url = BASE + path
    tok = token()
    r = urllib.request.Request(url, method="GET")
    r.add_header("Authorization", "Bearer " + tok)
    out("> GET %s" % url)
    out(">   Authorization: Bearer %s" % redact(tok))
    t0 = time.monotonic()
    got = []
    try:
        with urllib.request.urlopen(r, timeout=timeout, context=_ctx()) as resp:
            status = resp.status
            te = resp.headers.get("Transfer-Encoding", "")
            out("< %s  (Content-Type: %s, Transfer-Encoding: %s)" % (
                status, resp.headers.get("Content-Type", ""), te))
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\n")
                dt = time.monotonic() - t0
                got.append((dt, line))
                out("< [+%5.2fs] %s" % (dt, line))
    except urllib.error.HTTPError as exc:
        out("< %s %s" % (exc.code, exc.read().decode("utf-8", "replace")))
        return exc.code, "", got
    except Exception as exc:
        out("< CONNECTION ERROR: %r" % (exc,))
        return None, "", got
    return status, te, got


def s05_logs():
    header("05 logs tail + since + streamed follow (follow_timeout_s from ini) for %s" % TARGET)
    s1, b1 = req("GET", "/v1/logs?container=%s&tail=5" % TARGET)
    lines = b1.get("lines") if isinstance(b1, dict) else None
    out("-- since=3 (non-follow, tail=50): only the last ~3 s of tick lines")
    s3, b3 = req("GET", "/v1/logs?container=%s&tail=50&since=3" % TARGET)
    since_lines = (b3.get("lines") or []) if isinstance(b3, dict) else []
    since_ok = s3 == 200 and 1 <= len(since_lines) <= 4
    out("-- follow with tail=2: lines must keep coming after the 2-line window is full")
    t0 = time.monotonic()
    s2, te, got = _follow_lines("/v1/logs?container=%s&tail=2&follow=1" % TARGET)
    dt = time.monotonic() - t0
    out("-- follow returned after %.2fs" % dt)
    data, end_ev, bad = [], None, 0
    first_t = last_t = None
    for t, line in got:
        try:
            ev = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if ev.get("event") == "chunk":
            data.append(ev.get("data"))
            first_t = t if first_t is None else first_t
            last_t = t
        elif ev.get("event") == "end":
            end_ev = ev
    ticks = [d for d in data if str(d).startswith("tick ")]
    dups = len(data) - len(set(data))
    try:
        nums = [int(str(d).split()[1]) for d in ticks]
    except (IndexError, ValueError):
        nums = []
    monotonic_ok = nums == sorted(nums) and len(nums) == len(ticks)
    ended_last = bool(got) and got[-1][1] == '{"event":"end","reason":"timeout"}'
    streamed = first_t is not None and last_t is not None and (last_t - first_t) >= 2.0
    follow_ok = s2 == 200 and "chunked" in te.lower() and len(set(ticks)) > 2 and dups == 0 \
        and monotonic_ok and bad == 0 and end_ev == {"event": "end", "reason": "timeout"} and ended_last \
        and streamed
    ok = s1 == 200 and bool(lines) and since_ok and follow_ok
    verdict("05", ok, "tail lines=%s; since=3 -> %s %d lines %s; follow %s TE=%s: %d distinct ticks %s, "
            "dups=%d, ordered=%s, first chunk +%.1fs last chunk +%.1fs, end=%s in %.1fs" % (
                lines, s3, len(since_lines), since_lines, s2, te or "-", len(set(ticks)),
                nums, dups, monotonic_ok, first_t or -1, last_t or -1, end_ev, dt))


def s06a_run():
    header("06a POST /v1/run ephemeral %s echo run-marker-e2e ttl_s=12" % RUN_IMAGE)
    s, b = req("POST", "/v1/run", {"image": RUN_IMAGE, "argv": ["echo", "run-marker-e2e"], "ttl_s": 12})
    if s == 202 and isinstance(b, dict):
        save("run_job_id", b.get("job_id"))
        save("run_container_id", b.get("container_id"))
    ok_shape = s == 202 and isinstance(b, dict) and set(b) == {"job_id", "container_id", "container", "network"}
    time.sleep(2)
    out("-- job status 2s after create:")
    if s == 202:
        req("GET", "/v1/exec/%s" % b.get("job_id"))
    req("GET", "/v1/jobs")
    verdict("06a", ok_shape, "run accepted status=%s body=%s" % (s, b))


def _stream_text(job_id):
    """(status, {stream: concatenated data}, last event) of a job stream."""
    s, b = req("GET", "/v1/exec/%s/stream" % job_id)
    data = {"stdout": "", "stderr": ""}
    last = None
    for line in str(b).splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        last = ev
        if ev.get("stream") in data:
            data[ev["stream"]] += ev.get("data", "")
    return s, data, last


def s06b_run_after_ttl():
    header("06b /v1/run job: real state, exit code and captured output")
    jid = load("run_job_id")
    s, b = poll_job(jid, deadline_s=20)
    ss, data, last = _stream_text(jid)
    req("GET", "/v1/jobs")
    st = b if isinstance(b, dict) else {}
    ok = st.get("state") == "exited" and st.get("exit_code") == 0 and "run-marker-e2e" in data["stdout"]
    verdict("06b", ok, "state=%r exit_code=%r stdout=%r terminal=%s" % (
        st.get("state"), st.get("exit_code"), data["stdout"].strip(), last))


def s06c_run_nonzero_exit():
    header("06c /v1/run with an image whose entrypoint writes stderr and exits 3 (%s)" % EXIT3_IMAGE)
    s, b = req("POST", "/v1/run", {"image": EXIT3_IMAGE, "argv": ["echo", "x"], "ttl_s": 20})
    if s != 202:
        verdict("06c", False, "run not accepted: %s %s" % (s, b))
        return
    ps, pb = poll_job(b["job_id"], deadline_s=20)
    ss, data, last = _stream_text(b["job_id"])
    st = pb if isinstance(pb, dict) else {}
    ok = st.get("state") == "exited" and st.get("exit_code") == 3 and "err-marker" in data["stderr"] \
        and isinstance(last, dict) and last.get("exit_code") == 3
    verdict("06c", ok, "state=%r exit_code=%r stderr=%r terminal=%s" % (
        st.get("state"), st.get("exit_code"), data["stderr"].strip(), last))


def s06d_run_alive_reachable():
    header("06d a live /v1/run container is reachable via /v1/logs and /v1/exec, then cancelled (%s)" % SLEEPER_IMAGE)
    s, b = req("POST", "/v1/run", {"image": SLEEPER_IMAGE, "argv": ["echo", "x"], "ttl_s": 60})
    if s != 202:
        verdict("06d", False, "run not accepted: %s %s" % (s, b))
        return
    name = b.get("container")
    save("sleeper_container", name)
    time.sleep(3)
    ls, lb = req("GET", "/v1/logs?container=%s&tail=20" % name)
    alive = ls == 200 and "alive" in json.dumps(lb)
    es, eb = req("POST", "/v1/exec", {"container": name, "argv": ["cat", "/etc/hostname"]})
    exec_ok = False
    if es == 202:
        ps, pb = poll_job(eb["job_id"], deadline_s=20)
        exec_ok = isinstance(pb, dict) and pb.get("state") == "exited" and pb.get("exit_code") == 0
    cs, cb = req("DELETE", "/v1/exec/%s" % b["job_id"])
    cancelled = cs == 200 and isinstance(cb, dict) and cb.get("state") == "cancelled"
    ss, data, last = _stream_text(b["job_id"])
    verdict("06d", alive and exec_ok and cancelled and "alive" in data["stdout"],
            "logs=%s alive=%s; exec cat /etc/hostname ok=%s; cancel=%s %s; captured stdout=%r" % (
                ls, alive, exec_ok, cs, (cb or {}).get("state") if isinstance(cb, dict) else cb,
                data["stdout"].strip()))


def s07a_compose_restart():
    header("07a POST /v1/compose action=restart (self-restart of the harness project)")
    s, b = req("POST", "/v1/compose", {"action": "restart"})
    if s == 202:
        save("compose_restart_job", b.get("job_id"))
    verdict("07a", s == 202, "compose restart accepted status=%s body=%s" % (s, b))


def s07b_after_restart():
    header("07b after self-restart: compose job status + stream (from the restarted harness)")
    jid = load("compose_restart_job")
    ps, pb = poll_job(jid, deadline_s=60)
    ss, sb = req("GET", "/v1/exec/%s/stream" % jid)
    ok = ps == 200 and isinstance(pb, dict) and pb.get("state") == "exited" and pb.get("exit_code") == 0
    verdict("07b", ok, "compose job state=%s exit=%s" % (
        pb.get("state") if isinstance(pb, dict) else pb,
        pb.get("exit_code") if isinstance(pb, dict) else None))


def s08_confirm():
    header("08 confirm gate: compose down -> confirm_required -> agent tries to self-approve (must be refused)")
    s1, b1 = req("POST", "/v1/compose", {"action": "down"})
    intent = None
    if isinstance(b1, dict):
        intent = (b1.get("error") or {}).get("fields", {}).get("intent_id")
    out("-- intent_id = %r" % intent)
    if intent:
        save("confirm_intent", intent)
    out("-- (control) request a token BEFORE approval:")
    s2, b2 = req("POST", "/v1/confirm", {"intent_id": intent})
    out("-- self-approval attempt using the agent bearer token (task 01: must be 403):")
    s3, b3 = req("POST", "/v1/confirm", {"approve": intent})
    out("-- token issuance after the refused self-approval (must still be 403):")
    s4, b4 = req("POST", "/v1/confirm", {"intent_id": intent})
    code3 = (b3.get("error") or {}).get("code") if isinstance(b3, dict) else None
    ok = s1 == 403 and bool(intent) and s2 == 403 and s3 == 403 \
        and code3 == "approval_not_allowed" and s4 == 403
    verdict("08", ok, "down=%s confirm_required; pre-approval token=%s; approve(agent token)=%s %s; token after attempt=%s" % (
        s1, s2, s3, code3, s4))


def s08b_no_host_approval():
    header("08b compose down without host approval stays gated")
    s, b = req("POST", "/v1/compose", {"action": "down"})
    code = (b.get("error") or {}).get("code") if isinstance(b, dict) else None
    verdict("08b", s == 403 and code == "confirm_required",
            "compose down (no approval) -> %s %s" % (s, code))


def s08c_after_host_approval():
    header("08c after HOST-side approval (dockerctl-confirm via docker exec): redeem token -> compose down (last step)")
    intent = load("confirm_intent")
    s1, b1 = req("POST", "/v1/confirm", {"intent_id": intent}, quiet=True)
    tok = b1.get("confirmation_token") if isinstance(b1, dict) else None
    out("> POST %s/v1/confirm {\"intent_id\": %r}" % (BASE, intent))
    out("< %s confirmation_token=%s" % (s1, redact(tok) if tok else b1))
    s1b, b1b = req("POST", "/v1/confirm", {"intent_id": intent})
    out("-- second token for the same approval (must be 403): %s" % s1b)
    body = {"action": "down", "confirmation_token": tok}
    out("> POST %s/v1/compose" % BASE)
    out(">   body: %s" % json.dumps({"action": "down", "confirmation_token": redact(tok) if tok else None}))
    s2, b2 = req("POST", "/v1/compose", body, quiet=True)
    out("< %s" % s2)
    out("< " + json.dumps(b2, indent=2).replace("\n", "\n< ") if isinstance(b2, dict) else "< %s" % b2)
    if s2 == 202:
        save("compose_down_job", b2.get("job_id"))
    verdict("08c", s1 == 201 and bool(tok) and s1b == 403 and s2 == 202,
            "token after host approval=%s; reissue=%s; compose down with token=%s" % (s1, s1b, s2))


def s09_scope():
    header("09 scope enforcement: unlisted name, regex-matching but off-network, shell argv")
    s1, b1 = req("POST", "/v1/exec", {"container": "dctl-e2e-unlisted", "argv": ["echo", "x"]})
    s2, b2 = req("POST", "/v1/exec", {"container": OUTSIDER, "argv": ["echo", "x"]})
    s3, b3 = req("GET", "/v1/logs?container=%s&tail=1" % OUTSIDER)
    s4, b4 = req("POST", "/v1/exec", {"container": TARGET, "argv": ["sh", "-c", "id"]})
    s5, b5 = req("POST", "/v1/exec", {"container": "dctl-e2e-target-ghost", "argv": ["echo", "x"]})
    # task 07 (RV-21): shell by absolute path / via a wrapper is denied too
    s6, b6 = req("POST", "/v1/exec", {"container": TARGET, "argv": ["/bin/sh", "-c", "id"]})
    s7, b7 = req("POST", "/v1/exec", {"container": TARGET, "argv": ["env", "sh", "-c", "id"]})

    def code(b):
        return (b.get("error") or {}).get("code") if isinstance(b, dict) else b

    def cause(b):
        return ((b.get("error") or {}).get("fields") or {}).get("cause") if isinstance(b, dict) else None

    ok = (s1, code(b1)) == (403, "scope_denied") and (s2, code(b2)) == (403, "scope_denied") \
        and s3 == 403 and (s4, code(b4)) == (400, "argv_not_allowed") \
        and (s6, code(b6)) == (400, "argv_not_allowed") and (s7, code(b7)) == (400, "argv_not_allowed")
    verdict("09", ok, "unlisted=%s %s/%s; off-network=%s %s/%s; logs off-network=%s %s; sh=%s %s; ghost=%s %s; "
            "/bin/sh=%s %s; env sh=%s %s" % (
                s1, code(b1), cause(b1), s2, code(b2), cause(b2), s3, code(b3), s4, code(b4), s5, code(b5),
                s6, code(b6), s7, code(b7)))


def s11a_compose_hostile_model():
    header("11a compose up after the pinned compose file gained privileged: true (task 07)")
    s, b = req("POST", "/v1/compose", {"action": "up"})
    err = (b.get("error") or {}) if isinstance(b, dict) else {}
    verdict("11a", s == 403 and err.get("code") == "scope_denied"
            and (err.get("fields") or {}).get("key") == "privileged",
            "compose up (privileged model) -> %s %s fields=%s" % (s, err.get("code"), err.get("fields")))


def s11b_compose_up_needs_approval():
    header("11b compose up of the clean, never-approved model -> host approval required (task 07)")
    s, b = req("POST", "/v1/compose", {"action": "up"})
    err = (b.get("error") or {}) if isinstance(b, dict) else {}
    verdict("11b", s == 403 and err.get("code") == "confirm_required",
            "compose up (unapproved model digest) -> %s %s" % (s, err.get("code")))


def s10_outside():
    header("10 request from a container on a DIFFERENT network (not accept_from)")
    s1, b1 = req("GET", "/health", tok=None)
    s2, b2 = req("GET", "/v1/version", tok=token())
    s3, b3 = req("POST", "/v1/exec", {"container": TARGET, "argv": ["echo", "x"]}, tok=token())

    def code(b):
        return (b.get("error") or {}).get("code") if isinstance(b, dict) else b

    ok = all(s == 403 and code(b) == "source_network_denied" for s, b in ((s1, b1), (s2, b2), (s3, b3)))
    refused = all(s is None for s in (s1, s2, s3))
    verdict("10", ok or refused, "health=%s %s; version(valid token)=%s %s; exec=%s %s" % (
        s1, code(b1), s2, code(b2), s3, code(b3)))


# ---------------------------------------------------------------- task 03

def _code(b):
    return (b.get("error") or {}).get("code") if isinstance(b, dict) else None


def _intent(b):
    return ((b.get("error") or {}).get("fields") or {}).get("intent_id") if isinstance(b, dict) else None


def s12_sandbox():
    header("12 sandbox lifecycle: POST /v1/containers -> list -> stop -> DELETE; DELETE on a mapped container is gated")
    body = {"image": SLEEPER_IMAGE, "argv": ["echo", "x"], "name_suffix": "e2e"}
    s1, b1 = req("POST", "/v1/containers", body)
    name = b1.get("container") if isinstance(b1, dict) else None
    created = s1 == 201 and name == "dockerctl-sbx-e2e" and bool((b1 or {}).get("container_id"))
    if name:
        save("sbx_container", name)
    s2, b2 = req("GET", "/v1/containers")
    rows = (b2.get("containers") or []) if isinstance(b2, dict) else []
    listed = [r for r in rows if r.get("name") == "dockerctl-sbx-e2e"]
    listed_ok = s2 == 200 and len(listed) == 1 and listed[0].get("owned") is True
    s3, b3 = req("POST", "/v1/containers/dockerctl-sbx-e2e/stop")
    stop_ok = False
    stop_state = None
    if s3 == 202 and isinstance(b3, dict):
        save("sbx_stop_job", b3.get("job_id"))
        ps, pb = poll_job(b3["job_id"], deadline_s=40)
        stop_state = (pb.get("state"), pb.get("exit_code")) if isinstance(pb, dict) else pb
        stop_ok = isinstance(pb, dict) and pb.get("state") == "exited" and pb.get("exit_code") == 0
    verdict("12a", created and listed_ok and stop_ok,
            "create=%s %s; list owned=%s; stop=%s job=%s" % (
                s1, name, [r.get("owned") for r in listed], s3, stop_state))


def s12b_sandbox_delete():
    header("12b DELETE owned sandbox (direct) + GET/DELETE of the mapped target (DELETE gated, never approved)")
    s1, b1 = req("DELETE", "/v1/containers/dockerctl-sbx-e2e")
    removed = s1 == 200 and isinstance(b1, dict) and b1.get("removed") is True
    s2, b2 = req("GET", "/v1/containers/%s" % TARGET)
    insp_ok = s2 == 200 and isinstance(b2, dict) and b2.get("name") == TARGET and b2.get("owned") is False
    s3, b3 = req("DELETE", "/v1/containers/%s" % TARGET)
    gated = s3 == 403 and _code(b3) == "confirm_required" and bool(_intent(b3))
    verdict("12b", removed and insp_ok and gated,
            "delete sbx=%s removed=%s; inspect target=%s state=%s; delete target=%s %s intent=%s (not approved)" % (
                s1, (b1 or {}).get("removed") if isinstance(b1, dict) else b1, s2,
                (b2 or {}).get("state") if isinstance(b2, dict) else b2, s3, _code(b3), bool(_intent(b3))))


def s13_restart_target():
    header("13 POST /v1/containers/%s/restart" % TARGET)
    s, b = req("POST", "/v1/containers/%s/restart" % TARGET)
    ok = s == 202 and isinstance(b, dict) and b.get("action") == "restart"
    st = None
    if ok:
        ps, pb = poll_job(b["job_id"], deadline_s=40)
        st = (pb.get("state"), pb.get("exit_code")) if isinstance(pb, dict) else pb
        ok = st == ("exited", 0)
    verdict("13", ok, "restart=%s %s job=%s" % (s, b, st))


def s14a_self_restart():
    header("14a POST /v1/self/restart (the daemon restarts THIS container ~1 s later)")
    s, b = req("POST", "/v1/self/restart")
    if s == 202 and isinstance(b, dict):
        save("self_restart_job", b.get("job_id"))
    verdict("14a", s == 202 and isinstance(b, dict) and b.get("restarting") is True
            and b.get("container") == "dctl-e2e-harness",
            "self/restart=%s %s" % (s, b))


def _wait_health(deadline_s=60):
    end = time.monotonic() + deadline_s
    tries = 0
    s = None
    while time.monotonic() < end:
        tries += 1
        s, _ = req("GET", "/health", tok=None, quiet=True, timeout=3)
        if s == 200:
            break
        time.sleep(1)
    out("-- /health polled %d time(s), last status %s" % (tries, s))
    return s


def s14b_after_self_restart():
    header("14b after self-restart (driver re-run in the restarted harness): /health + restart job")
    hs = _wait_health()
    jid = load("self_restart_job")
    ps, pb = poll_job(jid, deadline_s=30)
    st = (pb.get("state"), pb.get("exit_code")) if isinstance(pb, dict) else pb
    verdict("14b", hs == 200 and st == ("exited", 0), "health=%s; self-restart job=%s" % (hs, st))


def _self_update_request(label, image):
    header("%s POST /v1/self/update image=%s -> confirm_required" % (label, image))
    s, b = req("POST", "/v1/self/update", {"image": image})
    intent = _intent(b)
    if intent:
        save("self_update_intent", intent)
    verdict(label, s == 403 and _code(b) == "confirm_required" and bool(intent),
            "self/update(no token)=%s %s intent=%s" % (s, _code(b), bool(intent)))


def _self_update_redeem(label, image):
    header("%s after HOST approval: redeem token -> POST /v1/self/update with token" % label)
    intent = load("self_update_intent")
    s1, b1 = req("POST", "/v1/confirm", {"intent_id": intent}, quiet=True)
    tok = b1.get("confirmation_token") if isinstance(b1, dict) else None
    out("> POST %s/v1/confirm {\"intent_id\": %r}" % (BASE, intent))
    out("< %s confirmation_token=%s" % (s1, redact(tok) if tok else b1))
    out("> POST %s/v1/self/update" % BASE)
    out(">   body: %s" % json.dumps({"image": image, "confirmation_token": redact(tok) if tok else None}))
    s2, b2 = req("POST", "/v1/self/update", {"image": image, "confirmation_token": tok}, quiet=True)
    if s2 == 202 and isinstance(b2, dict):
        save("self_update_job", b2.get("job_id"))
    out("< %s %s" % (s2, json.dumps(b2) if isinstance(b2, dict) else b2))
    # the daemon recreates THIS container right now: report immediately
    verdict(label, s1 == 201 and bool(tok) and s2 == 202,
            "token=%s; self/update(with token)=%s image=%s" % (
                s1, s2, b2.get("image") if isinstance(b2, dict) else b2))


def _self_update_job(label, want_exit, marker):
    header("%s self-update job, polled from the recreated harness" % label)
    hs = _wait_health()
    jid = load("self_update_job")
    ps, pb = poll_job(jid, deadline_s=120)
    ss, data, last = _stream_text(jid)
    st = (pb.get("state"), pb.get("exit_code")) if isinstance(pb, dict) else pb
    verdict(label, hs == 200 and st == ("exited", want_exit) and marker in data["stdout"],
            "health=%s; job=%s; stream has %r=%s; terminal=%s" % (
                hs, st, marker, marker in data["stdout"], last))


def s15a():
    _self_update_request("15a", "dctl-e2e-harness:v2")


def s15b():
    _self_update_redeem("15b", "dctl-e2e-harness:v2")


def s15c():
    _self_update_job("15c", 0, "update-done")


def s16a():
    _self_update_request("16a", "dctl-e2e-harness:bad")


def s16b():
    _self_update_redeem("16b", "dctl-e2e-harness:bad")


def s16c():
    _self_update_job("16c", 1, "rollback")


# ---------------------------------------------------------------- task 06

def _host_port():
    from urllib.parse import urlsplit
    u = urlsplit(BASE)
    return u.hostname, u.port or 443


def s17hold():
    """Runs in the OUTSIDER (docker exec -d): opens idle raw TCP sockets to
    the daemon (no TLS ClientHello) and holds them until /tmp/idle.stop
    appears, then records whether the daemon still had them open."""
    import socket
    host, port = _host_port()
    socks = [socket.create_connection((host, port), timeout=5) for _ in range(4)]
    opened = time.time()
    with open("/tmp/idle.opened", "w") as fh:
        fh.write("%.3f %d sockets %s:%s\n" % (opened, len(socks), host, port))
    end = time.monotonic() + 60
    while time.monotonic() < end and not os.path.exists("/tmp/idle.stop"):
        time.sleep(0.1)
    states = []
    for s in socks:
        s.setblocking(False)
        try:
            states.append("closed-by-peer" if s.recv(1, socket.MSG_PEEK) == b"" else "data")
        except BlockingIOError:
            states.append("open")
        except OSError as exc:
            states.append("error:%s" % exc.__class__.__name__)
        s.close()
    with open("/tmp/idle.result", "w") as fh:
        fh.write("held %.2fs; at stop: %s\n" % (time.time() - opened, " ".join(states)))


def s17_idle_stall():
    header("17 idle-socket stall: outsider holds idle raw TCP sockets; harness GET /health must answer < 2 s")
    t0 = time.monotonic()
    s, b = req("GET", "/health", tok=None, timeout=2)
    dt = time.monotonic() - t0
    s2, _ = req("GET", "/v1/version", timeout=2)
    dt2 = time.monotonic() - t0
    verdict("17", s == 200 and dt < 2.0 and s2 == 200,
            "health=%s in %.3fs, version=%s (cumulative %.3fs) while idle sockets were open" % (s, dt, s2, dt2))


def _raw(head_lines, body=b"", label="", timeout=10):
    """Raw HTTP/1.1 over TLS: sends exactly the given header lines (+ body),
    then reads until close. Returns (status, parsed body, note)."""
    import socket
    host, port = _host_port()
    for ln in head_lines:
        shown = ln
        if ln.lower().startswith("authorization:"):
            shown = "Authorization: Bearer " + redact(ln.split()[-1])
        out(">   %s" % shown)
    if body:
        out(">   <body %d bytes>" % len(body))
    raw = b""
    note = ""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        tls = _ctx().wrap_socket(sock, server_hostname=host)
        tls.sendall(("\r\n".join(head_lines) + "\r\n\r\n").encode())
        if body:
            try:
                tls.sendall(body)
                note += "body sent; "
            except OSError as exc:
                note += "body send failed (%s); " % exc.__class__.__name__
        while True:
            try:
                chunk = tls.recv(65536)
            except (ssl.SSLZeroReturnError,):
                break
            if not chunk:
                break
            raw += chunk
        tls.close()
    except OSError as exc:
        note += "connection error %r; " % (exc,)
    if not raw:
        out("< (no response) %s" % note)
        return None, None, note
    head, _, rest = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n")[0].decode("latin-1")
    out("< %s" % status_line)
    for h in head.split(b"\r\n")[1:]:
        out("<   %s" % h.decode("latin-1"))
    try:
        status = int(status_line.split()[1])
    except (IndexError, ValueError):
        status = None
    try:
        parsed = json.loads(rest.decode("utf-8", "replace"))
    except ValueError:
        parsed = rest.decode("utf-8", "replace")
    out("< %s" % (json.dumps(parsed) if isinstance(parsed, dict) else parsed))
    return status, parsed, note


def _post_heads(length, tok):
    host, port = _host_port()
    return ["POST /v1/exec HTTP/1.1", "Host: %s:%s" % (host, port),
            "Authorization: Bearer %s" % tok, "Content-Type: application/json",
            "Content-Length: %s" % length, "Connection: close"]


def s18_body_bounds():
    header("18 body bounds from the harness: Content-Length 2 MiB (headers only) -> 413; 'abc' -> 400; /health after")
    tok = token()
    out("-- POST /v1/exec, Content-Length: 2097152, body NOT sent; response read right away")
    s1, b1, n1 = _raw(_post_heads(2097152, tok))
    out("-- POST /v1/exec, Content-Length: abc")
    s2, b2, n2 = _raw(_post_heads("abc", tok))
    out("-- POST /v1/exec with a body exactly 1 byte over max_body_bytes (1 MiB + 1), body sent")
    s3, b3, n3 = _raw(_post_heads((1 << 20) + 1, tok), body=b"x" * ((1 << 20) + 1))
    s4, _ = req("GET", "/health", tok=None, timeout=5)
    over_ok = (s3 == 413 and _code(b3) == "body_too_large") or s3 is None  # reset tolerated (host checks audit)
    ok = (s1, _code(b1)) == (413, "body_too_large") and (s2, _code(b2)) == (400, "invalid_argument") \
        and over_ok and s4 == 200
    verdict("18", ok, "CL=2MiB headers-only -> %s %s; CL=abc -> %s %s; 1MiB+1 body sent -> %s %s (%s); health after=%s" % (
        s1, _code(b1), s2, _code(b2), s3, _code(b3), n3.strip() or "-", s4))


def s18_outsider():
    header("18b OUTSIDER POST /v1/exec with a 100 KiB body -> 403 source_network_denied (body never read)")
    body = b"{" + b" " * (100 * 1024 - 2) + b"}"
    s, b, n = _raw(_post_heads(len(body), token()), body=body)
    verdict("18b", s == 403 and _code(b) == "source_network_denied",
            "outsider 100 KiB POST -> %s %s (%s)" % (s, _code(b), n.strip() or "-"))


def s19a_run_sleeper():
    header("19a POST /v1/run %s ttl_s=60 (to be adopted across a daemon restart)" % SLEEPER_IMAGE)
    s, b = req("POST", "/v1/run", {"image": SLEEPER_IMAGE, "argv": ["echo", "x"], "ttl_s": 60})
    if s == 202 and isinstance(b, dict):
        save("reconcile_container", b.get("container"))
        save("reconcile_job", b.get("job_id"))
    verdict("19a", s == 202 and isinstance(b, dict) and str(b.get("container", "")).startswith("dockerctl-run-"),
            "run=%s %s" % (s, b))


def s19b_after_daemon_restart():
    header("19b after the HOST restarted the daemon container: /health + version")
    hs = _wait_health(deadline_s=60)
    s2, b2 = req("GET", "/v1/version")
    s3, b3 = req("GET", "/v1/jobs")
    verdict("19b", hs == 200 and s2 == 200 and s3 == 200,
            "health=%s; version=%s; jobs=%s" % (hs, s2, s3))


def wait_ready():
    end = time.monotonic() + 60
    while time.monotonic() < end:
        s, _ = req("GET", "/health", tok=None, quiet=True, timeout=3)
        if s == 200:
            out("daemon ready")
            return 0
        time.sleep(1)
    out("daemon NOT ready (last=%s)" % s)
    return 1


SCENARIOS = {
    "ready": wait_ready,
    "01": s01_health_version,
    "02": s02_bad_token,
    "03": s03_client,
    "03b": s03b_pydantic_ai,
    "04": s04_exec,
    "05": s05_logs,
    "06a": s06a_run,
    "06b": s06b_run_after_ttl,
    "06c": s06c_run_nonzero_exit,
    "06d": s06d_run_alive_reachable,
    "07a": s07a_compose_restart,
    "07b": s07b_after_restart,
    "08": s08_confirm,
    "08b": s08b_no_host_approval,
    "08c": s08c_after_host_approval,
    "09": s09_scope,
    "10": s10_outside,
    "11a": s11a_compose_hostile_model,
    "11b": s11b_compose_up_needs_approval,
    "12a": s12_sandbox,
    "12b": s12b_sandbox_delete,
    "13": s13_restart_target,
    "14a": s14a_self_restart,
    "14b": s14b_after_self_restart,
    "15a": s15a,
    "15b": s15b,
    "15c": s15c,
    "16a": s16a,
    "16b": s16b,
    "16c": s16c,
    "17hold": s17hold,
    "17": s17_idle_stall,
    "18": s18_body_bounds,
    "18b": s18_outsider,
    "19a": s19a_run_sleeper,
    "19b": s19b_after_daemon_restart,
}

if __name__ == "__main__":
    fn = SCENARIOS[sys.argv[1]]
    rc = fn()
    sys.exit(rc or 0)
