"""Integration tests: graphs spread over several host processes on localhost.

Each host is a real `livenodes host` subprocess (own process group, so a test can kill it with its
sessions); discovery goes through a private registry directory."""
import logging
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from livenodes import Graph
from livenodes.distributed import DistributedError, RemoteHostLost, discover
from livenodes.distributed.placement import PlacementError

import _dist_nodes as dn

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = 'integration-test-token'


class Host:
    def __init__(self, name, registry, token=TOKEN, extra_env=None, args=()):
        env = dict(os.environ, LIVENODES_TOKEN=token, LIVENODES_HOST_REGISTRY=str(registry),
                   PYTHONPATH=os.pathsep.join([HERE, os.environ.get('PYTHONPATH', '')]),
                   LIVENODES_NET_HEARTBEAT_TIMEOUT='3', MPLBACKEND='Agg', **(extra_env or {}))
        self.name = name
        self.proc = subprocess.Popen([sys.executable, '-m', 'livenodes.cli', 'host', '--port', '0', '--name', name,
                                      '--import', '_dist_nodes', *args], env=env, start_new_session=True,
                                     stdout=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while not os.path.exists(os.path.join(registry, f'{name}-{self.proc.pid}.json')):
            if self.proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f'host {name} did not start')
            time.sleep(0.05)

    def kill(self):
        """The host machine disappears: the daemon and its sessions die at once."""
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait(10)

    def freeze(self):
        """The host goes silent without closing its connections (power loss, cable pulled)."""
        os.killpg(self.proc.pid, signal.SIGSTOP)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.kill()


@pytest.fixture(scope='module')
def registry(tmp_path_factory):
    return tmp_path_factory.mktemp('host-registry')


@pytest.fixture(scope='module')
def hosts(registry):
    started = [Host('h1', registry), Host('h2', registry)]
    yield {h.name: h for h in started}
    for h in started:
        h.stop()


@pytest.fixture(autouse=True)
def coordinator_env(monkeypatch, registry):
    monkeypatch.setenv('LIVENODES_TOKEN', TOKEN)
    monkeypatch.setenv('LIVENODES_HOST_REGISTRY', str(registry))
    monkeypatch.setenv('LIVENODES_NET_HEARTBEAT_TIMEOUT', '3')
    monkeypatch.delenv('LIVENODES_HOSTS', raising=False)


CFG = dict(lan=False)


def _run(graph, timeout=60, **cfg):
    graph.start_all(distributed=dict(CFG, **cfg))
    try:
        graph.join_all(timeout=timeout)
        finished = graph.is_finished()
    finally:
        graph.stop_all()
    return finished


def test_discover_reports_capabilities(hosts):
    found = {h.name: h for h in discover(timeout=0.2, lan=False)}
    assert {'h1', 'h2'} <= set(found)
    caps = found['h1'].caps
    assert caps['cpu_count'] >= 1 and caps['python'] and caps['livenodes']
    assert 'dist_square' in caps['nodes'] and 'display' in caps


def test_graph_across_two_hosts_with_display_forwarding(hosts, caplog):
    counter = dn.Dist_counter(name='Count', n=50, compute_on='h1@')
    square = dn.Dist_square(name='Square', compute_on='h2@1:1')
    square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
    collect = dn.Dist_collect(name='Collect', compute_on='local@')
    collect.add_input(square, emit_port=square.ports_out.data, recv_port=collect.ports_in.data)
    # a view computed on h2: its drawing must reach this (the starting) machine
    view = dn.Dist_draw(name='View', compute_on='h2@')
    view.add_input(square, emit_port=square.ports_out.data, recv_port=view.ports_in.data)
    fail = dn.Dist_fail_at(name='Fail', at=3, compute_on='h1@')
    fail.add_input(counter, emit_port=counter.ports_out.data, recv_port=fail.ports_in.data)

    graph = Graph(start_node=counter)
    with caplog.at_level(logging.INFO, logger='livenodes'):
        assert _run(graph)
    assert graph.placement == {'Count [Dist_counter]': 'h1', 'Square [Dist_square]': 'h2',
                               'Collect [Dist_collect]': 'local', 'View [Dist_draw]': 'h2',
                               'Fail [Dist_fail_at]': 'h1'}
    assert collect.results() == [i * i for i in range(50)]
    # display data arrived here (written into this machine's copy of the view, which a GUI reads)
    state = view.get_current_state()
    assert state.get('value') == 49 * 49 and state.get('pid') != os.getpid()
    # errors and logs of remote nodes show up on the starting machine
    assert any('[h1]' in r.getMessage() and 'dist test failure at 3' in r.getMessage() for r in caplog.records)
    assert graph.errors == []


