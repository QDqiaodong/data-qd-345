"""Reorder fixed-size PCM datagrams for predictable media playout.

``Playout`` is the original in-process reorder buffer with caller-driven
ticks.  ``Relay`` adds the Linux process-supervision layer for a live
gateway: the receiver keeps the fixed loopback UDP address while a replaceable
worker process owns the line-JSON TCP session to the audio device.
"""

import atexit
import json
import os
import select
import signal
import socket
from dataclasses import dataclass
from struct import Struct


_SEQUENCE = Struct('!H')
_SEQUENCE_SIZE = _SEQUENCE.size
_SEQUENCE_SPACE = 65536
_HALF_SPACE = 32768
_LOOPBACK = '127.0.0.1'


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
        return classify_sequence(
            sequence, self._next, self._window, self._pending, datagram[_SEQUENCE.size:]
        )

    def tick(self):
        """Play the next sequence position, substituting silence if absent."""
        sequence = self._next
        pcm = self._pending.pop(sequence, None)
        self._next = (sequence + 1) % 65536
        if pcm is None:
            return Frame(sequence, self._silence, True)
        return Frame(sequence, pcm, False)


def classify_sequence(sequence, anchor, window, pending, pcm):
    """Apply the shared duplicate/conflict/late/half-circle window rules.

    ``anchor`` is the 16-bit sequence of the window's first absolute slot
    (the next position the device may accept).  ``pending`` maps buffered
    sequences to their original PCM payloads and is mutated on a fresh
    ``buffered`` verdict.
    """
    distance = (sequence - anchor) % _SEQUENCE_SPACE
    if distance == _HALF_SPACE:
        return 'ambiguous'
    if distance > _HALF_SPACE:
        return 'late'
    if distance >= window:
        return 'outside-window'
    previous = pending.get(sequence)
    if previous is not None:
        if previous != pcm:
            raise ValueError('conflicting payload for buffered sequence')
        return 'duplicate'
    pending[sequence] = pcm
    return 'buffered'


def _normalize_device(device):
    """Accept a ``(host, port)`` tuple, ``"host:port"`` or an address-like object."""
    if isinstance(device, str):
        host, _, port_text = device.rpartition(':')
        if not host or not port_text.isdigit():
            raise ValueError('device must be an IPv4 TCP address as (host, port)')
        host = host.strip('[]')
        try:
            socket.inet_aton(host)
        except OSError:
            raise ValueError('device host must be an IPv4 address') from None
        return host, int(port_text)
    if isinstance(device, (tuple, list)):
        if len(device) != 2:
            raise ValueError('device must be an IPv4 TCP address as (host, port)')
        host = str(device[0])
        try:
            socket.inet_aton(host)
        except OSError:
            raise ValueError('device host must be an IPv4 address') from None
        return host, int(device[1])
    address = getattr(device, 'address', None)
    if address is not None:
        return _normalize_device(address)
    raise TypeError('device must be an IPv4 TCP address as (host, port)')


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _write_json_line(fd, message):
    data = (json.dumps(message, separators=(',', ':')) + '\n').encode('utf-8')
    _write_all(fd, data)


def _read_line_fd(fd, buffer):
    """Read one newline-framed line from ``fd``.

    Returns ``(line, new_buffer, eof)``; ``line`` is ``None`` at EOF.
    """
    while b'\n' not in buffer:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return None, buffer, True
        if not chunk:
            return None, buffer, True
        buffer += chunk
    line, _, rest = buffer.partition(b'\n')
    return line, rest, False


def _socket_send_line(sock, message):
    sock.sendall((json.dumps(message, separators=(',', ':')) + '\n').encode('utf-8'))


def _socket_read_line(sock, buffer):
    while b'\n' not in buffer:
        chunk = sock.recv(65536)
        if not chunk:
            return None, buffer
        buffer += chunk
    line, _, rest = buffer.partition(b'\n')
    return line, rest


