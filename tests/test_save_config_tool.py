"""Regression: the save_config/delete_config MCP tools must persist via config.save_config.

The tools share names with the config-module functions they call; a shadowed
import made save_config recurse into itself (error on every call). These tests
exercise the tool layer over live HTTP with a tmp-path config, so a name
shadowing regression fails loudly here.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import pytest
from tests.conftest import FakeBackend

from midi_router.config import default_config
from midi_router.router import build_router
from midi_router.server import build_mcp_server

TOKEN = "save-tool-test-token"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[0] if False else sock.getsockname()[1]


def rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


@pytest.fixture()
def server_with_tmp_config(tmp_path, monkeypatch):
    """Live server bound to a tmp-path YAML config, real tool registration."""
    monkeypatch.setenv("MCP_MIDI_TOKEN", TOKEN)
    import uvicorn

    from midi_router import server as srv

    backend = FakeBackend(
        input_ports=["IAC Driver Bus 1", "Digitakt 2", "Syntakt", "MiniFreak", "ZOIA Euroburo"],
        output_ports=["IAC Driver Bus 1", "Digitakt 2", "Syntakt", "MiniFreak", "ZOIA Euroburo"],
    )
    config_path = tmp_path / "config.yaml"
    config = default_config()
    config_path.write_text(
        __import__("yaml").safe_dump(
            config.model_dump(mode="json", by_alias=True, exclude_none=True), sort_keys=False
        )
    )

    # Redirect the tools' config I/O (module-level imports in server.py) to tmp_path
    # so the test never touches the real ~/.midi-router on this machine.
    monkeypatch.setattr(srv, "load_config", lambda: load_cfg(config_path))
    monkeypatch.setattr(srv, "persist_config", lambda cfg: persist_to(cfg, config_path))

    router = build_router(load_cfg(config_path), backend)
    router.start()
    mcp = build_mcp_server(router)
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True
    )
    port = free_port()
    uvi = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=uvi.run, daemon=True)
    t.start()
    for _ in range(50):
        if uvi.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/mcp", config_path
    uvi.should_exit = True
    t.join(timeout=5)
    router.stop()


def load_cfg(path):
    from midi_router.config import load_config

    return load_config(path)


def persist_to(config, path):
    from midi_router.config import save_config

    save_config(config, path)


def call_tool(url, name, arguments=None):
    r = httpx.post(
        url,
        json=rpc("tools/call", {"name": name, "arguments": arguments or {}}),
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10,
    )
    body = r.json()
    result = body["result"]
    assert not result.get("isError"), f"{name} errored: {result['content'][0]['text']}"
    return result["content"][0]["text"]


def test_save_config_tool_persists_to_yaml(server_with_tmp_config):
    url, config_path = server_with_tmp_config
    call_tool(url, "add_route", {"from": "zoia", "to": ["syntakt"], "types": ["channel"]})
    call_tool(url, "save_config", {"name": "regression-check"})

    text = config_path.read_text()
    assert "regression-check" in text

    listed = json.loads(call_tool(url, "list_configs"))
    assert "regression-check" in listed["configs"]


def test_delete_config_tool_persists_to_yaml(server_with_tmp_config):
    url, config_path = server_with_tmp_config
    call_tool(url, "add_route", {"from": "zoia", "to": ["syntakt"], "types": ["channel"]})
    call_tool(url, "save_config", {"name": "to-delete"})
    call_tool(url, "delete_config", {"name": "to-delete"})

    assert "to-delete" not in config_path.read_text()
    listed = json.loads(call_tool(url, "list_configs"))
    assert "to-delete" not in listed["configs"]


def test_save_config_tool_applies_by_name_after_reload(server_with_tmp_config):
    """The saved config round-trips through YAML and applies by name."""
    url, config_path = server_with_tmp_config
    call_tool(url, "add_route", {"from": "zoia", "to": ["syntakt"], "types": ["channel"]})
    call_tool(url, "save_config", {"name": "roundtrip"})
    call_tool(url, "restore_default")

    result = json.loads(call_tool(url, "apply_config", {"name": "roundtrip"}))
    assert result["applied"] == "roundtrip"

    status = call_tool(url, "get_status")
    assert "zoia" in status


def test_update_device_persists_annotations(server_with_tmp_config):
    """update_device writes annotations through persist_config; a fresh
    load_config (new server request) returns them."""
    from midi_router.config import load_config as fresh_load

    url, config_path = server_with_tmp_config
    call_tool(
        url,
        "update_device",
        {"name": "digitakt", "role": "clock source", "channels": {"ch1": 10}, "notes": "master"},
    )

    text = config_path.read_text()
    assert "clock source" in text
    assert "master" in text

    device = fresh_load(config_path).devices["digitakt"]
    assert device.role == "clock source"
    assert device.channels == {"ch1": 10}
    assert device.notes == "master"

    # port_name must not be editable through this tool
    assert device.port_name == "Digitakt 2"


def test_update_device_unknown_name_errors(server_with_tmp_config):
    url, _ = server_with_tmp_config
    r = httpx.post(
        url,
        json=rpc("tools/call", {"name": "update_device", "arguments": {"name": "nope"}}),
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10,
    )
    result = r.json()["result"]
    assert result["isError"]
    # The SDK wraps tool exceptions as "Error executing tool <name>"; the
    # ConfigError itself is logged, not surfaced in the response text.
    assert "update_device" in result["content"][0]["text"]
