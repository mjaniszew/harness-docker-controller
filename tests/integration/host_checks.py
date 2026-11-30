# T3 user-run-on-host checks — FIRST-PASS SKELETON (WP1).
#
# Runs on the HOST against real docker and the deployed dockerctl daemon.
# NOT executed by pytest. MUST NOT import dockerctl (host-side tooling).
#
# TODO: finalize in P3/P4/T3.

# TODO(P3/T3): row 37 — exec into a real bob-the-agent container via the
#   daemon API; assert exit code and stdout/stderr split on the wire.
# TODO(P3/T3): row 38 — /v1/run with an immutable tag on the operable
#   network; assert container auto-removal and TTL capping on the host
#   engine.
# TODO(P3/T3): row 39 — logs tailing (default tail, oversized tail clip,
#   truncation flag) against a chatty real container.
# TODO(P3/T3): row 43 — burst/concurrency: real parallel execs vs
#   concurrent_execs=4 and exec_start_per_min=30 (429 boundaries).
# TODO(P3/T3): row 44 — reap behavior: orphan a dockerctl-labeled container
#   and verify daemon-side reconcile/rm -f on the real engine.


def main() -> int:
    # TODO: finalize in P3/P4/T3
    print("host_checks skeleton: rows 37, 38, 39, 43, 44 pending (TODO P3/P4/T3)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
