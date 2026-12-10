"""Semantics around the per-message hot path: logging levels, the producer stop handshake, output
port lookups, and the benchmark graphs (ordering, multi-channel sync, fan-in) on every bridge type."""
import logging
import os
import sys
import threading
import time

import pytest

from livenodes import Graph
from tests.utils import Data, Quadratic, Save

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'benchmarks'))
import graphs as bench  # noqa: E402


def test_debug_logs_and_reports_only_when_enabled(caplog):
    node = Quadratic(name='Q')
    reports = []
    node.register_reporter(lambda **kw: reports.append(kw))
    logger = logging.getLogger('livenodes')
    old = logger.level
    try:
        logger.setLevel(logging.INFO)
        node.debug('hidden')
        assert reports == [] and 'hidden' not in caplog.text
        logger.setLevel(logging.DEBUG)
        with caplog.at_level(logging.DEBUG, logger='livenodes'):
            node.debug('shown', 1)
        assert reports == [{'log': 'shown 1'}]
        assert 'shown 1' in caplog.text and 'Q' in caplog.text
    finally:
        logger.setLevel(old)


def test_emit_unknown_port_before_ready_raises():
    data = Data(name="A", compute_on="")
    with pytest.raises(ValueError):
        data._emit_data(data=1, channel='nonexistantportname')


def test_producer_stop_on_loop_thread_does_not_block():
    """stop() runs on the node's loop thread, where waiting for the production loop can't succeed:
    it used to sit out a 1 s timeout at the end of every producer."""
    p = Data(name='A')
    p._loop_thread = threading.get_ident()
    t = time.perf_counter()
    p._onstop()
    assert time.perf_counter() - t < 0.5
    assert p.stop_event.is_set()


def test_producer_stop_from_other_thread_waits_for_finish():
    p = Data(name='A')
    p._loop_thread = -1  # not this thread
    threading.Timer(0.1, p.finished_event.set).start()
    t = time.perf_counter()
    p._onstop()
    assert 0.05 < time.perf_counter() - t < 0.9


@pytest.mark.parametrize("compute_on", ["", "1", "1:1"])
def test_small_graph_finishes_quickly(compute_on):
    """No fixed stalls left in start/finish/stop (producer wait, polling intervals)."""
    data = Data(name="A", compute_on=compute_on)
    quadratic = Quadratic(name="B", compute_on=compute_on)
    out = Save(name="C", compute_on=compute_on)
    quadratic.add_input(data, emit_port=data.ports_out.data, recv_port=quadratic.ports_in.data)
    out.add_input(quadratic, emit_port=quadratic.ports_out.data, recv_port=out.ports_in.data)
    g = Graph(start_node=data)
    g.start_all()
    t = time.perf_counter()
    g.join_all(timeout=30)
    took = time.perf_counter() - t
    g.stop_all()
    assert out.get_state_and_close() == [x**2 for x in range(10)]
    assert took < 0.9, took  # main needed > 1 s for this (1 s producer stall + polling)


@pytest.mark.parametrize("scenario", [s for s, (_, kw, _) in bench.SCENARIOS.items() if not kw.get('rate')])
def test_benchmark_graphs_deliver_everything_in_order(scenario):
    r = bench.run_scenario(scenario, n=60, timeout=60)
    assert r['ok'], r
