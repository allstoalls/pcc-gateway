"""A blocking HTTP/1.1 client for one numeric address, such as a loopback service.

``Http1ClientExchange`` holds one request and its response without I/O: the
request bytes, and the response decoded by ``Http1UpstreamCodec``.
``Http1Client`` drives exchanges on the platform socket ABI. It opens one
connection per request and sends ``connection: close``. It waits for
readiness with ``poll`` on the calling thread, so it is for a plain thread:
on a virtual-thread carrier it would hold the carrier while it waits.

A response is returned once its head arrives, whatever its status; the body
is read as it streams. Failures are typed:

- ``HttpClientUnavailable``: the connection was refused or failed, it was
  lost or closed before the response ended, or no progress was made within
  the idle timeout.
- ``HttpClientCancelled``: ``cancelled()`` became true while the client
  waited. The connection is closed.
- ``ProxyProtocolError``: the response broke HTTP/1.1 framing.

The client resolves no names and speaks no TLS: a host is a numeric address.
"""

from pcc.extern import c_int64, c_obj, c_rawptr, c_str, extern
from pcc.unsafe import abi_constant, load_i64, ptr_add, stack_alloc

from .dns import normalize_numeric_address
from .http1 import _contains_bad_value_byte, _is_token
from .proxy_http1 import (
    Http1UpstreamCodec,
    ProxyProtocolError,
    UpstreamResponseBody,
    UpstreamResponseEnd,
    UpstreamResponseHead,
)


SOCKET_PROGRESS = 0
SOCKET_WOULD_BLOCK = 1
SOCKET_EOF = 2
SOCKET_CONNECTED = 3
SOCKET_INTERRUPTED = -4
IO_READ = 1
IO_WRITE = 4
# The longest single wait, so that cancellation is seen within this time.
WAIT_SLICE_MS = 50

_tcp_connect_start = extern(
    "pcc_platform_tcp_connect_start", (c_str, c_str, c_rawptr), c_int64
)
_socket_connect_observe = extern(
    "pcc_platform_socket_connect_observe", (c_int64, c_int64), c_int64
)
_socket_read_observe = extern(
    "pcc_platform_socket_read_observe",
    (c_int64, c_rawptr, c_int64, c_int64, c_rawptr),
    c_int64,
)
_socket_write_observe = extern(
    "pcc_platform_socket_write_observe",
    (c_int64, c_rawptr, c_int64, c_int64, c_rawptr),
    c_int64,
)
_socket_ready_observe = extern(
    "pcc_platform_socket_ready_observe", (c_int64, c_int64, c_int64, c_rawptr), c_int64
)
_platform_close = extern("pcc_platform_close", (c_int64,), c_int64)
_platform_monotonic_us = extern("pcc_platform_monotonic_us", (), c_int64)
_py_bytes_new = extern("py_bytes_new", (c_rawptr, c_int64), c_obj)


class HttpClientError(Exception):
    pass


class HttpClientUnavailable(HttpClientError):
    pass


class HttpClientCancelled(HttpClientError):
    pass


class BlockingSocketTransport:
    """The platform socket ABI for a plain thread: connect, read, write, poll."""

    def now_ms(self) -> int:
        return _platform_monotonic_us() // 1000

    def connect_start(self, address: str, port: int):
        output_fd = stack_alloc(8)
        outcome = _tcp_connect_start(address, str(port), output_fd)
        return outcome, load_i64(output_fd, 0)

    def connect_observe(self, fd: int) -> int:
        return _socket_connect_observe(fd, 0)

    def read(self, fd: int, limit: int):
        if limit > 65536:
            limit = 65536
        storage = stack_alloc(65536)
        output_count = stack_alloc(8)
        outcome = _socket_read_observe(fd, storage, limit, 0, output_count)
        count = load_i64(output_count, 0)
        if outcome == SOCKET_PROGRESS and count > 0:
            return outcome, _py_bytes_new(storage, count)
        return outcome, b""

    def write(self, fd: int, data: bytes):
        output_count = stack_alloc(8)
        outcome = _socket_write_observe(
            fd,
            ptr_add(data, abi_constant("object.bytes.data_offset")),
            len(data),
            0,
            output_count,
        )
        return outcome, load_i64(output_count, 0)

    def wait(self, fd: int, events: int, timeout_ms: int) -> int:
        """1 when ``fd`` is ready, 0 when the time passed, negative on error."""
        output_events = stack_alloc(8)
        outcome = _socket_ready_observe(fd, events, timeout_ms, output_events)
        if outcome == 0:
            return 1
        if outcome == 1:
            return 0
        return outcome

    def close(self, fd: int) -> int:
        return _platform_close(fd)


