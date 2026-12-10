"""Shared-token handling, mutual HMAC challenge-response and optional TLS.

Handshake (server = the side that accepted the connection), with ``key`` the host token (control
connections) or the run key (data connections) and ``context`` naming what the connection is for:

    server -> CHALLENGE  version:u16 | nonce_s(32)
    client -> AUTH       nonce_c(32) | HMAC(key, "c|" context "|" nonce_s nonce_c)
    server -> AUTH_OK    HMAC(key, "s|" context "|" nonce_c nonce_s)      (or ERROR, then close)

Data connections use ``derive_run_key(token key, run id)``: the run id is sent in the clear (control
message), the run key itself never is.

The key never crosses the wire, both sides prove they know it, nonces make every exchange unique, and the
"c|"/"s|" prefixes keep one side's proof from being reflected as the other's. Nothing else is read
before the handshake completed.
"""
import base64
import hashlib
import hmac
import os
import secrets
import socket
import ssl
import struct
import threading
import time

from . import wire

NONCE = 32
MAC = 32
_VERSION = struct.Struct('<H')


class AuthError(ConnectionError):
    pass


# --- fork safety ----------------------------------------------------------------------------------
# Computers are forked while other threads run (control connections, feeders connecting early). A child
# forked while another thread is inside OpenSSL can inherit a held OpenSSL lock and deadlock the first
# time it uses OpenSSL itself (TLS contexts, handshakes, HMAC). All OpenSSL work of this package runs
# under this gate, and a fork waits until no thread is inside it. (asyncio's TLS on receiving bridges is
# not gated: it only runs in event loops, which start after their process forked its computers.)
_OPENSSL = threading.RLock()


def _reinit_gate_in_child():
    reinit = getattr(_OPENSSL, '_at_fork_reinit', None)
    if reinit is not None:
        reinit()
    else:
        _OPENSSL.release()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(before=_OPENSSL.acquire, after_in_parent=_OPENSSL.release,
                        after_in_child=_reinit_gate_in_child)


# --- token ---------------------------------------------------------------------------------------
def config_dir():
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'livenodes')


def token_path():
    return os.environ.get('LIVENODES_TOKEN_FILE') or os.path.join(config_dir(), 'token')


def load_token(create=False):
    """The shared token: LIVENODES_TOKEN, else the token file (created with a random token and mode 0600
    when ``create``). Returns (token_bytes, created) or raises AuthError when there is none."""
    env = (os.environ.get('LIVENODES_TOKEN') or '').strip()
    if env:
        return env.encode('utf-8'), False
    path = token_path()
    token = _read_token_file(path)
    if token:
        return token, False
    if not create:
        raise AuthError(f'No livenodes token: set LIVENODES_TOKEN or create {path} '
                        '(`livenodes token` prints/creates it; use the same token on every machine)')
    token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('ascii').rstrip('=')
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # created by another process just now (two hosts starting at once), or an existing empty file
        time.sleep(0.2)
        existing = _read_token_file(path)
        if existing:
            return existing, False
        raise AuthError(f'The token file {path} is empty: put a token in it or delete it')
    with os.fdopen(fd, 'w') as f:
        f.write(token + '\n')
    return token.encode('utf-8'), True


def _read_token_file(path):
    try:
        with open(path, 'r') as f:
            return f.read().strip().encode('utf-8')
    except FileNotFoundError:
        return b''


def derive_key(token):
    """Key used for the HMAC (a hash of the token, so tokens of any length/charset work)."""
    if isinstance(token, str):
        token = token.encode('utf-8')
    with _OPENSSL:
        return hashlib.sha256(b'livenodes-token|' + token).digest()


def _mac(key, side, context, first, second):
    with _OPENSSL:
        return hmac.new(key, side + context + b'|' + first + second, hashlib.sha256).digest()


