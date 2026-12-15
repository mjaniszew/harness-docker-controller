"""Self-update driver (design SS8.6, fixed in task 03 / RV-12).

Protocol (every docker argv goes through the runner seam WITHOUT a leading
"docker"; the runner/executor prepends it):
  1. inspect -f {{.Config.Image}} <target>       -> the RUNNING image
  2. tag <running> <repo-of-running>:last-good   (rollback point; stays in
                                                  the allowlisted repo)
  3. image inspect -f {{.Id}} <running>          -> digest
     last-good.jsonl: {"inflight": true} + {"tag","digest","ts"}
  4. image inspect <new>; pull <new> ONLY if missing (local tags work)
  5. override pinning <agent_service> to <new>, then
     compose ... -f override up -d --no-deps --force-recreate <svc>
  6. poll health: inspect -f '{{if .State.Health}}...{{else}}none{{end}}'
       starting -> keep polling (poll_s) until healthy / unhealthy /
       none / health_timeout_s deadline
       healthy                  -> success (event update-done)
       anything else            -> FAIL-CLOSED rollback: override pinning
                                   <repo>:last-good, up, poll again
                                   (event rollback)
  7. {"inflight": false} - always cleared at the end.

last-good.jsonl (JSONL, append-only; consumed by the watchdog, task 05):
  {"inflight": true|false, "ts": "<iso>"}
  {"tag": "<image>", "digest": "<id>", "ts": <epoch>, "event": "update-started|update-done|rollback"}
The last line with "tag" is the last-good image record.
"""

import datetime
import json
import os
import re
import time

from .executor import _split_image

LAST_GOOD_SUFFIX = "last-good"
LAST_GOOD_TAG = "bob-the-agent:last-good"  # legacy default-service name
DEFAULT_AGENT_SERVICE = "bob-the-agent"
_HEALTH_FMT = "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}"


class SelfUpdateError(Exception):
    """Driver failure carrying the pinned API error code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = str(code)


class ImageRefError(SelfUpdateError):
    def __init__(self, message):
        super().__init__("image_not_allowed", message)


def _norm(res):
    if len(res) == 2:
        return (res[0], res[1], "")
    return (res[0], res[1], res[2])


def _now_ts():
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def sanitize_image_filename(image):
    """Filesystem-safe token for an image ref (registry/repo:tag)."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(image))[:120] or "image"


def write_override(directory, service, image):
    """Write <directory>/override-<sanitized image>.yaml (0640) pinning
    <service> to <image>; returns the path."""
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "override-%s.yaml" % sanitize_image_filename(image))
    body = "services:\n  %s:\n    image: %s\n" % (service, image)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path + ".tmp", 0o640)
    os.replace(path + ".tmp", path)
    return path


def last_good_tag_for(image):
    repo, _tag = _split_image(image)
    return "%s:%s" % (repo, LAST_GOOD_SUFFIX)


