import multiprocessing as mp
from .cmp_common import Processor_base, child_main
from .cmp_thread import Processor_threads

# use spawn context for multiprocessing to ensure Events and Manager work under macOS spawn
MP_CTX = mp.get_context('fork')

class Processor_process(Processor_base):
    successor = Processor_threads.group_factory

    def __str__(self):
        return f"CMP-PR:{self.location}"

    def _make_events(self, ready_timeout=30, start_timeout=30, stop_timeout=30, close_timeout=30):
        # Process-shared events, handed to the child as Process arguments (works with fork and spawn).
        # These used to be Manager events: a manager server process per computer, and every wait/poll
        # in child_main was a round trip to it.
        self.manager = None
        self.evts_ready = (MP_CTX.Event(), MP_CTX.Event(), ready_timeout)
        self.evts_start = (MP_CTX.Event(), MP_CTX.Event(), start_timeout)
        self.evts_stop = (MP_CTX.Event(), MP_CTX.Event(), stop_timeout)
        self.evts_close = (MP_CTX.Event(), MP_CTX.Event(), close_timeout)

    def _make_queue(self):
        # use spawn-context Queue to avoid forking issues
        return MP_CTX.Queue()

    def _make_worker(self, args, name):
        # spawn a child process using the shared child_main entrypoint
        return MP_CTX.Process(target=child_main, args=args, name=name)

    def _kill_worker(self):
        if self.worker and self.worker.is_alive():
            self.worker.terminate()
            self.worker.join()
        self.worker = None

    def close(self):
        """Extend cleanup to also clean up the manager and its resources."""
        super().close()
        try:
            # Clean up the Manager to release resources
            if hasattr(self, 'manager') and self.manager is not None:
                self.info(f"Cleaning up manager at {self.manager}")
                # Close the manager to release resources
                self.manager.shutdown()
        except Exception as e:
            self.info(f"Manager cleanup failed: {e}")
