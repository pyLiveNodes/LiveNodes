"""Receiver semantics shared by the built-in bridges (Bridge_stream): order, end of stream, onclose,
discard_before, plus the transport specifics (thread wakeups, subscribe(), process batching)."""
import asyncio
import multiprocessing as mp
import random
import struct
import threading
import time

import numpy as np
import pytest

from livenodes.components.bridges import Bridge_local, Bridge_thread, Bridge_process


def drain(bridge, timeout=10):
    """Read through update() like a node until closed_and_empty(); returns [(ctr, item)] and the
    number of None (end of stream) returns."""

    async def run():
        got, nones = [], 0

        async def reader():
            nonlocal nones
            while True:
                ctr = await bridge.update()
                if ctr is None:
                    nones += 1
                    continue
                found, value = bridge.get(ctr)
                assert found
                got.append((ctr, value))
                bridge.discard_before(ctr)

        task = asyncio.ensure_future(reader())
        await asyncio.wait_for(bridge.onclose(), timeout)
        assert bridge.closed_and_empty()
        # update() must not return None again (nor spin): give the reader a chance to misbehave
        await asyncio.sleep(0.05)
        assert not task.done(), task
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return got, nones

    return asyncio.run(run())


@pytest.mark.parametrize("cls", [Bridge_local, Bridge_thread, Bridge_process])
def test_order_end_of_stream_and_onclose(cls):
    bridge = cls()
    items = list(range(300))
    for i in items:
        bridge.put(i, i * 2)
    bridge.close()
    bridge.close()  # idempotent
    got, nones = drain(bridge)
    assert got == [(i, i * 2) for i in items]
    assert nones == 1


def test_onclose_waits_for_unprocessed_items():
    async def run():
        bridge = Bridge_local()
        bridge.put(0, 'a')
        bridge.close()
        assert await bridge.update() == 0
        assert await bridge.update() is None  # end of stream taken ...
        assert bridge.closed() and not bridge.closed_and_empty()  # ... but ctr 0 is not processed yet
        waiter = asyncio.ensure_future(bridge.onclose())
        await asyncio.sleep(0.01)
        assert not waiter.done()
        bridge.discard_before(0)
        await asyncio.wait_for(waiter, 1)
        assert bridge.closed_and_empty()

    asyncio.run(run())


def test_discard_before_out_of_order_ctrs():
    async def run():
        bridge = Bridge_local()
        for ctr in [5, 3, 8, 1]:
            bridge.put(ctr, ctr)
        for _ in range(4):
            await bridge.update()
        bridge.discard_before(3)
        assert sorted(bridge._read) == [5, 8]
        bridge.discard_before(8)
        assert bridge._read == {}
        # back to ascending input after the out-of-order run
        bridge.put(9, 9)
        bridge.put(10, 10)
        await bridge.update()
        await bridge.update()
        bridge.discard_before(9)
        assert list(bridge._read) == [10]

    asyncio.run(run())


def test_discard_before_keeps_later_ctrs_of_a_fast_input():
    async def run():
        bridge = Bridge_local()
        for ctr in range(1000):
            bridge.put(ctr, ctr)
        for _ in range(1000):
            await bridge.update()
        for ctr in range(0, 1000, 7):
            bridge.discard_before(ctr)
            assert bridge.get(ctr) == (False, None)
            if ctr + 1 < 1000:
                assert bridge.get(ctr + 1) == (True, ctr + 1)

    asyncio.run(run())


@pytest.mark.parametrize("use_subscribe", [False, True])
def test_thread_bridge_wakes_receiver_without_losing_items(use_subscribe):
    """Sender thread with random pauses (so the receiver keeps going idle and is woken), receiver via
    update() or subscribe(). Every item must arrive, in order, and nothing may hang."""
    bridge = Bridge_thread()
    n = 3000
    rng = random.Random(1)
    pauses = [rng.random() < 0.05 for _ in range(n)]

    def send():
        for i in range(n):
            if pauses[i]:
                time.sleep(0.0005)
            bridge.put(i, i)
        bridge.close()

    async def run():
        got = []
        done = asyncio.get_running_loop().create_future()
        if use_subscribe:

            def on_input(ctr):
                if ctr is None:
                    done.set_result(True)
                    return
                got.append(bridge.get(ctr)[1])
                bridge.discard_before(ctr)

            sub = bridge.subscribe(on_input, asyncio.get_running_loop())
        else:

            async def reader():
                while True:
                    ctr = await bridge.update()
                    if ctr is None:
                        done.set_result(True)
                        return
                    got.append(bridge.get(ctr)[1])
                    bridge.discard_before(ctr)

            task = asyncio.ensure_future(reader())
        sender = threading.Thread(target=send)
        sender.start()
        await asyncio.wait_for(done, 20)
        await asyncio.wait_for(bridge.onclose(), 5)
        sender.join()
        if use_subscribe:
            sub.cancel()
        return got

    assert asyncio.run(run()) == list(range(n))


