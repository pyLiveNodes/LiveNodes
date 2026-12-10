"""Processor_remote: the computer interface (setup/start/join/is_finished/stop/close) for the part of a
graph that runs in a session on another host, driven over the session's control connection."""
import itertools
import logging
import os
import threading
import time
import weakref

from livenodes.components.node_logger import Logger

from . import wire

logger = logging.getLogger('livenodes')


class RemoteError(RuntimeError):
    pass


class HostLost(RemoteError):
    pass


# control sockets of this (coordinator) process: computer processes forked from it close their copies, so
# a killed coordinator shows up as a closed connection at the sessions at once (not after the heartbeat
# timeout). One hook for the process, the set only holds live sockets.
_CONTROL_SOCKETS = weakref.WeakSet()


def _close_control_sockets_in_child():
    for sock in list(_CONTROL_SOCKETS):
        try:
            # detach first: the child's socket object must not close the fd number again later
            os.close(sock.detach())
        except OSError:
            pass
    _CONTROL_SOCKETS.clear()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_close_control_sockets_in_child)


class Processor_remote(Logger):
    def __init__(self, host, conn, limits, views=None, on_lost=None, start_timeout=30, stop_timeout=30,
                 close_timeout=30):
        super().__init__()
        self.host = host
        self.conn = conn
        self.limits = limits
        self.views = views or {}
        self.on_lost = on_lost
        self.start_timeout = start_timeout
        self.stop_timeout = stop_timeout
        self.close_timeout = close_timeout
        self.worker = None  # interface compatibility with the local computers
        self.nodes = []
        self.lost = None
        self._finished = threading.Event()
        self._finished_by_session = False
        # set before stop/close are requested: the session closing the connection then is expected
        self._stopping = False
        self._closing = False
        self._closed = False
        self._ids = itertools.count(1)
        # the plain socket below a TLS connection (see auth.TLSSocket)
        _CONTROL_SOCKETS.add(getattr(conn.sock, 'sock', conn.sock))
        self._pending = {}
        self._lock = threading.Lock()
        self._draw_errors = set()
        self._reader = threading.Thread(target=self._read_loop, name=f'livenodes remote {host.name} reader', daemon=True)
        self._pinger = threading.Thread(target=self._ping_loop, name=f'livenodes remote {host.name} pinger', daemon=True)
        self._reader.start()
        self._pinger.start()

    def __str__(self):
        return f"CMP-RM:{self.host.name}"

    # --- control connection ------------------------------------------------------------------------
    def request(self, op, timeout, **kwargs):
        rid = next(self._ids)
        slot = {'event': threading.Event(), 'reply': None}
        with self._lock:
            # checked under the lock: _connection_ended sets lost and wakes the pending requests under it
            if self.lost is not None:
                raise HostLost(self.lost)
            self._pending[rid] = slot
        try:
            self.conn.send_control({'op': op, 'id': rid, **kwargs})
            if not slot['event'].wait(timeout):
                raise TimeoutError(f"host '{self.host.name}' did not answer {op} within {timeout}s")
        except (OSError, ConnectionError) as err:
            if self.lost is not None:
                raise HostLost(self.lost) from err
            raise RemoteError(f"host '{self.host.name}': {op} failed: {err!r}") from err
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        reply = slot['reply']
        if reply is None:
            raise HostLost(self.lost or f"host '{self.host.name}' lost")
        if not reply.get('ok'):
            raise RemoteError(f"host '{self.host.name}': {op} failed: {reply.get('error')}")
        return reply

    def _read_loop(self):
        sock = self.conn.sock
        try:
            while True:
                sock.settimeout(self.limits.heartbeat_timeout)
                ftype, payload = self.conn.recv()
                if ftype == wire.PING:
                    continue
                if ftype != wire.CONTROL:
                    raise wire.ProtocolError(f'unexpected {wire.FRAME_NAMES.get(ftype, ftype)} frame')
                self._dispatch(wire.decode_control(payload))
        except Exception as err:
            self._connection_ended(err)

    def _dispatch(self, msg):
        op = msg['op']
        if op == 'reply':
            with self._lock:
                slot = self._pending.get(msg.get('id'))
            if slot is not None:
                slot['reply'] = msg
                slot['event'].set()
        elif op == 'log':
            level = msg.get('level', logging.INFO)
            if type(level) is not int:
                level = logging.INFO
            logger.log(level, f"[{self.host.name}] {msg.get('msg', '')}")
        elif op == 'draw':
            view = self.views.get(msg.get('node'))
            state = msg.get('state')
            if view is not None and type(state) is dict:
                try:
                    # into the view's shared memory, which the GUI reads (as if the view ran here)
                    view._emit_draw(**{str(k): v for k, v in state.items()})
                except Exception as err:
                    if view not in self._draw_errors:
                        self._draw_errors.add(view)
                        logger.error(f'{view}: could not store draw state from {self.host.name}: {err!r}')
        elif op == 'finished':
            self._finished_by_session = True
            self._finished.set()

    def _ping_loop(self):
        while not self._closed and self.lost is None:
            try:
                self.conn.send(wire.PING)
            except Exception:
                return
            time.sleep(self.limits.heartbeat_interval)

    def _connection_ended(self, err):
        if self._closing or self._stopping:
            # teardown: the session closes the connection after answering close (or died while being
            # stopped): not a lost host. Requests still waiting must not wait out their timeouts.
            logger.info(f"host '{self.host.name}' connection ended during teardown ({err!r})")
            with self._lock:
                if self.lost is None:
                    self.lost = f"host '{self.host.name}' disconnected"
        elif self._finished_by_session:
            # all nodes there finished already: nothing is lost, but nothing can be stopped/closed either
            logger.info(f"host '{self.host.name}' closed the connection after its nodes finished ({err!r})")
            self._closed = True
            with self._lock:
                self.lost = f"host '{self.host.name}' disconnected"
        else:
            with self._lock:
                self.lost = f"host '{self.host.name}' ({self.host.address}:{self.host.port}) lost mid-run: {err!r}"
            logger.error(self.lost)
            if self.on_lost is not None:
                try:
                    self.on_lost(self, self.lost)
                except Exception:
                    logger.exception('on_lost callback failed')
        with self._lock:
            pending = list(self._pending.values())
        for slot in pending:
            slot['event'].set()
        self._finished.set()

    # --- computer interface ------------------------------------------------------------------------
    def setup(self):
        self.info(f'Setting up nodes on {self.host.name}')
        self.request('setup', self.start_timeout, start_timeout=self.start_timeout, stop_timeout=self.stop_timeout,
                     close_timeout=self.close_timeout)

    def start(self):
        self.request('start', self.start_timeout)

    def is_finished(self):
        return self._finished.is_set()

    def join(self, timeout=None):
        self._finished.wait(timeout)

    def stop(self):
        self._stopping = True
        if self.lost is not None:
            return
        try:
            self.request('stop', self.stop_timeout)
        except Exception as err:
            self.warn(f'{self.host.name} did not stop cleanly: {err}')

    def close(self):
        if self._closed:
            return
        self._stopping = True
        self._closing = True
        if self.lost is None:
            try:
                self.request('close', self.close_timeout)
            except Exception as err:
                self.warn(f'{self.host.name} did not close cleanly: {err}')
        self.shutdown()

    def shutdown(self):
        """Drop the connection without asking (the session then stops and closes on its own)."""
        self._closing = True
        self._closed = True
        self._finished.set()
        self.conn.close()
