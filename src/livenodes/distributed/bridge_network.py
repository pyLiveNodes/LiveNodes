import asyncio
# getaddrinfo imports it lazily on first use: import it here, before any computer forks (a fork while
# another thread holds the module's import lock leaves the child unable to import it, see ready_send)
import encodings.idna  # noqa: F401
import logging
import os
import socket
import ssl
import threading
import time
import weakref
from collections import deque
from multiprocessing import util

from livenodes.components.bridges.bridge_stream import Bridge_stream, END_OF_STREAM, is_end_of_stream
from livenodes.components.bridges import bridge_process
from livenodes.components.computer import parse_location

from . import auth, codec, wire

logger = logging.getLogger('livenodes')

# the feeder writes at most this many bytes per send call (one batch of frames)
_BATCH_BYTES = 1 << 20
# the outbox may grow to this multiple of send_buffer for nodes that keep emitting while congested (they
# should wait in wait_writable); beyond it items are dropped (logged), so memory stays bounded
_HARD_LIMIT_FACTOR = 4
_STOP = object()
# connections that may be authenticating at once on a receiving bridge
_MAX_PENDING_HANDSHAKES = 8
# a sender interrupted by a stop request gets this long at process exit to get its last frames out
_INTERRUPT_GRACE = 1.0


def data_context(bridge_id):
    return b'data|' + bridge_id.encode('ascii')


