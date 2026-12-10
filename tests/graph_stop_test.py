"""Interrupting running graphs (Graph.stop_all() while producers still produce) on every computer
type, and error handling inside process()."""
import logging
import multiprocessing as mp
import threading
import time

import numpy as np
import pytest

from livenodes import Graph, Node, Producer, Ports_collection
from livenodes.components.port import Port
from tests.utils import Ports_simple, Ports_none, Save, Data


def assert_children_exit(timeout=15):
    """Every computer process must exit on its own (a leftover one would hang the interpreter exit)."""
    deadline = time.monotonic() + timeout
    for p in mp.active_children():
        p.join(max(0.0, deadline - time.monotonic()))
    alive = mp.active_children()
    for p in alive:
        p.kill()
        p.join()
    assert not alive, f'computer processes did not exit: {alive}'


class Endless(Producer):
    ports_in = Ports_none()
    ports_out = Ports_simple()

    def _run(self):
        i = 0
        while True:
            yield self.ret(data=i)
            i += 1


class Count(Node):
    ports_in = Ports_simple()
    ports_out = Ports_none()

    def __init__(self, name='Count', **kwargs):
        super().__init__(name, **kwargs)
        self.count = mp.Value('q', 0)

    def process(self, data, **kwargs):
        self.count.value += 1


@pytest.mark.parametrize("locs", [("", ""), ("1", "2"), ("1:1", "2:1")], ids=["local", "threads", "processes"])
def test_stop_all_interrupts_running_graph(locs):
    src = Endless(name='Src', compute_on=locs[0])
    sink = Count(name='Sink', compute_on=locs[1])
    sink.add_input(src, emit_port=src.ports_out.data, recv_port=sink.ports_in.data)
    g = Graph(start_node=src)
    g.start_all(start_timeout=10, stop_timeout=10, close_timeout=10)
    deadline = time.monotonic() + 10
    while sink.count.value < 100 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sink.count.value >= 100
    t = time.perf_counter()
    g.stop_all()
    assert time.perf_counter() - t < 8
    assert_children_exit()


class Port_Array(Port):
    example_values = [np.zeros(1)]

    @classmethod
    def check_value(cls, value):
        return isinstance(value, np.ndarray), None


class Ports_array(Ports_collection):
    data: Port_Array = Port_Array("Data")


class Endless_Big(Producer):
    """Produces far faster than the sink takes, with items bigger than the pipe buffer (64 KB)."""
    ports_in = Ports_none()
    ports_out = Ports_array()

    def _run(self):
        while True:
            yield self.ret(data=np.zeros(20_000))  # 160 KB


class Slow_Count(Node):
    ports_in = Ports_array()
    ports_out = Ports_none()

    def __init__(self, name='Slow_Count', delay=0.005, **kwargs):
        super().__init__(name, **kwargs)
        self.count = mp.Value('q', 0)
        self.delay = delay

    def process(self, data, **kwargs):
        time.sleep(self.delay)
        self.count.value += 1


def test_stop_all_with_full_pipe_lets_every_process_exit():
    """The sender's pipe is full and its feeder has a backlog when the graph is stopped: neither the
    sender process nor the receiver may hang at exit waiting to deliver it."""
    src = Endless_Big(name='Src', compute_on='2:1')
    sink = Slow_Count(name='Sink', compute_on='1:1')
    sink.add_input(src, emit_port=src.ports_out.data, recv_port=sink.ports_in.data)
    g = Graph(start_node=src)
    g.start_all(start_timeout=10, stop_timeout=10, close_timeout=10)
    deadline = time.monotonic() + 10
    while sink.count.value < 20 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sink.count.value >= 20
    t = time.perf_counter()
    g.stop_all()
    assert time.perf_counter() - t < 8
    assert_children_exit(timeout=10)


class Failing(Node):
    ports_in = Ports_simple()
    ports_out = Ports_simple()

    def process(self, data, **kwargs):
        if data == 3:
            raise ValueError('process failed on purpose')
        return self.ret(data=data)


