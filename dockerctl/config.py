"""Strict INI config loader for dockerctl (Python stdlib only)."""

import logging
import os
import re
from configparser import ConfigParser, Error as ConfigParseError
from types import SimpleNamespace

log = logging.getLogger("dockerctl")

DEFAULT_STATE_DIR = "/var/lib/dockerctl"

SECTIONS = {
    "server": {
        "listen_port",
        "allow_loopback",
        "state_dir",
        "cert_file",
        "key_file",
        "handshake_timeout_s",
        "max_body_bytes",
        "max_connections",
    },
    "networks": {
        "accept_from",
        "operable",
        "cache_refresh_s",
        "refresh_on_miss",
    },
    "auth": {
        "keys",
        "keys_file",
        "boot_fail_closed",
        "reload_s",
    },
    "limits": {
        "exec_start_per_min",
        "concurrent_execs",
        "compose_ops_per_min",
        "control_ops_per_min",
        "ring_buffer_bytes",
        "total_buffered_bytes",
        "logs_tail_default",
        "logs_tail_max",
        "follow_timeout_s",
        "run_default_ttl_s",
        "run_ttl_cap_s",
        "docker_runner_slice_s",
        "watch_interval_s",
        "max_streams",
    },
    "containers": None,  # free-form: name -> anchored regex
    "compose": {"pinned_project_dir", "compose_files", "bind_allow", "agent_service",
                "health_timeout_s"},
    "images": {"allow"},
    "argv_rules": {"exact", "prefix"},
    # task 02: optional limits for dockerctl-created (/v1/run) containers;
    # the TTL cap stays [limits] run_ttl_cap_s (no second knob)
    "run": {"memory", "cpus", "pids_limit", "read_only"},
    # task 09: host workspace that sandboxes/runs may bind at /workspace
    "sandbox": {"workspace_root", "workspace_container_root"},
}

_RUN_DEFAULTS = {"memory": "512m", "cpus": "1.0", "pids_limit": 256, "read_only": False}

REQUIRED_SECTIONS = ("server", "networks", "auth", "limits")

_LIMIT_DEFAULTS = {
    "exec_start_per_min": 30,
    "concurrent_execs": 4,
    "compose_ops_per_min": 2,
    "control_ops_per_min": 60,
    "ring_buffer_bytes": 5242880,
    "total_buffered_bytes": 33554432,
    "logs_tail_default": 200,
    "logs_tail_max": 1000,
    "follow_timeout_s": 60,
    "run_default_ttl_s": 600,
    "run_ttl_cap_s": 3600,
    "watch_interval_s": 5,
    "max_streams": 16,
}
_SLICE_DEFAULT_S = 5.0
_RELOAD_DEFAULT_S = 15
_RELOAD_MIN_S = 5


class ConfigError(Exception):
    pass


# ===== argv rules (plan rows 1-5) =====

ARGV_METACHARS = (";", "&", "|", "`", "$", "(", ")", "<", ">", "\n")

# Built-in default-exec deny set; ALWAYS enforced over any configured rule.
# Task 07 (RV-21): compared on the BASENAME of argv[0] (/bin/sh == sh), and
# extended with the wrappers that would launch any of them (env sh,
# busybox sh, nice bash, timeout 5 sh, xargs ..., nsenter ...).
ARGV_DENY_BINARIES = frozenset(
    {"sh", "bash", "dash", "ash", "zsh", "ksh", "csh", "tcsh", "fish", "su", "sudo", "doas"}
)
ARGV_DENY_WRAPPERS = frozenset(
    {"env", "busybox", "nice", "nohup", "timeout", "xargs", "stdbuf", "setsid",
     "chroot", "unshare", "nsenter", "ionice", "taskset", "script", "watch"}
)


class ArgvRuleError(Exception):
    pass


class ArgvRules:
    """Immutable argv rule set: exact token-lists + argv[0] prefix tokens."""

    def __init__(self, exact=None, prefix=None):
        self.exact = [list(rule) for rule in (exact or [])]
        self.prefix = list(prefix or [])

    def __repr__(self):
        return "ArgvRules(exact=%r, prefix=%r)" % (self.exact, self.prefix)


def build_argv_rules(parser_section_dict):
    """Build an ArgvRules from ini-style strings (multi values = newlines)."""
    raw = dict(parser_section_dict or {})
    exact = []
    for line in _split_newlines(raw.get("exact", "")):
        exact.append(line.split())
    prefix = _split_newlines(raw.get("prefix", ""))
    return ArgvRules(exact, prefix)


