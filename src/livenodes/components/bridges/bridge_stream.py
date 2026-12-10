import asyncio
from collections import deque

from .bridge_abstract import Bridge

# Sent through the transport by close(). Transports are FIFO, so once the receiver has taken the marker
# it has taken every item put before it. (A plain string so it survives pickling across processes.)
END_OF_STREAM = "__livenodes_bridge_end_of_stream__"

# update() yields to the event loop after this many entries handed out in a row, so a bridge that always
# has data ready can't keep the receiving loop from running other nodes, bridges and the stop request
_UPDATE_BUDGET = 128


def is_end_of_stream(entry):
    ctr, item = entry
    return ctr is None and type(item) is str and item == END_OF_STREAM


class Bridge_stream(Bridge):
    """Base for bridges that carry an ordered stream of (ctr, item) entries, ended by a marker.

    The receiving side is shared here, a subclass only provides the transport:

    - ``_send(entry)``: sender side, append one entry. Must never block the sender's event loop.
      Nothing is sent after the end-of-stream marker (put() after close() is dropped).
    - ``await _fill_inbox()``: receiver side, return once at least one entry was appended to
      ``self._inbox`` (a deque the transport may also append to directly).

    Semantics, the same for every subclass:
    - ``update()`` hands out one entry per call, in send order; it returns the ctr, and returns ``None``
      once when it takes the end-of-stream marker (the node then retries ctrs that were waiting for
      this input, as it no longer counts as required).
    - ``closed()`` is True once the marker was taken, ``empty()`` once every taken item was processed
      (discarded), ``onclose()`` resolves when both hold. It is driven by those two events, no polling.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # _to thread: entries received but not yet handed out by update()
        self._inbox = deque()
        # _to thread: set once the end-of-stream marker was handed out
        self._end_of_stream = False
        # _to thread: wakes onclose() (created lazily in the receiver's loop)
        self._changed = None
        # _to thread: keys of _read in arrival order, and whether that order is ascending (it is unless
        # the sender emits out-of-order ctrs). Lets discard_before() drop from the front instead of
        # scanning all of _read, which matters when this input runs far ahead of a sibling input.
        self._read_order = deque()
        self._read_ascending = True
        # _to thread: entries handed out by update() since it last yielded
        self._update_streak = 0
        # _from thread
        self._close_sent = False

    def __getstate__(self):
        # loop-bound receiver state can't be pickled (spawn start method); it is created lazily
        state = self.__dict__.copy()
        state['_changed'] = None
        return state

    # --- transport (subclasses) ------------------------------------------------------------------
    # _from thread
    def _send(self, entry):
        raise NotImplementedError()

    # _to thread
    async def _fill_inbox(self):
        raise NotImplementedError()

    # --- sender side ----------------------------------------------------------------------------
    # _computer thread
    def ready_send(self):
        pass

    # _computer thread
    def ready_recv(self):
        pass

    # _from thread
    def put(self, ctr, item):
        if self._close_sent:
            # nothing may follow the end-of-stream marker (the receiver may be finishing already)
            self.debug('Dropping item put after close')
            return
        self._send((ctr, item))

    # _from thread
    def close(self):
        # idempotent and never blocks
        if not self._close_sent:
            self._close_sent = True
            self._send((None, END_OF_STREAM))

    # --- receiver side --------------------------------------------------------------------------
    # _to thread
    def closed(self):
        return self._end_of_stream

    # _to thread
    def empty(self):
        # once closed() holds every item before the marker has been taken; only unprocessed ones remain
        return not self._read and not self._inbox

    # _to thread (called by _should_process)
    def closed_and_empty(self):
        return self._end_of_stream and not self._read

    def _notify_changed(self):
        if self._changed is not None:
            self._changed.set()

    # _to thread
    async def onclose(self):
        while not self.closed_and_empty():
            if self._changed is None:
                self._changed = asyncio.Event()
            self._changed.clear()
            if self.closed_and_empty():
                break
            await self._changed.wait()
        self.debug('Closed and empty -- telling multiprocessing data storage')

    # _to thread
    async def update(self):
        inbox = self._inbox
        self._update_streak += 1
        if self._update_streak >= _UPDATE_BUDGET:
            self._update_streak = 0
            await asyncio.sleep(0)
        # (no reset when waiting for data below: a transport may refill without ever suspending)
        while not inbox:
            await self._fill_inbox()
        return self._take()

    # _to thread
    def _take(self):
        """Hand out the next inbox entry (the inbox must not be empty): the ctr, or None at the end of stream."""
        entry = self._inbox.popleft()
        if is_end_of_stream(entry):
            self._end_of_stream = True
            self._notify_changed()
            # None tells the node that an input closed: items waiting for this input may be
            # processable now (it no longer counts as required).
            return None
        itm_ctr, item = entry
        if self._read_ascending:
            order = self._read_order
            try:
                out_of_order = itm_ctr is None or (order and itm_ctr < order[-1])
            except TypeError:
                # ctrs that don't compare: no order to rely on
                out_of_order = True
            if out_of_order:
                # discard_before() scans _read until it is empty again
                self._read_ascending = False
                order.clear()
            else:
                order.append(itm_ctr)
        self._read[itm_ctr] = item
        return itm_ctr

    # _to thread
    def discard_before(self, ctr):
        read, order = self._read, self._read_order
        if self._read_ascending:
            while order and order[0] <= ctr:
                read.pop(order.popleft(), None)
        else:
            super().discard_before(ctr)
            if not read:
                self._read_ascending = True
        if self._end_of_stream and not read:
            self._notify_changed()
