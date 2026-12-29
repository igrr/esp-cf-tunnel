"""Fake Cloudflare tunnel edge for host tests.

Speaks the edge side of cloudflared's HTTP/2 transport over plain TCP: it is
the HTTP/2 client, opens the control stream, answers the registration RPC
(pycapnp, i.e. the reference Cap'n Proto implementation) and sends requests
the way the edge does. Tests drive it from the pytest thread; the asyncio
loop runs in a background thread.
"""

import asyncio
import base64
import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import capnp
import h2.config
import h2.connection
import h2.events
import h2.exceptions
import hyperframe.frame

SCHEMAS = Path(__file__).parent / "schemas"
tunnelrpc = capnp.load(str(SCHEMAS / "tunnelrpc.capnp"), imports=[str(SCHEMAS)])

UPGRADE = "cf-cloudflared-proxy-connection-upgrade"


def b64raw_decode(s):
    return base64.b64decode(s + "=" * (-len(s) % 4))


@dataclass
class Response:
    status: int = 0
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    reset: int | None = None

    @property
    def user_headers(self):
        """Headers serialized in cf-cloudflared-response-headers, lower-cased names"""
        out = {}
        for pair in filter(None, self.headers.get("cf-cloudflared-response-headers", "").split(";")):
            name, value = pair.split(":")
            out[b64raw_decode(name).decode().lower()] = b64raw_decode(value).decode()
        return out


@dataclass
class Registration:
    account_tag: str
    tunnel_id: bytes
    conn_index: int
    client_id: bytes
    features: list
    version: str
    arch: str
    num_previous_attempts: int


class _Stream:
    def __init__(self):
        self.resp = Response()
        self.headers_received = asyncio.Event()
        self.done = asyncio.Event()
        self.chunks = asyncio.Queue()


