"""One graph run on a host: `python -m livenodes.distributed.session` (started by the host daemon).

Accepts one authenticated control connection from the coordinator, builds the nodes placed here from the
registry (classes installed on this host only, no code is ever shipped), wires them up with the regular
bridges plus Bridge_network for connections to other hosts, and runs them with the regular computers.
Forwards logs and draw state of views to the coordinator. Exits when the run is closed or the coordinator
is gone (it then stops and closes everything first).
"""
import argparse
import importlib
import logging
import os
import queue
import socket
import sys
import threading
import time
import traceback
from collections import defaultdict

from . import auth, codec, wire
from .bridge_network import Bridge_network

logger = logging.getLogger('livenodes')

DRAW_INTERVAL = 1 / 30
_LOST = object()


class _StubPort:
    """Stands in for the port of a node on another host in a Connection (only .key/.label are used)."""

    def __init__(self, key):
        self.key = key
        self.label = key
        self.optional = False

    def __str__(self):
        return f'<remote port: {self.key}>'


class _RemotePeer:
    """Stands in for a node on another host in a Connection (end of a Bridge_network)."""

    def __init__(self, name, location):
        self.name = name
        self.compute_on = location
        self.input_connections = []
        self.output_connections = []

    def __str__(self):
        return self.name


class LogForwarder(logging.Handler):
    """Sends log records to the coordinator from a background thread (never blocks the logging thread).
    Only active in the session process itself: forked computer processes inherit it, but their records
    reach the session through the computers' log queues (see Processor_base.queue_listener_handlers)."""

    MAX_PENDING = 10000

    def __init__(self, conn, level):
        super().__init__(level)
        self.conn = conn
        self.pid = os.getpid()
        self.pending = queue.SimpleQueue()
        self.dropped = 0
        self.setFormatter(logging.Formatter('%(message)s'))
        self.thread = threading.Thread(target=self._run, name='livenodes log forwarder', daemon=True)
        self.thread.start()

    def emit(self, record):
        if os.getpid() != self.pid or record.levelno < self.level:
            return
        if self.pending.qsize() >= self.MAX_PENDING:
            self.dropped += 1
            return
        try:
            msg = self.format(record)
        except Exception:
            msg = str(record.msg)
        self.pending.put({'op': 'log', 'level': record.levelno, 'msg': msg, 'process': record.processName,
                          'thread': record.threadName})

    def handle(self, record):
        # records from the computers' queues arrive here too (QueueListener calls handle())
        return super().handle(record)

    def _run(self):
        while True:
            msg = self.pending.get()
            if msg is None:
                return
            if self.dropped:
                dropped, self.dropped = self.dropped, 0
                msg = dict(msg, msg=f'{msg["msg"]} ({dropped} log records dropped: link too slow)')
            try:
                self.conn.send_control(msg)
            except Exception:
                return

    def close(self):
        self.pending.put(None)
        super().close()


