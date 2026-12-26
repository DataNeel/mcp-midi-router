"""Integration: live HTTP server — 401 without bearer token, tool call with it."""

from __future__ import annotations

import os
import socket
import threading
import time

import httpx
import pytest
from tests.conftest import FakeBackend

from midi_router.config import default_config
from midi_router.router import build_router
from midi_router.server import build_mcp_server

TOKEN = "test-token-0123456789"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def live_server():
    """Real MCPServer over real HTTP on 127.0.0.1, with the fake MIDI backend."""
    import uvicorn

    os.environ["MCP_MIDI_TOKEN"] = TOKEN
    port = free_port()
    backend = FakeBackend(
        input_ports=["IAC Driver Bus 1", "Digitakt 2", "Syntakt", "MiniFreak", "ZOIA Euroburo"],
        output_ports=["IAC Driver Bus 1", "Digitakt 2", "Syntakt", "MiniFreak", "ZOIA Euroburo"],
    )
    router = build_router(default_config(), backend)
    router.start()
    mcp = build_mcp_server(router)
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True
    )

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}/mcp", backend
    server.should_exit = True
    thread.join(timeout=5)
    router.stop()


def rpc(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def test_401_without_bearer_token(live_server):
    url, _ = live_server
    response = httpx.post(url, json=rpc("tools/list"))
    assert response.status_code == 401
    assert "WWW-Authenticate" in response.headers
    assert response.headers["WWW-Authenticate"].startswith("Bearer")


def test_401_with_invalid_token(live_server):
    url, _ = live_server
    response = httpx.post(
        url, json=rpc("tools/list"), headers={"Authorization": "Bearer wrong-token"}
    )
    assert response.status_code == 401


def test_tool_call_with_bearer_token(live_server):
    url, _ = live_server
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = httpx.post(url, json=rpc("tools/list"), headers=headers)
    assert response.status_code == 200
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert names == {
        "list_devices",
        "get_status",
        "apply_config",
        "add_route",
        "save_config",
        "delete_config",
        "list_configs",
        "restore_default",
        "rescan",
        "send",
        "get_health",
        "get_setup",
        "update_device",
    }


def test_list_devices_over_http(live_server):
    url, _ = live_server
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = httpx.post(
        url, json=rpc("tools/call", {"name": "list_devices", "arguments": {}}), headers=headers
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert "Digitakt 2" in result["content"][0]["text"]


def test_add_route_over_http(live_server):
    url, backend = live_server
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = httpx.post(
        url,
        json=rpc(
            "tools/call",
            {
                "name": "add_route",
                "arguments": {"from": "zoia", "to": ["syntakt"], "types": ["channel"]},
            },
        ),
        headers=headers,
    )
    assert response.status_code == 200
    assert "zoia -> ['syntakt']" in response.json()["result"]["content"][0]["text"]


def test_get_setup_over_http(live_server):
    url, _ = live_server
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = httpx.post(
        url, json=rpc("tools/call", {"name": "get_setup", "arguments": {}}), headers=headers
    )
    assert response.status_code == 200
    text = response.json()["result"]["content"][0]["text"]
    assert "digitakt" in text
    assert "digitakt-clock" in text


def test_setup_resource_over_http(live_server):
    """resource://setup lists and reads over the same authenticated transport."""
    url, _ = live_server
    headers = {"Authorization": f"Bearer {TOKEN}"}
    listed = httpx.post(url, json=rpc("resources/list"), headers=headers)
    assert listed.status_code == 200
    uris = [r["uri"] for r in listed.json()["result"]["resources"]]
    assert "resource://setup" in uris

    read = httpx.post(url, json=rpc("resources/read", {"uri": "resource://setup"}), headers=headers)
    assert read.status_code == 200
    text = read.json()["result"]["contents"][0]["text"]
    assert "digitakt" in text