def encode_client_request(
    method: str, target: str, authority: str, headers, body: bytes
) -> bytes:
    """The bytes of one request with a known length and ``connection: close``."""
    method_bytes = method.encode("ascii")
    target_bytes = target.encode("latin1")
    if not _is_token(method_bytes) or not target_bytes or target_bytes[0] != 47:
        raise ValueError("invalid request line")
    for value in target_bytes:
        if value <= 32 or value == 127:
            raise ValueError("unsafe request target")
    output = bytearray(method_bytes + b" " + target_bytes + b" HTTP/1.1\r\n")
    output.extend(b"host: " + authority.encode("ascii") + b"\r\n")
    for pair in headers:
        name = pair[0]
        value = pair[1]
        lower = name.lower()
        if lower in ("host", "content-length", "transfer-encoding", "connection"):
            raise ValueError("the client sets the " + lower + " header")
        name_bytes = name.encode("ascii")
        value_bytes = value.encode("latin1")
        if not _is_token(name_bytes) or _contains_bad_value_byte(value_bytes):
            raise ValueError("unsafe request header")
        output.extend(name_bytes + b": " + value_bytes + b"\r\n")
    if len(body) > 0 or method.upper() in ("POST", "PUT", "PATCH"):
        output.extend(("content-length: " + str(len(body)) + "\r\n").encode("ascii"))
    output.extend(b"connection: close\r\n\r\n")
    output.extend(body)
    return bytes(output)


class Http1ClientExchange:
    """One request and its response, without I/O."""

    def __init__(
        self, method: str, target: str, authority: str, headers, body: bytes,
        max_body_bytes: int = 16777216,
    ) -> None:
        self.request = encode_client_request(method, target, authority, headers, body)
        self.codec = Http1UpstreamCodec(method, max_body_bytes=max_body_bytes)
        self.head = None
        self.pieces = []
        self.ended = False

    def receive(self, data: bytes) -> None:
        self._take(self.codec.feed(data))

    def receive_eof(self) -> None:
        self._take(self.codec.eof())

    def take_body(self) -> bytes:
        if len(self.pieces) == 0:
            return b""
        data = b"".join(self.pieces)
        self.pieces = []
        return data

    def _take(self, events) -> None:
        for event in events:
            if isinstance(event, UpstreamResponseHead):
                if not event.informational:
                    self.head = event
            elif isinstance(event, UpstreamResponseBody):
                if len(event.data) > 0:
                    self.pieces.append(bytes(event.data))
            elif isinstance(event, UpstreamResponseEnd):
                self.ended = True


class Http1Response:
    """A response whose head has arrived; ``read`` returns its body as it streams."""

    def __init__(self, client, fd: int, exchange: Http1ClientExchange, cancelled) -> None:
        self.client = client
        self.fd = fd
        self.exchange = exchange
        self.cancelled = cancelled
        self.status = 0
        self.reason = ""
        self.headers = []

    def read(self) -> bytes:
        """The next part of the body; ``b""`` once the response has ended.

        Any failure, cancellation included, closes the connection.
        """
        while True:
            data = self.exchange.take_body()
            if len(data) > 0:
                return data
            if self.exchange.ended:
                self.close()
                return b""
            try:
                self.client._receive(self)
            except BaseException:
                self.close()
                raise

    def read_all(self) -> bytes:
        parts = []
        while True:
            data = self.read()
            if len(data) == 0:
                return b"".join(parts)
            parts.append(data)

    def close(self) -> None:
        if self.fd >= 0:
            self.client.transport.close(self.fd)
            self.fd = -1


