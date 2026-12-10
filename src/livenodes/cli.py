"""`livenodes` command line: host daemon, host discovery, token, and running a graph file."""
import argparse
import logging
import sys


def _cmd_host(args):
    from .distributed.host import serve
    serve(lan=args.lan, port=args.port, name=args.name, imports=args.imports, allow_pickle=args.allow_pickle,
          bind=args.bind)
    return 0


def _cmd_hosts(args):
    from .distributed.coordinator import discover
    hosts = discover(timeout=args.timeout, hosts=args.host, lan=not args.no_lan)
    if not hosts:
        print('No hosts found (is `livenodes host` running, with --lan on other machines, and the same token?)')
        return 1
    for h in hosts:
        print(h.describe())
        if args.verbose:
            for key, info in sorted(h.caps.get('nodes', {}).items()):
                print(f"    {key:<32} {info.get('package')} {info.get('version') or ''}")
    return 0


def _cmd_token(args):
    from .distributed import auth
    token, created = auth.load_token(create=True)
    if created:
        print(f'Created {auth.token_path()}', file=sys.stderr)
    print(token.decode())
    return 0


def _cmd_run(args):
    import importlib
    from . import Graph, Node
    from .distributed.coordinator import env_default
    for module in args.imports:
        importlib.import_module(module)
    pipeline = Node.load(args.graph)
    graph = Graph(start_node=pipeline)
    distributed = None
    # any distributed option (or LIVENODES_DISTRIBUTED=1) makes the run distributed, with all options applied
    if args.distributed or args.host or args.render_remote or args.no_local_compute or env_default():
        distributed = dict(hosts=tuple(args.host), render_remote=tuple(args.render_remote),
                           local_compute=not args.no_local_compute, allow_pickle=args.allow_pickle,
                           lan=not args.no_lan)
    graph.run_in_script(timeout=args.timeout, distributed=distributed)
    if graph.placement:
        print('Placement: ' + ', '.join(f'{n} -> {h}' for n, h in sorted(graph.placement.items())))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog='livenodes', description='LiveNodes command line')
    parser.add_argument('-v', '--verbose', action='store_true', help='info level logging')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('host', help='make this machine a host for distributed graphs')
    p.add_argument('--lan', action='store_true', help='listen on all interfaces and answer LAN discovery '
                                                     '(default: this machine only)')
    p.add_argument('--port', type=int, default=47810, help='TCP port (0 = any free port)')
    p.add_argument('--bind', default=None, help='address to listen on (overrides --lan)')
    p.add_argument('--name', default=None, help='host name used for pins (default: hostname)')
    p.add_argument('--import', dest='imports', action='append', default=[],
                   help='module to import (registers node classes that are not installed as entry points)')
    p.add_argument('--allow-pickle', action='store_true',
                   help='accept pickled values from authenticated peers that also allow it (off by default)')
    p.set_defaults(fn=_cmd_host)

    p = sub.add_parser('hosts', help='list discovered hosts and their capabilities')
    p.add_argument('--host', action='append', default=[], help='explicit host address[:port]')
    p.add_argument('--timeout', type=float, default=0.5)
    p.add_argument('--no-lan', action='store_true', help='no UDP broadcast')
    p.set_defaults(fn=_cmd_hosts)

    p = sub.add_parser('token', help='print the shared token (created on first use)')
    p.set_defaults(fn=_cmd_token)

    p = sub.add_parser('run', help='run a graph file (.yml)')
    p.add_argument('graph')
    p.add_argument('--distributed', action='store_true', help='spread the graph over discovered hosts')
    p.add_argument('--host', action='append', default=[], help='explicit host address[:port] (implies --distributed)')
    p.add_argument('--render-remote', action='append', default=[], metavar='NODE',
                   help='draw this view on its host instead of here ("Name [Class]")')
    p.add_argument('--no-local-compute', action='store_true', help='keep unpinned nodes off this machine')
    p.add_argument('--allow-pickle', action='store_true')
    p.add_argument('--no-lan', action='store_true', help='no UDP broadcast discovery')
    p.add_argument('--import', dest='imports', action='append', default=[])
    p.add_argument('--timeout', type=float, default=None)
    p.set_defaults(fn=_cmd_run)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format='%(asctime)s %(levelname)s %(message)s')
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return 130
    except Exception as err:
        from .distributed.auth import AuthError
        from .distributed.coordinator import DistributedError
        from .distributed.placement import PlacementError
        if isinstance(err, (AuthError, DistributedError, PlacementError)):
            print(f'livenodes: {err}', file=sys.stderr)
            return 1
        raise


if __name__ == '__main__':
    sys.exit(main())
