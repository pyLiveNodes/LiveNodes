import asyncio

from .bridge_stream import Bridge_stream

_DISPATCH_MAX = 1024


class Subscription:
    """Returned by subscribe(); cancel() stops the deliveries (same role as cancelling an update() task)."""

    def __init__(self, bridge):
        self._bridge = bridge

    def cancel(self):
        bridge, self._bridge = self._bridge, None
        if bridge is not None:
            bridge._subscriber = None
        return True

    def cancelled(self):
        return self._bridge is None


class Bridge_local(Bridge_stream):
    """Sender and receiver share one event loop (same computer): the sender appends straight to the
    receiver's inbox.

    Two ways to receive: ``await update()`` (the generic Bridge API), or ``subscribe(callback, loop)``,
    which calls ``callback(ctr)`` for every entry (``None`` at the end of stream) from a loop callback
    scheduled once per burst of puts. subscribe() spares the receiver a future and a task step per
    message, which is most of the per-hop cost of a light node."""

    # _build thread
    # TODO: this is a serious design flaw:
    # if __init__ is called in the _build / main thread, the queues etc are not only shared between the nodes using them, but also the _build thread
    # explicitly: if a local queue is created for two nodes inside of the same process computer (ie mp process) it is still shared between two processes (main and computer/worker)
    # however: we might be lucky as the main thread never uses it / keeps it.
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # _to thread: future the receiver awaits in update() while its inbox is empty (only the receiver sets it)
        self._waiter = None
        # _from thread: the last waiter we woke, so a burst of puts wakes it once
        self._woken = None
        # subscribe(): the receiver's callback and loop, and whether a dispatch is scheduled
        self._subscriber = None
        self._dispatch_soon = None
        self._dispatch_scheduled = False

    def __getstate__(self):
        state = super().__getstate__()
        state.update(_waiter=None, _woken=None, _subscriber=None, _dispatch_soon=None, _dispatch_scheduled=False)
        return state

    # _build thread
    @staticmethod
    def can_handle(_from, _to, _data_type=None):
        # can handle same process, and same thread, with cost 1 (shared mem would be faster, but otherwise this is quite good)
        return _from == _to, 1

    # _from thread
    def _send(self, entry):
        self._inbox.append(entry)
        # Read the receiver's state only after appending (see _fill_inbox and _dispatch for the other half)
        if self._subscriber is not None:
            if not self._dispatch_scheduled:
                self._dispatch_scheduled = True
                self._dispatch_soon(self._dispatch)
            return
        # The sender never writes _waiter (in the thread bridge that could clobber a newer waiter and
        # lose its wakeup); it remembers what it woke instead.
        waiter = self._waiter
        if waiter is not None and waiter is not self._woken:
            self._woken = waiter
            self._schedule(waiter.get_loop(), _resolve, waiter)

    # _from thread: run fn(*args) on the receiver's loop
    def _schedule(self, loop, fn, *args):
        loop.call_soon(fn, *args)

    # _to thread: callable that schedules fn() on the receiver's loop from the sender's thread
    def _make_dispatch_soon(self, loop):
        return loop.call_soon

    # _to thread
    async def _fill_inbox(self):
        waiter = asyncio.get_running_loop().create_future()
        # publish the waiter, then check again: an entry appended before the sender could see the
        # waiter is caught by the re-check, one appended after it wakes the waiter
        self._waiter = waiter
        try:
            if not self._inbox:
                await waiter
        finally:
            self._waiter = None

    # _to thread
    def subscribe(self, callback, loop):
        """Deliver entries by calling ``callback(ctr)`` on ``loop`` (the receiver's loop) instead of
        update(). Must not be mixed with update() on the same bridge."""
        self._dispatch_soon = self._make_dispatch_soon(loop)
        self._subscriber = callback
        subscription = Subscription(self)
        if self._inbox and not self._dispatch_scheduled:
            self._dispatch_scheduled = True
            loop.call_soon(self._dispatch)
        return subscription

    # _to thread
    def _dispatch(self):
        # Clear the flag before draining: a put that lands after the drain finds it cleared and
        # schedules the next dispatch.
        self._dispatch_scheduled = False
        inbox = self._inbox
        try:
            # At most _DISPATCH_MAX entries per loop turn, so a sender that keeps the inbox full (another
            # thread) can't keep the receiving loop from running its other callbacks.
            for _ in range(_DISPATCH_MAX):
                if not inbox:
                    return
                callback = self._subscriber
                if callback is None:
                    return
                callback(self._take())
        finally:
            # also when a callback raised: what is left (and the end of stream) must still be delivered
            if inbox and not self._dispatch_scheduled and self._subscriber is not None:
                self._dispatch_scheduled = True
                asyncio.get_running_loop().call_soon(self._dispatch)


def _resolve(waiter):
    if not waiter.done():
        waiter.set_result(None)
