"""Benchmark graphs for LiveNodes.

Every scenario builds a fresh graph, runs it to completion and checks the result at the sink (count,
ctr ordering and a checksum), so a "fast" run that drops or reorders messages fails loudly instead of
looking good. The graphs are also used by tests/hot_path_test.py with small sizes.
"""
import multiprocessing as mp
try:
    import resource
except ImportError:  # Windows
    resource = None
import time

import numpy as np

from livenodes import Graph, Node, Port, Ports_collection, Producer


# --- ports --------------------------------------------------------------------------------------
class Port_Bench_Array(Port):
    example_values = [np.zeros((1, 8)), np.zeros((1, 20, 8))]

    @classmethod
    def check_value(cls, value):
        if not isinstance(value, np.ndarray):
            return False, f"Should be numpy array; got {type(value)}."
        return True, None


class Port_Bench_Int(Port):
    example_values = [0, 1, 20, -15, 1001]

    @classmethod
    def check_value(cls, value):
        if not isinstance(value, (int, np.integer)):
            return False, f"Should be int; got {type(value)}."
        return True, None


class Ports_none(Ports_collection):
    pass


class Ports_data(Ports_collection):
    data = Port_Bench_Array("Data")


class Ports_data_annot(Ports_collection):
    data = Port_Bench_Array("Data")
    annot = Port_Bench_Int("Annotation")


FAN = 8
Ports_fan_in = type('Ports_fan_in', (Ports_collection,), {f'in{i}': Port_Bench_Array(f'In {i}') for i in range(FAN)})


# --- shared result record ----------------------------------------------------------------------
class Result:
    """Lives in shared memory so a sink running in another (forked) process can report back."""

    def __init__(self):
        self.count = mp.Value('q', 0, lock=False)
        self.ordered = mp.Value('b', 1, lock=False)
        self.checksum = mp.Value('d', 0.0, lock=False)
        self.latency_sum = mp.Value('d', 0.0, lock=False)
        self.latency_max = mp.Value('d', 0.0, lock=False)
        self.synced = mp.Value('b', 1, lock=False)
        # perf_counter() when the sink got its first and last message (steady-state window)
        self.first_t = mp.Value('d', 0.0, lock=False)
        self.last_t = mp.Value('d', 0.0, lock=False)

    def read(self):
        return dict(count=self.count.value, ordered=bool(self.ordered.value), checksum=self.checksum.value,
                    latency_sum=self.latency_sum.value, latency_max=self.latency_max.value,
                    synced=bool(self.synced.value), first_t=self.first_t.value, last_t=self.last_t.value)


# --- nodes --------------------------------------------------------------------------------------
class Bench_Source(Producer):
    """Emits n small arrays as fast as possible (or paced at `rate` messages per second)."""
    ports_out = Ports_data()

    def __init__(self, name="Source", n=1000, shape=(1, 8), rate=None, **kwargs):
        super().__init__(name, **kwargs)
        self.n, self.shape, self.rate = n, shape, rate

    def _run(self):
        shape, rate = self.shape, self.rate
        t0 = time.perf_counter()
        for i in range(self.n):
            if rate:
                # pace like a sensor: sleep until the i-th sample is due. The timestamp travels in the
                # last cell of the array, so the sink can compute the end-to-end latency.
                due = t0 + i / rate
                delay = due - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
            arr = np.full(shape, float(i))
            if rate:
                arr.flat[-1] = time.perf_counter()
            yield self.ret(data=arr)


class Bench_Source_Annot(Bench_Source):
    """Emits data and an annotation per ctr (two synced channels)."""
    ports_out = Ports_data_annot()

    def _run(self):
        for i, ret in enumerate(super()._run()):
            ret['annot'] = i % 3
            yield ret


class Bench_Pass(Node):
    """A light node: one numpy op per message."""
    ports_in = Ports_data()
    ports_out = Ports_data()

    def process(self, data, **kwargs):
        return self.ret(data=data + 1)


class Bench_Fan_In(Node):
    """Synchronizes FAN inputs per ctr and sums them."""
    ports_in = Ports_fan_in()
    ports_out = Ports_data()

    def process(self, **kwargs):
        vals = [kwargs[f'in{i}'] for i in range(FAN)]
        return self.ret(data=sum(vals))


