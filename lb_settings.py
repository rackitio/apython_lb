"""
Application settings, resolved from three sources in priority order.

    environment variable  >  [settings] in apython_lb.toml  >  built-in default

Environment wins so an existing deployment that sets env vars keeps its
exact behavior after this file stopped being the only source. For that to
be meaningful the Docker image must NOT set the tunables itself -- an ENV
line in the image would override the config file for every stock-image
user and make it inert. The image therefore sets only paths and secrets;
the shipped apython_lb.toml carries the value defaults.

Secrets are deliberately absent: APP_SECRET_KEY and MANAGE_BASIC_AUTH are
read from the environment at their point of use and must never be read
from the config file, which is routinely mounted from a Kubernetes
ConfigMap.

Values are resolved ONCE, when load() is called during startup, and stored
as plain attributes -- the request hot path does an attribute lookup, not
an env or dict lookup. Nothing here is re-read per request, so editing
[settings] in the file takes effect at the next restart; RESTART_ONLY
below documents which keys additionally cannot take effect at all without
one, and ConfigFile's reload path warns when one of those changes on disk.

Lives at the repo root (not under classes/ or decorators/) so both
packages can import it without a circular import, and imports nothing from
them -- main.py hands it the file's [settings] table rather than this
module reading the file itself.
"""

import logging
import os

logger = logging.getLogger(__name__)

VALID_POLICIES = {"round_robin", "sticky_session", "sticky_ip"}


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def _as_str_set(value) -> frozenset[str]:
    """Comma-separated string (env) or TOML array (file) -> frozenset.

    Anything iterable that isn't a string is taken as already-separated --
    including the frozenset() default, which str().split(",") would
    otherwise turn into the single entry "frozenset()". That value is
    truthy, which silently flipped readiness() onto its named-backends
    branch and made /health evaluate a backend that doesn't exist.
    """
    if isinstance(value, str):
        items = value.split(",")
    elif hasattr(value, "__iter__"):
        items = list(value)
    else:
        items = str(value).split(",")
    return frozenset(str(i).strip() for i in items if str(i).strip())


def _as_opt_int(value) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


# name -> (env var, default, coercion)
#
# One row per setting, so a default exists in exactly one place. Before
# this, IP_TRACKER_404_THRESHOLD defaulted to 10 in classes/ip_tracker.py
# and 4 in main.py, and whichever caller won decided the behavior; the
# values below are the ones main.py was actually passing, i.e. what
# deployments have really been running.
_SPEC: dict[str, tuple[str, object, object]] = {
    # ── proxying / retries ───────────────────────────────────────────── #
    "lb_max_attempts": ("LB_MAX_ATTEMPTS", 3, int),
    "lb_upstream_http2": ("LB_UPSTREAM_HTTP2", True, _as_bool),
    "lb_upstream_verify_tls": ("LB_UPSTREAM_VERIFY_TLS", True, _as_bool),
    "lb_upstream_timeout_seconds": ("LB_UPSTREAM_TIMEOUT_SECONDS", 30.0, float),
    # ── backends / health ────────────────────────────────────────────── #
    "health_check_interval": ("HEALTH_CHECK_INTERVAL", 60, int),
    "config_poll_interval": ("CONFIG_POLL_INTERVAL", 10, int),
    "health_ready_min_backends": ("HEALTH_READY_MIN_BACKENDS", None, _as_opt_int),
    "health_ready_backends": ("HEALTH_READY_BACKENDS", frozenset(), _as_str_set),
    "dns_nameservers": ("DNS_NAMESERVERS", "8.8.8.8,1.1.1.1", str),
    # ── rate limiting / abuse ────────────────────────────────────────── #
    "rate_limit_requests": ("RATE_LIMIT_REQUESTS", 100, int),
    "rate_limit_window_seconds": ("RATE_LIMIT_WINDOW_SECONDS", 60, int),
    "ip_tracker_404_threshold": ("IP_TRACKER_404_THRESHOLD", 4, int),
    "ip_tracker_window_seconds": ("IP_TRACKER_WINDOW_SECONDS", 120, int),
    "ip_tracker_penalty_duration": ("IP_TRACKER_PENALTY_DURATION", 300, int),
    # ── affinity maps ────────────────────────────────────────────────── #
    "sticky_ip_max_entries": ("STICKY_IP_MAX_ENTRIES", 10000, int),
    "sticky_session_max_entries": ("STICKY_SESSION_MAX_ENTRIES", 10000, int),
    # ── metrics dashboard ────────────────────────────────────────────── #
    "metrics_history_interval": ("METRICS_HISTORY_INTERVAL", 5.0, float),
    "metrics_history_points": ("METRICS_HISTORY_POINTS", 180, int),
    # ── restart-only (see RESTART_ONLY) ──────────────────────────────── #
    "max_content_length": ("MAX_CONTENT_LENGTH", 16 * 1024 * 1024, int),
    "modsecurity_enabled": ("MODSECURITY_ENABLED", False, _as_bool),
    "modsecurity_rules_file": ("MODSECURITY_RULES_FILE", "/app/modsecurity.conf", str),
    "modsecurity_fail_closed": ("MODSECURITY_FAIL_CLOSED", False, _as_bool),
}

