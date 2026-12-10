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

HERE = os.path.dirname(os.path.abspath(__file__))
# the host processes import the test nodes as the top-level module `_dist_nodes` (like an installed node
# package): import them under the same name here
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import _dist_nodes as dn  # noqa: E402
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


@pytest.mark.parametrize('how', ['kill', 'freeze'])
def test_host_lost_on_the_receiving_side_fails_without_hang(registry, how):
    """Data flows from this machine to the lost host (and back): the local producer must not block on
    the dead connection, and the run ends clearly."""
    doomed = Host('doomedrecv', registry)
    try:
        counter = dn.Dist_counter(name='Endless', n=-1, delay=0.002, compute_on='local@')
        square = dn.Dist_square(name='Square', compute_on='doomedrecv@')
        square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
        collect = dn.Dist_collect(name='Collect', compute_on='local@')
        collect.add_input(square, emit_port=square.ports_out.data, recv_port=collect.ports_in.data)
        graph = Graph(start_node=counter)

        def kill_when_data_flows():
            if collect.got_one.wait(30):
                time.sleep(0.2)
                getattr(doomed, how)()
        killer = threading.Thread(target=kill_when_data_flows, daemon=True)
        killer.start()
        start = time.monotonic()
        with pytest.raises(RemoteHostLost, match='doomedrecv'):
            graph.run_in_script(timeout=60, distributed=CFG)
        elapsed = time.monotonic() - start
        killer.join(5)
        assert elapsed < 30, f'took {elapsed:.1f}s'
        assert len(collect.results()) > 0
    finally:
        doomed.kill()


def test_graph_over_tls(registry, tmp_path, monkeypatch, caplog):
    """Mutual TLS on every connection (control, sessions, data), with draw states and logs flowing on
    the control connection while the coordinator sends requests."""
    from distributed_unit_test import _make_ca
    ca = _make_ca(tmp_path)
    tls_env = {'LIVENODES_TLS_CERT': str(ca / 'node.pem'), 'LIVENODES_TLS_KEY': str(ca / 'node.key'),
               'LIVENODES_TLS_CA': str(ca / 'ca.pem')}
    host = Host('tlshost', registry, extra_env=tls_env)
    try:
        for name, value in tls_env.items():
            monkeypatch.setenv(name, value)
        counter = dn.Dist_counter(name='Count', n=200, delay=0.002, compute_on='tlshost@')
        square = dn.Dist_square(name='Square', compute_on='local@')
        square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
        back = dn.Dist_square(name='Back', compute_on='tlshost@1:1')
        back.add_input(square, emit_port=square.ports_out.data, recv_port=back.ports_in.data)
        collect = dn.Dist_collect(name='Collect', compute_on='local@')
        collect.add_input(back, emit_port=back.ports_out.data, recv_port=collect.ports_in.data)
        view = dn.Dist_draw(name='View', compute_on='tlshost@')
        view.add_input(counter, emit_port=counter.ports_out.data, recv_port=view.ports_in.data)
        fail = dn.Dist_fail_at(name='Fail', at=5, compute_on='tlshost@')
        fail.add_input(counter, emit_port=counter.ports_out.data, recv_port=fail.ports_in.data)
        graph = Graph(start_node=counter)
        with caplog.at_level(logging.INFO, logger='livenodes'):
            # h1/h2 (plaintext) are skipped: they don't speak TLS
            assert _run(graph)
        assert collect.results() == [i ** 4 for i in range(200)]
        assert view.get_current_state().get('value') == 199
        assert any('[tlshost]' in r.getMessage() and 'dist test failure at 5' in r.getMessage()
                   for r in caplog.records)
    finally:
        host.stop()


def _descendants(pid):
    out = subprocess.run(['ps', '-e', '-o', 'pid=,ppid='], capture_output=True, text=True).stdout
    children = {}
    pairs = [tuple(map(int, line.split())) for line in out.strip().splitlines()]
    for child, parent in pairs:
        children.setdefault(parent, []).append(child)
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def _running(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


COORDINATOR_SCRIPT = '''
import sys, time
import _dist_nodes as dn
from livenodes import Graph
counter = dn.Dist_counter(name='Endless', n=-1, delay=0.005, compute_on='orphan@')
square = dn.Dist_square(name='Square', compute_on='orphan@1:1')
square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
collect = dn.Dist_collect(name='Collect', compute_on='local@')
collect.add_input(square, emit_port=square.ports_out.data, recv_port=collect.ports_in.data)
graph = Graph(start_node=counter)
graph.start_all(distributed=dict(lan=False))
collect.got_one.wait(30)
print('RUNNING', flush=True)
time.sleep(600)
'''


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='uses /proc')
def test_coordinator_death_ends_the_remote_session(registry):
    """The starting machine dies mid-run: the host's session and its computer processes exit (heartbeat
    timeout), the host daemon keeps running."""
    host = Host('orphan', registry)
    coordinator = None
    try:
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([HERE, os.environ.get('PYTHONPATH', '')]))
        coordinator = subprocess.Popen([sys.executable, '-c', COORDINATOR_SCRIPT], env=env, stdout=subprocess.PIPE,
                                       text=True)
        assert coordinator.stdout.readline().strip() == 'RUNNING'
        session_procs = _descendants(host.proc.pid)
        assert len(session_procs) >= 2  # the session and its computer process(es)
        coordinator.kill()
        coordinator.wait(10)
        deadline = time.monotonic() + 20
        while any(_running(p) for p in session_procs) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not [p for p in session_procs if _running(p)]
        assert host.proc.poll() is None
    finally:
        if coordinator is not None:
            if coordinator.poll() is None:
                coordinator.kill()
                coordinator.wait(10)
            coordinator.stdout.close()
        host.stop()


