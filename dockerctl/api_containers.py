"""Task 03 (RV-09/RV-12): container lifecycle + self routes (Api mixin).

Routes:
  GET    /v1/containers                       list operable, in-scope containers
  POST   /v1/containers                       create + start a sandbox (dockerctl-sbx-*)
  GET    /v1/containers/{name}                inspect subset
  DELETE /v1/containers/{name}                owned: direct; [containers] match: confirm-gated
  POST   /v1/containers/{name}/start|stop|restart   supervised job
  POST   /v1/containers/{name}/recreate       compose pipeline (task 07 validation + gate)
  POST   /v1/self/restart                     restart the caller (resolved from its peer IP)
  POST   /v1/self/update                      confirm-gated SelfUpdateDriver job

Target rule (every named route): on an operable network AND matching
[containers] or carrying dockerctl.owner=dockerctl (Api._gate_target), with
the membership re-checked inside the executor seam right before acting.
"""

import os
import re
import threading
import uuid

from .api import (
    _OWNER_LABEL,
    _OWNER_VALUE,
    ApiError,
    _parse_run_env,
    _parse_run_workdir,
    _RunHandle,
)
from .compose_scope import (
    ComposeScopeError,
    model_digest,
    validate_compose_model,
    validate_image_ref,
)
from .config import ArgvRuleError, validate_argv
from .executor import ExecutorError, ImageNotAllowed, RunStartFailed, ScopeDenied
from .jobs import EXITED, RUNNING
from .middleware import Response
from .networkscope import NetworkInspectFailed
from .selfupdate import SelfUpdateDriver, SelfUpdateError, write_override

_SBX_PREFIX = "dockerctl-sbx-"
_SBX_SUFFIX_RE = r"[a-z0-9][a-z0-9-]{0,23}"
_VERBS = ("start", "stop", "restart")
_COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
_COMPOSE_SERVICE_LABEL = "com.docker.compose.service"


def _parse_ps_labels(raw):
    if isinstance(raw, dict):
        return dict(raw)
    out = {}
    for part in str(raw or "").split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            out[key.strip()] = value.strip()
    return out


