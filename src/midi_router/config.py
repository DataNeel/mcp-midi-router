"""YAML config load, validate, save, and device-name resolution."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from midi_router.models import Config, Device, Route

DEFAULT_CONFIG_DIR = Path.home() / ".midi-router"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"


class ConfigError(ValueError):
    """Raised when a config document or route set is invalid."""


def default_config() -> Config:
    """The shipped default: Digitakt 2 clock/control fan-out plus IAC host control."""
    return Config(
        devices={
            "iac": Device(kind="virtual", port_name="IAC Driver Bus 1"),
            "digitakt": Device(kind="hardware", port_name="Digitakt 2"),
            "syntakt": Device(kind="hardware", port_name="Syntakt"),
            "minifreak": Device(kind="hardware", port_name="MiniFreak"),
            "zoia": Device(kind="hardware", port_name="ZOIA Euroburo"),
        },
        configs={
            "digitakt-clock": [
                Route(
                    **{
                        "from": "digitakt",
                        "to": ["syntakt", "minifreak", "zoia"],
                        "types": ["clock", "transport", "channel"],
                    }
                ),
                Route(**{"from": "iac", "to": ["digitakt"], "types": ["channel"]}),
            ],
        },
    )


def validate_routes(routes: list[Route], devices: dict[str, Device]) -> None:
    """Reject unknown device names and any route whose destination includes its source."""
    for route in routes:
        if route.from_device not in devices:
            raise ConfigError(f"unknown source device: {route.from_device!r}")
        for dest in route.to:
            if dest not in devices:
                raise ConfigError(f"unknown destination device: {dest!r}")
            if dest == route.from_device:
                raise ConfigError(
                    f"no-echo violation: route {route.from_device!r} -> {dest!r} would feed itself"
                )


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Config:
    """Load and validate the YAML config; missing file returns the shipped default."""
    if not path.exists():
        return default_config()
    raw = yaml.safe_load(path.read_text())
    if raw is None:
        return default_config()
    try:
        config = Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid config at {path}: {exc}") from exc
    for name, routes in config.configs.items():
        try:
            validate_routes(routes, config.devices)
        except ConfigError as exc:
            raise ConfigError(f"config {name!r}: {exc}") from exc
    return config


def save_config(config: Config, path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Persist the config document to YAML, creating the directory if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = config.model_dump(mode="json", by_alias=True, exclude_none=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def resolve_port(port_names: list[str], device: Device) -> str | None:
    """Case-insensitive substring match of device.port_name against live port names."""
    needle = device.port_name.lower()
    for port_name in port_names:
        if needle in port_name.lower():
            return port_name
    return None
