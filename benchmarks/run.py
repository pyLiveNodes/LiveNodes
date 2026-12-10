"""Run the LiveNodes graph benchmarks.

    python benchmarks/run.py                       # all scenarios, default sizes, best of 3
    python benchmarks/run.py chain_local fan_local --repeat 5 --scale 0.5
    python benchmarks/run.py --json out.json       # also write the raw numbers
    python benchmarks/run.py --compare base.json after.json   # print a speedup table
    # A/B against another checkout, runs interleaved per scenario (fair on a noisy machine):
    git worktree add /tmp/ln-main main
    python benchmarks/run.py --baseline-src /tmp/ln-main/src --json ab.json

Each scenario runs in a fresh interpreter so that one scenario's leftovers (threads, managers, logging
handlers) can't skew the next. Reported: run time (start signal -> all computers joined), messages per
second over all connections (end to end, and steady state between the sink's first and last message),
setup and teardown time, CPU time, the user-code floor, and for paced scenarios the end-to-end latency.
"""
import argparse
import json
import os
import platform
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def machine_info():
    import numpy
    cpu = platform.processor() or platform.machine()
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith('model name'):
                    cpu = line.split(':', 1)[1].strip()
                    break
    except OSError:
        pass
    return dict(python=platform.python_version(), numpy=numpy.__version__, platform=platform.platform(), cpu=cpu,
                cores=os.cpu_count(), optimize=sys.flags.optimize)


def _child(name, n):
    import logging
    logging.basicConfig(level=logging.WARNING)
    from graphs import run_scenario
    print('BENCH_RESULT ' + json.dumps(run_scenario(name, n=n)), flush=True)


def run_one(name, n, timeout, src=None):
    cmd = [sys.executable] + (['-O'] if sys.flags.optimize else []) + [__file__, '--child', name, str(n)]
    env = None
    if src:
        # put that livenodes source first on the path (the benchmark graphs only use the public API)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join([os.path.abspath(src), os.environ.get('PYTHONPATH', '')]))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    for line in proc.stdout.splitlines():
        if line.startswith('BENCH_RESULT '):
            return json.loads(line[len('BENCH_RESULT '):])
    raise RuntimeError(f'{name} failed (exit {proc.returncode}):\n{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}')


def fmt_row(r, label=''):
    lat = f"{r['latency_mean_ms']:.2f}/{r['latency_max_ms']:.1f}" if r['latency_max_ms'] else '-'
    floor = f"{r['floor_s']:.3f}" if r.get('floor_s') is not None else '-'
    steady = f"{r['steady_msgs_per_s']:,.0f}" if r.get('steady_msgs_per_s') else '-'
    return (f"{label + r['scenario']:<32} {r['n']:>7} {'ok' if r['ok'] else 'FAIL':>4} {r['run_s']:>9.3f} "
            f"{r['msgs_per_s']:>12,.0f} {steady:>12} {floor:>9} {r['setup_s']:>7.2f} {r['teardown_s']:>8.2f} {lat:>12}")


HEADER = (f"{'scenario':<32} {'n':>7} {'ok':>4} {'run [s]':>9} {'msgs/s':>12} {'steady':>12} {'floor [s]':>9} "
          f"{'setup':>7} {'teardown':>8} {'lat ms':>12}")