class Http1Client:
    """Requests to one numeric address and port, one connection each."""

    def __init__(
        self, host: str, port: int, idle_timeout_ms: int = 120000,
        connect_timeout_ms: int = 5000, transport=None,
    ) -> None:
        address = normalize_numeric_address(host)
        if address is None:
            raise ValueError("the client needs a numeric address, not " + host)
        if port < 1 or port > 65535:
            raise ValueError("port must be 1 to 65535")
        self.address = address
        self.port = port
        if ":" in address:
            self.authority = "[" + address + "]:" + str(port)
        else:
            self.authority = address + ":" + str(port)
        self.idle_timeout_ms = idle_timeout_ms
        self.connect_timeout_ms = connect_timeout_ms
        self.transport = transport if transport is not None else BlockingSocketTransport()

    def request(self, method: str, target: str, headers=None, body: bytes = b"", cancelled=None) -> Http1Response:
        if headers is None:
            headers = []
        exchange = Http1ClientExchange(method, target, self.authority, headers, body)
        _check(cancelled)
        outcome, fd = self.transport.connect_start(self.address, self.port)
        if outcome != SOCKET_CONNECTED and outcome != SOCKET_WOULD_BLOCK:
            if fd >= 0:
                self.transport.close(fd)
            raise HttpClientUnavailable("connect to " + self.authority + " failed: " + str(outcome))
        response = Http1Response(self, fd, exchange, cancelled)
        try:
            if outcome != SOCKET_CONNECTED:
                self._connect(response)
            self._send(response, exchange.request)
            while exchange.head is None:
                self._receive(response)
        except BaseException:
            response.close()
            raise
        head = exchange.head
        response.status = head.status
        response.reason = head.reason
        response.headers = head.headers
        return response

    def _connect(self, response: Http1Response) -> None:
        deadline = self.transport.now_ms() + self.connect_timeout_ms
        while True:
            outcome = self.transport.connect_observe(response.fd)
            if outcome == SOCKET_CONNECTED:
                return
            if outcome != SOCKET_WOULD_BLOCK and outcome != SOCKET_INTERRUPTED:
                raise HttpClientUnavailable(
                    "connect to " + self.authority + " failed: " + str(outcome)
                )
            self._wait(response, IO_WRITE, deadline, "connect")

    def _send(self, response: Http1Response, data: bytes) -> None:
        offset = 0
        deadline = self.transport.now_ms() + self.idle_timeout_ms
        while offset < len(data):
            outcome, count = self.transport.write(response.fd, data[offset:])
            if outcome == SOCKET_PROGRESS and count > 0:
                offset += count
                deadline = self.transport.now_ms() + self.idle_timeout_ms
            elif outcome == SOCKET_WOULD_BLOCK:
                self._wait(response, IO_WRITE, deadline, "send")
            elif outcome != SOCKET_INTERRUPTED:
                raise HttpClientUnavailable(
                    "the connection to " + self.authority + " was lost while sending: " + str(outcome)
                )

    def _receive(self, response: Http1Response) -> None:
        """Read once from the connection into the exchange."""
        if response.fd < 0:
            raise HttpClientUnavailable("the response to " + self.authority + " is closed")
        deadline = self.transport.now_ms() + self.idle_timeout_ms
        while True:
            _check(response.cancelled)
            outcome, data = self.transport.read(response.fd, 65536)
            if outcome == SOCKET_PROGRESS and len(data) > 0:
                response.exchange.receive(data)
                return
            if outcome == SOCKET_EOF:
                try:
                    response.exchange.receive_eof()
                except ProxyProtocolError as error:
                    if error.code == "incomplete-response":
                        raise HttpClientUnavailable(
                            "the connection to " + self.authority + " closed during the response"
                        ) from None
                    raise
                return
            if outcome == SOCKET_WOULD_BLOCK:
                self._wait(response, IO_READ, deadline, "response")
            elif outcome != SOCKET_INTERRUPTED:
                raise HttpClientUnavailable(
                    "the connection to " + self.authority + " was lost: " + str(outcome)
                )

    def _wait(self, response: Http1Response, events: int, deadline: int, phase: str) -> None:
        while True:
            _check(response.cancelled)
            left = deadline - self.transport.now_ms()
            if left <= 0:
                raise HttpClientUnavailable(
                    "no progress from " + self.authority + " during the " + phase
                )
            if left > WAIT_SLICE_MS:
                left = WAIT_SLICE_MS
            ready = self.transport.wait(response.fd, events, left)
            if ready > 0:
                return
            if ready < 0 and ready != SOCKET_INTERRUPTED:
                raise HttpClientUnavailable(
                    "waiting on " + self.authority + " failed: " + str(ready)
                )


def _check(cancelled) -> None:
    if cancelled is not None and cancelled():
        raise HttpClientCancelled("the request was cancelled")
