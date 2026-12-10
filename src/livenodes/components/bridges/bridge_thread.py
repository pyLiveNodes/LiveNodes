from livenodes.components.computer import parse_location

from .bridge_local import Bridge_local


class Bridge_thread(Bridge_local):
    """Sender and receiver run in different threads of one process. collections.deque appends and
    pops are thread safe, so the sender appends straight to the receiver's inbox; it only wakes the
    receiver's loop (call_soon_threadsafe) when the receiver is idle (waiting in update(), or no
    dispatch scheduled for subscribe()), so a busy receiver costs no cross-thread wakeups and an idle
    one is woken immediately instead of polling."""

    # _build thread
    @staticmethod
    def can_handle(_from, _to, _data_type=None):
        # can handle same process, and same thread, with cost 1 (shared mem would be faster, but otherwise this is quite good)
        from_host, from_process, from_thread = parse_location(_from)
        to_host, to_process, to_thread = parse_location(_to)
        return from_host == to_host and from_process == to_process, 4

    # _from thread
    def _schedule(self, loop, fn, *args):
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            # the receiver's loop is closed already: nobody is listening anymore
            pass

    # _to thread
    def _make_dispatch_soon(self, loop):
        def dispatch_soon(fn):
            self._schedule(loop, fn)
        return dispatch_soon
