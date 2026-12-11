"""Explicit runtime configuration (only entrypoints read environment variables)."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4329
DEFAULT_DATA_DIR_NAME = ".local/share/oc-hub"
DEFAULT_OC_UPDATE_TIMEOUT_SEC = 120.0

_TRUE_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_ENV_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})


def _parse_bool_env(name: str, raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in _TRUE_ENV_VALUES:
        return True
    if norm in _FALSE_ENV_VALUES:
        return False
    raise ValueError(
        f"Invalid boolean value for {name}: {raw!r} (expected one of true/false/1/0/yes/no/on/off)"
    )


def _parse_positive_float_env(name: str, raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid positive number for {name}: {raw!r} (expected float > 0)"
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Invalid positive number for {name}: {raw!r} (expected finite float > 0)")
    return value


@dataclass(frozen=True)
class HubConfig:
    """Immutable configuration injected into Daemon, MCP bridge, and CLI."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    data_dir: Path = Path.home() / DEFAULT_DATA_DIR_NAME
    global_opencode_dir: Path = Path.home() / ".config" / "opencode"
    opencode_bin: str = "opencode"
    default_wait_timeout_sec: float = 120.0
    max_wait_timeout_sec: float = 3600.0
    control_rpc_timeout_sec: float = 30.0
    cancel_grace_timeout_sec: float = 5.0
    models_cache_ttl_sec: float = 300.0
    auto_update_on_startup: bool = False
    oc_update_timeout_sec: float = DEFAULT_OC_UPDATE_TIMEOUT_SEC
    hub_url_override: str | None = None

    @property
    def hub_url(self) -> str:
        if self.hub_url_override:
            return self.hub_url_override.rstrip("/")
        return f"http://{self.host}:{self.port}"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "tmp" / "uploads"

    @classmethod
    def from_env(
        cls,
        *,
        host: str | None = None,
        port: int | None = None,
        data_dir: Path | None = None,
        global_opencode_dir: Path | None = None,
        opencode_bin: str | None = None,
        auto_update_on_startup: bool | None = None,
        oc_update_timeout_sec: float | None = None,
        hub_url: str | None = None,
    ) -> HubConfig:
        """Build HubConfig from explicit overrides falling back to OC_HUB_* env vars."""
        resolved_host = host or os.environ.get("OC_HUB_HOST") or DEFAULT_HOST
        raw_port = os.environ.get("OC_HUB_PORT")
        resolved_port = port if port is not None else (int(raw_port) if raw_port else DEFAULT_PORT)

        raw_data_dir = os.environ.get("OC_HUB_DATA_DIR")
        resolved_data_dir = (
            data_dir
            if data_dir is not None
            else (
                Path(raw_data_dir).expanduser()
                if raw_data_dir
                else Path.home() / DEFAULT_DATA_DIR_NAME
            )
        )

        raw_oc_cfg = os.environ.get("OC_CONFIG_DIR")
        xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
        default_oc_cfg = (
            Path(xdg_cfg).expanduser() / "opencode"
            if xdg_cfg and xdg_cfg.strip()
            else Path.home() / ".config" / "opencode"
        )
        resolved_oc_cfg = (
            global_opencode_dir
            if global_opencode_dir is not None
            else (Path(raw_oc_cfg).expanduser() if raw_oc_cfg else default_oc_cfg)
        )

        resolved_opencode_bin = opencode_bin or os.environ.get("OC_BIN") or "opencode"
        resolved_auto_update = (
            auto_update_on_startup
            if auto_update_on_startup is not None
            else _parse_bool_env(
                "OC_HUB_AUTO_UPDATE",
                os.environ.get("OC_HUB_AUTO_UPDATE"),
                default=False,
            )
        )
        if oc_update_timeout_sec is not None:
            if not math.isfinite(oc_update_timeout_sec) or oc_update_timeout_sec <= 0:
                raise ValueError(
                    "oc_update_timeout_sec must be a finite number > 0, "
                    f"got {oc_update_timeout_sec!r}"
                )
            resolved_update_timeout = float(oc_update_timeout_sec)
        else:
            resolved_update_timeout = _parse_positive_float_env(
                "OC_UPDATE_TIMEOUT_SEC",
                os.environ.get("OC_UPDATE_TIMEOUT_SEC"),
                default=DEFAULT_OC_UPDATE_TIMEOUT_SEC,
            )
        resolved_hub_url = hub_url or os.environ.get("OC_HUB_URL") or None

        return cls(
            host=resolved_host,
            port=resolved_port,
            data_dir=resolved_data_dir,
            global_opencode_dir=resolved_oc_cfg,
            opencode_bin=resolved_opencode_bin,
            auto_update_on_startup=resolved_auto_update,
            oc_update_timeout_sec=resolved_update_timeout,
            hub_url_override=resolved_hub_url,
        )
