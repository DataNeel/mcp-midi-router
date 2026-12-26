"""Real python-rtmidi backend: CoreMIDI on the Mac, ALSA elsewhere."""

from __future__ import annotations

import rtmidi

from midi_router.router import MidiBackend


class RtMidiBackend(MidiBackend):
    """One MidiIn (+callback) per source port; the router's sender thread sends."""

    def __init__(self) -> None:
        self._inputs: dict[str, rtmidi.MidiIn] = {}
        self._outputs: dict[str, rtmidi.MidiOut] = {}

    def get_input_ports(self) -> list[str]:
        return list(rtmidi.MidiIn().get_ports())

    def get_output_ports(self) -> list[str]:
        return list(rtmidi.MidiOut().get_ports())

    def open_input(self, port_name: str, callback) -> None:
        midi_in = rtmidi.MidiIn()
        # rtmidi discards timing (clock/start/stop/continue), sensing and sysex
        # by default; a router must forward every one of those.
        midi_in.ignore_types(sysex=False, timing=False, active_sense=False)
        index = midi_in.get_ports().index(port_name)
        midi_in.open_port(index)
        # python-rtmidi 1.5.8 invokes the callback as callback(event, data) where
        # event is a (message, time_delta) pair. Bind the port name keyword-only
        # AFTER *_, so rtmidi's positional `data` argument can never clobber it
        # (the previous binding replaced the port name with None and every
        # message matched no route).
        midi_in.set_callback(lambda event, *_, _port=port_name: callback(_port, event[0]))
        self._inputs[port_name] = midi_in

    def open_output(self, port_name: str) -> None:
        midi_out = rtmidi.MidiOut()
        index = midi_out.get_ports().index(port_name)
        midi_out.open_port(index)
        self._outputs[port_name] = midi_out

    def send(self, port_name: str, msg: list[int]) -> None:
        midi_out = self._outputs.get(port_name)
        if midi_out is None:
            self.open_output(port_name)
            midi_out = self._outputs[port_name]
        midi_out.send_message(msg)

    def close(self) -> None:
        for midi_in in self._inputs.values():
            midi_in.close_port()
        for midi_out in self._outputs.values():
            midi_out.close_port()
        self._inputs.clear()
        self._outputs.clear()