def test_teardown_after_a_failed_start_does_not_wait_out_timeouts(monkeypatch):
    """Computers that were set up but never started (the start failed elsewhere) stop right away."""
    from livenodes.components.computer import Processor_process
    counter = dn.Dist_counter(name='Count', n=-1, delay=0.01, compute_on='1:1')
    square = dn.Dist_square(name='Square', compute_on='2:1')
    square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
    graph = Graph(start_node=counter)

    def failing_start(self):
        raise RuntimeError('start failed')
    monkeypatch.setattr(Processor_process, 'start', failing_start)
    with pytest.raises(RuntimeError, match='start failed'):
        graph.start_all(start_timeout=30, stop_timeout=30, close_timeout=30)
    monkeypatch.undo()
    start = time.monotonic()
    graph.stop_all()
    assert time.monotonic() - start < 10


def test_clean_stop_of_an_endless_run_is_not_a_lost_host(hosts):
    """Stopping (timeout, Ctrl-C, LN-Studio's Back) races the sessions closing their connections: that
    must never be reported as a lost host."""
    for _ in range(3):
        counter = dn.Dist_counter(name='Endless', n=-1, delay=0.002, compute_on='h1@')
        square = dn.Dist_square(name='Square', compute_on='h2@1:1')
        square.add_input(counter, emit_port=counter.ports_out.data, recv_port=square.ports_in.data)
        collect = dn.Dist_collect(name='Collect', compute_on='local@')
        collect.add_input(square, emit_port=square.ports_out.data, recv_port=collect.ports_in.data)
        graph = Graph(start_node=counter)
        graph.run_in_script(timeout=2, distributed=CFG)  # raises RemoteHostLost on a reported loss
        assert graph.errors == []
        assert len(collect.results()) > 0
    counter = dn.Dist_counter(name='Endless', n=-1, delay=0.002, compute_on='h2@')
    collect = dn.Dist_collect(name='Collect', compute_on='local@')
    collect.add_input(counter, emit_port=counter.ports_out.data, recv_port=collect.ports_in.data)
    graph = Graph(start_node=counter)
    graph.start_all(distributed=CFG)
    assert collect.got_one.wait(20)
    graph.stop_all()
    assert graph.errors == []


def test_node_forking_its_own_child_on_a_host(hosts):
    """The session's fork protection must only touch its own computer processes, not processes that
    nodes fork in turn."""
    counter = dn.Dist_counter(name='Count', n=4, compute_on='h1@1:1')
    forker = dn.Dist_forker(name='Forker', compute_on='h1@1:1')
    forker.add_input(counter, emit_port=counter.ports_out.data, recv_port=forker.ports_in.data)
    collect = dn.Dist_collect(name='Collect', compute_on='local@')
    collect.add_input(forker, emit_port=forker.ports_out.data, recv_port=collect.ports_in.data)
    graph = Graph(start_node=counter)
    assert _run(graph)
    assert collect.results() == [0, 1, 4, 9]


@pytest.mark.parametrize('how', ['kill', 'freeze'])
def test_forked_local_sender_exits_promptly_when_its_host_is_lost(registry, how):
    """A starting-machine node in its own (forked) process sends to a host that disappears (with the
    socket buffers full): stopping must not wait out send timeouts in that process."""
    doomed = Host('doomedfork', registry)
    try:
        blob = dn.Dist_blob(name='Blob', compute_on='local@2:1')
        drop = dn.Dist_drop(name='Drop', compute_on='doomedfork@')
        drop.add_input(blob, emit_port=blob.ports_out.blob, recv_port=drop.ports_in.blob)
        graph = Graph(start_node=blob)

        def kill_later():
            time.sleep(3)
            getattr(doomed, how)()
        killer = threading.Thread(target=kill_later, daemon=True)
        killer.start()
        start = time.monotonic()
        with pytest.raises(RemoteHostLost, match='doomedfork'):
            graph.run_in_script(timeout=60, distributed=CFG)
        elapsed = time.monotonic() - start
        killer.join(5)
        assert elapsed < 25, f'took {elapsed:.1f}s'
        import multiprocessing as mp
        deadline = time.monotonic() + 5
        while mp.active_children() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not mp.active_children()
        assert time.monotonic() - start < 25
    finally:
        doomed.kill()
