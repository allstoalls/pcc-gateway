"""The blocking HTTP/1.1 client against a scripted loopback server.

The server is a test server: it reads one request per connection and sends
scripted bytes, optionally paced, cut or stalled. The host tests drive the
client's protocol and waits with ``PySocketTransport``, a CPython model of
the platform socket outcomes. The integration test compiles the client with
pcc and runs it against the same server on the real socket ABI.
"""

from __future__ import annotations

import errno
import os
import select
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from pcc_gateway.client_http1 import (
    Http1Client,
    Http1ClientExchange,
    HttpClientCancelled,
    HttpClientUnavailable,
    encode_client_request,
)
from pcc_gateway.proxy_http1 import ProxyProtocolError


ROOT = Path(__file__).resolve().parents[1]


class Script:
    """The bytes one connection answers: parts sent with ``pause`` seconds
    between them; ``stall`` keeps the connection open without sending."""

    def __init__(self, parts, pause=0.0, stall=0.0):
        self.parts = parts
        self.pause = pause
        self.stall = stall


class ScriptedServer:
    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.requests = []
        self.peer_closed_early = []
        self.errors = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.listener.close()
        self.thread.join(10)
        return False

    def _serve(self):
        while self.scripts:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            try:
                self._answer(conn, self.scripts.pop(0))
            except Exception as error:  # surfaced by the test
                self.errors.append(error)
            finally:
                conn.close()
        self.done.set()

    def _answer(self, conn, script):
        data = b""
        while b"\r\n\r\n" not in data:
            piece = conn.recv(65536)
            if not piece:
                return
            data += piece
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            body += conn.recv(65536)
        self.requests.append(head + b"\r\n\r\n" + body)
        early = False
        for index, part in enumerate(script.parts):
            try:
                conn.sendall(part)
            except OSError:
                early = True
                break
            if script.pause and index + 1 < len(script.parts) and _closed_within(conn, script.pause):
                early = True
                break
        if script.stall:
            _closed_within(conn, script.stall)
        self.peer_closed_early.append(early)


def _closed_within(conn, seconds):
    deadline = time.monotonic() + seconds
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        readable, _, _ = select.select([conn], [], [], left)
        if readable:
            try:
                return conn.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True


class PySocketTransport:
    """CPython sockets with the platform ABI's outcomes, for host tests."""

    def __init__(self):
        self.sockets = {}
        self.closed = 0

    def now_ms(self):
        return int(time.monotonic() * 1000)

    def connect_start(self, address, port):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setblocking(False)
        error = sock.connect_ex((address, port))
        fd = sock.fileno()
        self.sockets[fd] = sock
        if error == 0:
            return 3, fd
        if error in (errno.EINPROGRESS, errno.EWOULDBLOCK):
            return 1, fd
        return -error, fd

    def connect_observe(self, fd):
        sock = self.sockets[fd]
        _, writable, _ = select.select([], [sock], [], 0)
        if not writable:
            return 1
        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        return 3 if error == 0 else -error

    def read(self, fd, limit):
        try:
            data = self.sockets[fd].recv(min(limit, 65536))
        except BlockingIOError:
            return 1, b""
        except OSError as error:
            return -error.errno, b""
        return (0, data) if data else (2, b"")

    def write(self, fd, data):
        try:
            count = self.sockets[fd].send(data)
        except BlockingIOError:
            return 1, 0
        except OSError as error:
            return -error.errno, 0
        return 0, count

    def wait(self, fd, events, timeout_ms):
        sock = self.sockets[fd]
        readers = [sock] if events & 1 else []
        writers = [sock] if events & 4 else []
        readable, writable, _ = select.select(readers, writers, [], timeout_ms / 1000)
        return 1 if readable or writable else 0

    def close(self, fd):
        self.sockets.pop(fd).close()
        self.closed += 1
        return 0


def chunk(data: bytes) -> bytes:
    return format(len(data), "x").encode() + b"\r\n" + data + b"\r\n"


EVENTS = [b'data: {"n":1}\n\n', b'data: {"n":2}\n\n', b"data: [DONE]\n\n"]
STREAM_HEAD = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
STREAM = [STREAM_HEAD] + [chunk(event) for event in EVENTS] + [b"0\r\n\r\n"]
REFUSAL = b'{"error":{"code":"context_length_exceeded"}}'