def validate_argv(argv, rules, *, endpoint=None):
    """None on OK; raises ArgvRuleError on any violation.

    Policy (task 07, RV-21):
      1. argv must be a non-empty JSON-array-like of str elements
      2. metacharacters ;&|`$()<><newline> are rejected in argv[0] only -
         docker exec never runs a shell, so later tokens are inert data
         (grep 'a|b', python -c 'x; y' are legitimate)
      3. basename(argv[0]) in the built-in shell/su deny set or the
         wrapper deny set ALWAYS wins over rules
      4. rules must match: exact whole-argv equality or full-token argv[0]
         prefix equality (no substring/prefix collision)
      5. no rules configured -> DENIED (default deny)
    """
    del endpoint  # reserved for per-endpoint rule sets
    if not isinstance(argv, (list, tuple)):
        raise ArgvRuleError("argv must be a JSON array of strings")
    if len(argv) == 0:
        raise ArgvRuleError("argv must be non-empty")
    for element in argv:
        if not isinstance(element, str):
            raise ArgvRuleError(
                "argv elements must be strings (bad element %r)" % (element,)
            )
    for char in ARGV_METACHARS:
        if char in argv[0]:
            raise ArgvRuleError(
                "argv[0] %r contains forbidden metacharacter %r" % (argv[0], char)
            )
    base = os.path.basename(argv[0])
    if base in ARGV_DENY_BINARIES or argv[0] in ARGV_DENY_BINARIES:
        raise ArgvRuleError(
            "argv[0] %r is in the built-in deny set (shell/su binaries)" % (argv[0],)
        )
    if base in ARGV_DENY_WRAPPERS:
        raise ArgvRuleError(
            "argv[0] %r is a command wrapper (built-in deny set)" % (argv[0],)
        )
    exact = list(getattr(rules, "exact", None) or []) if rules is not None else []
    prefix = list(getattr(rules, "prefix", None) or []) if rules is not None else []
    if not exact and not prefix:
        raise ArgvRuleError("no [argv_rules] configured (default deny)")
    for rule in exact:
        if list(argv) == list(rule):
            return None
    for token in prefix:
        if argv[0] == token:
            return None
    raise ArgvRuleError(
        "argv %r matches no exact/prefix rule" % (list(argv),)
    )


def _as_bool(section, key, raw):
    lowered = str(raw).strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise ConfigError("[%s] %s: invalid boolean %r (expected true/false)" % (section, key, raw))


def _as_int(section, key, raw):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise ConfigError("[%s] %s: invalid integer %r" % (section, key, raw))


def _split_newlines(raw):
    return [s.strip() for s in str(raw).splitlines() if s.strip()]


def _split_multi(raw):
    return [s.strip() for s in re.split(r"[\n,]+", str(raw or "")) if s.strip()]


def _required(section, key, raw):
    if raw is None:
        raise ConfigError("[%s] missing required key: %s" % (section, key))
    return raw


def _require_nonempty(section, key, values):
    if not values:
        raise ConfigError("[%s] %s: required non-empty" % (section, key))
    return values


def _load_ini(path):
    parser = ConfigParser(interpolation=None)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            parser.read_file(fh, source=str(path))
    except OSError as exc:
        raise ConfigError("cannot read config %s: %s" % (path, exc))
    except ConfigParseError as exc:
        raise ConfigError("invalid INI %s: %s" % (path, exc))
    return parser


def _check_keys(section_name, parser):
    allowed = SECTIONS.get(section_name)
    if allowed is None:
        return
    section = parser[section_name]
    for key in section.keys():
        if key.lower() not in allowed:
            raise ConfigError("[%s] unknown key: %s" % (section_name, key))


def _check_sections(parser):
    for name in parser.sections():
        if name not in SECTIONS:
            raise ConfigError("unknown section [%s]" % name)
    for name in REQUIRED_SECTIONS:
        if not parser.has_section(name):
            raise ConfigError("missing required section [%s]" % name)


def _build_server(parser):
    raw = {}
    if parser.has_section("server"):
        _check_keys("server", parser)
        raw = dict(parser["server"])
    state_dir = str(raw.get("state_dir", DEFAULT_STATE_DIR)).strip()
    if not state_dir:
        state_dir = DEFAULT_STATE_DIR
    cert_file = str(raw.get("cert_file", "")).strip() or state_dir.rstrip("/") + "/server.crt"
    key_file = str(raw.get("key_file", "")).strip() or state_dir.rstrip("/") + "/server.key"
    # task 06 (RV-15/RV-16/RV-22): connection-level bounds
    limits = {}
    for key, default, minimum in (("handshake_timeout_s", 10, 1),
                                  ("max_body_bytes", 1 << 20, 1024),
                                  ("max_connections", 64, 1)):
        value = _as_int("server", key, raw.get(key, default))
        if value < minimum:
            raise ConfigError("[server] %s must be >= %d" % (key, minimum))
        limits[key] = value
    return SimpleNamespace(
        listen_port=_as_int("server", "listen_port", raw.get("listen_port", 8443)),
        allow_loopback=_as_bool("server", "allow_loopback", raw.get("allow_loopback", "false")),
        state_dir=state_dir,
        cert_file=cert_file,
        key_file=key_file,
        **limits,
    )


