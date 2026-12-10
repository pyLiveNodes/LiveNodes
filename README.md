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
