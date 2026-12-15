"""P3 daemon-side additions: ApiComposeConfirm mixin.

Routes: POST /v1/compose (pinned compose surface + dangerous gate) and
POST /v1/confirm (intent -> approval -> one-time token). The mixin is
composed into the Api class; all errors pass through the pinned ApiError
shape. The compose job argv is recorded through the single Executor seam
(DockerExecutor.record_job, task 08) and spawned by the supervisor factory
(argv lists; zero agent-supplied paths; no env-var overrides).
"""

import json
import math
import os
import re
import uuid

from . import miniyaml
from .audit import utc_ts
from .compose_scope import (
    COMPOSE_FILE_UNREADABLE,
    PROJECT_PIN,
    ComposeScopeError,
    classify_action,
    compose_cli_argv,
    compose_doc_readability,
    enforce_project_pin,
    model_digest,
    model_summary,
    normalize_local_model,
    validate_action,
    validate_compose_file,
    validate_compose_model,
    validate_image_ref,
)
from .gate import TOKEN_TTL_S, IntentStore
from .selfupdate import write_override
from .middleware import RateLimited, Response
from .api import ApiError



def _compose_scope_cfg(cfg):
    compose = getattr(cfg, "compose", None)
    pinned = str(getattr(compose, "pinned_project_dir", "") or "")
    files = list(getattr(compose, "compose_files", []) or ["compose.yaml"])
    return pinned, files


