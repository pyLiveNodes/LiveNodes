# Distributed hosts (design)

Status: first version, in `livenodes.distributed`. This page is the design record (updated after the
design review, see the end); the user guide is in the README ("Distributed graphs").

Goal: running parts of one graph on other machines should take one package install and one command per
machine, and one flag on the machine that starts the graph.

```
# every worker machine
pip install livenodes <the node packages the graph uses>
livenodes host --lan            # prints the shared token on first run

# starting machine (same token in LIVENODES_TOKEN or ~/.config/livenodes/token)
livenodes run graph.yml --distributed       # or graph.start_all(distributed=True), or the LN-Studio toggle
```

## Terms

- **coordinator**: the process that calls `Graph.start_all(distributed=...)` (the CLI, a script, or
  LN-Studio's executor process). It also runs the nodes placed on the starting machine ("local").
- **host daemon**: `livenodes host` / `livenodes.distributed.serve()`. Answers discovery and capability
  requests and starts one **session** subprocess per graph run.
- **session**: runs the nodes placed on its host for one run, with the existing computers (process,
  thread, local) underneath, driven by the coordinator over one control connection.

## Discovery

Three sources, merged and de-duplicated by address and port:

1. **Local registry** (always): every daemon writes `<runtime dir>/livenodes/hosts/<name>-<pid>.json`
   (name, address, port, pid; directory mode 0700) and removes it at exit. Finds hosts on the same
   machine, including loopback-only ones, with no network traffic. `LIVENODES_HOST_REGISTRY` overrides
   the directory (used by the tests).
2. **UDP broadcast** (LAN): daemons started with `--lan` answer a discovery datagram on UDP 47810. The
   coordinator broadcasts one request and collects replies for `discovery_timeout` (0.5 s). Replies carry
   only name, id, TCP port and protocol version. A request must be padded to at least 256 bytes and a
   reply is smaller, so the responder can't be used for traffic amplification.
3. **Explicit list**: `hosts=["10.0.0.5", "lab-pc:47810"]` or `LIVENODES_HOSTS`, for networks that drop
   broadcasts.

zeroconf/mDNS was considered and left out of the first version: UDP broadcast needs no dependency and
covers one LAN segment, which is the target. The discovery source is one function, so an mDNS source
can be added later behind an extra.

**Capabilities** are not broadcast: after discovery the coordinator connects to each daemon's TCP port,
authenticates (see Security) and asks for them, so the package list never leaves the machine
unauthenticated. They are: protocol and livenodes version, Python version, platform, CPU count, whether a
display is available (`DISPLAY`/`WAYLAND_DISPLAY` on Linux, always on macOS/Windows), and the installed
node classes with their distribution name and version (read from the `livenodes.nodes` entry points
without importing them, plus classes registered by `--import` modules).

## Placement

`compute_on` gains an optional host part: `"<host>@<process>:<thread>"`.

- `<host>` is a host name, id, address or `address:port`, or `local` for the starting machine.
- No host part (every existing graph): the node may be placed on any eligible host.
- The legacy four-part form `host:port:process:thread` still parses (host = `host:port`).
- `parse_location` returns `('', process, thread)` for locations without host (was `':'`).

Without `distributed`, a node with a host part fails fast with a message that says to enable it.

Algorithm (`livenodes.distributed.placement.plan`, pure function, unit tested):

1. Units: nodes pinned to a host are placed there (error if that host is unknown, failed authentication,
   or lacks the node class). Unpinned nodes are grouped into units by process key (`"2:1"` and `"2:3"`
   stay together); unpinned nodes in the main process (`""`, `"1"`) are one unit each.
2. Views: an unpinned view node is placed on the starting machine (its drawing has to end up there
   anyway, and this costs no draw forwarding).
3. Eligible hosts for a unit: every node class of the unit is installed there. Version differences are
   logged as warnings; a protocol version mismatch excludes the host.
4. Greedy in topological order (Kahn's algorithm; nodes on cycles follow in name order): score =
   (nodes on the host + nodes of the unit) × average CPUs / host CPUs + 1.0 × (connections to already
   placed nodes on other hosts). Lowest score wins, ties go to the starting machine. One cross-host
   connection costs as much as one node of load on an average host, so a chain is cut once or twice
   instead of ping-ponging, and work still spreads. Pins give full control; `local_compute=False` keeps
   unpinned nodes (but not unpinned views) off the starting machine.

The plan is logged as a table and kept on `graph.placement` (node → host).

## Transport and wire format

**Data plane**: one TCP connection per cross-host connection, directly between the two participants (no
relay through the coordinator). `Bridge_network` is a `Bridge_stream` subclass with two modes:

- receiver (host of the receiving node): a listening socket created before the computers fork (so it
  is inherited by the receiving computer; other processes close their copy, like
  `release_unused_pipe_ends`). The receiving node's event loop accepts, authenticates and reads it with an
  `asyncio.Protocol`.
- sender: a feeder thread in the sending process connects (at `ready_send`), authenticates and writes
  batches of frames, so `put()` never does network I/O on the node's loop.

The coordinator assigns each cross-host connection a bridge id, collects the receivers' ports from every
participant (phase 1, `prepare`), then hands each sender its peer address (phase 2, `connect`), before
any computer forks.

**Frames**: `<type:u8><length:u32 LE><payload>`. Types: CHALLENGE, AUTH, AUTH_OK, ERROR, DATA,
END_OF_STREAM, CONTROL, PING. The end of a stream is its own frame type, never an in-band value.

- Length is checked before allocating: 4 KiB before authentication, `max_frame` (64 MiB,
  `LIVENODES_NET_MAX_FRAME`) after. A larger frame is a protocol error and breaks the connection.
- A connection that ends inside a frame is a broken stream (logged), never a partial item.

**Values** (`livenodes.distributed.codec`): a small tagged binary format, no dependency: None, bool,
int (64 bit, bigger ones as decimal text), float, str, bytes, list, tuple, dict, numpy arrays (dtype
string from an allow-list without object/void, shape, raw C-order bytes; decoded zero-copy as writable
arrays over the frame buffer) and numpy scalars. Nesting depth and every length are checked against the
remaining buffer. msgpack was considered; it would add a dependency and still need custom ndarray
framing, while the values crossing ports are mostly arrays, lists and scalars.

**Pickle** is off by default. A data connection uses pickle for values the codec can't express only
if the coordinator (`allow_pickle=True`) *and* both of its hosts (`--allow-pickle`, advertised in their
capabilities) opted in; it is only ever read from connections that completed authentication. Control
connections never use pickle (draw states that the codec can't express are dropped with an error). Since
the token holder can already run any installed node there, this adds no new trust, but it widens the
attack surface if the token leaks, hence opt-in.

**Back-pressure, bounded buffers**

- sender: `put()` and `close()` never block the node's event loop (all nodes of a computer share it;
  blocking it could deadlock opposite-direction connections and delay stops). Encoded frames wait in an
  outbox; once it holds `send_buffer` bytes (16 MiB, `LIVENODES_NET_SEND_BUFFER`) the bridge is
  *congested*, and nodes with a network output wait asynchronously until it drained to half:
  producers between items, other nodes before taking their next input
  (`Multiprocessing_Data_Storage.wait_writable`, woken by the feeder thread). Other nodes on the same
  loop keep running and a stop is noticed. A node that emits regardless (e.g. a custom producer loop)
  can fill the outbox to 4 × `send_buffer`; beyond that items are dropped with an error, so memory stays
  bounded. The end of the stream is never dropped. Nodes without network outputs are unaffected (no
  extra work on their path).
- receiver: the protocol stops reading the socket (`pause_reading`) while more than `recv_entries`
  (256) entries or `recv_bytes` (16 MiB) are buffered for that input, counting both entries not yet
  handed out and entries handed out but not yet processed (`_read`, which grows when a sibling input
  lags), and resumes at half. So a slow receiver fills the TCP window, then the sender's outbox, then
  pauses the producer. Limitation: a node whose inputs carry very different ctr ranges may need larger
  `recv_entries` to find matching ctrs.

**Peer death**: the receiver treats a connection lost before END_OF_STREAM as the end of the stream
(and logs an error); the sender treats a send error as a broken pipe: it logs once, drops further items
and never blocks again. Sockets have keepalive on with short timers (10 s idle, 3 × 5 s probes). Process exit waits for a sender's feeder only while it
makes progress (bounded by `send_timeout`), so exit never hangs. A receiver whose sender never connects
gives up after `connect_timeout` (30 s) with an error and ends the stream.

**Control plane**: coordinator ↔ daemon (capabilities, open session) and coordinator ↔ session: same
framing, authenticated with the host token, CONTROL frames carry codec-encoded dicts (requests with ids
and replies, plus `log`, `draw` and `finished` events), PING every second in both directions. No frame
for `heartbeat_timeout` (10 s) means the peer is gone.

## Display handling

`View` nodes keep their mechanism: `_emit_draw` writes the latest draw state into shared memory,
the GUI process reads it.

- Default: unpinned views run on the starting machine, nothing changes.
- A view pinned to another host (its processing runs there): the session polls the view's shared memory
  (30 Hz, latest value wins, so a slow link drops frames instead of queueing them) and sends the state as
  a `draw` event. The coordinator writes it into its own copy of the view node with `_emit_draw`, i.e.
  into the shared memory LN-Studio's (or any GUI's) view already reads. Views need no changes.
- Remote rendering (optional): `render_remote=["Plot [Draw_lines]"]` keeps the drawing on the host. The
  session then opens a matplotlib window for those `View_MPL` nodes in its main thread. The host must
  report a display; placement checks it. Qt/Vispy views can't render remotely in this version
  (they are forwarded and a warning is logged).

## Lifecycle and failure handling

`Processor_remote` implements the computer interface (`setup`, `start`, `join`, `is_finished`,
`stop`, `close`) over the session's control connection, so `Graph` drives local and remote computers
the same way:

| Graph            | coordinator → session | session                                                 |
|------------------|-----------------------|---------------------------------------------------------|
| start_all (plan) | `prepare`, `connect`  | builds nodes from the registry (never ships code), bridges, reports receiver ports |
| setup            | `setup` → reply       | creates and sets up its computers (forks)               |
| start            | `start`               | starts them; sends `finished` once all finished         |
| stop_all         | `stop` → reply        | stops its computers                                     |
|                  | `close` → reply       | closes them, exits                                      |

- End of stream crosses hosts like any other bridge: a finished producer closes its network bridges,
  END_OF_STREAM frames end the receivers, downstream nodes finish, sessions report `finished`.
- Logs: the session forwards `livenodes` log records (at or above the coordinator's level, including
  those from its computer processes) as `log` events; the coordinator re-logs them prefixed with the host
  name. Node errors therefore show up on the starting machine.
- Host loss (control connection closed or heartbeat timeout before the session reported `finished`): the
  run is marked failed, `graph.errors` gets a message naming the host, `Graph.is_finished()` and
  `join_all()` return right away (even if other nodes would run forever), `run_in_script` raises
  `RemoteHostLost` after stopping everything. `stop_all` doesn't wait for replies from a lost host and
  aborts the starting machine's network bridges. Bridges from the lost host end their streams, bridges
  to it drop data. A connection that closes after `finished` is only a warning.
- Coordinator loss: a session whose control connection breaks stops and closes its computers and exits.
  Its forked computer processes don't hold the control socket (closed after fork) and, on Linux, die with
  the session (`PR_SET_PDEATHSIG`), so no orphaned runs are left on hosts.
- A failed start (prepare/connect/setup on any host) tears down everything opened so far.

## Security and trust model

A host runs graph code: anyone who can talk to it can instantiate any installed node class with any
settings, which for some nodes (file IO, Python expression nodes) amounts to running code as the host's
user. The design therefore treats **the token as full trust** and keeps everything else closed:

- Bind: daemons listen on 127.0.0.1 unless started with `--lan` (then 0.0.0.0 plus the UDP responder).
- Token: `LIVENODES_TOKEN`, else `~/.config/livenodes/token` (created with 32 random bytes and mode
  0600 on the first `livenodes host`, which prints it; `livenodes token` prints it again). Every machine
  of a deployment uses the same token.
- Mutual HMAC-SHA256 challenge-response on every connection: the server sends a fresh 32-byte nonce, the
  client answers with its own nonce and `HMAC(key, "c|" + context + "|" + nonce_s + nonce_c)`, the server
  proves itself with `HMAC(key, "s|" + context + "|" + nonce_c + nonce_s)`. The token is never sent.
  Control connections use (a hash of) the token. Data connections use a run key
  `HMAC(token key, "livenodes-run|" + run id)`: only the random run id is sent (in the control messages),
  so someone reading unencrypted control traffic still can't authenticate a data connection. The bridge id
  is the context, so a connection for one bridge can't be used for another. Nothing is decoded before
  authentication except the fixed-size handshake frames (at most 4 KiB). Receivers keep listening until
  one connection authenticates (a stray or hostile connection can't take a bridge down); the daemon
  handles at most 32 connections at once, each must authenticate within 5 s.
- TLS (optional): with `LIVENODES_TLS_CERT`, `LIVENODES_TLS_KEY` and `LIVENODES_TLS_CA` set on every
  machine, all control and data connections use mutual TLS, verified against that CA (no hostname check:
  hosts are addressed by IP; trust comes from the CA plus the token). Without TLS only the handshake is
  authenticated: the frames after it are neither encrypted nor integrity protected, so an on-path
  attacker could read or alter data. Fine on a trusted lab network, not on an untrusted one.
- Code is never shipped or installed: a session only instantiates classes installed on its host.
  Installing node packages (in compatible versions) is the user's job.
- Discovery replies are unauthenticated hints; a spoofed reply only leads to a failed handshake.
- The coordinator never creates a token (a fresh one wouldn't match the hosts'); it asks for one.
- Registry files live in a per-user directory (`$XDG_RUNTIME_DIR` or `~/.cache`, mode 0700), names
  are sanitized, entries of dead daemons are removed.

## API and CLI surface

```python
graph.start_all(distributed=True)                 # discover, place, run
graph.start_all(distributed=dict(hosts=["lab-pc"], render_remote=["Plot [Draw_lines]"],
                                 local_compute=False, allow_pickle=False, discovery_timeout=0.5))
graph.placement   # {"Filter [Filter]": "lab-pc", ...}
graph.errors      # host loss messages

from livenodes.distributed import serve, discover
serve(lan=True, name="lab-pc")                   # blocking host daemon
discover(timeout=0.5)                            # [HostInfo(...)] with capabilities
```

`LIVENODES_DISTRIBUTED=1` makes `distributed=True` the default (lets any front end opt in without code
changes).

```
livenodes host [--lan] [--port 47810] [--name NAME] [--import MODULE ...] [--allow-pickle]
livenodes hosts            # discovered hosts and their capabilities
livenodes token            # print (and create) the token
livenodes run graph.yml [--distributed] [--host HOST ...] [--render-remote NODE ...]
```

LN-Studio gets a "Distributed" toggle on the run action that passes `distributed=True`.

## Limitations (first version)

- Node settings must be expressible by the codec (they are sent as data, not pickled); `should_time`
  and reporters (`register_reporter`) don't apply to nodes placed on other hosts.
- `--import MODULE` only adds classes that register themselves (e.g. `@registry.nodes.decorator`).

- One LAN segment for discovery; other networks need `hosts=`. A host reachable only via loopback can't
  exchange data with a host on another machine (placement reports this).
- No resource-aware placement beyond CPU count; no live migration; a lost host fails the run (no retry).
- A `livenodes host` on the starting machine itself is treated like any other host (its nodes run in a
  separate session there, and its CPUs are counted twice); there is no need to run one there.
- Remote rendering only for matplotlib views.
- Linux and macOS (the daemon starts sessions as subprocesses and the computers use fork). Sessions
  fork their computer processes while their control threads run (as LN-Studio's executor already does).

## Design review (Neon) and what changed

A read-only review of the first draft raised five blockers and several important points.

Adopted:
- Blocking `put()` could stall a whole event loop (deadlocks between opposite-direction connections,
  delayed stops): put/close are non-blocking now, back-pressure is asynchronous (see above).
- `join_all()` joined computers one after another, so a surviving endless producer kept it waiting after
  a host loss: distributed runs now have a failure event that ends `join_all`/`is_finished` immediately.
  Keepalive timers are set explicitly.
- Session nodes have no peer nodes for cross-host connections: the session adds stand-in connections
  (`_RemotePeer`), so `Node.ready()` (finish detection, optional ports) and `_stop_bridges()`
  (end of stream) work unchanged; the coordinator resolves bridges only for connections that touch the
  starting machine, without calling `Node.lock()` for remote nodes or changing `compute_on`.
- Receiver bounds counted only the inbox; `_read` can grow when a sibling input lags: both count now.
- Inherited fds: `release_unused_pipe_ends` closes unused `Bridge_network` listeners too; forked
  computer processes close the session's control socket.
- Run key derived from the token instead of sent; pickle negotiated per bridge; delimiter in the HMAC
  input; accurate wording on what plain (non-TLS) connections protect.
- Placement: cycle-safe ordering, CPU-normalized load, case-insensitive class keys, the starting machine
  always eligible, unpinned views stay local even with `local_compute=False`.
- Log records of computer processes were dropped (the existing `QueueListener` had no handlers): sessions
  plug their forwarder in through `Processor_base.queue_listener_handlers` (local behaviour unchanged).
- Draw forwarding keeps a forwarded view's shared memory until the session ends, so the last state
  still reaches the starting machine; unencodable states are dropped with an error.
- Daemon connection cap, pre-auth timeouts, registry hardening, `livenodes` console script,
  `run_in_script(distributed=...)`.

Not adopted (and why):
- Changing `Node` to look at `data_storage` instead of its connections: stand-in connections give the
  same result without touching the local hot path or node semantics.
- Keeping the session single-threaded until it forked: the heartbeat must keep running during long
  `prepare` steps (importing heavy node packages), and the coordinator already forks with threads
  running. The real risk named (inherited control socket) is handled directly.
- Prioritizing PING over `draw` frames on the control connection: every received frame counts as
  liveness, and the draw forwarder sends at most one state per view per tick, synchronously, so
  `draw` frames never queue up; a separate draw connection wasn't worth the complexity.