def _build_networks(parser):
    raw = dict(parser["networks"])
    _check_keys("networks", parser)
    accept_from = _split_multi(_required("networks", "accept_from", raw.get("accept_from")))
    _require_nonempty("networks", "accept_from", accept_from)
    operable = _split_multi(_required("networks", "operable", raw.get("operable")))
    _require_nonempty("networks", "operable", operable)
    if not set(operable) <= set(accept_from):
        # task 08 (RV-25): a boot error, no longer a warning - an operable
        # network whose members could never call the daemon is a misconfig
        raise ConfigError(
            "[networks] operable networks outside accept_from: %s"
            % sorted(set(operable) - set(accept_from))
        )
    cache_refresh_s = 15
    if "cache_refresh_s" in raw:
        cache_refresh_s = _as_int(
            "networks", "cache_refresh_s", _required("networks", "cache_refresh_s", raw["cache_refresh_s"])
        )
    refresh_on_miss = True
    if "refresh_on_miss" in raw:
        refresh_on_miss = _as_bool(
            "networks", "refresh_on_miss", _required("networks", "refresh_on_miss", raw["refresh_on_miss"])
        )
    return SimpleNamespace(
        accept_from=accept_from,
        operable=operable,
        cache_refresh_s=cache_refresh_s,
        refresh_on_miss=refresh_on_miss,
    )


def _build_auth(parser, state_dir):
    raw = dict(parser["auth"])
    _check_keys("auth", parser)
    keys = _split_newlines(raw.get("keys", ""))
    keys_file = str(raw.get("keys_file", "")).strip() or None
    boot_fail_closed = True
    if "boot_fail_closed" in raw:
        boot_fail_closed = _as_bool(
            "auth", "boot_fail_closed", _required("auth", "boot_fail_closed", raw["boot_fail_closed"])
        )
    reload_s = _RELOAD_DEFAULT_S
    if "reload_s" in raw:
        reload_s = _as_int("auth", "reload_s", _required("auth", "reload_s", raw["reload_s"]))
        if reload_s < _RELOAD_MIN_S:
            raise ConfigError("[auth] reload_s must be >= %d" % _RELOAD_MIN_S)
    return SimpleNamespace(
        keys=keys,
        keys_file=keys_file,
        boot_fail_closed=boot_fail_closed,
        token_dir=state_dir.rstrip("/") + "/tokens",
        reload_s=reload_s,
    )


def _build_limits(parser):
    raw = dict(parser["limits"])
    _check_keys("limits", parser)
    values = {}
    for key, default in _LIMIT_DEFAULTS.items():
        if key in raw:
            values[key] = _as_int("limits", key, _required("limits", key, raw[key]))
        else:
            values[key] = default
    values["docker_runner_slice_s"] = _SLICE_DEFAULT_S
    if "docker_runner_slice_s" in raw:
        try:
            value = float(str(raw["docker_runner_slice_s"]).strip())
        except ValueError:
            value = -1.0
        if value <= 0:
            raise ConfigError("[limits] docker_runner_slice_s must be a positive number")
        values["docker_runner_slice_s"] = value
    return SimpleNamespace(**values)


def _build_containers(parser):
    if not parser.has_section("containers"):
        return {}
    mapping = {}
    for name, pattern in parser["containers"].items():
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError("[containers] %s: invalid regex %r: %s" % (name, pattern, exc))
        if not (pattern.startswith("^") and pattern.endswith("$")):
            raise ConfigError(
                "[containers] %s: regex must be anchored with ^...$ (missing anchors)" % (name,)
            )
        mapping[name] = pattern
    return mapping


