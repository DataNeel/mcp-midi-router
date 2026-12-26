"""MIDI routing engine: port lifecycle, callback queue, sender thread, dispatch.

Threading model (python-rtmidi 1.5.8 predates the 1.6.0 per-instance
thread-safety fixes, so callbacks never touch MidiOut directly):

- one MidiIn per source port; its callback only validates and enqueues a
  copied message tagged with the source port name;
- one dedicated sender thread owns every MidiOut instance, pulls from the
  queue in order, applies filters/remaps, and fans out to destinations.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from midi_router.config import ConfigError, resolve_port, validate_routes
from midi_router.models import Config, Route

logger = logging.getLogger(__name__)

# Realtime / system status bytes. Channel is the low nibble of a channel
# status byte; realtime bytes carry no channel nibble and route by type.
CLOCK = 0xF8
TRANSPORT_BYTES = frozenset({0xFA, 0xFB, 0xFC, 0xF2})  # start / continue / stop / song position

SENDER_POLL_SECONDS = 0.1

RECENT_ERRORS_MAX = 20


def message_type(msg: list[int]) -> str:
    """Classify a MIDI message into one of the four route types."""
    status = msg[0]
    if status == CLOCK:
        return "clock"
    if status in TRANSPORT_BYTES:
        return "transport"
    if status >= 0xF0:  # system common / sysex
        return "sysex"
    return "channel"


def channel_of(msg: list[int]) -> int:
    """1-based channel number of a channel message."""
    return (msg[0] & 0x0F) + 1


def validate_msg_bytes(msg: list[int]) -> list[int]:
    """Reject empty messages and out-of-range bytes; return the message as-is."""
    if not msg or not all(isinstance(b, int) and 0 <= b <= 255 for b in msg):
        raise ConfigError("msg must be a non-empty list of bytes (0-255)")
    return msg


def route_applies(route: Route, msg_type: str, msg: list[int]) -> bool:
    """Type filter, plus the channel filter for channel messages."""
    if msg_type not in route.types:
        return False
    if msg_type == "channel" and route.channels is not None:
        return channel_of(msg) in route.channels
    return True


def transform(route: Route, msg: list[int]) -> list[int]:
    """Apply the route's channel_map remap; realtime bytes pass through untouched."""
    if msg[0] < 0xF0 and route.channel_map:
        mapped = route.channel_map.get(channel_of(msg))
        if mapped is not None:
            return [(msg[0] & 0xF0) | (mapped - 1), *msg[1:]]
    return msg


@dataclass
class QueuedMessage:
    """One sender-queue item. kind='route' goes through _dispatch; kind='direct'
    goes straight to backend.send on the sender thread (bypassing routes,
    filters, and no-echo). One queue keeps direct sends from leapfrogging
    routed traffic already bound for the same port."""

    kind: str
    port: str
    msg: list[int]


@dataclass
class DispatchError:
    """One entry of the recent-errors ring."""

    timestamp: float
    source_port: str
    msg: list[int]
    error: str


@dataclass
class ActiveRoute:
    """A route bound to resolved live port names."""

    route: Route
    source_port: str | None = None
    dest_ports: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.source_port is not None and bool(self.dest_ports)


