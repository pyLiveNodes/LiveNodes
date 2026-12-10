import asyncio
import io
import os
import pickle
import queue
import threading
import multiprocessing as mp
from multiprocessing import util
from multiprocessing.reduction import ForkingPickler

from livenodes.components.computer import parse_location

from .bridge_stream import Bridge_stream, END_OF_STREAM

# kept for compatibility, the marker now lives in bridge_stream
_END_OF_STREAM = END_OF_STREAM

# A batch (one pipe message) holds at most this many entries / roughly this many pickled bytes. The
# feeder only batches what is already queued, it never waits for more, so batching adds no latency.
_BATCH_ENTRIES = 512
_BATCH_BYTES = 1 << 20

_STOP = object()  # tells the feeder thread to exit (after everything queued before it was sent)


def _feed(outbox, writer, on_error):
    """Feeder thread (sender process): pickles queued entries and writes them in batches.

    Runs in its own thread like multiprocessing.Queue's feeder, so put() and close() never block the
    node's event loop, even when the receiver's pipe is full (two processes sending to each other
    while both close must not deadlock).

    A batch is one pipe message holding consecutive pickles written by one Pickler, read back by one
    Unpickler. The memo is kept across the entries of a batch, so module globals, dtypes etc. are
    written once per batch instead of once per entry (more than halves pickling and unpickling time of
    small numpy arrays). To keep entries independent like before, an item object that is put again
    (e.g. a reused buffer) starts a new batch, so it arrives as two objects, not one shared object.
    A burst of entries thus costs one write here and one read on the receiving side."""
    get, get_nowait = outbox.get, outbox.get_nowait
    entry = get()
    while True:
        buf = io.BytesIO()
        pickler = ForkingPickler(buf, pickle.HIGHEST_PROTOCOL)
        count, stop = 0, entry is _STOP
        item_ids = set()
        while not stop:
            item_id = id(entry[1])
            if item_id in item_ids:
                break  # same object again: send it in the next batch (entry is kept)
            pos = buf.tell()
            try:
                pickler.dump(entry)
            except Exception as err:
                # an entry that can't be pickled is dropped (like multiprocessing.Queue does); the
                # pickler's memo may be out of step with what was written, so the batch ends here
                buf.seek(pos)
                buf.truncate()
                on_error(err)
                entry = None
                break
            item_ids.add(item_id)
            count += 1
            if count >= _BATCH_ENTRIES or buf.tell() >= _BATCH_BYTES:
                entry = None
                break
            try:
                entry = get_nowait()
            except queue.Empty:
                entry = None
                break
            stop = entry is _STOP
        if count:
            try:
                writer.send_bytes(buf.getbuffer())
            except OSError as err:
                # receiver gone (e.g. BrokenPipeError): nothing more can be sent
                on_error(err)
                return
        if stop:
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

    def __getstate__(self):
        # spawn start method: feeder state belongs to the process that created it
        state = self.__dict__.copy()
        state.update(_outbox=None, _feeder=None, _feeder_pid=None, _changed=None)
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
        self._feeder = threading.Thread(target=_feed, args=(self._outbox, self._writer, self._feeder_error),
                                        name=f'Bridge_process feeder {id(self)}', daemon=True)
        self._feeder.start()
        # Like multiprocessing.Queue: at process exit (or once the bridge is collected), let the feeder
        # send what is queued and join it, so no item is lost. cancel_join_thread() opts out.
        util.Finalize(self, Bridge_process._finalize_stop, (self._outbox,), exitpriority=10)
        util.Finalize(self, Bridge_process._finalize_join, (self._feeder, self._join_feeder), exitpriority=-5)

    @staticmethod
    def _finalize_stop(outbox):
        outbox.put(_STOP)

    @staticmethod
    def _finalize_join(feeder, join_feeder):
        if join_feeder[0] and feeder.is_alive():
            feeder.join()

    def _feeder_error(self, err):
        self.error(f'Could not send through process bridge: {err!r}')

    def cancel_join_thread(self):
        """Don't wait for unsent items at process exit (e.g. when the receiver is known to be gone)."""
        self._join_feeder[0] = False

    # _from thread
    def _send(self, entry):
        if self._feeder_pid != os.getpid():
            self._start_feeder()
        self._outbox.put(entry)

    # _from thread
    def put(self, ctr, item):
        if self._close_sent:
            # the feeder exits after the end-of-stream marker: nothing can follow it
            self.debug('Dropping item put after close')
            return
        self._send((ctr, item))

    # _from thread
    def close(self):
        if not self._close_sent:
            super().close()
            # the feeder exits once it sent everything up to here, including the marker
            self._outbox.put(_STOP)

    # --- receiver side --------------------------------------------------------------------------
    def _read_available(self):
        """Move every complete message waiting in the pipe into the inbox. Returns False on EOF."""
        reader, inbox = self._reader, self._inbox
        try:
            while reader.poll():
                blob = reader.recv_bytes()
                buf = io.BytesIO(blob)
                # one Unpickler per batch: its memo matches the one Pickler that wrote it (see _feed)
                load = pickle.Unpickler(buf).load
                end = len(blob)
                while buf.tell() < end:
                    inbox.append(load())
        except EOFError:
            # every writer is closed: nothing will come anymore
            inbox.append((None, END_OF_STREAM))
            return False
        return True

    # _to thread
    async def _fill_inbox(self):
        if not self._read_available() or self._inbox:
            return
        loop = asyncio.get_running_loop()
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