class Bench_Window(Node):
    """Sliding window over the incoming chunks (realistic preprocessing)."""
    ports_in = Ports_data_annot()
    ports_out = Ports_data_annot()

    def __init__(self, name="Window", length=100, step=20, **kwargs):
        super().__init__(name, **kwargs)
        self.length, self.step = length, step
        self._buffer = None

    def process(self, data, annot, **kwargs):
        # data: (1, samples, channels); keep the last `length` samples
        chunk = data[0]
        buf = chunk if self._buffer is None else np.concatenate([self._buffer, chunk], axis=0)
        self._buffer = buf[-self.length:]
        # pass the newest timestamp along in the last cell
        win = self._buffer.copy()
        win[-1, -1] = chunk[-1, -1]
        return self.ret(data=win[None], annot=annot)


class Bench_Features(Node):
    """Mean/std/rms per channel of a window."""
    ports_in = Ports_data_annot()
    ports_out = Ports_data_annot()

    def process(self, data, annot, **kwargs):
        win = data[0]
        fts = np.concatenate([win.mean(axis=0), win.std(axis=0), np.sqrt((win**2).mean(axis=0))])
        fts[-1] = win[-1, -1]  # timestamp
        return self.ret(data=fts[None], annot=annot)


class Bench_Classify(Node):
    """A linear model on the features."""
    ports_in = Ports_data_annot()
    ports_out = Ports_data_annot()

    def __init__(self, name="Classify", **kwargs):
        super().__init__(name, **kwargs)
        self.weights = np.linspace(-1, 1, 24 * 4).reshape(24, 4)

    def process(self, data, annot, **kwargs):
        scores = data @ self.weights
        out = np.concatenate([scores, data[:, -1:]], axis=1)  # keep the timestamp last
        return self.ret(data=out, annot=annot)


class Bench_Sink(Node):
    """Counts messages, checks ctr order and builds a checksum of data[..., 0]."""
    ports_in = Ports_data()
    ports_out = Ports_none()

    def __init__(self, name="Sink", result=None, timestamped=False, **kwargs):
        super().__init__(name, **kwargs)
        self.result = result
        self.timestamped = timestamped
        self._last = -1
        self._count = 0
        self._ordered = True
        self._checksum = 0.0
        self._lat_sum = 0.0
        self._lat_max = 0.0
        self._synced = True
        self._first_t = None
        self._last_t = None

    def process(self, data, _ctr=None, **kwargs):
        self._last_t = time.perf_counter()
        if self._first_t is None:
            self._first_t = self._last_t
        if _ctr <= self._last:
            self._ordered = False
        self._last = _ctr
        self._count += 1
        self._checksum += float(data.flat[0])
        if self.timestamped:
            lat = time.perf_counter() - float(data.flat[-1])
            self._lat_sum += lat
            self._lat_max = max(self._lat_max, lat)

    def _onfinish(self):
        r = self.result
        r.count.value = self._count
        r.ordered.value = int(self._ordered)
        r.checksum.value = self._checksum
        r.latency_sum.value = self._lat_sum
        r.latency_max.value = self._lat_max
        r.synced.value = int(self._synced)
        if self._first_t is not None:
            r.first_t.value = self._first_t
            r.last_t.value = self._last_t


class Bench_Sink_Annot(Bench_Sink):
    ports_in = Ports_data_annot()

    def process(self, data, annot, _ctr=None, **kwargs):
        if annot != _ctr % 3:
            # data and annotation of different ctrs were synced (checked explicitly: asserts vanish with -O)
            self._synced = False
        return super().process(data, _ctr=_ctr)


# --- graph builders -----------------------------------------------------------------------------
# Each returns (start_node, result, expected) where expected = dict(count, checksum, messages)
# messages is the number of messages delivered over all connections (for messages/sec).


def _loc(placement, i, n_nodes):
    """placement: '' (all in the main computer), 'threads' (round robin over 4 threads in one
    process), 'processes' (round robin over 3 processes)."""
    if placement == '':
        return ''
    if placement == 'threads':
        return str(i % 4 + 1)
    if placement == 'processes':
        return f'{i % 3 + 1}:1'
    raise ValueError(placement)


