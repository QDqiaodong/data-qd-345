# Fixed-frame media playout buffer

`Playout` reorders a single stream of fixed-size media datagrams. A datagram
contains an unsigned 16-bit big-endian sequence followed by the configured
number of bytes of signed 16-bit PCM. The caller supplies the initial sequence
and drives one `tick()` per frame interval. Each tick returns the original
PCM for the next position or an all-zero frame marked as concealed. A late
packet cannot revise an already delivered result.

The receive window starts at the next playout position and has at most 32767
positions. At exactly half the sequence space, the direction is ambiguous and
the packet is dropped. Duplicate frames retain the first payload and conflicting
payloads for the same buffered sequence raise `ValueError`. Use a single driver
and start a new buffer after a sender restart or a discontinuity larger than the
unambiguous sequence range.

## Run locally

Python 3.9 or newer, standard library only. The demo uses synthetic binary
frames. No audio device or network service is required.

```sh
python3 -m venv .venv
.venv/bin/python -m pip check
.venv/bin/python -B -m unittest -v
.venv/bin/python -B demo.py
```

The demo delivers sequence 65535, conceals missing sequence 0 with silence,
and delivers sequence 1 already held in the buffer. A late sequence 0 is dropped.