class ApiContainers:
    """Lifecycle + self routes (mixin over Api)."""

    self_restart_delay_s = 1.0    # response is flushed before the caller dies
    self_update_poll_s = 2.0

    # ---- dispatch ----

    def _containers_dispatch(self, ctx, record, identity, parts, method):
        if parts[:2] == ["v1", "containers"]:
            if len(parts) == 2 and method == "GET":
                return self._containers_list(ctx, record, identity)
            if len(parts) == 2 and method == "POST":
                return self._sandbox_create(ctx, record, identity)
            if len(parts) == 3 and method == "GET":
                return self._container_inspect(ctx, record, identity, parts[2])
            if len(parts) == 3 and method == "DELETE":
                return self._container_delete(ctx, record, identity, parts[2])
            if len(parts) == 4 and method == "POST" and parts[3] in _VERBS:
                return self._container_verb(ctx, record, identity, parts[2], parts[3])
            if len(parts) == 4 and method == "POST" and parts[3] == "recreate":
                return self._container_recreate(ctx, record, identity, parts[2])
        if parts == ["v1", "self", "restart"] and method == "POST":
            return self._self_restart(ctx, record, identity)
        if parts == ["v1", "self", "update"] and method == "POST":
            return self._self_update(ctx, record, identity)
        return None

    # ---- helpers ----

    def _need_executor(self):
        if self._executor is None:
            raise ApiError(503, "executor_unavailable", "executor unavailable")

    def _matches_containers_map(self, name):
        patterns = (self._cfg.containers or {})
        return any(re.fullmatch(p, name) for p in patterns.values())

    def _recheck(self, name):
        try:
            self._executor.recheck_target(name)
        except NetworkInspectFailed:
            raise ApiError(503, "network_inspect_failed",
                           "container network membership could not be verified")
        except ScopeDenied:
            raise ApiError(403, "scope_denied", "container is not on an operable network",
                           fields={"cause": "membership"})

    def _is_owned(self, name):
        try:
            return self._executor.inspect_labels(name).get(_OWNER_LABEL) == _OWNER_VALUE
        except Exception:
            return False

    def _spawn_job(self, identity, kind, target, job_argv, timeout_s=120.0, delay_s=None):
        """Supervised job (rings, memory admission, registry). With delay_s
        (not None) the spawn happens on a daemon timer, after the response
        has been written."""
        estimate = 2 * self._ring_bytes
        if not self._memory_admission(estimate):
            raise ApiError(503, "daemon_busy", "memory bound exceeded")
        job_id = uuid.uuid4().hex
        self._register_job(job_id, kind, RUNNING, target, identity)
        ring_out = self._ring_cls(self._ring_bytes)
        ring_err = self._ring_cls(self._ring_bytes)
        self._hold_bytes(job_id, estimate)

        def _start():
            try:
                sup = self._supervisor_factory(
                    list(job_argv), timeout_s, ring_out, ring_err,
                    on_exit=self._on_job_exit, job_id=job_id, stdin_payload=None)
                handle = sup.start()
            except Exception as exc:
                self._release_bytes(job_id)
                self._registry.update(job_id, state="lost", error="spawn_failed: %r" % (exc,))
                return False
            self._handles[job_id] = handle
            self._sups[job_id] = sup
            return True

        if delay_s is not None:
            timer = threading.Timer(max(float(delay_s), 0.0), _start)
            timer.daemon = True
            timer.start()
        elif not _start():
            raise ApiError(500, "internal_error", "job spawn failed")
        return job_id

    def _resolve_self(self, record, peer_ip):
        """The caller's container: the operable-network member whose IP is
        the request peer. 403 self_target_required when none matches."""
        for net in [str(n) for n in (self._cfg.networks.operable or [])]:
            try:
                rows = self._executor.ps_on_network(net)
            except ExecutorError:
                raise ApiError(503, "network_inspect_failed", "container listing failed")
            for row in rows:
                name = str(row.get("Names") or "").split(",")[0].lstrip("/")
                if not name:
                    continue
                data = self._executor.inspect_json(name) or {}
                nets = ((data.get("NetworkSettings") or {}).get("Networks") or {})
                for spec in nets.values():
                    if str((spec or {}).get("IPAddress") or "") == str(peer_ip):
                        record["target"] = name
                        return name, str(data.get("Id") or row.get("ID") or name), data
        raise ApiError(403, "self_target_required",
                       "the caller's container could not be resolved from its peer IP "
                       "on an operable network")

    def _gate_with_token(self, record, identity, body, op, payload, what):
        token = body.get("confirmation_token")
        if token is None:
            intent = self._gate_store().create_intent(op, payload, owner=identity)
            raise ApiError(403, "confirm_required", "%s requires host-side approval" % what,
                           fields={"intent_id": intent["intent_id"]})
        self._consume_token(record, token, op, payload, identity=identity)

    # ---- GET /v1/containers ----

    def _containers_list(self, ctx, record, identity):
        self._limit_control(record, identity)
        self._need_executor()
        out = []
        seen = set()
        for net in [str(n) for n in (self._cfg.networks.operable or [])]:
            try:
                rows = self._executor.ps_on_network(net)
            except ExecutorError:
                raise ApiError(503, "network_inspect_failed", "container listing failed")
            for row in rows:
                name = str(row.get("Names") or "").split(",")[0].lstrip("/")
                if not name or name in seen:
                    continue
                labels = _parse_ps_labels(row.get("Labels"))
                owned = labels.get(_OWNER_LABEL) == _OWNER_VALUE
                if not (owned or self._matches_containers_map(name)):
                    continue
                seen.add(name)
                out.append({"name": name, "id": str(row.get("ID") or ""),
                            "image": str(row.get("Image") or ""),
                            "state": str(row.get("State") or ""), "owned": owned,
                            "network": net})
        return Response(200, {"containers": out})

    # ---- GET /v1/containers/{name} ----

    def _container_inspect(self, ctx, record, identity, name):
        self._limit_control(record, identity)
        self._need_executor()
        networks = self._gate_target(record, name)
        data = self._executor.inspect_json(name)
        if data is None:
            raise ApiError(404, "container_not_found", "container absent from the engine")
        cfg = data.get("Config") or {}
        labels = cfg.get("Labels") or {}
        state = data.get("State") or {}
        return Response(200, {
            "name": name,
            "id": str(data.get("Id") or ""),
            "image": str(cfg.get("Image") or ""),
            "state": str(state.get("Status") or ""),
            "health": ((state.get("Health") or {}).get("Status")),
            "networks": sorted(networks),
            "owned": labels.get(_OWNER_LABEL) == _OWNER_VALUE,
            "compose_project": labels.get(_COMPOSE_PROJECT_LABEL),
            "compose_service": labels.get(_COMPOSE_SERVICE_LABEL),
        })

    # ---- POST /v1/containers (sandbox) ----

    def _sandbox_create(self, ctx, record, identity):
        self._limit_control(record, identity)
        self._need_executor()
        body = self._body(ctx)
        image = body.get("image")
        if not isinstance(image, str) or not image.strip():
            raise ApiError(400, "invalid_argument", "image must be a non-empty string")
        record["target"] = image
        try:
            self._executor.validate_image(image)
        except ImageNotAllowed as exc:
            raise ApiError(400, "image_not_allowed", str(exc))
        argv = body.get("argv")
        if argv is not None:
            if not isinstance(argv, list) or not all(isinstance(t, str) for t in argv) or not argv:
                raise ApiError(400, "invalid_argument", "argv must be a non-empty array of strings")
            try:
                validate_argv(argv, self._argv_rules)
            except ArgvRuleError as exc:
                raise ApiError(400, "argv_not_allowed", str(exc))
        env = _parse_run_env(body.get("env"))
        workdir = _parse_run_workdir(body.get("workdir"))
        mounts = self._resolve_workspace(body)
        if mounts and not workdir:
            workdir = self.WORKSPACE_TARGET
        operable = [str(n) for n in (self._cfg.networks.operable or [])]
        network = body.get("network", operable[0] if operable else "")
        if network not in operable:
            raise ApiError(403, "scope_denied", "network is not an operable network",
                           fields={"cause": "network"})
        suffix = body.get("name_suffix") or uuid.uuid4().hex[:8]
        if not isinstance(suffix, str) or not re.fullmatch(_SBX_SUFFIX_RE, suffix):
            raise ApiError(400, "invalid_argument",
                           "name_suffix must match %s" % _SBX_SUFFIX_RE)
        name = _SBX_PREFIX + suffix
        record["target"] = name
        record["networks"] = [network]
        try:
            cid = self._executor.create_container(
                image=image, argv=argv or [], network=network, name=name, alias=name,
                labels={_OWNER_LABEL: _OWNER_VALUE, "dockerctl.kind": "sandbox"},
                limits=getattr(self._cfg, "run", None), env=env, workdir=workdir,
                mounts=mounts)
        except ExecutorError as exc:
            raise ApiError(503, "run_create_failed", str(exc))
        try:
            self._executor.start_container(cid)
        except RunStartFailed as exc:
            raise ApiError(503, "run_start_failed", str(exc))
        return Response(201, {"container": name, "container_id": cid, "network": network})

    # ---- POST /v1/containers/{name}/start|stop|restart ----

    def _container_verb(self, ctx, record, identity, name, verb):
        self._need_executor()
        self._gate_target(record, name)
        owned = self._is_owned(name)
        if not owned:
            self._limit_control(record, identity)
        self._recheck(name)
        argv = [verb, name] if verb != "stop" else ["stop", "-t", "10", name]
        job_argv = self._executor.record_job(argv)
        job_id = self._spawn_job(identity, "container-%s" % verb, name, job_argv, timeout_s=60.0)
        return Response(202, {"job_id": job_id, "container": name, "action": verb})

    # ---- DELETE /v1/containers/{name} ----

    def _container_delete(self, ctx, record, identity, name):
        self._limit_control(record, identity)
        self._need_executor()
        self._gate_target(record, name)
        body = self._body(ctx) if getattr(ctx, "body", None) else {}
        if not self._is_owned(name):
            self._gate_with_token(record, identity, body, "containers.delete",
                                  {"container": name}, "removing %s" % name)
        self._recheck(name)
        rc, _out, _err = self._executor.remove(name)
        if rc != 0:
            raise ApiError(503, "container_op_failed", "docker rm failed for %s" % name)
        return Response(200, {"container": name, "removed": True})

    # ---- POST /v1/containers/{name}/recreate ----

    def _container_recreate(self, ctx, record, identity, name):
        self._limit_control(record, identity)
        self._need_executor()
        self._gate_target(record, name)
        body = self._body(ctx)
        data = self._executor.inspect_json(name) or {}
        labels = ((data.get("Config") or {}).get("Labels") or {})
        service = labels.get(_COMPOSE_SERVICE_LABEL)
        project = labels.get(_COMPOSE_PROJECT_LABEL)
        if not service or not project:
            raise ApiError(403, "not_compose_service",
                           "%s is not a service of the pinned compose project" % name)
        flow_body = {"action": "up", "service": service}
        for key in ("image", "confirmation_token", "pull"):
            if key in body:
                flow_body[key] = body[key]
        return self._compose_flow(record, identity, flow_body, expect_project=project)

    # ---- POST /v1/self/restart ----

    def _self_restart(self, ctx, record, identity):
        self._limit_control(record, identity)
        self._need_executor()
        name, cid, _data = self._resolve_self(record, getattr(ctx, "peer_ip", None))
        self._gate_target(record, name)
        self._recheck(name)
        job_argv = self._executor.record_job(["restart", "-t", "10", cid])
        job_id = self._spawn_job(identity, "self-restart", name, job_argv, timeout_s=60.0,
                                 delay_s=float(self.self_restart_delay_s))
        return Response(202, {"job_id": job_id, "container": name, "restarting": True})

    # ---- POST /v1/self/update ----

    def _self_update(self, ctx, record, identity):
        self._limit_control(record, identity)
        self._need_executor()
        body = self._body(ctx)
        image = body.get("image")
        if not isinstance(image, str) or not image.strip():
            raise ApiError(400, "invalid_argument", "image must be a non-empty string")
        image = image.strip()
        try:
            validate_image_ref(image, self._allowed_image_repos())
            self._executor.validate_image(image)
        except (ComposeScopeError, ImageNotAllowed) as exc:
            raise ApiError(400, "image_not_allowed", str(exc))
        name, _cid, data = self._resolve_self(record, getattr(ctx, "peer_ip", None))
        self._gate_target(record, name)
        labels = ((data.get("Config") or {}).get("Labels") or {})
        service = labels.get(_COMPOSE_SERVICE_LABEL)
        agent_service = str(getattr(self._cfg.compose, "agent_service", "bob-the-agent") or "bob-the-agent")
        if service != agent_service:
            raise ApiError(403, "scope_denied",
                           "self-update is limited to the [compose] agent_service %r" % agent_service,
                           fields={"cause": "not_agent_service"})
        pinned_dir = str(getattr(self._cfg.compose, "pinned_project_dir", "") or "")
        files = list(getattr(self._cfg.compose, "compose_files", []) or ["compose.yaml"])
        override = write_override(self._compose_state_dir(), service, image)
        model = self._compose_model(pinned_dir, files[0], override=override,
                                    override_service=service, override_image=image)
        if str(model.get("name") or "") != str(labels.get(_COMPOSE_PROJECT_LABEL) or ""):
            raise ApiError(403, "not_compose_service",
                           "%s is not part of the pinned compose project" % name)
        try:
            validate_compose_model(
                model, operable=[str(n) for n in (self._cfg.networks.operable or [])],
                image_check=self._compose_image_check,
                bind_allow=list(getattr(self._cfg.compose, "bind_allow", []) or []),
                pinned_dir=pinned_dir)
        except ComposeScopeError as exc:
            status = 403 if exc.code == "scope_denied" else 400
            raise ApiError(status, exc.code, str(exc), fields=exc.fields)
        payload = {"image": image, "container": name, "model_digest": model_digest(model)}
        self._gate_with_token(record, identity, body, "self.update", payload,
                              "self-update of %s to %s" % (name, image))
        return self._start_self_update_job(identity, name, service, image, pinned_dir, files)

    def _start_self_update_job(self, identity, name, service, image, pinned_dir, files):
        estimate = 2 * self._ring_bytes
        if not self._memory_admission(estimate):
            raise ApiError(503, "daemon_busy", "memory bound exceeded")
        job_id = uuid.uuid4().hex
        self._register_job(job_id, "self-update", RUNNING, name, identity)
        handle = _RunHandle(self._ring_bytes)
        self._handles[job_id] = handle
        self._hold_bytes(job_id, estimate)
        state_dir = str(getattr(self._cfg.server, "state_dir", "/var/lib/dockerctl"))
        driver = SelfUpdateDriver(
            runner=self._executor._run,
            state_path=os.path.join(state_dir, "last-good.jsonl"),
            project_dir=pinned_dir, compose_files=files, agent_service=service,
            target=name, override_dir=self._compose_state_dir(),
            health_timeout_s=float(getattr(self._cfg.compose, "health_timeout_s", 180) or 180),
            poll_s=float(self.self_update_poll_s),
            log=lambda msg: handle.append(str(msg) + "\n"))

        def _work():
            code = 2
            try:
                res = driver.self_update(image)
                code = 1 if res.get("rolled_back") else 0
                handle.append("%s\n" % ("rollback" if code else "update-done"))
            except SelfUpdateError as exc:
                handle.append("error: %s\n" % exc, stream="stderr")
            except Exception as exc:  # pragma: no cover - defensive
                handle.append("error: %r\n" % (exc,), stream="stderr")
            finally:
                handle.finish(code)
                try:
                    cur = self._registry.get(job_id)
                    if cur is not None and cur.get("state") == RUNNING:
                        self._registry.update(
                            job_id, state=EXITED, exit_code=code,
                            duration_ms=int(handle.duration_ms or 0),
                            bytes_out=handle.bytes_out, bytes_err=handle.bytes_err)
                finally:
                    self._release_bytes(job_id)

        threading.Thread(target=_work, daemon=True).start()
        return Response(202, {"job_id": job_id, "container": name, "image": image})
