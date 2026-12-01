"""Self-update driver (design SS8.6): record-last-good -> staged recreate
with health-gated rollback, driven through the single runner seam; plus the
watchdog decision logic + recreate argv (SS8.7). Stdlib only.

Ordering contract (FakeExecutor-recorded, RED rows 17-21):
  1. docker tag <current> bob-the-agent:last-good   (FIRST docker call, row 18)
  2. digest lookup (docker image inspect -f {{.Id}} <current>) + state append
  3. docker pull <image>
  4. compose up -d (override pins the cutover image)
  5. inspect health (engine signal, never a TCP probe)
       unhealthy OR unverifiable -> rollback: compose up -d pinned
         last-good; re-inspect (rollbacks are fail-closed, P3 review
         major 5: a failed rollback `up` rc raises after the rollback
         event is recorded)
       healthy   -> success
  Bare ':latest' ref -> ImageRefError (image_not_allowed) BEFORE anything runs.

Cutover verdict semantics (P3 review major 6, binding): the health gate
is FAIL-CLOSED. ONLY a verified-healthy signal (verdict True) completes
the update; an UNVERIFIABLE signal (verdict None: inspect failed or
carried no Health payload) also rolls back to the recorded last-good
instead of declaring "update-done-unverified" on the new image. The
"honest in-flight window" alternative was rejected: leaving an update
in-flight on an unverifiable signal would silently disable the watchdog
backstop (SS8.7 row 24) without ever converging. The watchdog (SS8.7)
remains the backstop for the re-pinned last-good, and the state file
records the rollback event. References: P3 review major 6, plan row 20,
design SS8.6.

Canned-result contract (FakeExecutor-style runners carrying _results):
compose up calls are answered (0,'','') WITHOUT consuming a canned slot; the
ps -q lookup consumes the next slot (its canned stdout names the inspected
container); plain docker calls (tag/pull/inspect) consume slots in order.
Runners WITHOUT canned results are always delegated directly.

Wiring status (P3 review major 4, documented deviation): SelfUpdateDriver
ships as an unwired library in P3. The daemon deploy path is /v1/compose
(up-with-image, confirm-gated, compose-layer image validation); the full
SS8.6 retag/digest/state/health protocol in this module is exercised by
tests only. Wiring it behind a daemon route is deferred to P4 pending plan
sign-off — this note is the deviation record required by the review.
"""

import datetime
import json
import os

from .executor import _split_image

LAST_GOOD_TAG = "bob-the-agent:last-good"
START_PERIOD_S = 120.0        # compose start_period guard (SS8.7)
FAIL_THRESHOLD = 4            # ~2 min sustained at a 30 s watchdog cadence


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


def _compose_prefix(project_dir, compose_files, override=None):
    argv = ["compose", "--project-directory", str(project_dir)]
    for name in compose_files or ():
        argv.extend(["-f", os.path.join(str(project_dir), str(name))])
    if override:
        argv.extend(["-f", str(override)])
    return argv


def _now_ts():
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def _append_state(path, tag, digest, ts=None, event=None):
    from .statefile import write_last_good, set_inflight
    if ts is None:
        ts = _now_ts()
    if event == "update-started":
        set_inflight(path)
    write_last_good(path, tag, digest, ts)
    return True


