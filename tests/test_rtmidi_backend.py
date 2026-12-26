"""The real backend must not discard timing, transport, sensing or sysex bytes.

python-rtmidi's MidiIn ignores clock/start/stop/continue, active sensing and
sysex by default. A MIDI router forwards all of them, so open_input must turn
the filters off; if it ever regresses, the default clock route silently dies.
"""

from unittest.mock import MagicMock, patch

from midi_router.rtmidi_backend import RtMidiBackend


def test_open_input_disables_all_message_filters() -> None:
    midi_in = MagicMock()
    midi_in.get_ports.return_value = ["Fake Device"]
    with patch("midi_router.rtmidi_backend.rtmidi.MidiIn", return_value=midi_in):
        RtMidiBackend().open_input("Fake Device", lambda port, msg: None)
    midi_in.ignore_types.assert_called_once_with(sysex=False, timing=False, active_sense=False)


def test_open_input_callback_survives_rtmidi_call_convention() -> None:
    """python-rtmidi 1.5.8 invokes callbacks as handler(event, data), where event
    is a (message, time_delta) pair. The registered lambda must bind the source
    port name keyword-only, or rtmidi's positional `data` argument (None)
    replaces it and every message matches no route. Invokes the captured
    callback exactly the way python-rtmidi does.
    """
    midi_in = MagicMock()
    midi_in.get_ports.return_value = ["Fake Device"]
    received: list[tuple[str, list[int]]] = []
    with patch("midi_router.rtmidi_backend.rtmidi.MidiIn", return_value=midi_in):
        RtMidiBackend().open_input("Fake Device", lambda port, msg: received.append((port, msg)))
        handler = midi_in.set_callback.call_args[0][0]

    # The actual python-rtmidi invocation: event=(message, delta), data=None.
    handler(([0xFA], 0.0), None)
    assert received == [("Fake Device", [0xFA])]