def derive_run_key(key, run_id):
    """Key for the data connections of one run. Only the random run id crosses the wire (in the control
    messages), so someone who reads unencrypted control traffic still can't authenticate a data connection."""
    with _OPENSSL:
        return hmac.new(key, b'livenodes-run|' + run_id, hashlib.sha256).digest()


# --- message builders (shared by the blocking and the asyncio implementation) ---------------------
def make_challenge():
    nonce = secrets.token_bytes(NONCE)
    return nonce, _VERSION.pack(wire.PROTOCOL_VERSION) + nonce


def answer_challenge(key, context, payload):
    """client: -> (nonce_c, AUTH payload); raises AuthError on a bad challenge / version mismatch."""
    if len(payload) != _VERSION.size + NONCE:
        raise AuthError('malformed challenge')
    (version,) = _VERSION.unpack_from(payload)
    if version != wire.PROTOCOL_VERSION:
        raise AuthError(f'protocol version mismatch: peer speaks {version}, we speak {wire.PROTOCOL_VERSION} '
                        '(install the same livenodes version on every machine)')
    nonce_s = bytes(payload[_VERSION.size:])
    nonce_c = secrets.token_bytes(NONCE)
    return nonce_c, nonce_s, nonce_c + _mac(key, b'c|', context, nonce_s, nonce_c)


def check_auth(key, context, nonce_s, payload):
    """server: -> AUTH_OK payload; raises AuthError if the client's proof is wrong."""
    if len(payload) != NONCE + MAC:
        raise AuthError('malformed auth')
    nonce_c, mac = bytes(payload[:NONCE]), bytes(payload[NONCE:])
    if not hmac.compare_digest(mac, _mac(key, b'c|', context, nonce_s, nonce_c)):
        raise AuthError('authentication failed (wrong token?)')
    return _mac(key, b's|', context, nonce_c, nonce_s)


def check_auth_ok(key, context, nonce_s, nonce_c, payload):
    if not hmac.compare_digest(bytes(payload), _mac(key, b's|', context, nonce_c, nonce_s)):
        raise AuthError('server failed to prove it knows the token')


# --- blocking handshakes --------------------------------------------------------------------------
# ``timeout`` bounds the whole handshake (a peer trickling bytes can't hold a connection open longer)
def _send_within(sock, data, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise socket.timeout('handshake deadline passed')
    sock.settimeout(remaining)
    sock.sendall(data)


def server_handshake(sock, key, context, timeout, deadline=None):
    """Run the server side on a connected blocking socket (raises AuthError / ConnectionError)."""
    if deadline is None:
        deadline = time.monotonic() + timeout
    nonce_s, challenge = make_challenge()
    _send_within(sock, wire.frame(wire.CHALLENGE, challenge), deadline)
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME, deadline)
    if ftype != wire.AUTH:
        raise AuthError(f'expected AUTH, got {wire.FRAME_NAMES.get(ftype, ftype)}')
    try:
        ok = check_auth(key, context, nonce_s, payload)
    except AuthError as err:
        try:
            _send_within(sock, wire.frame(wire.ERROR, str(err).encode()), deadline)
        except OSError:
            pass
        # slow down guessing a little
        time.sleep(0.1)
        raise
    _send_within(sock, wire.frame(wire.AUTH_OK, ok), deadline)
    sock.settimeout(None)


def client_handshake(sock, key, context, timeout, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + timeout
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME, deadline)
    if ftype == wire.ERROR:
        raise AuthError(bytes(payload).decode('utf-8', 'replace'))
    if ftype != wire.CHALLENGE:
        raise AuthError(f'expected CHALLENGE, got {wire.FRAME_NAMES.get(ftype, ftype)}')
    nonce_c, nonce_s, auth = answer_challenge(key, context, payload)
    _send_within(sock, wire.frame(wire.AUTH, auth), deadline)
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME, deadline)
    if ftype == wire.ERROR:
        raise AuthError(bytes(payload).decode('utf-8', 'replace'))
    if ftype != wire.AUTH_OK:
        raise AuthError(f'expected AUTH_OK, got {wire.FRAME_NAMES.get(ftype, ftype)}')
    check_auth_ok(key, context, nonce_s, nonce_c, payload)
    sock.settimeout(None)


