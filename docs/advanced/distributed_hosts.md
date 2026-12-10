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

Three sources, merged by address and port:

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

Discovery replies are unauthenticated, so their name and id are only hints: before authenticating, the
coordinator merges entries only when they have the same address and port (never by the claimed id, so a
spoofed reply can't hide a real host). After authenticating it de-duplicates by the id the host reports
over the authenticated connection (one host reached through loopback and a LAN address is used once,
through the non-loopback address).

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
- sender: a feeder thread in the sending process connects (when the node starts, i.e. after every computer of
  that process forked), authenticates and writes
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
  name. Node errors therefore show up on the starting machine. The level sent to hosts is the lowest
  level something on the starting machine would actually output (the logger's level and those of the
  handlers its records reach), so a DEBUG logger behind an INFO handler doesn't pull DEBUG traffic over
  the network.
- A clean stop is not a host loss: the coordinator marks the teardown before it sends `stop` or `close`,
  so a session that exits (and closes its connection) during that time doesn't fail the run.
- Host loss (control connection closed or heartbeat timeout before the session reported `finished`): the
  run is marked failed, `graph.errors` gets a message naming the host, `Graph.is_finished()` and
  `join_all()` return right away (even if other nodes would run forever), `run_in_script` raises
  `RemoteHostLost` after stopping everything. `stop_all` doesn't wait for replies from a lost host and
  aborts the starting machine's network bridges. Bridges from the lost host end their streams, bridges
  to it drop data, and a sender still connecting to it is interrupted. A connection that closes after
  `finished` is normal (logged at info level).
- Coordinator loss: a session whose control connection breaks stops and closes its computers and exits.
  Its forked computer processes don't hold the control socket (closed after fork) and, on Linux, die with
  the session (`PR_SET_PDEATHSIG`), so no orphaned runs are left on hosts. This applies only to the
  session's direct children: processes a node forks in turn are left alone (everything the after-fork
  hook needs is resolved before forking). On the starting machine, processes forked from the coordinator
  close their copies of the control sockets right after the fork.
- A failed start (prepare/connect/setup on any host) tears down everything opened so far. Computers that
  were set up but never started stop right away (the stop is requested before the start signal is
  released), computers whose setup failed are cleaned up without the stop/close handshakes, and one
  computer failing to stop or close doesn't keep the others (or the sessions) open.
