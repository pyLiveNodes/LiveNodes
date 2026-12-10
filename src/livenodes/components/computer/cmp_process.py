import multiprocessing as mp
from .cmp_common import Processor_base, child_main
from .cmp_thread import Processor_threads

# fork context (events and queues are handed to the child as Process arguments)
MP_CTX = mp.get_context('fork')

def _process_child_main(location, *args):
    # The process inherited every bridge alive in the parent: drop the pipe ends it doesn't use (only the
    # sender may hold a write end and only the receiver a read end, see release_unused_pipe_ends)
    from livenodes.components.bridges import release_unused_pipe_ends
    release_unused_pipe_ends(location)
    child_main(location, *args)


class Processor_process(Processor_base):
    successor = Processor_threads.group_factory

    def __str__(self):
        return f"CMP-PR:{self.location}"

    def _make_events(self, ready_timeout=30, start_timeout=30, stop_timeout=30, close_timeout=30):
        # Process-shared events, handed to the child as Process arguments (works with fork and spawn).
        # These used to be Manager events: a manager server process per computer, and every wait/poll
        # in child_main was a round trip to it.
        self.evts_ready = (MP_CTX.Event(), MP_CTX.Event(), ready_timeout)
        self.evts_start = (MP_CTX.Event(), MP_CTX.Event(), start_timeout)
        self.evts_stop = (MP_CTX.Event(), MP_CTX.Event(), stop_timeout)
        self.evts_close = (MP_CTX.Event(), MP_CTX.Event(), close_timeout)

    def _make_queue(self):
        # use spawn-context Queue to avoid forking issues
        return MP_CTX.Queue()

    def _make_worker(self, args, name):
        # a child process running the shared child_main entrypoint
        return MP_CTX.Process(target=_process_child_main, args=args, name=name)

    def close(self):
        worker = self.worker
        super().close()
        # The child acknowledged the close and exits; at its exit, network senders flush what is queued. A
        # sender whose peer froze right after the node finished would keep the process for the send timeout.
        # A normal run is past this point already (join_all waited for every node, so their data arrived).
        if worker is not None and worker.is_alive():
            worker.join(timeout=2)
            if worker.is_alive():
                self.warn('Worker did not exit after closing -> killing it')
                worker.kill()
                worker.join(timeout=5)

    def _kill_worker(self):
        if self.worker and self.worker.is_alive():
            self.worker.terminate()
            self.worker.join()
        self.worker = None
