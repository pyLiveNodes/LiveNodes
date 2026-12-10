"""Unit tests for livenodes.distributed: codec, framing, auth, discovery, placement, network bridge."""
import asyncio
import os
import socket
import struct
import threading
import time

import numpy as np
import pytest

from livenodes.components.bridges.bridge_stream import END_OF_STREAM
from livenodes.components.computer import parse_location
from livenodes.distributed import auth, codec, discovery, placement, wire
from livenodes.distributed.bridge_network import Bridge_network


# === codec =========================================================================================
@pytest.mark.parametrize('value', [
    None, True, False, 0, -1, 2**63 - 1, -2**63, 2**80, -2**100, 1.5, float('inf'), 1 + 2j, '', 'häh ✓', b'\x00raw',
    [], (), {}, [1, 'a', [2.0, None]], (1, (2, (3,))), {'a': 1, 2: [3], (1, 2): 'tuple key'},
    ['EMG1', 'EMG2'], [[20, .1]],
])
def test_codec_roundtrip_plain(value):
    out = codec.decode(codec.encode(value))
    assert out == value and type(out) is type(value)


@pytest.mark.parametrize('arr', [
    np.arange(12, dtype=np.float64).reshape(3, 4), np.array([[[1]]]), np.zeros((0, 3), dtype=np.int16),
    np.array(3.5), np.arange(10, dtype=np.uint8)[::2], np.asfortranarray(np.arange(6).reshape(2, 3)),
    np.array(['a', 'bc']), np.array([b'x', b'yz']), np.array([True, False]), np.array([1 + 2j], dtype=np.complex64),
    np.array(['2024-01-01'], dtype='datetime64[D]'), np.arange(4, dtype='>i4'),
])
def test_codec_roundtrip_arrays(arr):
    out = codec.decode(bytearray(codec.encode(arr)))
    assert out.dtype == arr.dtype and out.shape == arr.shape
    np.testing.assert_array_equal(out, arr)


def test_codec_arrays_are_writable_views_of_a_bytearray():
    buf = bytearray(codec.encode({'x': np.arange(5.0)}))
    arr = codec.decode(buf)['x']
    arr[0] = 42  # nodes may modify their inputs in place
    assert arr[0] == 42


def test_codec_numpy_scalars():
    for value in (np.float32(1.5), np.int64(-3), np.bool_(True)):
        out = codec.decode(codec.encode(value))
        assert out == value and out.dtype == value.dtype


def test_codec_rejects_objects_without_pickle():
    class Thing:
        pass
    with pytest.raises(codec.EncodeError):
        codec.encode(Thing())
    with pytest.raises(codec.EncodeError):
        codec.encode(np.array([Thing()], dtype=object))


def test_codec_pickle_only_when_allowed_on_both_sides():
    payload = codec.encode({'f': frozenset({1, 2})}, allow_pickle=True)
    with pytest.raises(codec.DecodeError, match='pickle'):
        codec.decode(payload)
    assert codec.decode(payload, allow_pickle=True) == {'f': frozenset({1, 2})}


@pytest.mark.parametrize('payload', [
    b'', b'Z', b'i\x00', b's\xff\xff\xff\x7fabc', b'l\xff\xff\xff\xff', b'm\x01\x00\x00\x00l\x00\x00\x00\x00N',
    b'a\x03<f8\x01' + struct.pack('<Q', 10) + struct.pack('<Q', 8) + b'\x00' * 8,  # shape/size mismatch
    b'a\x03|O8\x00' + struct.pack('<Q', 8) + b'\x00' * 8,  # object dtype
    b'NN',  # trailing bytes
    b'l\x01\x00\x00\x00' * 200 + b'N',  # nested too deeply
    # zero-itemsize dtypes: numpy would allocate 1 (S) or 4 (U) bytes per element for a payload of 0 bytes
    b'a\x03|S0\x01' + struct.pack('<QQ', 10**9, 0),
    b'a\x03<U0\x01' + struct.pack('<QQ', 10**9, 0),
    b'a\x03<f8\x02' + struct.pack('<QQQ', 0, 2**63, 0),  # absurd shape with zero elements
])
def test_codec_rejects_malformed(payload):
    with pytest.raises(codec.DecodeError):
        codec.decode(payload)


# === framing and auth ================================================================================
def _pair():
    a, b = socket.socketpair()
    return a, b


