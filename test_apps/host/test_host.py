"""Host tests. Build directory from $CFT_HOST_BUILD (default: ./build).

Run: pytest test_apps/host (needs pycapnp and h2)
"""

import asyncio
import base64
import os
import signal
import socket
import subprocess
import sys
import time

import pytest

from conftest import ACCOUNT, BUILD, HERE, TUNNEL_ID, free_port
from fake_edge import WsReader, ws_frame, ws_open


# --- registration RPC against the reference Cap'n Proto implementation ---

@pytest.fixture(scope="module")
def mock_server():
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "mock_registration_server.py"), str(HERE / "schemas"), str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("mock server did not start: " + proc.stdout.read())
    yield port
    proc.kill()
    proc.wait()


@pytest.mark.parametrize("args", [[], ["--fail"]], ids=["register", "refused"])
def test_rpc(mock_server, args):
    r = subprocess.run([str(BUILD / "rpc_test"), str(mock_server), *args], capture_output=True, text=True,
                       timeout=20)
    assert r.returncode == 0, r.stdout + r.stderr


def test_register_and_request(edge, connector):
    connector()
    [conn] = edge.wait_registered()
    reg = conn.registration
    assert reg.account_tag == ACCOUNT
    assert reg.tunnel_id.hex() == TUNNEL_ID.replace("-", "")
    assert reg.conn_index == 0
    assert reg.features == []
    resp = edge.request(conn, "GET", "/hello?x=1", [("x-test", "abc")])
    assert resp.status == 200
    assert b"GET /hello?x=1" in resp.body and b"x-test: abc" in resp.body
    assert resp.user_headers["content-type"].startswith("text/plain")
    assert resp.headers["cf-cloudflared-response-meta"] == '{"src":"origin"}'


def test_config_push(edge, connector):
    connector()
    [conn] = edge.wait_registered()
    resp, reply = edge.push_config(conn, 5, {"ingress": []})
    assert resp.status == 200 and reply == {"lastAppliedVersion": 5, "err": None}
    _, reply = edge.push_config(conn, 3, {"ingress": []})
    assert reply["lastAppliedVersion"] == 5


def test_two_connections(edge, connector):
    connector("--connections", "2")
    conns = edge.wait_registered(2)
    assert sorted(c.registration.conn_index for c in conns) == [0, 1]
    assert conns[0].registration.client_id == conns[1].registration.client_id


def test_drain_opens_replacement_first(edge, connector):
    connector()
    [old] = edge.wait_registered()
    edge.call_soon(old.drain)
    # The replacement registers under another index while the old one unregisters
    edge.wait(old.unregistered)
    edge.wait(old.closed)
    [new] = edge.wait_registered()
    assert new.registration.conn_index == 1
    # The replacement was opened before the old connection went away
    assert new.opened_at < old.closed_at
    assert edge.request(new, "GET", "/").status == 200


def test_reconnect_after_connection_loss(edge, connector):
    connector()
    [first] = edge.wait_registered()
    edge.call_soon(first.abort)
    edge.wait(first.closed)
    [second] = edge.wait_registered()
    assert second is not first
    assert second.registration.conn_index == 0
    assert second.registration.client_id == first.registration.client_id


def test_unresponsive_edge_detected(edge, connector):
    connector()
    [first] = edge.wait_registered()
    first.silent = True  # stop answering, including PINGs
    edge.wait(first.closed, timeout=10)
    [second] = edge.wait_registered()
    assert second is not first


def test_graceful_stop(edge, connector):
    p = connector("--connections", "2")
    conns = edge.wait_registered(2)
    p.send_signal(signal.SIGINT)
    assert p.wait(10) == 0
    for c in conns:
        assert c.unregistered.is_set()


def test_rate_limit_exceeded_stops_tunnel(edge, connector):
    """RateLimitExceeded stops retrying that slot and exits once no slots remain."""
    edge.register_error = lambda conn, idx: ("RateLimitExceeded", False, 0)
    p = connector()
    assert p.wait(10) == 0
    assert len(edge.conns) == 1


def test_rate_limit_exceeded_keeps_other_connections(edge, connector):
    """When one slot hits RateLimitExceeded, it is not retried and live slots keep serving."""
    edge.register_error = lambda conn, idx: ("RateLimitExceeded", True, 0) if idx == 1 else None
    connector("--connections", "2")
    [conn] = edge.wait_registered(1)
    assert conn.registration.conn_index == 0
    time.sleep(2.5)
    # Slot 1 was rejected once and not retried
    assert len(edge.conns) == 2
    assert edge.request(conn, "GET", "/hello").status == 200


def test_read_body(edge, connector):
    connector()
    [conn] = edge.wait_registered()
    resp = edge.request(conn, "POST", "/upload", body=b"x" * 10000)
    assert resp.status == 200 and resp.body == b"received 10000 bytes\n"
    assert edge.request(conn, "POST", "/upload", body=b"x" * 20000).status == 413
    # Refused from the header alone, before the body is sent

    async def early():
        sid = conn.open_stream("POST", "/upload", [("content-length", "100000")], end_stream=False)
        await asyncio.wait_for(conn.streams[sid].headers_received.wait(), 5)
        return conn.streams[sid].resp.status

    assert edge.call(early()) == 413
    resp = edge.request(conn, "GET", "/upload")
    assert resp.body == b"received 0 bytes\n"