- Exit with a frozen or killed host: a node's process (on the starting machine or in a session) asks its
  network senders to give up once the node stopped; they then flush for at most 1 s instead of waiting
  out the send timeout, and a sender still trying to connect stops. A session's close drops any
  connection still left.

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
  one connection authenticates, running up to 8 handshakes at once (a stray, hostile or stalling
  connection can't take a bridge or session down or keep the real peer waiting); the daemon handles at
  most 32 connections at once. Every handshake (TLS included) must complete within 5 s in total: a peer
  trickling bytes can't stretch it. This bounds what an unauthenticated peer can hold, but it is not
  protection against a determined denial of service from inside the LAN.
- TLS (optional): with `LIVENODES_TLS_CERT`, `LIVENODES_TLS_KEY` and `LIVENODES_TLS_CA` set on every
  machine, all control and data connections use mutual TLS, verified against that CA (no hostname check:
  hosts are addressed by IP; trust comes from the CA plus the token). Control connections are read in
  one thread while others send (pings, logs, draw states), which an `ssl.SSLSocket` doesn't allow
  (OpenSSL forbids concurrent use of one connection): they run TLS on memory BIOs (`auth.TLSSocket`),
  touching the TLS state only under a short lock and doing the socket I/O outside it. Without TLS only the handshake is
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
  All OpenSSL work of the package (TLS state, TLS contexts, HMAC) runs under one process-wide gate that
  forks wait for, so a child never inherits OpenSSL in the middle of an operation (found by the TLS
  integration test). Network senders only start connecting when their node starts (after all forks of
  that process), and modules imported lazily on the connect path are imported up front: a child forked
  while another thread held an import lock hung on its first `getaddrinfo`. OpenSSL use and lazy
  imports by node code in other threads are not covered.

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

## Code review (Neon) and what changed

A read-only review of the implementation found three blockers, eleven important issues and some nits.

Adopted:
- Codec: zero-itemsize dtypes (`S0`, `U0`) are rejected (numpy allocates them as `S1`/`U1`, so 22 bytes
  could claim gigabytes); numpy errors on absurd shapes become decode errors.
- Failed starts: set-up but unstarted computers stop without waiting out timeouts (`Processor_base`
  tracks its phase), `Graph.stop_all` and the session's stop/close guard each computer, and the
  distributed run is always closed.
- Pre-auth stalls: handshakes have a total deadline (TLS included); bridge receivers and sessions run
  concurrent handshakes, first authenticated wins.
- TLS control connections from several threads: `auth.TLSSocket` (see the trust model).
- `FrameConn.close()` shuts the socket down before taking the send lock (a sender blocked by a frozen
  peer no longer delays teardown).
- Receiver: DATA items need an int counter (also fixes a byte-accounting leak for `ctr=None`, and DATA
  frames can't fake the end of the stream).
- `wait_writable`: a set of waiters guarded by the bridge's condition (multi-input nodes lost wakeups).
- `abort()` interrupts a feeder that is still connecting (the socket is published before the
  handshake, TCP connects are retried in 1 s slices); the exit-time join stops waiting once the bridge
  broke.
- `stop_recv()` from another thread schedules the transport's abort on its loop (and shuts the socket
  down at once) instead of closing the fd under it.
- Host daemon: the session's stdout is reserved for the port line before node modules are imported,
  EOF/oversized output fail fast, the pipe is closed, sessions are reaped on each request, no session
  starts while stopping, a failed `start()` cleans up.
- Draw states: one sender at a time and nothing after the final state; Qt/Vispy views that fall back to
  forwarding keep their shared memory too.
- Request vs. connection loss race (`Processor_remote.request`), token edge cases (blank env value,
  bare file name, concurrent/empty token file), parallel edges in `topo_order`.
- Nits: session `max_frame` follows the coordinator, `PR_SET_PDEATHSIG` race check, UDP reply size in
  encoded bytes, `_pid_alive(<=0)`, `send_all` on a zero-byte send, `livenodes run` honours
  `LIVENODES_DISTRIBUTED` and all distributed flags, `LogForwarder` counts with `qsize()`.
- Found while testing these fixes (Neon's design-review concern about forking with threads running,
  made concrete): a computer forked while a feeder thread was connecting could hang (an inherited
  import lock of `encodings.idna`, or OpenSSL). Feeders now start connecting when their node starts,
  after all forks; `encodings.idna` is imported up front; all OpenSSL work runs under a gate that forks
  wait for.
- Tests: TLS end to end (full graph with draw states and logs) and TLS control connections under
  concurrent use, host loss on the receiving side (kill and freeze), coordinator death (sessions and
  their computer processes exit), teardown after a failed start, stalled connections, multiple
  `wait_writable` waiters, aborting a hanging connect, zero-itemsize payloads.

Adopted differently:
- TLS from several threads: Neon proposed a single selector/asyncio loop per control connection; memory
  BIOs give the same guarantee with a much smaller change to the blocking control code.
- End-of-stream spoofing: an int-counter check on DATA frames instead of a private sentinel object (the
  end of the stream is already its own frame type; the check closes both the spoofing and the
  accounting leak).

Not adopted (and why):
- Full denial-of-service resistance against peers on the LAN (e.g. many connections that each stall up
  to the 5 s handshake deadline): the trust model assumes a trusted network segment; what an
  unauthenticated peer can hold is bounded, and that is documented.
- End-to-end tests for pickle negotiation and for producer back-pressure through a whole graph: the
  per-bridge pickle gating and the bridge/`wait_writable` back-pressure are covered by unit tests;
  whole-graph versions would add slow tests for little extra coverage.

## Code review round 2 (Neon) and what changed

- A clean stop raced into `RemoteHostLost` when a session exited before the coordinator saw its reply:
  the coordinator now marks the teardown before sending `stop`/`close` (pending requests are still woken).
- The fork guard in sessions killed processes forked by nodes and imported `ctypes` in the after-fork
  hook; it now acts only in direct children and resolves everything before forking.
- Discovery: an unauthenticated reply could reuse a real host's id and hide it; see Discovery.
- A computer whose `setup()` failed waited 60 s at teardown for handshakes its child never answers.
- Exit hangs with a frozen or killed host (session close, forked starting-machine senders, a stop
  requested before start, the connect retry loop, abort vs. a socket being published); see Lifecycle.
- Concurrent receiver handshakes: only the connection that authenticated first forwards data or reports
  a loss, also when the accept is cancelled.
- Processes forked from the coordinator inherited the control sockets; the log level forwarded to hosts
  ignored handler levels.
- Nits: handshake sends use the remaining deadline; a TLS error while connecting is not retried.
- Found while testing: a session logged its own clean close as a lost coordinator connection.
- Not adopted: hardening against LAN floods (out of scope of the trust model, see Security).