class EdgeConn:
    """One connection from the connector"""

    def __init__(self, edge, reader, writer):
        self.edge = edge
        self.reader = reader
        self.writer = writer
        self.h2 = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
        self.streams = {}
        self.pending = {}  # stream id -> [unsent data, end_stream]
        self.unacked = {}  # stream id -> received bytes not yet acknowledged with WINDOW_UPDATE
        self.registration = None
        self.registered = asyncio.Event()
        self.unregistered = asyncio.Event()
        self.closed = asyncio.Event()
        self.silent = False
        self.control_sock = None
        self.opened_at = time.monotonic()
        self.closed_at = None

    def flush(self):
        data = self.h2.data_to_send()
        if data and not self.writer.is_closing():
            self.writer.write(data)

    async def run(self):
        self.h2.initiate_connection()
        self.flush()
        await self._start_control_stream()
        try:
            while True:
                data = await self.reader.read(65536)
                if not data:
                    break
                if self.silent:
                    continue
                for ev in self.h2.receive_data(data):
                    self._on_event(ev)
                self.flush()
        except (ConnectionError, h2.exceptions.ProtocolError):
            pass
        finally:
            self.closed_at = time.monotonic()
            self.closed.set()
            for s in self.streams.values():
                s.done.set()
            if getattr(self, "pump_task", None):
                self.pump_task.cancel()
            if getattr(self, "rpc_writer", None):
                self.rpc_writer.close()  # also closes the socket
            elif self.control_sock:
                self.control_sock.close()
            self.writer.close()

    async def _start_control_stream(self):
        """Stream 1 carries the registration RPC; bridge it to pycapnp through a socketpair."""
        ours, theirs = socket.socketpair()
        self.control_sock = ours
        sid = self.h2.get_next_available_stream_id()
        self.control_id = sid
        self.h2.send_headers(sid, [(":method", "GET"), (":scheme", "https"),
                                   (":authority", "control-stream.cloudflared.com"), (":path", "/"),
                                   (UPGRADE, "control-stream")])
        self.flush()
        self.streams[sid] = _Stream()
        stream = await capnp.AsyncIoStream.create_connection(sock=theirs)
        self.rpc_server = capnp.TwoPartyServer(stream, bootstrap=_RegistrationServer(self))
        rpc_reader, self.rpc_writer = await asyncio.open_connection(sock=ours)

        async def pump():
            while True:
                data = await rpc_reader.read(65536)
                if not data:
                    return
                self.h2.send_data(sid, data)
                self.flush()

        self.pump_task = asyncio.ensure_future(pump())

    def _on_event(self, ev):
        if isinstance(ev, h2.events.ResponseReceived):
            s = self.streams.get(ev.stream_id)
            if s:
                s.resp.headers = dict(ev.headers)
                s.resp.status = int(s.resp.headers[":status"])
                s.headers_received.set()
        elif isinstance(ev, h2.events.DataReceived):
            if ev.stream_id in self.unacked:
                self.unacked[ev.stream_id] += ev.flow_controlled_length
            else:
                self.h2.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
            if ev.stream_id == self.control_id:
                self.rpc_writer.write(ev.data)
            elif ev.stream_id in self.streams:
                s = self.streams[ev.stream_id]
                s.resp.body += ev.data
                s.chunks.put_nowait(ev.data)
        elif isinstance(ev, h2.events.StreamEnded):
            if ev.stream_id in self.streams:
                self.streams[ev.stream_id].done.set()
        elif isinstance(ev, h2.events.StreamReset):
            if ev.stream_id in self.streams:
                self.streams[ev.stream_id].resp.reset = ev.error_code
                self.streams[ev.stream_id].headers_received.set()
                self.streams[ev.stream_id].done.set()
        elif isinstance(ev, h2.events.WindowUpdated):
            self._send_pending()
        elif isinstance(ev, h2.events.ConnectionTerminated):
            self.writer.close()

    # --- actions (run on the loop) ---

    def open_stream(self, method, path, headers=(), body=None, authority="test.example.com", end_stream=True):
        sid = self.h2.get_next_available_stream_id()
        hdrs = [(":method", method), (":scheme", "https"), (":authority", authority), (":path", path)]
        hdrs += list(headers)
        self.streams[sid] = _Stream()
        self.h2.send_headers(sid, hdrs, end_stream=end_stream and not body)
        if body:
            self.send_body(sid, body, end_stream)
        self.flush()
        return sid

    def send_body(self, sid, data, end_stream=False):
        """Sends what flow control allows now; the rest follows as the window opens."""
        self.pending.setdefault(sid, [b"", False])
        self.pending[sid][0] += data
        self.pending[sid][1] |= end_stream
        self._send_pending()

    def _send_pending(self):
        for sid in list(self.pending):
            data, end = self.pending[sid]
            ended = False
            try:
                while data:
                    n = min(len(data), self.h2.max_outbound_frame_size, self.h2.local_flow_control_window(sid))
                    if n <= 0:
                        break
                    ended = end and n == len(data)
                    self.h2.send_data(sid, data[:n], end_stream=ended)
                    data = data[n:]
                if data:
                    self.pending[sid][0] = data
                    continue
                if end and not ended:
                    self.h2.end_stream(sid)
            except (h2.exceptions.StreamClosedError, h2.exceptions.ProtocolError):
                pass  # the connector reset or finished the stream
            del self.pending[sid]
        self.flush()

    async def request(self, method, path, headers=(), body=None, authority="test.example.com"):
        sid = self.open_stream(method, path, headers, body, authority)
        await self.streams[sid].done.wait()
        return self.streams.pop(sid).resp

    def drain(self):
        """GOAWAY as the edge sends it: last_stream_id is one of its own (odd) stream IDs.
        Written directly: h2 would refuse further frames after its own GOAWAY, but the
        edge keeps serving the connection (the unregister RPC comes after it)."""
        self.flush()
        frame = hyperframe.frame.GoAwayFrame(0, last_stream_id=max(self.streams) if self.streams else 1)
        self.writer.write(frame.serialize())

    def hold_window(self, sid):
        """Stops sending WINDOW_UPDATE for data received on the stream"""
        self.unacked.setdefault(sid, 0)

    def release_window(self, sid):
        n = self.unacked.pop(sid, 0)
        if n:
            self.h2.acknowledge_received_data(n, sid)
            self.flush()

    def abort(self):
        self.writer.transport.abort()

    def reset(self, sid, error_code=8):
        """RST_STREAM (CANCEL by default), as the edge sends when the visitor goes away"""
        self.pending.pop(sid, None)
        try:
            self.h2.reset_stream(sid, error_code)
        except h2.exceptions.StreamClosedError:
            return
        self.flush()
        if sid in self.streams:
            self.streams[sid].resp.reset = error_code
            self.streams[sid].headers_received.set()
            self.streams[sid].done.set()


class _RegistrationServer(tunnelrpc.RegistrationServer.Server):
    def __init__(self, conn):
        self.conn = conn

    async def registerConnection(self, auth, tunnelId, connIndex, options, _context, **kwargs):
        c = options.client
        self.conn.registration = Registration(
            account_tag=auth.accountTag, tunnel_id=bytes(tunnelId), conn_index=connIndex,
            client_id=bytes(c.clientId), features=list(c.features), version=c.version, arch=c.arch,
            num_previous_attempts=options.numPreviousAttempts)
        err_info = self.conn.edge.register_error(self.conn, connIndex) if self.conn.edge.register_error else None
        if err_info is not None:
            cause, should_retry, retry_after_ns = err_info
            err = _context.results.init("result").result.init("error")
            err.cause = cause
            err.shouldRetry = should_retry
            err.retryAfter = retry_after_ns
            return
        details = _context.results.init("result").result.init("connectionDetails")
        details.uuid = bytes(range(16))
        details.locationName = "fake01"
        details.tunnelIsRemotelyManaged = True
        self.conn.registered.set()

    async def unregisterConnection(self, _context, **kwargs):
        # The real edge sends GOAWAY before answering
        self.conn.drain()
        self.conn.unregistered.set()

    async def updateLocalConfiguration(self, config, _context, **kwargs):
        pass


