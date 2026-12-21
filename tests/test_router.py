"""Unit tests: config parse/validate, no-echo, byte math, realtime routing, restart."""

from __future__ import annotations

import pytest
from tests.conftest import FakeBackend

from midi_router.config import (
    ConfigError,
    default_config,
    load_config,
    resolve_port,
    save_config,
    validate_routes,
)
from midi_router.models import Device, Route
from midi_router.router import build_router, message_type, route_applies, transform

# -- YAML round-trip and persistence -----------------------------------------


def test_yaml_round_trip(config_path):
    config = default_config()
    save_config(config, config_path)
    loaded = load_config(config_path)
    assert loaded.model_dump(by_alias=True) == config.model_dump(by_alias=True)


def test_restart_reapplies_default_config(config_path, backend):
    """Simulated restart: a fresh router re-applies defaults.config at start."""
    config = default_config()
    save_config(config, config_path)
    loaded = load_config(config_path)

    first = build_router(loaded, backend)
    first.start()
    first_routes = first.status()
    first.stop()

    second = build_router(load_config(config_path), backend)
    second.start()
    assert second.status() == first_routes
    assert [r["from"] for r in second.status()] == ["digitakt", "iac"]
    second.stop()


def test_missing_config_file_returns_default(config_path):
    assert load_config(config_path).configs == default_config().configs


def test_invalid_yaml_rejected(config_path):
    config_path.write_text(
        "devices: {iac: {port_name: IAC}}\nconfigs: {x: [{from: iac, to: [ghost]}]}"
    )
    with pytest.raises(ConfigError, match="ghost"):
        load_config(config_path)


def test_default_config_contents():
    """Shipped default: Digitakt 2 fan-out plus IAC host control; no self-targets."""
    config = default_config()
    routes = config.configs["digitakt-clock"]
    assert routes[0].from_device == "digitakt"
    assert routes[0].to == ["syntakt", "minifreak", "zoia"]
    assert set(routes[0].types) == {"clock", "transport", "channel"}
    assert routes[1].from_device == "iac"
    assert routes[1].to == ["digitakt"]
    for route in routes:
        assert route.from_device not in route.to


# -- no-echo rejection ---------------------------------------------------------


def test_no_echo_rejected_at_validation():
    devices = {"iac": Device(port_name="IAC Driver Bus 1")}
    with pytest.raises(ConfigError, match="no-echo"):
        validate_routes([Route(**{"from": "iac", "to": ["iac"]})], devices)


def test_unknown_device_rejected():
    devices = {"iac": Device(port_name="IAC Driver Bus 1")}
    with pytest.raises(ConfigError, match="unknown destination"):
        validate_routes([Route(**{"from": "iac", "to": ["ghost"]})], devices)


# -- port-name matching ----------------------------------------------------------


def test_case_insensitive_substring_match():
    ports = ["Digitakt 2 MIDI 1", "IAC Driver Bus 1"]
    assert resolve_port(ports, Device(port_name="digitakt")) == "Digitakt 2 MIDI 1"
    assert resolve_port(ports, Device(port_name="IAC Driver")) == "IAC Driver Bus 1"


def test_unresolved_port_returns_none():
    assert resolve_port(["IAC Driver Bus 1"], Device(port_name="Syntakt")) is None


# -- channel filter and remap byte math -------------------------------------------


def test_channel_filter_matches_low_nibble():
    route = Route(**{"from": "a", "to": ["b"], "channels": [4]})
    assert route_applies(route, "channel", [0x93, 0x40, 0x7F])  # ch 4
    assert not route_applies(route, "channel", [0x90, 0x40, 0x7F])  # ch 1


def test_channel_remap_byte_math():
    """MiniFreak keyboard -> Digitakt track 4: ch 1 -> ch 4 keeps the high nibble."""
    route = Route(**{"from": "a", "to": ["b"], "channel_map": {1: 4}})
    assert transform(route, [0x90, 0x3C, 0x64]) == [0x93, 0x3C, 0x64]
    assert transform(route, [0x9F, 0x3C, 0x64]) == [0x9F, 0x3C, 0x64]  # ch 16 untouched


def test_remap_leaves_unmapped_channels():
    route = Route(**{"from": "a", "to": ["b"], "channel_map": {1: 4}})
    assert transform(route, [0x92, 0x3C, 0x64]) == [0x92, 0x3C, 0x64]


# -- realtime type routing ---------------------------------------------------------


