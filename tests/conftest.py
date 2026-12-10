import multiprocessing as mp


def pytest_sessionfinish(session, exitstatus):
    """A computer process that never exits would hang the interpreter exit (multiprocessing joins its
    children there) after all tests passed. Fail loudly instead and clean up."""
    leftover = mp.active_children()
    for p in leftover:
        p.join(10)
    stuck = [p for p in leftover if p.is_alive()]
    for p in stuck:
        p.kill()
        p.join()
    if stuck:
        print(f'\nERROR: child processes still running after the tests (killed): {stuck}')
        session.exitstatus = 1
