"""Finding hosts: local registry files, UDP broadcast on the LAN, and explicit addresses.

Discovery only yields candidates (name, address, port). Capabilities are fetched after authenticating
(see client.fetch_capabilities), so nothing beyond name and port is told to unauthenticated peers.
"""
import ipaddress
import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field

from . import wire

logger = logging.getLogger('livenodes')

DEFAULT_PORT = 47810
DISCOVERY_PORT = 47810
REQUEST_MAGIC = b'LIVENODES-DISCOVER/1\n'
REPLY_MAGIC = b'LIVENODES-HOST/1\n'
# requests are padded to at least this size and replies stay below it: the responder can't amplify traffic
MIN_REQUEST = 256


@dataclass
class HostEntry:
    address: str
    port: int
    name: str = ''
    id: str = ''
    sources: list = field(default_factory=list)

    @property
    def endpoint(self):
        return f"{self.address}:{self.port}"


def is_loopback(address):
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return address == 'localhost'


# --- local registry -------------------------------------------------------------------------------
def registry_dir():
    env = os.environ.get('LIVENODES_HOST_REGISTRY')
    if env:
        return env
    base = os.environ.get('XDG_RUNTIME_DIR') or os.path.join(os.path.expanduser('~'), '.cache')
    return os.path.join(base, 'livenodes', 'hosts')


def register_local(name, host_id, bind, port):
    path = registry_dir()
    os.makedirs(path, mode=0o700, exist_ok=True)
    address = '127.0.0.1' if bind in ('', '0.0.0.0') else ('::1' if bind == '::' else bind)
    entry = dict(name=name, id=host_id, address=address, port=port, pid=os.getpid(), protocol=wire.PROTOCOL_VERSION)
    safe = ''.join(c if c.isalnum() or c in '-_' else '_' for c in name)[:64] or 'host'
    fname = os.path.join(path, f"{safe}-{os.getpid()}.json")
    tmp = fname + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(entry, f)
    os.replace(tmp, fname)
    return fname


def unregister_local(fname):
    try:
        os.remove(fname)
    except OSError:
        pass


def _pid_alive(pid):
    if pid <= 0:
        # os.kill(0 / -1, 0) signals process groups, which always 'exist'
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_registry():
    path = registry_dir()
    try:
        names = os.listdir(path)
    except OSError:
        return []
    found = []
    for fname in names:
        if not fname.endswith('.json'):
            continue
        try:
            with open(os.path.join(path, fname)) as f:
                entry = json.load(f)
            if not _pid_alive(int(entry['pid'])):
                # left behind by a killed daemon
                try:
                    os.remove(os.path.join(path, fname))
                except OSError:
                    pass
                continue
            found.append(HostEntry(address=str(entry['address']), port=int(entry['port']), name=str(entry.get('name', '')),
                                   id=str(entry.get('id', '')), sources=['registry']))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


# --- UDP ------------------------------------------------------------------------------------------
class UdpResponder:
    """Answers discovery requests (only for hosts started with --lan)."""

    def __init__(self, name, host_id, tcp_port, bind='0.0.0.0', port=DISCOVERY_PORT):
        self.reply = REPLY_MAGIC + json.dumps(dict(name=name, id=host_id, port=tcp_port,
                                                   protocol=wire.PROTOCOL_VERSION)).encode()
        # names are user input: keep the no-amplification guarantee (counted in encoded bytes; non-ASCII
        # characters are escaped to several bytes each)
        cut = len(name)
        while len(self.reply) >= MIN_REQUEST and cut > 0:
            cut //= 2
            self.reply = REPLY_MAGIC + json.dumps(dict(name=name[:cut], id=host_id, port=tcp_port,
                                                       protocol=wire.PROTOCOL_VERSION)).encode()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        self.sock.bind((bind, port))
        self.sock.settimeout(0.5)
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='livenodes discovery responder', daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _run(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(data) < MIN_REQUEST or not data.startswith(REQUEST_MAGIC):
                continue
            try:
                self.sock.sendto(self.reply, addr)
            except OSError:
                pass

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def udp_discover(timeout=0.5, port=DISCOVERY_PORT, targets=('255.255.255.255',)):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    found = []
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        request = REQUEST_MAGIC + os.urandom(8).hex().encode()
        request += b' ' * (MIN_REQUEST - len(request))
        for target in targets:
            try:
                sock.sendto(request, (target, port))
            except OSError as err:
                logger.debug(f'discovery: could not send to {target}: {err!r}')
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                break
            except OSError:
                break
            if not data.startswith(REPLY_MAGIC):
                continue
            try:
                info = json.loads(data[len(REPLY_MAGIC):])
                found.append(HostEntry(address=addr[0], port=int(info['port']), name=str(info.get('name', '')),
                                       id=str(info.get('id', '')), sources=['udp']))
            except (ValueError, KeyError, TypeError):
                continue
    finally:
        sock.close()
    return found


# --- explicit -------------------------------------------------------------------------------------
def parse_host_spec(spec):
    """'addr', 'addr:port', '[v6]:port' -> HostEntry"""
    spec = spec.strip()
    port = DEFAULT_PORT
    if spec.startswith('['):
        addr, _, rest = spec[1:].partition(']')
        if rest.startswith(':'):
            port = int(rest[1:])
    elif spec.count(':') == 1:
        addr, port = spec.split(':')
        port = int(port)
    else:
        addr = spec
    return HostEntry(address=addr, port=int(port), sources=['explicit'])


def env_hosts():
    return [s for s in os.environ.get('LIVENODES_HOSTS', '').replace(';', ',').split(',') if s.strip()]


def candidates(hosts=None, lan=True, timeout=0.5, udp_targets=('255.255.255.255',), udp_port=DISCOVERY_PORT):
    """All discovery sources merged: explicit hosts (argument and LIVENODES_HOSTS), the local registry and
    (when lan) a UDP broadcast, merged by address and port only (see merge). One host under several
    addresses is de-duplicated after authentication by the id it reports, preferring a LAN address over
    loopback (coordinator.select_hosts)."""
    entries = [parse_host_spec(h) for h in list(hosts or []) + env_hosts()]
    entries += read_registry()
    if lan:
        entries += udp_discover(timeout=timeout, targets=udp_targets, port=udp_port)
    return merge(entries)


def merge(entries):
    """De-duplicate by endpoint (address:port) only. The id in registry files and UDP replies is
    self-claimed and unauthenticated: merging by it would let a spoofed reply that reuses a real host's id
    replace that host's address. Entries of one host under several addresses (loopback and LAN) are
    merged after authentication, by the id the host reports there (see coordinator.connect_hosts)."""
    by_endpoint = {}
    order = []
    for entry in entries:
        known = by_endpoint.get(entry.endpoint)
        if known is None:
            by_endpoint[entry.endpoint] = entry
            order.append(entry)
            continue
        known.sources = list(dict.fromkeys(known.sources + entry.sources))
        known.name = known.name or entry.name
        known.id = known.id or entry.id
    return order
