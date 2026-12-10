import asyncio
import io
import logging
import os
import pickle
import queue
import struct
import sys
import threading
import weakref
import multiprocessing as mp
from multiprocessing import util
from multiprocessing.reduction import ForkingPickler

from livenodes.components.computer import parse_location

from .bridge_stream import Bridge_stream, END_OF_STREAM, is_end_of_stream

# kept for compatibility, the marker now lives in bridge_stream
_END_OF_STREAM = END_OF_STREAM

# A batch (one pipe message) holds at most this many entries / roughly this many pickled bytes. The
# feeder only batches what is already queued, it never waits for more, so batching adds no latency.
_BATCH_ENTRIES = 512
_BATCH_BYTES = 1 << 20
# Inside a batch every entry is its own pickle, preceded by its length
_LENGTH = struct.Struct('<Q')
_LENGTH_PLACEHOLDER = bytes(_LENGTH.size)
# the receiver decodes at most this many entries per call before handing them out (the rest of a
# batch stays pending), so one big batch can't keep its event loop busy for long
_READ_ENTRIES = 256
# At process exit the sender waits for its feeder to deliver what is queued (like multiprocessing.Queue),
# but stops waiting once the receiver stopped, or when nothing could be sent for this many seconds
# (receiver alive but not reading, e.g. it hangs)
_EXIT_STALL_TIMEOUT = 30.0
_EXIT_POLL = 0.05
# with a selector event loop on Windows add_reader() would accept the pipe handle and select() fails
_USE_ADD_READER = sys.platform != 'win32'

_STOP = object()  # tells the feeder thread to exit (put by the exit/GC finalizer)

logger = logging.getLogger('livenodes')


def _feed(outbox, writer, name, progress):
    """Feeder thread (sender process): pickles queued entries and writes them in batches.

    Runs in its own thread like multiprocessing.Queue's feeder, so put() and close() never block the
    node's event loop, even when the receiver's pipe is full (two processes sending to each other
    while both close must not deadlock).

    A batch is one pipe message holding consecutive, independent pickles (one per entry, each with its
    length in front, memo cleared in between, so every entry unpickles to its own objects, exactly as
    when sent alone through multiprocessing.Queue, and one entry that fails to unpickle doesn't take
    the others with it). A burst of entries thus costs one write here and one read (and one event loop
    wakeup) on the receiving side instead of one each per entry.

    Exits after sending the end-of-stream marker (or on _STOP / when the receiver is gone) and closes
    its end of the pipe."""
    try:
        _feed_batches(outbox, writer, name, progress)
    finally:
        try:
            writer.close()
        except OSError:
            pass


def _feed_batches(outbox, writer, name, progress):
    get, get_nowait = outbox.get, outbox.get_nowait
    entry = get()
    while True:
        buf = io.BytesIO()
        pickler = ForkingPickler(buf, pickle.HIGHEST_PROTOCOL)
        count, done = 0, False
        while True:
            if entry is _STOP:
                done = True
                break
            start = buf.tell()
            buf.write(_LENGTH_PLACEHOLDER)
            try:
                pickler.dump(entry)
            except Exception as err:
                # an entry that can't be pickled is dropped (like multiprocessing.Queue does)
                buf.seek(start)
                buf.truncate()
                logger.error(f'{name}: could not pickle item, dropping it: {err!r}')
                pickler = ForkingPickler(buf, pickle.HIGHEST_PROTOCOL)
            else:
                end = buf.tell()
                buf.seek(start)
                buf.write(_LENGTH.pack(end - start - _LENGTH.size))
                buf.seek(end)
                count += 1
                pickler.clear_memo()
            if is_end_of_stream(entry):
                done = True
                break
            if count >= _BATCH_ENTRIES or buf.tell() >= _BATCH_BYTES:
                entry = None
                break
            try:
                entry = get_nowait()
            except queue.Empty:
                entry = None
                break
        if count:
            try:
                writer.send_bytes(buf.getbuffer())
            except OSError as err:
                # receiver gone (e.g. BrokenPipeError): nothing more can be sent
                logger.error(f'{name}: could not send, receiver gone: {err!r}')
                return
            progress[0] += 1
        if done:
            return
        if entry is None:
            entry = get()