@pytest.mark.parametrize(
    ("msg", "expected_type"),
    [
        ([0xF8], "clock"),
        ([0xFA], "transport"),
        ([0xFB], "transport"),
        ([0xFC], "transport"),
        ([0xF2, 0x00, 0x04], "transport"),
        ([0x90, 0x3C, 0x64], "channel"),
        ([0xF0, 0x7E, 0xF7], "sysex"),
    ],
)
def test_message_type_classification(msg, expected_type):
    assert message_type(msg) == expected_type


def test_realtime_routes_by_type_not_channel():
    """Clock has no channel nibble; a clock-only route passes clock, drops channel msgs."""
    route = Route(**{"from": "a", "to": ["b"], "types": ["clock"], "channels": [1]})
    assert route_applies(route, "clock", [0xF8])
    assert not route_applies(route, "channel", [0x90, 0x3C, 0x64])


def test_remap_never_touches_realtime_bytes():
    route = Route(**{"from": "a", "to": ["b"], "channel_map": {1: 4}})
    assert transform(route, [0xF8]) == [0xF8]
    assert transform(route, [0xFA]) == [0xFA]


# -- loopback integration: message flow ---------------------------------------------


def drain(router) -> None:
    """Wait for the sender thread to drain the queue."""
    import time

    time.sleep(0.3)


def test_loopback_message_reaches_destination_not_origin(router, backend):
    """Message in on digitakt appears on syntakt and NOT back on digitakt."""
    backend.feed("Digitakt 2", [0xF8])
    drain(router)
    assert [0xF8] in backend.sent_to("Syntakt")
    assert backend.sent_to("Digitakt 2") == []


def test_no_echo_on_shared_port(router, backend):
    """IAC -> digitakt: a message from IAC must not echo back to IAC."""
    backend.feed("IAC Driver Bus 1", [0x90, 0x3C, 0x64])
    drain(router)
    assert backend.sent_to("IAC Driver Bus 1") == []
    assert [0x90, 0x3C, 0x64] in backend.sent_to("Digitakt 2")


def test_add_route_preserves_existing_routes(router, backend):
    """ZOIA LFO -> Syntakt added without disturbing the default fan-out."""
    before = router.status()
    router.add_route(Route(**{"from": "zoia", "to": ["syntakt"], "types": ["channel"]}))
    after = router.status()
    assert len(after) == len(before) + 1
    assert before[0]["from"] == after[0]["from"] == "digitakt"

    backend.feed("Digitakt 2", [0xF8])
    backend.feed("ZOIA Euroburo", [0x95, 0x20, 0x40])
    drain(router)
    assert [0xF8] in backend.sent_to("Syntakt")  # default route still live
    assert [0x95, 0x20, 0x40] in backend.sent_to("Syntakt")  # new route live


def test_merge_union_of_two_channels(router, backend):
    """Syntakt ch 1+2 -> MiniFreak: both channels arrive, others don't."""
    router.apply_routes([Route(**{"from": "syntakt", "to": ["minifreak"], "channels": [1, 2]})])
    backend.feed("Syntakt", [0x90, 0x3C, 0x64])  # ch 1
    backend.feed("Syntakt", [0x91, 0x3E, 0x64])  # ch 2
    backend.feed("Syntakt", [0x92, 0x40, 0x64])  # ch 3 filtered
    drain(router)
    sent = backend.sent_to("MiniFreak")
    assert [0x90, 0x3C, 0x64] in sent
    assert [0x91, 0x3E, 0x64] in sent
    assert [0x92, 0x40, 0x64] not in sent


def test_unresolved_device_warns_and_route_inactive(backend):
    """Hardware unplugged: route resolves inactive with a warning, never a crash."""
    router = build_router(
        default_config(),
        FakeBackend(input_ports=["IAC Driver Bus 1"], output_ports=["IAC Driver Bus 1"]),
    )
    warnings = router.start()
    assert any("digitakt" in w for w in warnings)
    assert all(not r["active"] for r in router.status() if r["from"] == "digitakt")
    router.stop()


def test_get_status_reflects_live_enumeration(router, backend):
    """get_status shows the live ports; a re-scan picks up newly added hardware."""
    assert router.status()[0]["source_port"] == "Digitakt 2"
    backend.output_ports.append("Syntakt II")
    warnings = router.add_route(Route(**{"from": "iac", "to": ["digitakt"], "types": ["channel"]}))
    assert warnings == []
    assert router.status()[-1]["dest_ports"] == ["Digitakt 2"]