def _relay_worker(cmd_r, res_w, device_address):
    """Child process: own the device TCP session and execute play commands.

    The parent sends one JSON command per tick over ``cmd_r``; the worker
    answers with one JSON event per command over ``res_w``.  A blocked device
    read is interrupted only by process death (SIGKILL), which closes the
    result pipe and lets the parent report ``worker-lost``.
    """
    cmd_buffer = b''
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(15)
        sock.connect(device_address)
    except BaseException:
        try:
            _write_json_line(res_w, {'event': 'error', 'stage': 'connect'})
        except OSError:
            pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        os._exit(10)
    sock.settimeout(None)
    device_buffer = b''
    try:
        try:
            _socket_send_line(sock, ['claim'])
            line, device_buffer = _socket_read_line(sock, device_buffer)
            if line is None:
                _write_json_line(res_w, {'event': 'error', 'stage': 'claim', 'detail': 'eof'})
                os._exit(11)
            claim = json.loads(line.decode('utf-8'))
            term = int(claim[0])
            head = int(claim[1])
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            _write_json_line(res_w, {'event': 'error', 'stage': 'claim'})
            os._exit(12)

        _write_json_line(res_w, {'event': 'ready', 'term': term, 'head': head})

        while True:
            line, cmd_buffer, eof = _read_line_fd(cmd_r, cmd_buffer)
            if eof or line is None:
                break
            try:
                command = json.loads(line.decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                continue
            kind = command.get('cmd')
            if kind == 'shutdown':
                break
            if kind != 'play':
                continue

            response = None
            try:
                _socket_send_line(sock, [
                    'play',
                    term,
                    int(command['slot']),
                    str(command['pcm_hex']),
                    bool(command['concealed']),
                ])
                reply, device_buffer = _socket_read_line(sock, device_buffer)
                if reply is None:
                    response = 'connection-closed'
                else:
                    parsed = json.loads(reply.decode('utf-8'))
                    if isinstance(parsed, str):
                        response = parsed
                    elif isinstance(parsed, dict):
                        response = parsed.get('response') or parsed.get('status') or 'unknown'
                    else:
                        response = 'unknown'
            except OSError:
                response = 'io-error'
            except (ValueError, UnicodeDecodeError):
                response = 'bad-response'
            _write_json_line(res_w, {'event': 'result', 'response': response})
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        os._exit(0)


class Relay:
    """UDP receiver plus a replaceable device-playing worker process.

    The caller serially drives :meth:`receive` and :meth:`tick`.  The UDP
    socket is bound once in this (receiver) process at construction and keeps
    the same :attr:`address` for every worker generation; the worker is the
    only process that speaks the line-JSON protocol to ``device``.
    """

    def __init__(self, first_sequence, *, window, frame_bytes, device):
        if type(first_sequence) is not int or not 0 <= first_sequence < 65536:
            raise ValueError('first_sequence must be an unsigned 16-bit integer')
        if type(window) is not int or not 1 <= window <= 256:
            raise ValueError('window must contain between 1 and 256 sequence positions')
        if type(frame_bytes) is not int or not 2 <= frame_bytes <= 65504 or frame_bytes % 2:
            raise ValueError('frame_bytes must fit an even number of PCM bytes in one datagram')
        self._first_sequence = first_sequence
        self._window = window
        self._frame_bytes = frame_bytes
        self._silence = bytes(frame_bytes)
        self._device_address = _normalize_device(device)

        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self._udp.bind((_LOOPBACK, 0))
        except OSError:
            self._udp.close()
            raise
        self._udp_fd = self._udp.fileno()
        self.address = self._udp.getsockname()

        # Device-authoritative next absolute slot (window start).  Updated
        # from every claim/played report; only device acceptance moves it.
        self._head = 0
        self._term = None
        self._frames = {}

        self._worker_pid = None
        self._cmd_fd = -1
        self._res_fd = -1
        self._res_buffer = b''
        self._closed = False

        try:
            self._spawn_worker()
        except BaseException:
            self._close_channel_fds()
            try:
                self._udp.close()
            except OSError:
                pass
            raise
        atexit.register(self.close)

    # -- worker process management -----------------------------------------

    @property
    def worker_pid(self):
        """PID of the current worker process (signal it with SIGKILL in tests)."""
        return self._worker_pid

    def _spawn_worker(self):
        """Fork a fresh worker and wait for its authoritative claim report."""
        cmd_read, cmd_write = os.pipe()
        res_read, res_write = os.pipe()
        pid = os.fork()
        if pid == 0:
            # Child: drop the parent-side pipe ends and the receiver's UDP
            # socket (the receiver process keeps owning that address).
            os.close(cmd_write)
            os.close(res_read)
            try:
                os.close(self._udp_fd)
            except OSError:
                pass
            _relay_worker(cmd_read, res_write, self._device_address)
            os._exit(0)  # pragma: no cover - _relay_worker always exits

        os.close(cmd_read)
        os.close(res_write)
        self._cmd_fd = cmd_write
        self._res_fd = res_read
        self._res_buffer = b''
        self._worker_pid = pid

        line, self._res_buffer, eof = _read_line_fd(self._res_fd, self._res_buffer)
        if eof or line is None:
            self._reap(pid)
            self._close_channel_fds()
            self._worker_pid = None
            raise RuntimeError('Relay worker exited before reporting claim')
        try:
            ready = json.loads(line.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            ready = {}
        if ready.get('event') == 'error' or ready.get('event') is None:
            self._terminate_pid(pid)
            self._reap(pid)
            self._close_channel_fds()
            self._worker_pid = None
            raise RuntimeError('Relay worker could not claim the device: %r' % (ready,))

        # The claim's head is the authoritative accepted prefix.  This is the
        # only place the receiver learns that a lost attempt had committed.
        self._head = int(ready['head'])
        self._term = ready.get('term')
        self._prune_frames()
        return pid

    def _prune_frames(self):
        """Drop buffered frames whose slots are already behind the device head."""
        anchor = (self._first_sequence + self._head) % _SEQUENCE_SPACE
        for sequence in [
            seq for seq in self._frames
            if (seq - anchor) % _SEQUENCE_SPACE > _HALF_SPACE
        ]:
            del self._frames[sequence]

    def _close_channel_fds(self):
        if self._cmd_fd >= 0:
            try:
                os.close(self._cmd_fd)
            except OSError:
                pass
            self._cmd_fd = -1
        if self._res_fd >= 0:
            try:
                os.close(self._res_fd)
            except OSError:
                pass
            self._res_fd = -1
        self._res_buffer = b''

    @staticmethod
    def _reap(pid):
        if pid is None:
            return
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    @staticmethod
    def _terminate_pid(pid):
        if pid is None:
            return
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            pass

    def _replace_worker(self):
        """Kill the current generation (if any), reap it and spawn a new one."""
        old_pid = self._worker_pid
        if old_pid is not None:
            self._terminate_pid(old_pid)
            self._reap(old_pid)
        self._close_channel_fds()
        self._worker_pid = None
        return self._spawn_worker()

    def _handle_worker_lost(self):
        """Reap a worker that died mid-delivery and reconcile device truth."""
        lost_pid = self._worker_pid
        if lost_pid is not None:
            try:
                reaped, _status = os.waitpid(lost_pid, os.WNOHANG)
                if reaped == 0:
                    # Pipe EOF should already mean exit; wait to be certain.
                    self._reap(lost_pid)
            except ChildProcessError:
                pass
        self._close_channel_fds()
        self._worker_pid = None

        # Reconcile before returning so the window anchor (and therefore the
        # next receive() verdict) reflects the device's actual prefix.  The
        # new claim atomically issues a fresh term and fences the old
        # request; no replacement play is sent from this path.
        try:
            self._spawn_worker()
        except RuntimeError:
            # Device momentarily unavailable: leave no generation; the next
            # tick() retries the whole claim/play sequence.
            self._worker_pid = None
        return 'worker-lost'

    # -- receiver API -------------------------------------------------------

    def receive(self, timeout=None):
        """Take one UDP datagram and return the Playout-style verdict.

        ``timeout`` is seconds for the UDP receive; ``None`` blocks until a
        packet arrives.  Returns ``None`` on timeout.
        """
        if self._closed:
            raise RuntimeError('Relay is closed')
        if timeout is not None:
            readable, _, _ = select.select([self._udp], [], [], timeout)
            if not readable:
                return None
        datagram, _source = self._udp.recvfrom(65535)
        if not isinstance(datagram, bytes) or len(datagram) != _SEQUENCE_SIZE + self._frame_bytes:
            raise ValueError('datagram must contain a sequence and exactly one PCM frame')
        sequence, = _SEQUENCE.unpack_from(datagram)
        anchor = (self._first_sequence + self._head) % _SEQUENCE_SPACE
        return classify_sequence(
            sequence, anchor, self._window, self._frames, datagram[_SEQUENCE.size:]
        )

    # -- clock API ----------------------------------------------------------

    def tick(self):
        """Advance one playout position and attempt exactly its device slot."""
        if self._closed:
            raise RuntimeError('Relay is closed')
        if self._worker_pid is None or self._cmd_fd < 0 or self._res_fd < 0:
            self._spawn_worker()

        slot = self._head
        sequence = (self._first_sequence + slot) % _SEQUENCE_SPACE
        pcm = self._frames.get(sequence)
        concealed = pcm is None
        if concealed:
            pcm = self._silence

        command = {
            'cmd': 'play',
            'slot': slot,
            'pcm_hex': pcm.hex(),
            'concealed': concealed,
        }
        try:
            _write_json_line(self._cmd_fd, command)
            line, self._res_buffer, eof = _read_line_fd(self._res_fd, self._res_buffer)
        except OSError:
            line, eof = None, True

        if eof or line is None:
            return self._handle_worker_lost()

        try:
            event = json.loads(line.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            event = {}
        response = event.get('response') if isinstance(event, dict) else None

        if response == 'played':
            # The device only advances when term is valid and slot == head, so
            # acceptance consumes exactly this absolute position.
            self._head = slot + 1
            self._frames.pop(sequence, None)
            return 'played'

        if response == 'retry':
            # This attempt did not commit; keep the frame and the slot so the
            # next tick retries the same position with the same bytes.
            return 'retry'

        # stale / wrong-slot / transport failure: resynchronise with a fresh
        # claim and let the caller's next tick retry the current slot.
        self._replace_worker()
        return 'retry'

    # -- lifecycle ----------------------------------------------------------

    def close(self):
        """Stop the current worker and close the receiver UDP socket."""
        if self._closed:
            return
        self._closed = True
        pid = self._worker_pid
        if pid is not None:
            self._terminate_pid(pid)
            self._reap(pid)
        self._close_channel_fds()
        try:
            self._udp.close()
        except OSError:
            pass
        self._worker_pid = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
