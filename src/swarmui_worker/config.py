"""Configuration for the worker supervisor: the client's startup config plus the operator's tunables."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from typing import Mapping, Optional
from urllib.parse import urlsplit

from . import logs
from .startup import ConfigError, StartupConfig, TRANSPORT_KEY, volume_mounts

__all__ = ["ConfigError", "WorkerConfig", "generate_token"]


def _get_float(env: Mapping[str, str], name: str, default: float, minimum: float) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as ex:
        raise ConfigError(f"{name} must be a number, got '{raw}'") from ex
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _get_int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as ex:
        raise ConfigError(f"{name} must be an integer, got '{raw}'") from ex
    if value < minimum or value > maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


SWARM_LOG_LEVELS = ("verbose", "debug", "info", "init", "warning", "error", "none")
"""The values SwarmUI's --loglevel takes."""


def _get_choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, got '{raw}'")
    return raw


def _get_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got '{raw}'")


def generate_token() -> str:
    """Returns a new random worker token."""
    return secrets.token_urlsafe(48)


def _source_origin(value: str) -> str:
    """An operator-supplied HTTPS origin. Never accept credentials or a URL from a model request."""
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.port != 0 and parsed.path in ("", "/")
                and value.isascii() and value.isprintable() and not parsed.netloc.endswith(":")
                and not any(char in value for char in " ?#@%\\")):
            return value.removesuffix("/")
    except ValueError:
        pass
    raise ConfigError("SWARMUI_MODEL_SOURCE_URL must be an HTTPS origin without credentials, a path or a query")