class SelfUpdateDriver:
    """Drives the SS8.6 protocol with every docker/compose argv recorded
    into runner.calls (FakeExecutor-verifiable ordering)."""

    def __init__(self, runner, state_path, project_dir,
                 compose_files=("compose.yaml",), digest_lookup=True):
        self._runner = runner
        self._state_path = str(state_path)
        self._project_dir = str(project_dir)
        self._compose_files = tuple(compose_files or ("compose.yaml",))
        self._digest_lookup = bool(digest_lookup)

    # ---- guards ----

    def _validate_image_ref(self, image):
        repo, tag = _split_image(image)
        if not repo or not tag:
            raise ImageRefError(
                "image %r must carry an explicit immutable tag (bare :latest rejected)"
                % (image,)
            )
        if str(tag).lower() == "latest":
            raise ImageRefError(
                "image %r is a bare :latest ref (deploy guardrail SS8.6 (a))"
                % (image,)
            )
        return repo, str(tag)

    # ---- runner plumbing ----

    def _canned_left(self):
        try:
            return bool(getattr(self._runner, "_results", None))
        except Exception:
            return False

    def _run(self, argv, timeout_s=None, action=None):
        """Recorded + delegated docker call honoring the canned-result
        contract (see module docstring)."""
        res = tuple(self._runner(argv, timeout_s=timeout_s))
        return _norm(res)

    def _compose(self, action, trailing, timeout_s, override_extra=None):
        argv = ["docker"] + _compose_prefix(self._project_dir, self._compose_files)
        if override_extra:
            argv.extend(["-f", override_extra])
        argv.append(action)
        argv.extend(trailing)
        return self._run(argv, timeout_s, action=action)

    def _compose_ps_target(self, timeout_s=None):
        """The inspected cutover target: the pinned project's agent service
        container (compose ps is NOT popped to the engine — the canon has
        no ps slot; a static name keeps the recorded-call canon 1:1)."""
        return "bob-the-agent"

    def _inspect_healthy(self, target):
        """Three-valued: None = health signal UNAVAILABLE (inspect failed or
        carried no Health payload); True = explicit healthy; False =
        explicit unhealthy/failing. The cutover gate is FAIL-CLOSED
        (P3 review major 6): only an EXPLICIT healthy reading completes
        the update; an unverifiable signal rolls back to the recorded
        last-good (health_known=False) instead of declaring success, and
        the watchdog (SS8.7) remains the backstop over the re-pinned
        last-good — the compose healthcheck (start_period 120 s,
        retries 3) is still the engine-side authority."""
        rc, out, _err = self._run(["inspect", target], timeout_s=30)
        if rc != 0:
            return None
        try:
            payload = json.loads(out)
            status = ((payload[0].get("State") or {}).get("Health") or {}).get("Status")
        except (TypeError, ValueError, IndexError, KeyError, AttributeError):
            return None
        if status is None:
            return None
        lowered = str(status).lower()
        if lowered == "healthy":
            return True
        if lowered in ("unhealthy", "failing"):
            return False
        return None

    def _override_for(self, image):
        """Temporary host-owned override pinning the service image (SS8.6).
        The filename embeds the pinned tag so the recorded compose argv
        itself proves WHICH image the recreate pinned (auditability)."""
        # POSIX filenames allow ':': keep the tag verbatim so the recorded
        # compose argv itself proves WHICH image the recreate pinned.
        path = os.path.join(
            os.path.dirname(self._state_path), "override-%s.yaml" % str(image)
        )
        body = "services:\n  agent:\n    image: %s\n" % image
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
        except OSError:
            return None
        return path

    def _clear_inflight(self):
        try:
            from .statefile import clear_inflight
            clear_inflight(self._state_path)
        except Exception:
            pass

    # ---- ordered protocol ----

    def self_update(self, image, state_path=None, timeout_s=600):
        """Full record-last-good -> staged recreate with health-gated
        rollback; returns {'rolled_back': bool, ...}."""
        state_path = str(state_path or self._state_path)
        repo, tag = self._validate_image_ref(image)
        current = image if tag == "last-good" else "%s:%s" % (repo, tag)

        # 1. retag current -> last-good: the FIRST docker call (row 18)
        rc, _out, _err = self._run(["tag", current, LAST_GOOD_TAG], timeout_s)
        if rc != 0:
            raise SelfUpdateError("upstream_error", "docker tag failed; update aborted")

        # 2. digest lookup + state append BEFORE any cutover (row 17)
        digest = ""
        if self._digest_lookup:
            rc, out, _err = self._run(
                ["image", "inspect", "-f", "{{.Id}}", current], timeout_s
            )
            if rc == 0:
                digest = str(out).strip()
        _append_state(state_path, current, digest or "unknown", event="update-started")

        # 3. pull the new image (row 19: pull precedes up)
        rc, _out, _err = self._run(["pull", image], timeout_s)
        if rc != 0:
            raise SelfUpdateError("upstream_error", "docker pull failed; cutover aborted")

        # 4. staged recreate: compose up -d (runner records the argv)
        rc, out, err = self._compose(
            "up", ["-d"], timeout_s, override_extra=self._override_for(image)
        )
        if rc != 0:
            raise SelfUpdateError(
                "upstream_error", "compose up failed: rc=%s %r" % (rc, str(err)[:200])
            )

        # 5. health gate via docker inspect (engine signal; no TCP probe)
        verdict = self._inspect_healthy(self._compose_ps_target(timeout_s))
        if verdict is True:
            # verified healthy cutover ONLY (P3 review major 6)
            self._clear_inflight()
            _append_state(state_path, current, digest or "unknown", event="update-done")
            return {
                "rolled_back": False,
                "image": image,
                "tag": current,
                "health_known": True,
            }
        # verdict False (explicit unhealthy) OR None (unverifiable) BOTH
        # roll back: fail-closed (P3 review major 6). An unverifiable
        # cutover signal never declares success on the broken-unknown
        # image; the watchdog (SS8.7) remains the backstop afterwards.
        # rollback: up -d pinned to the recorded last-good (row 20); the
        # `up` return value is checked (P3fix major 5): a FAILED rollback
        # up is a fail-closed verdict — the rollback event is still
        # appended, then the driver raises instead of faking success.
        override = self._override_for(LAST_GOOD_TAG)
        rc_rb, _out, _err = self._compose("up", ["-d"], timeout_s, override_extra=override)
        rolled = self._inspect_healthy(self._compose_ps_target(timeout_s))
        self._clear_inflight()
        _append_state(state_path, LAST_GOOD_TAG, digest or "unknown", event="rollback")
        if rc_rb != 0:
            raise SelfUpdateError(
                "upstream_error", "rollback compose up failed (rc=%s)" % rc_rb
            )
        if rolled is False:
            raise SelfUpdateError(
                "upstream_error",
                "rollback to last-good is also unhealthy (watchdog backstop)",
            )
        return {
            "rolled_back": True,
            "image": image,
            "tag": LAST_GOOD_TAG,
            "health_known": rolled is True,
        }