@pytest.mark.parametrize("should_time", [False, True])
def test_error_in_process_is_logged_and_processing_continues(caplog, should_time):
    caplog.set_level(logging.ERROR)
    data = Data(name='A')
    fail = Failing(name='F', should_time=should_time)
    out = Save(name='S')
    fail.add_input(data, emit_port=data.ports_out.data, recv_port=fail.ports_in.data)
    out.add_input(fail, emit_port=fail.ports_out.data, recv_port=out.ports_in.data)
    g = Graph(start_node=data)
    g.start_all()
    g.join_all()
    g.stop_all()
    assert out.get_state_and_close() == [0, 1, 2, 4, 5, 6, 7, 8, 9]
    assert 'process failed on purpose' in caplog.text


def _feeder_threads():
    return [t for t in threading.enumerate() if t.name.startswith('Bridge_process feeder')]


def test_stop_all_unblocks_a_main_process_sender():
    """The sender runs in the main process (a thread computer) with a full pipe when the graph is
    stopped: once the receiver's process is gone its feeder must not stay blocked (the main process may
    live on and run further graphs, e.g. LN-Studio)."""
    before = set(_feeder_threads())
    src = Endless_Big(name='Src', compute_on='1')
    sink = Slow_Count(name='Sink', compute_on='2:1')
    sink.add_input(src, emit_port=src.ports_out.data, recv_port=sink.ports_in.data)
    g = Graph(start_node=src)
    g.start_all(start_timeout=10, stop_timeout=10, close_timeout=10)
    deadline = time.monotonic() + 10
    while sink.count.value < 20 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sink.count.value >= 20
    t = time.monotonic()
    g.stop_all()
    # same bound as the other stop tests (the previous head took 12.5 s here)
    assert time.monotonic() - t < 8
    assert_children_exit(timeout=10)
    deadline = t + 8
    while set(_feeder_threads()) - before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not set(_feeder_threads()) - before, 'feeder still blocked after the receiver process exited'


class Big_Burst(Producer):
    """A finite burst of big items, much faster than the sink takes them."""
    ports_in = Ports_none()
    ports_out = Ports_array()

    def __init__(self, name='Big_Burst', n=40, **kwargs):
        super().__init__(name, **kwargs)
        self.n = n

    def _run(self):
        for i in range(self.n):
            yield self.ret(data=np.full(20_000, float(i)))


def test_slow_receiver_gets_everything_after_the_sender_finished():
    """The sender process finishes long before the slow receiver: it must wait at exit until every item
    is delivered (no data loss, like multiprocessing.Queue)."""
    src = Big_Burst(name='Src', n=40, compute_on='2:1')
    sink = Slow_Count(name='Sink', compute_on='1:1', delay=0.03)
    sink.add_input(src, emit_port=src.ports_out.data, recv_port=sink.ports_in.data)
    g = Graph(start_node=src)
    g.start_all(start_timeout=10, stop_timeout=10, close_timeout=10)
    g.join_all(timeout=30)
    g.stop_all()
    assert sink.count.value == 40
    assert_children_exit(timeout=10)


class Slow_Count_Failing_Stop(Slow_Count):
    def _onbeforestop(self):
        raise RuntimeError('_onbeforestop failed on purpose')


def test_failing_onbeforestop_still_releases_inputs():
    """The receiver runs in the main process and its _onbeforestop() raises while the sender's pipe is
    full: the receiver must still release its inputs, or the sender process waits forever at exit to
    deliver what is left."""
    src = Endless_Big(name='Src', compute_on='2:1')
    sink = Slow_Count_Failing_Stop(name='Sink', compute_on='1')
    sink.add_input(src, emit_port=src.ports_out.data, recv_port=sink.ports_in.data)
    g = Graph(start_node=src)
    g.start_all(start_timeout=10, stop_timeout=10, close_timeout=10)
    deadline = time.monotonic() + 10
    while sink.count.value < 20 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sink.count.value >= 20
    g.stop_all()
    assert_children_exit(timeout=10)