class MidiBackend:
    """Port operations the router needs; real rtmidi on the Mac, fakes in tests."""

    def get_input_ports(self) -> list[str]:
        raise NotImplementedError

    def get_output_ports(self) -> list[str]:
        raise NotImplementedError

    def open_input(self, port_name: str, callback) -> None:
        raise NotImplementedError

    def open_output(self, port_name: str) -> None:
        raise NotImplementedError

    def send(self, port_name: str, msg: list[int]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class MidiRouter:
    """Owns live ports and the active route set; the sender thread is the only sender."""

    def __init__(self, config: Config, backend: MidiBackend) -> None:
        self._config = config
        self._backend = backend
        self._queue: queue.Queue[QueuedMessage] = queue.Queue()
        self._stop = threading.Event()
        self._sender: threading.Thread | None = None
        self._routes: list[ActiveRoute] = []
        self._lock = threading.Lock()
        self._open_inputs: set[str] = set()
        self._open_outputs: set[str] = set()
        # Health state: written by the sender thread, read by tool threads.
        # Keyed by (source_port, dest_port) — ActiveRoute has no stable identity
        # across re-applies, so route objects cannot key anything durable.
        self._message_counts: dict[tuple[str, str], int] = {}
        self._recent_errors: deque[DispatchError] = deque(maxlen=RECENT_ERRORS_MAX)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> list[str]:
        """Apply the default config's routes and start the sender thread."""
        warnings = self.apply_routes(self._config.configs.get(self._default_config_name(), []))
        self._sender = threading.Thread(target=self._sender_loop, name="midi-sender", daemon=True)
        self._sender.start()
        return warnings

    def stop(self) -> None:
        self._stop.set()
        if self._sender:
            self._sender.join(timeout=2)
        self._backend.close()
        self._open_inputs.clear()
        self._open_outputs.clear()

    def _default_config_name(self) -> str:
        return self._config.defaults.get("config", "")

    # -- route set management ---------------------------------------------

    def apply_routes(self, routes: list[Route]) -> list[str]:
        """Atomically replace the active route set; unresolved devices warn, never crash."""
        validate_routes(routes, self._config.devices)
        input_ports = self._backend.get_input_ports()
        output_ports = self._backend.get_output_ports()
        resolved: list[ActiveRoute] = []
        warnings: list[str] = []
        for route in routes:
            ar = self._resolve(route, input_ports, output_ports)
            resolved.append(ar)
            warnings.extend(self._resolution_warnings(ar))
        self._open_ports(resolved)
        with self._lock:
            self._routes = resolved
            self._apply_first_claims(resolved)
        return warnings

    def _open_ports(self, resolved: list[ActiveRoute]) -> None:
        """Open a MidiIn per active source and a MidiOut per referenced destination."""
        for ar in resolved:
            if ar.source_port is not None and ar.source_port not in self._open_inputs:
                self._backend.open_input(ar.source_port, self.on_message)
                self._open_inputs.add(ar.source_port)
            for port in ar.dest_ports:
                if port not in self._open_outputs:
                    self._backend.open_output(port)
                    self._open_outputs.add(port)

    def add_route(self, route: Route) -> list[str]:
        """Add one route to the active set without disturbing existing routes."""
        with self._lock:
            current = [ar.route for ar in self._routes]
        return self.apply_routes([*current, route])

    def rescan(self) -> list[str]:
        """Re-resolve every active route against a fresh port enumeration.

        Heals routes left inactive by a device unplugged at apply time and
        picks up hardware hot-plugged since. Known limitation: handles for
        vanished ports are never closed — open inputs and outputs only grow
        until stop().
        """
        with self._lock:
            current = [ar.route for ar in self._routes]
        return self.apply_routes(current)

    def _resolve(
        self, route: Route, input_ports: list[str], output_ports: list[str]
    ) -> ActiveRoute:
        source = resolve_port(input_ports, self._config.devices[route.from_device])
        dest_ports: list[str] = []
        unresolved: list[str] = []
        for name in route.to:
            port = resolve_port(output_ports, self._config.devices[name])
            if port is None:
                unresolved.append(name)
            else:
                dest_ports.append(port)
        return ActiveRoute(
            route=route, source_port=source, dest_ports=dest_ports, unresolved=unresolved
        )

    @staticmethod
    def _resolution_warnings(ar: ActiveRoute) -> list[str]:
        warnings = []
        if ar.source_port is None:
            warnings.append(f"source device {ar.route.from_device!r} not connected; route inactive")
        for name in ar.unresolved:
            warnings.append(f"destination device {name!r} not connected; excluded from route")
        return warnings

    @staticmethod
    def _apply_first_claims(resolved: list[ActiveRoute]) -> None:
        """merge: first — the earliest route targeting a port wins it."""
        claimed: set[str] = set()
        for ar in resolved:
            if ar.route.merge != "first":
                continue
            ar.dest_ports = [p for p in ar.dest_ports if p not in claimed]
            claimed.update(ar.dest_ports)

    # -- status ------------------------------------------------------------

    def status(self) -> list[dict]:
        """Live port enumeration plus the active route set."""
        with self._lock:
            routes = [
                {
                    "from": ar.route.from_device,
                    "to": ar.route.to,
                    "types": ar.route.types,
                    "channels": ar.route.channels,
                    "channel_map": ar.route.channel_map,
                    "merge": ar.route.merge,
                    "source_port": ar.source_port,
                    "dest_ports": ar.dest_ports,
                    "unresolved": ar.unresolved,
                    "active": ar.active,
                }
                for ar in self._routes
            ]
        return routes

    def active_routes(self) -> list[ActiveRoute]:
        """Snapshot of the active route set, for save_config and tests."""
        with self._lock:
            return list(self._routes)

    def input_ports(self) -> list[str]:
        """Fresh enumeration of live input port names."""
        return self._backend.get_input_ports()

    def output_ports(self) -> list[str]:
        """Fresh enumeration of live output port names."""
        return self._backend.get_output_ports()

    def health(self) -> dict:
        """Device roster, unresolved-route count, message counts, recent errors.

        'Connected' means resolve_port finds the device in a fresh output
        enumeration right now — not that a handle is open.
        """
        output_ports = self._backend.get_output_ports()
        roster = []
        for name, device in self._config.devices.items():
            port = resolve_port(output_ports, device)
            roster.append(
                {
                    "device": name,
                    "kind": device.kind,
                    "expected": device.port_name,
                    "connected": port is not None,
                    "port": port,
                }
            )
        with self._lock:
            unresolved = sum(1 for ar in self._routes if ar.source_port is None or ar.unresolved)
            counts = {f"{src} -> {dst}": n for (src, dst), n in self._message_counts.items()}
            errors = [
                {
                    "timestamp": e.timestamp,
                    "source_port": e.source_port,
                    "msg": e.msg,
                    "error": e.error,
                }
                for e in self._recent_errors
            ]
        return {
            "roster": roster,
            "unresolved_routes": unresolved,
            "message_counts": counts,
            "recent_errors": errors,
        }

    # -- message flow --------------------------------------------------------

    def on_message(self, source_port: str, msg: list[int]) -> None:
        """Callback entry point: validate, copy, enqueue. Never touches MidiOut."""
        if not msg or not all(isinstance(b, int) for b in msg):
            return
        self._queue.put(QueuedMessage(kind="route", port=source_port, msg=list(msg)))

    def send_direct(self, dest_port: str, msg: list[int]) -> None:
        """Enqueue a direct send to one resolved output port.

        Called from tool threads; the actual backend.send happens on the
        sender thread, preserving the one-sender invariant (rtmidi 1.5.8
        MidiOut is not thread-safe). Deliberately bypasses routes, filters,
        and no-echo.
        """
        self._queue.put(QueuedMessage(kind="direct", port=dest_port, msg=list(msg)))

    def _sender_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=SENDER_POLL_SECONDS)
            except queue.Empty:
                continue
            try:
                if item.kind == "direct":
                    self._backend.send(item.port, item.msg)
                else:
                    self._dispatch(item.port, item.msg)
            except Exception as exc:  # noqa: BLE001 - a bad send must not kill the sender
                logger.exception("dispatch failed for %s from %s", item.msg, item.port)
                with self._lock:
                    self._recent_errors.append(
                        DispatchError(
                            timestamp=time.time(),
                            source_port=item.port,
                            msg=item.msg,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )

    def _dispatch(self, source_port: str, msg: list[int]) -> None:
        """Fan out to every matching destination except the message's own port."""
        msg_type = message_type(msg)
        with self._lock:
            routes = list(self._routes)
        for ar in routes:
            if not ar.active or ar.source_port != source_port:
                continue
            if not route_applies(ar.route, msg_type, msg):
                continue
            out_msg = transform(ar.route, msg)
            for dest in ar.dest_ports:
                # No-echo at dispatch: compare resolved port names, not objects.
                if dest == source_port:
                    continue
                self._backend.send(dest, out_msg)
                with self._lock:
                    self._message_counts[(source_port, dest)] = (
                        self._message_counts.get((source_port, dest), 0) + 1
                    )


def build_router(config: Config, backend: MidiBackend) -> MidiRouter:
    """Construct a router; raises ConfigError only on a malformed config document."""
    if config.defaults.get("config") and config.defaults["config"] not in config.configs:
        raise ConfigError(f"default config {config.defaults['config']!r} is not defined")
    return MidiRouter(config, backend)