# --- TLS ------------------------------------------------------------------------------------------
def _tls_files():
    cert, key, ca = (os.environ.get(n) for n in ('LIVENODES_TLS_CERT', 'LIVENODES_TLS_KEY', 'LIVENODES_TLS_CA'))
    if not (cert or key or ca):
        return None
    if not (cert and key and ca):
        raise AuthError('TLS needs all of LIVENODES_TLS_CERT, LIVENODES_TLS_KEY and LIVENODES_TLS_CA')
    return cert, key, ca


def tls_enabled():
    return _tls_files() is not None


def server_tls_context():
    files = _tls_files()
    if files is None:
        return None
    cert, key, ca = files
    with _OPENSSL:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=ca)
        ctx.load_cert_chain(cert, key)
        # every participant presents a certificate of the deployment's CA (mutual TLS)
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def client_tls_context():
    files = _tls_files()
    if files is None:
        return None
    cert, key, ca = files
    with _OPENSSL:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
        ctx.load_cert_chain(cert, key)
        # hosts are addressed by IP or discovery name: trust is the CA (plus the token), not the hostname
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class TLSSocket:
    """TLS over a plain socket that one reader thread and several writer threads may use at once.

    An ssl.SSLSocket must not be: OpenSSL forbids using one connection from two threads at the same time
    (SSL_read next to SSL_write), and the control connections read in one thread while others send pings,
    logs and draw states. Here the TLS state (an SSLObject on memory BIOs) is only touched under a short
    lock, in memory; the socket I/O happens outside that lock. A second lock keeps the encrypted records
    in order on the socket. Supports what the blocking frame code uses: sendall/send, recv/recv_into,
    settimeout, shutdown, close, fileno and the address getters.
    """

    _CHUNK = 1 << 16

    def __init__(self, sock, ctx, server_side):
        self.sock = sock
        # the TLS state is only touched under the package's OpenSSL gate (see _OPENSSL: also fork safety)
        self._tls_lock = _OPENSSL
        with self._tls_lock:
            self._in = ssl.MemoryBIO()
            self._out = ssl.MemoryBIO()
            self._obj = ctx.wrap_bio(self._in, self._out, server_side=server_side)
        self._write_lock = threading.Lock()
        self._plain = bytearray()
        self._eof = False

    def do_handshake(self, deadline):
        """Single-threaded, before the connection is shared."""
        while True:
            try:
                with self._tls_lock:
                    self._obj.do_handshake()
                self._flush()
                return
            except ssl.SSLWantReadError:
                self._flush()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout('TLS handshake timed out')
                self.sock.settimeout(remaining)
                data = self.sock.recv(self._CHUNK)
                if not data:
                    raise ConnectionError('connection closed during the TLS handshake')
                with self._tls_lock:
                    self._in.write(data)

    def _flush(self):
        # caller holds _write_lock (or the connection isn't shared yet)
        with self._tls_lock:
            data = self._out.read()
        if data:
            self.sock.sendall(data)

    def sendall(self, data):
        view = memoryview(data)
        with self._write_lock:
            while view:
                with self._tls_lock:
                    n = self._obj.write(view[:self._CHUNK])
                    out = self._out.read()
                view = view[n:]
                if out:
                    self.sock.sendall(out)

    def send(self, data):
        self.sendall(data)
        return len(data)

    def recv_into(self, buf, nbytes=0):
        n = nbytes or len(buf)
        while not self._plain:
            if self._eof:
                return 0
            with self._tls_lock:
                try:
                    chunk = self._obj.read(self._CHUNK)
                    if not chunk:
                        self._eof = True
                except ssl.SSLWantReadError:
                    chunk = None
                except ssl.SSLZeroReturnError:
                    chunk, self._eof = None, True
                pending_out = self._out.pending
            if chunk:
                self._plain += chunk
                break
            if pending_out:
                # reading produced TLS records to send (e.g. a key update answer)
                with self._write_lock:
                    self._flush()
            if self._eof:
                return 0
            data = self.sock.recv(self._CHUNK)
            if not data:
                self._eof = True
                return 0
            with self._tls_lock:
                self._in.write(data)
        k = min(n, len(self._plain))
        buf[:k] = self._plain[:k]
        del self._plain[:k]
        return k

    def recv(self, n):
        buf = bytearray(n)
        k = self.recv_into(buf, n)
        return bytes(buf[:k])

    def settimeout(self, timeout):
        self.sock.settimeout(timeout)

    def shutdown(self, how):
        self.sock.shutdown(how)

    def close(self):
        self.sock.close()

    def fileno(self):
        return self.sock.fileno()

    def getpeername(self):
        return self.sock.getpeername()

    def getsockname(self):
        return self.sock.getsockname()