def client(server, **options):
    transport = PySocketTransport()
    return transport, Http1Client("127.0.0.1", server.port, transport=transport, **options)


def test_request_bytes_carry_host_length_and_close():
    assert encode_client_request(
        "POST", "/v1/chat/completions", "127.0.0.1:8080",
        [["content-type", "application/json"], ["accept", "text/event-stream"]], b"{}",
    ) == (
        b"POST /v1/chat/completions HTTP/1.1\r\nhost: 127.0.0.1:8080\r\n"
        b"content-type: application/json\r\naccept: text/event-stream\r\n"
        b"content-length: 2\r\nconnection: close\r\n\r\n{}"
    )
    assert encode_client_request("GET", "/v1/models", "[::1]:9", [], b"") == (
        b"GET /v1/models HTTP/1.1\r\nhost: [::1]:9\r\nconnection: close\r\n\r\n"
    )


@pytest.mark.parametrize("method,target,headers", [
    ("GET", "v1/models", []), ("GET", "/a b", []), ("G T", "/", []),
    ("GET", "/", [["content-length", "1"]]), ("GET", "/", [["host", "x"]]),
    ("GET", "/", [["x", "a\r\nb"]]), ("GET", "/", [["bad name", "a"]]),
])
def test_unsafe_requests_are_refused(method, target, headers):
    with pytest.raises(ValueError):
        encode_client_request(method, target, "127.0.0.1:1", headers, b"")


@pytest.mark.parametrize("host,port", [("localhost", 80), ("example.com", 80), ("127.0.0.1", 0), ("::1", 70000)])
def test_client_needs_a_numeric_address_and_port(host, port):
    with pytest.raises(ValueError):
        Http1Client(host, port)


def test_exchange_decodes_fragmented_chunks():
    exchange = Http1ClientExchange("POST", "/", "127.0.0.1:1", [], b"x")
    data = b"".join(STREAM)
    for i in range(len(data)):
        exchange.receive(data[i:i + 1])
    assert exchange.head.status == 200 and exchange.ended
    assert exchange.take_body() == b"".join(EVENTS)


def test_stream_arrives_in_parts_and_closes():
    with ScriptedServer([Script(STREAM, pause=0.05)]) as server:
        transport, http = client(server)
        response = http.request("POST", "/v1/chat/completions", [["accept", "text/event-stream"]], b"{}")
        assert response.status == 200
        assert ["content-type", "text/event-stream"] in [list(h) for h in response.headers]
        parts = []
        while True:
            data = response.read()
            if not data:
                break
            parts.append(data)
        assert server.done.wait(5)
    assert b"".join(parts) == b"".join(EVENTS) and len(parts) >= 2
    assert transport.closed == 1 and server.errors == []
    assert server.requests[0].startswith(b"POST /v1/chat/completions HTTP/1.1\r\nhost: 127.0.0.1:")


