"""Nodes for the distributed integration tests. Imported by the test and by the host processes
(`livenodes host --import _dist_nodes`), like an installed node package would be."""
import multiprocessing as mp
import os
import threading
import time

from livenodes import Node, Producer, Port, Ports_collection, get_registry
from livenodes.viewer import View, View_MPL

registry = get_registry()


class Port_Int(Port):
    example_values = [0, 1, 20]

    @classmethod
    def check_value(cls, value):
        return isinstance(value, int), f'Should be int, got {type(value)}'


class Ports_none(Ports_collection):
    pass


class Ports_int(Ports_collection):
    data: Port_Int = Port_Int('Data')


class Port_Blob(Port):
    example_values = [b'x']

    @classmethod
    def check_value(cls, value):
        return isinstance(value, bytes), f'Should be bytes, got {type(value)}'


class Ports_blob(Ports_collection):
    blob: Port_Blob = Port_Blob('Blob')


@registry.nodes.decorator
class Dist_counter(Producer):
    ports_out = Ports_int()

    def __init__(self, name='Counter', n=10, delay=0.0, **kwargs):
        super().__init__(name, **kwargs)
        self.n, self.delay = n, delay

    def _settings(self):
        return {'name': self.name, 'n': self.n, 'delay': self.delay}

    def _run(self):
        i = 0
        while self.n < 0 or i < self.n:
            yield self.ret(data=i)
            i += 1
            if self.delay:
                time.sleep(self.delay)


@registry.nodes.decorator
class Dist_square(Node):
    ports_in = Ports_int()
    ports_out = Ports_int()

    def process(self, data, **kwargs):
        return self.ret(data=data * data)


@registry.nodes.decorator
class Dist_fail_at(Node):
    ports_in = Ports_int()
    ports_out = Ports_int()

    def __init__(self, name='Fail', at=3, **kwargs):
        super().__init__(name, **kwargs)
        self.at = at

    def _settings(self):
        return {'name': self.name, 'at': self.at}

    def process(self, data, **kwargs):
        if data == self.at:
            raise ValueError(f'dist test failure at {data} on pid {os.getpid()}')
        return self.ret(data=data)


def _square_into(value, out):
    out.put(value * value)


@registry.nodes.decorator
class Dist_forker(Node):
    """Squares each value in a child process it forks itself (a node using multiprocessing)."""
    ports_in = Ports_int()
    ports_out = Ports_int()

    def process(self, data, **kwargs):
        ctx = mp.get_context('fork')
        out = ctx.Queue()
        child = ctx.Process(target=_square_into, args=(data, out))
        child.start()
        try:
            value = out.get(timeout=20)
        finally:
            child.join(5)
            out.close()
            out.join_thread()
        return self.ret(data=value)


@registry.nodes.decorator
class Dist_collect(Node):
    """Sink for the starting machine (pin it with compute_on='local@')."""
    ports_in = Ports_int()
    ports_out = Ports_none()

    def __init__(self, name='Collect', **kwargs):
        super().__init__(name, **kwargs)
        self.out = mp.SimpleQueue()
        self.got_one = threading.Event()

    def process(self, data, **kwargs):
        self.out.put(data)
        self.got_one.set()

    def results(self):
        res = []
        while not self.out.empty():
            res.append(self.out.get())
        return res


@registry.nodes.decorator
class Dist_draw(View):
    """A view: its processing may run on a host, its draw state must reach the starting machine."""
    ports_in = Ports_int()
    ports_out = Ports_none()

    def process(self, data, **kwargs):
        self._emit_draw(value=data, pid=os.getpid())


@registry.nodes.decorator
class Dist_draw_mpl(View_MPL):
    """A matplotlib view that records on its host's disk that it drew (render_remote test)."""
    ports_in = Ports_int()
    ports_out = Ports_none()

    def __init__(self, name='Plot', marker='', **kwargs):
        super().__init__(name, **kwargs)
        self.marker = marker

    def _settings(self):
        return {'name': self.name, 'marker': self.marker}

    def process(self, data, **kwargs):
        self._emit_draw(value=data)

    def _init_draw(self, subfig):
        ax = subfig.subplots()
        line, = ax.plot([0], [0])

        def update(value=None, **kwargs):
            line.set_data([0, 1], [0, value])
            with open(self.marker, 'a') as f:
                f.write(f'{value} {os.getpid()}\n')
            return [line]
        return update


@registry.nodes.decorator
class Dist_blob(Producer):
    """Endless big items (fills socket buffers quickly)."""
    ports_out = Ports_blob()

    def __init__(self, name='Blob', size=1 << 18, **kwargs):
        super().__init__(name, **kwargs)
        self.size = size

    def _settings(self):
        return {'name': self.name, 'size': self.size}

    def _run(self):
        blob = b'b' * self.size
        while True:
            yield self.ret(blob=blob)


@registry.nodes.decorator
class Dist_drop(Node):
    ports_in = Ports_blob()
    ports_out = Ports_none()

    def process(self, blob, **kwargs):
        pass
