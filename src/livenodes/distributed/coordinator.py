"""Starting a graph across hosts (Graph.start_all(distributed=...)): discovery, placement, wiring."""
import logging
import os
import secrets
import threading
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from livenodes.components.computer import Processor_process, parse_location
from livenodes.components.computer.utils import local_location
from livenodes.components.bridges import Multiprocessing_Data_Storage

from . import auth, capabilities, codec, discovery, placement as placement_mod, wire
from .bridge_network import Bridge_network
from .remote import Processor_remote

logger = logging.getLogger('livenodes')


class DistributedError(RuntimeError):
    pass


class RemoteHostLost(DistributedError):
    """A host disappeared while the graph ran (see Graph.errors)."""


@dataclass
class DistributedConfig:
    hosts: tuple = ()  # explicit 'addr[:port]' entries (in addition to discovery)
    lan: bool = True  # UDP broadcast discovery
    discovery_timeout: float = 0.5
    token: object = None  # default: LIVENODES_TOKEN / token file
    allow_pickle: bool = False
    render_remote: tuple = ()
    local_compute: bool = True
    udp_targets: tuple = ('255.255.255.255',)
    udp_port: int = discovery.DISCOVERY_PORT
    connect_timeout: float = 3.0
    limits: object = None

    @classmethod
    def from_arg(cls, arg):
        if isinstance(arg, cls):
            return arg
        if arg is True:
            return cls()
        if isinstance(arg, dict):
            return cls(**arg)
        raise TypeError(f'distributed must be True, a dict or DistributedConfig, got {arg!r}')


def consumed_log_level(log):
    """The lowest level a record of ``log`` must have to reach any handler. Front ends often set the logger
    (or root) to DEBUG and filter in their handlers (LN-Studio does): forwarding the logger's own level
    would make remote nodes produce, and ship over the network, debug output nobody shows."""
    effective = log.getEffectiveLevel()
    levels = []
    current = log
    while current is not None:
        for handler in current.handlers:
            levels.append(max(handler.level, effective))
        if not current.propagate:
            break
        current = current.parent
    if not levels:
        # logging's last resort handler (WARNING)
        return max(effective, logging.lastResort.level if logging.lastResort else logging.WARNING)
    return min(levels)


def env_default():
    return os.environ.get('LIVENODES_DISTRIBUTED', '').strip().lower() in ('1', 'true', 'yes', 'on')


@dataclass
class RemoteHost:
    entry: discovery.HostEntry
    caps: dict
    key: str = ''
    sessions: list = field(default_factory=list)

    @property
    def name(self):
        return self.caps.get('name') or self.entry.name or self.entry.endpoint

    @property
    def address(self):
        return self.entry.address

    @property
    def port(self):
        return self.entry.port

    def aliases(self):
        return {self.name, self.caps.get('id', ''), self.address, self.entry.endpoint} - {''}

    def describe(self):
        caps = self.caps
        return (f"{self.name} ({self.entry.endpoint}, livenodes {caps.get('livenodes')}, python {caps.get('python')}, "
                f"{caps.get('cpu_count')} CPUs, display {'yes' if caps.get('display') else 'no'}, "
                f"{len(caps.get('nodes', {}))} node classes)")


def _control_request(entry, key, msg, timeout, limits, reply_timeout=None):
    sock = auth.connect(entry.address, entry.port, key, b'control', timeout, auth.client_tls_context())
    conn = wire.FrameConn(sock, limits.max_frame, peer=entry.endpoint)
    try:
        sock.settimeout(reply_timeout or max(timeout, limits.heartbeat_timeout))
        conn.send_control(msg)
        reply = conn.recv_control()
    finally:
        conn.close()
    if not reply.get('ok'):
        raise DistributedError(f"{entry.endpoint}: {reply.get('error')}")
    return reply


def connect_hosts(cfg, key, limits):
    """Discover candidates and fetch their capabilities (authenticated) -> ([RemoteHost], {alias: reason})"""
    entries = discovery.candidates(hosts=cfg.hosts, lan=cfg.lan, timeout=cfg.discovery_timeout,
                                   udp_targets=cfg.udp_targets, udp_port=cfg.udp_port)

    def fetch(entry):
        try:
            return entry, _control_request(entry, key, {'op': 'caps'}, cfg.connect_timeout, limits)['caps'], None
        except Exception as err:
            return entry, None, err

    if entries:
        with ThreadPoolExecutor(max_workers=min(16, len(entries))) as pool:
            results = list(pool.map(fetch, entries))
    else:
        results = []
    hosts, unavailable = select_hosts(results)
    return hosts, unavailable


