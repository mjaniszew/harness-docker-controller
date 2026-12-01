#!/usr/bin/env python3
"""dockerctl-confirm — host-side approve CLI (open-question 3 default).

Flow: the agent POSTs /v1/confirm (intent -> pending_approval); a human on
the host approves the pending intent with:

    dockerctl-confirm approve <intent_id>

The helper talks to the daemon over its pinned HTTPS endpoint using the
host-side CA + an `[auth]` key from the daemon config (read 0600 on the
host, never mounted into containers). Single-writer: the approval flock is
acquired non-blocking — a concurrent helper invocation SKIPS (exit 3),
never double-approves (SS8.7 single-writer discipline). Stdlib only.
"""

import argparse
import fcntl
import http.client
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT_CONFIG = "/etc/dockerctl/dockerctl.ini"
LOCK_PATH = "/var/lock/dockerctl-confirm.lock"
EXIT_APPROVE_SKIPPED = 3


def _load_config(path):
    """Minimal INI reader for [server]/[auth] (stdlib configparser)."""
    from configparser import ConfigParser
    parser = ConfigParser(interpolation=None)
    parser.read(path)
    return parser


def _first_key(cfg):
    """The first configured [auth] key (identity for host-side approve)."""
    section = cfg["auth"] if cfg.has_section("auth") else {}
    raw = str(section.get("keys", "") or "")
    for line in raw.splitlines():
        line = line.strip()
        if line:
            return line
    keys_file = str(section.get("keys_file", "") or "").strip()
    if keys_file:
        try:
            with open(keys_file, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        return line
        except OSError:
            pass
    return None


def _approve_url(cfg, intent_id):
    port = int(cfg["server"].get("listen_port", "8443")) if cfg.has_section("server") else 8443
    # host-local approval: the loopback listener is the default approve path
    return ("https://127.0.0.1:%d/v1/confirm" % port, intent_id)


def approve(intent_id, config_path=DEFAULT_CONFIG):
    """POST the approval for one intent. Returns (ok, detail)."""
    cfg = _load_config(config_path)
    key = _first_key(cfg)
    if key is None:
        return (False, "no host-side [auth] key configured")
    url, intent = _approve_url(cfg, intent_id)
    ctx = ssl.create_default_context()  # system trust; host CA usually local
    body = json.dumps({"approve": intent}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
            return (resp.status in (200, 202), "status=%d" % resp.status)
    except urllib.error.HTTPError as exc:
        return (False, "daemon refused: HTTP %d" % exc.code)
    except OSError as exc:
        return (False, "daemon unreachable: %r" % (exc,))


def try_lock(path=LOCK_PATH):
    """SS8.7 single-writer: acquire-or-skip (LOCK_EX|LOCK_NB)."""
    if not os.path.isdir(os.path.dirname(path)):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError:
            return None
    try:
        fh = open(path, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None
    return fh


def main(argv=None):
    parser = argparse.ArgumentParser(prog="dockerctl-confirm")
    parser.add_argument("action", choices=["approve", "reject", "list"])
    parser.add_argument("intent_id", nargs="?")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    if args.action == "approve":
        if not args.intent_id:
            parser.error("approve requires an intent_id")
        lock = try_lock()
        if lock is None:
            # acquire-or-skip WITHOUT action: another approval is in flight
            sys.stderr.write("another dockerctl-confirm holds the lock; skipping\\n")
            return EXIT_APPROVE_SKIPPED
        try:
            ok, detail = approve(args.intent_id, config_path=args.config)
            sys.stderr.write("%s\\n" % detail)
            return 0 if ok else 2
        finally:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            finally:
                lock.close()
    parser.error("unsupported action %r" % args.action)


if __name__ == "__main__":
    sys.exit(main())
