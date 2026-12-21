"""Shared fixtures: fake backend, loopback harness, config paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from midi_router.config import default_config
from midi_router.router import MidiBackend, MidiRouter, build_router


class FakeBackend(MidiBackend):
    """In-memory rtmidi stand-in: records sends, feeds messages to the router."""

    def __init__(
        self, input_ports: list[str] | None = None, output_ports: list[str] | None = None
    ) -> None:
        self.input_ports = list(input_ports or [])
        self.output_ports = list(output_ports or [])
        self.sent: list[tuple[str, list[int]]] = []
        self._callbacks: dict[str, object] = {}

    def get_input_ports(self) -> list[str]:
        return list(self.input_ports)

    def get_output_ports(self) -> list[str]:
        return list(self.output_ports)

    def open_input(self, port_name: str, callback) -> None:
        self._callbacks[port_name] = callback

    def open_output(self, port_name: str) -> None:
        pass

    def send(self, port_name: str, msg: list[int]) -> None:
        self.sent.append((port_name, list(msg)))

    def close(self) -> None:
        pass

    # -- test harness ------------------------------------------------------

    def feed(self, port_name: str, msg: list[int]) -> None:
        """Simulate a message arriving on an input port."""
        callback = self._callbacks.get(port_name)
        if callback is None:
            raise AssertionError(f"no input opened for {port_name!r}")
        callback(port_name, msg)

    def sent_to(self, port_name: str) -> list[list[int]]:
        return [msg for dest, msg in self.sent if dest == port_name]


@pytest.fixture
def backend() -> FakeBackend:
    """Loopback harness: every device has both an input and an output port,
    named as CoreMIDI would name them."""
    return FakeBackend(
        input_ports=[
            "IAC Driver Bus 1",
            "Digitakt 2",
            "Syntakt",
            "MiniFreak",
            "ZOIA Euroburo",
        ],
        output_ports=[
            "IAC Driver Bus 1",
            "Digitakt 2",
            "Syntakt",
            "MiniFreak",
            "ZOIA Euroburo",
        ],
    )


@pytest.fixture
def router(backend: FakeBackend) -> MidiRouter:
    router = build_router(default_config(), backend)
    router.start()
    return router


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.yaml"