def build_chain(n, depth=20, placement='', should_time=False):
    result = Result()
    nodes = [Bench_Source(name='Source', n=n, compute_on=_loc(placement, 0, depth + 2), should_time=should_time)]
    for d in range(depth):
        node = Bench_Pass(name=f'Pass{d}', compute_on=_loc(placement, d + 1, depth + 2), should_time=should_time)
        node.add_input(nodes[-1], emit_port=nodes[-1].ports_out.data, recv_port=node.ports_in.data)
        nodes.append(node)
    sink = Bench_Sink(name='Sink', result=result, compute_on=_loc(placement, depth + 1, depth + 2),
                      should_time=should_time)
    sink.add_input(nodes[-1], emit_port=nodes[-1].ports_out.data, recv_port=sink.ports_in.data)
    expected = dict(count=n, checksum=float(sum(range(n)) + n * depth), messages=n * (depth + 1))
    return nodes[0], result, expected


def build_fan(n, placement=''):
    """source -> FAN parallel pass nodes -> fan-in (FAN synced inputs) -> sink"""
    result = Result()
    src = Bench_Source(name='Source', n=n, compute_on=_loc(placement, 0, FAN + 3))
    fan_in = Bench_Fan_In(name='FanIn', compute_on=_loc(placement, FAN + 1, FAN + 3))
    for i in range(FAN):
        p = Bench_Pass(name=f'Branch{i}', compute_on=_loc(placement, i + 1, FAN + 3))
        p.add_input(src, emit_port=src.ports_out.data, recv_port=p.ports_in.data)
        fan_in.add_input(p, emit_port=p.ports_out.data, recv_port=getattr(fan_in.ports_in, f'in{i}'))
    sink = Bench_Sink(name='Sink', result=result, compute_on=_loc(placement, FAN + 2, FAN + 3))
    sink.add_input(fan_in, emit_port=fan_in.ports_out.data, recv_port=sink.ports_in.data)
    expected = dict(count=n, checksum=float(sum(FAN * (i + 1) for i in range(n))), messages=n * (2 * FAN + 1))
    return src, result, expected


def build_realistic(n, placement='', rate=None, should_time=False):
    """source (data + annotation, chunks of 20 samples x 8 channels) -> window -> features ->
    classifier -> sink. placement 'processes' puts the source in its own process (like a sensor
    reader) and the processing chain in another."""
    result = Result()
    if placement == 'processes':
        locs = ['1:1', '2:1', '2:1', '2:1', '2:1']
    elif placement == 'threads':
        locs = ['1', '2', '2', '2', '2']
    else:
        locs = [''] * 5
    t = dict(should_time=should_time)
    src = Bench_Source_Annot(name='Sensor', n=n, shape=(1, 20, 8), rate=rate, compute_on=locs[0], **t)
    win = Bench_Window(name='Window', compute_on=locs[1], **t)
    fts = Bench_Features(name='Features', compute_on=locs[2], **t)
    clf = Bench_Classify(name='Classify', compute_on=locs[3], **t)
    sink = Bench_Sink_Annot(name='Sink', result=result, timestamped=rate is not None, compute_on=locs[4], **t)
    prev = src
    for node in (win, fts, clf, sink):
        node.add_input(prev, emit_port=prev.ports_out.data, recv_port=node.ports_in.data)
        node.add_input(prev, emit_port=prev.ports_out.annot, recv_port=node.ports_in.annot)
        prev = node
    expected = dict(count=n, checksum=None, messages=n * 8)
    return src, result, expected