class FakeEdge:
    def __init__(self):
        self.conns = []
        self.register_error = None
        self._new_conn = None
        self.loop = None
        ready = threading.Event()
        self.thread = threading.Thread(target=self._thread, args=(ready,), daemon=True)
        self.thread.start()
        ready.wait()

    def _thread(self, ready):
        async def main():
            self.loop = asyncio.get_running_loop()
            self._new_conn = asyncio.Condition()
            self.server = await asyncio.start_server(self._on_client, "127.0.0.1", 0)
            self.port = self.server.sockets[0].getsockname()[1]
            self._stop = asyncio.Event()
            ready.set()
            await self._stop.wait()
            self.server.close()

        asyncio.run(capnp.run(main()))

    async def _on_client(self, reader, writer):
        conn = EdgeConn(self, reader, writer)
        self.conns.append(conn)
        async with self._new_conn:
            self._new_conn.notify_all()
        await conn.run()

    def call(self, coro, timeout=30):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call_soon(self, fn, *args):
        async def wrapper():
            return fn(*args)
        return self.call(wrapper())

    def stop(self):
        self.loop.call_soon_threadsafe(self._stop.set)
        self.thread.join(5)

    # --- helpers for tests ---

    def wait_registered(self, count=1, timeout=15):
        """Waits until `count` connections are registered; returns them."""
        async def wait():
            while True:
                live = [c for c in self.conns if c.registered.is_set() and not c.closed.is_set()]
                if len(live) >= count:
                    return live
                async with self._new_conn:
                    try:
                        await asyncio.wait_for(self._new_conn.wait(), 0.1)
                    except asyncio.TimeoutError:
                        pass
        return self.call(asyncio.wait_for(wait(), timeout), timeout + 1)

    def wait(self, event, timeout=15):
        return self.call(asyncio.wait_for(event.wait(), timeout), timeout + 1)

    def request(self, conn, method, path, headers=(), body=None, timeout=15, authority="test.example.com"):
        return self.call(asyncio.wait_for(conn.request(method, path, headers, body, authority), timeout), timeout + 1)

    def push_config(self, conn, version, config):
        body = json.dumps({"version": version, "config": config}).encode()
        resp = self.request(conn, "PUT", "/", [(UPGRADE, "update-configuration")], body)
        return resp, json.loads(resp.body)


# --- WebSocket helpers (the visitor side) ---

def ws_frame(opcode, payload, fin=True, mask=b"\x01\x02\x03\x04", length=None):
    """Masked client frame. length, if given, goes into the header in place of len(payload)."""
    hdr = bytes([(0x80 if fin else 0) | opcode])
    n = len(payload) if length is None else length
    if n < 126:
        hdr += bytes([0x80 | n])
    elif n < 65536:
        hdr += bytes([0x80 | 126]) + n.to_bytes(2, "big")
    else:
        hdr += bytes([0x80 | 127]) + n.to_bytes(8, "big")
    return hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


class WsReader:
    """Parses unmasked server frames from a stream's data chunks"""

    def __init__(self, stream):
        self.stream = stream
        self.buf = b""

    async def frame(self):
        while True:
            if len(self.buf) >= 2:
                n = self.buf[1] & 0x7f
                pos = 2
                if n == 126:
                    n, pos = int.from_bytes(self.buf[2:4], "big"), 4
                elif n == 127:
                    n, pos = int.from_bytes(self.buf[2:10], "big"), 10
                if len(self.buf) >= pos + n:
                    op, payload = self.buf[0] & 0x0f, self.buf[pos:pos + n]
                    self.buf = self.buf[pos + n:]
                    return op, payload
            self.buf += await asyncio.wait_for(self.stream.chunks.get(), 5)


def ws_open(conn, path="/ws", authority="test.example.com"):
    key = base64.b64encode(os.urandom(16)).decode()
    sid = conn.open_stream("GET", path, [("cf-cloudflared-proxy-connection-upgrade", "websocket"),
                                         ("sec-websocket-key", key), ("sec-websocket-version", "13")],
                           None, authority, end_stream=False)
    return sid, key
