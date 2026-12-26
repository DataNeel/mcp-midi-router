"""MCP server: bearer auth, tool definitions, entrypoint."""

from __future__ import annotations

import os
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl, Field

from midi_router.config import (
    ConfigError,
    load_config,
    resolve_port,
)
from midi_router.config import save_config as persist_config
from midi_router.models import Route
from midi_router.router import MidiBackend, MidiRouter, build_router, validate_msg_bytes

PUBLIC_URL = os.environ.get("MCP_MIDI_PUBLIC_URL", "https://midi.neel.sh/mcp")

# `from` is a reserved Python keyword; the MCP tool schema needs it as a field
# name. Module level so PEP 563 string annotations resolve at registration.
FromDevice = Annotated[str, Field(description="stable source device name", alias="from")]


class StaticTokenVerifier(TokenVerifier):
    """Single-user deployment: one static bearer token from the environment."""

    def __init__(self, token: str) -> None:
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if token == self._token:
            return AccessToken(
                token=token,
                client_id="obvious",
                scopes=["midi:control"],
                resource=PUBLIC_URL,
            )
        return None


def build_mcp_server(router: MidiRouter) -> MCPServer:
    """Construct the MCPServer with auth and the seven tools bound to `router`."""
    token = os.environ.get("MCP_MIDI_TOKEN", "")
    if not token:
        raise SystemExit(
            "MCP_MIDI_TOKEN is not set; refusing to serve an unauthenticated MIDI router"
        )

    mcp = MCPServer(
        "midi-router",
        token_verifier=StaticTokenVerifier(token),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl("https://neel.sh"),
            resource_server_url=AnyHttpUrl(PUBLIC_URL),
            required_scopes=["midi:control"],
            validate_token_resource=True,
        ),
    )

    @mcp.tool()
    def list_devices() -> dict:
        """Live CoreMIDI input and output port enumeration right now."""
        return {"inputs": router.input_ports(), "outputs": router.output_ports()}

    @mcp.tool()
    def get_status() -> dict:
        """Currently active routes with live resolution (active/unresolved per route)."""
        return {"routes": router.status()}

    @mcp.tool()
    def apply_config(
        name: str | None = None,
        routes: list[Route] | None = None,
    ) -> dict:
        """Apply a named config or ad-hoc routes; replaces the active route set atomically."""
        if (name is None) == (routes is None):
            raise ConfigError("pass exactly one of: config name or routes")
        new_routes = _named_routes(name) if name is not None else routes or []
        warnings = router.apply_routes(new_routes)
        return {"applied": name or "ad-hoc", "warnings": warnings}

    @mcp.tool()
    def add_route(
        from_device: FromDevice,
        to: list[str],
        types: list[str] | None = None,
        channels: list[int] | None = None,
        channel_map: dict[int, int] | None = None,
    ) -> dict:
        """Add one route to the active set without disturbing existing routes."""
        route = Route(
            **{
                "from": from_device,
                "to": to,
                "types": types or ["clock", "transport", "channel", "sysex"],
                "channels": channels,
                "channel_map": channel_map,
            }
        )
        warnings = router.add_route(route)
        return {"added": f"{from_device} -> {to}", "warnings": warnings}

    @mcp.tool()
    def save_config(name: str) -> dict:
        """Persist the active route set as a named config in YAML."""
        config = load_config()
        config.configs[name] = [ar.route for ar in router.active_routes()]
        persist_config(config)
        return {"saved": name}

    @mcp.tool()
    def delete_config(name: str) -> dict:
        """Drop a named config from YAML."""
        config = load_config()
        if name not in config.configs:
            raise ConfigError(f"no saved config named {name!r}")
        del config.configs[name]
        persist_config(config)
        return {"deleted": name}

    @mcp.tool()
    def list_configs() -> dict:
        """Saved named configurations."""
        config = load_config()
        return {"configs": sorted(config.configs), "default": config.defaults.get("config")}

    @mcp.tool()
    def restore_default() -> dict:
        """Apply the default config (Digitakt 2 clock/control fan-out)."""
        name = load_config().defaults.get("config", "")
        warnings = router.apply_routes(_named_routes(name))
        return {"applied": name, "warnings": warnings}

    @mcp.tool()
    def rescan() -> dict:
        """Re-resolve every active route against a fresh CoreMIDI enumeration.

        Call after hot-plugging hardware. Heals routes left inactive by a
        device that was unplugged at apply time. Handles for vanished ports
        are never closed (documented limitation).
        """
        warnings = router.rescan()
        return {"rescanned": True, "warnings": warnings, "routes": router.status()}

    @mcp.tool()
    def send(device: str, msg: list[int]) -> dict:
        """Send one MIDI message directly to a named device, bypassing routes.

        Deliberately bypasses routes, type/channel filters, and no-echo.
        Thread-safe: the actual send happens on the router's sender thread.
        """
        msg = validate_msg_bytes(msg)
        config = load_config()
        if device not in config.devices:
            raise ConfigError(f"unknown device: {device!r}")
        port = resolve_port(router.output_ports(), config.devices[device])
        if port is None:
            return {
                "sent": False,
                "device": device,
                "warning": f"device {device!r} not connected; message not sent",
            }
        router.send_direct(port, msg)
        return {"sent": True, "device": device, "port": port, "msg": msg}

    @mcp.tool()
    def get_health() -> dict:
        """Device roster (expected vs connected), unresolved routes, message
        counts per (source, destination) pair, and recent dispatch errors."""
        return router.health()

    @mcp.tool()
    def get_setup() -> dict:
        """The full setup record: devices with annotations, named configs, defaults."""
        config = load_config()
        return {
            "defaults": config.defaults,
            "devices": {
                name: device.model_dump(mode="json", exclude_none=True)
                for name, device in config.devices.items()
            },
            "configs": sorted(config.configs),
        }

    @mcp.tool()
    def update_device(
        name: str,
        role: str | None = None,
        channels: dict[str, int] | None = None,
        notes: str | None = None,
    ) -> dict:
        """Update a device's setup-record annotations (role, channels, notes).

        Annotations only — port_name is not editable here; port-name changes
        take effect at restart.
        """
        config = load_config()
        if name not in config.devices:
            raise ConfigError(f"unknown device: {name!r}")
        device = config.devices[name]
        if role is not None:
            device.role = role
        if channels is not None:
            device.channels = channels
        if notes is not None:
            device.notes = notes
        persist_config(config)
        return {"updated": name, "device": device.model_dump(mode="json", exclude_none=True)}

    @mcp.resource("resource://setup")
    def setup_resource() -> str:
        """The setup record as JSON — same document as the get_setup tool."""
        import json

        config = load_config()
        return json.dumps(
            {
                "defaults": config.defaults,
                "devices": {
                    name: device.model_dump(mode="json", exclude_none=True)
                    for name, device in config.devices.items()
                },
                "configs": sorted(config.configs),
            },
            indent=2,
        )

    return mcp


def _named_routes(name: str) -> list[Route]:
    config = load_config()
    if name not in config.configs:
        raise ConfigError(f"no saved config named {name!r}")
    return config.configs[name]


def create_app(backend: MidiBackend | None = None, config_path=None):
    """ASGI app factory; `backend`/`config_path` are injectable for tests."""
    config = load_config(config_path) if config_path else load_config()
    router = build_router(config, backend or _default_backend())
    warnings = router.start()
    for warning in warnings:
        print(f"warning: {warning}")
    return build_mcp_server(router).streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )


def _default_backend():
    from midi_router.rtmidi_backend import RtMidiBackend

    return RtMidiBackend()


def main() -> None:
    """Entrypoint: serve on 127.0.0.1:8000/mcp behind the Cloudflare Tunnel."""
    config = load_config()
    router = build_router(config, _default_backend())
    for warning in router.start():
        print(f"warning: {warning}")
    mcp = build_mcp_server(router)
    mcp.run(
        transport="streamable-http",
        host="127.0.0.1",
        port=8000,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "midi.neel.sh"]
        ),
    )


if __name__ == "__main__":
    main()