def test_subscribe_delivers_in_order_and_cancel_stops():
    async def run():
        loop = asyncio.get_running_loop()
        bridge = Bridge_local()
        bridge.put(0, 'early')  # before subscribing: delivered once subscribed
        got = []
        sub = bridge.subscribe(got.append, loop)
        for i in range(1, 5):
            bridge.put(i, i)
        assert got == []  # delivered from the loop, not synchronously from put()
        await asyncio.sleep(0)
        assert got == [0, 1, 2, 3, 4]
        sub.cancel()
        assert sub.cancelled()
        bridge.put(5, 5)
        await asyncio.sleep(0)
        assert got == [0, 1, 2, 3, 4]

    asyncio.run(run())


def _send_process(bridge, items):
    for ctr, item in enumerate(items):
        bridge.put(ctr, item)
    bridge.close()


def _send_reused_buffer(bridge, n):
    buf = np.zeros(3)
    for ctr in range(n):
        buf[:] = ctr
        bridge.put(ctr, buf)  # same object every time (racy by design: the value may be a later one)
    bridge.close()


def test_process_bridge_many_small_items_in_order():
    bridge = Bridge_process()
    items = [np.full((1, 8), float(i)) for i in range(5000)]
    sender = mp.get_context('fork').Process(target=_send_process, args=(bridge, items))
    sender.start()
    try:
        got, nones = drain(bridge, timeout=30)
        assert [c for c, _ in got] == list(range(5000))
        assert all(np.array_equal(v, items[c]) for c, v in got)
        assert nones == 1
        sender.join(5)
        assert sender.exitcode == 0
    finally:
        if sender.is_alive():
            sender.terminate()


def test_process_bridge_reused_object_arrives_as_separate_objects():
    """Entries are independent pickles (also within a batch): an object put twice arrives as two objects."""
    bridge = Bridge_process()
    sender = mp.get_context('fork').Process(target=_send_reused_buffer, args=(bridge, 200))
    sender.start()
    try:
        got, _ = drain(bridge, timeout=30)
        assert [c for c, _ in got] == list(range(200))
        values = [v for _, v in got]
        assert len({id(v) for v in values}) == len(values)
        sender.join(5)
    finally:
        if sender.is_alive():
            sender.terminate()


def test_process_bridge_unpicklable_item_is_dropped_others_arrive():
    bridge = Bridge_process()
    items = [1, 2, threading.Lock(), 4, 5]
    sender = mp.get_context('fork').Process(target=_send_process, args=(bridge, items))
    sender.start()
    try:
        got, nones = drain(bridge, timeout=30)
        assert got == [(0, 1), (1, 2), (3, 4), (4, 5)]
        assert nones == 1
        sender.join(5)
        assert sender.exitcode == 0
    finally:
        if sender.is_alive():
            sender.terminate()


def test_process_bridge_drops_put_after_close():
    bridge = Bridge_process()
    bridge.put(0, 'a')
    bridge.close()
    bridge.put(1, 'late')
    got, nones = drain(bridge)
    assert got == [(0, 'a')] and nones == 1


def test_process_bridge_eof_counts_as_end_of_stream_once():
    """All writer ends closed without a marker (e.g. the sender died): one None, then update()
    blocks instead of spinning on the closed pipe."""

    async def run():
        bridge = Bridge_process()
        bridge._writer.close()
        assert await asyncio.wait_for(bridge.update(), 1) is None
        assert bridge.closed_and_empty()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(bridge.update(), 0.1)

    asyncio.run(run())


@pytest.mark.parametrize("cls", [Bridge_local, Bridge_thread])
def test_put_after_close_is_dropped(cls):
    bridge = cls()
    bridge.put(0, 'a')
    bridge.close()
    bridge.put(1, 'late')
    got, nones = drain(bridge)
    assert got == [(0, 'a')] and nones == 1