def test_automatic_placement_uses_hosts(hosts):
    counter = dn.Dist_counter(name='Count', n=30)
    square = dn.Dist_square(name='Square', compute_on='5:1')
    square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
    collect = dn.Dist_collect(name='Collect', compute_on='local@')
    collect.add_input(square, emit_port=square.ports_out.data, recv_port=collect.ports_in.data)
    graph = Graph(start_node=counter)
    assert _run(graph, local_compute=False)
    assert graph.placement['Count [Dist_counter]'] in ('h1', 'h2')
    assert graph.placement['Square [Dist_square]'] in ('h1', 'h2')
    assert collect.results() == [i * i for i in range(30)]


def test_missing_node_class_is_a_clear_error(hosts):
    from utils import Quadratic, Data  # registered in this process only, not on the hosts
    data = Data(name='Data', compute_on='h1@')
    graph = Graph(start_node=data)
    with pytest.raises(PlacementError, match="'h1'.*node class 'data'"):
        graph.start_all(distributed=CFG)


def test_pinned_host_not_found(hosts):
    counter = dn.Dist_counter(name='Count', n=3, compute_on='nowhere@')
    with pytest.raises(PlacementError, match="'nowhere' was not found"):
        Graph(start_node=counter).start_all(distributed=CFG)


def test_host_pin_without_distributed_fails_fast():
    counter = dn.Dist_counter(name='Count', n=3, compute_on='h1@')
    with pytest.raises(ValueError, match='distributed=True'):
        Graph(start_node=counter).start_all()


def test_wrong_token_is_rejected(registry, monkeypatch, caplog):
    other = Host('wrongtoken', registry, token='a-different-token')
    try:
        with caplog.at_level(logging.WARNING, logger='livenodes'):
            names = {h.name for h in discover(timeout=0.2, lan=False)}
        assert 'wrongtoken' not in names
        assert any('wrongtoken' in r.getMessage() and 'authentication failed' in r.getMessage() for r in caplog.records)
        counter = dn.Dist_counter(name='Count', n=3, compute_on='wrongtoken@')
        with pytest.raises(PlacementError, match="'wrongtoken' is not usable: authentication failed"):
            Graph(start_node=counter).start_all(distributed=CFG)
    finally:
        other.stop()


@pytest.mark.parametrize('how', ['kill', 'freeze'])
def test_host_lost_mid_run_fails_clearly_without_hang(registry, how):
    doomed = Host('doomed', registry)
    try:
        counter = dn.Dist_counter(name='Endless', n=-1, delay=0.005, compute_on='doomed@')
        collect = dn.Dist_collect(name='Collect', compute_on='local@')
        collect.add_input(counter, emit_port=counter.ports_out.data, recv_port=collect.ports_in.data)
        graph = Graph(start_node=counter)

        def kill_when_data_flows():
            if collect.got_one.wait(30):
                time.sleep(0.2)
                getattr(doomed, how)()
        killer = threading.Thread(target=kill_when_data_flows, daemon=True)
        killer.start()
        start = time.monotonic()
        with pytest.raises(RemoteHostLost, match='doomed'):
            graph.run_in_script(timeout=60, distributed=CFG)
        elapsed = time.monotonic() - start
        killer.join(5)
        assert elapsed < 30, f'took {elapsed:.1f}s'
        assert len(collect.results()) > 0
        assert graph.errors and 'doomed' in graph.errors[0]
    finally:
        doomed.kill()


def test_remote_render(registry, tmp_path):
    display_host = Host('screen', registry, extra_env={'DISPLAY': ':fake'})
    try:
        marker = tmp_path / 'drawn.txt'
        counter = dn.Dist_counter(name='Count', n=40, delay=0.01, compute_on='screen@')
        plot = dn.Dist_draw_mpl(name='Plot', marker=str(marker), compute_on='screen@')
        plot.add_input(counter, emit_port=counter.ports_out.data, recv_port=plot.ports_in.data)
        graph = Graph(start_node=counter)
        assert _run(graph, render_remote=['Plot [Dist_draw_mpl]'])
        drawn = marker.read_text().split()
        # drawn by the host's session process, not here
        assert drawn and drawn[1] != str(os.getpid())
        # and not forwarded here
        assert plot.get_current_state() == {}
    finally:
        display_host.stop()