def test_frame_roundtrip_and_limits():
    a, b = _pair()
    a.sendall(wire.frame(wire.DATA, b'hello'))
    assert wire.recv_frame(b, 100) == (wire.DATA, bytearray(b'hello'))
    # oversized: rejected from the header, before reading (allocating) the payload
    a.sendall(wire.HEADER.pack(wire.DATA, 10_000_000))
    with pytest.raises(wire.ProtocolError, match='exceeds'):
        wire.recv_frame(b, 1000)
    a.close()
    b.close()


def test_truncated_frame_is_a_broken_stream():
    a, b = _pair()
    a.sendall(wire.HEADER.pack(wire.DATA, 10) + b'abc')
    a.close()
    with pytest.raises(wire.PeerClosed) as info:
        wire.recv_frame(b, 100)
    assert info.value.truncated
    b.close()


def test_clean_close_between_frames():
    a, b = _pair()
    a.close()
    with pytest.raises(wire.PeerClosed) as info:
        wire.recv_frame(b, 100)
    assert not info.value.truncated
    b.close()


def _handshake(server_key, client_key, server_ctx=b'control', client_ctx=b'control'):
    a, b = _pair()
    errors = {}

    def server():
        try:
            auth.server_handshake(a, server_key, server_ctx, 2)
        except Exception as err:
            errors['server'] = err
    t = threading.Thread(target=server)
    t.start()
    try:
        auth.client_handshake(b, client_key, client_ctx, 2)
    except Exception as err:
        errors['client'] = err
    t.join()
    a.close()
    b.close()
    return errors


def test_handshake_ok():
    key = auth.derive_key('secret')
    assert _handshake(key, key) == {}


def test_handshake_wrong_token_rejected_both_ways():
    errors = _handshake(auth.derive_key('right'), auth.derive_key('wrong'))
    assert isinstance(errors['server'], auth.AuthError)
    assert isinstance(errors['client'], auth.AuthError)


def test_handshake_context_binds_the_connection():
    key = auth.derive_key('secret')
    errors = _handshake(key, key, server_ctx=b'data|a', client_ctx=b'data|b')
    assert 'server' in errors


def test_run_key_differs_per_run_and_token():
    key = auth.derive_key('secret')
    assert auth.derive_run_key(key, b'1') != auth.derive_run_key(key, b'2')
    assert auth.derive_run_key(key, b'1') != auth.derive_run_key(auth.derive_key('other'), b'1')


def test_token_file_created_private(tmp_path, monkeypatch):
    monkeypatch.delenv('LIVENODES_TOKEN', raising=False)
    monkeypatch.setenv('LIVENODES_TOKEN_FILE', str(tmp_path / 'cfg' / 'token'))
    with pytest.raises(auth.AuthError):
        auth.load_token()
    token, created = auth.load_token(create=True)
    assert created and len(token) >= 40
    assert os.stat(tmp_path / 'cfg' / 'token').st_mode & 0o777 == 0o600
    assert auth.load_token() == (token, False)
    monkeypatch.setenv('LIVENODES_TOKEN', 'from-env')
    assert auth.load_token() == (b'from-env', False)


# === discovery =======================================================================================
def test_parse_location():
    assert parse_location('') == ('', '', '')
    assert parse_location('1') == ('', '', '1')
    assert parse_location('2:1') == ('', '2', '1')
    assert parse_location('lab-pc@2:1') == ('lab-pc', '2', '1')
    assert parse_location('lab-pc@') == ('lab-pc', '', '')
    assert parse_location('10.0.0.5:47810@1:1') == ('10.0.0.5:47810', '1', '1')
    assert parse_location('host:4242:3:1') == ('host:4242', '3', '1')


def test_registry_roundtrip_and_stale_entries(tmp_path, monkeypatch):
    monkeypatch.setenv('LIVENODES_HOST_REGISTRY', str(tmp_path))
    fname = discovery.register_local('../evil name', 'id1', '0.0.0.0', 1234)
    assert os.path.dirname(fname) == str(tmp_path)
    (tmp_path / 'stale-1.json').write_text('{"name": "x", "address": "127.0.0.1", "port": 1, "pid": 999999999}')
    found = discovery.read_registry()
    assert [(e.name, e.address, e.port, e.id) for e in found] == [('../evil name', '127.0.0.1', 1234, 'id1')]
    assert not (tmp_path / 'stale-1.json').exists()
    discovery.unregister_local(fname)
    assert discovery.read_registry() == []


def test_udp_discovery_on_loopback():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    responder = discovery.UdpResponder('udp-host', 'udp-id', 4321, bind='127.0.0.1', port=port).start()
    try:
        found = discovery.udp_discover(timeout=0.5, port=port, targets=('127.0.0.1',))
    finally:
        responder.stop()
    assert [(e.name, e.id, e.port, e.address) for e in found] == [('udp-host', 'udp-id', 4321, '127.0.0.1')]
    assert len(responder.reply) < discovery.MIN_REQUEST


