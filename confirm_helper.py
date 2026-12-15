#!/usr/bin/env python3
"""dockerctl-confirm: the host-side approval CLI for the confirm gate.

Flow:
1. A dangerous op (e.g. compose down) returns `403 confirm_required` with
   `fields.intent_id`, and the intent is recorded as pending.
2. On the host, an operator inspects and decides:

       dockerctl-confirm list
       dockerctl-confirm approve <intent_id>
       dockerctl-confirm reject  <intent_id>

3. The agent redeems the approved intent for a one-time token
   (POST /v1/confirm {"intent_id"}) and retries the op with it.

Task 01 (RV-01/RV-07): approval is HOST-SIDE ONLY. The helper writes
straight into the daemon's IntentStore (<state_dir>/confirm) under the
store's cross-process flock. It makes NO network call, and the daemon
refuses every HTTP approval with 403 approval_not_allowed. The state dir
comes from `--state-dir`, or else `[server] state_dir` in `--config`, or else
/var/lib/dockerctl. With a containerized daemon, run it via
`docker exec <daemon> dockerctl-confirm ...`.

Single-writer: approve/reject take a non-blocking helper flock
(LOCK_EX|LOCK_NB). A concurrent invocation SKIPS with exit 3.
Exit codes: 0 ok, 2 refused (unknown/expired/rejected/already decided),
3 skipped (another helper holds the lock). Stdlib only.
"""

import argparse
import fcntl
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dockerctl.gate import IntentStore  # noqa: E402

DEFAULT_CONFIG = "/etc/dockerctl/dockerctl.ini"
DEFAULT_STATE_DIR = "/var/lib/dockerctl"
EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_APPROVE_SKIPPED = 3


def _load_config(path):
    from configparser import ConfigParser
    parser = ConfigParser(interpolation=None)
    parser.read(path)
    return parser


def resolve_state_dir(config_path=DEFAULT_CONFIG, state_dir=None):
    """--state-dir wins, then [server] state_dir from the config, then the default."""
    if state_dir:
        return str(state_dir)
    cfg = _load_config(config_path)
    if cfg.has_section("server"):
        value = str(cfg["server"].get("state_dir", "") or "").strip()
        if value:
            return value
    return DEFAULT_STATE_DIR


def _store(config_path, state_dir):
    return IntentStore(os.path.join(resolve_state_dir(config_path, state_dir), "confirm"))


def approve(intent_id, config_path=DEFAULT_CONFIG, state_dir=None):
    """Mark one pending intent approved in the IntentStore. Returns (ok, detail)."""
    if _store(config_path, state_dir).approve(str(intent_id)):
        return (True, "approved %s" % intent_id)
    return (False, "refused: %s is unknown, expired, rejected or already decided" % intent_id)


def reject(intent_id, config_path=DEFAULT_CONFIG, state_dir=None):
    """Reject one undecided intent; it can never yield a token. Returns (ok, detail)."""
    if _store(config_path, state_dir).reject(str(intent_id)):
        return (True, "rejected %s" % intent_id)
    return (False, "refused: %s is unknown, expired or already issued/rejected" % intent_id)


def list_intents(config_path=DEFAULT_CONFIG, state_dir=None, show_all=False):
    rows = _store(config_path, state_dir).list_intents()
    if not show_all:
        rows = [r for r in rows if r.get("status") in ("pending_approval", "approved")]
    return rows


def _fmt_ts(value):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "?"


def try_lock(path):
    """SS8.7 single-writer: acquire-or-skip (LOCK_EX|LOCK_NB); busy -> None."""
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, exist_ok=True)
        fh = open(path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dockerctl-confirm")
    parser.add_argument("action", choices=["approve", "reject", "list"])
    parser.add_argument("intent_id", nargs="?")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--state-dir", default=None,
                        help="daemon state dir (overrides [server] state_dir)")
    parser.add_argument("--all", action="store_true",
                        help="list: include expired/issued/rejected intents")
    args = parser.parse_args(argv)

    if args.action == "list":
        for rec in list_intents(args.config, args.state_dir, show_all=args.all):
            sys.stdout.write("%s  %-16s %-16s expires=%s owner=%s payload=%s\n" % (
                rec.get("intent_id"), rec.get("status"), rec.get("op"),
                _fmt_ts(rec.get("expires_at")), rec.get("owner"),
                json.dumps(rec.get("payload"), sort_keys=True),
            ))
        return EXIT_OK

    if not args.intent_id:
        parser.error("%s requires an intent_id" % args.action)
    lock_path = os.path.join(resolve_state_dir(args.config, args.state_dir),
                             "confirm", ".helper.lock")
    lock = try_lock(lock_path)
    if lock is None:
        sys.stderr.write("another dockerctl-confirm holds the lock; skipping\n")
        return EXIT_APPROVE_SKIPPED
    try:
        action = approve if args.action == "approve" else reject
        ok, detail = action(args.intent_id, config_path=args.config, state_dir=args.state_dir)
        sys.stderr.write("%s\n" % detail)
        return EXIT_OK if ok else EXIT_REFUSED
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
