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


def req(method, path, body=None, tok="DEFAULT", timeout=30, quiet=False):
    """One raw request; returns (status, parsed_body_or_text). Never retries."""
    if tok == "DEFAULT":
        tok = token()
    url = BASE + path
    r = urllib.request.Request(url, method=method)
    if tok is not None:
        r.add_header("Authorization", "Bearer " + tok)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        r.add_header("Content-Type", "application/json")
    if not quiet:
        out("> %s %s" % (method, url))
        out(">   Authorization: Bearer %s" % redact(tok))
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
    except urllib.error.HTTPError as exc:
        status = exc.code
        text = exc.read().decode("utf-8", "replace")
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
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


def s03_client():
    header("03 jobs/health via the REAL client CLI + Python client library")
    env = dict(os.environ)
    env["DOCKERCTL_BASE_URL"] = BASE
    env["DOCKERCTL_CA_FILE"] = CA
    env.pop("DOCKERCTL_TOKEN", None)
    results = []
    for sub in ("health", "jobs"):
        cmd = [sys.executable, "/opt/client/dockerctl", sub]
        out("$ DOCKERCTL_BASE_URL=%s DOCKERCTL_CA_FILE=%s %s" % (BASE, CA, " ".join(cmd)))
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
        out("  rc=%s" % p.returncode)
        out("  stdout: %s" % p.stdout.strip())
        out("  stderr: %s" % p.stderr.strip())
        results.append(p.returncode)
    out("")
    out("$ python: DockerCtlClient(BASE, ca_file=CA).health()/.jobs()  (token from /run/secrets/dockerctl/token)")
    sys.path.insert(0, "/opt/client")
    import dockerctl_client  # noqa: E402

    c = dockerctl_client.DockerCtlClient(BASE, ca_file=CA)
    h = c.health()
    j = c.jobs()
    out("  health -> %r body=%s" % (h, json.dumps(h.body)))
    out("  jobs   -> %r body=%s" % (j, json.dumps(j.body)))
    ok = results == [0, 0] and h.ok and j.ok
    verdict("03", ok, "cli rc=%s; lib health.ok=%s jobs.ok=%s status=%s" % (results, h.ok, j.ok, j.status))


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