class Session:
    def __init__(self, conn, name, bind, allow_pickle, key=b''):
        self.conn = conn
        self.key = key
        self.name = name
        self.bind = bind
        self.host_allows_pickle = allow_pickle
        self.limits = wire.Limits()
        self.commands = queue.Queue()
        self.nodes = {}
        self.bridges = None
        self.send_bridges = {}
        self.all_bridges = set()
        self.computers = []
        self.draw_views = {}
        self.render_views = {}
        self.finished_sent = False
        self.running = True
        self.stopped = False
        self.closed = False
        self.forwarder = None
        self.display = None
        self._threads = []
        # draw states go out one at a time, and nothing after the final one (sent with 'finished')
        self._draw_lock = threading.Lock()
        self._draw_final = False

    # --- threads ---------------------------------------------------------------------------------
    def _reader(self):
        sock = self.conn.sock
        try:
            while True:
                sock.settimeout(self.limits.heartbeat_timeout)
                ftype, payload = self.conn.recv()
                if ftype == wire.PING:
                    continue
                if ftype != wire.CONTROL:
                    raise wire.ProtocolError(f'unexpected {wire.FRAME_NAMES.get(ftype, ftype)} frame')
                self.commands.put(wire.decode_control(payload, self.conn.allow_pickle))
        except Exception as err:
            if not self.closed:
                logger.error(f'session {self.name}: coordinator connection lost ({err!r})')
            self.commands.put(_LOST)

    def _pinger(self):
        while self.running:
            try:
                self.conn.send(wire.PING)
            except Exception:
                return
            time.sleep(self.limits.heartbeat_interval)

    def _monitor(self):
        while self.running and not self.stopped:
            if self.computers and all(c.is_finished() for c in self.computers):
                self._send_draw_states(final=True)
                self._event('finished')
                return
            time.sleep(0.01)

    def _draw_loop(self):
        while self.running and self.draw_views and not self._draw_final:
            self._send_draw_states()
            time.sleep(DRAW_INTERVAL)

    def _send_draw_states(self, final=False):
        with self._draw_lock:
            if self._draw_final:
                return
            if final:
                self._draw_final = True
            self._send_draw_states_locked()

    def _send_draw_states_locked(self):
        for name, view in list(self.draw_views.items()):
            try:
                state = view.get_current_state()
            except Exception:
                # the view released its shared memory (it stopped)
                self.draw_views.pop(name, None)
                continue
            if not state:
                continue
            try:
                self.conn.send_control({'op': 'draw', 'node': name, 'state': state})
            except codec.EncodeError as err:
                logger.error(f'{name}: draw state can not be sent to the starting machine, not forwarding it: {err}')
                self.draw_views.pop(name, None)
            except Exception:
                return

    def _start_thread(self, target, name):
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _event(self, op, **kwargs):
        try:
            self.conn.send_control({'op': op, **kwargs})
        except Exception:
            pass

    # --- main loop -------------------------------------------------------------------------------
    def run(self):
        self._start_thread(self._reader, 'livenodes session reader')
        self._start_thread(self._pinger, 'livenodes session pinger')
        while True:
            try:
                msg = self.commands.get(timeout=0.02 if self.display else 0.5)
            except queue.Empty:
                if self.display:
                    self.display.tick()
                continue
            if msg is _LOST:
                self._shutdown()
                return 1
            op = msg['op']
            handler = getattr(self, f'op_{op}', None)
            try:
                if handler is None:
                    raise ValueError(f'unknown op {op}')
                result = handler(msg) or {}
                reply = {'op': 'reply', 'id': msg.get('id'), 'ok': True, **result}
            except Exception as err:
                logger.error(f'session {self.name}: {op} failed: {err!r}\n{traceback.format_exc()}')
                reply = {'op': 'reply', 'id': msg.get('id'), 'ok': False, 'error': f'{type(err).__name__}: {err}'}
            if op == 'close':
                # the coordinator hangs up once it has the reply: that is not a lost connection
                self.closed = True
            try:
                self.conn.send_control(reply)
            except Exception:
                self._shutdown()
                return 1
            if op == 'close':
                self.running = False
                self.conn.close()
                return 0

    def _shutdown(self):
        """Coordinator gone: stop and close what runs here."""
        self.closed = True
        self.running = False
        try:
            if self.computers and not self.stopped:
                try:
                    self.op_stop({})
                except Exception:
                    pass
            if self.computers:
                self.op_close({})
        finally:
            self.conn.close()

    # --- ops -------------------------------------------------------------------------------------
    def op_prepare(self, msg):
        from livenodes import get_registry
        from livenodes.components.connection import Connection

        self.limits = wire.Limits.from_dict(msg.get('limits', {}))
        self.conn.max_frame = self.limits.max_frame
        level = int(msg.get('log_level', logging.INFO))
        logger.setLevel(level)
        self.forwarder = LogForwarder(self.conn, level)
        logger.addHandler(self.forwarder)
        logger.propagate = False

        run_key = auth.derive_run_key(self.key, bytes(msg['run_id']))
        reg = get_registry()
        for spec in msg['nodes']:
            cls, settings = spec['class'], dict(spec['settings'])
            settings['compute_on'] = spec['location']
            if cls.lower() not in reg.nodes.cache:
                raise RuntimeError(f"node class '{cls}' (for {spec['name']}) is not installed on host '{self.name}'")
            try:
                node = reg.nodes.get(cls, **settings)
            except Exception as err:
                raise RuntimeError(f"could not create {spec['name']} on host '{self.name}': {err!r}") from err
            if str(node) != spec['name']:
                raise RuntimeError(f"{spec['name']} was created as {node} on host '{self.name}'")
            self.nodes[spec['name']] = node

        for con in msg['connections']:
            emit, recv = self.nodes[con['emit_node']], self.nodes[con['recv_node']]
            recv.add_input(emit, emit_port=emit.get_port_out_by_key(con['emit_port']),
                           recv_port=recv.get_port_in_by_key(con['recv_port']))

        bridges = {name: {'emit': defaultdict(list), 'recv': {}} for name in self.nodes}
        for node in self.nodes.values():
            send_bridges, recv_bridges = node.lock()
            for con, bridge in send_bridges:
                bridges[str(con._emit_node)]['emit'][con._emit_port.key].append(bridge)
                self.all_bridges.add(bridge)
            for con, bridge in recv_bridges:
                bridges[str(con._recv_node)]['recv'][con._recv_port.key] = bridge

        ports = {}
        for spec in msg['inputs']:
            node = self.nodes[spec['recv_node']]
            # pickle only when the coordinator, the sending host and this host all allow it
            bridge = Bridge_network(_from=spec['emit_location'], _to=node.compute_on, bridge_id=spec['bridge'],
                                    run_key=run_key, mode='recv', limits=self.limits,
                                    allow_pickle=bool(spec.get('allow_pickle')) and self.host_allows_pickle,
                                    bind=self.bind, peer_name=spec['peer'])
            peer = _RemotePeer(spec['emit_node'], spec['emit_location'])
            con = Connection(peer, node, emit_port=_StubPort(spec['emit_port']),
                             recv_port=node.get_port_in_by_key(spec['recv_port']))
            node.input_connections.append(con)
            bridges[str(node)]['recv'][spec['recv_port']] = bridge
            self.all_bridges.add(bridge)
            ports[spec['bridge']] = bridge.port
        for spec in msg['outputs']:
            node = self.nodes[spec['emit_node']]
            bridge = Bridge_network(_from=node.compute_on, _to=spec['recv_location'], bridge_id=spec['bridge'],
                                    run_key=run_key, mode='send', limits=self.limits,
                                    allow_pickle=bool(spec.get('allow_pickle')) and self.host_allows_pickle,
                                    peer_name=spec['peer'])
            peer = _RemotePeer(spec['recv_node'], spec['recv_location'])
            con = Connection(node, peer, emit_port=node.get_port_out_by_key(spec['emit_port']),
                             recv_port=_StubPort(spec['recv_port']))
            node.output_connections.append(con)
            bridges[str(node)]['emit'][spec['emit_port']].append(bridge)
            self.all_bridges.add(bridge)
            self.send_bridges[spec['bridge']] = bridge
        self.bridges = bridges

        from livenodes.viewer import View, View_MPL
        for name in msg.get('draw_forward', []):
            view = self.nodes[name]
            # keep the shared memory until the session ends (the view's own stop would release it), so the
            # last state can still be forwarded; it is released when the view object is collected
            view._cleanup = _keep_shm
            self.draw_views[name] = view
        for name in msg.get('render_remote', []):
            node = self.nodes[name]
            if isinstance(node, View_MPL):
                self.render_views[name] = node
            elif isinstance(node, View):
                logger.warning(f'{name}: only matplotlib views render on a host, forwarding its drawing instead')
                node._cleanup = _keep_shm
                self.draw_views[name] = node
        return {'ports': ports}

    def op_connect(self, msg):
        for bridge_id, (address, port) in msg['peers'].items():
            self.send_bridges[bridge_id].set_peer(address, port)

    def op_setup(self, msg):
        from livenodes.components.computer import Processor_process, parse_location
        from livenodes.components.computer.cmp_common import Processor_base
        from livenodes.components.bridges import release_unused_pipe_ends

        if self.forwarder is not None:
            Processor_base.queue_listener_handlers = (self.forwarder,)
        _protect_forks(self.conn.sock)
        nodes = list(self.nodes.values())
        locations = [parse_location(n.compute_on) for n in nodes]
        self.computers = Processor_process.group_factory(
            items=[(proc, thread, node) for (_, proc, thread), node in zip(locations, nodes)],
            bridges=self.bridges, start_timeout=msg.get('start_timeout', 30), stop_timeout=msg.get('stop_timeout', 30),
            close_timeout=msg.get('close_timeout', 30))
        for computer in self.computers:
            computer.setup()
        release_unused_pipe_ends('', self.all_bridges)
        if self.render_views:
            self.display = RemoteDisplay(self.render_views)
        if self.draw_views:
            self._start_thread(self._draw_loop, 'livenodes draw forwarder')

    def op_start(self, msg):
        for computer in self.computers:
            computer.start()
        self._start_thread(self._monitor, 'livenodes session monitor')

    def op_stop(self, msg):
        self.stopped = True
        errors = []
        for computer in self.computers:
            try:
                computer.stop()
            except Exception as err:
                # keep going: every computer must stop
                logger.exception(f'session {self.name}: stopping {computer} failed')
                errors.append(err)
        if errors:
            raise errors[0]

    def op_close(self, msg):
        self.stopped = True
        errors = []
        try:
            for computer in self.computers:
                try:
                    computer.close()
                except Exception as err:
                    logger.exception(f'session {self.name}: closing {computer} failed')
                    errors.append(err)
        finally:
            self.computers = []
            self.draw_views = {}
            # whatever is left of this process's network connections (e.g. a sender stuck on a frozen peer):
            # drop them now, so the session exits without waiting out send timeouts
            for bridge in self.all_bridges:
                try:
                    bridge.abort()
                except Exception:
                    pass
            if self.display is not None:
                self.display.close()
                self.display = None
        if errors:
            raise errors[0]