def select_hosts(results):
    """[(entry, caps or None, error or None)] -> ([RemoteHost], {alias: reason}). One host per id it
    reported after authenticating (a host found under its loopback and its LAN address: the LAN one, so
    other hosts can reach it too). Aliases of failed entries never shadow an authenticated host (a spoofed
    discovery reply may claim a real host's name or id)."""
    by_id, order, unavailable = {}, [], {}
    for entry, caps, err in results:
        label = entry.name or entry.endpoint
        if err is not None:
            reason = str(err) if isinstance(err, auth.AuthError) else f'unreachable ({err!r})'
            logger.warning(f'Skipping host {label} ({entry.endpoint}): {reason}')
            for alias in (entry.name, entry.endpoint, entry.address, entry.id):
                if alias:
                    unavailable[alias] = reason
            continue
        if caps.get('protocol') != wire.PROTOCOL_VERSION:
            reason = f"speaks protocol {caps.get('protocol')}, we speak {wire.PROTOCOL_VERSION}"
            logger.warning(f'Skipping host {label}: {reason}')
            unavailable[label] = reason
            continue
        host_id = caps.get('id') or entry.endpoint
        known = by_id.get(host_id)
        if known is None:
            by_id[host_id] = RemoteHost(entry=entry, caps=caps, key=host_id)
            order.append(host_id)
        elif discovery.is_loopback(known.entry.address) and not discovery.is_loopback(entry.address):
            known.entry = entry
    hosts = [by_id[h] for h in order]
    usable = set()
    for host in hosts:
        usable |= host.aliases()
    for alias in usable:
        unavailable.pop(alias, None)
    return hosts, unavailable


def discover(timeout=0.5, hosts=(), lan=True, token=None, **kwargs):
    """Discover hosts and fetch their capabilities -> [RemoteHost] (hosts that fail authentication are
    skipped with a warning)."""
    cfg = DistributedConfig(hosts=tuple(hosts), lan=lan, discovery_timeout=timeout, token=token, **kwargs)
    key = auth.derive_key(cfg.token if cfg.token is not None else auth.load_token()[0])
    return connect_hosts(cfg, key, wire.Limits())[0]