class ApiComposeConfirm:
    """Compose + confirmation-gate handlers (mixin over Api)."""

    def _gate_store(self):
        """The IntentStore bound to the daemon state dir (state/confirm)."""
        if getattr(self, "_gate", None) is None:
            state_dir = str(getattr(self._cfg.server, "state_dir", "/var/lib/dockerctl"))
            self._gate = IntentStore(os.path.join(state_dir, "confirm"))
        return self._gate

    # ---- POST /v1/confirm ----

    def _confirm(self, ctx, record, identity):
        self._limit_control(record, identity)
        body = self._body(ctx)
        intent_id = body.get("intent_id")
        store = self._gate_store()
        # Task 01 (RV-01): approval is HOST-SIDE ONLY. No request arriving on
        # a gateway listener may approve an intent - the operator runs
        # `dockerctl-confirm approve <id>`, which writes the IntentStore
        # directly. The intent is left untouched (stays pending).
        if body.get("approve") is not None:
            raise ApiError(
                403, "approval_not_allowed",
                "approval is host-side only: dockerctl-confirm approve <intent_id>",
            )
        if intent_id is None:
            # step 1: NEW intent (op + payload), owned by the caller
            op = body.get("op")
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            if not isinstance(op, str) or not op.strip():
                raise ApiError(400, "invalid_argument", "op must be a non-empty string")
            rec = store.create_intent(op, payload, owner=identity)
            record["outcome"] = "ok"
            return Response(202, {
                "intent_id": rec["intent_id"],
                "status": rec["status"],
                "expires_at": rec["expires_at"],
            })
        # step 2: an intent_id present -> issue the one-time token IF the
        # intent was approved host-side, is unexpired, never issued, and is
        # redeemed by the identity that created it
        if store.get_intent(intent_id) is None:
            raise ApiError(403, "confirm_expired", "unknown intent")
        rec = store.issue_token(intent_id, identity=identity)
        if rec is None:
            raise ApiError(
                403, "confirm_expired",
                "intent not approved, already issued, or expired",
            )
        record["outcome"] = "ok"
        return Response(201, {
            "confirmation_token": rec["confirmation_token"],
            "expires_in_s": int(rec["expires_in_s"]),
            "intent_id": intent_id,
        })

    # ---- POST /v1/compose ----

    def _consume_token(self, record, token, op, payload, identity=None):
        """One-time token validation bound to op + payload + owner; None -> 403."""
        if not isinstance(token, str) or not token:
            raise ApiError(403, "confirm_expired", "missing confirmation token")
        bound = self._gate_store().consume(token, op, payload, identity=identity)
        if bound is None:
            raise ApiError(403, "confirm_expired", "token expired, unknown, or already used")
        record["confirm_intent_id"] = bound.get("intent_id")
        return bound

    def _compose(self, ctx, record, identity):
        self._limit_control(record, identity)
        return self._compose_flow(record, identity, self._body(ctx))

    def _compose_flow(self, record, identity, body, expect_project=None):
        """The ONE compose pipeline (also used by POST
        /v1/containers/{name}/recreate, task 03): input checks -> image ref
        -> override (RV-08) -> resolved-model validation (task 07) -> gate ->
        execute."""
        try:
            # 1. action enum (row 9)
            action = validate_action(body.get("action"))

            # 2. project pin (row 10) — value != pin -> scope_denied
            enforce_project_pin(body.get("project"))
            record["target"] = "compose:%s" % PROJECT_PIN

            # 3. compose-file allowlist (row 11) + dangerous classifier below
            pinned_dir, allowlist = _compose_scope_cfg(self._cfg)
            compose_file = body.get("compose_file") or (
                allowlist[0] if allowlist else "compose.yaml"
            )
            validated_file = validate_compose_file(compose_file, allowlist)
        except ComposeScopeError as exc:
            status = 403 if exc.code == "scope_denied" else 400
            raise ApiError(status, exc.code, str(exc))

        has_image = body.get("image") is not None
        service = body.get("service")
        if service is not None and (not isinstance(service, str)
                                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", service)):
            raise ApiError(400, "invalid_argument", "service must be a compose service name")

        # 4. deploy image ref (bare :latest ban, SS8.6 (a)). MAJOR 10: the
        #    compose-layer ref validation runs UNCONDITIONALLY (executor-None
        #    included) BEFORE any other use of the raw string.
        if has_image:
            image = str(body.get("image") or "").strip()
            try:
                validate_image_ref(image, self._allowed_image_repos())
            except ComposeScopeError as exc:
                raise ApiError(400, exc.code, str(exc))
            if self._executor is not None:
                try:
                    self._executor.validate_image(image)
                except Exception as exc:
                    raise ApiError(400, "image_not_allowed", str(exc))

        # 4b. RV-08: the deploy override (0640, sanitized name) pinning the
        #     image on the target service is WRITTEN before validation and
        #     is part of the validated model.
        override = None
        override_service = None
        image = None
        if has_image:
            image = str(body.get("image") or "").strip()
            override_service = service or str(
                getattr(self._cfg.compose, "agent_service", "bob-the-agent") or "bob-the-agent")
            override = write_override(self._compose_state_dir(), override_service, image)

        # 5. task 07 (RV-03): resolve + validate the WHOLE compose model
        #    BEFORE the gate and the executor, for every action. A refused
        #    model never creates an approval intent.
        model = self._compose_model(pinned_dir, validated_file, override=override,
                                    override_service=override_service, override_image=image)
        services = (model.get("services") or {}) if isinstance(model, dict) else {}
        if expect_project is not None and str(model.get("name") or "") != str(expect_project):
            raise ApiError(403, "not_compose_service",
                           "container belongs to compose project %r, not the pinned project" % expect_project,
                           fields={"project": expect_project})
        for svc in (service, override_service):
            if svc is not None and svc not in services:
                raise ApiError(403, "not_compose_service",
                               "service %r is not part of the pinned compose project" % svc,
                               fields={"service": svc})
        try:
            validate_compose_model(
                model,
                operable=[str(n) for n in (self._cfg.networks.operable or [])],
                image_check=self._compose_image_check,
                bind_allow=list(getattr(self._cfg.compose, "bind_allow", []) or []),
                pinned_dir=pinned_dir,
            )
        except ComposeScopeError as exc:
            status = 403 if exc.code == "scope_denied" else 400
            raise ApiError(status, exc.code, str(exc), fields=exc.fields)
        digest = model_digest(model)
        record["model_digest"] = digest

        # 6. gate (rows 13/14/8 + task 07): down; up with an image; up/build
        #    whenever the model digest differs from the last approved one.
        #    The intent/token payload binds the digest + a service summary.
        kind = classify_action(action, has_image=has_image,
                               digest_approved=(digest == self._approved_digest()))
        payload = {k: body.get(k) for k in ("action", "project", "compose_file", "image", "pull", "service")
                   if k in body}
        payload["model_digest"] = digest
        payload["services"] = model_summary(model)
        gated = kind == "dangerous"
        if gated:
            token = body.get("confirmation_token")
            if token is None:
                intent = self._gate_store().create_intent(
                    "compose.%s" % action, payload, owner=identity,
                )
                raise ApiError(
                    403, "confirm_required",
                    "compose %s requires host-side approval" % action,
                    fields={"intent_id": intent["intent_id"]},
                )
            self._consume_token(record, token, "compose.%s" % action, payload, identity=identity)

        # 7. execute through the single Executor seam (recorded argv)
        resp = self._compose_execute(
            record, identity, action, validated_file, pinned_dir, body, has_image,
            override=override, service=service,
        )
        if gated and action in ("up", "build") and resp.status == 202:
            self._store_approved_digest(digest)
        return resp

    # ---- task 07 helpers ----

    def _allowed_image_repos(self):
        return set(
            str(r) for r in
            list(getattr(getattr(self._cfg, "images", None), "allow", []) or [])
        )

    def _compose_image_check(self, image):
        validate_image_ref(image, self._allowed_image_repos())
        if self._executor is not None:
            self._executor.validate_image(image)

    def _compose_state_dir(self):
        state_dir = str(getattr(self._cfg.server, "state_dir", "/var/lib/dockerctl"))
        return os.path.join(state_dir, "compose")

    def _compose_model(self, pinned_dir, compose_file, override=None,
                       override_service=None, override_image=None):
        """Production: the model resolved by `docker compose config` through
        the executor seam (with the deploy override, when any). Without an
        executor (tests): the local parse, normalized to the same shape and
        patched with the override image. Errors never echo compose stderr."""
        if self._executor is not None:
            files = [compose_file] + ([override] if override else [])
            try:
                return self._executor.compose_config(pinned_dir, files)
            except Exception:
                raise ApiError(
                    400, COMPOSE_FILE_UNREADABLE,
                    "compose file could not be resolved by docker compose config "
                    "(details withheld; check it on the host)",
                )
        try:
            doc = self._read_compose_doc(pinned_dir, compose_file)
        except ComposeScopeError as exc:
            raise ApiError(400, exc.code, str(exc))
        model = normalize_local_model(doc, pinned_dir)
        if override_service and override_service in model.get("services", {}):
            model["services"][override_service]["image"] = override_image
        return model

    def _approved_digest_path(self):
        state_dir = str(getattr(self._cfg.server, "state_dir", "/var/lib/dockerctl"))
        return os.path.join(state_dir, "compose", "approved.json")

    def _approved_digest(self):
        try:
            with open(self._approved_digest_path(), "r", encoding="utf-8") as fh:
                return str(json.load(fh).get("digest") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    def _store_approved_digest(self, digest):
        path = self._approved_digest_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"digest": digest, "approved_at": utc_ts()}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _read_compose_doc(self, pinned_dir, compose_file):
        """Local compose parse (Api without an executor, i.e. tests): PyYAML
        when present, else the stdlib subset parser dockerctl.miniyaml.

        P3fix major 8: a PRESENT-but-unreadable file FAILS CLOSED with
        ComposeScopeError('compose_file_unreadable') — a PyYAML parse
        error, a non-dict load (None for empty content) and the
        mini-parser's unreadable surface never fall through to the empty
        doc. The ABSENT-file path (OSError -> empty doc) is UNCHANGED, and
        the fail-closed readability guard (compose_scope module) runs on
        raw + doc in BOTH parse paths so PyYAML-available test semantics
        stay identical to prod."""
        path = os.path.join(str(pinned_dir), str(compose_file))
        doc = {"services": {}, "networks": {}}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            return doc  # absent file: empty doc (nothing to validate)
        try:
            import yaml  # type: ignore  # test-only affordance; stdlib-only prod
        except ImportError:
            yaml = None
        if yaml is not None:
            # P3fix major 8: safe_load raising ANY Exception or returning
            # a non-dict (None for empty content) fails CLOSED here — no
            # fallthrough to the mini-parser under an unreadable load.
            try:
                loaded = yaml.safe_load(raw)
            except Exception as exc:  # yaml.YAMLError et al: fail-closed
                raise ComposeScopeError(
                    "compose_file_unreadable",
                    "compose file %s cannot be parsed by PyYAML (%s); "
                    "refused fail-closed" % (str(compose_file), type(exc).__name__),
                ) from exc
            if not isinstance(loaded, dict):
                raise ComposeScopeError(
                    "compose_file_unreadable",
                    "compose file %s did not load as a YAML mapping (%s); "
                    "refused fail-closed"
                    % (str(compose_file), type(loaded).__name__),
                )
            doc = loaded
        else:
            try:
                doc = miniyaml.parse(raw)
            except miniyaml.MiniYamlError as exc:
                raise ComposeScopeError(
                    COMPOSE_FILE_UNREADABLE,
                    "compose file %s uses YAML the local parser cannot verify (%s); "
                    "refused fail-closed" % (str(compose_file), exc),
                )
            if not isinstance(doc, dict):
                raise ComposeScopeError(
                    COMPOSE_FILE_UNREADABLE,
                    "compose file %s is not a mapping; refused fail-closed" % str(compose_file),
                )
        compose_doc_readability(doc, raw)  # P3fix major 8 fail-closed guard
        return doc

    def _compose_execute(self, record, identity, action, compose_file,
                         pinned_dir, body, has_image, override=None, service=None):
        """The compose job: argv built ONLY from module-level pins; recorded
        through the single Executor seam and streamed via the job pipeline."""
        # MAJOR 7 fix: compose_ops_per_min enforcement. This hook fires at
        # the top of _compose_execute — i.e. AFTER the single-use token
        # consumption in _compose — so the confirm-gate invariant (the 2nd
        # compose POST of a token flow -> confirm_expired, never a pre-gate
        # 429) stays intact; every token flow counts exactly one bucket hit.
        if self._limiter is not None:
            try:
                self._limiter.acquire_compose(identity)
            except RateLimited as rl:
                raise ApiError(
                    429,
                    "rate_limited",
                    "compose rate limit exceeded",
                    fields={"retry_after_s": int(math.ceil(float(rl.retry_after_s)))},
                )
        pull = bool(body.get("pull"))
        timeout_raw = body.get("timeout_s")
        timeout_s = 120.0
        if timeout_raw is not None:
            if isinstance(timeout_raw, bool):
                raise ApiError(400, "invalid_argument", "timeout_s must be an integer")
            try:
                timeout_s = float(int(timeout_raw))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_argument", "timeout_s must be an integer")
            if timeout_s <= 0:
                raise ApiError(400, "invalid_argument", "timeout_s must be positive")
            timeout_s = min(timeout_s, 3600.0)
        # P3-fix blocker 1: the pull pair lives INSIDE compose_cli_argv now
        # (single argv shape; no API-level append to avoid duplicates).
        argv = compose_cli_argv(
            action=action, compose_file=compose_file, pinned_dir=pinned_dir,
            extra_files=([override] if override else ()),
            pull=pull, service=service,
        )
        # task 08 (RV-25): compose jobs go through the single Executor seam
        # (recorded in executor.calls) and the same memory admission as exec
        if self._executor is not None:
            base_job_argv = self._executor.record_job(argv)
        else:
            base_job_argv = ["docker"] + [str(t) for t in argv]

        estimate = 2 * self._ring_bytes
        if not self._memory_admission(estimate):
            raise ApiError(503, "daemon_busy", "memory bound exceeded")
        job_id = uuid.uuid4().hex
        self._register_job(job_id, "compose", "running", "compose:%s" % PROJECT_PIN, identity)
        ring_out = self._ring_cls(self._ring_bytes)
        ring_err = self._ring_cls(self._ring_bytes)
        try:
            sup = self._supervisor_factory(
                base_job_argv, timeout_s, ring_out, ring_err,
                on_exit=self._on_job_exit, job_id=job_id,
                stdin_payload=None,
            )
            handle = sup.start()
        except (OSError, ValueError) as exc:
            self._registry.update(job_id, state="lost", error="spawn_failed: %r" % (exc,))
            raise ApiError(500, "internal_error", "job spawn failed")
        self._handles[job_id] = handle
        self._sups[job_id] = sup
        self._hold_bytes(job_id, estimate)
        return Response(202, {"job_id": job_id})
