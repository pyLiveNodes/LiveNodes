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
