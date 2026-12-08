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

## `Relay`: UDP receiver with a replaceable device worker

`Relay(first_sequence, *, window, frame_bytes, device)` adds the process
boundary needed when the audio device can decide on a play request and then the
worker exits before reading the reply (for example because it is SIGKILLed).

- `device` is the device's IPv4 TCP address as `(host, port)` (also accepts
  `"host:port"`). The protocol is one JSON value per line: `["claim"]` returns
  `[term, head]` (a fresh increasing term and the device's next acceptable
  absolute slot, starting at 0); `["play", term, slot, pcm_hex, concealed]`
  advances the device only when the term is current and `slot == head`,
  answering `"played"`, `"retry"`, `"stale"` or `"wrong-slot"`.
- `Relay.address` is the bound `127.0.0.1` UDP `(host, port)` address. The
  socket belongs to the receiver process and is never rebound when the worker
  is replaced, so the sender keeps using the same address. `Relay.worker_pid`
  is the current worker PID and is valid right after construction and after
  replacement.
- The caller serially drives `receive(timeout=...)` (one datagram, returning
  the same verdict strings as `Playout.push`, or `None` on timeout) and
  `tick()` (one clock advance). The window is 1..256 positions and its start is
  the next slot after the device's actually accepted prefix; receiving a packet
  or handing a slot to the worker never moves it. Absolute slot `slot` maps to
  sequence `(first_sequence + slot) % 65536`.
- `tick()` attempts only the device's next slot, sending buffered original PCM
  or an equal-length zero frame marked `concealed`. It returns `"played"` on
  confirmation, `"retry"` when the live worker reports that this attempt did
  not commit, and `"worker-lost"` when the worker exits before the delivery
  completes. On loss, `Relay` reaps the worker and immediately starts a
  replacement whose `claim` reads the authoritative `head` and fences the old
  term; the lost position is never played again if the device had accepted it,
  and an unaccepted slot is resubmitted by the successor. Only one possibly
  effective play request is outstanding at a time; `close()` kills and reaps
  the worker and closes the UDP socket, while the device stays caller-managed.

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