class Bridge_process(Bridge_stream):
    """Sender and receiver live in different processes on one host.

    Transport: a one-way pipe. The sender queues entries for a feeder thread that pickles and writes
    them in batches (see _feed). The receiver waits for the pipe with loop.add_reader and decodes what
    arrived, no polling sleeps."""

    # _build thread
    # TODO: this is a serious design flaw:
    # if __init__ is called in the _build / main thread, the queues etc are not only shared between the nodes using them, but also the _build thread
    # explicitly: if a local queue is created for two nodes inside of the same process computer (ie mp process) it is still shared between two processes (main and computer/worker)
    # however: we might be lucky as the main thread never uses it / keeps it.
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # created before the computers fork, so both ends are inherited by every process (a sender or
        # receiver in a forked computer process drops the end it doesn't use, see ready_send / ready_recv)
        self._reader, self._writer = mp.Pipe(duplex=False)
        self._creator_pid = os.getpid()
        # shared memory flag, set by the receiver once it stopped reading (see stop_recv)
        self._recv_stopped = mp.RawValue('b', 0)
        # _from process: feeder state, created lazily by the process that sends (see _start_feeder)
        self._outbox = None
        self._feeder = None
        self._feeder_pid = None
        # shared with the feeder / the exit-time finalizer (which must not reference the bridge itself)
        self._join_feeder = [True]
        self._progress = [0]
        # _to thread: every writer end is closed, nothing can arrive anymore
        self._eof = False
        # _to thread: the part of a batch not decoded yet (memoryview, offset)
        self._pending = None
        self._pending_offset = 0

    def __getstate__(self):
        # spawn start method: feeder state belongs to the process that created it
        state = super().__getstate__()
        state.update(_outbox=None, _feeder=None, _feeder_pid=None, _pending=None, _pending_offset=0)
        return state

    @staticmethod
    def can_handle(_from, _to, _data_type=None):
        # can handle same process, and same thread, with cost 1 (shared mem would be faster, but otherwise this is quite good)
        from_host, from_process, from_thread = parse_location(_from)
        to_host, to_process, to_thread = parse_location(_to)
        return from_host == to_host, 5

    def _may_close_unused_end(self):
        # Only in a computer process forked after the bridge was made, and only when the other end lives
        # in another process. The creating process keeps both ends: it may still fork the computer
        # process that needs the other one.
        if self._from is None or self._to is None or os.getpid() == self._creator_pid:
            return False
        return parse_location(self._from)[:2] != parse_location(self._to)[:2]

    # _computer thread (sender process)
    def ready_send(self):
        # the sender never reads: drop this process' copy of the read end
        if self._may_close_unused_end():
            self._reader.close()

    # _computer thread (receiver process)
    def ready_recv(self):
        # the receiver never writes: drop this process' copy of the write end
        if self._may_close_unused_end():
            self._writer.close()

    # --- sender side ----------------------------------------------------------------------------
    def _start_feeder(self):
        self._outbox = queue.SimpleQueue()
        self._feeder_pid = os.getpid()
        # the thread gets no reference to the bridge, so the GC finalizer below can run
        self._feeder = threading.Thread(target=_feed, args=(self._outbox, self._writer, str(self), self._progress),
                                        name=f'Bridge_process feeder {id(self)}', daemon=True)
        self._feeder.start()
        # Like multiprocessing.Queue: at process exit, let the feeder send what is queued and join it, so
        # no item is lost (cancel_join_thread() opts out; the wait ends early once the receiver stopped
        # or nothing could be sent for _EXIT_STALL_TIMEOUT). Collecting the bridge only tells the feeder
        # to stop. The join hangs off the thread object (alive threads are never collected), not the
        # bridge: on GC weakref callbacks run newest first, so a join attached to the bridge would wait
        # for a stop item that is only sent after it.
        util.Finalize(self, Bridge_process._finalize_stop, (self._outbox,), exitpriority=10)
        util.Finalize(self._feeder, Bridge_process._finalize_join,
                      (weakref.ref(self._feeder), self._join_feeder, self._recv_stopped, self._progress),
                      exitpriority=-5)

    @staticmethod
    def _finalize_stop(outbox):
        outbox.put(_STOP)

    @staticmethod
    def _finalize_join(feeder_ref, join_feeder, recv_stopped, progress):
        feeder = feeder_ref()
        if feeder is None or not join_feeder[0]:
            return
        last, stalled = progress[0], 0.0
        while True:
            feeder.join(_EXIT_POLL)
            if not feeder.is_alive():
                return
            if recv_stopped.value:
                # nobody reads anymore: what is left can't be delivered
                return
            if progress[0] != last:
                last, stalled = progress[0], 0.0
                continue
            stalled += _EXIT_POLL
            if stalled >= _EXIT_STALL_TIMEOUT:
                logger.warning(f'Bridge_process: receiver took nothing for {_EXIT_STALL_TIMEOUT}s, '
                               'exiting without delivering the remaining items')
                return

    def cancel_join_thread(self):
        """Don't wait for unsent items at process exit (e.g. when the receiver is known to be gone)."""
        self._join_feeder[0] = False

    # _from thread
    def _send(self, entry):
        if self._feeder_pid != os.getpid():
            self._start_feeder()
        self._outbox.put(entry)

    # --- receiver side --------------------------------------------------------------------------
    # _to thread: the receiving node stopped (finished or interrupted), it reads nothing anymore
    def stop_recv(self):
        self._recv_stopped.value = 1

    def _read_available(self):
        """Decode entries waiting in the pipe into the inbox (at most _READ_ENTRIES per call)."""
        if self._eof:
            return
        reader, inbox = self._reader, self._inbox
        budget = _READ_ENTRIES
        try:
            while budget > 0:
                blob, offset = self._pending, self._pending_offset
                if blob is None:
                    if not reader.poll():
                        return
                    blob, offset = memoryview(reader.recv_bytes()), 0
                end = len(blob)
                while offset < end and budget > 0:
                    (size,) = _LENGTH.unpack_from(blob, offset)
                    start = offset + _LENGTH.size
                    offset = start + size
                    budget -= 1
                    try:
                        # independent pickles (see _feed): each one on its own
                        inbox.append(pickle.loads(blob[start:offset]))
                    except Exception as err:
                        # like an entry the sender couldn't pickle: log and drop only this one
                        logger.error(f'{self}: could not unpickle item, dropping it: {err!r}')
                if offset < end:
                    self._pending, self._pending_offset = blob, offset
                else:
                    self._pending, self._pending_offset = None, 0
        except (EOFError, OSError) as err:
            # EOFError: every writer end is closed, nothing will come anymore. OSError: the pipe broke
            # (e.g. the sender died in the middle of a message). Either way count it as the end of
            # stream (unless the marker came already) and never poll the pipe again.
            if not isinstance(err, EOFError):
                logger.error(f'{self}: pipe broke, ending the stream: {err!r}')
            self._eof = True
            self._pending = None
            if not self._end_of_stream and not any(map(is_end_of_stream, inbox)):
                inbox.append((None, END_OF_STREAM))

    # _to thread
    async def _fill_inbox(self):
        # returning right away when data was waiting is fine: update() yields to the event loop regularly
        self._read_available()
        if self._inbox:
            return
        loop = asyncio.get_running_loop()
        if self._eof:
            # nothing can arrive anymore: wait until cancelled (like any other idle bridge)
            await loop.create_future()
        if not _USE_ADD_READER:
            await self._poll_pipe()
            return
        waiter = loop.create_future()

        def on_readable():
            if not waiter.done():
                waiter.set_result(None)

        fd = self._reader.fileno()
        try:
            loop.add_reader(fd, on_readable)
        except NotImplementedError:
            # event loop without add_reader
            await self._poll_pipe()
            return
        try:
            await waiter
        finally:
            loop.remove_reader(fd)
        self._read_available()

    async def _poll_pipe(self):
        try:
            while not self._reader.poll():
                await asyncio.sleep(0.001)
        except (EOFError, OSError):
            pass
        self._read_available()