def test_udp_responder_ignores_short_requests():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    responder = discovery.UdpResponder('h', 'i', 1, bind='127.0.0.1', port=port).start()
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        client.sendto(discovery.REQUEST_MAGIC, ('127.0.0.1', port))  # not padded: could amplify
        client.settimeout(0.3)
        with pytest.raises(socket.timeout):
            client.recvfrom(2048)
    finally:
        client.close()
        responder.stop()


def test_merge_dedupes_by_endpoint_only():
    entries = [discovery.HostEntry('127.0.0.1', 47810, 'a', 'id-a', ['registry']),
               discovery.HostEntry('192.168.1.5', 47810, 'a', 'id-a', ['udp']),
               discovery.parse_host_spec('192.168.1.5:47810'),
               discovery.parse_host_spec('10.0.0.1')]
    merged = discovery.merge(entries)
    # the self-claimed id doesn't merge entries (that happens after authentication, see select_hosts)
    assert [(e.address, e.port) for e in merged] == [('127.0.0.1', 47810), ('192.168.1.5', 47810),
                                                       ('10.0.0.1', 47810)]
    assert set(merged[1].sources) == {'udp', 'explicit'}


def test_spoofed_discovery_reply_does_not_eclipse_a_real_host():
    from livenodes.distributed.coordinator import select_hosts
    caps = {'protocol': wire.PROTOCOL_VERSION, 'id': 'id-real', 'name': 'lab'}
    real_lo = discovery.HostEntry('127.0.0.1', 5000, 'lab', 'id-real', ['registry'])
    real_lan = discovery.HostEntry('192.168.1.5', 5000, 'lab', 'id-real', ['udp'])
    # a spoofed UDP reply claiming the real host's name and id, pointing elsewhere
    spoof = discovery.HostEntry('192.168.1.66', 6000, 'lab', 'id-real', ['udp'])
    merged = discovery.merge([real_lo, spoof, real_lan])
    assert len(merged) == 3
    results = [(real_lo, caps, None), (spoof, None, auth.AuthError('authentication failed (wrong token?)')),
               (real_lan, dict(caps), None)]
    hosts, unavailable = select_hosts(results)
    assert len(hosts) == 1
    assert (hosts[0].address, hosts[0].port) == ('192.168.1.5', 5000)  # the LAN address of the real host
    assert 'lab' not in unavailable and 'id-real' not in unavailable
    assert '192.168.1.66:6000' in unavailable


# === placement =======================================================================================
def _hosts(*remote):
    return [placement.HostDesc(key='local', name='local', aliases={'local'}, cpu_count=4)] + list(remote)


def _host(key, nodes, cpu=4, display=False):
    return placement.HostDesc(key=key, name=key, aliases={key, f'{key}-addr'}, cpu_count=cpu, display=display,
                              nodes=set(nodes))


def test_placement_pins_and_package_eligibility():
    nodes = [placement.NodeDesc('src', 'sensor', pin='pi'), placement.NodeDesc('feat', 'features'),
             placement.NodeDesc('clf', 'classifier'), placement.NodeDesc('plot', 'draw', is_view=True)]
    hosts = _hosts(_host('pi', {'sensor'}), _host('gpu', {'classifier', 'features'}))
    edges = [('src', 'feat'), ('feat', 'clf'), ('clf', 'plot')]
    plan, _ = placement.plan(nodes, hosts, edges)
    assert plan['src'] == 'pi'
    assert plan['plot'] == 'local'  # unpinned views draw where the graph started
    assert plan['feat'] in ('local', 'gpu') and plan['clf'] in ('local', 'gpu')
    # pi can't run features/classifier: never placed there
    assert 'pi' not in (plan['feat'], plan['clf'])


def test_placement_pin_errors():
    hosts = _hosts(_host('pi', {'sensor'}))
    with pytest.raises(placement.PlacementError, match="doesn't have its node class"):
        placement.plan([placement.NodeDesc('x', 'other', pin='pi')], hosts, [])
    with pytest.raises(placement.PlacementError, match='not found'):
        placement.plan([placement.NodeDesc('x', 'sensor', pin='nope')], hosts, [])
    with pytest.raises(placement.PlacementError, match='wrong token'):
        placement.plan([placement.NodeDesc('x', 'sensor', pin='bad')], hosts, [],
                       unavailable={'bad': 'authentication failed (wrong token?)'})
    plan, _ = placement.plan([placement.NodeDesc('x', 'sensor', pin='pi-addr')], hosts, [])
    assert plan == {'x': 'pi'}
    plan, _ = placement.plan([placement.NodeDesc('x', 'sensor', pin='local')], hosts, [])
    assert plan == {'x': 'local'}


