import unittest
from struct import pack

from playout import Frame, Playout


class PlayoutTests(unittest.TestCase):
    def test_reordering_wraparound_and_late_loss(self):
        playout = Playout(65535, window=4, frame_bytes=2)
        self.assertEqual(playout.push(pack('!Hh', 1, -3)), 'buffered')
        self.assertEqual(playout.push(pack('!Hh', 65535, 7)), 'buffered')
        self.assertEqual(playout.tick(), Frame(65535, b'\0\x07', False))
        self.assertEqual(playout.tick(), Frame(0, b'\0\0', True))
        self.assertEqual(playout.push(pack('!Hh', 0, 9)), 'late')
        self.assertEqual(playout.tick(), Frame(1, b'\xff\xfd', False))

    def test_window_bound_and_conflict_do_not_change_buffered_audio(self):
        playout = Playout(40, window=2, frame_bytes=2)
        self.assertEqual(playout.push(pack('!Hh', 42, 2)), 'outside-window')
        self.assertEqual(playout.push(pack('!Hh', 40 + 32768, 2)), 'ambiguous')
        original = pack('!Hh', 41, 3)
        self.assertEqual(playout.push(original), 'buffered')
        self.assertEqual(playout.push(original), 'duplicate')
        with self.assertRaisesRegex(ValueError, 'conflicting payload'):
            playout.push(pack('!Hh', 41, 4))
        with self.assertRaises(ValueError):
            playout.push(b'invalid length')
        self.assertEqual(playout.tick(), Frame(40, b'\0\0', True))
        self.assertEqual(playout.tick(), Frame(41, b'\0\x03', False))
        self.assertEqual(playout.push(pack('!Hh', 42, 2)), 'buffered')
        self.assertEqual(playout.tick(), Frame(42, b'\0\x02', False))
