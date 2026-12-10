import multiprocessing as mp
import time

LEFTOVER_TIMEOUT = 10


def pytest_sessionfinish(session, exitstatus):
    """A computer process that never exits would hang the interpreter exit (multiprocessing joins its
    children there) after all tests passed. Fail loudly instead and clean up."""
    leftover = mp.active_children()
    deadline = time.monotonic() + LEFTOVER_TIMEOUT
    for p in leftover:
        p.join(max(0.0, deadline - time.monotonic()))
    stuck = [p for p in leftover if p.is_alive()]
    for p in stuck:
        p.kill()
        p.join()
    if stuck:
        print(f'\nERROR: child processes still running after the tests (killed): {stuck}')
        if session.exitstatus == 0:
            session.exitstatus = 1