def connect(address, port, key, context, timeout, tls_ctx=None, on_socket=None, tcp_timeout=None):
    """Open an authenticated client connection (TLS when configured) -> socket. ``timeout`` bounds TLS +
    handshake together, ``tcp_timeout`` (default: timeout) the TCP connect. ``on_socket(raw)`` is called
    as soon as the TCP connection exists (so another thread can shut it down)."""
    sock = socket.create_connection((address, port), timeout=tcp_timeout or timeout)
    if on_socket is not None:
        on_socket(sock)
    try:
        wire.configure_socket(sock)
        deadline = time.monotonic() + timeout
        if tls_ctx is not None:
            sock = TLSSocket(sock, tls_ctx, server_side=False)
            sock.do_handshake(deadline)
        client_handshake(sock, key, context, timeout, deadline)
    except BaseException:
        sock.close()
        raise
    return sock


def accept_wrap(sock, key, context, timeout, tls_ctx=None):
    """Server side for an accepted socket: TLS (when configured) + handshake, together within ``timeout``
    -> socket."""
    try:
        deadline = time.monotonic() + timeout
        wire.configure_socket(sock)
        sock.settimeout(timeout)
        if tls_ctx is not None:
            sock = TLSSocket(sock, tls_ctx, server_side=True)
            sock.do_handshake(deadline)
        server_handshake(sock, key, context, timeout, deadline)
    except BaseException:
        sock.close()
        raise
    return sock


def accept_first(listener, key, context, deadline, handshake_timeout, tls_ctx=None, name='', max_pending=8):
    """Accept connections until one authenticates (-> socket), or None at ``deadline``. Handshakes run in
    parallel threads, so connections that stall don't keep the real peer waiting."""
    import logging
    log = logging.getLogger('livenodes')
    won = []
    done = threading.Event()
    lock = threading.Lock()
    pending = [0]

    def _try(raw, addr):
        try:
            sock = accept_wrap(raw, key, context, handshake_timeout, tls_ctx)
        except Exception as err:
            log.warning(f'{name}: rejected connection from {addr[0]}: {err!r}')
            return
        finally:
            with lock:
                pending[0] -= 1
        with lock:
            if won:
                sock.close()
                return
            won.append(sock)
        done.set()

    while not done.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        listener.settimeout(min(remaining, 0.1))
        try:
            raw, addr = listener.accept()
        except socket.timeout:
            continue
        with lock:
            if pending[0] >= max_pending:
                raw.close()
                continue
            pending[0] += 1
        threading.Thread(target=_try, args=(raw, addr), daemon=True, name=f'{name} handshake').start()
    with lock:
        if won:
            return won[0]
        # a handshake finishing after the deadline is closed by _try
        won.append(None)
    return None
