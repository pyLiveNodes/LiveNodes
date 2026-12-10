import asyncio
import io
import logging
import os
import pickle
import queue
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
# the receiver reads at most this many messages per wakeup before letting its event loop run others
_READ_MESSAGES = 16

_STOP = object()  # tells the feeder thread to exit (put by the exit/GC finalizer)

logger = logging.getLogger('livenodes')


def _feed(outbox, writer, name):
    """Feeder thread (sender process): pickles queued entries and writes them in batches.

    Runs in its own thread like multiprocessing.Queue's feeder, so put() and close() never block the
    node's event loop, even when the receiver's pipe is full (two processes sending to each other
    while both close must not deadlock).

    A batch is one pipe message holding consecutive, independent pickles (one per entry, memo cleared
    in between, so every entry unpickles to its own objects, exactly as when sent alone through
    multiprocessing.Queue). A burst of entries thus costs one write here and one read (and one event
    loop wakeup) on the receiving side instead of one each per entry.

    Exits after sending the end-of-stream marker (or on _STOP / when the receiver is gone)."""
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
            pos = buf.tell()
            try:
                pickler.dump(entry)
                count += 1
            except Exception as err:
                # an entry that can't be pickled is dropped (like multiprocessing.Queue does)
                buf.seek(pos)
                buf.truncate()
                logger.error(f'{name}: could not pickle item, dropping it: {err!r}')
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
        if done:
            return
        if entry is None:
            entry = get()


class Bridge_process(Bridge_stream):
    """Sender and receiver live in different processes on one host.

    Transport: a one-way pipe. The sender queues entries for a feeder thread that pickles and writes
    them in batches (see _feed). The receiver waits for the pipe with loop.add_reader and reads every
    complete message at once, no polling sleeps."""

    # _build thread
    # TODO: this is a serious design flaw:
    # if __init__ is called in the _build / main thread, the queues etc are not only shared between the nodes using them, but also the _build thread
    # explicitly: if a local queue is created for two nodes inside of the same process computer (ie mp process) it is still shared between two processes (main and computer/worker)
    # however: we might be lucky as the main thread never uses it / keeps it.
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # created before the computers fork, so both ends are inherited by both processes
        self._reader, self._writer = mp.Pipe(duplex=False)
        # _from process: feeder state, created lazily by the process that sends (see _start_feeder)
        self._outbox = None
        self._feeder = None
        self._feeder_pid = None
        # shared with the exit-time finalizer (which must not reference the bridge itself)
        self._join_feeder = [True]
        # _to thread: every writer end is closed, nothing can arrive anymore
        self._eof = False

    def __getstate__(self):
        # spawn start method: feeder state belongs to the process that created it
        state = super().__getstate__()
        state.update(_outbox=None, _feeder=None, _feeder_pid=None)
        return state

    @staticmethod
    def can_handle(_from, _to, _data_type=None):
        # can handle same process, and same thread, with cost 1 (shared mem would be faster, but otherwise this is quite good)
        from_host, from_process, from_thread = parse_location(_from)
        to_host, to_process, to_thread = parse_location(_to)
        return from_host == to_host, 5

    # --- sender side ----------------------------------------------------------------------------
    def _start_feeder(self):
        self._outbox = queue.SimpleQueue()
        self._feeder_pid = os.getpid()
        # the thread gets no reference to the bridge, so the GC finalizer below can run
        self._feeder = threading.Thread(target=_feed, args=(self._outbox, self._writer, str(self)),
                                        name=f'Bridge_process feeder {id(self)}', daemon=True)
        self._feeder.start()
        # Like multiprocessing.Queue: at process exit, let the feeder send what is queued and join it, so
        # no item is lost (cancel_join_thread() opts out). Collecting the bridge only tells the feeder to
        # stop. The join hangs off the thread object (alive threads are never collected), not the bridge:
        # on GC weakref callbacks run newest first, so a join attached to the bridge would wait for a
        # stop item that is only sent after it.
        util.Finalize(self, Bridge_process._finalize_stop, (self._outbox,), exitpriority=10)
        util.Finalize(self._feeder, Bridge_process._finalize_join, (weakref.ref(self._feeder), self._join_feeder),
                      exitpriority=-5)

    @staticmethod
    def _finalize_stop(outbox):
        outbox.put(_STOP)

    @staticmethod
    def _finalize_join(feeder_ref, join_feeder):
        feeder = feeder_ref()
        if feeder is not None and join_feeder[0] and feeder.is_alive():
            feeder.join()

    def cancel_join_thread(self):
        """Don't wait for unsent items at process exit (e.g. when the receiver is known to be gone)."""
        self._join_feeder[0] = False

    # _from thread
    def _send(self, entry):
        if self._feeder_pid != os.getpid():
            self._start_feeder()
        self._outbox.put(entry)

    # --- receiver side --------------------------------------------------------------------------
    def _read_available(self):
        """Move complete messages waiting in the pipe into the inbox (at most _READ_MESSAGES)."""
        if self._eof:
            return
        reader, inbox = self._reader, self._inbox
        try:
            for _ in range(_READ_MESSAGES):
                if not reader.poll():
                    return
                blob = reader.recv_bytes()
                buf = io.BytesIO(blob)
                end = len(blob)
                while buf.tell() < end:
                    # independent pickles (see _feed): a fresh Unpickler for each
                    inbox.append(pickle.load(buf))
        except EOFError:
            # every writer end is closed: nothing will come anymore. Count it as the end of stream
            # (unless the marker came already) and never poll the closed pipe again.
            self._eof = True
            if not self._end_of_stream and not any(map(is_end_of_stream, inbox)):
                inbox.append((None, END_OF_STREAM))

    # _to thread
    async def _fill_inbox(self):
        self._read_available()
        if self._inbox:
            # data was waiting already: still yield once, so a sender that keeps the pipe full can't
            # keep this loop from running other bridges, nodes and the stop request
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        if self._eof:
            # nothing can arrive anymore: wait until cancelled (like any other idle bridge)
            await loop.create_future()
        waiter = loop.create_future()

        def on_readable():
            if not waiter.done():
                waiter.set_result(None)

        fd = self._reader.fileno()
        try:
            loop.add_reader(fd, on_readable)
        except NotImplementedError:
            # event loop without add_reader (e.g. Proactor on Windows): poll instead
            while not self._reader.poll():
                await asyncio.sleep(0.001)
            self._read_available()
            return
        try:
            await waiter
        finally:
            loop.remove_reader(fd)
        self._read_available()