class SelfUpdateDriver:
    """Drives the protocol above; every argv is recorded by the runner."""

    def __init__(self, runner, state_path, project_dir,
                 compose_files=("compose.yaml",), digest_lookup=True,
                 agent_service=DEFAULT_AGENT_SERVICE, target=None, override_dir=None,
                 health_timeout_s=180.0, poll_s=2.0, sleep=None, clock=None, log=None):
        self._runner = runner
        self._state_path = str(state_path)
        self._project_dir = str(project_dir)
        self._compose_files = tuple(compose_files or ("compose.yaml",))
        self._digest_lookup = bool(digest_lookup)
        self._service = str(agent_service or DEFAULT_AGENT_SERVICE)
        self._target = str(target or self._service)
        self._override_dir = str(override_dir or os.path.dirname(self._state_path) or ".")
        self._health_timeout_s = float(health_timeout_s)
        self._poll_s = float(poll_s)
        self._sleep = sleep if sleep is not None else time.sleep
        self._clock = clock if clock is not None else time.monotonic
        self._log = log if log is not None else (lambda msg: None)

    # ---- guards ----

    def _validate_image_ref(self, image):
        repo, tag = _split_image(image)
        if not repo or not tag:
            raise ImageRefError(
                "image %r must carry an explicit immutable tag (bare :latest rejected)" % (image,))
        if str(tag).lower() == "latest":
            raise ImageRefError("image %r is a bare :latest ref (deploy guardrail SS8.6 (a))" % (image,))
        return repo, str(tag)

    # ---- runner plumbing ----

    def _run(self, argv, timeout_s=None):
        argv = [str(t) for t in argv]
        try:
            res = tuple(self._runner(argv, timeout_s=timeout_s))
        except TypeError:
            res = tuple(self._runner(argv))
        return _norm(res)

    def _state(self, tag, digest, event):
        from .statefile import write_last_good
        write_last_good(self._state_path, tag, digest, _now_ts(), event=event)

    def _compose_up(self, override, timeout_s):
        argv = ["compose", "--project-directory", self._project_dir]
        for name in self._compose_files:
            argv += ["-f", os.path.join(self._project_dir, name)]
        argv += ["-f", override, "up", "-d", "--no-deps", "--force-recreate", self._service]
        return self._run(argv, timeout_s)

    def _health(self):
        """Poll until healthy (True) / unhealthy or no healthcheck (False /
        None) / deadline (None). 'starting' keeps polling."""
        deadline = self._clock() + self._health_timeout_s
        while True:
            rc, out, _err = self._run(["inspect", "-f", _HEALTH_FMT, self._target], 30)
            status = str(out).strip().lower() if rc == 0 else ""
            self._log("health: %s" % (status or "inspect-failed"))
            if status == "healthy":
                return True
            if status in ("unhealthy", "failing"):
                return False
            if status in ("none", ""):
                return None
            if self._clock() >= deadline:
                return None
            self._sleep(self._poll_s)

    # ---- ordered protocol ----

    def self_update(self, image, state_path=None, timeout_s=600):
        from .statefile import clear_inflight, set_inflight

        if state_path:
            self._state_path = str(state_path)
        self._validate_image_ref(image)

        # 1. the RUNNING image is the rollback point
        rc, out, _err = self._run(["inspect", "-f", "{{.Config.Image}}", self._target], 30)
        running = str(out).strip()
        if rc != 0 or not running:
            raise SelfUpdateError("upstream_error", "cannot read the running image of %s" % self._target)
        last_good = last_good_tag_for(running)
        self._log("running image %s -> rollback tag %s" % (running, last_good))

        # 2. tag running -> last-good (FIRST mutating docker call)
        rc, _out, _err = self._run(["tag", running, last_good], timeout_s)
        if rc != 0:
            raise SelfUpdateError("upstream_error", "docker tag failed; update aborted")

        # 3. digest + in-flight state BEFORE any cutover
        digest = "unknown"
        if self._digest_lookup:
            rc, out, _err = self._run(["image", "inspect", "-f", "{{.Id}}", running], timeout_s)
            if rc == 0 and str(out).strip():
                digest = str(out).strip()
        set_inflight(self._state_path)
        self._state(running, digest, "update-started")
        try:
            # 4. pull only when the new image is not present locally
            rc, _out, _err = self._run(["image", "inspect", "-f", "{{.Id}}", image], timeout_s)
            if rc != 0:
                self._log("pulling %s" % image)
                rc, _out, _err = self._run(["pull", image], timeout_s)
                if rc != 0:
                    raise SelfUpdateError("upstream_error", "docker pull failed; cutover aborted")

            # 5. staged recreate of the agent service pinned to the new image
            override = write_override(self._override_dir, self._service, image)
            self._log("recreate %s with %s" % (self._service, image))
            rc, _out, err = self._compose_up(override, timeout_s)
            verdict = self._health() if rc == 0 else False
            if verdict is True:
                self._state(running, digest, "update-done")
                self._log("update-done: %s healthy" % image)
                return {"rolled_back": False, "image": image, "tag": running,
                        "last_good": last_good, "health_known": True}

            # 6. FAIL-CLOSED rollback to the recorded last-good
            self._log("cutover not healthy (%s); rolling back to %s" % (verdict, last_good))
            override = write_override(self._override_dir, self._service, last_good)
            rc_rb, _out, _err = self._compose_up(override, timeout_s)
            rolled = self._health() if rc_rb == 0 else False
            self._state(last_good, digest, "rollback")
            self._log("rollback: %s (health=%s)" % (last_good, rolled))
            if rc_rb != 0:
                raise SelfUpdateError("upstream_error", "rollback compose up failed (rc=%s)" % rc_rb)
            if rolled is False:
                raise SelfUpdateError("upstream_error",
                                      "rollback to last-good is also unhealthy (watchdog backstop)")
            return {"rolled_back": True, "image": image, "tag": last_good,
                    "last_good": last_good, "health_known": rolled is True}
        finally:
            clear_inflight(self._state_path)


# Task 08 (RV-26): the Python watchdog decision model (WATCHDOG,
# watchdog_recreate_argv) was removed: nothing used it. The watchdog is
# packaging/dockerctl-watchdog.sh (task 05 fixes it; tests/review/test_rv_11_*).