def test_placement_groups_process_units_and_balances():
    nodes = [placement.NodeDesc(f'n{i}', 'k', process='') for i in range(6)]
    nodes += [placement.NodeDesc('p1', 'k', process='7'), placement.NodeDesc('p2', 'k', process='7')]
    hosts = _hosts(_host('a', {'k'}))
    edges = [(f'n{i}', f'n{i + 1}') for i in range(5)]
    plan, _ = placement.plan(nodes, hosts, edges)
    assert plan['p1'] == plan['p2']  # one process key = one unit
    used = set(plan.values())
    assert used == {'local', 'a'}  # work is spread
    # a chain is cut few times (not ping-ponged over the network)
    cuts = sum(plan[f'n{i}'] != plan[f'n{i + 1}'] for i in range(5))
    assert cuts <= 2


def test_placement_local_compute_false_and_cycles():
    nodes = [placement.NodeDesc('a', 'k'), placement.NodeDesc('b', 'k'), placement.NodeDesc('v', 'view', is_view=True)]
    plan, _ = placement.plan(nodes, _hosts(_host('r', {'k'})), [('a', 'b'), ('b', 'a'), ('b', 'v')],
                             local_compute=False)
    assert plan == {'a': 'r', 'b': 'r', 'v': 'local'}
    plan, warnings = placement.plan(nodes, _hosts(_host('r', {'other'})), [], local_compute=False)
    assert plan['a'] == 'local' and warnings


def test_placement_render_remote_needs_display():
    nodes = [placement.NodeDesc('v', 'view', is_view=True, is_mpl_view=True)]
    with pytest.raises(placement.PlacementError, match='display'):
        placement.plan(nodes, _hosts(_host('r', {'view'})), [], render_remote=['v'])
    plan, _ = placement.plan(nodes, _hosts(_host('r', {'view'}, display=True)), [], render_remote=['v'])
    assert plan == {'v': 'r'}