# Keys that cannot take effect without a restart even in principle, because
# the thing they configure is built once before or during startup. Changing
# one in the file is not an error -- it just does nothing until the process
# restarts, so the reload path says so out loud rather than letting someone
# conclude the setting is broken.
#
# Four settings are absent from _SPEC entirely, because they are read before
# any of this exists and so cannot come from the file at all:
# HYPERCORN_WORKERS and HYPERCORN_WORKER_CLASS (Hypercorn reads them through
# hypercorn_config.py before this module is imported), SQLITE_DB and the
# config file's own path (bootstrap), and LOG_LEVEL -- Hypercorn re-applies
# its own logging dict after the app's, so a file-sourced level would be
# silently clobbered for part of the process. They stay environment-only and
# the README documents them as such.
RESTART_ONLY = frozenset(
    {
        "max_content_length",
        "modsecurity_enabled",
        "modsecurity_rules_file",
        "modsecurity_fail_closed",
        "dns_nameservers",
    }
)


class Settings:
    def __init__(self):
        self._file: dict = {}
        self._loaded = False
        self.load({})

    def load(self, file_settings: dict | None) -> None:
        """
        Resolve every setting from env > file > default and store it as an
        attribute. Call once at startup, after the config file is parsed
        and before anything that reads a setting is constructed.
        """
        self._file = dict(file_settings or {})
        unknown = set(self._file) - set(_SPEC)
        if unknown:
            # Typos in a config file are otherwise completely silent.
            logger.warning(
                f"Ignoring unknown key(s) in [settings]: {sorted(unknown)}. "
                f"Valid keys: {sorted(_SPEC)}"
            )

        for name, (env_var, default, cast) in _SPEC.items():
            raw = os.environ.get(env_var)
            source = "env"
            if raw is None or raw == "":
                if name in self._file:
                    raw, source = self._file[name], "file"
                else:
                    raw, source = default, "default"
            try:
                setattr(self, name, cast(raw) if raw is not None else None)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Setting {name!r} (from {source}) has an invalid value {raw!r}: {exc}"
                ) from exc
        self._loaded = True

    def restart_only_changes(self, new_file_settings: dict | None) -> list[str]:
        """Which RESTART_ONLY keys differ between the loaded file settings
        and a freshly parsed set -- for the reload path to warn about."""
        new = dict(new_file_settings or {})
        return sorted(
            key
            for key in RESTART_ONLY
            if key in set(self._file) | set(new) and self._file.get(key) != new.get(key)
        )

    def note_file_reload(self, new_file_settings: dict | None) -> list[str]:
        """
        Called when the config file has been reloaded. [[routes]] and
        [[backends]] take effect immediately; [settings] does not, and for
        RESTART_ONLY keys it cannot. Warn rather than let someone edit a
        value, watch nothing happen, and conclude the setting is broken.

        Records the new values so a given change is reported once rather
        than on every poll tick, and returns the keys reported.
        """
        changed = self.restart_only_changes(new_file_settings)
        if changed:
            logger.warning(
                f"[settings] changed on disk for {changed} -- these take effect at the "
                "next restart, not on reload, because what they configure is built "
                "during startup. Routes and backends did reload."
            )
        self._file = dict(new_file_settings or {})
        return changed


# The single instance everything imports. main.py calls load() on it during
# startup; until then it holds the env-or-default resolution, which is what
# a test or a direct import of a submodule sees.
settings = Settings()