def test_concurrency_limit(edge, connector):
    connector("--max-streams", "2")
    [conn] = edge.wait_registered()

    async def burst():
        # Requests stay in flight until their bodies end
        sids = [conn.open_stream("POST", f"/{i}", end_stream=False) for i in range(5)]
        await asyncio.sleep(0.5)
        for sid in sids:
            conn.send_body(sid, b"", end_stream=True)
        for sid in sids:
            await conn.streams[sid].done.wait()
        return [conn.streams.pop(sid).resp.status for sid in sids]

    statuses = edge.call(burst())
    assert statuses.count(200) == 2 and statuses.count(503) == 3, statuses


def test_streamed_response(edge, connector):
    connector()
    [conn] = edge.wait_registered()
    resp = edge.request(conn, "GET", "/big?size=300000")
    assert resp.status == 200
    assert resp.headers["content-length"] == "300000"
    assert resp.body == bytes(ord("a") + i % 26 for i in range(300000))


def test_streamed_request_and_response(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def exchange():
        sid = conn.open_stream("POST", "/echo", end_stream=False)
        s = conn.streams[sid]
        got = []
        for i in range(3):
            chunk = bytes([65 + i]) * 1000
            conn.send_body(sid, chunk)
            # Each chunk comes back before the next one is sent
            data = b""
            while len(data) < len(chunk):
                data += await asyncio.wait_for(s.chunks.get(), 5)
            got.append(data)
        conn.send_body(sid, b"", end_stream=True)
        await asyncio.wait_for(s.done.wait(), 5)
        return s.resp.status, got

    status, got = edge.call(exchange())
    assert status == 200
    assert got == [b"A" * 1000, b"B" * 1000, b"C" * 1000]


def test_pause_body(edge, connector):
    """While paused, the edge gets no more window than the stream already had"""
    connector()
    [conn] = edge.wait_registered()
    body = b"p" * 1_000_000

    async def upload():
        sid = conn.open_stream("POST", "/pause", body=body)
        await asyncio.sleep(0.7)
        unsent = len(conn.pending.get(sid, [b""])[0])
        await asyncio.wait_for(conn.streams[sid].done.wait(), 10)
        return unsent, conn.streams.pop(sid).resp

    unsent, resp = edge.call(upload())
    assert unsent >= len(body) - 65535, unsent
    assert resp.body == b"received 1000000 bytes\n"


def test_paused_streams_do_not_block_others(edge, connector):
    """Streams paused at once hold their windows, not the connection's"""
    connector()
    [conn] = edge.wait_registered()

    async def run():
        paused = [conn.open_stream("POST", "/pause", body=b"p" * 1_000_000) for _ in range(3)]
        await asyncio.sleep(0.2)
        t = time.monotonic()
        other = conn.open_stream("POST", "/sink", body=b"s" * 500_000)
        await asyncio.wait_for(conn.streams[other].done.wait(), 10)
        took = time.monotonic() - t
        for sid in paused:
            await asyncio.wait_for(conn.streams[sid].done.wait(), 10)
        return took, conn.streams.pop(other).resp, [conn.streams.pop(sid).resp for sid in paused]

    took, other, paused = edge.call(run())
    assert other.body.startswith(b"500000 ") and took < 0.7, (took, other.body)
    assert all(r.body == b"received 1000000 bytes\n" for r in paused)


def test_stream_window(edge, connector):
    """A larger window lets the edge send that much ahead of a paused stream"""
    connector("--stream-window", "262144")
    [conn] = edge.wait_registered()
    body = b"p" * 1_000_000

    async def upload():
        sid = conn.open_stream("POST", "/pause", body=body)
        await asyncio.sleep(0.7)
        unsent = len(conn.pending.get(sid, [b""])[0])
        await asyncio.wait_for(conn.streams[sid].done.wait(), 10)
        return unsent, conn.streams.pop(sid).resp

    unsent, resp = edge.call(upload())
    assert len(body) - 262144 <= unsent < len(body) - 65535, unsent
    assert resp.body == b"received 1000000 bytes\n"


def test_post_from_another_thread(edge, connector):
    connector()
    [conn] = edge.wait_registered()
    t = time.monotonic()
    resp = edge.request(conn, "GET", "/later")
    assert resp.body == b"later\n" and time.monotonic() - t >= 0.2


def test_streams_closed_with_connection(edge, connector):
    """Open streams receive on_close when the connection closes; LeakSanitizer checks the rest."""
    connector()
    [conn] = edge.wait_registered()
    edge.call_soon(conn.open_stream, "GET", "/later")
    edge.call_soon(conn.open_stream, "POST", "/echo", (), None, "x", False)
    time.sleep(0.1)
    edge.call_soon(conn.abort)
    edge.wait_registered()


# --- WebSocket ---

def test_websocket_echo(edge, connector):
    import hashlib
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, key = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        out = []
        conn.send_body(sid, ws_frame(1, b"hello"))
        out.append(await r.frame())
        big = os.urandom(12000)  # under the 16 KiB default limit, in two fragments
        conn.send_body(sid, ws_frame(2, big[:5000], fin=False) + ws_frame(0, big[5000:]))
        out.append(await r.frame())
        conn.send_body(sid, ws_frame(9, b"ping!"))
        out.append(await r.frame())
        conn.send_body(sid, ws_frame(1, b"close"))
        out.append(await r.frame())
        return s.resp, out, big, key

    resp, frames, big, key = edge.call(session())
    accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    assert resp.status == 200
    assert resp.user_headers["sec-websocket-accept"] == accept
    assert resp.user_headers["upgrade"] == "websocket"
    assert frames[0] == (1, b"hello")
    assert frames[1] == (2, big)
    assert frames[2] == (10, b"ping!")
    assert frames[3] == (8, (1000).to_bytes(2, "big") + b"bye")


def test_websocket_client_close(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        conn.send_body(sid, ws_frame(8, (1001).to_bytes(2, "big")))
        return await r.frame()

    assert edge.call(session()) == (8, (1001).to_bytes(2, "big"))


def test_websocket_errors(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        # Unmasked frame from the client
        conn.send_body(sid, b"\x81\x02hi")
        return await r.frame()

    op, payload = edge.call(session())
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1002


def test_websocket_message_limit(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        conn.send_body(sid, ws_frame(2, b"x" * 20000))
        return await r.frame()

    op, payload = edge.call(session())
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1009


@pytest.mark.parametrize("length", [2**64 - 1, 2**63], ids=["wraps", "msb"])
def test_websocket_64bit_length(edge, connector, length):
    """A continuation frame with a 64-bit length that has the top bit set is a protocol error.
    2**64 - 1 plus the 1 byte already buffered wraps to 0 in uint64."""
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        conn.send_body(sid, ws_frame(1, b"a", fin=False) + ws_frame(0, b"x" * 4096, length=length))
        return await r.frame()

    op, payload = edge.call(session())
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1002


def test_websocket_ping_flood(edge, connector):
    """Pings from a visitor that does not read the replies queue a bounded number of PONGs"""
    connector()
    [conn] = edge.wait_registered()
    count = 2000

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        conn.hold_window(sid)
        conn.send_body(sid, b"".join(ws_frame(9, i.to_bytes(4, "big") * 31) for i in range(count)))
        while sid in conn.pending:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        conn.send_body(sid, ws_frame(1, b"close"))
        await asyncio.sleep(0.2)
        conn.release_window(sid)
        pongs = 0
        while True:
            op, payload = await r.frame()
            if op != 10:
                return pongs, op, payload
            pongs += 1

    pongs, op, payload = edge.call(session())
    # About (65535 bytes of stream window + 16 KiB queued) / 126-byte PONG frames
    assert 0 < pongs < 1000, pongs
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1000


# --- input validation of data from the edge ---

def test_config_version_overflow(edge, connector):
    """A configuration version that does not fit in int64 is refused, not applied"""
    connector("--ingress")
    [conn] = edge.wait_registered()
    config = {"ingress": [{"service": "http_status:418"}]}
    resp, reply = edge.push_config(conn, 99999999999999999999, config)
    assert reply == {"lastAppliedVersion": 0, "err": "malformed configuration"}
    # Not applied: requests are still served locally
    assert b"Hello from" in edge.request(conn, "GET", "/").body
    # A normal version still applies afterwards
    resp, reply = edge.push_config(conn, 1, config)
    assert reply == {"lastAppliedVersion": 1, "err": None}
    assert edge.request(conn, "GET", "/").status == 418


def test_request_header_block_limit(edge, connector):
    """A request with an oversized header block is answered with 431"""
    connector()
    [conn] = edge.wait_registered()
    resp = edge.request(conn, "GET", "/", [("x-big", "a" * 20000)])
    assert resp.status == 431
    # The connection still works
    assert b"Hello from" in edge.request(conn, "GET", "/").body


def test_websocket_reserved_bits(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        # RSV1 set, a reserved opcode and a fragmented control frame are all protocol errors
        conn.send_body(sid, bytes([0xc1, 0x82]) + b"\x01\x02\x03\x04" + b"hi")
        return await r.frame()

    op, payload = edge.call(session())
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1002


def test_websocket_reserved_opcode(edge, connector):
    connector()
    [conn] = edge.wait_registered()

    async def session():
        sid, _ = ws_open(conn)
        s = conn.streams[sid]
        await asyncio.wait_for(s.headers_received.wait(), 5)
        r = WsReader(s)
        # Opcode 0x3 is reserved
        conn.send_body(sid, bytes([0x83, 0x82]) + b"\x01\x02\x03\x04" + b"hi")
        return await r.frame()

    op, payload = edge.call(session())
    assert op == 8 and int.from_bytes(payload[:2], "big") == 1002