# === network bridge ==================================================================================
class _Loop:
    """An event loop in a thread (stands in for the receiving computer)."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def _limits(**kwargs):
    limits = wire.Limits()
    limits.connect_timeout = 5
    limits.handshake_timeout = 2
    limits.send_timeout = 5
    for key, value in kwargs.items():
        setattr(limits, key, value)
    return limits


def _bridge_pair(limits=None, recv_key=b'k' * 32, send_key=b'k' * 32, allow_pickle=False):
    limits = limits or _limits()
    recv = Bridge_network(_from='h@1:1', _to=':', bridge_id='b1', run_key=recv_key, mode='recv', limits=limits,
                          allow_pickle=allow_pickle)
    send = Bridge_network(_from=':', _to='h@:', bridge_id='b1', run_key=send_key, mode='send', limits=limits,
                          allow_pickle=allow_pickle)
    send.set_peer('127.0.0.1', recv.port)
    return send, recv


async def _drain(recv, timeout=10):
    items = []
    while True:
        ctr = await asyncio.wait_for(recv.update(), timeout)
        if ctr is None:
            return items
        items.append((ctr, recv._read[ctr]))
        recv.discard_before(ctr)


def test_bridge_transfers_in_order_with_arrays():
    send, recv = _bridge_pair()
    lp = _Loop()
    try:
        send.start_send()
        sent = [(i, {'x': np.full((3, 2), i, dtype=np.float32), 'names': ['a', 'b']}) for i in range(500)]
        for ctr, item in sent:
            send.put(ctr, item)
        send.close()
        got = lp.run(_drain(recv))
    finally:
        lp.close()
    assert [c for c, _ in got] == list(range(500))
    for (_, a), (_, b) in zip(sent, got):
        np.testing.assert_array_equal(a['x'], b['x'])
        assert b['names'] == ['a', 'b']
    assert recv.closed() and recv.empty()


def test_bridge_unencodable_item_dropped_rest_delivered():
    send, recv = _bridge_pair()
    lp = _Loop()
    try:
        send.start_send()
        send.put(0, 'ok')
        send.put(1, object())
        send.put(2, 'also ok')
        send.close()
        got = lp.run(_drain(recv))
    finally:
        lp.close()
    assert got == [(0, 'ok'), (2, 'also ok')]


def test_bridge_wrong_run_key_rejected():
    limits = _limits(connect_timeout=1.5)
    send, recv = _bridge_pair(limits=limits, send_key=b'x' * 32)
    lp = _Loop()
    try:
        send.start_send()
        send.put(0, 'secret')
        send.close()
        # nothing is delivered, the receiver gives up after connect_timeout and ends the stream
        got = lp.run(_drain(recv))
    finally:
        lp.close()
    assert got == []
    send._feeder.join(5)
    assert send._state['broken']


def test_bridge_stray_connection_does_not_kill_it():
    send, recv = _bridge_pair()
    lp = _Loop()
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        stray = socket.create_connection(('127.0.0.1', recv.port))
        stray.sendall(wire.frame(wire.DATA, b'not authenticated'))
        time.sleep(0.2)
        stray.close()
        send.start_send()
        send.put(0, 'real')
        send.close()
        assert task.result(10) == [(0, 'real')]
    finally:
        lp.close()


def test_bridge_oversized_frame_breaks_connection_without_allocating():
    limits = _limits(max_frame=1024)
    recv = Bridge_network(_from='h@1:1', _to=':', bridge_id='b2', run_key=b'k' * 32, mode='recv', limits=limits)
    lp = _Loop()
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        sock = auth.connect('127.0.0.1', recv.port, b'k' * 32, b'data|b2', 2)
        sock.sendall(wire.frame(wire.DATA, codec.encode((0, 'small'))))
        sock.sendall(wire.HEADER.pack(wire.DATA, 1 << 30))  # claims 1 GiB
        got = task.result(10)
        sock.close()
    finally:
        lp.close()
    assert got == [(0, 'small')]  # stream ended (logged) instead of allocating


def test_bridge_sender_death_is_end_of_stream():
    recv = Bridge_network(_from='h@1:1', _to=':', bridge_id='b3', run_key=b'k' * 32, mode='recv', limits=_limits())
    lp = _Loop()
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        sock = auth.connect('127.0.0.1', recv.port, b'k' * 32, b'data|b3', 2)
        sock.sendall(wire.frame(wire.DATA, codec.encode((0, 'a'))))
        sock.sendall(wire.HEADER.pack(wire.DATA, 100) + b'partial')  # truncated frame, then gone
        sock.close()
        assert task.result(10) == [(0, 'a')]
        assert recv.closed()
    finally:
        lp.close()


def test_bridge_receiver_death_is_broken_pipe_at_sender():
    send, recv = _bridge_pair(limits=_limits(send_buffer=1 << 16))
    lp = _Loop()
    try:
        send.start_send()

        async def take_one_then_stop():
            await asyncio.wait_for(recv.update(), 5)
            recv.stop_recv()
        send.put(0, b'x' * 1000)
        lp.run(take_one_then_stop())
        deadline = time.monotonic() + 10
        while not send._state['broken'] and time.monotonic() < deadline:
            send.put(1, b'y' * 100_000)
            time.sleep(0.01)
        assert send._state['broken']
        send.put(2, 'dropped, never blocks')
        send.close()
    finally:
        lp.close()


def test_bridge_backpressure_bounds_memory():
    """A slow receiver: the receiver stops reading, the sender's outbox fills and reports congestion,
    and nothing grows beyond the configured bounds."""
    limits = _limits(send_buffer=64 * 1024, recv_entries=8, recv_bytes=1 << 30)
    send, recv = _bridge_pair(limits=limits)
    lp = _Loop()
    try:
        send.start_send()
        item = b'z' * 10_000
        for i in range(400):
            send.put(i, item)  # never blocks
        assert send._state['bytes'] <= 4 * limits.send_buffer + len(item) + 100
        assert send._state['dropped'] > 0  # beyond the hard limit (nobody waited in wait_writable)

        async def peek():
            await asyncio.wait_for(recv.update(), 5)
            await asyncio.sleep(0.3)
            return recv._paused, len(recv._inbox) + len(recv._read)
        paused, buffered = lp.run(peek())
        assert paused and buffered <= limits.recv_entries + 64  # stopped reading, bounded
        # keep producing until the kernel's socket buffers are full too: then the outbox stays full
        deadline = time.monotonic() + 20
        i = 400
        while not send.congested() and time.monotonic() < deadline:
            send.put(i, item)
            i += 1
            time.sleep(0.0005)
        assert send.congested()
        assert send._state['bytes'] <= 4 * limits.send_buffer + len(item) + 100
        assert len(recv._inbox) + len(recv._read) <= limits.recv_entries + 64

        async def wait_writable_while_draining():
            drain = asyncio.ensure_future(_drain(recv))
            await asyncio.wait_for(send_wait(), 10)
            return drain

        async def send_wait():
            # wait_writable is awaited in the sender's loop; here the same loop drains the receiver
            await send.wait_writable()

        drain = lp.run(wait_writable_while_draining())
        assert not send.congested()
        send.close()
        got = lp.run(asyncio.wait_for(drain, 10))
        assert [c for c, _ in got] == sorted(c for c, _ in got)
    finally:
        lp.close()


# === TLS =============================================================================================
def _make_ca(tmp_path):
    import shutil
    import subprocess
    if shutil.which('openssl') is None:
        pytest.skip('openssl not available')

    def run(*args):
        subprocess.run(['openssl', *args], check=True, capture_output=True, cwd=tmp_path)
    run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'ca.key', '-out', 'ca.pem', '-days', '2',
        '-subj', '/CN=livenodes-test-ca')
    run('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', 'node.key', '-out', 'node.csr', '-subj', '/CN=node')
    run('x509', '-req', '-in', 'node.csr', '-CA', 'ca.pem', '-CAkey', 'ca.key', '-CAcreateserial', '-out', 'node.pem',
        '-days', '2')
    return tmp_path


def test_bridge_over_tls(tmp_path, monkeypatch):
    ca = _make_ca(tmp_path)
    monkeypatch.setenv('LIVENODES_TLS_CERT', str(ca / 'node.pem'))
    monkeypatch.setenv('LIVENODES_TLS_KEY', str(ca / 'node.key'))
    monkeypatch.setenv('LIVENODES_TLS_CA', str(ca / 'ca.pem'))
    send, recv = _bridge_pair()
    lp = _Loop()
    try:
        send.start_send()
        for i in range(50):
            send.put(i, np.arange(i))
        send.close()
        got = lp.run(_drain(recv))
    finally:
        lp.close()
    assert [c for c, _ in got] == list(range(50))


def test_tls_mismatch_is_rejected(tmp_path, monkeypatch):
    """A plaintext client can't talk to a TLS receiver (and nothing is decoded from it)."""
    ca = _make_ca(tmp_path)
    monkeypatch.setenv('LIVENODES_TLS_CERT', str(ca / 'node.pem'))
    monkeypatch.setenv('LIVENODES_TLS_KEY', str(ca / 'node.key'))
    monkeypatch.setenv('LIVENODES_TLS_CA', str(ca / 'ca.pem'))
    recv = Bridge_network(_from='h@1:1', _to=':', bridge_id='b9', run_key=b'k' * 32, mode='recv',
                          limits=_limits(connect_timeout=1.5))
    lp = _Loop()
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        with pytest.raises((ConnectionError, OSError, auth.AuthError)):
            auth.connect('127.0.0.1', recv.port, b'k' * 32, b'data|b9', 1, tls_ctx=None)
        assert task.result(10) == []
    finally:
        lp.close()