def _keep_shm(*args):
    pass


# what forked computer processes of the session do right after the fork (see _protect_forks). The hook is
# registered once per process; it acts only in direct children of the session: it clears 'active' in the
# child, so processes forked by a node in turn (grandchildren) are left alone.
_FORK_GUARD = {'active': False, 'raw_sock': None, 'session_pid': None, 'prctl': None, 'sigkill': None}


def _resolve_prctl():
    if not sys.platform.startswith('linux'):
        return None
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl
    except Exception:
        return None


def _guard_session_child():
    guard = _FORK_GUARD
    if not guard['active']:
        return
    guard['active'] = False
    raw_sock = guard['raw_sock']
    if raw_sock is not None:
        try:
            # detach first: the child's copy of the socket object must not close the fd number again later
            os.close(raw_sock.detach())
        except OSError:
            pass
    prctl = guard['prctl']
    if prctl is not None:
        try:
            prctl(1, guard['sigkill'])  # PR_SET_PDEATHSIG
        except Exception:
            pass
        if os.getppid() != guard['session_pid']:
            # the session died while forking (before the death signal was set up)
            os._exit(1)


_fork_hook_registered = False


def _protect_forks(control_sock):
    """Computer processes forked from here: close their copy of the control connection (only the session
    may hold it, so a dead session shows up as a closed connection at the coordinator), and on Linux let
    them die with the session instead of running on as orphans. Everything the hook needs is resolved
    here, not after the fork."""
    global _fork_hook_registered
    import signal
    _FORK_GUARD.update(active=True, raw_sock=getattr(control_sock, 'sock', control_sock), session_pid=os.getpid(),
                       prctl=_resolve_prctl(), sigkill=signal.SIGKILL)
    if not _fork_hook_registered:
        os.register_at_fork(after_in_child=_guard_session_child)
        _fork_hook_registered = True


