"""The host daemon (`livenodes host`, `livenodes.distributed.serve()`).

Listens for authenticated control connections. A connection asks for the host's capabilities or for a
session: the daemon starts `python -m livenodes.distributed.session` (one subprocess per graph run, so
runs are isolated from each other and from the daemon) and tells the coordinator the session's port.
"""
import importlib
import logging
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from . import auth, capabilities, discovery, wire

logger = logging.getLogger('livenodes')

SESSION_START_TIMEOUT = 60
# connections handled at once (each one authenticates within handshake_timeout or is dropped)
MAX_CONNECTIONS = 32


class HostServer:
    def __init__(self, name=None, port=discovery.DEFAULT_PORT, lan=False, bind=None, imports=(), allow_pickle=False,
                 token=None, udp_port=discovery.DISCOVERY_PORT, register=True, announce=print):
        self.name = name or socket.gethostname().split('.')[0]
        self.port = port
        self.lan = lan
        self.bind = bind or ('0.0.0.0' if lan else '127.0.0.1')
        self.imports = list(imports or [])
        self.allow_pickle = allow_pickle
        self.udp_port = udp_port
        self.register = register
        self.announce = announce
        self.id = uuid.uuid4().hex
        self._token = token
        self._listener = None
        self._udp = None
        self._registry_file = None
        self._sessions = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def start(self):
        if self._token is not None:
            token = self._token.encode() if isinstance(self._token, str) else self._token
        else:
            token, created = auth.load_token(create=True)
            if created:
                self.announce(f'Created a new livenodes token in {auth.token_path()}:\n\n    {token.decode()}\n\n'
                              'Use the same token on every machine of this setup (LIVENODES_TOKEN or that file).')
        self._token = token
        self._key = auth.derive_key(token)
        self._tls = auth.server_tls_context()
        for module in self.imports:
            importlib.import_module(module)
        # warm the capability caches (scanning installed distributions takes a moment)
        capabilities.local_capabilities(self.name, self.allow_pickle)

        family = socket.AF_INET6 if ':' in self.bind else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.bind, self.port))
            listener.listen(16)
            listener.settimeout(0.5)
            self._listener = listener
            self.port = listener.getsockname()[1]
            if self.register:
                self._registry_file = discovery.register_local(self.name, self.id, self.bind, self.port)
            if self.lan:
                self._udp = discovery.UdpResponder(self.name, self.id, self.port, port=self.udp_port).start()
        except BaseException:
            # e.g. the UDP port is taken: leave nothing behind
            self._listener = None
            listener.close()
            self.stop()
            raise
        self._thread = threading.Thread(target=self._accept_loop, name='livenodes host accept', daemon=True)
        self._thread.start()
        tls = ', TLS' if self._tls else ''
        scope = 'LAN' if self.lan else 'this machine only (use --lan for other machines)'
        self.announce(f"livenodes host '{self.name}' listening on {self.bind}:{self.port} ({scope}{tls}); "
                      f"pickle {'allowed' if self.allow_pickle else 'off'}")
        return self

    def serve_forever(self):
        if self._listener is None:
            self.start()
        prev = {}

        def _on_signal(signum, frame):
            self._stop.set()
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                prev[sig] = signal.signal(sig, _on_signal)
        try:
            while not self._stop.wait(0.5):
                self._reap()
        finally:
            for sig, handler in prev.items():
                signal.signal(sig, handler)
            self.stop()

    def stop(self):
        self._stop.set()
        if self._udp is not None:
            self._udp.stop()
            self._udp = None
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        if self._registry_file:
            discovery.unregister_local(self._registry_file)
            self._registry_file = None
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for proc in sessions:
            if proc.poll() is None:
                proc.terminate()
        for proc in sessions:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _reap(self):
        with self._lock:
            self._sessions = [p for p in self._sessions if p.poll() is None]

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                sock, addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                sock.close()
                continue
            threading.Thread(target=self._handle_slot, args=(sock, addr), daemon=True,
                             name=f'livenodes host conn {addr[0]}').start()

    def _handle_slot(self, sock, addr):
        try:
            self._handle(sock, addr)
        finally:
            self._slots.release()

    def _handle(self, sock, addr):
        limits = wire.Limits()
        try:
            sock = auth.accept_wrap(sock, self._key, b'control', limits.handshake_timeout, self._tls)
        except Exception as err:
            logger.warning(f'host {self.name}: rejected connection from {addr[0]}: {err}')
            return
        conn = FrameConnFromSock(sock, limits)
        try:
            sock.settimeout(limits.heartbeat_timeout)
            msg = conn.recv_control()
            op = msg['op']
            if op == 'caps':
                caps = capabilities.local_capabilities(self.name, self.allow_pickle)
                caps['id'] = self.id
                caps['port'] = self.port
                conn.send_control({'op': 'reply', 'ok': True, 'caps': caps})
            elif op == 'session':
                port = self._start_session()
                conn.send_control({'op': 'reply', 'ok': True, 'port': port})
            else:
                conn.send_control({'op': 'reply', 'ok': False, 'error': f'unknown op {op}'})
        except Exception as err:
            logger.warning(f'host {self.name}: request from {addr[0]} failed: {err!r}')
            try:
                conn.send_control({'op': 'reply', 'ok': False, 'error': str(err)})
            except Exception:
                pass
        finally:
            conn.close()

    def _start_session(self):
        cmd = [sys.executable, '-m', 'livenodes.distributed.session', '--bind', self.bind, '--name', self.name]
        for module in self.imports:
            cmd += ['--import', module]
        if self.allow_pickle:
            cmd.append('--allow-pickle')
        self._reap()
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError('host is shutting down')
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=os.environ.copy(),
                                    start_new_session=False)
            self._sessions.append(proc)
        try:
            # the token goes through a pipe, never the command line
            proc.stdin.write(self._token + b'\n')
            proc.stdin.close()
            # the session writes exactly one line to stdout (everything else it prints goes to stderr)
            deadline = time.monotonic() + SESSION_START_TIMEOUT
            line = b''
            fd = proc.stdout.fileno()
            while not line.endswith(b'\n'):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or proc.poll() is not None or len(line) > 256:
                    raise RuntimeError(f'session process failed to start (exit code {proc.poll()})')
                ready, _, _ = select.select([fd], [], [], min(remaining, 0.5))
                if ready:
                    chunk = os.read(fd, 256)
                    if not chunk:
                        raise RuntimeError(f'session process closed its output (exit code {proc.poll()})')
                    line += chunk
            text = line.decode(errors='replace').strip()
            if not text.startswith('LIVENODES_SESSION_PORT '):
                raise RuntimeError(f'unexpected session output: {text!r}')
            return int(text.split()[1])
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            proc.stdout.close()


def FrameConnFromSock(sock, limits, allow_pickle=False, peer='coordinator'):
    return wire.FrameConn(sock, limits.max_frame, allow_pickle=allow_pickle, peer=peer)


def serve(lan=False, port=discovery.DEFAULT_PORT, name=None, imports=(), allow_pickle=False, bind=None, **kwargs):
    """Run a host daemon until interrupted (Ctrl+C / SIGTERM)."""
    if not logging.getLogger('livenodes').handlers and not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(message)s')
    server = HostServer(name=name, port=port, lan=lan, bind=bind, imports=imports, allow_pickle=allow_pickle, **kwargs)
    server.serve_forever()
