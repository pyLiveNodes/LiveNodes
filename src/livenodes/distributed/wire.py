"""Framing for control and data connections.

A frame is ``<type:u8><length:u32 LE><payload>``. The length is checked against a limit before the
payload is read (small before authentication, ``max_frame`` after), and a connection that ends inside a
frame is reported as a broken stream, never as a partial frame.
"""
import os
import socket
import struct
import threading
import time

from . import codec

PROTOCOL_VERSION = 1

# frame types
CHALLENGE = 1
AUTH = 2
AUTH_OK = 3
ERROR = 4
DATA = 5
END_OF_STREAM = 6
CONTROL = 7
PING = 8

FRAME_NAMES = {CHALLENGE: 'CHALLENGE', AUTH: 'AUTH', AUTH_OK: 'AUTH_OK', ERROR: 'ERROR', DATA: 'DATA',
               END_OF_STREAM: 'END_OF_STREAM', CONTROL: 'CONTROL', PING: 'PING'}

HEADER = struct.Struct('<BI')

# frames accepted before the peer authenticated (handshake frames are a few dozen bytes)
PRE_AUTH_MAX_FRAME = 4096


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class Limits:
    """Transport limits, read from the environment when created (see docs/advanced/distributed_hosts.md)."""

    def __init__(self):
        self.max_frame = _env_int('LIVENODES_NET_MAX_FRAME', 64 << 20)
        self.send_buffer = _env_int('LIVENODES_NET_SEND_BUFFER', 16 << 20)
        self.recv_entries = _env_int('LIVENODES_NET_RECV_ENTRIES', 256)
        self.recv_bytes = _env_int('LIVENODES_NET_RECV_BUFFER', 16 << 20)
        self.send_timeout = _env_float('LIVENODES_NET_SEND_TIMEOUT', 30.0)
        self.connect_timeout = _env_float('LIVENODES_NET_CONNECT_TIMEOUT', 30.0)
        self.heartbeat_interval = _env_float('LIVENODES_NET_HEARTBEAT', 1.0)
        self.heartbeat_timeout = _env_float('LIVENODES_NET_HEARTBEAT_TIMEOUT', 10.0)
        self.handshake_timeout = _env_float('LIVENODES_NET_HANDSHAKE_TIMEOUT', 5.0)

    def to_dict(self):
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, dct):
        limits = cls()
        for key, value in dct.items():
            if hasattr(limits, key):
                setattr(limits, key, value)
        return limits


class ProtocolError(ConnectionError):
    """The peer sent something that breaks the protocol (oversized or unexpected frame, bad payload)."""


class PeerClosed(ConnectionError):
    """The connection ended (cleanly between frames, or inside one: then ``truncated`` is True)."""

    def __init__(self, msg, truncated=False):
        super().__init__(msg)
        self.truncated = truncated


def frame(ftype, payload=b''):
    return HEADER.pack(ftype, len(payload)) + bytes(payload)


def configure_socket(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, 'TCP_KEEPIDLE'):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


def _before_recv(sock, deadline):
    """With a deadline: limit the next recv to the time left (a peer trickling bytes can't stretch it)."""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout('deadline passed')
        sock.settimeout(remaining)


def recv_exactly(sock, n, what='frame', deadline=None):
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        _before_recv(sock, deadline)
        k = sock.recv_into(view[got:], n - got)
        if k == 0:
            raise PeerClosed(f'connection closed inside a {what} ({got} of {n} bytes)', truncated=True)
        got += k
    return buf


def recv_frame(sock, max_len, deadline=None):
    """Blocking read of one frame -> (type, payload bytearray). Raises PeerClosed at the end of the stream
    (truncated=True if it ended inside a frame) and ProtocolError for oversized frames. ``deadline``
    (time.monotonic()) bounds the whole frame, not each recv call."""
    _before_recv(sock, deadline)
    first = sock.recv(HEADER.size)
    if not first:
        raise PeerClosed('connection closed')
    if len(first) < HEADER.size:
        first = bytes(first) + bytes(recv_exactly(sock, HEADER.size - len(first), 'frame header', deadline))
    ftype, length = HEADER.unpack(first)
    if length > max_len:
        raise ProtocolError(f'{FRAME_NAMES.get(ftype, ftype)} frame of {length} bytes exceeds the limit of {max_len}')
    if length == 0:
        return ftype, bytearray()
    return ftype, recv_exactly(sock, length, deadline=deadline)


def send_all(sock, data, timeout=None):
    """sendall that fails only when no byte could be sent for ``timeout`` seconds (sendall's timeout
    covers the whole call, which a big batch on a slow but live link may exceed)."""
    view = memoryview(data)
    if timeout is not None:
        sock.settimeout(timeout)
    while view:
        sent = sock.send(view)
        if not sent:
            raise ConnectionError('socket connection broken')
        view = view[sent:]


class FrameConn:
    """A blocking, authenticated frame connection (control plane). Sends are thread safe."""

    def __init__(self, sock, max_frame, allow_pickle=False, peer='peer'):
        self.sock = sock
        self.max_frame = max_frame
        self.allow_pickle = allow_pickle
        self.peer = peer
        self._send_lock = threading.Lock()
        self.closed = False

    def send(self, ftype, payload=b''):
        data = frame(ftype, payload)
        with self._send_lock:
            if self.closed:
                raise PeerClosed('connection closed')
            self.sock.sendall(data)

    def send_control(self, msg):
        payload = codec.encode(msg, allow_pickle=self.allow_pickle)
        if len(payload) > self.max_frame:
            raise codec.EncodeError(f'control message of {len(payload)} bytes exceeds max_frame')
        self.send(CONTROL, payload)

    def recv(self):
        """-> (type, payload); PING frames are returned too (callers use them as heartbeats)."""
        return recv_frame(self.sock, self.max_frame)

    def recv_control(self, skip_ping=True):
        while True:
            ftype, payload = self.recv()
            if ftype == PING and skip_ping:
                continue
            if ftype == ERROR:
                raise ProtocolError(f'{self.peer}: {bytes(payload).decode("utf-8", "replace")}')
            if ftype != CONTROL:
                raise ProtocolError(f'unexpected {FRAME_NAMES.get(ftype, ftype)} frame from {self.peer}')
            return decode_control(payload, self.allow_pickle)

    def close(self):
        # shut the socket down before taking the send lock: a sender blocked in sendall (a frozen peer)
        # holds the lock and is released by the shutdown
        if self.closed:
            return
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        with self._send_lock:
            try:
                self.sock.close()
            except OSError:
                pass


def decode_control(payload, allow_pickle=False):
    try:
        msg = codec.decode(payload, allow_pickle=allow_pickle)
    except codec.DecodeError as err:
        raise ProtocolError(f'bad control message: {err}') from err
    if type(msg) is not dict or type(msg.get('op')) is not str:
        raise ProtocolError('control message without op')
    return msg
