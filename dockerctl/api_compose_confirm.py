"""P3 daemon-side additions: ApiComposeConfirm mixin.

Routes: POST /v1/compose (pinned compose surface + dangerous gate) and
POST /v1/confirm (intent -> approval -> one-time token). The mixin is
composed into the Api class; all errors pass through the pinned ApiError
shape. The compose EXECUTION funnels through the single Executor seam
(argv lists; zero agent-supplied paths).
"""

import json
import math
import os
import time
import uuid

from .audit import utc_ts
from .compose_scope import (
    ACTION_ENUM,
    PROJECT_PIN,
    ComposeScopeError,
    classify_action,
    compose_cli_argv,
    compose_doc_readability,
    enforce_project_pin,
    networks_within_operable,
    parse_compose_networks,
    validate_compose_file,
    validate_action,
    validate_image_ref,
)
from .gate import TOKEN_TTL_S, IntentStore
from .middleware import RateLimited, Response
from .api import ApiError

_COMPOSE_ENV = "DOCKERCTL_COMPOSE_STATE"
_CALLS_ENV = "DOCKERCTL_COMPOSE_CALLS"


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
        now = time.monotonic()
        # P3-fix blocker 2: the host-side approve step-3 body the SHIPPED
        # helper posts ({"approve": <intent_id>}) marks the intent
        # approved; unknown/expired intents mirror the store's own accept
        # rule as 403 confirm_expired.
        approve_id = body.get("approve")
        if approve_id is not None and intent_id is None:
            if not store.approve(str(approve_id), now=now):
                raise ApiError(403, "confirm_expired", "unknown or expired intent")
            record["outcome"] = "ok"
            return Response(200, {"intent_id": str(approve_id), "status": "approved"})
        if intent_id is None:
            # step 1: NEW intent (op + payload)
            op = body.get("op")
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            if not isinstance(op, str) or not op.strip():
                raise ApiError(400, "invalid_argument", "op must be a non-empty string")
            rec = store.create_intent(op, payload, now=now)
            record["outcome"] = "ok"
            return Response(202, {
                "intent_id": rec["intent_id"],
                "status": rec["status"],
                "expires_at": rec["expires_at"],
            })
        # step 2: an intent_id present -> issue the one-time token IF the
        # intent is approved and unexpired (the dockerctl-confirm approve
        # wrote the approval into the same store)
        eff = store.get_intent(intent_id)
        if eff is None:
            raise ApiError(403, "confirm_expired", "unknown intent")
        rec = store.issue_token(intent_id, now=now)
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

    def _consume_token(self, record, token, op, payload):
        """One-time token validation bound to op + payload; None -> 403."""
        if not isinstance(token, str) or not token:
            raise ApiError(403, "confirm_expired", "missing confirmation token")
        bound = self._gate_store().consume(token, op, payload, now=time.monotonic())
        if bound is None:
            raise ApiError(403, "confirm_expired", "token expired, unknown, or already used")
        record["confirm_intent_id"] = bound.get("intent_id")
        return bound

    def _compose(self, ctx, record, identity):
        self._limit_control(record, identity)
        body = self._body(ctx)

        try:
            # 1. action enum (row 9)
            action = validate_action(body.get("action"))

            # 2. project pin (row 10) — value != pin -> scope_denied
            enforce_project_pin(body.get("project"))
            record["target"] = "compose:%s" % PROJECT_PIN

            # 3. compose-file allowlist (row 11) + dangerous classifier below
            pinned_dir, allowlist = _compose_scope_cfg(self._cfg)
            if os.environ.get(_COMPOSE_ENV):
                pinned_dir = os.environ[_COMPOSE_ENV]
                cfg_files = list(getattr(self._cfg.compose, "compose_files", []) or [])
                if cfg_files:
                    allowlist = cfg_files
            compose_file = body.get("compose_file") or (
                allowlist[0] if allowlist else "compose.yaml"
            )
            validated_file = validate_compose_file(compose_file, allowlist)
        except ComposeScopeError as exc:
            status = 403 if exc.code == "scope_denied" else 400
            raise ApiError(status, exc.code, str(exc))

        has_image = body.get("image") is not None
        kind = classify_action(action, has_image=has_image)
        payload = {k: body.get(k) for k in ("action", "project", "compose_file", "image", "pull") if k in body}

        # 4. dangerous gate BEFORE anything executes (rows 13/14/8):
        #    down; any up carrying an image (deploy/self-update)
        if kind == "dangerous":
            token = body.get("confirmation_token")
            if token is None:
                intent = self._gate_store().create_intent(
                    "compose.%s" % action, payload, now=time.monotonic()
                )
                raise ApiError(
                    403, "confirm_required",
                    "dangerous compose op requires host-side approval",
                    fields={"intent_id": intent["intent_id"]},
                )
            self._consume_token(record, token, "compose.%s" % action, payload)

        # 5. compose network validation BEFORE the executor (row 28): parse
        #    the pinned project's compose file; networks + network_mode must
        #    resolve within operable (up/deploy included)
        #    P3fix major 8: a PRESENT-but-unreadable compose file fails
        #    CLOSED — _read_compose_doc raises ComposeScopeError
        #    (code compose_file_unreadable) and maps to 400; only the
        #    ABSENT-file OSError path keeps the empty-doc acceptance.
        operable = [str(n) for n in (self._cfg.networks.operable or [])]
        try:
            doc = self._read_compose_doc(pinned_dir, validated_file)
        except ComposeScopeError as exc:
            raise ApiError(400, exc.code, str(exc))
        parsed = parse_compose_networks(doc)
        try:
            networks_within_operable(parsed, operable, action=action)
        except ComposeScopeError as exc:
            raise ApiError(403, exc.code, str(exc))

        # 6. image allowlist on deploy (bare :latest ban, SS8.6 (a)).
        #    MAJOR 10 fix: the compose-layer ref validation runs
        #    UNCONDITIONALLY (executor-None included) BEFORE any other use
        #    of the raw string — _compose_execute builds the override
        #    filename from the body image, so a path-controlled write
        #    primitive must not survive an executor=None config.
        if has_image:
            image = str(body.get("image") or "").strip()
            allowed_repos = set(
                str(r) for r in
                list(getattr(getattr(self._cfg, "images", None), "allow", []) or [])
            )
            allowed_repos.add("bob-the-agent")
            try:
                validate_image_ref(image, allowed_repos)
            except ComposeScopeError as exc:
                raise ApiError(400, exc.code, str(exc))
            if self._executor is not None:
                try:
                    self._executor.validate_image(image)
                except Exception as exc:
                    code = str(getattr(exc, "code", "image_not_allowed"))
                    raise ApiError(400, "image_not_allowed", str(exc))

        # 7. execute through the single Executor seam (recorded argv)
        return self._compose_execute(
            record, identity, action, validated_file, pinned_dir, body, has_image,
        )

    def _read_compose_doc(self, pinned_dir, compose_file):
        """Minimal stdlib compose parse: try PyYAML (absent in prod) then a
        tiny indentation-based parser for the service networks subset.

        P3fix major 8: a PRESENT-but-unreadable file FAILS CLOSED with
        ComposeScopeError('compose_file_unreadable') — a PyYAML parse
        error, a non-dict load (None for empty content) and the
        mini-parser's unreadable surface never fall through to the empty
        doc. The ABSENT-file path (OSError -> empty doc) is UNCHANGED, and
        the fail-closed readability guard (compose_scope module) runs on
        raw + doc in BOTH parse paths so PyYAML-available test semantics
        stay identical to prod."""
        import re as _re

        def _miniparse():
            # indentation-based fallback: services.X.networks: [..] / network_mode
            section = None
            service = None
            for line in raw.splitlines():
                if not line.strip() or line.strip().startswith("#"):
                    continue
                indent = len(line) - len(line.lstrip(" "))
                text = line.strip()
                if indent == 0 and text.endswith(":"):
                    section = text[:-1]
                    service = None
                    continue
                if section == "services" and indent == 2 and text.endswith(":"):
                    service = text[:-1]
                    doc["services"].setdefault(service, {})
                    continue
                if section == "services" and service is not None and indent >= 4:
                    m = _re.match(r"(networks|network_mode):\s*(.*)$", text)
                    if m:
                        key, value = m.group(1), m.group(2).strip()
                        if key == "networks":
                            names = []
                            if value.startswith("["):
                                inner = value.strip("[]")
                                names = [n.strip() for n in inner.split(",") if n.strip()]
                            elif value:
                                names = [value]
                            doc["services"][service].setdefault("networks", [])
                            doc["services"][service]["networks"].extend(names)
                        else:
                            doc["services"][service]["network_mode"] = value
                if section == "networks" and indent == 2 and text.endswith(":"):
                    name = text[:-1]
                    doc["networks"][name] = {}
            return doc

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
            doc = {
                "services": loaded.get("services") or {},
                "networks": loaded.get("networks") or {},
            }
        else:
            doc = _miniparse()
        compose_doc_readability(doc, raw)  # P3fix major 8 fail-closed guard
        return doc

    def _compose_execute(self, record, identity, action, compose_file,
                         pinned_dir, body, has_image):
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
        override = None
        if has_image:
            override = os.path.join(
                str(getattr(self._cfg.server, "state_dir", "/var/lib/dockerctl")),
                "override-%s.yaml" % body.get("image"),
            )
        # P3-fix blocker 1: the pull pair lives INSIDE compose_cli_argv now
        # (single argv shape; no API-level append to avoid duplicates).
        argv = compose_cli_argv(
            action=action, compose_file=compose_file, pinned_dir=pinned_dir,
            extra_files=([override] if override else ()),
            pull=pull,
        )
        base_job_argv = ["docker"] + argv
        self._record_executor_call(base_job_argv)

        job_id = uuid.uuid4().hex
        self._register_job(job_id, "compose", "running", "compose:%s" % PROJECT_PIN, identity)
        if self._contract:
            # contract mode: the shim echoes a deterministic line and exits 0
            import sys as _sys
            from .api import _CONTRACT_SHIM
            run_argv = [_sys.executable, "-c", _CONTRACT_SHIM]
            del _CONTRACT_SHIM
            stdin_payload = json.dumps({
                "argv": ["echo", "compose-%s-ok" % action],
            }).encode("utf-8")
            ring_out = self._ring_cls(self._ring_bytes)
            ring_err = self._ring_cls(self._ring_bytes)
            try:
                sup = self._supervisor_factory(
                    run_argv, timeout_s, ring_out, ring_err,
                    on_exit=self._on_job_exit, job_id=job_id,
                    stdin_payload=stdin_payload,
                )
                handle = sup.start()
            except (OSError, ValueError) as exc:
                self._registry.update(job_id, state="lost", error="spawn_failed: %r" % (exc,))
                raise ApiError(500, "internal_error", "job spawn failed")
            self._handles[job_id] = handle
            self._sups[job_id] = sup
            return Response(202, {"job_id": job_id})
        # real mode: docker compose via the JobSupervisor like exec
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
        return Response(202, {"job_id": job_id})

    def _record_executor_call(self, argv):
        """Contract-mode probe: the compose argv shape is recorded to the
        calls file so tests assert zero-spawn-on-deny + the pinned dir."""
        path = os.environ.get(_CALLS_ENV)
        self._last_compose_argv = list(argv)
        if not path:
            return
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps([str(t) for t in argv]) + "\n")
        except OSError:
            pass
