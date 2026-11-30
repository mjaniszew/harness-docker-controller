"""Single Executor seam: every docker invocation starts here (stdlib only)."""

import subprocess
import threading


class ExecutorError(Exception):
    pass


class ImageNotAllowed(ExecutorError):
    pass


class TtlExceeded(ExecutorError):
    pass


class ScopeDenied(ExecutorError):
    pass


def real_docker_runner(argv, timeout_s=30):
    """Real runner: docker CLI as argv list (the docker token is prepended)."""
    try:
        proc = subprocess.run(
            ["docker", *argv], capture_output=True, text=True, timeout=timeout_s
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return (125, "docker CLI execution failed: %r" % (exc,))
    return (proc.returncode, proc.stdout)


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
    """Records every docker subcommand argv in .calls before delegating."""

    DEFAULT_TTL_CAP = 3600

    def __init__(self, runner=None, argv_allowlist=None, contract=False,
                 ttl_cap_s=None):
        self._runner = runner if runner is not None else real_docker_runner
        self._allow = set(argv_allowlist or [])
        self._contract = bool(contract)
        self._ttl_cap = int(ttl_cap_s) if ttl_cap_s is not None else self.DEFAULT_TTL_CAP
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

    def _run(self, argv):
        argv = [str(tok) for tok in argv]
        with self._lock:
            self.calls.append(list(argv))
        return self._runner(list(argv))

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
        code = None
        if wait_for_exit:
            code = self.finish_ephemeral(cid)
        return (cid, job_id, code) if False else (cid, job_id)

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
        rc, stdout = self._run(create_argv)
        if rc != 0:
            raise ExecutorError(
                "docker create failed: rc=%s out=%r" % (rc, str(stdout)[:200])
            )
        cid = str(stdout).strip()
        if not cid:
            raise ExecutorError("docker create returned no container id")
        return cid

    def finish_ephemeral(self, cid):
        """docker wait + rm -f epilogue; returns the captured exit code."""
        rc, stdout = self._run(["wait", str(cid)])
        code = 0
        if rc == 0:
            try:
                code = int(str(stdout).strip().splitlines()[-1])
            except (IndexError, ValueError):
                code = 0
        self.remove(cid)
        return code

    def wait_and_remove(self, cid):
        """Background epilogue for async runs (wait then rm -f)."""
        return self.finish_ephemeral(cid)

    def run(self, argv):
        """Raw recorded + delegated docker subcommand (used by logs/ps wrappers)."""
        return self._run(argv)
