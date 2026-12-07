"""Reorder fixed-size PCM datagrams for predictable media playout."""
from dataclasses import dataclass
from struct import Struct


_SEQUENCE = Struct('!H')


@dataclass(frozen=True)
class Frame:
    sequence: int
    pcm: bytes
    concealed: bool


class Playout:
    """A single stream uses explicit caller-driven playout ticks."""

    def __init__(self, first_sequence, *, window, frame_bytes):
        if type(first_sequence) is not int or not 0 <= first_sequence < 65536:
            raise ValueError('first_sequence must be an unsigned 16-bit integer')
        if type(window) is not int or not 1 <= window <= 32767:
            raise ValueError('window must contain between 1 and 32767 sequence positions')
        if type(frame_bytes) is not int or not 2 <= frame_bytes <= 65504 or frame_bytes % 2:
            raise ValueError('frame_bytes must fit an even number of PCM bytes in one datagram')
        self._next = first_sequence
        self._window = window
        self._silence = bytes(frame_bytes)
        self._pending = {}

    def push(self, datagram):
        if not isinstance(datagram, bytes) or len(datagram) != _SEQUENCE.size + len(self._silence):
            raise ValueError('datagram must contain a sequence and exactly one PCM frame')
        sequence, = _SEQUENCE.unpack_from(datagram)
        distance = (sequence - self._next) % 65536
        if distance == 32768:
            return 'ambiguous'
        if distance > 32768:
            return 'late'
        if distance >= self._window:
            return 'outside-window'
        pcm = datagram[_SEQUENCE.size:]
        previous = self._pending.get(sequence)
        if previous is not None:
            if previous != pcm:
                raise ValueError('conflicting payload for buffered sequence')
            return 'duplicate'
        self._pending[sequence] = pcm
        return 'buffered'

    def tick(self):
        """Play the next sequence position, substituting silence if absent."""
        sequence = self._next
        pcm = self._pending.pop(sequence, None)
        self._next = (sequence + 1) % 65536
        if pcm is None:
            return Frame(sequence, self._silence, True)
        return Frame(sequence, pcm, False)