@dataclass(frozen=True)
class WorkerConfig:
    """Everything the supervisor needs, read once at startup."""

    swarm_dir: str
    """Root of the baked SwarmUI install (contains src/bin/live_release)."""
    swarm_port: int
    """Loopback-only port SwarmUI listens on. Never exposed."""
    public_host: str
    """Interface the gateway binds to."""
    public_port: int
    """Port the gateway listens on. This is the only port a provider should expose."""
    token: Optional[str] = field(repr=False)
    """Fixed worker token from the startup config, or None to generate one per lease."""
    model_root: str
    """The Models folder to use, exactly as given (SWARMUI_MODEL_ROOT). Empty means the worker looks for it on
    the volume, and uses the image's own Models folder if it finds none."""
    volume_path: str
    """Where the provider mounted the volume with the models, from the startup config. When set, it is the
    only place searched for a Models folder."""
    volume_mounts: tuple[str, ...]
    """The provider's usual mount points, searched when no volume path is configured."""
    shadow_models: bool
    """Give this worker a private model tree of symlinks, so SwarmUI's per-folder metadata databases
    are never written onto storage shared with other workers."""
    shadow_root: str
    """Where the private model tree is built."""
    model_cache_root: str
    """Optional read-only directory of staged files addressed by SHA-256. Serverless leases only."""
    model_source_url: str = field(repr=False)
    """Alternative HTTPS origin serving staged files by digest."""
    prepare_timeout: int
    """Maximum wall time to wait for, copy and register a requested set of files."""
    idle_seconds: float
    """How long the worker may sit with no generation activity before it is released."""
    startup_grace_seconds: float
    """How long a freshly started lease may wait for its first generation before it is released."""
    max_seconds: float
    """Longest a single lease may last (0 disables). Never cuts a running generation."""
    poll_interval: float
    """Seconds between activity checks."""
    boot_timeout: float
    """Longest SwarmUI may take to start answering, and then the longest the worker waits for its backends to run."""
    tls_cert: str
    """PEM certificate for the gateway, or empty for plain HTTP (e.g. behind RunPod's HTTPS proxy).
    Vast.ai instances provide one at /etc/instance.crt, signed by Vast's root CA."""
    tls_key: str
    """PEM private key matching `tls_cert`."""
    allow_url_login: bool
    """Allow a browser to log in once with ?worker_token=..., which sets an HttpOnly cookie.
    Off by default because tokens in URLs can end up in proxy logs and browser history."""
    log_json: bool
    """Emit one JSON object per log line."""
    log_level: str
    """Python log level name."""
    swarm_log_level: str
    """SwarmUI's own log level, or empty for SwarmUI's default. `debug` shows what its backends do while they start."""

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "WorkerConfig":
        """Reads and validates the configuration. Raises ConfigError with a readable message."""
        env = os.environ if env is None else env
        startup = StartupConfig.from_env(env)
        if startup.worker_token is not None:
            # The encoded value holds the token but does not contain its text, so it is redacted on its own.
            logs.register_secret(startup.worker_token)
            logs.register_secret(env[TRANSPORT_KEY].strip())
        swarm_port = _get_int(env, "SWARMUI_INTERNAL_PORT", 7810, 1, 65535)
        if swarm_port == startup.public_port:
            raise ConfigError(f"SWARMUI_INTERNAL_PORT and the {TRANSPORT_KEY} public_port must differ")
        swarm_dir = env.get("SWARMUI_DIR", "/opt/swarmui")
        model_root = env.get("SWARMUI_MODEL_ROOT", "").strip()
        mounts = volume_mounts(env)
        shadow_models = _get_bool(env, "SWARMUI_SHADOW_MODELS", True)
        shadow_root = env.get("SWARMUI_SHADOW_ROOT", "/tmp/swarmui-models")
        cache_root = env.get("SWARMUI_MODEL_CACHE_ROOT", "").strip()
        source_url = _source_origin(env.get("SWARMUI_MODEL_SOURCE_URL", "").strip())
        if cache_root and source_url:
            raise ConfigError("Choose only one of SWARMUI_MODEL_CACHE_ROOT and SWARMUI_MODEL_SOURCE_URL")
        if cache_root or source_url:
            if startup.worker_token or not shadow_models:
                raise ConfigError("Model preparation requires serverless leases and SWARMUI_SHADOW_MODELS")
            if cache_root and not os.path.isabs(cache_root):
                raise ConfigError("SWARMUI_MODEL_CACHE_ROOT must be absolute")
            # The shadow tree is recreated even when no Models directory exists yet. Never let
            # that fallback wipe a rejected model root or any part of a shared mount.
            shadow = os.path.realpath(shadow_root)
            for path in (cache_root, model_root, startup.volume_path, *mounts):
                if path:
                    source = os.path.realpath(path)
                    if os.path.commonpath((source, shadow)) in (source, shadow):
                        raise ConfigError("SWARMUI_SHADOW_ROOT must be separate from model storage and the cache")
        tls_cert = env.get("SWARMUI_TLS_CERT", "").strip()
        tls_key = env.get("SWARMUI_TLS_KEY", "").strip()
        if bool(tls_cert) != bool(tls_key):
            raise ConfigError("SWARMUI_TLS_CERT and SWARMUI_TLS_KEY must be set together")
        for name, path in (("SWARMUI_TLS_CERT", tls_cert), ("SWARMUI_TLS_KEY", tls_key)):
            if path and not os.path.isfile(path):
                raise ConfigError(f"{name} points to '{path}', which does not exist")
        return cls(
            swarm_dir=swarm_dir,
            swarm_port=swarm_port,
            public_host=env.get("SWARMUI_PUBLIC_HOST", "0.0.0.0"),
            public_port=startup.public_port,
            token=startup.worker_token,
            model_root=model_root,
            volume_path=startup.volume_path or "",
            volume_mounts=mounts,
            shadow_models=shadow_models,
            shadow_root=shadow_root,
            model_cache_root=cache_root,
            model_source_url=source_url,
            prepare_timeout=_get_int(env, "SWARMUI_PREPARE_TIMEOUT", 600, 15, 3600),
            idle_seconds=_get_float(env, "SWARMUI_IDLE_SECONDS", 120.0, 5.0),
            startup_grace_seconds=_get_float(env, "SWARMUI_STARTUP_GRACE_SECONDS", 600.0, 5.0),
            max_seconds=_get_float(env, "SWARMUI_MAX_LEASE_SECONDS", 3600.0, 0.0),
            poll_interval=_get_float(env, "SWARMUI_POLL_INTERVAL", 5.0, 0.5),
            boot_timeout=_get_float(env, "SWARMUI_BOOT_TIMEOUT", 900.0, 10.0),
            tls_cert=tls_cert,
            tls_key=tls_key,
            allow_url_login=_get_bool(env, "SWARMUI_WORKER_ALLOW_URL_LOGIN", False),
            log_json=_get_bool(env, "SWARMUI_LOG_JSON", True),
            log_level=env.get("SWARMUI_LOG_LEVEL", "INFO").upper(),
            swarm_log_level=_get_choice(env, "SWARMUI_SWARM_LOG_LEVEL", "", SWARM_LOG_LEVELS),
        )