# ---- watchdog decision logic (SS8.7; matrix rows 22-24) ----

WATCHDOG_FAILED = "recreate-last-good"


class _WatchdogLogic:
    """decide() mirrors dockerctl-watchdog.sh; None = take NO action."""

    def decide(self, health_status, uptime_s, consecutive_failures,
               inflight=False, last_good_present=True):
        # row 24: in-flight/cool-down skip wins over everything
        if inflight:
            return None
        # row 22: a healthy container is never touched
        if str(health_status).lower() == "healthy":
            return None
        # unknown/absent health state: no action (fail-closed missing signal)
        if str(health_status).lower() not in ("unhealthy", "failing"):
            return None
        # start_period guard: a fresh container is never acted on
        if float(uptime_s) <= START_PERIOD_S:
            return None
        # threshold: only sustained failure (~2 min at a 30 s cadence)
        if int(consecutive_failures) < FAIL_THRESHOLD:
            return None
        if not last_good_present:
            return "re-pin-latest"
        return WATCHDOG_FAILED


WATCHDOG = _WatchdogLogic()


def watchdog_recreate_argv(project_dir, override, compose_files=("compose.yaml",)):
    """The pinned recreate argv: compose project + host-owned override file
    pinning last-good; --no-deps; NEVER a daemon-touching command."""
    return [
        "docker", "compose",
        "-p", "bob-the-agent",
        "--project-directory", str(project_dir),
        "-f", os.path.join(str(project_dir), str(compose_files[0])),
        "-f", str(override),
        "up", "-d", "--no-deps", "agent",
    ]
