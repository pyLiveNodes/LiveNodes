"""Assigning nodes to hosts (pure functions, no I/O).

See docs/advanced/distributed_hosts.md, "Placement". In short: pinned nodes go where they are pinned;
unpinned nodes form units (one per process key, or one per node in the main process) that go to a host
which has every node class of the unit installed, chosen greedily by CPU load and cross-host
connections. Unpinned views stay on the starting machine.
"""
from dataclasses import dataclass, field

LOCAL = 'local'
# cost of one connection to an already placed node on another host, in nodes of load on an average host
EDGE_WEIGHT = 1.0


class PlacementError(ValueError):
    pass


@dataclass
class NodeDesc:
    name: str
    key: str  # registry key of the node class
    pin: str = ''  # host part of compute_on ('' = any)
    process: str = ''
    is_view: bool = False
    is_mpl_view: bool = False
    package: str = ''


@dataclass
class HostDesc:
    key: str  # unique (LOCAL for the starting machine)
    name: str
    aliases: set = field(default_factory=set)
    cpu_count: int = 1
    display: bool = False
    nodes: object = None  # set of class keys, None = everything (the starting machine)

    def has(self, key):
        return self.nodes is None or key in self.nodes


def topo_order(names, edges):
    """Kahn's algorithm over node names; nodes on cycles are appended in name order."""
    parents = {n: set() for n in names}
    # sets: two connections between the same pair of nodes (two ports) are one dependency
    children = {n: set() for n in names}
    for emit, recv in edges:
        if emit in parents and recv in parents and emit != recv:
            parents[recv].add(emit)
            children[emit].add(recv)
    remaining = {n: len(p) for n, p in parents.items()}
    ready = sorted(n for n, c in remaining.items() if c == 0)
    order = []
    while ready:
        n = ready.pop(0)
        order.append(n)
        for c in sorted(children[n]):
            remaining[c] -= 1
            if remaining[c] == 0:
                ready.append(c)
    seen = set(order)
    order += sorted(n for n in names if n not in seen)
    return {n: i for i, n in enumerate(order)}


def resolve_pin(pin, hosts, unavailable=None):
    if pin.lower() == LOCAL:
        return hosts[0]
    matches = [h for h in hosts if pin in h.aliases or pin == h.name or pin == h.key]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise PlacementError(f"Host '{pin}' is ambiguous: {', '.join(h.name for h in matches)} (pin by address:port or id)")
    reason = (unavailable or {}).get(pin)
    if reason:
        raise PlacementError(f"Host '{pin}' is not usable: {reason}")
    known = ', '.join(h.name for h in hosts[1:]) or 'none'
    raise PlacementError(f"Host '{pin}' was not found (discovered hosts: {known}). Is `livenodes host` running there, "
                         "with --lan if it is another machine, and the same token?")


def plan(nodes, hosts, edges, render_remote=(), local_compute=True, unavailable=None):
    """-> ({node name: host key}, [warnings])

    nodes: [NodeDesc]; hosts: [HostDesc] with the starting machine first; edges: [(emit name, recv name)];
    render_remote: names of view nodes that draw on their (remote) host; unavailable: {host alias: reason}
    for hosts that were found but can't be used (e.g. failed authentication).
    """
    if not hosts or hosts[0].key != LOCAL:
        raise ValueError('the starting machine must be the first host')
    render_remote = set(render_remote)
    unknown = render_remote - {n.name for n in nodes}
    if unknown:
        raise PlacementError(f'render_remote names unknown nodes: {sorted(unknown)}')
    warnings = []
    by_name = {n.name: n for n in nodes}
    order = topo_order(list(by_name), edges)
    neighbours = {n: [] for n in by_name}
    for emit, recv in edges:
        if emit in neighbours and recv in neighbours:
            neighbours[emit].append(recv)
            neighbours[recv].append(emit)

    placement = {}
    load = {h.key: 0 for h in hosts}
    avg_cpu = sum(max(1, h.cpu_count) for h in hosts) / len(hosts)

    def check(node, host):
        if not host.has(node.key):
            pkg = f" (package {node.package})" if node.package else ''
            raise PlacementError(f"{node.name} is pinned to host '{host.name}', which doesn't have its node class "
                                 f"'{node.key}'{pkg} installed")
        if node.name in render_remote:
            if host.key == LOCAL:
                raise PlacementError(f'{node.name}: render_remote needs the view on another host, it is placed on the '
                                     'starting machine')
            if not host.display:
                raise PlacementError(f"{node.name}: render_remote, but host '{host.name}' reports no display")
            if not node.is_mpl_view:
                raise PlacementError(f'{node.name}: only matplotlib views (View_MPL) can render remotely')

    # 1. pinned nodes
    for node in nodes:
        if node.pin:
            host = resolve_pin(node.pin, hosts, unavailable)
            check(node, host)
            placement[node.name] = host.key
            load[host.key] += 1
        elif node.is_view and node.name not in render_remote:
            # 2. unpinned views draw on the starting machine: run them there
            placement[node.name] = LOCAL
            load[LOCAL] += 1

    # 3. units of unpinned nodes
    units = {}
    for node in nodes:
        if node.name in placement:
            continue
        key = ('process', node.process) if node.process else ('node', node.name)
        units.setdefault(key, []).append(node)
    unit_list = sorted(units.values(), key=lambda unit: min(order[n.name] for n in unit))

    # 4. greedy
    for unit in unit_list:
        names = {n.name for n in unit}
        needs_display = any(n.name in render_remote for n in unit)
        eligible = [h for h in hosts if all(h.has(n.key) for n in unit)
                    and (not needs_display or (h.key != LOCAL and h.display))]
        if not local_compute and not needs_display:
            remote = [h for h in eligible if h.key != LOCAL]
            if remote:
                eligible = remote
            else:
                warnings.append(f"no other host can run {', '.join(sorted(names))}: running it on the starting machine")
        if not eligible:
            if needs_display:
                raise PlacementError(f"no host with a display can run {', '.join(sorted(names))} (render_remote)")
            raise PlacementError(f"no host can run {', '.join(sorted(names))}")
        best, best_score = None, None
        for host in eligible:
            cross = sum(1 for n in names for other in neighbours[n]
                        if other in placement and placement[other] != host.key)
            # load in nodes, scaled by the host's CPUs relative to the average host
            score = (load[host.key] + len(unit)) * avg_cpu / max(1, host.cpu_count) + EDGE_WEIGHT * cross
            if best_score is None or score < best_score - 1e-9:
                best, best_score = host, score
        for n in unit:
            if n.name in render_remote:
                check(n, best)
            placement[n.name] = best.key
        load[best.key] += len(unit)
    return placement, warnings


def check_reachability(placement, edges, hosts_by_key):
    """A host known only by a loopback address can't take data from a host on another machine."""
    from .discovery import is_loopback
    problems = []
    for emit, recv in edges:
        he, hr = placement[emit], placement[recv]
        if he == hr or LOCAL in (he, hr):
            continue
        a, b = hosts_by_key[he], hosts_by_key[hr]
        if is_loopback(b.address) != is_loopback(a.address):
            loop = b if is_loopback(b.address) else a
            problems.append(f"'{a.name}' and '{b.name}' can't exchange data: '{loop.name}' is only reachable via loopback "
                            "(start it with --lan or give its LAN address)")
    return sorted(set(problems))