# === review follow-ups: deadlines, token edge cases, TLS from several threads, bridge accept ==========
def test_handshake_deadline_bounds_a_trickling_peer():
    """A peer sending one byte at a time can't hold the handshake open past its timeout."""
    a, b = _pair()
    errors = {}

    def server():
        try:
            auth.server_handshake(a, auth.derive_key('k'), b'control', 0.6)
        except Exception as err:
            errors['server'] = err
    start = time.monotonic()
    t = threading.Thread(target=server)
    t.start()
    wire.recv_frame(b, wire.PRE_AUTH_MAX_FRAME)  # the challenge
    b.sendall(wire.HEADER.pack(wire.AUTH, 64))
    for _ in range(20):
        if not t.is_alive():
            break
        try:
            b.sendall(b'x')
        except OSError:
            break
        time.sleep(0.1)
    t.join(5)
    elapsed = time.monotonic() - start
    a.close()
    b.close()
    assert isinstance(errors.get('server'), (socket.timeout, TimeoutError)), errors
    assert elapsed < 1.5, elapsed


def test_token_edge_cases(tmp_path, monkeypatch):
    monkeypatch.setenv('LIVENODES_TOKEN', '   ')  # blank: ignored, falls through to the file
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('LIVENODES_TOKEN_FILE', 'token')  # bare file name (no directory part)
    token, created = auth.load_token(create=True)
    assert created and token
    assert auth.load_token() == (token, False)
    # an existing empty file is an error, not a crash
    (tmp_path / 'empty').write_text('')
    monkeypatch.setenv('LIVENODES_TOKEN_FILE', 'empty')
    with pytest.raises(auth.AuthError, match='empty'):
        auth.load_token(create=True)