def test_process_bridge_collected_without_close_does_not_hang():
    """Dropping a bridge whose feeder runs (put() without close()) must not block the collecting
    thread: the feeder is told to stop, the exit-time join is not triggered by GC."""
    import gc

    def drop():
        bridge = Bridge_process()
        bridge.put(0, 'x')
        feeder = bridge._feeder
        time.sleep(0.2)  # let the feeder send the item and block waiting for the next one
        del bridge
        gc.collect()
        return feeder

    result = {}
    t = threading.Thread(target=lambda: result.setdefault('feeder', drop()), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "collecting the bridge blocked"
    result['feeder'].join(5)
    assert not result['feeder'].is_alive()


def _fail_on_load():
    raise ValueError('cannot be rebuilt on the receiving side')


class _BreaksOnReceive:
    """Pickles fine, fails to unpickle."""

    def __reduce__(self):
        return (_fail_on_load, ())


def test_process_bridge_entry_failing_to_unpickle_drops_only_itself():
    """One batch (one pipe message) holding a bad entry between good ones and the end of stream: only
    the bad entry is lost."""
    import queue as queue_mod
    from livenodes.components.bridges import bridge_process

    bridge = Bridge_process()
    outbox = queue_mod.SimpleQueue()
    for entry in [(0, 'a'), (1, _BreaksOnReceive()), (2, 'c'), (None, bridge_process.END_OF_STREAM)]:
        outbox.put(entry)
    # run the feeder synchronously: it batches everything queued into one message and exits after the marker
    bridge_process._feed(outbox, bridge._writer, 'test')
    got, nones = drain(bridge)
    assert got == [(0, 'a'), (2, 'c')] and nones == 1


def test_process_bridge_broken_pipe_counts_as_end_of_stream():
    """recv_bytes() raising OSError (sender died in the middle of a message) ends the stream once."""

    class Broken:
        def poll(self, *args):
            return True

        def recv_bytes(self):
            raise OSError('got end of file during message')

        def fileno(self):
            raise AssertionError('must not wait on a broken pipe')

    async def run():
        bridge = Bridge_process()
        bridge._reader = Broken()
        assert await asyncio.wait_for(bridge.update(), 1) is None
        assert bridge.closed_and_empty()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(bridge.update(), 0.1)

    asyncio.run(run())


def test_process_bridge_decodes_big_batches_in_parts():
    """A batch larger than _READ_ENTRIES is handed out in parts (the rest stays pending), in order."""
    import queue as queue_mod
    from livenodes.components.bridges import bridge_process

    n = bridge_process._READ_ENTRIES * 2 + 10
    bridge = Bridge_process()
    outbox = queue_mod.SimpleQueue()
    for i in range(n):
        outbox.put((i, i))
    outbox.put((None, bridge_process.END_OF_STREAM))
    bridge_process._feed(outbox, bridge._writer, 'test')
    bridge._read_available()
    assert len(bridge._inbox) == bridge_process._READ_ENTRIES
    assert bridge._pending is not None
    got, nones = drain(bridge)
    assert got == [(i, i) for i in range(n)] and nones == 1


def _release_and_report(bridge, process, out):
    from livenodes.components.bridges import release_unused_pipe_ends
    release_unused_pipe_ends(process)  # every Bridge_process this (forked) process inherited
    out.put((bridge._reader.closed, bridge._writer.closed))


@pytest.mark.parametrize("locs, process, expected", [
    (('2:1', '1:1'), '2', (True, False)),   # sender: drops the read end
    (('2:1', '1:1'), '1', (False, True)),   # receiver: drops the write end
    (('2:1', '1:1'), '3', (True, True)),    # sibling computer: drops both
    (('2:1', '1:1'), '', (True, True)),     # main process, not involved: drops both
    (('2:1', '1'), '', (False, True)),      # main process, receiver on one of its threads
    (('1:1', '1:2'), '1', (False, False)),  # both ends in one process: keeps both
])
def test_release_unused_pipe_ends(locs, process, expected):
    bridge = Bridge_process(_from=locs[0], _to=locs[1])
    out = mp.get_context('fork').SimpleQueue()
    p = mp.get_context('fork').Process(target=_release_and_report, args=(bridge, process, out))
    p.start()
    assert out.get() == expected
    p.join(5)
    # the parent's ends are untouched by what the child did
    assert not bridge._reader.closed and not bridge._writer.closed


def test_release_unused_pipe_ends_skips_bridges_without_locations():
    from livenodes.components.bridges import release_unused_pipe_ends
    bridge = Bridge_process()
    release_unused_pipe_ends('', [bridge])
    assert not bridge._reader.closed and not bridge._writer.closed


def _blocked_feeder_bridge():
    """A bridge whose feeder is stuck: more queued than the pipe holds, and nobody reads."""
    bridge = Bridge_process()
    for i in range(8):
        bridge.put(i, np.zeros(20_000))  # 160 KB each, the pipe holds 64 KB
    time.sleep(0.2)
    assert bridge._feeder.is_alive()
    return bridge


def _exit_join(bridge):
    Bridge_process._finalize_join(lambda: bridge._feeder, bridge._join_feeder, bridge._recv_stopped)


def test_process_bridge_exit_join_ends_once_receiver_stopped():
    bridge = _blocked_feeder_bridge()
    bridge.stop_recv()  # what the receiving node does when it stops (in its own process)
    t = time.monotonic()
    _exit_join(bridge)
    assert time.monotonic() - t < 1
    bridge.cancel_join_thread()


def test_process_bridge_exit_join_waits_for_a_slow_live_receiver():
    """No timeout: a receiver that is alive and hasn't stopped gets everything, however slow."""
    bridge = _blocked_feeder_bridge()
    bridge.close()
    joiner = threading.Thread(target=_exit_join, args=(bridge,), daemon=True)
    joiner.start()
    joiner.join(0.5)
    assert joiner.is_alive()  # still delivering
    got, nones = drain(bridge)  # the receiver finally reads
    assert [c for c, _ in got] == list(range(8)) and nones == 1
    joiner.join(5)
    assert not joiner.is_alive()


def test_process_bridge_exit_join_ends_when_receiver_is_gone():
    """Once the last read end is closed (the receiver process died, every other process released its
    copy), the feeder's write fails and the join ends."""
    bridge = _blocked_feeder_bridge()
    bridge._reader.close()
    t = time.monotonic()
    _exit_join(bridge)
    assert time.monotonic() - t < 2
    assert not bridge._feeder.is_alive()


def test_update_yields_to_the_loop_while_data_keeps_coming():
    """A bridge that always has data ready must not keep its receiver from letting other tasks run."""
    from livenodes.components.bridges import bridge_stream

    async def run():
        bridge = Bridge_local()
        n = bridge_stream._UPDATE_BUDGET * 4
        for i in range(n):
            bridge.put(i, i)
        ran_at = []

        async def other():
            ran_at.append(len(taken))

        taken = []
        asyncio.ensure_future(other())
        for _ in range(n):
            taken.append(await bridge.update())
        assert taken == list(range(n))
        assert ran_at and ran_at[0] < n

    asyncio.run(run())


def test_dispatch_keeps_delivering_after_a_callback_raised():
    async def run():
        loop = asyncio.get_running_loop()
        errors = []
        loop.set_exception_handler(lambda l, ctx: errors.append(ctx.get('exception')))
        bridge = Bridge_local()
        got = []

        def on_input(ctr):
            got.append(ctr)
            if ctr == 0:
                raise RuntimeError('callback failed')

        bridge.subscribe(on_input, loop)
        for i in range(3):
            bridge.put(i, i)
        bridge.close()
        for _ in range(5):
            await asyncio.sleep(0)
        assert got == [0, 1, 2, None]
        assert len(errors) == 1 and isinstance(errors[0], RuntimeError)

    asyncio.run(run())


def test_incomparable_ctrs_fall_back_to_scanning():
    async def run():
        bridge = Bridge_local()
        bridge.put('a', 1)
        bridge.put(2, 2)  # comparing 2 with 'a' raises TypeError: _take falls back to scanning instead
        assert await bridge.update() == 'a'
        assert await bridge.update() == 2
        assert not bridge._read_ascending
        assert set(bridge._read) == {'a', 2}

    asyncio.run(run())


def test_update_yields_with_small_synchronous_refills():
    """The process transport refills the inbox without suspending when data is waiting (a few entries
    per batch for big items): update() must still yield regularly, or siblings starve."""
    from livenodes.components.bridges import bridge_stream

    async def run():
        bridge = Bridge_process()
        ctr = iter(range(10**9))

        def refill():  # always 5 new entries waiting, like batches of 160 KB items
            bridge._inbox.extend((c, c) for c in [next(ctr) for _ in range(5)])

        bridge._read_available = refill
        ran = []

        async def sibling():
            ran.append(True)

        asyncio.ensure_future(sibling())
        for _ in range(bridge_stream._UPDATE_BUDGET * 2):
            await bridge.update()
            if ran:
                break
        assert ran, 'update() never yielded to the event loop'

    asyncio.run(run())


def test_process_bridge_batch_of_dropped_entries_still_delivers_end_of_stream():
    """A whole read budget of entries failing to unpickle, then the end of stream in the same batch,
    and nothing else coming: the rest of the batch must still be decoded."""
    import queue as queue_mod
    from livenodes.components.bridges import bridge_process

    bridge = Bridge_process()
    outbox = queue_mod.SimpleQueue()
    for i in range(bridge_process._READ_ENTRIES):
        outbox.put((i, _BreaksOnReceive()))
    outbox.put((bridge_process._READ_ENTRIES, 'last'))
    outbox.put((None, bridge_process.END_OF_STREAM))
    bridge_process._feed(outbox, bridge._writer, 'test')
    got, nones = drain(bridge)
    assert got == [(bridge_process._READ_ENTRIES, 'last')] and nones == 1


@pytest.mark.parametrize("blob", [b'\x01\x02', struct.pack('<Q', 100) + b'abc'], ids=['length', 'entry'])
def test_process_bridge_truncated_frame_ends_the_stream(blob):
    async def run():
        bridge = Bridge_process()
        bridge._writer.send_bytes(blob)
        assert await asyncio.wait_for(bridge.update(), 1) is None
        assert bridge.closed_and_empty() and bridge._pending is None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(bridge.update(), 0.1)

    asyncio.run(run())
