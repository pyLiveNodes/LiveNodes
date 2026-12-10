"""What a host can run: node classes, package versions, Python/livenodes version, CPUs, display."""
import functools
import os
import platform
import sys
from importlib import metadata

from . import wire


def livenodes_version():
    try:
        return metadata.version('livenodes')
    except metadata.PackageNotFoundError:
        return 'unknown'


def has_display():
    if sys.platform.startswith('linux') or 'bsd' in sys.platform:
        return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    return True


@functools.lru_cache(maxsize=1)
def _packages_distributions():
    # scans every installed distribution: slow, do it once
    try:
        return metadata.packages_distributions()
    except Exception:
        return {}


@functools.lru_cache(maxsize=None)
def _module_distribution(module):
    top = module.split('.')[0]
    try:
        dists = _packages_distributions().get(top) or []
    except Exception:
        dists = []
    for dist in dists:
        try:
            return dist, metadata.version(dist)
        except metadata.PackageNotFoundError:
            continue
    return top, None


def installed_nodes(registry=None):
    """{registry key: {'package': distribution, 'version': version}} for every node class this process can
    instantiate: the livenodes.nodes entry points (read without importing them) plus classes registered
    manually (e.g. by --import modules)."""
    from importlib.metadata import entry_points
    nodes = {}
    for ep in entry_points(group='livenodes.nodes'):
        dist = getattr(ep, 'dist', None)
        nodes[ep.name.lower()] = {'package': dist.name if dist else ep.value.split('.')[0],
                                  'version': dist.version if dist else None}
    if registry is None:
        from livenodes import get_registry
        registry = get_registry()
    for key, cls in registry.nodes.manually_registered.items():
        package, version = _module_distribution(getattr(cls, '__module__', '') or '')
        nodes[key.lower()] = {'package': package, 'version': version}
    return nodes


def node_key(node):
    """Registry key of a node instance's class (what a host needs installed to run it)."""
    return type(node).__name__.lower()


def node_package(node):
    return _module_distribution(type(node).__module__)


def local_capabilities(name, allow_pickle=False):
    return {
        'name': name,
        'protocol': wire.PROTOCOL_VERSION,
        'livenodes': livenodes_version(),
        'python': platform.python_version(),
        'platform': platform.platform(),
        'cpu_count': os.cpu_count() or 1,
        'display': has_display(),
        'allow_pickle': bool(allow_pickle),
        'nodes': installed_nodes(),
    }