def test_topo_order_parallel_edges():
    # A -> B twice (two ports) and C -> B: B comes after both A and C
    order = placement.topo_order(['A', 'B', 'C'], [('A', 'B'), ('A', 'B'), ('C', 'B')])
    assert order['B'] > order['A'] and order['B'] > order['C']


def test_udp_reply_stays_small_for_non_ascii_names():
    responder = discovery.UdpResponder('\U0001F600' * 64, 'x' * 32, 1234, bind='127.0.0.1', port=0)
    try:
        assert len(responder.reply) < discovery.MIN_REQUEST
    finally:
        responder.sock.close()


def test_pid_alive_rejects_process_groups():
    assert not discovery._pid_alive(0)
    assert not discovery._pid_alive(-1)
    assert discovery._pid_alive(os.getpid())


def _tls_env(monkeypatch, ca):
    monkeypatch.setenv('LIVENODES_TLS_CERT', str(ca / 'node.pem'))
    monkeypatch.setenv('LIVENODES_TLS_KEY', str(ca / 'node.key'))
    monkeypatch.setenv('LIVENODES_TLS_CA', str(ca / 'ca.pem'))


def test_tls_control_connection_from_several_threads(tmp_path, monkeypatch):
    """Control connections read in one thread while several others send: over TLS that must neither
    corrupt the stream nor fail (an ssl.SSLSocket may not be used like that, see auth.TLSSocket)."""
    _tls_env(monkeypatch, _make_ca(tmp_path))
    key = auth.derive_key('k')
    listener = socket.create_server(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    accepted = {}

    def server():
        raw, _ = listener.accept()
        accepted['sock'] = auth.accept_wrap(raw, key, b'control', 5, auth.server_tls_context())
    t = threading.Thread(target=server)
    t.start()
    client = auth.connect('127.0.0.1', port, key, b'control', 5, auth.client_tls_context())
    t.join(10)
    listener.close()
    assert isinstance(client, auth.TLSSocket)
    conns = [wire.FrameConn(client, 1 << 24), wire.FrameConn(accepted['sock'], 1 << 24)]
    writers, per_writer = 4, 150
    received = [[], []]
    errors = []

    def reader(i):
        try:
            for _ in range(writers * per_writer):
                ftype, payload = conns[i].recv()
                received[i].append(bytes(payload))
        except Exception as err:
            errors.append(err)

    def writer(i, w):
        try:
            for k in range(per_writer):
                conns[i].send(wire.DATA, bytes([w]) * (1 + (k * 7919) % 70_000))
        except Exception as err:
            errors.append(err)
    threads = [threading.Thread(target=reader, args=(i,)) for i in (0, 1)]
    threads += [threading.Thread(target=writer, args=(i, w)) for i in (0, 1) for w in range(writers)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    for conn in conns:
        conn.close()
    assert not errors, errors
    for got in received:
        assert len(got) == writers * per_writer
        # every frame arrived whole (one writer's bytes only)
        assert all(len(set(p)) == 1 for p in got)


def test_frameconn_close_does_not_wait_for_a_blocked_sender():
    a, b = _pair()
    conn = wire.FrameConn(a, 1 << 30)
    a.settimeout(None)

    def flood():
        try:
            while True:
                conn.send(wire.DATA, b'x' * (1 << 20))  # the peer never reads: blocks in sendall
        except Exception:
            pass
    t = threading.Thread(target=flood, daemon=True)
    t.start()
    time.sleep(0.3)
    start = time.monotonic()
    conn.close()
    assert time.monotonic() - start < 1
    t.join(2)
    assert not t.is_alive()
    b.close()


def test_bridge_stalled_connections_do_not_block_the_sender():
    limits = _limits(connect_timeout=10, handshake_timeout=5)
    send, recv = _bridge_pair(limits=limits)
    lp = _Loop()
    silent = []
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        # connections that never answer the challenge (each would hold the handshake for 5 s)
        silent = [socket.create_connection(('127.0.0.1', recv.port)) for _ in range(3)]
        time.sleep(0.2)
        start = time.monotonic()
        send.start_send()
        send.put(0, 'real')
        send.close()
        assert task.result(10) == [(0, 'real')]
        assert time.monotonic() - start < 3
    finally:
        for sock in silent:
            sock.close()
        lp.close()


def test_bridge_drops_items_without_an_int_counter():
    recv = Bridge_network(_from='h@1:1', _to=':', bridge_id='b5', run_key=b'k' * 32, mode='recv', limits=_limits())
    lp = _Loop()
    try:
        task = asyncio.run_coroutine_threadsafe(_drain(recv), lp.loop)
        sock = auth.connect('127.0.0.1', recv.port, b'k' * 32, b'data|b5', 2)
        for payload in (codec.encode((None, 'x')), codec.encode('ab'), codec.encode(('1', 'x')),
                        codec.encode((None, '__livenodes_bridge_end_of_stream__')), codec.encode((0, 'ok'))):
            sock.sendall(wire.frame(wire.DATA, payload))
        sock.sendall(wire.frame(wire.END_OF_STREAM))
        assert task.result(10) == [(0, 'ok')]
        assert recv._buffered_bytes == 0
        sock.close()
    finally:
        lp.close()


def test_wait_writable_wakes_every_waiter():
    """Several tasks of one node (one per input) can wait for the same congested output."""
    limits = _limits(send_buffer=64 * 1024, recv_entries=8, recv_bytes=1 << 30)
    send, recv = _bridge_pair(limits=limits)
    lp = _Loop()
    try:
        send.start_send()
        item = b'z' * 10_000
        deadline = time.monotonic() + 20
        i = 0
        while not send.congested() and time.monotonic() < deadline:
            send.put(i, item)
            i += 1
            time.sleep(0.0005)
        assert send.congested()

        async def waiters_then_drain():
            waits = [asyncio.ensure_future(send.wait_writable()) for _ in range(3)]
            await asyncio.sleep(0.1)
            assert len(send._state['wakers']) == 3
            drain = asyncio.ensure_future(_drain(recv))
            await asyncio.wait_for(asyncio.gather(*waits), 10)
            return drain
        drain = lp.run(waiters_then_drain(), timeout=20)
        send.close()
        lp.run(asyncio.wait_for(drain, 10))
    finally:
        lp.close()


def test_abort_interrupts_a_hanging_connect():
    """The receiving host froze: TCP connects (kernel backlog) but no challenge ever comes."""
    listener = socket.create_server(('127.0.0.1', 0), backlog=4)  # never accepts
    limits = _limits(connect_timeout=30, handshake_timeout=30)
    send = Bridge_network(_from=':', _to='h@:', bridge_id='b6', run_key=b'k' * 32, mode='send', limits=limits)
    send.set_peer('127.0.0.1', listener.getsockname()[1])
    try:
        send.start_send()
        send.put(0, 'never delivered')
        time.sleep(0.5)
        start = time.monotonic()
        send.abort()
        send._feeder.join(5)
        assert not send._feeder.is_alive()
        assert time.monotonic() - start < 3
    finally:
        listener.close()


def test_interrupted_sender_that_never_started_does_not_start_a_feeder():
    """A node stopped before it was started: the end of stream from node.stop() (close_bridges) must not
    start a feeder that then tries to reach a peer that may be gone."""
    listener = socket.create_server(('127.0.0.1', 0), backlog=4)  # never accepts
    send = Bridge_network(_from=':', _to='h@:', bridge_id='b7', run_key=b'k' * 32, mode='send', limits=_limits())
    send.set_peer('127.0.0.1', listener.getsockname()[1])
    try:
        send.interrupt_send()
        send.close()
        send.put(0, 'never sent')
        send.start_send()
        assert send._feeder is None
        assert send._feeder_pid is None
    finally:
        listener.close()


def test_stop_recv_from_another_thread():
    send, recv = _bridge_pair(limits=_limits(send_buffer=1 << 16))
    lp = _Loop()
    try:
        send.start_send()
        send.put(0, b'x' * 1000)
        lp.run(asyncio.wait_for(recv.update(), 5))
        recv.stop_recv()  # from this (not the loop's) thread, as DistributedRun.close does
        deadline = time.monotonic() + 10
        while not send._state['broken'] and time.monotonic() < deadline:
            send.put(1, b'y' * 100_000)
            time.sleep(0.01)
        assert send._state['broken']
    finally:
        lp.close()


def test_failed_setup_teardown_does_not_wait_for_handshakes():
    """A computer whose worker never got ready: stop/close must not wait out their timeouts."""
    from livenodes.components.computer.cmp_process import Processor_process, MP_CTX

    class NeverReady(Processor_process):
        def _make_events(self, **kwargs):
            super()._make_events(ready_timeout=0.5)

        def _make_worker(self, args, name):
            return MP_CTX.Process(target=time.sleep, args=(60,), name=name)

    cmp = NeverReady(location='9', successor_args=([], {}))
    with pytest.raises(RuntimeError, match='ready'):
        cmp.setup()
    assert cmp.phase == 'new'
    start = time.monotonic()
    cmp.stop()
    cmp.close()
    assert time.monotonic() - start < 3
    assert cmp.worker is None