@pytest.mark.parametrize("parts,body", [
    ([b"HTTP/1.1 400 Bad Request\r\ncontent-length: " + str(len(REFUSAL)).encode() + b"\r\n\r\n" + REFUSAL], REFUSAL),
    ([b"HTTP/1.1 503 X\r\n\r\npartial", b" until eof"], b"partial until eof"),
    ([b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok"], b"ok"),
])
def test_any_status_is_returned_with_its_body(parts, body):
    with ScriptedServer([Script(parts, pause=0.02)]) as server:
        transport, http = client(server)
        response = http.request("GET", "/v1/models")
        assert response.read_all() == body
    assert response.status in (400, 503, 200) and transport.closed == 1


def test_refused_connection_is_unavailable():
    with ScriptedServer([]) as server:
        port = server.port
    transport = PySocketTransport()
    with pytest.raises(HttpClientUnavailable):
        Http1Client("127.0.0.1", port, transport=transport).request("GET", "/v1/models")
    assert transport.closed == 1


@pytest.mark.parametrize("parts", [
    [STREAM_HEAD, chunk(EVENTS[0])],
    [STREAM_HEAD, chunk(EVENTS[0])[:7]],
    [b"HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nabc"],
    [b"HTTP/1.1 200 OK\r\ncontent-"],
])
def test_connection_lost_before_the_end_is_unavailable(parts):
    with ScriptedServer([Script(parts)]) as server:
        transport, http = client(server)
        with pytest.raises(HttpClientUnavailable, match="closed during the response"):
            http.request("GET", "/").read_all()
    assert transport.closed == 1


def test_cancellation_closes_the_connection():
    pieces = []
    with ScriptedServer([Script(STREAM, pause=1.0)]) as server:
        transport, http = client(server)
        response = http.request("POST", "/", body=b"{}", cancelled=lambda: len(pieces) >= 1)
        pieces.append(response.read())
        with pytest.raises(HttpClientCancelled):
            response.read()
        response.close()
        assert server.done.wait(5)
    assert server.peer_closed_early == [True] and transport.closed == 1


def test_no_progress_within_the_idle_timeout_is_unavailable():
    with ScriptedServer([Script([STREAM_HEAD], stall=2.0)]) as server:
        transport, http = client(server, idle_timeout_ms=200)
        response = http.request("GET", "/")
        started = time.monotonic()
        with pytest.raises(HttpClientUnavailable, match="no progress"):
            response.read()
        assert time.monotonic() - started < 1.5
        response.close()


def test_broken_framing_is_a_protocol_error():
    with ScriptedServer([Script([b"HTTP/9 200 OK\r\n\r\n"])]) as server:
        transport, http = client(server)
        with pytest.raises(ProxyProtocolError):
            http.request("GET", "/")
    assert transport.closed == 1


NATIVE = """\
from pcc_gateway.client_http1 import Http1Client, HttpClientCancelled, HttpClientUnavailable


def stream(port: int) -> None:
    response = Http1Client("127.0.0.1", port).request(
        "POST", "/v1/chat/completions", [["accept", "text/event-stream"]], b"{{}}")
    parts = []
    while True:
        data = response.read()
        if len(data) == 0:
            break
        parts.append(data)
    print("stream", response.status, len(parts) >= 2, b"".join(parts) == {events!r})


def refusal(port: int) -> None:
    response = Http1Client("127.0.0.1", port).request("GET", "/v1/models")
    print("refusal", response.status, response.read_all())


def refused(port: int) -> None:
    try:
        Http1Client("127.0.0.1", port).request("GET", "/v1/models")
    except HttpClientUnavailable:
        print("refused unavailable")


def lost(port: int) -> None:
    try:
        Http1Client("127.0.0.1", port).request("GET", "/").read_all()
    except HttpClientUnavailable as error:
        print("lost", str(error).endswith("closed during the response"))


class Counter:
    def __init__(self) -> None:
        self.pieces = 0

    def stop(self) -> bool:
        return self.pieces >= 1


def cancel(port: int) -> None:
    counter = Counter()
    response = Http1Client("127.0.0.1", port).request("POST", "/", None, b"{{}}", counter.stop)
    response.read()
    counter.pieces += 1
    try:
        response.read()
    except HttpClientCancelled:
        print("cancelled")
    response.close()


stream({port})
refusal({port})
refused({closed})
lost({port})
cancel({port})
"""


@pytest.mark.integration
def test_native_client_on_the_platform_socket_abi(tmp_path):
    with ScriptedServer([]) as stopped:
        closed = stopped.port
    scripts = [
        Script(STREAM, pause=0.05),
        Script([b"HTTP/1.1 400 Bad Request\r\ncontent-length: " + str(len(REFUSAL)).encode() + b"\r\n\r\n" + REFUSAL]),
        Script([STREAM_HEAD, chunk(EVENTS[0])]),
        Script(STREAM, pause=1.0),
    ]
    source = tmp_path / "client_probe.py"
    with ScriptedServer(scripts) as server:
        source.write_text(NATIVE.format(events=b"".join(EVENTS), port=server.port, closed=closed))
        binary = tmp_path / "client_probe"
        built = subprocess.run(
            [sys.executable, "-m", "pcc", "--backend", "self", str(source), "-o", str(binary)],
            capture_output=True, text=True, timeout=900,
            env=dict(os.environ, PCC_NO_AUTO_PCC1="1", PCC_RUNTIME_BUILD="owned"),
        )
        assert built.returncode == 0, built.stdout + built.stderr
        result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
        assert server.done.wait(10)
    assert (result.returncode, result.stderr) == (0, ""), result.stdout + result.stderr
    assert result.stdout == (
        "stream 200 True True\n"
        "refusal 400 " + repr(REFUSAL) + "\n"
        "refused unavailable\n"
        "lost True\n"
        "cancelled\n"
    )
    assert server.peer_closed_early == [False, False, False, True]
    assert server.errors == []