def _build_compose(parser):
    if not parser.has_section("compose"):
        return SimpleNamespace(pinned_project_dir="", compose_files=[], bind_allow=[],
                               agent_service="bob-the-agent", health_timeout_s=180)
    raw = dict(parser["compose"])
    _check_keys("compose", parser)
    pinned = str(raw.get("pinned_project_dir", "")).strip()
    bind_allow = _split_multi(raw.get("bind_allow", ""))
    from .compose_scope import path_is_forbidden, resolve_bind_entry
    for entry in bind_allow:
        if path_is_forbidden(resolve_bind_entry(entry, pinned)):
            raise ConfigError(
                "[compose] bind_allow entry %r resolves to a forbidden host path "
                "(/, /etc, /proc, /sys, /dev, /run, /var/run, /var/lib/docker, docker.sock ...)"
                % entry
            )
    agent_service = str(raw.get("agent_service", "bob-the-agent")).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", agent_service):
        raise ConfigError("[compose] agent_service %r is not a valid service name" % agent_service)
    health_timeout_s = 180
    if "health_timeout_s" in raw:
        health_timeout_s = _as_int("compose", "health_timeout_s", raw["health_timeout_s"])
        if health_timeout_s < 10:
            raise ConfigError("[compose] health_timeout_s must be >= 10")
    return SimpleNamespace(
        pinned_project_dir=pinned,
        compose_files=_split_multi(raw.get("compose_files", "")),
        bind_allow=bind_allow,
        agent_service=agent_service,
        health_timeout_s=health_timeout_s,
    )


def _build_images(parser):
    if not parser.has_section("images"):
        return SimpleNamespace(allow=[])
    raw = dict(parser["images"])
    _check_keys("images", parser)
    return SimpleNamespace(allow=_split_multi(raw.get("allow", "")))


def _build_run(parser):
    values = dict(_RUN_DEFAULTS)
    if not parser.has_section("run"):
        return SimpleNamespace(**values)
    _check_keys("run", parser)
    raw = dict(parser["run"])
    if "memory" in raw:
        memory = str(raw["memory"]).strip().lower()
        if not re.fullmatch(r"[1-9][0-9]*[bkmg]?", memory):
            raise ConfigError("[run] memory: expected e.g. 512m, got %r" % raw["memory"])
        values["memory"] = memory
    if "cpus" in raw:
        cpus = str(raw["cpus"]).strip()
        try:
            ok = float(cpus) > 0
        except ValueError:
            ok = False
        if not ok:
            raise ConfigError("[run] cpus: expected a positive number, got %r" % raw["cpus"])
        values["cpus"] = cpus
    if "pids_limit" in raw:
        pids = _as_int("run", "pids_limit", raw["pids_limit"])
        if pids <= 0:
            raise ConfigError("[run] pids_limit must be > 0")
        values["pids_limit"] = pids
    if "read_only" in raw:
        flag = str(raw["read_only"]).strip().lower()
        if flag not in ("true", "false", "yes", "no", "1", "0", "on", "off"):
            raise ConfigError("[run] read_only: expected a boolean, got %r" % raw["read_only"])
        values["read_only"] = flag in ("true", "yes", "1", "on")
    return SimpleNamespace(**values)


def _build_sandbox(parser):
    if not parser.has_section("sandbox"):
        return SimpleNamespace(workspace_root="", workspace_container_root="")
    _check_keys("sandbox", parser)
    raw = dict(parser["sandbox"])
    root = str(raw.get("workspace_root", "")).strip()
    view = str(raw.get("workspace_container_root", "")).strip()
    if root:
        from .compose_scope import path_is_forbidden
        if not os.path.isabs(root):
            raise ConfigError("[sandbox] workspace_root must be an absolute host path")
        if path_is_forbidden(root):
            raise ConfigError("[sandbox] workspace_root %r is a forbidden host path" % root)
    if view and not os.path.isabs(view):
        raise ConfigError("[sandbox] workspace_container_root must be absolute")
    return SimpleNamespace(workspace_root=os.path.normpath(root) if root else "",
                           workspace_container_root=os.path.normpath(view) if view else "")


def _build_argv_rules(parser):
    if not parser.has_section("argv_rules"):
        return ArgvRules()
    raw = dict(parser["argv_rules"])
    _check_keys("argv_rules", parser)
    return build_argv_rules(raw)


def load_config(path):
    """Load and strictly validate a dockerctl INI file."""
    parser = _load_ini(path)
    _check_sections(parser)
    server = _build_server(parser)
    networks = _build_networks(parser)
    auth = _build_auth(parser, server.state_dir)
    limits = _build_limits(parser)
    return SimpleNamespace(
        server=server,
        networks=networks,
        auth=auth,
        limits=limits,
        containers=_build_containers(parser),
        compose=_build_compose(parser),
        images=_build_images(parser),
        argv_rules=_build_argv_rules(parser),
        run=_build_run(parser),
        sandbox=_build_sandbox(parser),
    )
