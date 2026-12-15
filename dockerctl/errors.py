"""Single source of the API error-code vocabulary (task 08, RV-25).

Every error body the daemon returns has the shape
``{"error": {"code": <code>, "message": str, "fields": {...}}}``. Each code
raised anywhere in dockerctl/ must be listed here (enforced by
tests/review/test_rv_25_reload_knob.py), and each one is documented in
docs/RUNBOOK.md section O.
"""

# code -> (HTTP status, meaning)
ERROR_CODES = {
    "invalid_argument": (400, "malformed body/query field (type, range, shape)"),
    "invalid_container": (400, "container name has an illegal shape"),
    "argv_not_allowed": (400, "argv rejected by [argv_rules] / shell + metacharacter bans"),
    "image_not_allowed": (400, "image repo not in [images] allow, or no explicit tag"),
    "compose_file_unreadable": (400, "pinned compose file present but unparseable (fail-closed)"),
    "unauthorized": (401, "missing, malformed or unknown bearer token"),
    "source_network_denied": (403, "peer is not a member of an accept_from network (pre-auth)"),
    "scope_denied": (403, "target/network/compose file outside the configured scope"),
    "confirm_required": (403, "dangerous op needs host approval; fields.intent_id names the intent"),
    "confirm_expired": (403, "intent/token unknown, unapproved, used, expired or another identity's"),
    "approval_not_allowed": (403, "approval attempted over the API; use dockerctl-confirm on the host"),
    "self_target_required": (403, "the caller's container could not be resolved from its peer IP"),
    "not_compose_service": (403, "container/service is not part of the pinned compose project"),
    "not_found": (404, "unknown route or job (or another identity's job)"),
    "container_not_found": (404, "target container absent from the engine"),
    "idempotency_conflict": (409, "Idempotency-Key reused for a different (or in-flight) request"),
    "buffer_lost": (410, "requested stream offset already evicted; fields.frontier"),
    "body_too_large": (413, "request body exceeds [server] max_body_bytes (nothing was read)"),
    "too_many_streams": (429, "[limits] max_streams concurrent streams already open"),
    "rate_limited": (429, "rate limit exceeded; fields.retry_after_s"),
    "internal_error": (500, "unexpected daemon failure (also job spawn failure)"),
    "network_inspect_failed": (503, "network membership could not be verified (fail-closed)"),
    "executor_unavailable": (503, "daemon has no docker executor for this operation"),
    "container_op_failed": (503, "a docker lifecycle operation (rm) failed"),
    "daemon_busy": (503, "job buffer memory bound exhausted"),
    "run_unavailable": (503, "/v1/run: daemon has no executor"),
    "run_create_failed": (503, "/v1/run: docker create failed"),
    "run_start_failed": (503, "/v1/run: docker start failed (container removed, job failed)"),
    "run_ttl_expired": (503, "/v1/run: TTL expired (synchronous epilogue only)"),
}
