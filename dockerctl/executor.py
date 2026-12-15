"""Single Executor seam: every docker invocation starts here (stdlib only)."""

import json
import os
import subprocess
import threading
import time


class ExecutorError(Exception):
    pass


class ImageNotAllowed(ExecutorError):
    pass


class TtlExceeded(ExecutorError):
    """TTL bound expired while the container was still running."""

    def __init__(self, message="", container_id=None):
        super().__init__(message)
        self.container_id = container_id


class ScopeDenied(ExecutorError):
    pass


class RunStartFailed(ExecutorError):
    """docker start of a created container failed (the container was removed)."""


# Task 02 (RV-18): default resource/security limits for dockerctl-created
# containers; overridden per daemon by the optional [run] config section.
DEFAULT_RUN_LIMITS = {"memory": "512m", "cpus": "1.0", "pids_limit": 256, "read_only": False}

_NEVER_STARTED = "0001-01-01"


def real_docker_runner(argv, timeout_s=30):
    """Real runner: docker CLI as argv list (the docker token is prepended).

    Returns (rc, stdout, stderr); a runner-level failure (CLI timeout /
    OSError) is rc=125 with the failure text on stderr — NEVER rc=0.
    """
    try:
        proc = subprocess.run(
            ["docker", *argv], capture_output=True, text=True, errors="replace",
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (125, "", "docker CLI execution failed: %r" % (exc,))
    return (proc.returncode, proc.stdout, proc.stderr)


def _normalize_runner_result(res):
    """Accept 2-tuple (legacy stubs) or 3-tuple (rc, stdout, stderr) runners."""
    if len(res) == 2:
        return (res[0], res[1], "")
    return (res[0], res[1], res[2])


def _split_image(image):
    """Split 'name[:tag]' honoring registry ports; returns (repo, tag|None)."""
    name = str(image or "").strip()
    colon = name.rfind(":")
    if colon != -1:
        tail = name[colon + 1:]
        if "/" in tail:
            return (name, None)
        return (name[:colon], tail or None)
    return (name, None)


class DockerExecutor:
    """Records every docker subcommand argv in .calls before delegating.

    Per-iteration bounding (P2R2 M4 remainder): bounded wait iterations are
    invoked with an explicit timeout_s kwarg (runners that reject it fall
    back to the positional shape once; the supported signature is cached on
    the instance). A runner EXCEPTION is converted to the runner-level
    failure sentinel (125, "", "runner exception: ...") — never propagating,
    never an rc=0 masquerade — so finish_ephemeral's bounded poll loop can
    retry slices until the clock deadline.
    """

    DEFAULT_TTL_CAP = 3600
    RUNNER_MAX_SLICE_S = 5.0

    def __init__(self, runner=None, argv_allowlist=None,
                 ttl_cap_s=None, clock=time.monotonic, membership_recheck=None,
                 runner_max_slice_s=None):
        self._runner = runner if runner is not None else real_docker_runner
        self._allow = set(argv_allowlist or [])
        self._ttl_cap = int(ttl_cap_s) if ttl_cap_s is not None else self.DEFAULT_TTL_CAP
        self._clock = clock if clock is not None else time.monotonic
        self._recheck = membership_recheck
        try:
            self._max_slice = (
                float(runner_max_slice_s)
                if runner_max_slice_s is not None
                else self.RUNNER_MAX_SLICE_S
            )
        except (TypeError, ValueError):
            self._max_slice = self.RUNNER_MAX_SLICE_S
        if self._max_slice <= 0:
            self._max_slice = self.RUNNER_MAX_SLICE_S
        self._runner_sig = "unknown"  # "kw" | "pos" | "unknown"
        self.calls = []
        self._lock = threading.Lock()

    @property
    def argv_allowlist(self):
        return sorted(self._allow)

    COMPOSE_CONFIG_TIMEOUT_S = 30.0

    def compose_config(self, pinned_dir, compose_files):
        """Task 07: the RESOLVED compose model (include/extends/interpolation
        applied) via `docker compose config --format json`. Any failure is
        an ExecutorError whose message never carries compose stderr (it may
        quote host file content)."""
        argv = ["compose", "--project-directory", str(pinned_dir)]
        for name in compose_files:
            argv += ["-f", os.path.join(str(pinned_dir), str(name))]
        argv += ["config", "--format", "json"]
        rc, stdout, _stderr = self._run(argv, timeout_s=self.COMPOSE_CONFIG_TIMEOUT_S)
        if rc != 0:
            raise ExecutorError("docker compose config failed (rc=%s)" % rc)
        try:
            model = json.loads(stdout)
        except (TypeError, ValueError):
            raise ExecutorError("docker compose config returned no JSON model")
        if not isinstance(model, dict):
            raise ExecutorError("docker compose config returned a non-object model")
        return model

    def record_job(self, argv):
        """Record a long-running job argv (compose) through the seam and
        return the full command for the job supervisor to spawn."""
        argv = [str(tok) for tok in argv]
        with self._lock:
            self.calls.append(list(argv))
        return ["docker", *argv]

    def _run(self, argv, timeout_s=None):
        """Recorded + delegated docker subcommand (recorded BEFORE delegating).

        timeout_s=None keeps the historical positional-only runner
        invocation (2-tuple/3-tuple stubs keep working unchanged). A bounded
        call tries self._runner(argv, timeout_s=timeout_s) first; when the
        runner rejects the kwarg (TypeError) it falls back to the plain
        positional form and caches the signature ("pos" — never retried
        with the kwarg; "kw" — always kwarg-bounded). A runner EXCEPTION
        (TimeoutExpired/OSError/anything) is NEVER propagated and NEVER
        turned into rc=0: it is converted to the runner-level-failure
        sentinel (125, "", "runner exception: ...") which bounded wait
        iterations (finish_ephemeral) treat as a slice and retry until the
        clock deadline.
        """
        argv = [str(tok) for tok in argv]
        with self._lock:
            self.calls.append(list(argv))
        try:
            if timeout_s is None or self._runner_sig == "pos":
                res = self._runner(list(argv))
            else:
                try:
                    res = self._runner(list(argv), timeout_s=float(timeout_s))
                    if self._runner_sig == "unknown":
                        self._runner_sig = "kw"
                except TypeError:
                    self._runner_sig = "pos"
                    res = self._runner(list(argv))
        except Exception as exc:
            return (125, "", "runner exception: %r" % (exc,))
        try:
            return _normalize_runner_result(tuple(res))
        except TypeError:
            raise ExecutorError("runner returned a non-(rc, stdout, stderr) result")

    # ---- validation (zero docker calls) ----

    def validate_image(self, image):
        """Allowlist repo lookup + bare-:latest ban; raises ImageNotAllowed."""
        repo, tag = _split_image(image)
        if repo not in self._allow:
            raise ImageNotAllowed("image %r is not allowlisted" % (image,))
        if not tag or tag == "latest":
            raise ImageNotAllowed(
                "image %r lacks an explicit immutable tag (bare :latest rejected)"
                % (image,)
            )
        return (repo, tag)

    def validate_ttl(self, ttl_s):
        try:
            ttl = int(ttl_s)
        except (TypeError, ValueError):
            raise TtlExceeded("ttl_s %r is not an integer" % (ttl_s,))
        if ttl <= 0 or ttl > self._ttl_cap:
            raise TtlExceeded("ttl_s %d outside 1..%d" % (ttl, self._ttl_cap))
        return ttl

    # ---- argv builders (recorded + delegated thin wrappers) ----

    def remove(self, cid):
        return self._run(["rm", "-f", str(cid)])

    def logs_argv(self, container, tail):
        return ["logs", "--tail", str(int(tail)), str(container)]

    # ---- container lifecycle building blocks (task 02; reused by task 03) ----

    @staticmethod
    def _limit(limits, key):
        value = getattr(limits, key, None) if limits is not None else None
        return DEFAULT_RUN_LIMITS[key] if value is None else value

    def create_container(self, *, image, argv, network, name, labels=None,
                         limits=None, env=None, workdir=None, alias=None, mounts=None):
        """docker create with the hardened flag set; returns the container id.
        Every flag precedes the image; argv tokens follow it verbatim."""
        create_argv = ["create", "--name", str(name), "--network", str(network)]
        if alias:
            create_argv += ["--network-alias", str(alias)]
        for key, value in (labels or {}).items():
            create_argv += ["--label", "%s=%s" % (key, value)]
        create_argv += [
            "--memory", str(self._limit(limits, "memory")),
            "--cpus", str(self._limit(limits, "cpus")),
            "--pids-limit", str(int(self._limit(limits, "pids_limit"))),
        ]
        if bool(self._limit(limits, "read_only")):
            create_argv.append("--read-only")
        create_argv += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
        for key, value in (env or {}).items():
            create_argv += ["--env", "%s=%s" % (key, value)]
        # task 09: validated workspace bind (source/target already checked by the API)
        for source, target, readonly in (mounts or ()):
            spec = "type=bind,source=%s,target=%s" % (source, target)
            create_argv += ["--mount", spec + (",readonly" if readonly else "")]
        if workdir:
            create_argv += ["--workdir", str(workdir)]
        create_argv += [str(image), *[str(tok) for tok in argv]]
        rc, stdout, stderr = self._run(create_argv)
        if rc != 0:
            raise ExecutorError(
                "docker create failed: rc=%s out=%r err=%r"
                % (rc, str(stdout)[:200], str(stderr)[:200])
            )
        cid = str(stdout).strip()
        if not cid:
            raise ExecutorError("docker create returned no container id")
        return cid

    def start_container(self, cid):
        """docker start; on failure the container is removed + RunStartFailed."""
        rc, stdout, stderr = self._run(["start", str(cid)])
        if rc != 0:
            self.remove(cid)
            raise RunStartFailed(
                "docker start failed: rc=%s err=%r" % (rc, str(stderr or stdout)[:200])
            )

    def capture_logs(self, cid, tail=1000):
        """Best-effort (stdout, stderr) of a container; never raises."""
        try:
            rc, stdout, stderr = self._run(["logs", "--tail", str(int(tail)), str(cid)])
        except Exception:
            return ("", "")
        if rc != 0:
            return ("", "")
        return (str(stdout or ""), str(stderr or ""))

    def inspect_labels(self, target):
        """Config.Labels of a container (dict); {} when absent/unreadable."""
        rc, stdout, _stderr = self._run(["inspect", str(target)])
        if rc != 0:
            return {}
        try:
            rows = json.loads(stdout)
            row = rows[0] if isinstance(rows, list) else rows
            labels = (row.get("Config") or {}).get("Labels") or {}
        except (TypeError, ValueError, IndexError, AttributeError):
            return {}
        return dict(labels) if isinstance(labels, dict) else {}

    def inspect_json(self, target):
        """Full `docker inspect` object of one container; None if absent or
        unreadable (task 03)."""
        rc, stdout, _stderr = self._run(["inspect", str(target)])
        if rc != 0:
            return None
        try:
            rows = json.loads(stdout)
            row = rows[0] if isinstance(rows, list) else rows
        except (TypeError, ValueError, IndexError):
            return None
        return row if isinstance(row, dict) else None

    def ps_on_network(self, network):
        """Containers attached to one network, `docker ps -a` NDJSON rows
        (task 03). Raises ExecutorError when the listing fails."""
        rc, stdout, _stderr = self._run(
            ["ps", "-a", "--filter", "network=%s" % network, "--format", "{{json .}}"])
        if rc != 0:
            raise ExecutorError("docker ps failed for network %s" % network)
        rows = []
        for line in str(stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def recheck_target(self, name):
        """TOCTOU membership re-check inside the seam (raises like exec)."""
        if self._recheck is not None:
            self._recheck(str(name))

    def _never_started(self, cid):
        rc, stdout, _stderr = self._run(["inspect", "-f", "{{.State.StartedAt}}", str(cid)])
        return rc == 0 and str(stdout).strip().startswith(_NEVER_STARTED)

    # ---- ephemeral run lifecycle ----

    def run_ephemeral(self, *, image, argv, network, ttl_s, owner, job_id,
                      wait_for_exit=True, limits=None, env=None, workdir=None,
                      on_output=None, logs_tail=1000, mounts=None):
        """validate -> create -> start [-> wait -> logs -> rm -f]; returns
        (container_id, job_id). A start failure removes the container and
        raises RunStartFailed (never a fake exit 0)."""
        self.validate_image(image)
        self.validate_ttl(ttl_s)
        cid = self.create_ephemeral(
            image=image, argv=argv, network=network, owner=owner, job_id=job_id,
            limits=limits, env=env, workdir=workdir, mounts=mounts,
        )
        self.start_container(cid)
        if wait_for_exit:
            self.finish_ephemeral(cid, ttl_s=ttl_s, on_output=on_output, logs_tail=logs_tail)
        return (cid, job_id)

    @staticmethod
    def run_container_name(job_id):
        return "dockerctl-run-%s" % str(job_id)[:8]

    def create_ephemeral(self, *, image, argv, network, owner, job_id,
                         limits=None, env=None, workdir=None, mounts=None):
        name = self.run_container_name(job_id)
        return self.create_container(
            image=image, argv=argv, network=network, name=name, alias=name,
            labels={"dockerctl.owner": owner, "dockerctl.job_id": job_id},
            limits=limits, env=env, workdir=workdir, mounts=mounts,
        )

    def finish_ephemeral(self, cid, ttl_s=None, on_output=None, logs_tail=1000):
        """docker wait -> started check -> logs capture -> rm -f; returns
        the container's real exit code.

        Bounded-poll shape (item 4.2, implemented truthfully since P2R2):
        EVERY wait iteration calls the runner with its own short timeout
        slice (min(remaining ttl, runner_max_slice_s)) and the loop is
        bounded by the clock deadline t0 + ttl_s. Slice handling:
          - a runner EXCEPTION (the rc=125 "runner exception:" sentinel)
            is a slice attempt: LOOP and retry until the deadline;
          - any other rc != 0 whose iteration wall time reached the
            iteration budget is a slice overrun: LOOP and retry;
          - any other rc != 0 with the deadline NOT passed is a genuine
            failure: logs captured, rm, ExecutorError (NEVER exit 0).
        Deadline passed while running: logs captured, rm -f,
        TtlExceeded(container_id=cid).
        Task 02: a container that never started (State.StartedAt zero) is
        an ExecutorError, and on_output(stdout, stderr) receives the
        captured logs BEFORE every rm -f.
        """
        cid = str(cid)
        deadline = (
            self._clock() + float(ttl_s) if ttl_s is not None else None
        )

        def _capture_and_remove():
            out, err = self.capture_logs(cid, tail=logs_tail)
            if on_output is not None:
                try:
                    on_output(out, err)
                except Exception:
                    pass
            self.remove(cid)

        def _ttl_expired():
            _capture_and_remove()
            raise TtlExceeded(
                "ttl %s s exceeded for container %s" % (ttl_s, cid),
                container_id=cid,
            )

        while True:
            if deadline is not None and self._clock() >= deadline:
                _ttl_expired()
            if deadline is not None:
                budget = min(deadline - self._clock(), self._max_slice)
            else:
                budget = self._max_slice
            if budget <= 0:
                _ttl_expired()
            wall0 = time.monotonic()
            rc, stdout, stderr = self._run(["wait", cid], timeout_s=budget)
            wall = time.monotonic() - wall0
            raised = str(stderr or "").startswith("runner exception:")
            if deadline is not None and self._clock() >= deadline:
                _ttl_expired()
            if rc == 0:
                try:
                    code = int(str(stdout).strip().splitlines()[-1])
                except (IndexError, ValueError):
                    code = 0
                if self._never_started(cid):
                    self.remove(cid)
                    raise ExecutorError(
                        "container %s never started (State.StartedAt is zero)" % cid
                    )
                _capture_and_remove()
                return code
            if raised or wall >= budget:
                continue
            _capture_and_remove()
            raise ExecutorError(
                "docker wait failed rc=%s out=%r err=%r"
                % (rc, str(stdout)[:200], str(stderr)[:200])
            )

    def wait_and_remove(self, cid, ttl_s=None, on_output=None, logs_tail=1000):
        """Background epilogue for async runs (ttl-bounded wait, logs, rm -f)."""
        return self.finish_ephemeral(cid, ttl_s=ttl_s, on_output=on_output, logs_tail=logs_tail)

    # ---- exec precheck (item 6): deny BEFORE record, pure recording ----

    def precheck_exec(self, container, argv):
        """TOCTOU-narrowing recheck + docker-exec argv recording (no spawn).

        Runs the wired membership_recheck(container) FIRST: on deny the
        exception propagates and executor.calls stays EMPTY. On pass the
        docker-exec-shaped argv ["exec", <container>, *argv] is recorded
        (the supervisor performs the actual spawn).
        """
        container = str(container)
        if self._recheck is not None:
            self._recheck(container)
        with self._lock:
            self.calls.append(["exec", container, *[str(tok) for tok in argv]])

    def run(self, argv):
        """Raw recorded + delegated docker subcommand (used by logs/ps wrappers)."""
        return self._run(argv)