class DistributedRun:
    """Plans and wires one distributed run; Graph drives the computers it returns."""

    def __init__(self, graph, cfg):
        self.graph = graph
        self.cfg = cfg
        self.limits = cfg.limits or wire.Limits()
        self.placement = {}
        self.hosts = {}
        self.errors = []
        self.failed = threading.Event()
        self.remotes = []
        self.local_network_bridges = []

    def _on_lost(self, remote, msg):
        self.errors.append(msg)
        self.failed.set()

    def build_computers(self, start_timeout=30, stop_timeout=30, close_timeout=30):
        try:
            return self._build(start_timeout, stop_timeout, close_timeout)
        except BaseException:
            self.close()
            raise

    def _build(self, start_timeout, stop_timeout, close_timeout):
        cfg = self.cfg
        token = cfg.token if cfg.token is not None else auth.load_token()[0]
        key = auth.derive_key(token)
        nodes = self.graph.nodes
        by_name = {str(n): n for n in nodes}

        # --- discovery and capabilities
        remote_hosts, unavailable = connect_hosts(cfg, key, self.limits)
        logger.info('Hosts: ' + ('; '.join(h.describe() for h in remote_hosts) or 'none found'))
        self.hosts = {h.key: h for h in remote_hosts}

        # --- placement
        from livenodes.viewer import View, View_MPL
        descs = []
        for n in nodes:
            pin, process, _ = parse_location(n.compute_on)
            descs.append(placement_mod.NodeDesc(
                name=str(n), key=capabilities.node_key(n), pin=pin, process=process, is_view=isinstance(n, View),
                is_mpl_view=isinstance(n, View_MPL), package=capabilities.node_package(n)[0]))
        host_descs = [placement_mod.HostDesc(key=placement_mod.LOCAL, name='local', aliases={'local'},
                                             cpu_count=os.cpu_count() or 1, display=capabilities.has_display())]
        for h in remote_hosts:
            host_descs.append(placement_mod.HostDesc(key=h.key, name=h.name, aliases=h.aliases(),
                                                     cpu_count=int(h.caps.get('cpu_count') or 1),
                                                     display=bool(h.caps.get('display')),
                                                     nodes=set(h.caps.get('nodes', {}))))
        edges = [(str(c._emit_node), str(c._recv_node)) for n in nodes for c in n.input_connections]
        plan, warnings = placement_mod.plan(descs, host_descs, edges, render_remote=cfg.render_remote,
                                            local_compute=cfg.local_compute, unavailable=unavailable)
        for w in warnings:
            logger.warning(w)
        problems = placement_mod.check_reachability(plan, edges, self.hosts)
        if problems:
            raise DistributedError('; '.join(problems))
        self._check_versions(plan, by_name)
        self.placement = {name: ('local' if hk == placement_mod.LOCAL else self.hosts[hk].name)
                          for name, hk in plan.items()}
        width = max((len(n) for n in plan), default=10)
        logger.info('Placement:\n' + '\n'.join(f'  {n:<{width}}  ->  {self.placement[n]}' for n in sorted(plan)))

        # --- sessions
        used = sorted({hk for hk in plan.values() if hk != placement_mod.LOCAL})
        sessions = {}
        for hk in used:
            host = self.hosts[hk]
            # the daemon starts a Python process for the session: allow it a while
            port = _control_request(host.entry, key, {'op': 'session'}, cfg.connect_timeout, self.limits,
                                    reply_timeout=60)['port']
            sock = auth.connect(host.address, port, key, b'session', max(cfg.connect_timeout, 10),
                                auth.client_tls_context())
            conn = wire.FrameConn(sock, self.limits.max_frame, peer=host.name)
            views = {name: by_name[name] for name, h in plan.items()
                     if h == hk and isinstance(by_name[name], View) and name not in cfg.render_remote}
            remote = Processor_remote(host, conn, self.limits, views=views, on_lost=self._on_lost,
                                      start_timeout=start_timeout, stop_timeout=stop_timeout,
                                      close_timeout=close_timeout)
            remote.nodes = [name for name, h in plan.items() if h == hk]
            sessions[hk] = remote
            self.remotes.append(remote)

        # --- wiring
        run_id = secrets.token_bytes(16)
        run_key = auth.derive_run_key(key, run_id)
        local_pickle = bool(cfg.allow_pickle)

        def allows_pickle(hk):
            return local_pickle and (hk == placement_mod.LOCAL or bool(self.hosts[hk].caps.get('allow_pickle')))

        def host_name(hk):
            return 'local' if hk == placement_mod.LOCAL else self.hosts[hk].name

        specs = {hk: {'nodes': [], 'connections': [], 'inputs': [], 'outputs': []} for hk in used}
        local_nodes = [n for n in nodes if plan[str(n)] == placement_mod.LOCAL]
        bridges = {str(n): {'emit': defaultdict(list), 'recv': {}} for n in local_nodes}
        all_local_bridges = set()
        local_senders = []  # (bridge, receiving host key, bridge id)
        remote_senders = defaultdict(list)  # sending host -> [(bridge id, receiving host key)]
        receiver_ports = {}  # bridge id -> port

        for n in nodes:
            hk = plan[str(n)]
            if hk != placement_mod.LOCAL:
                try:
                    settings = n._node_settings()
                    codec.encode(settings)
                except codec.EncodeError as err:
                    raise DistributedError(f"the settings of {n} can't be sent to host '{host_name(hk)}': {err}") from err
                except Exception as err:
                    raise DistributedError(f'could not read the settings of {n}: {err!r}') from err
                specs[hk]['nodes'].append({'name': str(n), 'class': type(n).__name__, 'settings': settings,
                                           'location': local_location(n.compute_on)})

        for n in nodes:
            for con in n.input_connections:
                emit, recv = con._emit_node, con._recv_node
                he, hr = plan[str(emit)], plan[str(recv)]
                emit_port, recv_port = con._emit_port.key, con._recv_port.key
                if he == hr:
                    if he == placement_mod.LOCAL:
                        send, rcv = Multiprocessing_Data_Storage.resolve_bridge_between(
                            local_location(emit.compute_on), local_location(recv.compute_on), con)
                        bridges[str(emit)]['emit'][emit_port].append(send)
                        bridges[str(recv)]['recv'][recv_port] = rcv
                        all_local_bridges.add(send)
                    else:
                        specs[he]['connections'].append({'emit_node': str(emit), 'emit_port': emit_port,
                                                         'recv_node': str(recv), 'recv_port': recv_port})
                    continue
                bid = uuid.uuid4().hex
                pickle_ok = allows_pickle(he) and allows_pickle(hr)
                if hr == placement_mod.LOCAL:
                    bind = sessions[he].conn.sock.getsockname()[0]
                    bridge = Bridge_network(_from=f'{host_name(he)}@{local_location(emit.compute_on)}',
                                            _to=local_location(recv.compute_on), bridge_id=bid, run_key=run_key,
                                            mode='recv', limits=self.limits, allow_pickle=pickle_ok, bind=bind,
                                            peer_name=f'{emit} on {host_name(he)}')
                    bridges[str(recv)]['recv'][recv_port] = bridge
                    all_local_bridges.add(bridge)
                    self.local_network_bridges.append(bridge)
                    receiver_ports[bid] = bridge.port
                else:
                    specs[hr]['inputs'].append({'bridge': bid, 'recv_node': str(recv), 'recv_port': recv_port,
                                                'emit_node': str(emit), 'emit_port': emit_port,
                                                'emit_location': f'{host_name(he)}@{local_location(emit.compute_on)}',
                                                'peer': f'{emit} on {host_name(he)}', 'allow_pickle': pickle_ok})
                if he == placement_mod.LOCAL:
                    bridge = Bridge_network(_from=local_location(emit.compute_on),
                                            _to=f'{host_name(hr)}@{local_location(recv.compute_on)}', bridge_id=bid,
                                            run_key=run_key, mode='send', limits=self.limits, allow_pickle=pickle_ok,
                                            peer_name=f'{recv} on {host_name(hr)}')
                    bridges[str(emit)]['emit'][emit_port].append(bridge)
                    all_local_bridges.add(bridge)
                    self.local_network_bridges.append(bridge)
                    local_senders.append((bridge, hr, bid))
                else:
                    specs[he]['outputs'].append({'bridge': bid, 'emit_node': str(emit), 'emit_port': emit_port,
                                                 'recv_node': str(recv), 'recv_port': recv_port,
                                                 'recv_location': f'{host_name(hr)}@{local_location(recv.compute_on)}',
                                                 'peer': f'{recv} on {host_name(hr)}', 'allow_pickle': pickle_ok})
                    remote_senders[he].append((bid, hr))

        # phase 1: every host builds its nodes and receivers, and reports the receivers' ports
        log_level = consumed_log_level(logger)
        for hk, remote in sessions.items():
            spec = specs[hk]
            draw_forward = [name for name in remote.views]
            render_remote = [name for name in cfg.render_remote if plan.get(name) == hk]
            reply = remote.request('prepare', max(start_timeout, 120), run_id=run_id, limits=self.limits.to_dict(),
                                   log_level=log_level, draw_forward=draw_forward, render_remote=render_remote, **spec)
            receiver_ports.update(reply.get('ports', {}))

        # phase 2: tell every sender where its receiver listens
        def receiver_address(hr, he):
            if hr == placement_mod.LOCAL:
                # the address of this machine as the sending host reaches it
                return sessions[he].conn.sock.getsockname()[0]
            return self.hosts[hr].address

        for bridge, hr, bid in local_senders:
            bridge.set_peer(self.hosts[hr].address, receiver_ports[bid])
        for he, remote in sessions.items():
            peers = {bid: [receiver_address(hr, he), receiver_ports[bid]] for bid, hr in remote_senders[he]}
            remote.request('connect', start_timeout, peers=peers)

        # local computers (the remote ones are set up by Graph through Processor_remote.setup)
        for n in local_nodes:
            n.locked.set()
        computers = []
        if local_nodes:
            locations = [parse_location(local_location(n.compute_on)) for n in local_nodes]
            computers = Processor_process.group_factory(
                items=[(proc, thread, n) for (_, proc, thread), n in zip(locations, local_nodes)],
                bridges=bridges, start_timeout=start_timeout, stop_timeout=stop_timeout, close_timeout=close_timeout)
        return computers + list(sessions.values()), all_local_bridges

    def _check_versions(self, plan, by_name):
        for name, hk in plan.items():
            if hk == placement_mod.LOCAL:
                continue
            node = by_name[name]
            package, version = capabilities.node_package(node)
            remote = self.hosts[hk].caps.get('nodes', {}).get(capabilities.node_key(node), {})
            if version and remote.get('version') and remote['version'] != version:
                logger.warning(f"{name}: {package} {version} here, {remote['version']} on host '{self.hosts[hk].name}'")

    def close(self):
        """Tear down what is left (connections of remote computers, local network bridges)."""
        for remote in self.remotes:
            try:
                remote.shutdown()
            except Exception:
                pass
        for bridge in self.local_network_bridges:
            try:
                bridge.abort()
            except Exception:
                pass
        self.local_network_bridges = []
