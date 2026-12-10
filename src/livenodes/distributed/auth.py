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
import time

from . import wire

NONCE = 32
MAC = 32
_VERSION = struct.Struct('<H')


class AuthError(ConnectionError):
    pass


# --- token ---------------------------------------------------------------------------------------
def config_dir():
    base = os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'livenodes')


def token_path():
    return os.environ.get('LIVENODES_TOKEN_FILE') or os.path.join(config_dir(), 'token')


def load_token(create=False):
    """The shared token: LIVENODES_TOKEN, else the token file (created with a random token and mode 0600
    when ``create``). Returns (token_bytes, created) or raises AuthError when there is none."""
    env = os.environ.get('LIVENODES_TOKEN')
    if env:
        return env.strip().encode('utf-8'), False
    path = token_path()
    try:
        with open(path, 'r') as f:
            token = f.read().strip()
        if token:
            return token.encode('utf-8'), False
    except FileNotFoundError:
        pass
    if not create:
        raise AuthError(f'No livenodes token: set LIVENODES_TOKEN or create {path} '
                        '(`livenodes token` prints/creates it; use the same token on every machine)')
    token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('ascii').rstrip('=')
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(token + '\n')
    return token.encode('utf-8'), True


def derive_key(token):
    """Key used for the HMAC (a hash of the token, so tokens of any length/charset work)."""
    if isinstance(token, str):
        token = token.encode('utf-8')
    return hashlib.sha256(b'livenodes-token|' + token).digest()


def _mac(key, side, context, first, second):
    return hmac.new(key, side + context + b'|' + first + second, hashlib.sha256).digest()


def derive_run_key(key, run_id):
    """Key for the data connections of one run. Only the random run id crosses the wire (in the control
    messages), so someone who reads unencrypted control traffic still can't authenticate a data connection."""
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
def server_handshake(sock, key, context, timeout):
    """Run the server side on a connected blocking socket (raises AuthError / ConnectionError)."""
    sock.settimeout(timeout)
    nonce_s, challenge = make_challenge()
    sock.sendall(wire.frame(wire.CHALLENGE, challenge))
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME)
    if ftype != wire.AUTH:
        raise AuthError(f'expected AUTH, got {wire.FRAME_NAMES.get(ftype, ftype)}')
    try:
        ok = check_auth(key, context, nonce_s, payload)
    except AuthError as err:
        try:
            sock.sendall(wire.frame(wire.ERROR, str(err).encode()))
        except OSError:
            pass
        # slow down guessing a little
        time.sleep(0.1)
        raise
    sock.sendall(wire.frame(wire.AUTH_OK, ok))
    sock.settimeout(None)


def client_handshake(sock, key, context, timeout):
    sock.settimeout(timeout)
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME)
    if ftype == wire.ERROR:
        raise AuthError(bytes(payload).decode('utf-8', 'replace'))
    if ftype != wire.CHALLENGE:
        raise AuthError(f'expected CHALLENGE, got {wire.FRAME_NAMES.get(ftype, ftype)}')
    nonce_c, nonce_s, auth = answer_challenge(key, context, payload)
    sock.sendall(wire.frame(wire.AUTH, auth))
    ftype, payload = wire.recv_frame(sock, wire.PRE_AUTH_MAX_FRAME)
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
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.load_cert_chain(cert, key)
    # hosts are addressed by IP or discovery name: trust is the CA (plus the token), not the hostname
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def connect(address, port, key, context, timeout, tls_ctx=None):
    """Open an authenticated client connection (TLS when configured) -> socket."""
    sock = socket.create_connection((address, port), timeout=timeout)
    try:
        wire.configure_socket(sock)
        if tls_ctx is not None:
            sock = tls_ctx.wrap_socket(sock)
        client_handshake(sock, key, context, timeout)
    except BaseException:
        sock.close()
        raise
    return sock


def accept_wrap(sock, key, context, timeout, tls_ctx=None):
    """Server side for an accepted socket: TLS (when configured) + handshake -> socket."""
    try:
        wire.configure_socket(sock)
        sock.settimeout(timeout)
        if tls_ctx is not None:
            sock = tls_ctx.wrap_socket(sock, server_side=True)
        server_handshake(sock, key, context, timeout)
    except BaseException:
        sock.close()
        raise
    return sock