class Bridge_network(Bridge_stream):
    """Sender and receiver run on different hosts: one TCP connection per bridge.

    The same class has two modes, one object on each host:

    - ``mode='recv'`` (host of the receiving node): owns a listening socket, created before the computers
      fork so that the receiving computer inherits it (the others close their copy, see
      release_unused_ends). The receiving node's event loop accepts connections until one authenticates with
      the run key (see auth.py), then reads frames with an asyncio.Protocol. It stops reading the socket while
      more than ``Limits.recv_entries`` entries / ``recv_bytes`` bytes are buffered (received but not yet
      handed out, plus handed out but not yet processed), so a slow node pushes back on the sender through
      TCP instead of buffering without bound.
    - ``mode='send'``: put() encodes the item (codec; pickle only if both hosts and the coordinator allow it)
      into an outbox; a feeder thread in the sending process connects, authenticates and writes the frames in
      batches. put() and close() never block the node's event loop. Once ``send_buffer`` bytes are queued the
      bridge is *congested*: nodes with network outputs wait in ``Multiprocessing_Data_Storage.wait_writable``
      (producers between items, other nodes before taking their next input) until it drained to half. A node
      that keeps emitting regardless can fill the outbox to 4x ``send_buffer``; beyond that items are dropped
      with an error.

    The end of the stream is its own frame type. A connection lost before it counts as the end of the
    stream at the receiver (logged as an error); a send error counts as a broken pipe at the sender (logged
    once, later items are dropped).

    Not registered in the bridge registry: the distributed coordinator creates these explicitly for
    connections between hosts.
    """

    # Multiprocessing_Data_Storage applies asynchronous back-pressure for these (see wait_writable)
    has_backpressure = True

    def __init__(self, _from=None, _to=None, bridge_id='', run_key=b'', mode='recv', limits=None,
                 allow_pickle=False, bind='127.0.0.1', peer_name='peer', **kwargs):
        super().__init__(_from=_from, _to=_to, **kwargs)
        if mode not in ('recv', 'send'):
            raise ValueError(f'unknown mode {mode}')
        self.bridge_id = bridge_id
        self.mode = mode
        self._key = run_key
        self._limits = limits or wire.Limits()
        self._allow_pickle = allow_pickle
        self.peer_name = peer_name
        self._context = data_context(bridge_id)
        self.has_backpressure = mode == 'send'
        bridge_process._INSTANCES.add(self)

        # --- receiver state
        self._listener = None
        self.port = None
        self._connected = False
        self._eof = False
        self._eos_received = False
        self._recv_stopped = False
        self._transport = None
        self._raw_sock = None
        self._loop = None
        self._paused = False
        self._waiter = None
        # payload sizes of the entries in _inbox (same order) and of the entries in _read (by ctr)
        self._inbox_sizes = deque()
        self._read_sizes = {}
        self._buffered_bytes = 0
        if mode == 'recv':
            listener = socket.socket(socket.AF_INET6 if ':' in bind else socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((bind, 0))
            listener.listen(8)
            listener.setblocking(False)
            self._listener = listener
            self.port = listener.getsockname()[1]

        # --- sender state
        self.peer = None
        self._outbox = deque()
        self._cond = threading.Condition()
        # shared with the feeder thread and the finalizers (they must not reference the bridge)
        self._state = _new_state()
        self._feeder = None
        self._feeder_pid = None
        self._sock_holder = [None]

    def __str__(self) -> str:
        return f"<Bridge_network:{self.mode}:{self.bridge_id[:8]}>"

    @staticmethod
    def can_handle(_from, _to, _data_type=None):
        # only created explicitly by the distributed coordinator
        return False, 100

    def set_peer(self, address, port):
        self.peer = (address, int(port))

    def release_unused_ends(self, process):
        """Close the listening socket in every process but the receiving one (see release_unused_pipe_ends)."""
        if self.mode == 'recv' and self._listener is not None and self._to is not None \
                and parse_location(self._to)[1] != process:
            self._close_listener()

    def _close_listener(self):
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass

    def abort(self):
        """Drop the connection now, either side (used when the run is torn down)."""
        if self.mode == 'recv':
            self.stop_recv()
            return
        state = self._state
        with self._cond:
            state['broken'] = True
            self._outbox.clear()
            state['bytes'] = 0
            self._cond.notify_all()
            _wake_writable(state)
            # read under the lock: the feeder publishes a new socket under it and then checks 'broken'
            sock = self._sock_holder[0]
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def interrupt_send(self):
        """The sending node was stopped on request (not finished): stop retrying to connect, and at
        process exit wait at most _INTERRUPT_GRACE for the feeder (the receiving host may be frozen)."""
        if self.mode != 'send':
            return
        with self._cond:
            self._state['interrupted'] = True
            self._cond.notify_all()

    # === sender ======================================================================================
    def ready_send(self):
        # called from Node.ready(), while the computers may still be forking: the feeder thread starts in
        # start_send() (Node.start) instead. A thread that connects (imports, OpenSSL, getaddrinfo) while
        # another computer forks can leave the child with a held lock (e.g. an import lock) and hang it.
        pass

    def start_send(self):
        if self.mode == 'send' and self._feeder_pid != os.getpid() and not self._given_up():
            self._start_feeder()

    def _given_up(self):
        """Broken or interrupted before this process started its feeder (e.g. a node stopped before it was
        started): there is nothing to deliver, and a new feeder would only try to reach a peer that may be gone."""
        return self._state['broken'] or self._state['interrupted']

    def _start_feeder(self):
        if self.peer is None:
            raise RuntimeError(f'{self}: no peer address set')
        self._feeder_pid = os.getpid()
        self._outbox = deque()
        self._cond = threading.Condition()
        self._state = _new_state()
        self._sock_holder = [None]
        args = (self._cond, self._outbox, self._state, self._sock_holder, self.peer, self._key, self._context,
                self._limits, str(self), self.peer_name)
        self._feeder = threading.Thread(target=_feed, args=args, name=f'Bridge_network feeder {self.bridge_id[:8]}',
                                        daemon=True)
        self._feeder.start()
        # at process exit (or when the bridge is collected): let the feeder send what is queued, then stop it,
        # and wait for it while it makes progress (see _finalize_join)
        util.Finalize(self, Bridge_network._finalize_stop, (self._cond, self._outbox), exitpriority=10)
        util.Finalize(self._feeder, Bridge_network._finalize_join,
                      (weakref.ref(self._feeder), self._state, self._limits.send_timeout), exitpriority=-5)

    @staticmethod
    def _finalize_stop(cond, outbox):
        with cond:
            outbox.append((_STOP, b''))
            cond.notify_all()

    @staticmethod
    def _finalize_join(feeder_ref, state, send_timeout):
        feeder = feeder_ref()
        if feeder is None:
            return
        # wait while the feeder still gets data out; give up once nothing moved for send_timeout
        start = time.monotonic()
        while feeder.is_alive():
            feeder.join(0.05)
            if state['broken']:
                return
            if state['interrupted'] and time.monotonic() - start > _INTERRUPT_GRACE:
                return
            if time.monotonic() - max(state['progress'], start) > send_timeout:
                logger.error('Bridge_network: receiver stopped reading, dropping unsent items at exit')
                return

    def _log_once(self, key, msg):
        logged = self._state['error_logged']
        if key not in logged:
            logged.add(key)
            logger.error(f'{self}: {msg}')

    # _from thread
    def congested(self):
        state = self._state
        return state['bytes'] >= self._limits.send_buffer and not state['broken']

    # _from thread
    async def wait_writable(self):
        """Return once the outbox drained to half of send_buffer (or the connection broke)."""
        state = self._state
        while self.congested():
            waiter = (asyncio.get_running_loop(), asyncio.Event())
            with self._cond:
                # re-check under the lock: the feeder may have drained in between
                if not self.congested():
                    break
                state['wakers'].add(waiter)
            try:
                await waiter[1].wait()
            finally:
                with self._cond:
                    state['wakers'].discard(waiter)

    def _send(self, entry):
        if self.mode != 'send':
            raise RuntimeError(f'{self}: put() on the receiving end')
        if self._feeder_pid != os.getpid():
            if self._given_up():
                return
            self._start_feeder()
        state = self._state
        if state['broken']:
            return
        if is_end_of_stream(entry):
            # never bounded: the end of the stream must always get through
            with self._cond:
                self._outbox.append((wire.END_OF_STREAM, b''))
                self._cond.notify_all()
            return
        try:
            payload = codec.encode(entry, allow_pickle=self._allow_pickle)
        except codec.EncodeError as err:
            self._log_once(('encode', type(entry[1])), f'dropping item that can not be sent: {err}')
            return
        size = len(payload)
        if size > self._limits.max_frame:
            self._log_once('size', f'dropping item of {size} bytes, larger than max_frame ({self._limits.max_frame}, '
                                   'LIVENODES_NET_MAX_FRAME)')
            return
        with self._cond:
            if state['bytes'] and state['bytes'] + size > _HARD_LIMIT_FACTOR * self._limits.send_buffer:
                state['dropped'] += 1
                self._log_once('full', f'{self.peer_name} reads slower than items are emitted and the outbox is full '
                                       f'({state["bytes"]} bytes): dropping items')
                return
            self._outbox.append((wire.DATA, payload))
            state['bytes'] += size
            self._cond.notify_all()

    # === receiver ====================================================================================
    def stop_recv(self):
        """The receiving node stopped: close the connection (the sender sees a broken pipe and stops).
        Safe from any thread, also after the node's event loop was closed."""
        self._recv_stopped = True
        self._close_listener()
        transport, self._transport = self._transport, None
        sock, self._raw_sock = self._raw_sock, None
        if sock is not None:
            # thread safe, and doesn't free the fd (the transport owns it): the sender notices right away
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if transport is not None:
            loop = self._loop
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not None and running is loop:
                transport.abort()
                return
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(transport.abort)
                    return
                except RuntimeError:
                    pass
        # no transport, or its loop is gone (it can't close the socket anymore)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _end_stream(self, error=None):
        if error:
            logger.error(f'{self}: {error}; ending the stream')
        self._eof = True
        if not self._eos_received and not self._end_of_stream and not any(map(is_end_of_stream, self._inbox)):
            self._eos_received = True
            self._inbox.append((None, END_OF_STREAM))
            self._inbox_sizes.append(0)
        self._wake()

    def _wake(self):
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def _buffered(self):
        return len(self._inbox) + len(self._read)

    def _pause_if_full(self):
        if not self._paused and (self._buffered() >= self._limits.recv_entries
                                 or self._buffered_bytes >= self._limits.recv_bytes):
            self._paused = True
            if self._transport is not None:
                self._transport.pause_reading()

    def _resume_if_drained(self):
        if self._paused and self._buffered() <= self._limits.recv_entries // 2 \
                and self._buffered_bytes <= self._limits.recv_bytes // 2:
            self._paused = False
            if self._transport is not None:
                self._transport.resume_reading()

    # called by the protocol (receiver loop)
    def _on_data(self, payload):
        try:
            ctr, item = codec.decode(payload, allow_pickle=self._allow_pickle)
        except (codec.DecodeError, ValueError, TypeError) as err:
            logger.error(f'{self}: could not decode item, dropping it: {err}')
            return
        if type(ctr) is not int:
            # counters are ints (the end of the stream is its own frame type, never a DATA frame)
            logger.error(f'{self}: dropping item with a {type(ctr).__name__} counter')
            return
        size = len(payload)
        self._inbox.append((ctr, item))
        self._inbox_sizes.append(size)
        self._buffered_bytes += size
        self._pause_if_full()
        self._wake()

    def _on_end_of_stream(self):
        self._eos_received = True
        self._inbox.append((None, END_OF_STREAM))
        self._inbox_sizes.append(0)
        self._eof = True
        self._wake()

    def _on_lost(self, exc, truncated):
        self._transport = None
        if self._eos_received or self._recv_stopped:
            return
        what = 'inside a frame' if truncated else 'before the end of the stream'
        self._end_stream(f'connection from {self.peer_name} lost {what} ({exc!r})')

    def _take(self):
        size = self._inbox_sizes.popleft() if self._inbox_sizes else 0
        ctr = super()._take()
        if size:
            # replaces an older entry with the same ctr, if any
            self._buffered_bytes -= self._read_sizes.get(ctr, 0)
            self._read_sizes[ctr] = size
        return ctr

    def discard_before(self, ctr):
        super().discard_before(ctr)
        sizes = self._read_sizes
        if sizes:
            read = self._read
            for key in [k for k in sizes if k not in read]:
                self._buffered_bytes -= sizes.pop(key)
        self._resume_if_drained()

    async def _accept(self):
        """Accept connections until one authenticates. Handshakes run concurrently (at most
        _MAX_PENDING_HANDSHAKES), so a stray or stalling connection can't hold up the sender."""
        loop = asyncio.get_running_loop()
        limits = self._limits
        deadline = time.monotonic() + limits.connect_timeout
        tls_ctx = auth.server_tls_context()
        won = loop.create_future()
        handshakes = set()
        accept_task = None

        async def _handshake(sock, addr):
            # the protocol claims `won` itself, at the moment it authenticates: only the first connection
            # to authenticate becomes the bridge's connection (forwards frames, reports its loss)
            protocol = _ReceiverProtocol(self, loop, won)
            protocol.sock = sock
            transport = None
            timeout = max(0.01, min(limits.handshake_timeout, deadline - time.monotonic()))
            holder = []

            async def _connect_and_auth():
                kwargs = dict(ssl=tls_ctx, ssl_handshake_timeout=timeout) if tls_ctx else {}
                tr, _ = await loop.connect_accepted_socket(lambda: protocol, sock, **kwargs)
                holder.append(tr)
                await asyncio.shield(protocol.authed)
            try:
                try:
                    await asyncio.wait_for(_connect_and_auth(), timeout)
                finally:
                    transport = holder[0] if holder else protocol.transport
            except asyncio.CancelledError:
                if not _is_winner(won, protocol):
                    _drop(transport, sock)
                raise
            except Exception as err:
                if _is_winner(won, protocol):
                    # authenticated (and won) just as the timeout hit: keep it
                    return
                # keep listening: a stray or hostile connection must not take the bridge down
                logger.warning(f'{self}: rejected connection from {addr[0]}: {err!r}')
                _drop(transport, sock)
                return
            if not _is_winner(won, protocol):
                _drop(transport, sock)

        try:
            while not won.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._listener is None:
                    self._close_listener()
                    self._end_stream(f'{self.peer_name} did not connect within {limits.connect_timeout}s')
                    return
                if accept_task is None and len(handshakes) < _MAX_PENDING_HANDSHAKES:
                    accept_task = asyncio.ensure_future(loop.sock_accept(self._listener))
                waiting = {won, *handshakes} | ({accept_task} if accept_task is not None else set())
                await asyncio.wait(waiting, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                handshakes = {t for t in handshakes if not t.done()}
                if accept_task is not None and accept_task.done():
                    task, accept_task = accept_task, None
                    try:
                        sock, addr = task.result()
                    except OSError as err:
                        self._close_listener()
                        self._end_stream(f'accept failed ({err!r})')
                        return
                    wire.configure_socket(sock)
                    handshakes.add(asyncio.ensure_future(_handshake(sock, addr)))
        except BaseException:
            # cancelled (the node stopped): a connection that won but is not taken over must not stay open
            if won.done() and not won.cancelled():
                won.result().transport.abort()
            elif not won.done():
                # no handshake still running in the finally below may win now
                won.cancel()
            raise
        finally:
            if accept_task is not None:
                accept_task.cancel()
            for task in handshakes:
                task.cancel()
            if handshakes or accept_task is not None:
                await asyncio.gather(*handshakes, *([accept_task] if accept_task else []), return_exceptions=True)
        protocol = won.result()
        transport, sock = protocol.transport, protocol.sock
        self._connected = True
        self._transport = transport
        self._raw_sock = sock
        self._loop = loop
        self._close_listener()
        if self._paused:
            transport.pause_reading()

    async def _fill_inbox(self):
        if self.mode != 'recv':
            raise RuntimeError(f'{self}: update() on the sending end')
        if not self._connected and not self._eof:
            await self._accept()
            if self._inbox:
                return
        if self._inbox:
            return
        loop = asyncio.get_running_loop()
        if self._eof:
            # nothing can arrive anymore: wait until cancelled (like any other idle bridge)
            await loop.create_future()
        self._resume_if_drained()
        waiter = loop.create_future()
        self._waiter = waiter
        try:
            if not self._inbox:
                await waiter
        finally:
            self._waiter = None


def _is_winner(won, protocol):
    return won.done() and not won.cancelled() and won.result() is protocol


def _drop(transport, sock):
    if transport is not None:
        transport.abort()
    else:
        try:
            sock.close()
        except OSError:
            pass


class _ReceiverProtocol(asyncio.Protocol):
    def __init__(self, bridge, loop, won):
        self.bridge = bridge
        self.won = won
        self.sock = None
        self.transport = None
        self.buf = bytearray()
        self.authed = loop.create_future()
        # the future may be left unawaited when the connection fails early: don't warn about it
        self.authed.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._authed = False
        self._nonce = None
        self._done = False

    def connection_made(self, transport):
        self.transport = transport
        self._nonce, challenge = auth.make_challenge()
        transport.write(wire.frame(wire.CHALLENGE, challenge))

    def data_received(self, data):
        if self._done:
            return
        buf = self.buf
        buf += data
        pos, n = 0, len(buf)
        bridge = self.bridge
        header = wire.HEADER
        try:
            while n - pos >= header.size:
                ftype, length = header.unpack_from(buf, pos)
                limit = bridge._limits.max_frame if self._authed else wire.PRE_AUTH_MAX_FRAME
                if length > limit:
                    raise wire.ProtocolError(f'{wire.FRAME_NAMES.get(ftype, ftype)} frame of {length} bytes '
                                             f'exceeds the limit of {limit}')
                start = pos + header.size
                if n - start < length:
                    break
                pos = start + length
                # a fresh bytearray per frame: decoded arrays are writable views into it
                payload = buf[start:pos]
                if not self._authed:
                    self._handshake(ftype, payload)
                elif ftype == wire.DATA:
                    bridge._on_data(payload)
                elif ftype == wire.END_OF_STREAM:
                    bridge._on_end_of_stream()
                    self._done = True
                    self.transport.close()
                    break
                elif ftype == wire.PING:
                    pass
                else:
                    raise wire.ProtocolError(f'unexpected {wire.FRAME_NAMES.get(ftype, ftype)} frame')
        except (wire.ProtocolError, auth.AuthError) as err:
            self._fail(err)
            return
        if pos:
            del buf[:pos]

    def _handshake(self, ftype, payload):
        if ftype != wire.AUTH:
            raise auth.AuthError(f'expected AUTH, got {wire.FRAME_NAMES.get(ftype, ftype)}')
        try:
            ok = auth.check_auth(self.bridge._key, self.bridge._context, self._nonce, payload)
        except auth.AuthError as err:
            self.transport.write(wire.frame(wire.ERROR, str(err).encode()))
            raise
        if self.won.done():
            # another connection authenticated first: this one never becomes the bridge's connection
            raise auth.AuthError('another connection authenticated first')
        self.won.set_result(self)
        self.transport.write(wire.frame(wire.AUTH_OK, ok))
        self._authed = True
        self.authed.set_result(True)

    def _fail(self, err):
        self._done = True
        if not self.authed.done():
            self.authed.set_exception(err)
        else:
            logger.error(f'{self.bridge}: protocol error from {self.bridge.peer_name}: {err}')
        self.transport.abort()

    def connection_lost(self, exc):
        if not self.authed.done():
            self.authed.set_exception(ConnectionError(f'closed during handshake ({exc!r})'))
            return
        if self._authed:
            self.bridge._on_lost(exc, truncated=bool(self.buf) and not self.bridge._eos_received)


def _new_state():
    # 'bytes': encoded bytes waiting in the outbox; 'wakers': (loop, asyncio.Event) of the tasks waiting in
    # wait_writable (guarded by the bridge's condition); 'progress': last time the feeder got data out
    # 'interrupted': the node was stopped on request (see interrupt_send)
    return {'broken': False, 'progress': time.monotonic(), 'error_logged': set(), 'bytes': 0, 'wakers': set(),
            'dropped': 0, 'interrupted': False}


def _wake_writable(state):
    """Wake every task waiting in wait_writable (caller holds the bridge's condition)."""
    wakers = list(state['wakers'])
    state['wakers'].clear()
    for loop, event in wakers:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            # the node's loop is closed already
            pass


def _feed(cond, outbox, state, sock_holder, peer, key, context, limits, name, peer_name):
    """Feeder thread (sending process): connect, authenticate, then write queued frames in batches."""
    sock = None
    low_water = limits.send_buffer // 2
    try:
        deadline = time.monotonic() + limits.connect_timeout
        tls_ctx = auth.client_tls_context()
        def _publish(raw):
            # abort() reads the socket under the same lock: either it sees this socket, or we see 'broken'
            with cond:
                sock_holder[0] = raw
                broken = state['broken'] or state['interrupted']
            if broken:
                try:
                    raw.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        while True:
            if state['broken'] or state['interrupted']:
                return
            try:
                # the receiver answers once its computer started (it accepts in its event loop): wait for
                # the challenge up to the connect deadline. The socket is published right away, so abort()
                # can interrupt a connect/handshake that hangs (a frozen host).
                timeout = max(limits.handshake_timeout, deadline - time.monotonic())
                sock = auth.connect(peer[0], peer[1], key, context, timeout, tls_ctx, on_socket=_publish,
                                    tcp_timeout=min(1.0, timeout))
                break
            except (auth.AuthError, ssl.SSLError):
                # wrong token / TLS setup: retrying won't help
                raise
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        sock_holder[0] = sock
        state['progress'] = time.monotonic()
        while True:
            parts, size, done = [], 0, False
            with cond:
                while not outbox and not state['broken']:
                    cond.wait()
                if state['broken']:
                    return
                while outbox and size < _BATCH_BYTES:
                    ftype, payload = outbox.popleft()
                    if ftype is _STOP:
                        done = True
                        break
                    parts.append(wire.HEADER.pack(ftype, len(payload)))
                    parts.append(payload)
                    size += len(payload)
                    if ftype == wire.END_OF_STREAM:
                        done = True
                        break
                # these bytes left the outbox
                state['bytes'] -= size
                if state['wakers'] and state['bytes'] <= low_water:
                    _wake_writable(state)
            if parts:
                wire.send_all(sock, b''.join(parts), limits.send_timeout)
                state['progress'] = time.monotonic()
            if done:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                return
    except Exception as err:
        if not state['broken']:
            state['broken'] = True
            if 'feeder' not in state['error_logged']:
                state['error_logged'].add('feeder')
                logger.error(f'{name}: connection to {peer_name} ({peer[0]}:{peer[1]}) broken, dropping further '
                             f'items: {err!r}')
        with cond:
            outbox.clear()
            state['bytes'] = 0
            cond.notify_all()
    finally:
        with cond:
            _wake_writable(state)
        sock_holder[0] = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