class RemoteDisplay:
    """Draws matplotlib views on this host (render_remote), from the session's main thread."""

    def __init__(self, views):
        import matplotlib.pyplot as plt
        self.plt = plt
        self.fig = plt.figure(num=f'livenodes', figsize=(5 * len(views), 4))
        subfigs = self.fig.subfigures(1, len(views), squeeze=False)[0]
        self.updates = []
        for (name, view), subfig in zip(views.items(), subfigs):
            subfig.suptitle(name)
            self.updates.append(view.init_draw(subfig))
        plt.show(block=False)

    def tick(self):
        for update in self.updates:
            try:
                update()
            except Exception as err:
                logger.error(f'remote display: draw failed: {err!r}')
        try:
            self.fig.canvas.draw_idle()
            self.plt.pause(0.001)
        except Exception:
            pass

    def close(self):
        try:
            self.plt.close(self.fig)
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m livenodes.distributed.session')
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--name', default=socket.gethostname())
    parser.add_argument('--import', dest='imports', action='append', default=[])
    parser.add_argument('--allow-pickle', action='store_true')
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format=f'%(asctime)s [session {args.name}] %(levelname)s %(message)s')
    token = sys.stdin.readline().strip().encode()
    if not token:
        print('session: no token on stdin', file=sys.stderr)
        return 2
    key = auth.derive_key(token)
    # stdout carries only the port line to the host daemon: everything else that writes to stdout (imported
    # modules, nodes) goes to stderr
    port_out = os.fdopen(os.dup(1), 'w')
    sys.stdout.flush()
    os.dup2(2, 1)
    for module in args.imports:
        importlib.import_module(module)

    limits = wire.Limits()
    listener = socket.socket(socket.AF_INET6 if ':' in args.bind else socket.AF_INET, socket.SOCK_STREAM)
    listener.bind((args.bind, 0))
    listener.listen(8)
    port_out.write(f'LIVENODES_SESSION_PORT {listener.getsockname()[1]}\n')
    port_out.close()

    deadline = time.monotonic() + limits.connect_timeout
    sock = auth.accept_first(listener, key, b'session', deadline, limits.handshake_timeout,
                             auth.server_tls_context(), name=f'session {args.name}')
    listener.close()
    if sock is None:
        print('session: the coordinator did not connect, exiting', file=sys.stderr)
        return 1
    conn = wire.FrameConn(sock, limits.max_frame, allow_pickle=False, peer='coordinator')
    return Session(conn, args.name, args.bind, args.allow_pickle, key=key).run()


if __name__ == '__main__':
    sys.exit(main())