SCENARIOS = {
    # name: (builder, kwargs, default n)
    'chain_local': (build_chain, dict(placement=''), 5_000),
    'fan_local': (build_fan, dict(placement=''), 5_000),
    'realistic_local': (build_realistic, dict(placement=''), 5_000),
    'chain_threads': (build_chain, dict(placement='threads'), 2_000),
    'fan_threads': (build_fan, dict(placement='threads'), 2_000),
    'chain_processes': (build_chain, dict(placement='processes'), 2_000),
    'fan_processes': (build_fan, dict(placement='processes'), 2_000),
    'realistic_processes': (build_realistic, dict(placement='processes'), 5_000),
    # paced at 200 msgs/s (4000 samples/s in chunks of 20): wall time is fixed by the rate, the
    # interesting numbers are the end-to-end latency and the CPU time
    'realistic_rate_processes': (build_realistic, dict(placement='processes', rate=200), 400),
    # nodes created with should_time=True, as LN-Studio loads every pipeline (process() timed per call)
    'chain_local_timed': (build_chain, dict(placement='', should_time=True), 5_000),
    'realistic_processes_timed': (build_realistic, dict(placement='processes', should_time=True), 5_000),
}


def compute_floor(name, n=None):
    """Time the scenario's user code alone: the same node instances' _run()/process() called directly in
    topological order, no framework, one process. The graph can't run faster than this (except by
    using several cores), so it bounds the speedup any framework change can reach."""
    builder, kwargs, default_n = SCENARIOS[name]
    n = default_n if n is None else n
    if kwargs.get('rate'):
        return None
    source, _, _ = builder(n, **kwargs)
    # topological order (Kahn) over the connections
    nodes = source.discover_graph(source)
    indeg = {node: len(node.input_connections) for node in nodes}
    order, ready = [], [node for node in nodes if indeg[node] == 0]
    while ready:
        node = ready.pop()
        order.append(node)
        for con in node.output_connections:
            indeg[con._recv_node] -= 1
            if indeg[con._recv_node] == 0:
                ready.append(con._recv_node)
    assert order[0] is source and len(order) == len(nodes)
    rest = [(node, [(con._recv_port.key, con._emit_node, con._emit_port.key) for con in node.input_connections])
            for node in order[1:]]

    t0 = time.perf_counter()
    outputs = {}
    for ctr, ret in enumerate(source._run()):
        outputs[source] = ret
        for node, inputs in rest:
            outputs[node] = node.process(**{key: outputs[emit][emit_key] for key, emit, emit_key in inputs}, _ctr=ctr)
    return time.perf_counter() - t0


def run_scenario(name, n=None, timeout=600):
    builder, kwargs, default_n = SCENARIOS[name]
    n = default_n if n is None else n
    start_node, result, expected = builder(n, **kwargs)
    g = Graph(start_node)

    def cpu():
        # this process plus its (joined) computer processes
        if resource is None:
            return time.process_time()
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        return time.process_time() + children.ru_utime + children.ru_stime

    cpu0 = cpu()
    t0 = time.perf_counter()
    g.start_all()
    t1 = time.perf_counter()
    g.join_all(timeout=timeout)
    t2 = time.perf_counter()
    finished = g.is_finished()
    g.stop_all()
    t3 = time.perf_counter()
    cpu1 = cpu()

    res = result.read()
    ok = finished and res['count'] == expected['count'] and res['ordered'] and res['synced']
    if expected['checksum'] is not None:
        ok = ok and abs(res['checksum'] - expected['checksum']) < 1e-6 * max(1.0, abs(expected['checksum']))
    run_time = t2 - t1
    # steady state: from the sink's first to its last message, i.e. without start-up and the fixed time
    # it takes a finished graph to notice and shut down
    window = res['last_t'] - res['first_t']
    count = res['count']
    steady = expected['messages'] * (count - 1) / count / window if count > 1 and window > 0 else None
    return dict(
        scenario=name,
        n=n,
        ok=bool(ok),
        result=res,
        expected=expected,
        setup_s=t1 - t0,
        run_s=run_time,
        teardown_s=t3 - t2,
        total_s=t3 - t0,
        msgs_per_s=expected['messages'] / run_time if run_time > 0 else float('inf'),
        steady_msgs_per_s=steady,
        fixed_s=run_time - window if count > 1 else None,
        multiprocess=kwargs.get('placement') == 'processes',
        cpu_s=cpu1 - cpu0,
        latency_mean_ms=1000 * res['latency_sum'] / max(res['count'], 1),
        latency_max_ms=1000 * res['latency_max'],
        floor_s=compute_floor(name, n),
    )
