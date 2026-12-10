[![Format and Test](https://github.com/pyLiveNodes/LiveNodes/actions/workflows/format_test.yml/badge.svg)](https://github.com/pyLiveNodes/LiveNodes/actions/workflows/format_test.yml)
[![Publish](https://github.com/pyLiveNodes/LiveNodes/actions/workflows/publish.yml/badge.svg)](https://github.com/pyLiveNodes/LiveNodes/actions/workflows/publish.yml)


# Livenodes

Livenodes are small units of computation for digital signal processing in python. They are connected multiple synced channels to create complex graphs for real-time applications. Each node may provide a GUI or Graph for live interaction and visualization.

LN-Studio is a GUI Application to create, run and debug these graphs based on QT5.

Any contribution is welcome! These projects take more time, than I can muster, so feel free to create issues for everything that you think might work better and feel free to create a MR for them as well!

Have fun and good coding!

Yale

## Citation

If you use Livenodes and/or LN-Studio in your research, please cite it as follows:

As of 2024 there is no dedicated paper to LiveNodes yet. I'm working on it. But for now, please cite the following paper:
```
@inproceedings{hartmann2022demo,
  title = {Interactive and Interpretable Online Human Activity Recognition},
  author = {Hartmann, Yale and Liu, Hui and Schultz, Tanja},
  booktitle = {PERCOM 2022 - 20th IEEE International Conference on Pervasive Computing and Communications Workshops and other Affiliated Events (PerCom Workshops)},
  year = {2022},
  pages = {109--111},
  doi = {10.1109/PerComWorkshops53856.2022.9767207},
  url = {https://www.csl.uni-bremen.de/cms/images/documents/publications/HartmannLiuSchultz_PERCOM2022.pdf},
}
```

# Installation

```
pip install Livenodes
```


# Distributed graphs

One graph can run across several machines. Each worker machine needs livenodes plus the node packages
the graph uses there, and one command; the starting machine needs one flag.

**1. On every worker machine**

```
pip install livenodes ln_matplotlib ...      # the node packages this machine should run
livenodes host --lan                         # or, in Python: livenodes.distributed.serve(lan=True)
```

The first `livenodes host` creates a token in `~/.config/livenodes/token` and prints it. Every machine
of the setup, the starting one included, needs the same token: copy the file, or set
`LIVENODES_TOKEN` (`livenodes token` prints it again). Without `--lan` a host only accepts connections
from its own machine. `--name lab-pc` sets the name used for pins (default: the hostname).
`livenodes hosts` lists the hosts this machine can see and what they can run.

**2. Start the graph distributed**

```
livenodes run graph.yml --distributed                   # CLI
livenodes run graph.yml --host 10.0.0.5 --host pi:47810 # explicit hosts (no broadcast needed)
```

```python
graph = Graph(start_node=pipeline)
graph.start_all(distributed=True)                       # or graph.run_in_script(distributed=True)
print(graph.placement)                                  # {'Filter [Filter]': 'lab-pc', ...}
graph.join_all(); graph.stop_all()
```

In LN-Studio, enable *Distributed* before running the graph (or set `LIVENODES_DISTRIBUTED=1`, which
makes `distributed=True` the default everywhere).

Hosts are found on the LAN (UDP broadcast) and on the local machine; nodes are placed only where their
node class is installed. To place a node yourself, give `compute_on` a host part:
`"lab-pc@1:1"` (process 1, thread 1 on lab-pc), `"lab-pc@"` (anywhere on lab-pc) or `"local@..."`
(the starting machine). Unpinned nodes are spread by CPU count while keeping connected nodes together;
nodes sharing a process key (`"2:1"`, `"2:3"`) stay together; `distributed=dict(local_compute=False)`
keeps them off the starting machine.

Views (matplotlib/Qt nodes) draw on the starting machine: unpinned views run there, and views pinned to
another host send their draw state back, so LN-Studio shows them as usual. To draw on the host instead
(it needs a display; matplotlib views only), use `distributed=dict(render_remote=["Plot [Draw_lines]"])`
or `--render-remote "Plot [Draw_lines]"`.

Logs and errors of remote nodes show up on the starting machine, prefixed with the host name. If a host
disappears while the graph runs, `graph.errors` names it, `join_all()` returns and `run_in_script`
raises `RemoteHostLost`; nothing hangs.

**Trust model.** A host runs whatever installed nodes it is asked to, with any settings, so whoever has
the token can run code on that machine as the user who started `livenodes host`. Treat the token like a
password. Every connection is authenticated with it (mutual HMAC challenge-response; the token itself is
never sent), hosts listen on localhost unless started with `--lan`, nothing is decoded before
authentication, and data is sent in a safe binary format (pickle only with `allow_pickle=True` on the
starting machine *and* `--allow-pickle` on the hosts). Code is never shipped or installed: install the
node packages on each host yourself. Without TLS, connections are authenticated but not encrypted or
integrity protected; on networks you don't trust, set `LIVENODES_TLS_CERT`, `LIVENODES_TLS_KEY` and
`LIVENODES_TLS_CA` (certificates of one CA) on every machine to use mutual TLS.

Ports: TCP 47810 (`--port`), UDP 47810 for discovery, plus one ephemeral TCP port per connection
between hosts. Design and limits: [docs/advanced/distributed_hosts.md](docs/advanced/distributed_hosts.md).

# Performance 
To disable assertion checks for types etc use
```
PYTHONOPTIMIZE=1 lns
```

# Benchmarks

`benchmarks/run.py` runs representative graphs (a chain of light nodes, fan-out/fan-in, and a
sensor -> window -> features -> classifier pipeline), all in one event loop, spread over threads and
over processes. It reports run time, messages per second, end-to-end latency for the paced scenario,
and the user-code floor (the same node code called directly, without the framework).

```
python benchmarks/run.py                                     # all scenarios, best of 3
python benchmarks/run.py chain_local --repeat 5
git worktree add /tmp/ln-main main                           # A/B against another checkout,
python benchmarks/run.py --baseline-src /tmp/ln-main/src     # runs interleaved per scenario
```

# Testing

1. `pip install -r requirements_setup.txt`
2. `tox -e py311` or `tox -e py312`
