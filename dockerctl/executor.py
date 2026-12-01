"""Single Executor seam: every docker invocation starts here (stdlib only)."""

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


def real_docker_runner(argv, timeout_s=30):
    """Real runner: docker CLI as argv list (the docker token is prepended).

    Returns (rc, stdout, stderr); a runner-level failure (CLI timeout /
    OSError) is rc=125 with the failure text on stderr — NEVER rc=0.
    """
    try:
        proc = subprocess.run(
            ["docker", *argv], capture_output=True, text=True, timeout=timeout_s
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

    def __init__(self, runner=None, argv_allowlist=None, contract=False,
                 ttl_cap_s=None, clock=time.monotonic, membership_recheck=None,
                 runner_max_slice_s=None):
        self._runner = runner if runner is not None else real_docker_runner
        self._allow = set(argv_allowlist or [])
        self._contract = bool(contract)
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
    def contract(self):
        return self._contract

    @property
    def argv_allowlist(self):
        return sorted(self._allow)

    def add_allow(self, repo):
        self._allow.add(str(repo))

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

    def exec_argv(self, container, argv):
        return ["exec", str(container), *[str(tok) for tok in argv]]

    def remove(self, cid):
        return self._run(["rm", "-f", str(cid)])

    def logs_argv(self, container, tail):
        return ["logs", "--tail", str(int(tail)), str(container)]

    def ps_by_label(self, owner):
        return [
            "ps",
            "--filter",
            "label=dockerctl.owner=%s" % owner,
            "--format",
            "{{json .}}",
        ]

    def inspect(self, target):
        return ["inspect", str(target)]

    # ---- ephemeral run lifecycle ----

    def run_ephemeral(self, *, image, argv, network, ttl_s, owner, job_id,
                      wait_for_exit=True):
        """create -> wait -> rm -f (all recorded); returns (container_id, job_id)."""
        self.validate_image(image)
        self.validate_ttl(ttl_s)
        cid = self.create_ephemeral(
            image=image, argv=argv, network=network, owner=owner, job_id=job_id
        )
        if wait_for_exit:
            self.finish_ephemeral(cid, ttl_s=ttl_s)
        return (cid, job_id)

    def create_ephemeral(self, *, image, argv, network, owner, job_id):
        create_argv = [
            "create",
            "--network",
            str(network),
            "--label",
            "dockerctl.owner=%s" % owner,
            "--label",
            "dockerctl.job_id=%s" % job_id,
            "--name",
            "dockerctl-run-%s" % str(job_id)[:8],
            str(image),
            *[str(tok) for tok in argv],
        ]
        rc, stdout, stderr = self._run(create_argv)
        if rc != 0:
            raise ExecutorError(
                "docker create failed: rc=%s out=%r" % (rc, str(stdout)[:200])
            )
        cid = str(stdout).strip()
        if not cid:
            raise ExecutorError("docker create returned no container id")
        return cid

    def finish_ephemeral(self, cid, ttl_s=None):
        """docker wait + rm -f epilogue; returns the captured exit code.

        Bounded-poll shape (item 4.2, implemented truthfully since P2R2):
        EVERY wait iteration calls the runner with its own short timeout
        slice (min(remaining ttl, runner_max_slice_s)) and the loop is
        bounded by the clock deadline t0 + ttl_s (self._clock for the TTL
        deadline; time.monotonic measures the real per-iteration wall time
        so fake/jumping clocks only feed the deadline). Slice handling:
          - a runner EXCEPTION (converted by _run to the rc=125
            "runner exception:" sentinel) is a slice attempt: LOOP and
            retry until the deadline — never a propagating error;
          - any other rc != 0 whose iteration wall time reached the
            iteration budget is a slice overrun: LOOP and retry (the
            deadline pre-check of a later pass raises TtlExceeded);
          - any other rc != 0 with the deadline NOT passed is a genuine
            failure: rm still happens + ExecutorError (NEVER exit 0).
        When the deadline passes while the container is still running:
        rm -f through the seam + TtlExceeded(container_id=cid) (existing
        semantics preserved). wait_and_remove keeps the same return
        contract (exit code int).
        """
        cid = str(cid)
        deadline = (
            self._clock() + float(ttl_s) if ttl_s is not None else None
        )

        def _ttl_expired():
            self.remove(cid)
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
                self.remove(cid)
                return code
            # slice handling: a raised runner exception or a runner call
            # that overran its iteration budget is a slice-timeout — retry
            # (the loop-head deadline check trips TtlExceeded in time).
            # Everything else, deadline not passed: a GENUINE wait failure —
            # distinct from ttl — never exit code 0.
            if raised or wall >= budget:
                continue
            self.remove(cid)
            raise ExecutorError(
                "docker wait failed rc=%s out=%r err=%r"
                % (rc, str(stdout)[:200], str(stderr)[:200])
            )

    def wait_and_remove(self, cid, ttl_s=None):
        """Background epilogue for async runs (ttl-bounded wait then rm -f)."""
        return self.finish_ephemeral(cid, ttl_s=ttl_s)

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
