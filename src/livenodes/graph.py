import os
import time
from collections import defaultdict
from .node import Node
from .components.computer import parse_location, Processor_process
from .components.node_logger import Logger
from .components.bridges import release_unused_pipe_ends

class Graph(Logger):

    def __init__(self, start_node) -> None:
        super().__init__()
        self.start_node = start_node
        self.nodes = Node.discover_graph(start_node)

        self.computers = []
        # distributed runs (start_all(distributed=...)): node -> host name, and run errors (e.g. a lost host)
        self.placement = {}
        self._distributed = None
        self._errors = []

        self.info(f'Handling {len(self.nodes)} nodes.')

    def __str__(self) -> str:
        return f"Graph"

    # def get_all_settings(self):
    #     settings = {}
    #     for node in self.nodes:
    #         settings[str(node)] == node.

    def lock_all(self):
        # Lock all nodes for processing (ie no input/output or setting changes allowed from here on)
        # also resolves bridges between nodes soon to be bridges across computers
        bridges = {str(n): {'emit': defaultdict(list), 'recv': {}} for n in self.nodes}

        for node in self.nodes:
            send_bridges, recv_bridges = node.lock()

            # one node can output/emit to multiple other nodes!
            # these connections may be unique, but at this point we don't really care about where they go, just that the output differs
            for con, bridge in send_bridges:
                bridges[str(con._emit_node)]['emit'][con._emit_port.key].append(bridge)

            # currently we only have one input connection per channel on each node
            # TODO: change this if we at some point allow multiple inputs per channel per node
            for con, bridge in recv_bridges:
                bridges[str(con._recv_node)]['recv'][con._recv_port.key] = bridge

        return bridges

    @property
    def errors(self):
        """Errors of the current/last distributed run (e.g. a host that disappeared mid-run)."""
        if self._distributed is not None:
            return list(self._distributed.errors)
        return list(self._errors)

    def _failed(self):
        return self._distributed is not None and self._distributed.failed.is_set()

    def start_all(self, start_timeout=30, stop_timeout=30, close_timeout=30, distributed=None):
        """Start every node.

        distributed: run the graph across hosts (see docs/advanced/distributed_hosts.md): True, a dict of
        DistributedConfig options (hosts, render_remote, local_compute, allow_pickle, ...) or a
        DistributedConfig. Default: the LIVENODES_DISTRIBUTED environment variable.
        """
        self.info(f'Starting all {len(self.nodes)} nodes (set timeouts: start={start_timeout}, stop={stop_timeout}, close={close_timeout})')
        hosts, processes, threads = list(zip(*[parse_location(n.compute_on) for n in self.nodes]))

        if distributed is None:
            distributed = os.environ.get('LIVENODES_DISTRIBUTED', '').strip().lower() in ('1', 'true', 'yes', 'on')
        self._distributed = None
        self.placement = {}
        if distributed:
            return self._start_distributed(distributed, start_timeout, stop_timeout, close_timeout)
        pinned = [str(n) for n, h in zip(self.nodes, hosts) if h and h.lower() != 'local']
        if pinned:
            raise ValueError(f'{", ".join(pinned)} are pinned to other hosts (compute_on="host@..."): start the graph '
                             'with start_all(distributed=True) (or LIVENODES_DISTRIBUTED=1)')

        # required for asyncio to work for local nodes
        # not required for threading, as there its already implemented.
        # However, we should really consider adding a "local" computer, which handles all of the asynio stuff, so that it is consistent within thread, process and local...
        # self.loop = asyncio.new_event_loop()
        # asyncio.set_event_loop(self.loop)

        # not sure yet if this should be called externally yet...
        # TODO: this should only be called if there are local nodes, so maybe we should clean up the computer mess we currently have and resolve that by adding a local computer and clear hierarchy? -yh
        self.info('Locking all nodes and resolving bridges')
        bridges = self.lock_all()

        # ignore hosts for now, as we do not have an implementation for them atm
        # host_group = groupby(sorted(zip(hosts, self.nodes), key=lambda t: t[0]))
        # for host in hosts:

        self.info('Resolving computers')
        self.computers = Processor_process.group_factory(
            items=zip(processes, threads, self.nodes),
            bridges=bridges,
            start_timeout=start_timeout,
            stop_timeout=stop_timeout, 
            close_timeout=close_timeout 
        )

        self.info('Created computers:', list(map(str, self.computers)))
        self.info('Setting up computers')
        for cmp in self.computers:
            cmp.setup()

        # every computer process is forked now: drop the bridge resources this (main) process inherited
        # but doesn't use (e.g. pipe ends of process bridges between two computer processes)
        # (every bridge is listed twice, as emit of one node and recv of another: collect each once)
        release_unused_pipe_ends('', {b for node_bridges in bridges.values()
                                      for b in (*(b for port_bridges in node_bridges['emit'].values() for b in port_bridges),
                                                *node_bridges['recv'].values())})

        self.info('Starting up computers')
        for cmp in self.computers:
            cmp.start()

    def _start_distributed(self, distributed, start_timeout, stop_timeout, close_timeout):
        from .distributed.coordinator import DistributedConfig, DistributedRun
        run = DistributedRun(self, DistributedConfig.from_arg(distributed))
        self._distributed = run
        self.computers, bridges = run.build_computers(start_timeout=start_timeout, stop_timeout=stop_timeout,
                                                      close_timeout=close_timeout)
        self.placement = dict(run.placement)
        self.info('Created computers:', list(map(str, self.computers)))
        try:
            self.info('Setting up computers')
            for cmp in self.computers:
                cmp.setup()
            release_unused_pipe_ends('', bridges)
            self.info('Starting up computers')
            for cmp in self.computers:
                cmp.start()
        except BaseException:
            self.error('Distributed start failed, tearing down')
            try:
                self.stop_all()
            except Exception:
                self.logger.exception('Teardown after a failed start failed')
            raise

    def is_finished(self):
        # # print([(str(cmp), cmp.is_finished()) for cmp in self.computers])
        # a distributed run that lost a host counts as finished (failed, see errors)
        return self._failed() or all([cmp.is_finished() for cmp in self.computers])

    def join_all(self, timeout=None):
        self.info('Joining computers')
        if self._distributed is not None:
            # wait for all computers together, and stop waiting as soon as the run failed (a lost host)
            deadline = None if timeout is None else time.monotonic() + timeout
            while not self.is_finished():
                if deadline is not None and time.monotonic() >= deadline:
                    break
                self._distributed.failed.wait(0.02)
            return
        if timeout is not None:
            timeout = timeout / len(self.computers)
        for cmp in self.computers:
            cmp.join(timeout)

    def stop_all(self):
        try:
            self.info('Stopping computers')
            for cmp in self.computers:
                try:
                    cmp.stop()
                except Exception:
                    # keep going: every computer must be closed (and a distributed run torn down)
                    self.logger.exception(f'Stopping {cmp} failed')

            self.info('Closing computers')
            for cmp in self.computers:
                try:
                    cmp.close()
                except Exception:
                    self.logger.exception(f'Closing {cmp} failed')
        finally:
            self.computers = []
            if self._distributed is not None:
                self._distributed.close()

    def run_in_script(self, timeout=None, distributed=None):
        # TODO: rething this what is the api we actually can call here. ie sine local has a different api than thread and process i'm not sure if this works anymore...
        """Run the graph as a script, blocking until all nodes are finished.
        A distributed run that lost a host raises RemoteHostLost (after stopping everything)."""
        try:
            self.info('Starting Graph')
            self.start_all(start_timeout=15, stop_timeout=15, close_timeout=15, distributed=distributed)
            self.info('Graph started, waiting for completion')
            self.join_all(timeout=timeout)
        except KeyboardInterrupt:
            self.info("KeyboardInterrupt received: stopping graph")
        except Exception as e:
            self.error(f"An error occurred: {e}")
            raise
        finally:
            self.stop_all()
            self.info('Graph finished')
        if self._failed():
            from .distributed.coordinator import RemoteHostLost
            raise RemoteHostLost('; '.join(self.errors))