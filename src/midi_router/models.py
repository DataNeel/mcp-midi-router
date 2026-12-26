"""Data models for the MIDI router."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

RouteType = Literal["clock", "transport", "channel", "sysex"]
MergeMode = Literal["union", "first"]

ALL_ROUTE_TYPES: tuple[RouteType, ...] = ("clock", "transport", "channel", "sysex")
REALTIME_TYPES: frozenset[str] = frozenset({"clock", "transport"})


class Device(BaseModel):
    """A stable device name mapped to a CoreMIDI port-name substring.

    role/channels/notes are the setup-record annotations: optional, free-form,
    and never read by routing — exclude_none keeps older YAML documents valid.
    """

    kind: Literal["virtual", "hardware"] = "hardware"
    port_name: str
    role: str | None = None
    channels: dict[str, int] | None = None
    notes: str | None = None


class Route(BaseModel):
    """One routing rule: messages from `from_device` fan out to `to` devices."""

    from_device: str = Field(alias="from")
    to: list[str]
    types: list[RouteType] = list(ALL_ROUTE_TYPES)
    channels: list[int] | None = None
    channel_map: dict[int, int] | None = None
    merge: MergeMode = "union"

    model_config = {"populate_by_name": True}


class Config(BaseModel):
    """The full YAML document: defaults, device map, and named route sets."""

    version: int = 1
    defaults: dict[str, str] = Field(default_factory=lambda: {"config": "digitakt-clock"})
    devices: dict[str, Device] = Field(default_factory=dict)
    configs: dict[str, list[Route]] = Field(default_factory=dict)
