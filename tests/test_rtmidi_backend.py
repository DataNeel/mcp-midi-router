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