def speedup_table(pairs):
    """pairs: [(baseline, after)] -> markdown table

    - speedup: end-to-end run time (start -> all computers joined)
    - steady: messages/s between the sink's first and last message, i.e. without start-up and the fixed
      time a finished graph takes to notice and shut down (shown separately as "fixed")
    - overhead reduction: (run - user-code floor) before / after. Only for single-process scenarios: the
      floor is single-core time, multi-process runs can overlap it (see CPU time instead)."""
    lines = ["| scenario | n | run [s] baseline -> after | speedup | steady msgs/s baseline -> after | steady speedup | "
             "fixed start/stop [s] baseline -> after | user-code floor [s] | overhead reduction | CPU [s] baseline -> after |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for b, r in pairs:
        speed = b['run_s'] / r['run_s']
        sb, sa = b.get('steady_msgs_per_s'), r.get('steady_msgs_per_s')
        steady = f"{sb:,.0f} -> {sa:,.0f}" if sb and sa else '-'
        steady_x = f"{sa / sb:.1f}x" if sb and sa else '-'
        fb, fa = b.get('fixed_s'), r.get('fixed_s')
        fixed = f"{fb:.2f} -> {fa:.2f}" if fb is not None and fa is not None else '-'
        floor = r.get('floor_s')
        fl = f"{floor:.3f}" if floor is not None else '-'
        if floor is not None and not r.get('multiprocess'):
            ob, oa = b['run_s'] - floor, r['run_s'] - floor
            red = f"{ob / oa:.1f}x" if oa > 0 else 'n/a'
        elif floor is not None:
            red = 'n/a (multi-process)'
        else:
            red = '-'
        cpu = f"{b['cpu_s']:.2f} -> {r['cpu_s']:.2f}" if 'cpu_s' in b and 'cpu_s' in r else '-'
        lines.append(f"| {r['scenario']} | {r['n']} | {b['run_s']:.3f} -> {r['run_s']:.3f} | {speed:.1f}x | {steady} | "
                     f"{steady_x} | {fixed} | {fl} | {red} | {cpu} |")
        if r['latency_max_ms']:
            lines.append(f"| {r['scenario']} latency mean/max [ms] | | {b['latency_mean_ms']:.2f} / {b['latency_max_ms']:.1f} -> "
                         f"{r['latency_mean_ms']:.2f} / {r['latency_max_ms']:.1f} | | | | | | | |")
    return '\n'.join(lines)


def compare(base_path, after_path):
    base = {r['scenario']: r for r in json.load(open(base_path))['results']}
    after = json.load(open(after_path))['results']
    print(speedup_table([(base[r['scenario']], r) for r in after if r['scenario'] in base]))


def best_of(runs):
    best = dict(min(runs, key=lambda r: r['run_s']))
    best['all_run_s'] = [r['run_s'] for r in runs]
    best['ok'] = all(r['ok'] for r in runs)
    floors = [r['floor_s'] for r in runs if r.get('floor_s') is not None]
    best['floor_s'] = min(floors) if floors else None
    return best


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--child':
        _child(sys.argv[2], int(sys.argv[3]))
        return

    from graphs import SCENARIOS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('scenarios', nargs='*', help=f'subset of: {", ".join(SCENARIOS)}')
    ap.add_argument('--repeat', type=int, default=3, help='runs per scenario, best run is reported')
    ap.add_argument('--scale', type=float, default=1.0, help='multiply default message counts')
    ap.add_argument('--n', type=int, default=None, help='override the message count for all scenarios')
    ap.add_argument('--timeout', type=float, default=900)
    ap.add_argument('--json', help='write results to this file')
    ap.add_argument('--compare', nargs=2, metavar=('BASE', 'AFTER'))
    ap.add_argument('--baseline-src', help='also run every scenario against this livenodes source dir '
                    '(e.g. a worktree of main), interleaved with the current one, and print a speedup table')
    args = ap.parse_args()

    if args.compare:
        compare(*args.compare)
        return

    names = args.scenarios or list(SCENARIOS)
    info = machine_info()
    print(info)
    print(HEADER)
    results, baseline = [], []
    for name in names:
        n = args.n or max(1, int(SCENARIOS[name][2] * args.scale))
        runs, base_runs = [], []
        for _ in range(args.repeat):
            if args.baseline_src:
                base_runs.append(run_one(name, n, args.timeout, src=args.baseline_src))
            runs.append(run_one(name, n, args.timeout))
        if base_runs:
            baseline.append(best_of(base_runs))
            print(fmt_row(baseline[-1], 'base: '), flush=True)
        results.append(best_of(runs))
        print(fmt_row(results[-1], 'new:  ' if base_runs else ''), flush=True)

    if baseline:
        # the floor is the same user code: use the lower measurement for both
        for b, r in zip(baseline, results):
            if r.get('floor_s') is not None and b.get('floor_s') is not None:
                r['floor_s'] = b['floor_s'] = min(r['floor_s'], b['floor_s'])
        print()
        print(speedup_table(list(zip(baseline, results))))
    if args.json:
        with open(args.json, 'w') as f:
            json.dump(dict(machine=info, results=results, baseline=baseline or None), f, indent=1)
    if not all(r['ok'] for r in results + baseline):
        sys.exit(1)


if __name__ == '__main__':
    main()
